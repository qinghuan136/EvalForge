"""云端数据集和样本版本的接口结构。"""

from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import AfterValidator, BeforeValidator, Field, JsonValue, model_validator
from pydantic.json_schema import SkipJsonSchema

from .auth import Schema
from .common import PositiveDbId, StoredText, validate_database_json

MAX_DATASET_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_DATASET_EXAMPLES = 10_000
MAX_CSV_COLUMNS = 256


DatasetJSON = Annotated[dict[str, JsonValue], AfterValidator(validate_database_json)]


def _trim_name(value):
    return value.strip() if isinstance(value, str) else value


def _utc_time(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


DatasetName = Annotated[StoredText, Field(min_length=1, max_length=100), BeforeValidator(_trim_name)]
DatasetDescription = Annotated[StoredText, Field(max_length=2000)]
DatasetTimestamp = Annotated[datetime, AfterValidator(_utc_time)]


class DatasetCreate(Schema):
    name: DatasetName
    description: DatasetDescription | None = None


class DatasetUpdate(Schema):
    name: DatasetName | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    description: DatasetDescription | None = None

    @model_validator(mode="after")
    def validate_update(self):
        if not self.model_fields_set or ("name" in self.model_fields_set and self.name is None):
            raise ValueError("Provide a non-null name or a description")
        return self


class DatasetImportOptions(DatasetCreate):
    format: Literal["csv", "jsonl"]
    input_keys: list[str] = Field(default_factory=list)
    output_keys: list[str] = Field(default_factory=list)
    metadata_keys: list[str] = Field(default_factory=list)


class DatasetExampleCreate(Schema):
    input: DatasetJSON
    output: DatasetJSON
    metadata: DatasetJSON = Field(default_factory=dict)


class DatasetExampleUpdate(Schema):
    input: DatasetJSON | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    output: DatasetJSON | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    metadata: DatasetJSON | SkipJsonSchema[None] = Field(default_factory=lambda: None)

    @model_validator(mode="after")
    def validate_update(self):
        if not self.model_fields_set or any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("Provide at least one JSON object and omit unchanged fields")
        return self


class DatasetExamplesAppend(Schema):
    examples: list[DatasetExampleCreate] = Field(min_length=1, max_length=MAX_DATASET_EXAMPLES)


class DatasetExampleFromJob(Schema):
    experiment_id: PositiveDbId
    job_id: StoredText = Field(min_length=1, max_length=128, pattern=r"\S")
    input: DatasetJSON | None = None
    output: DatasetJSON | None = None


class DatasetAppendResult(Schema):
    dataset_id: PositiveDbId
    dataset_version_id: PositiveDbId
    example_ids: list[PositiveDbId]


class DatasetExampleRevisionResult(Schema):
    dataset_id: PositiveDbId
    dataset_version_id: PositiveDbId
    example_id: PositiveDbId


class DatasetImportResult(Schema):
    dataset_id: PositiveDbId
    dataset_version_id: PositiveDbId
    example_count: int


class DatasetSummary(Schema):
    dataset_id: int = Field(validation_alias="id")
    name: str
    description: str | None
    latest_version_id: int | None
    created_at: DatasetTimestamp
    updated_at: DatasetTimestamp


class DatasetDetail(DatasetSummary):
    metadata: dict[str, JsonValue]
    example_count: int


class DatasetPage(Schema):
    items: list[DatasetSummary]
    page: int
    pagesize: int
    total: int


class DatasetExampleResponse(Schema):
    example_id: int
    input: dict[str, JsonValue]
    output: dict[str, JsonValue]
    metadata: dict[str, JsonValue]


class DatasetExamplePage(Schema):
    dataset_id: int
    dataset_version_id: int | None
    items: list[DatasetExampleResponse]
    page: int
    pagesize: int
    total: int


class DatasetVersionSummary(Schema):
    dataset_version_id: int = Field(validation_alias="id")
    description: str | None
    created_at: DatasetTimestamp


class DatasetVersionPage(Schema):
    dataset_id: int
    items: list[DatasetVersionSummary]
    page: int
    pagesize: int
    total: int
