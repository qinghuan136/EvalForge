"""Pair historical Job executions and aggregate only comparable results."""

import json
import math
from typing import get_args

from sqlalchemy import Numeric, Text, and_, case, cast, func, literal, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.selectable import CTE

from evalforge.db.models import DatasetExampleRevision, ExperimentDatasetExample, Job, JobEvaluation

from ..errors import APIError
from ..schemas.experiments import (
    ExperimentComparisonCoverage, ExperimentComparisonMetric, ExperimentComparisonSample, ExperimentComparisonSampleFilter,
    ExperimentComparisonSamplePage, ExperimentComparisonSamplePreview, ExperimentComparisonSampleScore,
    ExperimentComparisonScoreChange, ExperimentComparisonValues,
)

INPUT_PREVIEW_LENGTH = 160


def comparison_pairs(baseline_run_id: int, candidate_run_id: int, *,
                     sample_key: tuple[int, int] | None = None) -> CTE:
    snapshot = ExperimentDatasetExample
    # 每个 Run 在同一样本和重复次数下至多有一个 Job，因此按侧聚合可以保留单边执行。
    columns = {
        "job_pk": Job.id, "revision_id": snapshot.dataset_example_revision_id,
        "status": Job.status, "duration_ms": Job.duration_ms,
    }
    sides = [
        func.max(column).filter(Job.experiment_id == run_id).label(f"{side}_{name}")
        for side, run_id in (("baseline", baseline_run_id), ("candidate", candidate_run_id))
        for name, column in columns.items()
    ]
    query = (select(Job.dataset_example_id.label("example_id"), Job.repetition_number, *sides)
             .select_from(Job).outerjoin(snapshot, and_(snapshot.experiment_id == Job.experiment_id,
                                                       snapshot.dataset_example_id == Job.dataset_example_id))
             .where(Job.experiment_id.in_((baseline_run_id, candidate_run_id))))
    if sample_key is not None:
        example_id, repetition_number = sample_key
        query = query.where(Job.dataset_example_id == example_id, Job.repetition_number == repetition_number)
    return query.group_by(Job.dataset_example_id, Job.repetition_number).cte("comparison_pairs")


def _same_revision(pairs: CTE):
    return pairs.c.baseline_revision_id == pairs.c.candidate_revision_id


def _succeeded_pair(pairs: CTE):
    return and_(_same_revision(pairs), pairs.c.baseline_status == "succeeded", pairs.c.candidate_status == "succeeded")


def _unknown_revision(pairs: CTE):
    return or_(pairs.c.baseline_revision_id.is_(None), pairs.c.candidate_revision_id.is_(None))


def _alignment(pairs: CTE):
    return case(
        (pairs.c.baseline_job_pk.is_(None), "candidate_only"),
        (pairs.c.candidate_job_pk.is_(None), "baseline_only"),
        (_unknown_revision(pairs), "revision_unknown"),
        (~_same_revision(pairs), "revision_changed"),
        else_="matched",
    )


async def get_comparison_pair(db: AsyncSession, pairs: CTE):
    return (await db.execute(select(pairs, _alignment(pairs).label("alignment")))).one_or_none()


def _coverage(pairs: CTE):
    baseline = pairs.c.baseline_job_pk.is_not(None)
    candidate = pairs.c.candidate_job_pk.is_not(None)
    both = and_(baseline, candidate)
    return select(
        func.count().filter(both, _same_revision(pairs)).label("matched"),
        func.count().filter(both, pairs.c.baseline_revision_id != pairs.c.candidate_revision_id).label("revision_changed"),
        func.count().filter(both, _unknown_revision(pairs)).label("revision_unknown"),
        func.count().filter(baseline, ~candidate).label("baseline_only"),
        func.count().filter(candidate, ~baseline).label("candidate_only"),
    ).select_from(pairs)


async def comparison_example_coverage(db: AsyncSession, pairs: CTE) -> ExperimentComparisonCoverage:
    examples = (select(
        pairs.c.example_id, *(func.max(pairs.c[name]).label(name) for name in (
            "baseline_job_pk", "candidate_job_pk", "baseline_revision_id", "candidate_revision_id",
        )),
    ).group_by(pairs.c.example_id).cte("comparison_examples"))
    row = (await db.execute(_coverage(examples))).one()
    return ExperimentComparisonCoverage(**row._mapping)


def _average(column, eligible):
    # PostgreSQL 的浮点累加可能溢出，即使每个评分及其数学平均值都在浮点范围内。
    return func.avg(cast(column, Numeric)).filter(eligible)


def _comparison_values(baseline, candidate, valid_pairs: int) -> ExperimentComparisonValues:
    baseline = float(baseline) if baseline is not None else None
    candidate = float(candidate) if candidate is not None else None
    baseline = baseline if baseline is None or math.isfinite(baseline) else None
    candidate = candidate if candidate is None or math.isfinite(candidate) else None
    delta = candidate - baseline if candidate is not None and baseline is not None else None
    return ExperimentComparisonValues(
        baseline_value=baseline, candidate_value=candidate, valid_pairs=valid_pairs,
        delta=delta if delta is None or math.isfinite(delta) else None,
    )


async def comparison_execution_summary(db: AsyncSession, pairs: CTE) -> tuple[
    ExperimentComparisonCoverage, int, ExperimentComparisonValues,
]:
    succeeded = _succeeded_pair(pairs)
    baseline, candidate = pairs.c.baseline_duration_ms, pairs.c.candidate_duration_ms
    measured = and_(succeeded, baseline.is_not(None), candidate.is_not(None))
    row = (await db.execute(_coverage(pairs).add_columns(
        func.count().filter(succeeded).label("succeeded_pairs"),
        func.count().filter(measured).label("valid_pairs"),
        _average(baseline, measured).label("baseline_mean"),
        _average(candidate, measured).label("candidate_mean"),
    ))).one()
    coverage = ExperimentComparisonCoverage.model_validate(row, from_attributes=True)
    return coverage, row.succeeded_pairs, _comparison_values(row.baseline_mean, row.candidate_mean, row.valid_pairs)


def _metric(name: str, baseline: dict | None, candidate: dict | None) -> ExperimentComparisonMetric:
    if baseline is None or candidate is None:
        return ExperimentComparisonMetric(metric_key=name, reason="baseline_missing" if baseline is None
                                          else "candidate_missing")
    if baseline.get("kind") != candidate.get("kind") or baseline.get("evaluator_key") != candidate.get("evaluator_key"):
        return ExperimentComparisonMetric(metric_key=name, reason="different_evaluator")
    if baseline.get("kind") == "CODE":
        version = baseline.get("code_evaluator_version_id")
        if version is None or version != candidate.get("code_evaluator_version_id"):
            return ExperimentComparisonMetric(metric_key=name, reason="different_configuration")
        return ExperimentComparisonMetric(metric_key=name, value_kind="mean_score")
    if baseline.get("kind") == "LLM":
        version = baseline.get("llm_evaluator_version_id")
        if version is None or version != candidate.get("llm_evaluator_version_id"):
            return ExperimentComparisonMetric(metric_key=name, reason="different_configuration")

    for field in ("input_mapping", "output_configs"):
        # JSON 中 true、1 和 1.0 可能对评分器有不同含义。
        if json.dumps(baseline.get(field), sort_keys=True) != json.dumps(candidate.get(field), sort_keys=True):
            return ExperimentComparisonMetric(metric_key=name, reason="different_configuration")
    output = next((entry for entry in baseline.get("output_configs", []) if entry.get("name") == name), {})
    binary = output.get("type") == "CATEGORICAL" and output.get("values") == [
        {"label": "true", "score": 1.0}, {"label": "false", "score": 0.0},
    ]
    if baseline.get("kind") == "LLM":
        binary = output.get("type") == "CATEGORICAL" and {entry.get("score") for entry in output.get("values", [])} == {0, 1}
    direction = output.get("optimization_direction")
    return ExperimentComparisonMetric(metric_key=name, value_kind="pass_rate" if binary else "mean_score",
                                      optimization_direction=direction if direction in ("MAXIMIZE", "MINIMIZE") else None)


def evaluator_snapshots_by_name(config: dict) -> dict[str, dict]:
    return {entry["name"]: entry for entry in config.get("evaluators", [])}


def _score_issues(baseline, candidate):
    error = or_(baseline.error.is_not(None), candidate.error.is_not(None))
    missing = and_(~error, or_(baseline.score.is_(None), candidate.score.is_(None)))
    return error, missing


async def comparison_metrics(db: AsyncSession, pairs: CTE, baseline_config: dict,
                             candidate_config: dict) -> list[ExperimentComparisonMetric]:
    baseline, candidate = evaluator_snapshots_by_name(baseline_config), evaluator_snapshots_by_name(candidate_config)
    metrics = {name: _metric(name, baseline.get(name), candidate.get(name))
               for name in dict.fromkeys((*baseline, *candidate))}
    names = [select(literal(name).label("metric_key")) for name, metric in metrics.items() if metric.reason is None]
    if not names:
        return list(metrics.values())

    keys = (union_all(*names) if len(names) > 1 else names[0]).cte("comparison_metrics")
    baseline_score = aliased(JobEvaluation)
    candidate_score = aliased(JobEvaluation)
    baseline_value, candidate_value = baseline_score.score, candidate_score.score
    error, missing = _score_issues(baseline_score, candidate_score)
    valid = and_(~error, ~missing)
    query = (select(
        keys.c.metric_key, func.count().filter(valid).label("valid_pairs"),
        func.count().filter(error).label("error_pairs"),
        func.count().filter(pairs.c.baseline_job_pk.is_not(None), missing).label("missing_pairs"),
        _average(baseline_value, valid).label("baseline_mean"), _average(candidate_value, valid).label("candidate_mean"),
        func.count().filter(valid, candidate_value > baseline_value).label("increased"),
        func.count().filter(valid, candidate_value < baseline_value).label("decreased"),
        func.count().filter(valid, candidate_value == baseline_value).label("unchanged"),
    ).select_from(keys).outerjoin(pairs, _succeeded_pair(pairs))
        .outerjoin(baseline_score, and_(baseline_score.experiment_run_id == pairs.c.baseline_job_pk,
                                       baseline_score.name == keys.c.metric_key))
        .outerjoin(candidate_score, and_(candidate_score.experiment_run_id == pairs.c.candidate_job_pk,
                                        candidate_score.name == keys.c.metric_key))
        .group_by(keys.c.metric_key))

    for row in await db.execute(query):
        metric = metrics[row.metric_key]
        improved, regressed = None, None
        if metric.optimization_direction == "MAXIMIZE":
            improved, regressed = row.increased, row.decreased
        elif metric.optimization_direction == "MINIMIZE":
            improved, regressed = row.decreased, row.increased
        values = _comparison_values(row.baseline_mean, row.candidate_mean, row.valid_pairs)
        metrics[row.metric_key] = metric.model_copy(update={
            **values.model_dump(), "error_pairs": row.error_pairs, "missing_pairs": row.missing_pairs,
            "improved_pairs": improved, "regressed_pairs": regressed, "unchanged_pairs": row.unchanged,
        })
    return list(metrics.values())


def _sample_query(pairs: CTE, baseline: dict | None, candidate: dict | None,
                  metric: ExperimentComparisonMetric | None):
    alignment = _alignment(pairs)
    query = select(pairs, alignment.label("alignment"))
    states = [(alignment != "matched", alignment), (~_succeeded_pair(pairs), "execution_error")]
    default = "matched"
    if metric is not None:
        baseline_score, candidate_score = aliased(JobEvaluation), aliased(JobEvaluation)
        for side, configured, evaluation in (
            ("baseline", baseline is not None, baseline_score), ("candidate", candidate is not None, candidate_score),
        ):
            status = pairs.c[f"{side}_status"]
            query = query.outerjoin(evaluation, and_(
                evaluation.experiment_run_id == pairs.c[f"{side}_job_pk"],
                evaluation.name == metric.metric_key, status == "succeeded", literal(configured),
            )).add_columns(
                and_(literal(configured), status == "succeeded").label(f"{side}_scorable"),
                evaluation.score.label(f"{side}_score"), evaluation.label.label(f"{side}_label"),
                evaluation.error.is_not(None).label(f"{side}_score_error"),
            )
        if metric.reason is not None:
            default = "incomparable"
        else:
            error, missing = _score_issues(baseline_score, candidate_score)
            states.extend([(error, "evaluation_error"), (missing, "missing_score"),
                           (baseline_score.score == candidate_score.score, "unchanged")])
            direction = metric.optimization_direction
            default = "score_changed"
            if direction is not None:
                improved = candidate_score.score > baseline_score.score if direction == "MAXIMIZE" else (
                    candidate_score.score < baseline_score.score
                )
                states.append((improved, "improved"))
                default = "regressed"
    return query.add_columns(case(*states, else_=default).label("change")).subquery()


async def _input_previews(db: AsyncSession, rows) -> dict[int, str]:
    revision_ids = {row._mapping[f"{side}_revision_id"] for row in rows for side in ("baseline", "candidate")}
    revision_ids.discard(None)
    if not revision_ids:
        return {}
    revision = DatasetExampleRevision
    snippet = func.substr(cast(revision.input, Text), 1, INPUT_PREVIEW_LENGTH + 1)
    return {revision_id: text if len(text) <= INPUT_PREVIEW_LENGTH else text[:INPUT_PREVIEW_LENGTH - 1] + "…"
            for revision_id, text in await db.execute(select(revision.id, snippet).where(revision.id.in_(revision_ids)))}


def _sample_preview(row, side: str, previews: dict[int, str]) -> ExperimentComparisonSamplePreview | None:
    values = row._mapping
    status = values[f"{side}_status"]
    if status is None:
        return None
    evaluation = None
    if values.get(f"{side}_scorable"):
        score = values[f"{side}_score"]
        score_status = "error" if values[f"{side}_score_error"] else ("missing" if score is None else "scored")
        evaluation = ExperimentComparisonSampleScore(status=score_status, score=score, label=values[f"{side}_label"])
    revision_id = values[f"{side}_revision_id"]
    return ExperimentComparisonSamplePreview(revision_id=revision_id, input_preview=previews.get(revision_id),
                                             status=status, duration_ms=values[f"{side}_duration_ms"], evaluation=evaluation)


async def comparison_sample_page(db: AsyncSession, pairs: CTE, baseline_config: dict, candidate_config: dict, *,
                                 metric_key: str | None, change: ExperimentComparisonSampleFilter,
                                 page: int, pagesize: int) -> ExperimentComparisonSamplePage:
    baseline, candidate, metric = None, None, None
    if metric_key is not None:
        baseline = evaluator_snapshots_by_name(baseline_config).get(metric_key)
        candidate = evaluator_snapshots_by_name(candidate_config).get(metric_key)
        if baseline is None and candidate is None:
            raise APIError(422, "comparison_metric_not_found", "两个 Run 均未配置该评分项")
        metric = _metric(metric_key, baseline, candidate)
    elif change in get_args(ExperimentComparisonScoreChange):
        raise APIError(422, "comparison_metric_required", "按评分结果筛选时需要指定评分项")

    samples = _sample_query(pairs, baseline, candidate, metric)
    filtered = select(samples)
    if change != "all":
        filtered = filtered.where(samples.c.change == change)
    offset = (page - 1) * pagesize
    total = await db.scalar(filtered.with_only_columns(func.count(), maintain_column_froms=True))
    items = []
    if offset < total:
        rows = (await db.execute(filtered.order_by(samples.c.example_id, samples.c.repetition_number)
                                 .offset(offset).limit(pagesize))).all()
        previews = await _input_previews(db, rows)
        for row in rows:
            delta = None
            if row.change in ("improved", "regressed", "unchanged", "score_changed"):
                delta = _comparison_values(row.baseline_score, row.candidate_score, 1).delta
            items.append(ExperimentComparisonSample(
                example_id=row.example_id, repetition_number=row.repetition_number, alignment=row.alignment,
                change=row.change, delta=delta, baseline=_sample_preview(row, "baseline", previews),
                candidate=_sample_preview(row, "candidate", previews),
            ))
    return ExperimentComparisonSamplePage(items=items, page=page, pagesize=pagesize, total=total,
                                          metric_key=metric_key, metric_reason=metric.reason if metric else None)
