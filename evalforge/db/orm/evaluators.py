"""评分器定义、源码版本，以及数据集上的输入输出映射。"""

from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, ForeignKeyConstraint, Text, UniqueConstraint, func, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..base import HasId, JSON_VALUE, UTC_TIMESTAMP, deferred_reference


class Evaluator(HasId):
    __tablename__ = "evaluators"
    __table_args__ = (
        CheckConstraint("kind IN ('LLM', 'CODE', 'BUILTIN')", name="valid_evaluator_kind"),
        CheckConstraint("kind NOT IN ('CODE', 'LLM') OR user_id IS NOT NULL", name="custom_evaluator_has_owner"),
        UniqueConstraint("kind", "id"),
    )
    __mapper_args__ = {"polymorphic_on": "kind", "polymorphic_abstract": True}

    kind: Mapped[str]
    name: Mapped[str] = mapped_column(unique=True)
    description: Mapped[str | None]
    metadata_: Mapped[dict[str, Any]] = mapped_column("metadata", JSON_VALUE, default=dict)
    user_id: Mapped[int | None] = deferred_reference("users.id", index=True)
    created_at: Mapped[datetime] = mapped_column(UTC_TIMESTAMP, server_default=func.now())
    archived_at: Mapped[datetime | None] = mapped_column(UTC_TIMESTAMP)

    dataset_evaluators: Mapped[list["DatasetEvaluators"]] = relationship(back_populates="evaluator", cascade="all, delete-orphan", passive_deletes=True)


class LLMEvaluator(Evaluator):
    __tablename__ = "llm_evaluators"
    __table_args__ = (
        CheckConstraint("kind = 'LLM'", name="valid_type"),
        ForeignKeyConstraint(["kind", "id"], ["evaluators.kind", "evaluators.id"], ondelete="CASCADE"),
    )
    __mapper_args__ = {"polymorphic_identity": "LLM"}

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    kind: Mapped[str] = mapped_column(server_default="LLM")
    # Keep legacy references readable while new drafts own the prompt text directly.
    prompt_id: Mapped[int | None] = deferred_reference("prompts.id", index=True, ondelete="RESTRICT")
    prompt_version_tag_id: Mapped[int | None] = deferred_reference("prompt_version_tags.id", index=True)
    draft_model_setting_id: Mapped[int | None] = mapped_column(
        ForeignKey("user_settings.id", ondelete="RESTRICT"), index=True,
    )
    draft_prompt: Mapped[str | None] = mapped_column(Text)
    draft_input_variables: Mapped[list[dict[str, Any]]] = mapped_column(JSON_VALUE, server_default=text("'[]'"))
    draft_output_configs: Mapped[list[dict[str, Any]]] = mapped_column(JSON_VALUE, server_default=text("'[]'"))
    updated_at: Mapped[datetime] = mapped_column(UTC_TIMESTAMP, server_default=func.now(), onupdate=func.now())
    versions: Mapped[list["LLMEvaluatorVersion"]] = relationship(
        back_populates="evaluator", cascade="all, delete-orphan", passive_deletes=True,
    )


class LLMEvaluatorVersion(HasId):
    __tablename__ = "llm_evaluator_versions"
    __table_args__ = (
        UniqueConstraint("evaluator_id", "version_number"),
        CheckConstraint("version_number > 0", name="positive_version_number"),
        CheckConstraint("length(trim(prompt)) > 0", name="prompt_nonblank"),
        {"sqlite_autoincrement": True},
    )

    evaluator_id: Mapped[int] = mapped_column(ForeignKey("llm_evaluators.id", ondelete="CASCADE"))
    version_number: Mapped[int]
    model_setting_id: Mapped[int] = mapped_column(ForeignKey("user_settings.id", ondelete="RESTRICT"), index=True)
    prompt: Mapped[str] = mapped_column(Text)
    input_variables: Mapped[list[dict[str, Any]]] = mapped_column(JSON_VALUE)
    output_configs: Mapped[list[dict[str, Any]]] = mapped_column(JSON_VALUE)
    created_at: Mapped[datetime] = mapped_column(UTC_TIMESTAMP, server_default=func.now())

    evaluator: Mapped["LLMEvaluator"] = relationship(back_populates="versions")


class CodeEvaluator(Evaluator):
    __mapper_args__ = {"polymorphic_identity": "CODE"}

    # CODE 专用字段直接存放在 evaluators 表中。
    draft_source_code: Mapped[str | None] = mapped_column(Text)
    versions: Mapped[list["CodeEvaluatorVersion"]] = relationship(back_populates="code_evaluator", cascade="all, delete-orphan", passive_deletes=True)


class CodeEvaluatorVersion(HasId):
    __tablename__ = "code_evaluator_code_versions"
    __table_args__ = (
        UniqueConstraint("evaluator_id", "version_number"),
        CheckConstraint("version_number > 0", name="positive_version_number"),
        {"sqlite_autoincrement": True},
    )

    evaluator_id: Mapped[int] = mapped_column(ForeignKey("evaluators.id", ondelete="CASCADE"))
    version_number: Mapped[int]
    source_code: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTC_TIMESTAMP, server_default=func.now())

    code_evaluator: Mapped["CodeEvaluator"] = relationship(back_populates="versions")

    def has_identical_content(self, other: "CodeEvaluatorVersion") -> bool:
        return self.source_code == other.source_code


class BuiltinEvaluator(Evaluator):
    __tablename__ = "builtin_evaluators"
    __table_args__ = (
        CheckConstraint("kind = 'BUILTIN'", name="valid_type"),
        ForeignKeyConstraint(["kind", "id"], ["evaluators.kind", "evaluators.id"], ondelete="CASCADE"),
    )
    __mapper_args__ = {"polymorphic_identity": "BUILTIN"}

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    kind: Mapped[str] = mapped_column(server_default="BUILTIN")
    key: Mapped[str] = mapped_column(unique=True)
    input_schema: Mapped[dict[str, Any]] = mapped_column(JSON_VALUE)
    output_configs: Mapped[list[dict[str, Any]]] = mapped_column(JSON_VALUE)
    synced_at: Mapped[datetime] = mapped_column(UTC_TIMESTAMP, server_default=func.now(), onupdate=func.now())


class DatasetEvaluators(HasId):
    __tablename__ = "dataset_evaluators"
    __table_args__ = (UniqueConstraint("dataset_id", "name"),)

    dataset_id: Mapped[int] = mapped_column(ForeignKey("datasets.id", ondelete="CASCADE"))
    evaluator_id: Mapped[int] = mapped_column(ForeignKey("evaluators.id", ondelete="CASCADE"), index=True)
    name: Mapped[str]
    description: Mapped[str | None]
    output_configs: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON_VALUE)
    input_mapping: Mapped[dict[str, Any]] = mapped_column(JSON_VALUE)
    user_id: Mapped[int | None] = deferred_reference("users.id", index=True)
    project_id: Mapped[int | None] = deferred_reference("projects.id", index=True, ondelete="RESTRICT")
    created_at: Mapped[datetime] = mapped_column(UTC_TIMESTAMP, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(UTC_TIMESTAMP, server_default=func.now(), onupdate=func.now())

    dataset: Mapped["Dataset"] = relationship(back_populates="dataset_evaluators")
    evaluator: Mapped["Evaluator"] = relationship(back_populates="dataset_evaluators")
