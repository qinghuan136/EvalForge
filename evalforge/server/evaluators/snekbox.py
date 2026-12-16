"""Execute Python evaluators via Snekbox's HTTP API."""

import asyncio
import base64
import json
from pathlib import Path
from time import monotonic
from typing import Annotated, Literal

import httpx
from pydantic import BaseModel, Field, StrictInt, ValidationError

from ..errors import APIError
from ..schemas.code_evaluators import (
    CodeEvaluatorContext, CodeEvaluatorPreview, CodeEvaluatorPreviewError, CodeEvaluatorPreviewFailed,
    CodeEvaluatorPreviewResult, CodeEvaluatorPreviewSucceeded, CodeEvaluatorTestFile,
)
from ..schemas.common import StoredText

CONTEXT_LIMIT = 256 * 1024
RESPONSE_LIMIT = 2 * 1024 * 1024
RESULT_LIMIT = 32 * 1024
STDOUT_LIMIT = 8_192
REQUEST_DEADLINE = 15
RESULT_PATH = "result.json"
UNIT_TEST_REPORT_PATH = "test_report.json"
UNIT_TEST_ENTRYPOINT = Path(__file__).with_name("_unit_test_runner.py").read_bytes()

# This script is sent to Snekbox as a file and runs inside the jail.
ENTRYPOINT = b"""import json
from pathlib import Path

from evaluator import evaluate

context = json.loads(Path("context.json").read_text(encoding="utf-8"))
result = evaluate(context)
try:
    encoded = json.dumps(result, allow_nan=False)
except (TypeError, ValueError, RecursionError):
    encoded = "null"
Path("result.json").write_text(encoded, encoding="utf-8")
"""


class _Attachment(BaseModel):
    path: str
    content: str


class _Reply(BaseModel):
    returncode: StrictInt | None
    stdout: str
    files: list[_Attachment]


_Count = Annotated[int, Field(strict=True, ge=0)]


class _UnitTestIssue(BaseModel):
    kind: Literal["failure", "error", "load_error"]
    test: Annotated[StoredText, Field(max_length=100)] | None
    message: Annotated[StoredText, Field(max_length=600)]


class _UnitTestReport(BaseModel):
    tests_run: _Count
    passed: _Count
    failures: _Count
    errors: _Count
    skipped: _Count
    expected_failures: _Count
    unexpected_successes: _Count
    load_errors: _Count
    issues: list[_UnitTestIssue] = Field(max_length=6)


class UnitTestRun(BaseModel):
    status: Literal["passed", "failed", "test_load_failed", "no_tests_found", "no_tests_passed"]
    report: _UnitTestReport
    duration_ms: int
    stdout: str


def _file(path: str, contents: bytes) -> dict[str, str]:
    return {"path": path, "content": base64.b64encode(contents).decode("ascii")}


def _unavailable() -> APIError:
    return APIError(503, "sandbox_unavailable", "评分沙箱暂时不可用")


def _result_file(reply: _Reply, path: str) -> bytes | None:
    files = [file.content for file in reply.files if file.path == path]
    if len(files) != 1 or len(files[0]) > 4 * ((RESULT_LIMIT + 2) // 3):
        return None
    try:
        result = base64.b64decode(files[0], validate=True)
    except ValueError:
        return None
    return result if len(result) <= RESULT_LIMIT else None


def _stdout(reply: _Reply) -> str:
    # Tool output can be saved to a PostgreSQL JSONB conversation.
    return reply.stdout[:STDOUT_LIMIT].replace("\x00", "\\0").encode("utf-8", errors="replace").decode()[:STDOUT_LIMIT]


def _parse_reply(reply: _Reply, duration_ms: int) -> CodeEvaluatorPreview:
    stdout = _stdout(reply)
    if reply.returncode == 137:
        code, message = "sandbox_resource_limit", "代码执行超过沙箱资源限制"
    elif reply.returncode != 0:
        code, message = "evaluator_execution_failed", "Python 评分代码执行失败"
    else:
        result = _result_file(reply, RESULT_PATH)
        if result is not None:
            try:
                parsed = CodeEvaluatorPreviewResult.model_validate_json(result)
                return CodeEvaluatorPreviewSucceeded(result=parsed, duration_ms=duration_ms, stdout=stdout)
            except ValidationError:
                pass
        code, message = "invalid_evaluator_result", "返回值须为 JSON 对象，并提供有效的 score 或 label"

    return CodeEvaluatorPreviewFailed(error=CodeEvaluatorPreviewError(code=code, message=message),
                                      duration_ms=duration_ms, stdout=stdout)


class SnekboxClient:
    def __init__(self, http: httpx.AsyncClient):
        self.http = http

    async def execute(self, source_code: str, context: CodeEvaluatorContext) -> CodeEvaluatorPreview:
        context_json = context.model_dump_json().encode("utf-8")
        if len(context_json) > CONTEXT_LIMIT:
            raise APIError(422, "invalid_request", "评分 context 的 JSON 大小不能超过 256 KiB")
        reply, duration_ms = await self._execute(["main.py"], [
            _file("main.py", ENTRYPOINT),
            _file("evaluator.py", source_code.encode("utf-8")),
            _file("context.json", context_json),
        ])
        return _parse_reply(reply, duration_ms)

    async def run_unit_tests(self, source_code: str, test_files: list[CodeEvaluatorTestFile]) -> UnitTestRun:
        if len({file.name.lower() for file in test_files}) != len(test_files):
            raise APIError(422, "invalid_request", "测试文件名不能重复")
        source = source_code.encode("utf-8")
        tests = [(file.name, file.source_code.encode("utf-8")) for file in test_files]
        if len(source) + sum(len(content) for _, content in tests) > CONTEXT_LIMIT:
            raise APIError(422, "invalid_request", "评分源码和测试文件总大小不能超过 256 KiB")
        reply, duration_ms = await self._execute(
            ["run_tests.py", *(name.removesuffix(".py") for name, _ in tests)],
            [_file("run_tests.py", UNIT_TEST_ENTRYPOINT), _file("evaluator.py", source),
             *(_file(name, content) for name, content in tests)],
        )
        if reply.returncode == 137:
            raise APIError(422, "sandbox_resource_limit", "单测执行超过沙箱资源限制")
        if reply.returncode != 0:
            raise APIError(422, "unit_test_execution_failed", "单测进程异常退出，未取得有效报告")
        raw = _result_file(reply, UNIT_TEST_REPORT_PATH)
        if raw is None:
            raise APIError(422, "invalid_unit_test_report", "沙箱未返回有效的单测报告")
        try:
            report = _UnitTestReport.model_validate_json(raw)
        except ValidationError:
            raise APIError(422, "invalid_unit_test_report", "沙箱未返回有效的单测报告") from None

        if report.load_errors:
            status = "test_load_failed"
        elif report.failures or report.errors or report.unexpected_successes:
            status = "failed"
        elif not report.tests_run:
            status = "no_tests_found"
        elif not report.passed:
            status = "no_tests_passed"
        else:
            status = "passed"
        return UnitTestRun(status=status, report=report, duration_ms=duration_ms, stdout=_stdout(reply))

    async def _execute(self, args: list[str], files: list[dict[str, str]]) -> tuple[_Reply, int]:
        started = monotonic()
        body = bytearray()
        try:
            async with asyncio.timeout(REQUEST_DEADLINE):
                async with self.http.stream("POST", "/eval", json={"args": args, "files": files}) as response:
                    response.raise_for_status()
                    async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                        if len(body) + len(chunk) > RESPONSE_LIMIT:
                            raise _unavailable()
                        body.extend(chunk)
            reply = _Reply.model_validate_json(body)
        except (TimeoutError, httpx.HTTPError, ValidationError):
            raise _unavailable() from None
        if reply.returncode in (None, 255):
            raise _unavailable()
        return reply, int((monotonic() - started) * 1000)
