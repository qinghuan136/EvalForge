"""Owner-scoped LLM evaluator drafts, published versions, and previews."""

import json
from datetime import datetime, timezone
from hashlib import sha256

from pydantic import JsonValue, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from evalforge.db import Database
from evalforge.db.models import LLMEvaluator, LLMEvaluatorVersion, UserSetting

from ..errors import APIError
from ..evaluators.input_mapping import resolve_inputs
from ..evaluators.judge import execute_judge, validate_draft, validate_judge_mapping
from ..schemas.code_evaluators import CodeEvaluatorPatch, _utc_time
from ..schemas.llm_evaluators import (
    JudgePreviewInputs, JudgePreviewRequest, LLMEvaluatorCreate, LLMEvaluatorDetail, LLMEvaluatorDraft,
    LLMEvaluatorDraftUpdate, LLMEvaluatorPage, LLMEvaluatorSummary, LLMEvaluatorTemplate,
    LLMEvaluatorVersionDetail, LLMEvaluatorVersionPage, LLMEvaluatorVersionSummary,
)
from .auth import locked_user
from .code_evaluators import _check_reserved_name, evaluator_named_transaction
from .judge_models import JudgeModelService, judge_model_view, owned_judge_model


TEMPLATES = tuple(LLMEvaluatorTemplate.model_validate({
    "key": key, "name": name, "draft": {
        "prompt": prompt, "input_variables": [{"name": name} for name in inputs],
        "output_configs": [{"values": [
            {"label": "pass", "score": 1, "description": criteria[0]},
            {"label": "fail", "score": 0, "description": criteria[1]},
        ]}],
    },
}) for key, name, prompt, inputs, criteria in (
    ("correctness", "答案正确性", "判断对问题 {{question}} 的回答 {{answer}} 是否符合参考答案 {{reference}}。",
     ("question", "answer", "reference"), ("回答包含所有关键事实与条件，允许措辞变化。", "遗漏关键事实、条件或与参考答案矛盾。")),
    ("faithfulness", "证据忠实度", "判断回答 {{answer}} 中的关键陈述是否得到证据 {{evidence}} 的支持。",
     ("answer", "evidence"), ("所有关键陈述均得到证据支持。", "至少一个关键陈述缺少证据支持或与证据矛盾。")),
))


def _draft(row: LLMEvaluator) -> LLMEvaluatorDraft:
    data = {
        "model_setting_id": row.draft_model_setting_id, "prompt": row.draft_prompt,
        "input_variables": row.draft_input_variables, "output_configs": row.draft_output_configs,
    }
    try:
        return LLMEvaluatorDraft.model_validate(data)
    except ValidationError:
        if row.prompt_id is None or row.draft_prompt is not None:
            raise
        # Legacy prompt references may carry output definitions outside the binary Judge contract.
        return LLMEvaluatorDraft.model_validate({**data, "output_configs": []})


def _set_draft(row: LLMEvaluator, draft: LLMEvaluatorDraft) -> None:
    row.draft_model_setting_id = draft.model_setting_id
    row.draft_prompt = draft.prompt
    row.draft_input_variables = [item.model_dump() for item in draft.input_variables]
    row.draft_output_configs = [item.model_dump() for item in draft.output_configs]


def _hash(draft: LLMEvaluatorDraft) -> str:
    return sha256(json.dumps(draft.model_dump(), sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _check_hash(row: LLMEvaluator, expected: str | None) -> None:
    if expected is not None and _hash(_draft(row)) != expected:
        raise APIError(409, "llm_evaluator_draft_conflict", "评分器草稿已变化，请重新读取并确认")


def _summary(row: LLMEvaluator, model: UserSetting | None, latest: LLMEvaluatorVersion | None) -> LLMEvaluatorSummary:
    return LLMEvaluatorSummary(
        id=row.id, name=row.name, description=row.description,
        archived_at=_utc_time(row.archived_at) if row.archived_at is not None else None,
        model=judge_model_view(model) if model is not None else None,
        latest_version=LLMEvaluatorVersionSummary.model_validate(latest) if latest else None,
    )


def _version_scope(evaluator_id: int):
    return LLMEvaluatorVersion.evaluator_id == evaluator_id


class LLMEvaluatorService:
    def __init__(self, database: Database, models: JudgeModelService):
        self.database = database
        self.models = models

    async def _owned(self, db: AsyncSession, owner_id: int, evaluator_id: int, *, lock: bool = False,
                     editable: bool = False) -> LLMEvaluator:
        query = select(LLMEvaluator).where(LLMEvaluator.id == evaluator_id, LLMEvaluator.user_id == owner_id)
        row = await db.scalar(query.with_for_update() if lock else query)
        if row is None:
            raise APIError(404, "llm_evaluator_not_found", "LLM 评分器不存在")
        if editable and row.archived_at is not None:
            raise APIError(409, "llm_evaluator_archived", "LLM 评分器已归档")
        return row

    async def _detail(self, db: AsyncSession, row: LLMEvaluator) -> LLMEvaluatorDetail:
        latest = await db.scalar(select(LLMEvaluatorVersion).where(_version_scope(row.id))
                                 .order_by(LLMEvaluatorVersion.version_number.desc()).limit(1))
        model = await owned_judge_model(db, row.user_id, row.draft_model_setting_id) if row.draft_model_setting_id else None
        draft = _draft(row)
        return LLMEvaluatorDetail(**_summary(row, model, latest).model_dump(), draft=draft, draft_hash=_hash(draft))

    async def list(self, owner_id: int, page: int, pagesize: int, published_only: bool,
                   include_archived: bool = False) -> LLMEvaluatorPage:
        latest_id = (select(LLMEvaluatorVersion.id).where(_version_scope(LLMEvaluator.id))
                     .order_by(LLMEvaluatorVersion.version_number.desc()).limit(1).correlate(LLMEvaluator).scalar_subquery())
        scope = [LLMEvaluator.user_id == owner_id]
        if published_only:
            scope.append(latest_id.is_not(None))
        if published_only or not include_archived:
            scope.append(LLMEvaluator.archived_at.is_(None))
        latest = aliased(LLMEvaluatorVersion)
        query = (select(LLMEvaluator, UserSetting, latest).select_from(LLMEvaluator)
                 .outerjoin(UserSetting, (UserSetting.id == LLMEvaluator.draft_model_setting_id)
                            & (UserSetting.user_id == owner_id) & (UserSetting.type == "judge_model"))
                 .outerjoin(latest, latest.id == latest_id).where(*scope)
                 .order_by(LLMEvaluator.created_at.desc(), LLMEvaluator.id.desc())
                 .offset((page - 1) * pagesize).limit(pagesize))
        async with self.database.transaction() as db:
            items = [_summary(row, model, version) for row, model, version in await db.execute(query)]
            total = await db.scalar(select(func.count()).select_from(LLMEvaluator).where(*scope))
            return LLMEvaluatorPage(items=items, page=page, pagesize=pagesize, total=total)

    async def create(self, owner_id: int, auth_version: int, data: LLMEvaluatorCreate) -> LLMEvaluatorDetail:
        async with evaluator_named_transaction(self.database, data.name) as db:
            await locked_user(db, owner_id, auth_version)
            _check_reserved_name(data.name)
            row = LLMEvaluator(name=data.name, user_id=owner_id, description=data.description)
            if data.template_key is not None:
                _set_draft(row, next(template.draft for template in TEMPLATES if template.key == data.template_key))
            db.add(row)
            await db.flush()
            return await self._detail(db, row)

    async def get(self, owner_id: int, evaluator_id: int) -> LLMEvaluatorDetail:
        async with self.database.transaction() as db:
            return await self._detail(db, await self._owned(db, owner_id, evaluator_id))

    async def update(self, owner_id: int, auth_version: int, evaluator_id: int,
                     data: CodeEvaluatorPatch) -> LLMEvaluatorDetail:
        async with evaluator_named_transaction(self.database, data.name) as db:
            await locked_user(db, owner_id, auth_version)
            row = await self._owned(db, owner_id, evaluator_id, lock=True, editable=True)
            _check_reserved_name(data.name)
            for field, value in data.model_dump(exclude_unset=True).items():
                setattr(row, field, value)
            await db.flush()
            return await self._detail(db, row)

    async def save_draft(self, owner_id: int, auth_version: int, evaluator_id: int,
                         data: LLMEvaluatorDraftUpdate) -> LLMEvaluatorDetail:
        async with self.database.transaction() as db:
            await locked_user(db, owner_id, auth_version)
            row = await self._owned(db, owner_id, evaluator_id, lock=True, editable=True)
            _check_hash(row, data.expected_draft_hash)
            draft = LLMEvaluatorDraft.model_validate({**_draft(row).model_dump(),
                                                      **data.model_dump(exclude_unset=True, exclude={"expected_draft_hash"})})
            if draft.model_setting_id is not None:
                await owned_judge_model(db, owner_id, draft.model_setting_id)
            _set_draft(row, draft)
            await db.flush()
            return await self._detail(db, row)

    async def publish(self, owner_id: int, auth_version: int, evaluator_id: int,
                      expected_draft_hash: str | None) -> LLMEvaluatorVersionSummary:
        async with self.database.transaction() as db:
            await locked_user(db, owner_id, auth_version)
            row = await self._owned(db, owner_id, evaluator_id, lock=True, editable=True)
            _check_hash(row, expected_draft_hash)
            draft = _draft(row)
            validate_draft(draft)
            self.models.connection(await owned_judge_model(db, owner_id, draft.model_setting_id))
            latest = await db.scalar(select(func.max(LLMEvaluatorVersion.version_number)).where(_version_scope(row.id)))
            version = LLMEvaluatorVersion(evaluator_id=row.id, version_number=(latest or 0) + 1, **draft.model_dump())
            db.add(version)
            await db.flush()
            return LLMEvaluatorVersionSummary.model_validate(version)

    async def list_versions(self, owner_id: int, evaluator_id: int, page: int, pagesize: int) -> LLMEvaluatorVersionPage:
        async with self.database.transaction() as db:
            await self._owned(db, owner_id, evaluator_id)
            scope = _version_scope(evaluator_id)
            total = await db.scalar(select(func.count()).select_from(LLMEvaluatorVersion).where(scope))
            rows = await db.scalars(select(LLMEvaluatorVersion).where(scope)
                                    .order_by(LLMEvaluatorVersion.version_number.desc())
                                    .offset((page - 1) * pagesize).limit(pagesize))
            return LLMEvaluatorVersionPage(items=[LLMEvaluatorVersionSummary.model_validate(row) for row in rows],
                                           page=page, pagesize=pagesize, total=total)

    async def get_version(self, owner_id: int, evaluator_id: int, version_id: int) -> LLMEvaluatorVersionDetail:
        async with self.database.transaction() as db:
            await self._owned(db, owner_id, evaluator_id)
            row = await db.scalar(select(LLMEvaluatorVersion).where(_version_scope(evaluator_id),
                                                                   LLMEvaluatorVersion.id == version_id))
            if row is None:
                raise APIError(404, "llm_evaluator_version_not_found", "发布版本不存在")
            return LLMEvaluatorVersionDetail.model_validate(row)

    async def archive(self, owner_id: int, auth_version: int, evaluator_id: int) -> LLMEvaluatorDetail:
        async with self.database.transaction() as db:
            await locked_user(db, owner_id, auth_version)
            row = await self._owned(db, owner_id, evaluator_id, lock=True)
            if row.archived_at is None:
                row.archived_at = datetime.now(timezone.utc)
            return await self._detail(db, row)

    async def preview(self, owner_id: int, data: JudgePreviewRequest, context: dict[str, JsonValue] | None):
        validate_draft(data.draft)
        if isinstance(data.sample, JudgePreviewInputs):
            inputs = data.sample.inputs
        else:
            validate_judge_mapping(data.sample.input_mapping, {item.name for item in data.draft.input_variables})
            try:
                inputs = resolve_inputs(data.sample.input_mapping, context or {})
            except ValueError:
                raise APIError(422, "judge_invalid_inputs", "所选 Job 缺少需要评分的字段") from None
        async with self.database.transaction() as db:
            connection = self.models.connection(await owned_judge_model(db, owner_id, data.draft.model_setting_id))
        return await execute_judge(connection, data.draft, inputs, self.models.trusted_origins)
