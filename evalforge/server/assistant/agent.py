import httpx2
from pydantic_ai import Agent, DeferredToolRequests, Tool
from pydantic_ai.models import Model
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from .context import AssistantDeps
from .prompts import INSTRUCTIONS, PLATFORM_SKILL
from .tools import ASSISTANT_TOOLS, WRITE_TOOL_NAMES

_DEFAULT_READ_TOOL_TIMEOUT = 5
_READ_TOOL_TIMEOUTS = {
    "TRACE_get_trace_detail": 10,
    "EVALUATOR_run_unit_tests": 20,
    "EVALUATOR_test_code_evaluator": 20,
}


def build_model(name: str, api_key: str, base_url: str | None, *, http_client: httpx2.AsyncClient | None = None) -> Model:
    return OpenAIChatModel(name, provider=OpenAIProvider(api_key=api_key, base_url=base_url, http_client=http_client))


def build_agent(model: Model) -> Agent[AssistantDeps, str | DeferredToolRequests]:
    tools = []
    for fn in ASSISTANT_TOOLS:
        name = fn.__name__
        is_write = name in WRITE_TOOL_NAMES
        # PydanticAI turns tool timeouts into ModelRetry. Approved writes use the run deadline.
        timeout = None if is_write else _READ_TOOL_TIMEOUTS.get(name, _DEFAULT_READ_TOOL_TIMEOUT)
        tools.append(Tool(fn, requires_approval=is_write, sequential=is_write, timeout=timeout))
    return Agent(model, name="EvalForgeAssistant", deps_type=AssistantDeps, instructions=[INSTRUCTIONS, PLATFORM_SKILL],
                 output_type=[str, DeferredToolRequests], tools=tools)
