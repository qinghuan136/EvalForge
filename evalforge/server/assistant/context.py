"""Resolve page references and render the model-facing message context."""

import json
from dataclasses import dataclass, replace
from collections.abc import Awaitable, Callable
from typing import assert_never, get_args

from pydantic_ai.messages import ModelRequest, UserPromptPart
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from evalforge.db.models import DatasetVersion, Experiment, Job, Runner

from ..errors import APIError
from ..evaluators.snekbox import SnekboxClient
from ..schemas.assistant import AssistantDisplayCard
from ..schemas.experiments import ExperimentComparisonScoreChange
from ..schemas.page_context import (
    ComparisonPageContext, DatasetPageContext, ExperimentPageContext, JobPageContext, PageContext,
    ResourcePageContext, RunComparisonPageContext, RunComparisonSamplePageContext, RunnerPageContext,
)
from ..services.code_evaluators import CodeEvaluatorService
from ..services.datasets import DatasetService, require_owned_dataset
from ..services.experiment_comparisons import comparison_pairs, evaluator_snapshots_by_name, get_comparison_pair
from ..services.experiment_configs import ExperimentConfigService
from ..services.experiments import ExperimentService
from ..services.runners import RunnerService
from ..services.traces import TraceQueryService


@dataclass
class AssistantDeps:
    owner_id: int
    experiments: ExperimentService
    runners: RunnerService
    datasets: DatasetService
    traces: TraceQueryService
    auth_version: int
    check_execution: Callable[[], Awaitable[None]]
    display: Callable[[AssistantDisplayCard], Awaitable[None]]
    experiment_configs: ExperimentConfigService
    check_local_runner: Callable[[str, int], None]
    code_evaluators: CodeEvaluatorService
    source_experiment_id: int | None = None
    sandbox: SnekboxClient | None = None


@dataclass(frozen=True)
class PageContextResolution:
    effective_context: PageContext | None = None
    unavailable_type: str | None = None

    def degradation(self) -> dict[str, str] | None:
        if self.unavailable_type is None:
            return None
        return {
            "status": "fallback" if self.effective_context is not None else "unavailable",
            "requested_type": self.unavailable_type,
        }


async def require_accessible_page_context(db: AsyncSession, user_id: int, context: ResourcePageContext) -> None:
    """Check ownership and parent references without loading business data."""
    if isinstance(context, ExperimentPageContext):
        query = select(Experiment.id).where(Experiment.id == context.id, Experiment.user_id == user_id)
        code, message = "experiment_not_found", "实验不存在"
    elif isinstance(context, JobPageContext):
        query = (select(Job.id).join(Experiment, Experiment.id == Job.experiment_id)
                 .where(Job.job_id == context.job_id, Experiment.id == context.experiment_id,
                        Experiment.user_id == user_id))
        code, message = "job_not_found", "Job 不存在"
    elif isinstance(context, DatasetPageContext):
        await require_owned_dataset(db, user_id, context.id)
        if context.version_id is None:
            return
        query = select(DatasetVersion.id).where(
            DatasetVersion.id == context.version_id, DatasetVersion.dataset_id == context.id,
        )
        code, message = "dataset_version_not_found", "数据集版本不存在"
    elif isinstance(context, RunnerPageContext):
        query = select(Runner.runner_id).where(
            Runner.runner_id == context.id, Runner.owner_user_id == user_id, Runner.deleted_at.is_(None),
        )
        code, message = "runner_not_found", "Runner 不存在"
    else:
        assert_never(context)
    if await db.scalar(query) is None:
        raise APIError(404, code, message)


async def _resolve_comparison_context(db: AsyncSession, user_id: int,
                                      context: ComparisonPageContext) -> PageContextResolution:
    try:
        runs = await ExperimentService.require_comparison_runs(db, user_id, context.baseline_run_id,
                                                              context.candidate_run_id)
    except APIError as exc:
        if exc.code in {"same_experiment_runs", "experiment_not_found", "comparison_dataset_mismatch",
                        "comparison_run_not_completed"}:
            return PageContextResolution(unavailable_type=context.type)
        raise

    metric_key = context.metric_key
    if metric_key is not None and not any(metric_key in evaluator_snapshots_by_name(run.execution_config) for run in runs):
        metric_key = None
    change = context.change
    if metric_key is None and change in get_args(ExperimentComparisonScoreChange):
        change = None

    if isinstance(context, RunComparisonSamplePageContext):
        pairs = comparison_pairs(context.baseline_run_id, context.candidate_run_id,
                                 sample_key=(context.example_id, context.repetition_number))
        if await get_comparison_pair(db, pairs) is None:
            page = RunComparisonPageContext(type="run_comparison", baseline_run_id=context.baseline_run_id,
                                            candidate_run_id=context.candidate_run_id, metric_key=metric_key, change=change)
            return PageContextResolution(page, context.type)
    if metric_key != context.metric_key or change != context.change:
        return PageContextResolution(context.model_copy(update={"metric_key": metric_key, "change": change}), context.type)
    return PageContextResolution(context)


async def resolve_page_context(db: AsyncSession, user_id: int, context: PageContext | None) -> PageContextResolution:
    if context is None:
        return PageContextResolution()

    if isinstance(context, (RunComparisonPageContext, RunComparisonSamplePageContext)):
        return await _resolve_comparison_context(db, user_id, context)

    candidates: list[ResourcePageContext] = [context]
    if isinstance(context, JobPageContext):
        candidates.append(ExperimentPageContext(type="experiment", id=context.experiment_id))
    elif isinstance(context, DatasetPageContext) and context.version_id is not None:
        candidates.append(DatasetPageContext(type="dataset", id=context.id))

    for candidate in candidates:
        try:
            await require_accessible_page_context(db, user_id, candidate)
        except APIError as exc:
            if exc.status != 404:
                raise
        else:
            return PageContextResolution(candidate, None if candidate is context else context.type)
    return PageContextResolution(unavailable_type=context.type)


def _context_block(tag: str, context: dict) -> str:
    # Keep resource IDs inside the JSON block.
    payload = json.dumps(context, ensure_ascii=False, separators=(",", ":")).replace("<", r"\u003c")
    return f"<{tag}>{payload}</{tag}>"


def prompt_with_page_context(text: str, context: dict | None) -> str:
    if context is None:
        return text
    return f"{_context_block('page_context', context)}\n\n{text}"


def page_context_instructions(degradation: dict[str, str] | None, effective_context: dict | None) -> str | None:
    if degradation is None:
        return None
    return _context_block("page_context_resolution", {**degradation, "effective_context": effective_context})


def with_user_text(message: ModelRequest, text: str) -> ModelRequest:
    return replace(message, parts=[
        replace(part, content=text) if isinstance(part, UserPromptPart) else part
        for part in message.parts
    ])
