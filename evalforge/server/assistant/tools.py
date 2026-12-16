"""Tools backed by the current user's business services."""

from collections.abc import Awaitable
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, JsonValue, ValidationError
from pydantic_ai import RunContext
from pydantic_core import MISSING
from starlette.concurrency import run_in_threadpool

from ..dataset_import import parse_dataset_upload
from ..errors import APIError
from ..schemas.code_evaluators import (
    CodeEvaluatorContext, CodeEvaluatorCreate, CodeEvaluatorDetail, CodeEvaluatorTestFile,
    EvaluatorDescription, EvaluatorDraftSource, EvaluatorName, RunnableEvaluatorSource,
)
from ..schemas.common import MAX_DB_ID, PositiveDbId, StoredText
from ..schemas.datasets import (
    MAX_DATASET_EXAMPLES, MAX_DATASET_UPLOAD_BYTES, DatasetCreate, DatasetDescription, DatasetExampleCreate,
    DatasetExampleFromJob, DatasetExamplesAppend, DatasetExampleUpdate, DatasetImportOptions, DatasetJSON,
    DatasetName, DatasetUpdate,
)
from ..schemas.evaluators import EvaluatorConfig
from ..schemas.experiments import (
    MAX_EXPERIMENT_JOBS, ExecutionConfig, ExperimentComparisonSampleFilter, ExperimentCreate,
    ExperimentRunCreate, ExperimentStatus, JobStatus,
)
from ..schemas.runners import RunnerName
from ..schemas.assistant import AssistantDisplayCard, AssistantDisplayField
from ..services.code_evaluators import draft_hash
from .context import AssistantDeps

Page = Annotated[int, Field(ge=1, le=MAX_DB_ID)]
PageSize = Annotated[int, Field(ge=1, le=100)]
ResourceId = Annotated[StoredText, Field(min_length=1, max_length=128, pattern=r"\S")]
TraceId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
SpanId = Annotated[str, Field(pattern=r"^[0-9a-f]{16}$")]
ApprovalDescription = Annotated[StoredText, Field(max_length=500)]
DraftHash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def _error(code: str, message: str) -> dict:
    return {"error": {"code": code, "message": message}}


async def _read(result: Awaitable[BaseModel]) -> dict:
    try:
        return (await result).model_dump(mode="json")
    except APIError as exc:
        return _error(exc.code, exc.message)


async def RUNNER_create_runner(ctx: RunContext[AssistantDeps], name: str,
                               approval_description: ApprovalDescription | None = None) -> dict:
    """Create a Runner by name after user approval. Credentials are delivered separately."""
    try:
        data = RunnerName(name=name)
    except ValidationError:
        return _error("invalid_request", "Runner 名称须为 1–100 个字符")
    await ctx.deps.check_execution()
    try:
        result = await ctx.deps.runners.create(ctx.deps.owner_id, ctx.deps.auth_version, data.name)
    except APIError as exc:
        return _error(exc.code, exc.message)
    await ctx.deps.display(AssistantDisplayCard(
        id=f"runner-credential:{ctx.tool_call_id}", tool_call_id=ctx.tool_call_id,
        title="Runner 已创建", description="请保存连接凭证，用于配置本地 Runner。刷新页面后无法再次查看。",
        fields=[
            AssistantDisplayField(label="名称", value=result.runner.name),
            AssistantDisplayField(label="Runner ID", value=result.runner.runner_id),
            AssistantDisplayField(label="连接凭证", value=result.credential.token, sensitive=True),
            AssistantDisplayField(label="凭证有效期", value=result.credential.expires_at.isoformat()),
            AssistantDisplayField(label="连接地址", value=result.connection.websocket_url),
        ],
    ))
    return result.runner.model_dump(mode="json")


async def RUNNER_delete_runner(ctx: RunContext[AssistantDeps], runner_id: ResourceId,
                               approval_description: ApprovalDescription | None = None) -> dict:
    """Delete the specified Runner and revoke its credentials after user approval."""
    await ctx.deps.check_execution()
    try:
        await ctx.deps.runners.delete(ctx.deps.owner_id, ctx.deps.auth_version, runner_id)
    except APIError as exc:
        return _error(exc.code, exc.message)
    return {"runner_id": runner_id, "deleted": True}


async def RUNNER_list_runners(ctx: RunContext[AssistantDeps], page: Page = 1, pagesize: PageSize = 20) -> dict:
    """List the user's Runners and their connection state and capabilities."""
    return await _read(ctx.deps.runners.list(ctx.deps.owner_id, page, pagesize))


async def RUNNER_get_runner_detail(ctx: RunContext[AssistantDeps], runner_id: ResourceId) -> dict:
    """Read a Runner's details and current connection state by Runner ID."""
    return await _read(ctx.deps.runners.get(ctx.deps.owner_id, runner_id))


async def DATASET_import_dataset(
    ctx: RunContext[AssistantDeps], name: str, format: Literal["csv", "jsonl"], content: StoredText,
    description: str | None = None, input_keys: list[str] | None = None,
    output_keys: list[str] | None = None, metadata_keys: list[str] | None = None,
    approval_description: ApprovalDescription | None = None,
) -> dict:
    """Import a dataset after approval. CSV requires input columns; JSONL uses input, output and metadata objects."""
    try:
        options = DatasetImportOptions(name=name, format=format, description=description,
                                       input_keys=input_keys or [], output_keys=output_keys or [],
                                       metadata_keys=metadata_keys or [])
        payload = content.encode("utf-8")
        if len(payload) > MAX_DATASET_UPLOAD_BYTES:
            return _error("dataset_file_too_large", "文件不能超过 5 MiB")
        drafts = await run_in_threadpool(parse_dataset_upload, payload, options)
    except ValidationError:
        return _error("invalid_request", "数据集导入参数不合法")
    except APIError as exc:
        return _error(exc.code, exc.message)
    await ctx.deps.check_execution()
    return await _read(ctx.deps.datasets.import_dataset(ctx.deps.owner_id, ctx.deps.auth_version, options, drafts))


async def DATASET_list_datasets(ctx: RunContext[AssistantDeps], page: Page = 1, pagesize: PageSize = 20) -> dict:
    """List the current user's datasets and their latest versions."""
    return await _read(ctx.deps.datasets.list_datasets(ctx.deps.owner_id, page, pagesize))


async def DATASET_get_dataset_detail(ctx: RunContext[AssistantDeps], dataset_id: PositiveDbId) -> dict:
    """Read one dataset, including metadata and its example count."""
    return await _read(ctx.deps.datasets.get(ctx.deps.owner_id, dataset_id))


async def DATASET_list_examples(ctx: RunContext[AssistantDeps], dataset_id: PositiveDbId,
                                version_id: PositiveDbId | None = None, page: Page = 1, pagesize: PageSize = 20) -> dict:
    """List examples from the specified dataset version, or the latest version when omitted."""
    return await _read(ctx.deps.datasets.list_examples(ctx.deps.owner_id, dataset_id, version_id, page, pagesize))


async def DATASET_list_dataset_versions(ctx: RunContext[AssistantDeps], dataset_id: PositiveDbId,
                                        page: Page = 1, pagesize: PageSize = 20) -> dict:
    """List dataset versions newest first. Pass a returned version ID to DATASET_list_examples to read its snapshot."""
    return await _read(ctx.deps.datasets.list_versions(ctx.deps.owner_id, dataset_id, page, pagesize))


async def DATASET_create_dataset(ctx: RunContext[AssistantDeps], name: DatasetName,
                                 description: DatasetDescription | None = None,
                                 approval_description: ApprovalDescription | None = None) -> dict:
    """Create an empty dataset after approval. Returns dataset_id and latest_version_id."""
    data = DatasetCreate(name=name, description=description)
    await ctx.deps.check_execution()
    return await _read(ctx.deps.datasets.create(ctx.deps.owner_id, ctx.deps.auth_version, data))


async def DATASET_update_dataset(ctx: RunContext[AssistantDeps], dataset_id: PositiveDbId,
                                 name: DatasetName | MISSING = MISSING,
                                 description: DatasetDescription | None | MISSING = MISSING,
                                 approval_description: ApprovalDescription | None = None) -> dict:
    """Rename a dataset or change its description after approval. Omit unchanged fields. Null clears the description."""
    try:
        data = DatasetUpdate.model_validate({key: value for key, value in (
            ("name", name), ("description", description),
        ) if value is not MISSING})
    except ValidationError:
        return _error("invalid_request", "至少提供一个要修改的数据集字段")
    await ctx.deps.check_execution()
    return await _read(ctx.deps.datasets.update_dataset(ctx.deps.owner_id, ctx.deps.auth_version, dataset_id, data))


async def DATASET_append_examples(
    ctx: RunContext[AssistantDeps], dataset_id: PositiveDbId,
    examples: Annotated[list[DatasetExampleCreate], Field(min_length=1, max_length=MAX_DATASET_EXAMPLES)],
    approval_description: ApprovalDescription | None = None,
) -> dict:
    """Append examples after approval in one new dataset version. Each has input, reference output, and optional metadata."""
    data = DatasetExamplesAppend(examples=examples)
    await ctx.deps.check_execution()
    return await _read(ctx.deps.datasets.append_submitted_examples(ctx.deps.owner_id, ctx.deps.auth_version, dataset_id, data))


async def DATASET_append_example_from_job(
    ctx: RunContext[AssistantDeps], dataset_id: PositiveDbId, experiment_id: PositiveDbId, job_id: ResourceId,
    input: DatasetJSON | None = None, output: DatasetJSON | None = None,
    approval_description: ApprovalDescription | None = None,
) -> dict:
    """Copy a Job's frozen input and reference output into the target dataset after approval. Override only fields the
    user wants changed. Null uses the frozen value. The source Run, Job, and Trace are recorded automatically."""
    data = DatasetExampleFromJob(experiment_id=experiment_id, job_id=job_id, input=input, output=output)
    try:
        job = await ctx.deps.experiments.get_job(ctx.deps.owner_id, data.experiment_id, data.job_id)
    except APIError as exc:
        return _error(exc.code, exc.message)
    await ctx.deps.check_execution()
    return await _read(ctx.deps.datasets.append_example_from_job(
        ctx.deps.owner_id, ctx.deps.auth_version, dataset_id, data, job,
    ))


async def DATASET_update_example(ctx: RunContext[AssistantDeps], dataset_id: PositiveDbId, example_id: PositiveDbId,
                                 input: DatasetJSON | MISSING = MISSING, output: DatasetJSON | MISSING = MISSING,
                                 metadata: DatasetJSON | MISSING = MISSING,
                                 approval_description: ApprovalDescription | None = None) -> dict:
    """Replace at least one example field after approval. Omit unchanged fields. Keeps the example ID and creates a version."""
    try:
        data = DatasetExampleUpdate.model_validate({key: value for key, value in (
            ("input", input), ("output", output), ("metadata", metadata),
        ) if value is not MISSING})
    except ValidationError:
        return _error("invalid_request", "至少提供一个要修改的样本字段")
    await ctx.deps.check_execution()
    return await _read(ctx.deps.datasets.revise_example(ctx.deps.owner_id, ctx.deps.auth_version, dataset_id, example_id, data))


async def DATASET_delete_example(ctx: RunContext[AssistantDeps], dataset_id: PositiveDbId, example_id: PositiveDbId,
                                 approval_description: ApprovalDescription | None = None) -> dict:
    """Remove an example from the latest dataset version after approval. Historical versions and Runs retain it."""
    await ctx.deps.check_execution()
    return await _read(ctx.deps.datasets.revise_example(ctx.deps.owner_id, ctx.deps.auth_version, dataset_id, example_id, None))


async def EXPERIMENT_create_experiment(
    ctx: RunContext[AssistantDeps], dataset_id: PositiveDbId, name: str, execution_config: ExecutionConfig,
    dataset_version_id: PositiveDbId, description: str | None = None, repetitions: int = 1,
    metadata: dict[str, JsonValue] | None = None, dataset_evaluator_ids: list[PositiveDbId] | None = None,
    evaluators: list[EvaluatorConfig] | None = None,
    approval_description: ApprovalDescription | None = None,
) -> dict:
    """Legacy standalone experiment entry. Prefer EXPERIMENT_start_run for saved configurations."""
    try:
        data = ExperimentCreate.model_validate({
            "name": name, "execution_config": execution_config, "description": description,
            "repetitions": repetitions, "metadata": metadata or {},
            "dataset_evaluator_ids": dataset_evaluator_ids or [], "evaluators": evaluators or [],
            "dataset_version_id": dataset_version_id,
        })
        examples = await ctx.deps.datasets.list_examples(ctx.deps.owner_id, dataset_id, dataset_version_id, 1, 1)
    except ValidationError:
        return _error("invalid_request", "实验创建参数不合法")
    except APIError as exc:
        return _error(exc.code, exc.message)
    if examples.dataset_version_id is None or not examples.total:
        return _error("empty_experiment_dataset", "数据集版本没有有效样本")
    await ctx.deps.check_execution()
    return await _read(ctx.deps.experiments.create(ctx.deps.owner_id, ctx.deps.auth_version, dataset_id, data))


async def EXPERIMENT_list_configs(ctx: RunContext[AssistantDeps], dataset_id: PositiveDbId | None = None,
                                  page: Page = 1, pagesize: PageSize = 20) -> dict:
    """List the latest saved experiment configurations, optionally by dataset."""
    return await _read(ctx.deps.experiment_configs.list(ctx.deps.owner_id, page, pagesize, dataset_id))


async def EXPERIMENT_list_config_versions(ctx: RunContext[AssistantDeps], group_id: UUID,
                                          page: Page = 1, pagesize: PageSize = 20) -> dict:
    """List saved versions of one experiment configuration group, newest first."""
    return await _read(ctx.deps.experiment_configs.versions(ctx.deps.owner_id, group_id, page, pagesize))


async def EXPERIMENT_start_run(
    ctx: RunContext[AssistantDeps], config_id: PositiveDbId, runner_id: ResourceId, dataset_version_id: PositiveDbId,
    example_ids: Annotated[list[PositiveDbId], Field(min_length=1, max_length=MAX_EXPERIMENT_JOBS)] | None = None,
    approval_description: ApprovalDescription | None = None,
) -> dict:
    """Start a Run after approval. Use the saved configuration row ID and its Runner. Null example_ids runs all."""
    fields = {"dataset_version_id": dataset_version_id}
    if example_ids is not None:
        fields["example_ids"] = example_ids
    try:
        data = ExperimentRunCreate.model_validate(fields)
    except ValidationError:
        return _error("invalid_request", "Run 启动参数不合法")
    await ctx.deps.check_execution()
    return await _read(ctx.deps.experiments.start_run(
        ctx.deps.owner_id, ctx.deps.auth_version, config_id, data, runner_id=runner_id,
        check_local=ctx.deps.check_local_runner,
    ))


async def EXPERIMENT_list_experiments(ctx: RunContext[AssistantDeps], dataset_id: PositiveDbId,
                                      page: Page = 1, pagesize: PageSize = 20) -> dict:
    """List experiments for the selected dataset, with their status and Job counts."""
    return await _read(ctx.deps.experiments.list(ctx.deps.owner_id, dataset_id, page, pagesize))


async def EXPERIMENT_list_runs(
    ctx: RunContext[AssistantDeps], dataset_id: PositiveDbId | None = None, status: ExperimentStatus | None = None,
    group_id: UUID | None = None, page: Page = 1, pagesize: PageSize = 20,
) -> dict:
    """List Runs newest first. For comparison, use status='completed' and choose two from the same dataset.

    Use each item's experiment_id as its Run ID.
    """
    return await _read(ctx.deps.experiments.list_runs(
        ctx.deps.owner_id, page, pagesize, dataset_id=dataset_id, status=status, group_id=group_id,
    ))


async def EXPERIMENT_get_run_comparison_summary(
    ctx: RunContext[AssistantDeps], baseline_run_id: PositiveDbId, candidate_run_id: PositiveDbId,
) -> dict:
    """Compare two distinct, completed Runs from the same dataset.

    Returns sample coverage, paired duration, and per-metric values, counts and comparability.
    Deltas are candidate minus baseline. Check valid_pairs and the metric's optimization direction.
    """
    return await _read(ctx.deps.experiments.compare_runs(ctx.deps.owner_id, baseline_run_id, candidate_run_id))


async def EXPERIMENT_list_run_comparison_samples(
    ctx: RunContext[AssistantDeps], baseline_run_id: PositiveDbId, candidate_run_id: PositiveDbId,
    metric_key: Annotated[StoredText, Field(min_length=1, max_length=100)] | None = None,
    change: ExperimentComparisonSampleFilter = "all", page: Page = 1, pagesize: PageSize = 20,
) -> dict:
    """List paired sample executions with optional metric and change filters.

    Use a metric_key from the comparison summary for score-based filters such as regressed.
    A row is identified by example_id and repetition_number. Start with a small page for investigation.
    """
    return await _read(ctx.deps.experiments.list_comparison_samples(
        ctx.deps.owner_id, baseline_run_id, candidate_run_id, metric_key=metric_key, change=change,
        page=page, pagesize=pagesize,
    ))


async def EXPERIMENT_get_run_comparison_sample_detail(
    ctx: RunContext[AssistantDeps], baseline_run_id: PositiveDbId, candidate_run_id: PositiveDbId,
    example_id: PositiveDbId, repetition_number: PositiveDbId,
) -> dict:
    """Read both sides of one sample execution, using the keys returned by the comparison list.

    Returns frozen input and reference, each side's output, evaluations, errors and trace_id.
    Use TRACE_get_trace_detail and TRACE_get_span_detail to investigate an available Trace ID.
    """
    return await _read(ctx.deps.experiments.get_comparison_sample(
        ctx.deps.owner_id, baseline_run_id, candidate_run_id, example_id=example_id, repetition_number=repetition_number,
    ))


async def EXPERIMENT_get_experiment_detail(ctx: RunContext[AssistantDeps], experiment_id: PositiveDbId) -> dict:
    """Read the experiment's configuration, execution status, Job counts and evaluation progress."""
    result = await _read(ctx.deps.experiments.get(ctx.deps.owner_id, experiment_id))
    if "error" not in result:
        ctx.deps.source_experiment_id = experiment_id
    return result


async def EXPERIMENT_cancel_experiment(ctx: RunContext[AssistantDeps], experiment_id: PositiveDbId,
                                       approval_description: ApprovalDescription | None = None) -> dict:
    """Cancel the entire experiment after user approval, keeping its execution history."""
    await ctx.deps.check_execution()
    return await _read(ctx.deps.experiments.cancel(ctx.deps.owner_id, ctx.deps.auth_version, experiment_id))


async def JOB_list_jobs(ctx: RunContext[AssistantDeps], experiment_id: PositiveDbId, status: JobStatus | None = None,
                        page: Page = 1, pagesize: PageSize = 20) -> dict:
    """List Jobs in an experiment. Optionally filter by execution status."""
    return await _read(ctx.deps.experiments.list_jobs(ctx.deps.owner_id, experiment_id, page, pagesize, status))


async def JOB_get_job_detail(ctx: RunContext[AssistantDeps], experiment_id: PositiveDbId, job_id: ResourceId) -> dict:
    """Read one Job's input, reference, output, errors, evaluation records and associated Trace ID."""
    return await _read(ctx.deps.experiments.get_job(ctx.deps.owner_id, experiment_id, job_id))


async def EVALUATOR_list_evaluators(
    ctx: RunContext[AssistantDeps], page: Page = 1, pagesize: PageSize = 20,
    published_only: bool = False, include_archived: bool = False,
) -> dict:
    """List the user's Python code evaluators and their latest published versions."""
    return await _read(ctx.deps.code_evaluators.list(
        ctx.deps.owner_id, page, pagesize, published_only, include_archived=include_archived,
    ))


async def _draft_detail(result: Awaitable[CodeEvaluatorDetail]) -> dict:
    detail = await _read(result)
    if "error" not in detail:
        detail["draft_hash"] = draft_hash(detail["draft_source_code"])
    return detail


async def EVALUATOR_get_evaluator_detail(ctx: RunContext[AssistantDeps], evaluator_id: PositiveDbId) -> dict:
    """Read an evaluator's saved draft source, draft_hash, and latest published version."""
    return await _draft_detail(ctx.deps.code_evaluators.get(ctx.deps.owner_id, evaluator_id))


async def EVALUATOR_create_evaluator(
    ctx: RunContext[AssistantDeps], name: EvaluatorName, description: EvaluatorDescription | None = None,
    approval_description: ApprovalDescription | None = None,
) -> dict:
    """Create an empty Python code evaluator after approval. Returns its ID and initial draft_hash."""
    await ctx.deps.check_execution()
    return await _draft_detail(ctx.deps.code_evaluators.create(
        ctx.deps.owner_id, ctx.deps.auth_version, CodeEvaluatorCreate(name=name, description=description),
    ))


async def EVALUATOR_save_draft(
    ctx: RunContext[AssistantDeps], evaluator_id: PositiveDbId, source_code: EvaluatorDraftSource,
    expected_draft_hash: DraftHash, approval_description: ApprovalDescription | None = None,
) -> dict:
    """Save replacement Python source after approval. Use the draft_hash returned when reading the current draft."""
    await ctx.deps.check_execution()
    try:
        saved = await ctx.deps.code_evaluators.save_draft(
            ctx.deps.owner_id, ctx.deps.auth_version, evaluator_id, source_code, expected_draft_hash=expected_draft_hash,
        )
    except APIError as exc:
        return _error(exc.code, exc.message)
    return {"evaluator_id": evaluator_id, "draft_hash": draft_hash(saved.draft_source_code)}


async def EVALUATOR_publish_version(
    ctx: RunContext[AssistantDeps], evaluator_id: PositiveDbId, source_code: RunnableEvaluatorSource,
    expected_draft_hash: DraftHash, approval_description: ApprovalDescription | None = None,
) -> dict:
    """Publish the saved draft after approval. Provide its exact source and draft_hash for review."""
    if draft_hash(source_code) != expected_draft_hash:
        return _error("code_evaluator_draft_conflict", "待发布源码和草稿指纹不一致，请重新读取草稿")
    await ctx.deps.check_execution()
    return await _read(ctx.deps.code_evaluators.publish(
        ctx.deps.owner_id, ctx.deps.auth_version, evaluator_id, expected_draft_hash=expected_draft_hash,
    ))


async def EVALUATOR_run_unit_tests(
    ctx: RunContext[AssistantDeps], source_code: RunnableEvaluatorSource,
    test_files: Annotated[list[CodeEvaluatorTestFile], Field(min_length=1, max_length=8)],
) -> dict:
    """Run Python unittest files against candidate evaluator code in Snekbox.

    Use names like test_rules.py and import functions from evaluator. Returns test counts and
    failure diagnostics. Use this for code-level tests with synthetic inputs.
    """
    sandbox = ctx.deps.sandbox
    if sandbox is None:
        return _error("sandbox_unavailable", "评分沙箱尚未配置")
    return await _read(sandbox.run_unit_tests(source_code, test_files))


async def EVALUATOR_test_code_evaluator(
    ctx: RunContext[AssistantDeps], source_code: RunnableEvaluatorSource,
    context: CodeEvaluatorContext | None = None, experiment_id: PositiveDbId | None = None,
    job_id: ResourceId | None = None,
) -> dict:
    """Preview evaluate(context) on one sample through the production scoring entrypoint.

    Provide context with input, reference, output and metadata, or experiment_id plus job_id
    for an accessible succeeded Job. A score of zero can be a successful evaluation.
    """
    sandbox = ctx.deps.sandbox
    if sandbox is None:
        return _error("sandbox_unavailable", "评分沙箱尚未配置")
    if context is not None:
        if experiment_id is not None or job_id is not None:
            return _error("invalid_request", "请在手填 context 和历史 Job 之间二选一")
    elif experiment_id is not None and job_id is not None:
        try:
            job = await ctx.deps.experiments.get_job(ctx.deps.owner_id, experiment_id, job_id)
            if job.status != "succeeded":
                return _error("job_not_succeeded", "请选用 Agent 已成功执行的 Job")
            context = CodeEvaluatorContext(input=job.input, reference=job.reference,
                                           output=job.output, metadata=job.metadata)
        except APIError as exc:
            return _error(exc.code, exc.message)
        except ValidationError:
            return _error("invalid_request", "该 Job 的数据无法用作评分 context")
    else:
        return _error("invalid_request", "请提供 context，或同时提供 experiment_id 和 job_id")
    return await _read(sandbox.execute(source_code, context))


async def TRACE_list_traces(ctx: RunContext[AssistantDeps], page: Page = 1, pagesize: PageSize = 20,
                            trace_id: TraceId | None = None) -> dict:
    """List the user's traces, optionally filtered by an exact Trace ID."""
    return await _read(ctx.deps.traces.list_traces(ctx.deps.owner_id, page, pagesize, trace_id))


async def TRACE_get_trace_detail(ctx: RunContext[AssistantDeps], trace_id: TraceId, after_span_id: SpanId | None = None,
                                 limit: Annotated[int, Field(ge=1, le=500)] = 250) -> dict:
    """Read a Trace summary and one page of Spans. Use next_span_id as the next after_span_id."""
    return await _read(ctx.deps.traces.get_trace(ctx.deps.owner_id, trace_id, after_span_id, limit))


async def TRACE_get_span_detail(ctx: RunContext[AssistantDeps], trace_id: TraceId, span_id: SpanId) -> dict:
    """Read the selected Span's timing, status, attributes, events, links and resource fields."""
    return await _read(ctx.deps.traces.get_span(ctx.deps.owner_id, trace_id, span_id))


WRITE_TOOL_NAMES = frozenset({
    "RUNNER_create_runner", "RUNNER_delete_runner", "DATASET_import_dataset",
    "DATASET_create_dataset", "DATASET_update_dataset", "DATASET_append_examples", "DATASET_append_example_from_job",
    "DATASET_update_example", "DATASET_delete_example",
    "EXPERIMENT_create_experiment", "EXPERIMENT_start_run", "EXPERIMENT_cancel_experiment",
    "EVALUATOR_create_evaluator", "EVALUATOR_save_draft", "EVALUATOR_publish_version",
})

ASSISTANT_TOOLS = (
    RUNNER_create_runner, RUNNER_delete_runner, RUNNER_list_runners, RUNNER_get_runner_detail,
    DATASET_import_dataset, DATASET_list_datasets, DATASET_get_dataset_detail, DATASET_list_examples,
    DATASET_list_dataset_versions, DATASET_create_dataset, DATASET_update_dataset, DATASET_append_examples,
    DATASET_append_example_from_job, DATASET_update_example, DATASET_delete_example,
    EXPERIMENT_create_experiment, EXPERIMENT_list_experiments, EXPERIMENT_get_experiment_detail,
    EXPERIMENT_list_runs, EXPERIMENT_get_run_comparison_summary,
    EXPERIMENT_list_run_comparison_samples, EXPERIMENT_get_run_comparison_sample_detail,
    EXPERIMENT_list_configs, EXPERIMENT_list_config_versions, EXPERIMENT_start_run,
    EXPERIMENT_cancel_experiment, JOB_list_jobs, JOB_get_job_detail,
    EVALUATOR_list_evaluators, EVALUATOR_get_evaluator_detail, EVALUATOR_create_evaluator,
    EVALUATOR_save_draft, EVALUATOR_publish_version,
    EVALUATOR_run_unit_tests, EVALUATOR_test_code_evaluator,
    TRACE_list_traces, TRACE_get_trace_detail, TRACE_get_span_detail,
)
