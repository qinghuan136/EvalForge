"""创建固定版本的实验及待执行 Job，查询时批量聚合进度。"""

from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import get_args
from uuid import UUID

from sqlalchemy import and_, func, insert, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, selectinload

from evalforge.db import Database
from evalforge.db.models import (
    DatasetExampleRevision, DatasetVersion, Experiment, ExperimentConfig, ExperimentDatasetExample, Job,
    JobEvaluation, Runner, RunnerAttempt,
)

from ..errors import APIError
from ..runner_connections import RunnerConnections
from ..schemas.experiments import (
    MAX_EXPERIMENT_JOBS, EvaluationProgress, ExperimentComparisonSampleDetail, ExperimentComparisonSampleExecution,
    ExperimentComparisonSampleFilter, ExperimentComparisonSamplePage, ExperimentComparisonSampleSnapshot,
    ExperimentComparisonSummary, ExperimentConfigSave, ExperimentCreate, ExperimentDetail, ExperimentDetailProgress,
    ExperimentPage, ExperimentProgress, ExperimentRunCreate, ExperimentStatus, ExperimentSummary, JobDetail,
    JobEvaluationDetail, JobPage, JobStatus, JobSummary, SavedExecutionConfig,
)
from .auth import locked_user
from .attempts import ACTIVE
from .datasets import dataset_snapshot, require_owned_dataset
from .experiment_comparisons import (
    comparison_example_coverage, comparison_execution_summary, comparison_metrics, comparison_pairs,
    comparison_sample_page, get_comparison_pair,
)
from .experiment_configs import config_values, insert_config, require_config_group, require_runner
from .experiment_lifecycle import settle_experiment

JOB_STATUSES = get_args(JobStatus)
SUMMARY_FIELDS = (
    "id", "experiment_config_id", "dataset_id", "dataset_version_id", "name", "status", "repetitions",
    "created_at", "updated_at",
)
CONFIG_IDENTITY = selectinload(Experiment.experiment_config).load_only(
    ExperimentConfig.config_group_id, ExperimentConfig.version,
)
JOB_SUMMARY_COLUMNS = (
    Job.id, Job.job_id, Job.dataset_example_id.label("example_id"), Job.repetition_number,
    Job.status, Job.duration_ms, Job.http_status,
)
JOB_EXECUTION_COLUMNS = (
    *JOB_SUMMARY_COLUMNS, Job.trace_id, Job.output, Job.error, Job.start_time, Job.end_time,
)
SAMPLE_SNAPSHOT_COLUMNS = (
    DatasetExampleRevision.input, DatasetExampleRevision.output.label("reference"),
    DatasetExampleRevision.metadata_.label("metadata"),
)


def _summary_fields(experiment: Experiment, progress: ExperimentProgress) -> dict:
    config = experiment.experiment_config
    return {**{name: getattr(experiment, name) for name in SUMMARY_FIELDS}, "progress": progress,
            "config_group_id": config.config_group_id, "config_version": config.version}


def _detail(experiment: Experiment, progress: ExperimentDetailProgress) -> ExperimentDetail:
    config = {name: experiment.execution_config[name] for name in SavedExecutionConfig.__annotations__
              if name in experiment.execution_config}
    config.setdefault("stream_output", False)
    return ExperimentDetail(**_summary_fields(experiment, progress), description=experiment.description,
                            metadata=experiment.metadata_, execution_config=config,
                            evaluators=experiment.execution_config.get("evaluators", []))


def _evaluator_names(config: dict) -> list[str]:
    return [entry["name"] for entry in config.get("evaluators", [])]


async def _owned_execution_config(db: AsyncSession, owner_id: int, experiment_id: int) -> dict:
    config = await db.scalar(select(Experiment.execution_config).where(
        Experiment.id == experiment_id, Experiment.user_id == owner_id,
    ))
    if config is None:
        raise APIError(404, "experiment_not_found", "实验不存在")
    return config


def _job_summary(row, evaluator_count: int, completed: int, errors: int) -> dict:
    return dict(job_id=row.job_id, example_id=row.example_id, repetition_number=row.repetition_number,
                status=row.status, duration_ms=row.duration_ms, http_status=row.http_status,
                evaluation_progress=EvaluationProgress(
                    expected=evaluator_count if row.status == "succeeded" else 0,
                    completed=completed, errors=errors,
                ))


def _job_execution_fields(row, names: list[str], evaluations: list[JobEvaluationDetail]) -> dict:
    return {
        **_job_summary(row, len(names), len(evaluations), sum(score.error is not None for score in evaluations)),
        "trace_id": row.trace_id, "output": (row.output or {}).get("task_output"), "error": row.error,
        "started_at": row.start_time, "ended_at": row.end_time, "evaluations": evaluations,
    }


async def _job_evaluations(db: AsyncSession, names_by_job: dict[int, list[str]]) -> dict[int, list[JobEvaluationDetail]]:
    names = {name for job_names in names_by_job.values() for name in job_names}
    if not names:
        return {}
    scores = await db.scalars(select(JobEvaluation).where(
        JobEvaluation.experiment_run_id.in_(names_by_job), JobEvaluation.name.in_(names),
    ))
    by_key = {(score.experiment_run_id, score.name): score for score in scores}
    return {job_pk: [JobEvaluationDetail.model_validate(by_key[job_pk, name])
                     for name in job_names if (job_pk, name) in by_key]
            for job_pk, job_names in names_by_job.items()}


class ExperimentService:
    def __init__(self, database: Database, connections: RunnerConnections, *,
                 on_created: Callable[[str, int], Awaitable[None]] | None = None,
                 on_cancelled: Callable[[str, int, str], Awaitable[None]] | None = None):
        self.database = database
        self.connections = connections
        self.on_created, self.on_cancelled = on_created, on_cancelled

    async def create(self, owner_id: int, auth_version: int, dataset_id: int,
                     data: ExperimentCreate) -> ExperimentDetail:
        # 旧入口仍可为调用方一次性保存 v1 并启动，全程共用新 Run 的创建事务。
        config_data = ExperimentConfigSave(
            dataset_id=dataset_id, **data.model_dump(exclude={"execution_config", "metadata"}),
            **data.execution_config.model_dump(),
        )
        async with self.database.transaction() as db:
            await locked_user(db, owner_id, auth_version)
            config = await insert_config(db, owner_id, await config_values(db, owner_id, config_data))
            result = await self._create_run(db, config, data.dataset_version_id, metadata=data.metadata)
        await self._notify_created(config_data.runner_id, result.experiment_id)
        return result

    async def start_run(self, owner_id: int, auth_version: int, config_id: int, data: ExperimentRunCreate, *,
                        runner_id: str | None = None,
                        check_local: Callable[[str, int], None] | None = None) -> ExperimentDetail:
        async with self.database.transaction() as db:
            await locked_user(db, owner_id, auth_version)
            config = await db.scalar(select(ExperimentConfig).where(
                ExperimentConfig.id == config_id, ExperimentConfig.user_id == owner_id,
            ))
            if config is None:
                raise APIError(404, "experiment_config_not_found", "实验配置不存在")
            if runner_id is not None and runner_id != config.runner_id:
                raise APIError(422, "runner_id_mismatch", "路径中的 Runner 与配置不一致")
            if config.dataset_version_id is not None and config.dataset_version_id != data.dataset_version_id:
                raise APIError(422, "dataset_version_mismatch", "提交版本与配置固定的数据集版本不一致")
            runner_id = config.runner_id
            result = await self._create_run(db, config, data.dataset_version_id, example_ids=data.example_ids,
                                            check_local=check_local)
        await self._notify_created(runner_id, result.experiment_id)
        return result

    async def _notify_created(self, runner_id: str, experiment_id: int) -> None:
        if self.on_created is not None:
            await self.on_created(runner_id, experiment_id)

    async def _create_run(self, db: AsyncSession, config: ExperimentConfig, version_id: int | None, *,
                          example_ids: list[int] | None = None, metadata: dict | None = None,
                          check_local: Callable[[str, int], None] | None = None) -> ExperimentDetail:
        await require_owned_dataset(db, config.user_id, config.dataset_id, lock=True)
        versions = select(DatasetVersion.id).where(DatasetVersion.dataset_id == config.dataset_id)
        if version_id is not None:
            versions = versions.where(DatasetVersion.id == version_id)
        version_id = await db.scalar(versions.order_by(DatasetVersion.id.desc()).limit(1).with_for_update(read=True))
        if version_id is None:
            raise APIError(404, "dataset_version_not_found", "数据集版本不存在")

        runner = await require_runner(db, config.user_id, config.runner_id)
        if not runner.enabled:
            raise APIError(409, "runner_disabled", "Runner 已禁用")
        connection = await self.connections.read_current(config.runner_id)
        if connection is None:
            raise APIError(409, "runner_offline", "请先连接实验指定的 Runner")
        if config.stream_output and not {"http_json", "http_sse"}.issubset(connection.capabilities):
            raise APIError(409, "runner_streaming_unsupported", "当前 Runner 不支持流式执行，请升级后重连")
        if check_local is not None:
            check_local(config.runner_id, config.user_id)

        max_examples = MAX_EXPERIMENT_JOBS // config.repetitions
        snapshot = dataset_snapshot(config.dataset_id, version_id).subquery()
        query = select(snapshot.c.dataset_example_id, snapshot.c.revision_id)
        if example_ids is not None:
            if len(example_ids) > max_examples:
                raise APIError(422, "experiment_job_limit_exceeded", "实验 Job 数量超过单次创建上限")
            query = query.where(snapshot.c.dataset_example_id.in_(example_ids))
        rows = (await db.execute(query.order_by(snapshot.c.dataset_example_id).limit(max_examples + 1))).all()
        if example_ids is not None and len(rows) != len(example_ids):
            raise APIError(422, "invalid_experiment_examples", "部分 Example 不属于该数据集版本或已删除")
        if not rows:
            raise APIError(422, "empty_experiment_dataset", "数据集版本没有有效样本")
        if len(rows) > max_examples:
            raise APIError(422, "experiment_job_limit_exceeded", "实验 Job 数量超过单次创建上限")

        execution_config = {name: getattr(config, name) for name in SavedExecutionConfig.__annotations__}
        if config.evaluators:
            execution_config["evaluators"] = config.evaluators
        experiment = Experiment(experiment_config=config, user_id=config.user_id, dataset_id=config.dataset_id,
                                dataset_version_id=version_id, name=config.name, description=config.description,
                                repetitions=config.repetitions, status="pending", metadata_=metadata or {},
                                execution_config=execution_config)
        db.add(experiment)
        await db.flush()
        await db.execute(insert(ExperimentDatasetExample), [
            {"experiment_id": experiment.id, "dataset_example_id": example_id,
             "dataset_example_revision_id": revision_id}
            for example_id, revision_id in rows
        ])
        await db.execute(insert(Job), [
            {"experiment_id": experiment.id, "dataset_example_id": example_id,
             "repetition_number": number, "status": "queued"}
            for example_id, _ in rows for number in range(1, config.repetitions + 1)
        ])
        count = len(rows) * config.repetitions
        return _detail(experiment, ExperimentDetailProgress(example_count=len(rows), job_count=count, queued=count))

    @staticmethod
    async def _progress(db: AsyncSession, experiment_ids: list[int], *,
                        evaluator_names: list[str] | None = None) -> dict[int, ExperimentProgress]:
        if not experiment_ids:
            return {}
        snapshots = ExperimentDatasetExample
        example_counts = {experiment_id: count for experiment_id, count in (await db.execute(
            select(snapshots.experiment_id, func.count()).where(snapshots.experiment_id.in_(experiment_ids))
            .group_by(snapshots.experiment_id)
        )).all()}
        statuses = {experiment_id: {} for experiment_id in experiment_ids}
        scores = {}
        jobs = select(Job.experiment_id, Job.status).where(Job.experiment_id.in_(experiment_ids))
        if evaluator_names:
            # Job 成功数和已保存评分在同一条 SQL 中读取；按 Job 去重以免多个评分放大 Job 计数。
            jobs = jobs.outerjoin(JobEvaluation, and_(
                JobEvaluation.experiment_run_id == Job.id, Job.status == "succeeded",
                JobEvaluation.name.in_(evaluator_names),
            )).add_columns(func.count(Job.id.distinct()), func.count(JobEvaluation.id), func.count(JobEvaluation.error))
        else:
            jobs = jobs.add_columns(func.count())
        for experiment_id, status, count, *score_counts in await db.execute(
            jobs.group_by(Job.experiment_id, Job.status)
        ):
            statuses[experiment_id][status] = count
            if score_counts and status == "succeeded":
                scores[experiment_id] = score_counts

        progress = {}
        for experiment_id, counts in statuses.items():
            fields = {status: counts.get(status, 0) for status in JOB_STATUSES}
            fields.update(example_count=example_counts.get(experiment_id, 0), job_count=sum(counts.values()))
            if evaluator_names is None:
                progress[experiment_id] = ExperimentProgress(**fields)
            else:
                completed, errors = scores.get(experiment_id, (0, 0))
                progress[experiment_id] = ExperimentDetailProgress(**fields, evaluations=EvaluationProgress(
                    expected=fields["succeeded"] * len(evaluator_names), completed=completed, errors=errors,
                ))
        return progress

    async def _get_detail(self, db: AsyncSession, experiment: Experiment) -> ExperimentDetail:
        names = _evaluator_names(experiment.execution_config)
        progress = (await self._progress(db, [experiment.id], evaluator_names=names))[experiment.id]
        return _detail(experiment, progress)

    async def list(self, owner_id: int, dataset_id: int, page: int, pagesize: int) -> ExperimentPage:
        async with self.database.transaction() as db:
            await require_owned_dataset(db, owner_id, dataset_id)
            query = select(Experiment).where(Experiment.dataset_id == dataset_id, Experiment.user_id == owner_id)
            return await self._list_runs(db, query, page, pagesize)

    async def list_runs(self, owner_id: int, page: int, pagesize: int, *, group_id: UUID | None = None,
                        version: int | None = None, status: ExperimentStatus | None = None,
                        dataset_id: int | None = None) -> ExperimentPage:
        query = select(Experiment).where(Experiment.user_id == owner_id)
        if group_id is not None or version is not None:
            query = query.join(Experiment.experiment_config)
        if group_id is not None:
            query = query.where(ExperimentConfig.config_group_id == group_id)
        if version is not None:
            query = query.where(ExperimentConfig.version == version)
        if status is not None:
            query = query.where(Experiment.status == status)
        if dataset_id is not None:
            query = query.where(Experiment.dataset_id == dataset_id)
        async with self.database.transaction() as db:
            if group_id is not None:
                await require_config_group(db, owner_id, group_id)
            return await self._list_runs(db, query, page, pagesize)

    async def _list_runs(self, db: AsyncSession, query, page: int, pagesize: int) -> ExperimentPage:
        total = await db.scalar(query.with_only_columns(func.count(), maintain_column_froms=True))
        experiments = (await db.scalars(query
            .options(load_only(*(getattr(Experiment, name) for name in SUMMARY_FIELDS)), CONFIG_IDENTITY)
            .order_by(Experiment.created_at.desc(), Experiment.id.desc())
            .offset((page - 1) * pagesize).limit(pagesize))).all()
        progress = await self._progress(db, [row.id for row in experiments])
        return ExperimentPage(items=[ExperimentSummary(**_summary_fields(row, progress[row.id]))
                                     for row in experiments], page=page, pagesize=pagesize, total=total)

    async def compare_runs(self, owner_id: int, baseline_run_id: int,
                           candidate_run_id: int) -> ExperimentComparisonSummary:
        async with self.database.transaction() as db:
            baseline, candidate = await self.require_comparison_runs(db, owner_id, baseline_run_id, candidate_run_id)
            pairs = comparison_pairs(baseline.id, candidate.id)
            progress = await self._progress(db, [baseline.id, candidate.id])
            examples = await comparison_example_coverage(db, pairs)
            executions, succeeded_pairs, duration = await comparison_execution_summary(db, pairs)
            metrics = await comparison_metrics(db, pairs, baseline.execution_config, candidate.execution_config)
            return ExperimentComparisonSummary(
                baseline=ExperimentSummary(**_summary_fields(baseline, progress[baseline.id])),
                candidate=ExperimentSummary(**_summary_fields(candidate, progress[candidate.id])),
                examples=examples, executions=executions, succeeded_pairs=succeeded_pairs,
                duration_ms=duration, metrics=metrics,
            )

    async def list_comparison_samples(self, owner_id: int, baseline_run_id: int, candidate_run_id: int, *,
                                      metric_key: str | None, change: ExperimentComparisonSampleFilter,
                                      page: int, pagesize: int) -> ExperimentComparisonSamplePage:
        async with self.database.transaction() as db:
            baseline, candidate = await self.require_comparison_runs(db, owner_id, baseline_run_id, candidate_run_id)
            return await comparison_sample_page(
                db, comparison_pairs(baseline.id, candidate.id), baseline.execution_config, candidate.execution_config,
                metric_key=metric_key, change=change, page=page, pagesize=pagesize,
            )

    async def get_comparison_sample(self, owner_id: int, baseline_run_id: int, candidate_run_id: int, *,
                                    example_id: int, repetition_number: int) -> ExperimentComparisonSampleDetail:
        async with self.database.transaction() as db:
            baseline, candidate = await self.require_comparison_runs(db, owner_id, baseline_run_id, candidate_run_id)
            pairs = comparison_pairs(baseline.id, candidate.id, sample_key=(example_id, repetition_number))
            pair = await get_comparison_pair(db, pairs)
            if pair is None:
                raise APIError(404, "comparison_sample_not_found", "两个 Run 均无这次样本执行")

            job_pks = [job_pk for job_pk in (pair.baseline_job_pk, pair.candidate_job_pk) if job_pk is not None]
            jobs = (await db.execute(select(*JOB_EXECUTION_COLUMNS, Job.experiment_id).where(Job.id.in_(job_pks)))).all()
            names = {run.id: _evaluator_names(run.execution_config) for run in (baseline, candidate)}
            evaluations = await _job_evaluations(db, {job.id: names[job.experiment_id]
                                                       for job in jobs if job.status == "succeeded"})
            revision_ids = {revision_id for revision_id in (pair.baseline_revision_id, pair.candidate_revision_id)
                            if revision_id is not None}
            snapshots = {}
            if revision_ids:
                revision = DatasetExampleRevision
                for row in await db.execute(select(revision.id.label("revision_id"), *SAMPLE_SNAPSHOT_COLUMNS)
                                            .where(revision.id.in_(revision_ids))):
                    snapshots[row.revision_id] = ExperimentComparisonSampleSnapshot(**row._mapping)
            shared = snapshots.get(pair.baseline_revision_id) if pair.alignment == "matched" else None
            revisions_by_job = {
                pair.baseline_job_pk: pair.baseline_revision_id, pair.candidate_job_pk: pair.candidate_revision_id,
            }
            executions = {job.id: ExperimentComparisonSampleExecution(
                **_job_execution_fields(job, names[job.experiment_id], evaluations.get(job.id, [])),
                sample=None if shared is not None else snapshots.get(revisions_by_job[job.id]),
            ) for job in jobs}
            return ExperimentComparisonSampleDetail(
                example_id=example_id, repetition_number=repetition_number, alignment=pair.alignment, shared_sample=shared,
                baseline=executions.get(pair.baseline_job_pk), candidate=executions.get(pair.candidate_job_pk),
            )

    @staticmethod
    async def require_comparison_runs(db: AsyncSession, owner_id: int, baseline_run_id: int,
                                     candidate_run_id: int) -> tuple[Experiment, Experiment]:
        if baseline_run_id == candidate_run_id:
            raise APIError(422, "same_experiment_runs", "请选择两个不同的 Run")
        rows = await db.scalars(select(Experiment)
            .options(load_only(*(getattr(Experiment, name) for name in SUMMARY_FIELDS), Experiment.execution_config),
                     CONFIG_IDENTITY)
            .where(Experiment.id.in_((baseline_run_id, candidate_run_id)), Experiment.user_id == owner_id))
        runs = {row.id: row for row in rows}
        if len(runs) != 2:
            raise APIError(404, "experiment_not_found", "实验不存在")
        baseline, candidate = runs[baseline_run_id], runs[candidate_run_id]
        if baseline.dataset_id != candidate.dataset_id:
            raise APIError(422, "comparison_dataset_mismatch", "仅支持对比同一数据集的 Run")
        if baseline.status != "completed" or candidate.status != "completed":
            raise APIError(409, "comparison_run_not_completed", "仅支持对比已完成的 Run")
        return baseline, candidate

    async def get(self, owner_id: int, experiment_id: int) -> ExperimentDetail:
        async with self.database.transaction() as db:
            experiment = await db.scalar(select(Experiment).options(CONFIG_IDENTITY).where(
                Experiment.id == experiment_id, Experiment.user_id == owner_id,
            ))
            if experiment is None:
                raise APIError(404, "experiment_not_found", "实验不存在")
            return await self._get_detail(db, experiment)

    async def list_jobs(self, owner_id: int, experiment_id: int, page: int, pagesize: int,
                        status: JobStatus | None) -> JobPage:
        async with self.database.transaction() as db:
            names = _evaluator_names(await _owned_execution_config(db, owner_id, experiment_id))
            scope = [Job.experiment_id == experiment_id]
            if status is not None:
                scope.append(Job.status == status)
            total = await db.scalar(select(func.count()).select_from(Job).where(*scope))
            offset = (page - 1) * pagesize
            if offset >= total:
                return JobPage(items=[], page=page, pagesize=pagesize, total=total)
            jobs = (select(*JOB_SUMMARY_COLUMNS).where(*scope).order_by(Job.id)
                    .offset(offset).limit(pagesize).subquery())
            query = select(*jobs.c)
            if names:
                # 先截取当前页，再关联评分；同一条语句内读取 Job 状态和评分计数。
                query = (query.outerjoin(JobEvaluation, and_(
                    JobEvaluation.experiment_run_id == jobs.c.id, jobs.c.status == "succeeded",
                    JobEvaluation.name.in_(names),
                )).add_columns(func.count(JobEvaluation.id).label("completed"),
                               func.count(JobEvaluation.error).label("errors")).group_by(*jobs.c))
            else:
                query = query.add_columns(literal(0).label("completed"), literal(0).label("errors"))
            rows = await db.execute(query.order_by(jobs.c.id))
            items = [JobSummary(**_job_summary(row, len(names), row.completed, row.errors)) for row in rows]
            return JobPage(items=items, page=page, pagesize=pagesize, total=total)

    async def job_preview_state(self, owner_id: int, experiment_id: int, job_id: str) -> tuple[str, str | None]:
        async with self.database.transaction() as db:
            row = (await db.execute(select(Job.status, Experiment.execution_config)
                .join(Experiment, Experiment.id == Job.experiment_id)
                .where(Job.job_id == job_id, Experiment.id == experiment_id, Experiment.user_id == owner_id)
            )).one_or_none()
        if row is None:
            raise APIError(404, "job_not_found", "Job 不存在")
        status, config = row
        runner_id = config.get("runner_id")
        return status, runner_id if config.get("stream_output") is True and isinstance(runner_id, str) else None

    async def get_job(self, owner_id: int, experiment_id: int, job_id: str) -> JobDetail:
        async with self.database.transaction() as db:
            names = _evaluator_names(await _owned_execution_config(db, owner_id, experiment_id))
            snapshot, revision = ExperimentDatasetExample, DatasetExampleRevision
            row = (await db.execute(select(*JOB_EXECUTION_COLUMNS, *SAMPLE_SNAPSHOT_COLUMNS)
                .select_from(Job).join(snapshot, and_(snapshot.experiment_id == Job.experiment_id,
                                                  snapshot.dataset_example_id == Job.dataset_example_id))
                .join(revision, revision.id == snapshot.dataset_example_revision_id)
                .where(Job.experiment_id == experiment_id, Job.job_id == job_id))).one_or_none()
            if row is None:
                raise APIError(404, "job_not_found", "Job 不存在")

            evaluations = []
            if row.status == "succeeded":
                evaluations = (await _job_evaluations(db, {row.id: names})).get(row.id, [])
            return JobDetail(
                **_job_execution_fields(row, names, evaluations), input=row.input, reference=row.reference,
                metadata=row.metadata,
            )

    async def cancel(self, owner_id: int, auth_version: int, experiment_id: int) -> ExperimentDetail:
        async with self.database.transaction() as db:
            await locked_user(db, owner_id, auth_version)
            scope = (Experiment.id == experiment_id, Experiment.user_id == owner_id)
            config = await _owned_execution_config(db, owner_id, experiment_id)
            # 先锁 Runner，再读取并锁定实验。离线或停用的 Runner 也可以取消。
            runner_id = config.get("runner_id")
            if isinstance(runner_id, str):
                await db.scalar(select(Runner.runner_id).where(
                    Runner.runner_id == runner_id, Runner.owner_user_id == owner_id,
                ).with_for_update())
            experiment = await db.scalar(select(Experiment).options(CONFIG_IDENTITY).where(*scope).with_for_update())
            if experiment is None:
                raise APIError(404, "experiment_not_found", "实验不存在")
            cancelling = experiment.status in {"pending", "running", "cancelling"}
            if cancelling:
                now = datetime.now(timezone.utc)
                experiment.status = "cancelling"
                jobs = select(Job.id).where(Job.experiment_id == experiment_id)
                await db.execute(update(Job).where(
                    Job.experiment_id == experiment_id, Job.status == "queued",
                ).values(status="cancelled", output={"task_output": None}, end_time=now))
                await db.execute(update(RunnerAttempt).where(
                    RunnerAttempt.experiment_run_id.in_(jobs), RunnerAttempt.status.in_(ACTIVE),
                    RunnerAttempt.cancel_requested_at.is_(None),
                ).values(cancel_requested_at=now, cancel_reason="user_requested"))
                await settle_experiment(db, experiment)
                await db.flush()
                await db.refresh(experiment, ["updated_at"])
            result = await self._get_detail(db, experiment)
        if cancelling and isinstance(runner_id, str) and self.on_cancelled is not None:
            await self.on_cancelled(runner_id, experiment_id, result.status)
        return result
