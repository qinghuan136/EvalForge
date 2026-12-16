"""HTTP contracts for personal Judge models and versioned LLM evaluators."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, FiniteFloat, JsonValue, SecretStr, model_validator

from .assistant_settings import AssistantSettingsInput, AssistantProtocol
from .auth import Schema
from .code_evaluators import (
    CodeEvaluatorCreate, CodeEvaluatorPreviewError, CodeEvaluatorVersionSummary, EvaluatorName, _utc_time,
)
from .common import PositiveDbId, StoredText, validate_database_json
from .evaluators import InputMapping


class JudgeModelInput(AssistantSettingsInput):
    name: EvaluatorName


class JudgeModelPatch(Schema):
    name: EvaluatorName | None = None
    protocol: AssistantProtocol | None = None
    base_url: StoredText | None = Field(default=None, max_length=2048)
    model_name: StoredText | None = Field(default=None, max_length=200)
    api_key: SecretStr | None = Field(default=None, min_length=1, max_length=4096)

    @model_validator(mode="after")
    def validate_changes(self):
        if not self.model_fields_set or any(getattr(self, field) is None for field in self.model_fields_set - {"api_key"}):
            raise ValueError("Provide at least one valid model setting")
        return self


class JudgeModelView(Schema):
    id: PositiveDbId
    name: str
    protocol: AssistantProtocol
    base_url: str
    model_name: str
    has_api_key: bool
    updated_at: datetime

    @model_validator(mode="after")
    def utc(self):
        self.updated_at = _utc_time(self.updated_at)
        return self


class JudgeConnectionTest(Schema):
    model_setting_id: PositiveDbId | None = None
    config: JudgeModelInput | None = None

    @model_validator(mode="after")
    def require_source(self):
        if self.model_setting_id is None and self.config is None:
            raise ValueError("Provide a saved model ID or a model configuration")
        return self


class JudgeConnectionResult(Schema):
    ok: bool
    duration_ms: int
    error: CodeEvaluatorPreviewError | None = None


TemplateKey = Literal["correctness", "faithfulness"]
VariableName = Annotated[str, Field(pattern=r"^[a-zA-Z_][a-zA-Z_0-9]*$", max_length=64)]
DraftHash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class LLMEvaluatorCreate(CodeEvaluatorCreate):
    template_key: TemplateKey | None = None


class JudgeVariable(Schema):
    name: VariableName
    description: StoredText = Field(default="", max_length=512)


class JudgeChoice(Schema):
    label: Annotated[StoredText, Field(pattern=r"^[a-zA-Z_][a-zA-Z_0-9-]*$", max_length=64)]
    score: Annotated[FiniteFloat, Field(strict=True, ge=0, le=1)]
    description: StoredText = Field(default="", max_length=2000)


class JudgeOutputConfig(Schema):
    name: EvaluatorName = "judgment"
    type: Literal["CATEGORICAL"] = "CATEGORICAL"
    optimization_direction: Literal["MAXIMIZE"] = "MAXIMIZE"
    values: list[JudgeChoice] = Field(min_length=2, max_length=2)

    @model_validator(mode="after")
    def binary_choices(self):
        if len({choice.label for choice in self.values}) != 2 or {choice.score for choice in self.values} != {0, 1}:
            raise ValueError("Provide one 0-point label and one 1-point label with distinct names")
        return self


class LLMEvaluatorDraft(Schema):
    model_setting_id: PositiveDbId | None = None
    prompt: StoredText | None = Field(default=None, max_length=30_000)
    input_variables: list[JudgeVariable] = Field(default_factory=list, max_length=24)
    output_configs: list[JudgeOutputConfig] = Field(default_factory=list, max_length=1)

    @model_validator(mode="after")
    def unique_variables(self):
        if len({variable.name for variable in self.input_variables}) != len(self.input_variables):
            raise ValueError("Input variable names must be unique")
        return self


class LLMEvaluatorDraftUpdate(LLMEvaluatorDraft):
    expected_draft_hash: DraftHash | None = None


class LLMEvaluatorPublish(Schema):
    expected_draft_hash: DraftHash | None = None


class LLMEvaluatorTemplate(Schema):
    key: TemplateKey
    name: str
    draft: LLMEvaluatorDraft


class LLMEvaluatorVersionSummary(CodeEvaluatorVersionSummary):
    model_setting_id: PositiveDbId


class LLMEvaluatorVersionDetail(LLMEvaluatorVersionSummary):
    prompt: str
    input_variables: list[JudgeVariable]
    output_configs: list[JudgeOutputConfig]


class LLMEvaluatorSummary(Schema):
    id: PositiveDbId
    name: str
    description: str | None
    archived_at: datetime | None
    model: JudgeModelView | None
    latest_version: LLMEvaluatorVersionSummary | None


class LLMEvaluatorDetail(LLMEvaluatorSummary):
    draft: LLMEvaluatorDraft
    draft_hash: DraftHash


class LLMEvaluatorPage(Schema):
    items: list[LLMEvaluatorSummary]
    page: int
    pagesize: int
    total: int


class LLMEvaluatorVersionPage(Schema):
    items: list[LLMEvaluatorVersionSummary]
    page: int
    pagesize: int
    total: int


class JudgePreviewInputs(Schema):
    type: Literal["manual"]
    inputs: Annotated[dict[str, JsonValue], AfterValidator(validate_database_json)] = Field(max_length=24)


class JudgePreviewJob(Schema):
    type: Literal["job"]
    experiment_id: PositiveDbId
    job_id: StoredText = Field(min_length=1, max_length=128, pattern=r"\S")
    input_mapping: InputMapping


class JudgePreviewRequest(Schema):
    draft: LLMEvaluatorDraft
    sample: Annotated[JudgePreviewInputs | JudgePreviewJob, Field(discriminator="type")]


class JudgeModelUsed(Schema):
    model_name: str
    reported_model_name: str | None = None


class JudgeResult(Schema):
    label: str
    score: float
    explanation: str


class JudgePreviewResult(Schema):
    status: Literal["succeeded", "failed"]
    inputs: dict[str, JsonValue]
    duration_ms: int
    judge: JudgeModelUsed
    result: JudgeResult | None = None
    error: CodeEvaluatorPreviewError | None = None
