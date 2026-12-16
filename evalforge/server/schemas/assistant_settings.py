"""Browser contracts for personal assistant model settings."""

from datetime import datetime, timezone
from typing import Annotated, Literal

import httpx2
from pydantic import Field, SecretStr, StringConstraints, field_validator

from .auth import Schema
from .common import StoredText

AssistantProtocol = Literal["openai_chat_completions"]
AssistantModelSource = Literal["personal", "platform", "none"]


class AssistantSettingsInput(Schema):
    protocol: AssistantProtocol
    base_url: Annotated[StoredText, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]
    model_name: Annotated[StoredText, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    api_key: Annotated[SecretStr, Field(min_length=1, max_length=4096)] | None = None

    @field_validator("base_url")
    @classmethod
    def normalize_url(cls, value: str) -> str:
        try:
            url = httpx2.URL(value)
            if (url.scheme not in {"http", "https"} or not url.host or url.userinfo or "?" in value or "#" in value
                    or "\\" in value or any(char.isspace() or ord(char) < 32 for char in value)
                    or url.path.rstrip("/").endswith("/chat/completions")
                    or (url.port is not None and not 1 <= url.port <= 65535)):
                raise ValueError()
        except (httpx2.InvalidURL, ValueError):
            raise ValueError("Base URL must be an HTTP(S) URL without credentials, query or fragment") from None
        return str(url).rstrip("/")

    @field_validator("api_key")
    @classmethod
    def validate_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and any(not 33 <= ord(char) <= 126 for char in value.get_secret_value()):
            raise ValueError("API key must contain printable ASCII characters without spaces")
        return value


class AssistantSettingsView(Schema):
    protocol: AssistantProtocol
    base_url: str
    model_name: str
    has_api_key: bool
    updated_at: datetime

    @field_validator("updated_at")
    @classmethod
    def utc_timestamp(cls, value: datetime) -> datetime:
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class AssistantSettingsResponse(Schema):
    settings: AssistantSettingsView | None
    effective_source: AssistantModelSource


class AssistantConnectionTestResponse(Schema):
    ok: Literal[True] = True
