"""Owner-scoped personal Judge model connections."""

from uuid import uuid4

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from evalforge.db import Database
from evalforge.db.models import UserSetting

from ..assistant.provider_http import require_model_origin
from ..config import ServerSettings
from ..errors import APIError
from ..evaluators.judge import JudgeConnection, execute_judge
from ..schemas.code_evaluators import CodeEvaluatorPreviewError
from ..schemas.llm_evaluators import (
    JudgeConnectionResult, JudgeConnectionTest, JudgeModelInput, JudgeModelPatch, JudgeModelView, LLMEvaluatorDraft,
)
from .assistant_settings import _cipher, _decrypt
from .auth import locked_user


def judge_model_view(row: UserSetting) -> JudgeModelView:
    return JudgeModelView(id=row.id, **row.config, has_api_key=row.api_key_ciphertext is not None, updated_at=row.updated_at)


async def owned_judge_model(db: AsyncSession, owner_id: int, setting_id: int | None, *, lock: bool = False) -> UserSetting:
    if setting_id is None:
        raise APIError(422, "llm_evaluator_draft_incomplete", "请选择评分模型")
    query = select(UserSetting).where(UserSetting.id == setting_id, UserSetting.user_id == owner_id,
                                      UserSetting.type == "judge_model")
    row = await db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise APIError(404, "judge_model_not_found", "评分模型配置不存在")
    return row


class JudgeModelService:
    def __init__(self, database: Database, config: ServerSettings):
        self.database = database
        self.config = config

    @property
    def trusted_origins(self) -> tuple[str, ...]:
        return self.config.assistant_trusted_model_origins

    async def list(self, owner_id: int) -> list[JudgeModelView]:
        async with self.database.transaction() as db:
            rows = await db.scalars(select(UserSetting).where(UserSetting.user_id == owner_id,
                                                            UserSetting.type == "judge_model").order_by(UserSetting.id))
            return [judge_model_view(row) for row in rows]

    def _write(self, row: UserSetting, data: JudgeModelInput) -> None:
        require_model_origin(data.base_url, self.trusted_origins)
        if "api_key" in data.model_fields_set:
            row.api_key_ciphertext = (_cipher(self.config).encrypt(data.api_key.get_secret_value().encode("ascii"))
                                      if data.api_key is not None else None)
        elif row.api_key_ciphertext is not None and row.config["base_url"] != data.base_url:
            raise APIError(422, "judge_model_origin_changed", "更换模型地址时请提供新 API Key 或明确清除旧 Key")
        row.config = data.model_dump(exclude={"api_key"})

    async def create(self, owner_id: int, auth_version: int, data: JudgeModelInput) -> JudgeModelView:
        async with self.database.transaction() as db:
            await locked_user(db, owner_id, auth_version)
            row = UserSetting(user_id=owner_id, type="judge_model", setting_key=uuid4().hex)
            self._write(row, data)
            db.add(row)
            await db.flush()
            await db.refresh(row)
            return judge_model_view(row)

    async def update(self, owner_id: int, auth_version: int, setting_id: int, change: JudgeModelPatch) -> JudgeModelView:
        async with self.database.transaction() as db:
            await locked_user(db, owner_id, auth_version)
            row = await owned_judge_model(db, owner_id, setting_id, lock=True)
            try:
                data = JudgeModelInput.model_validate({**row.config, **change.model_dump(exclude_unset=True)})
            except ValidationError:
                raise APIError(422, "invalid_request", "模型配置字段不合法") from None
            self._write(row, data)
            await db.flush()
            await db.refresh(row)
            return judge_model_view(row)

    def connection(self, row: UserSetting) -> JudgeConnection:
        if row.api_key_ciphertext is None:
            raise APIError(422, "judge_model_key_required", "请先为评分模型配置 API Key")
        return JudgeConnection(row.config["base_url"], row.config["model_name"], _decrypt(row.api_key_ciphertext, self.config))

    async def test_connection(self, owner_id: int, data: JudgeConnectionTest) -> JudgeConnectionResult:
        saved = None
        if data.model_setting_id is not None:
            async with self.database.transaction() as db:
                saved = await owned_judge_model(db, owner_id, data.model_setting_id)
        candidate = data.config
        if candidate is None:
            connection = self.connection(saved)
        elif candidate.api_key is not None:
            connection = JudgeConnection(candidate.base_url, candidate.model_name, candidate.api_key.get_secret_value())
        elif "api_key" not in candidate.model_fields_set and saved is not None and saved.config["base_url"] == candidate.base_url:
            connection = JudgeConnection(candidate.base_url, candidate.model_name, self.connection(saved).api_key)
        else:
            raise APIError(422, "judge_model_key_required", "请提供用于连接测试的 API Key")
        require_model_origin(connection.base_url, self.trusted_origins)
        draft = LLMEvaluatorDraft.model_validate({
            "prompt": "Return the label pass and the explanation 'Connection OK'.",
            "output_configs": [{"values": [{"label": "pass", "score": 1}, {"label": "fail", "score": 0}]}],
        })
        outcome = await execute_judge(connection, draft, {}, self.trusted_origins, timeout=12)
        error = outcome.error
        if outcome.result is not None and outcome.result.label != "pass":
            error = CodeEvaluatorPreviewError(code="judge_probe_failed", message="评分模型未通过结构化响应测试")
        return JudgeConnectionResult(ok=error is None, duration_ms=outcome.duration_ms, error=error)
