"""HTTP 会话配置；数据库与 Redis 配置继续使用各自基础设施。"""

import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from dotenv import dotenv_values

CLOUD_ROUTE_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{0,62}$"


def origin_of(value: str) -> str:
    """返回精确 origin；不信任请求中的 Host / 转发头来决定允许来源。"""
    try:
        url = urlsplit(value)
        port = url.port
        if (url.scheme not in ("http", "https") or not url.hostname
                or url.username is not None or url.password is not None
                or any(char.isspace() for char in value)):
            raise ValueError()
        host = url.hostname.lower()
        if ":" in host:
            host = f"[{host}]"
        suffix = f":{port}" if port is not None and (url.scheme, port) not in (("http", 80), ("https", 443)) else ""
        return f"{url.scheme}://{host}{suffix}"
    except (ValueError, TypeError):
        raise ValueError("Invalid HTTP origin") from None


@dataclass(frozen=True)
class ServerSettings:
    allowed_origins: tuple[str, ...] = ("https://localhost:8000",)
    cookie_secure: bool = True
    session_ttl_seconds: int = 86400
    login_limit: int = 10
    register_limit: int = 5
    runner_websocket_url: str = "wss://localhost:8000/api/v1/runner/ws"
    runner_session_heartbeat_seconds: float = 5
    runner_hello_timeout_seconds: float = 10
    runner_session_ttl_seconds: int = 60
    runner_session_operation_timeout_seconds: float = 5
    runner_session_queue_size: int = 32
    cloud_route_id: str | None = None
    internal_route_token: str | None = field(default=None, repr=False)
    assistant_models: tuple[str, ...] = ()
    assistant_api_key: str | None = field(default=None, repr=False)
    assistant_base_url: str | None = None
    assistant_settings_key: str | None = field(default=None, repr=False)
    assistant_trusted_model_origins: tuple[str, ...] = ()
    assistant_timeout_seconds: int = 300
    assistant_lease_seconds: int = 180
    assistant_heartbeat_seconds: int = 60
    snekbox_url: str | None = None

    def __post_init__(self):
        if self.assistant_settings_key is not None:
            try:
                Fernet(self.assistant_settings_key)
            except (TypeError, ValueError):
                raise ValueError("Invalid EVALFORGE_ASSISTANT_SETTINGS_KEY") from None
        if any(origin_of(value) != value or urlsplit(value).path or urlsplit(value).query or urlsplit(value).fragment
               for value in self.assistant_trusted_model_origins):
            raise ValueError("EVALFORGE_ASSISTANT_TRUSTED_MODEL_ORIGINS must contain exact origins")
        if self.snekbox_url is not None:
            origin_of(self.snekbox_url)
            url = urlsplit(self.snekbox_url)
            if url.path not in ("", "/") or url.query or url.fragment:
                raise ValueError("EVALFORGE_SNEKBOX_URL must be an HTTP(S) base URL without a path")
        if len(set(self.assistant_models)) != len(self.assistant_models) or any(
            not name.strip() or len(name) > 200 for name in self.assistant_models
        ):
            raise ValueError("Configure unique nonblank assistant model names")
        if not (0 < self.assistant_heartbeat_seconds < self.assistant_lease_seconds
                and self.assistant_timeout_seconds > 0):
            raise ValueError("Invalid assistant timing; heartbeat must be shorter than the lease")
        if self.assistant_base_url is not None:
            origin_of(self.assistant_base_url)
            url = urlsplit(self.assistant_base_url)
            if url.query or url.fragment:
                raise ValueError("Assistant model URL cannot include a query or fragment")
        if self.cloud_route_id is not None and (
            not isinstance(self.cloud_route_id, str) or not re.fullmatch(CLOUD_ROUTE_ID_PATTERN, self.cloud_route_id)
        ):
            raise ValueError(
                "EVALFORGE_CLOUD_ROUTE_ID must be 1–63 lowercase letters, digits or hyphens, "
                "starting with a letter or digit"
            )
        if not self.allowed_origins or type(self.cookie_secure) is not bool:
            raise ValueError("Configure explicit HTTP origins and a boolean cookie_secure")
        for value in self.allowed_origins:
            url = urlsplit(value)
            if origin_of(value) != value or url.path or url.query or url.fragment:
                raise ValueError("Allowed origins must be exact origins without paths")
            if not self.cookie_secure and url.hostname not in {"localhost", "127.0.0.1", "::1"}:
                raise ValueError("Insecure cookies are only allowed for loopback development")
        for name in ("session_ttl_seconds", "login_limit", "register_limit",
                     "runner_session_ttl_seconds", "runner_session_queue_size"):
            if type(getattr(self, name)) is not int or getattr(self, name) <= 0:
                raise ValueError(f"Invalid server {name}")
        for name in ("runner_session_heartbeat_seconds", "runner_hello_timeout_seconds",
                     "runner_session_operation_timeout_seconds"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"Invalid {name}")
        if self.runner_session_heartbeat_seconds + self.runner_session_operation_timeout_seconds >= self.runner_session_ttl_seconds:
            raise ValueError("Runner heartbeat interval plus operation timeout must be shorter than session TTL")
        try:
            url = urlsplit(self.runner_websocket_url)
            local_ws = (url.scheme == "ws" and not self.cookie_secure
                        and url.hostname in {"localhost", "127.0.0.1", "::1"})
            if (not url.hostname or (url.scheme != "wss" and not local_ws)
                    or url.username is not None or url.password is not None
                    or url.query or url.fragment or not url.path.startswith("/")
                    or (url.port is not None and not 1 <= url.port <= 65535)
                    or any(char.isspace() for char in self.runner_websocket_url)):
                raise ValueError()
        except (ValueError, TypeError):
            raise ValueError("Configure a WSS Runner URL; local HTTP development may explicitly use loopback WS") from None

    @property
    def cookie_name(self) -> str:
        return "__Host-evalforge_session" if self.cookie_secure else "evalforge_session"

    @classmethod
    def from_env(cls, env_file: str | Path = ".env") -> "ServerSettings":
        values = {**dotenv_values(env_file), **os.environ}
        secure = values.get("EVALFORGE_COOKIE_SECURE", "true").lower()
        if secure not in ("true", "false"):
            raise ValueError("EVALFORGE_COOKIE_SECURE must be true or false")
        try:
            ttl = int(values.get("EVALFORGE_SESSION_TTL_SECONDS", "86400"))
            heartbeat_interval = float(values.get("EVALFORGE_RUNNER_SESSION_HEARTBEAT_SECONDS",
                                                  values.get("EVALFORGE_RUNNER_AUTH_CHECK_SECONDS", "5")))
            hello_timeout = float(values.get("EVALFORGE_RUNNER_HELLO_TIMEOUT_SECONDS", "10"))
            runner_ttl = int(values.get("EVALFORGE_RUNNER_SESSION_TTL_SECONDS", "60"))
            operation_timeout = float(values.get("EVALFORGE_RUNNER_SESSION_OPERATION_TIMEOUT_SECONDS", "5"))
            queue_size = int(values.get("EVALFORGE_RUNNER_SESSION_QUEUE_SIZE", "32"))
        except (ValueError, TypeError):
            raise ValueError("Invalid server session timing configuration") from None
        return cls(
            allowed_origins=tuple(value.strip() for value in values.get("EVALFORGE_ALLOWED_ORIGINS", "https://localhost:8000").split(",")),
            cookie_secure=secure == "true", session_ttl_seconds=ttl,
            runner_websocket_url=values.get("EVALFORGE_RUNNER_WS_URL", "wss://localhost:8000/api/v1/runner/ws"),
            runner_session_heartbeat_seconds=heartbeat_interval,
            runner_hello_timeout_seconds=hello_timeout, runner_session_ttl_seconds=runner_ttl,
            runner_session_operation_timeout_seconds=operation_timeout, runner_session_queue_size=queue_size,
            cloud_route_id=values.get("EVALFORGE_CLOUD_ROUTE_ID") or None,
            internal_route_token=values.get("EVALFORGE_INTERNAL_ROUTE_TOKEN") or None,
            assistant_models=tuple(
                name.strip() for name in (values.get("EVALFORGE_ASSISTANT_MODELS") or "").split(",") if name.strip()
            ),
            assistant_api_key=values.get("EVALFORGE_ASSISTANT_API_KEY") or None,
            assistant_base_url=values.get("EVALFORGE_ASSISTANT_BASE_URL") or None,
            assistant_settings_key=values.get("EVALFORGE_ASSISTANT_SETTINGS_KEY") or None,
            assistant_trusted_model_origins=tuple(
                origin.strip() for origin in (values.get("EVALFORGE_ASSISTANT_TRUSTED_MODEL_ORIGINS") or "").split(",")
                if origin.strip()
            ),
            assistant_timeout_seconds=int(values.get("EVALFORGE_ASSISTANT_TIMEOUT_SECONDS", str(cls.assistant_timeout_seconds))),
            assistant_lease_seconds=int(values.get("EVALFORGE_ASSISTANT_LEASE_SECONDS", "180")),
            assistant_heartbeat_seconds=int(values.get("EVALFORGE_ASSISTANT_HEARTBEAT_SECONDS", "60")),
            snekbox_url=values.get("EVALFORGE_SNEKBOX_URL") or None,
        )
