"""Classify terminal failures while preserving the tool loop's recoverable results."""

import re
from typing import Literal

from pydantic_ai.exceptions import ModelAPIError, UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.usage import RunUsage, UsageLimits
from sqlalchemy.exc import SQLAlchemyError

from ..errors import APIError
from ..schemas.assistant import AssistantStop

LimitKind = Literal["model_requests", "tool_calls"]
# PydanticAI exposes retry exhaustion as UnexpectedModelBehavior with the tool name in the message.
_TOOL_RETRIES_EXHAUSTED = re.compile(r"^Tool '([a-zA-Z0-9_.-]{1,128})' exceeded max retries count of \d+\.")


class AssistantLimitExceeded(UsageLimitExceeded):
    def __init__(self, kind: LimitKind):
        super().__init__(f"Assistant limit reached: {kind}")
        self.kind = kind


class AssistantUsageLimits(UsageLimits):
    def check_before_request(self, usage: RunUsage) -> None:
        if self.request_limit is not None and usage.requests >= self.request_limit:
            raise AssistantLimitExceeded("model_requests")
        super().check_before_request(usage)

    def check_before_tool_call(self, projected_usage: RunUsage) -> None:
        if self.tool_calls_limit is not None and projected_usage.tool_calls > self.tool_calls_limit:
            raise AssistantLimitExceeded("tool_calls")
        super().check_before_tool_call(projected_usage)


class AssistantStopError(APIError):
    def __init__(self, status: int, stop: AssistantStop):
        super().__init__(status, stop.code, stop.message)
        self.stop = stop

    def payload(self) -> dict[str, str]:
        return self.stop.model_dump(exclude_none=True)


def classify_stop(exc: Exception) -> AssistantStopError:
    if isinstance(exc, AssistantLimitExceeded):
        label = "模型请求" if exc.kind == "model_requests" else "工具调用"
        return AssistantStopError(422, AssistantStop(
            code="assistant_limit_reached", message=f"已达到本轮{label}上限。", limit_kind=exc.kind,
        ))
    if isinstance(exc, UnexpectedModelBehavior) and (match := _TOOL_RETRIES_EXHAUSTED.match(exc.message)):
        tool_name = match[1]
        return AssistantStopError(502, AssistantStop(
            code="assistant_tool_retries_exhausted", message=f"工具 {tool_name} 的重试额度已用完。", tool_name=tool_name,
        ))
    if isinstance(exc, ModelAPIError):
        return AssistantStopError(502, AssistantStop(code="assistant_model_failed", message="模型服务调用失败。"))
    if isinstance(exc, APIError):
        return AssistantStopError(exc.status, AssistantStop(code=exc.code, message=exc.message))
    if isinstance(exc, SQLAlchemyError):
        return AssistantStopError(503, AssistantStop(code="service_unavailable", message="助手存储暂时不可用。"))
    return AssistantStopError(500, AssistantStop(code="assistant_run_failed", message="助手执行失败。"))
