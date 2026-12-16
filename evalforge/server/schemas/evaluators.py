"""平台规则目录、数据集评分配置和实验评分快照的接口契约。"""

from typing import Annotated, Literal

from pydantic import AfterValidator, Field, JsonValue, field_validator

from .auth import Schema
from .common import PositiveDbId, StoredText, validate_database_json


class BuiltinEvaluatorDefinition(Schema):
    key: str
    description: str
    input_schema: dict[str, JsonValue]
    output_configs: list[dict[str, JsonValue]]


class InputMapping(Schema):
    path_mapping: dict[str, str] = Field(default_factory=dict)
    literal_mapping: Annotated[dict[str, JsonValue], AfterValidator(validate_database_json)] = Field(default_factory=dict)


class NamedEvaluation(Schema):
    name: StoredText = Field(min_length=1, max_length=100)
    description: StoredText | None = Field(default=None, max_length=2000)

    @field_validator("name", mode="before")
    @classmethod
    def trim_name(cls, value):
        return value.strip() if isinstance(value, str) else value


class EvaluatorConfig(NamedEvaluation):
    evaluator_key: str = Field(min_length=1, max_length=100)
    input_mapping: InputMapping


class EvaluatorSnapshot(EvaluatorConfig):
    dataset_evaluator_id: PositiveDbId | None = None
    output_configs: list[dict[str, JsonValue]]


class CodeEvaluationConfig(NamedEvaluation):
    kind: Literal["CODE"]
    code_evaluator_version_id: PositiveDbId


class CodeEvaluationSnapshot(CodeEvaluationConfig):
    code_evaluator_id: PositiveDbId
    code_evaluator_name: str
    code_evaluator_version_number: PositiveDbId


class LLMEvaluationConfig(NamedEvaluation):
    kind: Literal["LLM"]
    llm_evaluator_version_id: PositiveDbId
    input_mapping: InputMapping


class LLMEvaluationSnapshot(LLMEvaluationConfig):
    llm_evaluator_id: PositiveDbId
    llm_evaluator_name: str
    llm_evaluator_version_number: PositiveDbId
    output_configs: list[dict[str, JsonValue]]


ExperimentEvaluatorConfig = EvaluatorConfig | CodeEvaluationConfig | LLMEvaluationConfig
ExperimentEvaluatorSnapshot = EvaluatorSnapshot | CodeEvaluationSnapshot | LLMEvaluationSnapshot


class DatasetEvaluatorDetail(EvaluatorSnapshot):
    dataset_evaluator_id: PositiveDbId
    dataset_id: PositiveDbId


class DatasetEvaluatorPage(Schema):
    items: list[DatasetEvaluatorDetail]
    page: int
    pagesize: int
    total: int
