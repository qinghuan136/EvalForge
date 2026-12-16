"""Owner-scoped assistant configuration and outbound connection probes."""

import asyncio
from dataclasses import dataclass, field

from cryptography.fernet import Fernet, InvalidToken
from pydantic_ai.exceptions import ModelAPIError, UnexpectedModelBehavior
from pydantic_ai.messages import ModelRequest, UserPromptPart
from pydantic_ai.models import ModelRequestParameters
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from evalforge.db import Database
from evalforge.db.models import UserSetting

from ..assistant.agent import build_model
from ..assistant.provider_http import personal_model_http, require_model_origin
from ..config import ServerSettings
from ..errors import APIError
from ..schemas.assistant_settings import (
    AssistantConnectionTestResponse, AssistantModelSource, AssistantSettingsInput, AssistantSettingsResponse,
    AssistantSettingsView,
)
from .auth import locked_user


@dataclass(frozen=True)
class AssistantModelConfiguration:
    models: tuple[str, ...]
    base_url: str | None
    api_key: str = field(repr=False)
    personal: bool = False


async def _assistant_setting(db: AsyncSession, user_id: int) -> UserSetting | None:
    return await db.scalar(select(UserSetting).where(
        UserSetting.user_id == user_id, UserSetting.type == "assistant", UserSetting.setting_key == "default",
    ))


def _effective_source(row: UserSetting | None, config: ServerSettings) -> AssistantModelSource:
    if row is not None and row.api_key_ciphertext is not None:
        return "personal"
    return "platform" if config.assistant_models and config.assistant_api_key else "none"


def _view(row: UserSetting | None, config: ServerSettings) -> AssistantSettingsResponse:
    settings = None if row is None else AssistantSettingsView(
        protocol=row.config["protocol"], base_url=row.config["base_url"], model_name=row.config["model_name"],
        has_api_key=row.api_key_ciphertext is not None, updated_at=row.updated_at,
    )
    return AssistantSettingsResponse(settings=settings, effective_source=_effective_source(row, config))


def _settings_key_unavailable() -> APIError:
    return APIError(503, "assistant_settings_key_unavailable", "助手配置加密密钥不可用，请联系管理员")


def _cipher(config: ServerSettings) -> Fernet:
    if config.assistant_settings_key is None:
        raise _settings_key_unavailable()
    return Fernet(config.assistant_settings_key)


def _decrypt(ciphertext: bytes, config: ServerSettings) -> str:
    try:
        return _cipher(config).decrypt(ciphertext).decode("ascii")
    except (InvalidToken, UnicodeError):
        raise _settings_key_unavailable() from None


def _existing_ciphertext(row: UserSetting | None, data: AssistantSettingsInput) -> bytes | None:
    if row is None or row.api_key_ciphertext is None or "api_key" in data.model_fields_set:
        return None
    if row.config["protocol"] != data.protocol or row.config["base_url"] != data.base_url:
        raise APIError(422, "assistant_model_origin_changed", "更换模型地址时请提供新 API Key 或明确清除旧 Key")
    return row.api_key_ciphertext


class AssistantSettingsService:
    def __init__(self, database: Database):
        self.database = database

    async def get(self, user_id: int, config: ServerSettings) -> AssistantSettingsResponse:
        async with self.database.transaction() as db:
            return _view(await _assistant_setting(db, user_id), config)

    async def models(self, db: AsyncSession, user_id: int, config: ServerSettings) -> tuple[str, ...]:
        row = await _assistant_setting(db, user_id)
        if row is not None and row.api_key_ciphertext is not None:
            return (row.config["model_name"],)
        return config.assistant_models if config.assistant_api_key else ()

    async def effective(self, db: AsyncSession, user_id: int, config: ServerSettings) -> AssistantModelConfiguration | None:
        row = await _assistant_setting(db, user_id)
        if row is not None and row.api_key_ciphertext is not None:
            base_url = row.config["base_url"]
            require_model_origin(base_url, config.assistant_trusted_model_origins)
            return AssistantModelConfiguration((row.config["model_name"],), base_url, _decrypt(row.api_key_ciphertext, config), True)
        if config.assistant_models and config.assistant_api_key:
            return AssistantModelConfiguration(config.assistant_models, config.assistant_base_url, config.assistant_api_key)
        return None

    async def save(self, user_id: int, auth_version: int, data: AssistantSettingsInput,
                   config: ServerSettings) -> AssistantSettingsResponse:
        require_model_origin(data.base_url, config.assistant_trusted_model_origins)
        async with self.database.transaction() as db:
            await locked_user(db, user_id, auth_version)
            row = await _assistant_setting(db, user_id)
            ciphertext = _existing_ciphertext(row, data)
            if data.api_key is not None:
                ciphertext = _cipher(config).encrypt(data.api_key.get_secret_value().encode("ascii"))
            if row is None:
                row = UserSetting(user_id=user_id, type="assistant", setting_key="default")
                db.add(row)
            row.config = data.model_dump(exclude={"api_key"})
            row.api_key_ciphertext = ciphertext
            await db.flush()
            await db.refresh(row)
            return _view(row, config)

    async def test_connection(self, user_id: int, data: AssistantSettingsInput,
                              config: ServerSettings) -> AssistantConnectionTestResponse:
        require_model_origin(data.base_url, config.assistant_trusted_model_origins)
        if data.api_key is not None:
            key = data.api_key.get_secret_value()
        else:
            async with self.database.transaction() as db:
                ciphertext = _existing_ciphertext(await _assistant_setting(db, user_id), data)
            if ciphertext is None:
                raise APIError(422, "assistant_api_key_required", "请提供要测试的 API Key")
            key = _decrypt(ciphertext, config)
        try:
            async with asyncio.timeout(12), personal_model_http(data.base_url, config.assistant_trusted_model_origins) as client:
                model = build_model(data.model_name, key, data.base_url, http_client=client)
                await model.request([ModelRequest(parts=[UserPromptPart("Reply with OK.")])],
                                    {"max_tokens": 16, "max_retries": 0}, ModelRequestParameters())
        except TimeoutError:
            raise APIError(504, "assistant_connection_timeout", "模型服务连接测试超时") from None
        except (ModelAPIError, UnexpectedModelBehavior):
            raise APIError(502, "assistant_connection_failed", "模型服务连接测试失败，请检查地址、模型和 API Key") from None
        return AssistantConnectionTestResponse()
