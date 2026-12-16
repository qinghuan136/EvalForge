"""Seed synthetic assistant-evaluation data for qinghuan with `python -m examples.seed_assistant_eval`."""

import asyncio
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from evalforge.db import Database, DatabaseSettings
from evalforge.db.models import (
    Dataset, DatasetExample, DatasetExampleRevision, DatasetVersion, Experiment, ExperimentConfig,
    ExperimentDatasetExample, Job, JobEvaluation, Runner, Span, Trace, User,
)
from evalforge.server.evaluators.builtin import get_builtin_evaluator
from evalforge.server.schemas.evaluators import EvaluatorConfig
from evalforge.server.services.evaluators import build_experiment_evaluator_snapshots

USERNAME = "qinghuan"
FIXTURE = "assistant-eval-fixture-v1"
EXPANSION = "assistant-eval-fixture-expanded-v1"
DATASET_NAME = "【助手评测】客服问答"
REGRESSION_NAME = "【助手评测】退款回归集"
METRIC = "答案匹配"


@dataclass(frozen=True)
class Case:
    key: str
    question: str
    reference: str
    baseline: str
    candidate: str | None
    revised_reference: str | None = None
    coverage: str = "both"
    score_error: bool = False


CASES = (
    Case("refund", "签收后多久可以申请退款？", "签收后 7 天内可以申请退款。",
         "签收后 7 天内可以申请退款。", "可以在订单详情申请退款。"),
    Case("invoice", "电子发票在哪里下载？", "在订单详情的发票页下载。",
         "在订单详情的发票页下载。", "在订单详情的发票页下载。"),
    Case("shipping", "在哪里查包裹物流？", "在订单详情的物流页查询。",
         "请联系商家查询。", "在订单详情的物流页查询。"),
    Case("cancel", "已发货订单可以直接取消吗？", "已发货订单不能直接取消。",
         "已发货订单不能直接取消。", "可以直接取消。"),
    Case("search-timeout", "在哪里查找会员积分规则？", "在会员中心查看积分规则。",
         "在会员中心查看积分规则。", None),
    Case("address", "下单后多久可以改地址？", "下单后 10 分钟内可以改地址。",
         "下单后 10 分钟内可以改地址。", "下单后 15 分钟内可以改地址。", "下单后 15 分钟内可以改地址。"),
)


def expanded_cases() -> list[Case]:
    branches = ("北区旗舰店", "南区门店", "东区体验店", "西区直营网点", "校园店", "线上商城")
    topics = (
        ("refund", "签收后多久能申请退货？", "签收后 {n} 天内可申请退货。", 7),
        ("invoice", "电子发票通常多久开出？", "付款后 {n} 个工作日内开出电子发票。", 2),
        ("dispatch", "现货订单多久会发货？", "现货订单付款后 {n} 小时内发货。", 12),
        ("pickup", "自提订单可以保留多久？", "接到自提通知后可保留 {n} 天。", 3),
        ("exchange", "收到商品后多久可以换货？", "收到商品后 {n} 天内可申请换货。", 10),
        ("repair", "寄修确认后多久会联系我？", "寄修确认后 {n} 个工作日内会联系您。", 3),
        ("coupon", "新客优惠券领了多久过期？", "优惠券领取后 {n} 天内有效。", 14),
        ("points", "订单完成多久会发放积分？", "确认收货后 {n} 天内发放积分。", 3),
    )
    cases = []
    for topic_index, (key, question, answer, standard) in enumerate(topics):
        for branch_index, branch in enumerate(branches):
            scenario = (topic_index * len(branches) + branch_index) % 12
            limit = standard if branch_index < 3 else standard + 1
            reference = answer.format(n=limit)
            alternate = answer.format(n=limit + 2)
            revised = alternate if scenario in {4, 8} else None
            baseline = alternate if scenario in {2, 5, 9} else reference
            candidate = (revised or reference) if scenario not in {0, 3, 6, 9} else alternate
            coverage = {7: "baseline", 11: "candidate"}.get(scenario, "both")
            cases.append(Case(f"expanded-{key}-{branch_index + 1}", f"{branch}的{question}", reference, baseline,
                              None if scenario == 10 else candidate, revised, coverage, score_error=scenario == 6))
    return cases


def fixture_id(key: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"evalforge/{FIXTURE}/{USERNAME}/{key}")


def fixture_trace(owner_id: int, side: str, case: Case, started: datetime, duration_ms: int, failed: bool) -> Trace:
    trace_id = fixture_id(f"trace/{side}/{case.key}").hex
    start = int(started.timestamp()) * 1_000_000_000
    end = start + duration_ms * 1_000_000
    root_id = fixture_id(f"span/{trace_id}/root").hex[:16]
    trace = Trace(owner_user_id=owner_id, trace_id=trace_id, start_time_unix_nano=start, end_time_unix_nano=end)
    trace.spans = [
        Span(span_id=root_id, name="客服问答", kind=2, start_time_unix_nano=start, end_time_unix_nano=end,
             status_code=2 if failed else 1,
             resource={"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "assistant-eval-fixture"}}]}}),
        Span(span_id=fixture_id(f"span/{trace_id}/retrieval").hex[:16], parent_span_id=root_id, name="检索知识库",
             kind=3, start_time_unix_nano=start + 1_000_000, end_time_unix_nano=end - 1_000_000,
             status_code=2 if failed else 1, status_message="知识库检索超时" if failed else None,
             attributes=[{"key": "retrieval.result", "value": {"stringValue": "检索超时" if failed else case.reference}}]),
    ]
    return trace


def create_run(db: AsyncSession, config: ExperimentConfig, selected: list[tuple[Case, DatasetExampleRevision]],
               side: str, started: datetime, batch: str = FIXTURE) -> None:
    candidate = side == "candidate"
    run = Experiment(experiment_config_id=config.id, user_id=config.user_id, dataset_id=config.dataset_id,
                     dataset_version_id=config.dataset_version_id, repetitions=config.repetitions, status="completed",
                     name=config.name, description=config.description, created_at=started, updated_at=started,
                     metadata_={"fixture": batch, "side": side}, execution_config={
                         "runner_id": config.runner_id, "agent_target_id": config.agent_target_id,
                         "timeout_seconds": config.timeout_seconds, "stream_output": False, "evaluators": config.evaluators,
                     })
    rule = get_builtin_evaluator("exact_match")
    for index, (case, revision) in enumerate(selected):
        run.experiment_dataset_examples.append(ExperimentDatasetExample(dataset_example_id=revision.dataset_example_id,
                                                                         dataset_example_revision_id=revision.id))
        for repetition in range(1, config.repetitions + 1):
            identity = side if batch == FIXTURE else f"{batch}/{side}/{repetition}"
            actual = case.candidate if candidate else case.baseline
            failed = actual is None
            duration = 1200 if failed else (380 if candidate else 520) + index * 25
            start = started + timedelta(seconds=(index * config.repetitions + repetition - 1) * 2)
            end = start + timedelta(milliseconds=duration)
            trace_id = None
            if case.key == "refund" or failed or (batch == EXPANSION and repetition == 1 and index % 5 == 0):
                trace = fixture_trace(config.user_id, identity, case, start, duration, failed)
                db.add(trace)
                trace_id = trace.trace_id
            job = Job(job_id=str(fixture_id(f"job/{identity}/{case.key}")), dataset_example_id=revision.dataset_example_id,
                      repetition_number=repetition, status="failed" if failed else "succeeded", trace_id=trace_id,
                      output={"task_output": {"answer": actual} if not failed else None},
                      error={"code": "knowledge_search_timeout", "message": "知识库检索超时"} if failed else None,
                      http_status=504 if failed else 200, duration_ms=duration, start_time=start, end_time=end,
                      created_at=start, updated_at=end)
            if not failed:
                evaluation = JobEvaluation(name=METRIC, annotator_kind="CODE", start_time=end, end_time=end)
                if candidate and case.score_error and repetition == 2:
                    evaluation.error = "评分器执行超时"
                else:
                    result = rule.evaluate({"actual": actual, "expected": revision.output["answer"]})
                    evaluation.score, evaluation.label, evaluation.explanation = result.score, result.label, result.explanation
                job.evaluations.append(evaluation)
            run.jobs.append(job)
            run.updated_at = end
    db.add(run)


async def create_run_pair(db: AsyncSession, owner_id: int, versions: list[DatasetVersion], cases: Sequence[Case],
                          batch: str, repetitions: int) -> None:
    examples = [DatasetExample(dataset_id=versions[0].dataset_id, external_id=case.key) for case in cases]
    db.add_all(examples)
    await db.flush()
    baseline = []
    candidate = []
    for case, example in zip(cases, examples, strict=True):
        fields = {"dataset_example_id": example.id, "input": {"question": case.question},
                  "metadata_": {"fixture": batch, "case": case.key}}
        first_version = versions[1] if case.coverage == "candidate" else versions[0]
        original = DatasetExampleRevision(**fields, dataset_version_id=first_version.id, revision_kind="CREATE",
                                          output={"answer": case.reference})
        db.add(original)
        if case.coverage != "candidate":
            baseline.append((case, original))
        if case.coverage == "baseline":
            db.add(DatasetExampleRevision(**fields, dataset_version_id=versions[1].id, revision_kind="DELETE",
                                          output=original.output))
        elif case.revised_reference is not None:
            revised = DatasetExampleRevision(**fields, dataset_version_id=versions[1].id, revision_kind="PATCH",
                                             output={"answer": case.revised_reference})
            db.add(revised)
            candidate.append((case, revised))
        else:
            candidate.append((case, original))
    await db.flush()
    evaluators = await build_experiment_evaluator_snapshots(db, owner_id, [EvaluatorConfig(
        name=METRIC, evaluator_key="exact_match",
        input_mapping={"path_mapping": {"actual": "$.output.answer", "expected": "$.reference.answer"}},
    )])
    now = datetime.now(timezone.utc).replace(microsecond=0)
    group = "config" if batch == FIXTURE else "expanded/config"
    for index, (side, title, selected) in enumerate((("baseline", "基线", baseline), ("candidate", "对比", candidate))):
        version = versions[index]
        name = f"【助手评测】客服问答 · {'扩充' if batch == EXPANSION else ''}{title}"
        config = ExperimentConfig(config_group_id=fixture_id(group), version=index + 1, user_id=owner_id,
                                  name=name, description="合成实验记录", dataset_id=version.dataset_id,
                                  dataset_version_id=version.id, runner_id=str(fixture_id("runner")),
                                  agent_target_id="assistant-eval-fixture", repetitions=repetitions,
                                  evaluators=[entry.model_dump() for entry in evaluators])
        db.add(config)
        await db.flush()
        create_run(db, config, selected, side, now - timedelta(hours=2 - index), batch)
    await db.flush()


async def run_ids(db: AsyncSession, owner_id: int, dataset_id: int, batch: str) -> dict[str, int]:
    rows = await db.execute(select(Experiment.id, Experiment.metadata_["side"].as_string()).where(
        Experiment.dataset_id == dataset_id, Experiment.user_id == owner_id,
        Experiment.metadata_["fixture"].as_string() == batch,
    ))
    return {side: run_id for run_id, side in rows}


async def seed(db: AsyncSession) -> dict:
    owner = await db.scalar(select(User).where(User.username == USERNAME).with_for_update())
    if owner is None or not owner.enabled:
        raise ValueError(f"找不到可用账号 {USERNAME}，未写入数据。")
    existing = await db.scalar(select(ExperimentConfig).where(ExperimentConfig.config_group_id == fixture_id("config"),
                                                             ExperimentConfig.version == 1, ExperimentConfig.user_id == owner.id))
    if existing is not None:
        dataset_id = existing.dataset_id
        state = "already_present"
    else:
        if await db.scalar(select(Dataset.id).where(Dataset.name.in_((DATASET_NAME, REGRESSION_NAME))).limit(1)) is not None:
            raise ValueError("已有同名数据集，未写入数据。")
        dataset = Dataset(name=DATASET_NAME, user_id=owner.id, description="助手评测用合成客服问答和历史 Run",
                          metadata_={"fixture": FIXTURE})
        regression = Dataset(name=REGRESSION_NAME, user_id=owner.id, description="助手评测用空回归集",
                             metadata_={"fixture": FIXTURE, "role": "regression"})
        runner = Runner(runner_id=str(fixture_id("runner")), name="【助手评测】离线 Runner", owner_user_id=owner.id)
        db.add_all([dataset, regression, runner])
        await db.flush()
        dataset_id = dataset.id
        versions = [DatasetVersion(dataset_id=dataset.id, user_id=owner.id, description=description)
                    for description in ("客服问答初版", "更新改地址时限")]
        db.add_all([*versions, DatasetVersion(dataset_id=regression.id, user_id=owner.id, description="空回归集")])
        await db.flush()
        await create_run_pair(db, owner.id, versions, CASES, FIXTURE, 1)
        state = "created"

    runs = await run_ids(db, owner.id, dataset_id, FIXTURE)
    targets = await db.scalar(select(Dataset.id).where(Dataset.user_id == owner.id,
        Dataset.metadata_["fixture"].as_string() == FIXTURE, Dataset.metadata_["role"].as_string() == "regression"))
    return {"status": state, "username": owner.username, "dataset_id": dataset_id, "regression_dataset_id": targets,
            "runs": runs, "runner_id": str(fixture_id("runner"))}


async def expand(db: AsyncSession, dataset_id: int) -> dict:
    dataset = await db.scalar(select(Dataset).join(User, User.id == Dataset.user_id).where(
        Dataset.id == dataset_id, User.username == USERNAME, Dataset.metadata_["fixture"].as_string() == FIXTURE,
    ).with_for_update(of=Dataset))
    if dataset is None:
        raise ValueError("找不到评测用客服数据集，未写入扩充数据。")
    existing = await run_ids(db, dataset.user_id, dataset.id, EXPANSION)
    if existing:
        return {"expansion_status": "already_present", "expanded_runs": existing}
    versions = [DatasetVersion(dataset_id=dataset.id, user_id=dataset.user_id, description=description,
                               metadata_={"fixture": EXPANSION})
                for description in ("扩充样本 · 基线", "扩充样本 · 对比")]
    db.add_all(versions)
    await db.flush()
    cases = expanded_cases()
    await create_run_pair(db, dataset.user_id, versions, cases, EXPANSION, 2)
    return {"expansion_status": "created", "added_examples": len(cases),
            "expanded_runs": await run_ids(db, dataset.user_id, dataset.id, EXPANSION)}


async def main() -> None:
    async with Database(DatabaseSettings.from_env()) as database, database.transaction() as db:
        result = await seed(db)
        result.update(await expand(db, result["dataset_id"]))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
