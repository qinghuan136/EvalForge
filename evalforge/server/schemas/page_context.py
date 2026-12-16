"""Typed references to the resources visible when a message is sent."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from .common import PositiveDbId, StoredText
from .experiments import ExperimentComparisonSampleFilter

ResourceId = Annotated[StoredText, Field(strict=True, min_length=1, max_length=128, pattern=r"\S")]


class _Context(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ExperimentPageContext(_Context):
    type: Literal["experiment"]
    id: PositiveDbId


class JobPageContext(_Context):
    type: Literal["job"]
    experiment_id: PositiveDbId
    job_id: ResourceId


class DatasetPageContext(_Context):
    type: Literal["dataset"]
    id: PositiveDbId
    version_id: PositiveDbId | None = None


class RunnerPageContext(_Context):
    type: Literal["runner"]
    id: ResourceId


class _RunComparisonContext(_Context):
    baseline_run_id: PositiveDbId
    candidate_run_id: PositiveDbId
    metric_key: Annotated[StoredText, Field(min_length=1, max_length=100)] | None = None
    change: ExperimentComparisonSampleFilter | None = None


class RunComparisonPageContext(_RunComparisonContext):
    type: Literal["run_comparison"]


class RunComparisonSamplePageContext(_RunComparisonContext):
    type: Literal["run_comparison_sample"]
    example_id: PositiveDbId
    repetition_number: PositiveDbId


ResourcePageContext = ExperimentPageContext | JobPageContext | DatasetPageContext | RunnerPageContext
ComparisonPageContext = RunComparisonPageContext | RunComparisonSamplePageContext

PageContext = Annotated[
    ResourcePageContext | ComparisonPageContext,
    Field(discriminator="type"),
]


class PageContextCatalog:
    @staticmethod
    def list_types() -> tuple[str, ...]:
        schema = TypeAdapter(PageContext).json_schema()
        return tuple(schema["discriminator"]["mapping"])
