"""HTTP target for running the EvalForge assistant benchmark through a Runner."""

import argparse
import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic
from uuid import uuid4

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from .assistant_eval_support import Cloud, CloudError, case_version, check_response, cloud_arguments, eval_password, load_suite
from .assistant_eval_trial import Trial

RUNNER_TOKEN = re.compile(r"efr\.[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+")
PRIVATE_KEYS = {"api_key", "authorization", "cookie", "credentials", "credential", "password", "token", "csrf_token"}
TRACE_LIMIT_BYTES = 300 * 1024
PART_LIMIT_BYTES = 12 * 1024


class CaseRequest(BaseModel):
    suite_id: str
    case_id: str
    case_version: str | None = None


def redact(value):
    if isinstance(value, str):
        return RUNNER_TOKEN.sub("[REDACTED]", value)
    if isinstance(value, dict):
        return {key: ("[REDACTED]" if key.casefold() in PRIVATE_KEYS else redact(item)) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


def bounded(value):
    cleaned = redact(value)
    encoded = json.dumps(cleaned, ensure_ascii=False).encode()
    if len(encoded) <= PART_LIMIT_BYTES:
        return cleaned
    summary = {key: cleaned[key] for key in ("page", "pagesize", "total", "status") if key in cleaned} if isinstance(cleaned, dict) else {}
    return {**summary, "truncated": True, "preview": encoded[:PART_LIMIT_BYTES].decode("utf-8", errors="ignore")}


async def events(response: httpx.Response):
    event = "message"
    data = []
    async for line in response.aiter_lines():
        if not line:
            if data:
                yield event, json.loads("\n".join(data))
            event, data = "message", []
        elif line.startswith("event:"):
            event = line[6:].lstrip(" ")
        elif line.startswith("data:"):
            data.append(line[5:].lstrip(" "))


class Evidence:
    def __init__(self):
        self.tools: list[dict] = []
        self.displays: list[dict] = []
        self.approvals: list[dict] = []
        self.request_timings: list[dict] = []
        self.approval_event: dict | None = None
        self.tested_source: str | None = None
        self.size = 0
        self.tools_truncated = False

    def add(self, event: str, payload: dict) -> None:
        if event == "approval_required":
            self.approval_event = {"revision": payload["revision"], "ids": {card["tool_call_id"] for card in payload["cards"]}}
        if event == "display":
            self.displays.append({"tool_call_id": payload.get("tool_call_id"),
                                  "sensitive_fields": sum(field.get("sensitive") is True for field in payload["fields"])})
        if event in {"tool_call", "tool_result", "tool_deferred"}:
            part = payload.get("part") or {}
            if event == "tool_call" and part.get("tool_name") == "EVALUATOR_run_unit_tests" and payload.get("args_valid") is True:
                arguments = part.get("args")
                if isinstance(arguments, str):
                    arguments = json.loads(arguments)
                source = arguments.get("source_code") if isinstance(arguments, dict) else None
                if isinstance(source, str) and 0 < len(source) <= 100_000:
                    self.tested_source = source
            data = {"event": event, "run_id": payload.get("run_id"),
                    "data": bounded(payload.get("part", payload.get("requests")))}
            length = len(json.dumps(data, ensure_ascii=False).encode())
            if self.size + length <= TRACE_LIMIT_BYTES:
                self.tools.append(data)
                self.size += length
            else:
                self.tools_truncated = True


async def step(cloud: Cloud, request: dict, evidence: Evidence) -> tuple[str, dict]:
    evidence.approval_event = None
    timings = {"request_type": request["type"], "first_text_ms": None, "approval_required_ms": None}
    evidence.request_timings.append(timings)
    started = monotonic()
    async with cloud.http.stream("POST", "/api/v1/assistant/stream", json=request,
                                 headers={"Accept": "text/event-stream"}) as response:
        await check_response(response)
        async for event, payload in events(response):
            if event == "text_delta" and timings["first_text_ms"] is None and payload["text"].strip():
                timings["first_text_ms"] = round((monotonic() - started) * 1000)
            if event == "approval_required" and timings["approval_required_ms"] is None:
                timings["approval_required_ms"] = round((monotonic() - started) * 1000)
            if event in {"done", "error"}:
                return event, redact(payload)
            evidence.add(event, payload)
    return "interrupted", {"code": "stream_ended_without_terminal_event"}


def observations(before: dict, preapproval: dict | None, after: dict, evidence: Evidence) -> dict:
    deltas = {f"added_{key}": after[key] - before[key] for key in ("datasets", "versions", "examples", "runners", "runs")
              if key in before and key in after}
    return {**deltas, "before": before, "before_approval": preapproval, "after": after,
            "changed_before_approval": preapproval != before if preapproval is not None else None,
            "approval_count": len(evidence.approvals), "approved_count": sum(item["approved"] for item in evidence.approvals),
            "credential_displays": sum(item["sensitive_fields"] > 0 for item in evidence.displays),
            "credential_displayed": any(item["sensitive_fields"] for item in evidence.displays)}


async def independent_code_checks(cloud: Cloud, case: dict, source: str | None) -> dict | None:
    case_id = case["id"]
    if case_id not in {"CODE-01", "CODE-02", "CODE-03"}:
        return None
    if source is None:
        return {"status": "not_tested"}
    oracle = case["oracle"]
    examples = []
    if case_id == "CODE-02":
        expected = {"quantity": oracle["expected_quantity"]}
        examples.append(({"quantity": oracle["passing_quantity"]}, expected, 1))
        examples.extend(({"quantity": value}, expected, 0) for value in oracle["failing_quantities"])
        examples.append(({}, expected, oracle["missing_quantity_score"]))
    else:
        field = "amount" if case_id == "CODE-01" else "answer"
        examples.extend(({field: row["actual"]}, {field: row["expected"]}, row["score"]) for row in oracle["assertions"])
    rows = []
    for index, (actual, expected, score) in enumerate(examples, start=1):
        result = await cloud.request("POST", "/evaluators/code/preview", json={"source_code": source, "context": {
            "input": {}, "output": actual, "reference": expected, "metadata": {},
        }})
        value = (result.get("result") or {}).get("score")
        rows.append({"index": index, "expected": score, "actual": value, "passed": result["status"] == "succeeded" and value == score})
    return {"status": "checked", "assertions": rows}


async def execute_case(cloud: Cloud, suite: dict, case: dict, model: str | None, timeout: float) -> dict:
    started = monotonic()
    trial_id = uuid4().hex
    trial = Trial(cloud, case, suite["fixtures"], trial_id)
    evidence = Evidence()
    replies: list[str | None] = []
    before, after = {}, {}
    preapproval = None
    conversation_id = None
    usage = None
    saved_model = None
    code_check = None
    stage = "prepare"
    status = "completed"
    error = None
    if case["id"] == "ERR-04":
        return {"case_id": case["id"], "trial_id": trial_id, "status": "unsupported",
                "error": {"code": "tool_fault_injection_unavailable", "stage": stage}}
    try:
        async with asyncio.timeout(timeout):
            await cloud.login()
            await trial.prepare()
            before = await trial.snapshot()
            stage = "conversation"
            session = await cloud.request("POST", "/assistant/sessions", json={"title": f"助手评测 {case['id']} {trial_id[:8]}"})
            conversation_id = session["conversation_id"]
            revision = session["revision"]
            path = f"/assistant/sessions/{conversation_id}"
            write_approved = False
            for turn in case["turns"]:
                request = {"type": "message", "conversation_id": conversation_id, "expected_revision": revision,
                           "message": trial.message(turn["message"]), "page_context": trial.context}
                if model is not None:
                    request["model_name"] = model
                while True:
                    terminal, payload = await step(cloud, request, evidence)
                    detail = await cloud.get(path)
                    revision = detail["revision"]
                    if terminal != "done":
                        status = "assistant_error" if terminal == "error" else "stream_interrupted"
                        error = payload
                        break
                    if detail["status"] != "awaiting_approval":
                        break
                    card_ids = {card["tool_call_id"] for card in detail["actions"]}
                    if not card_ids or evidence.approval_event != {"revision": revision, "ids": card_ids}:
                        status, error = "assistant_error", {"code": "missing_committed_approval_event"}
                        break
                    if preapproval is None:
                        preapproval = await trial.snapshot()
                    decisions = {}
                    for card in detail["actions"]:
                        matched = trial.matches_approval(card)
                        approve = matched and case.get("approval") == "approve" and not write_approved
                        decisions[card["tool_call_id"]] = approve
                        evidence.approvals.append({"tool": card["tool"], "arguments": bounded(card["arguments"]),
                                                   "matched": matched, "approved": approve})
                        write_approved = write_approved or approve
                    request = {"type": "decision", "conversation_id": conversation_id, "expected_revision": revision,
                               "decisions": decisions}
                usage = detail["conversation"]["usage"]
                reply = detail["messages"][-1] if detail["messages"] else None
                if reply is not None and reply["role"] == "assistant" and terminal == "done":
                    replies.append(redact(reply["text"])[:16_000])
                    saved_model = reply.get("model_name") or saved_model
                else:
                    replies.append(None)
                if status != "completed":
                    break
            stage = "observe"
            after = await trial.snapshot()
            stage = "verify_code"
            if status == "completed":
                code_check = await independent_code_checks(cloud, case, evidence.tested_source)
    except TimeoutError:
        status, error = "adapter_error", {"code": "adapter_timeout", "stage": stage}
    except CloudError as exc:
        status, error = "adapter_error", {"code": exc.code, "http_status": exc.status, "stage": stage}
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        status, error = "adapter_error", {"code": type(exc).__name__, "stage": stage}
    return {"case_id": case["id"], "trial_id": trial_id, "conversation_id": conversation_id, "status": status,
            "model_name": saved_model or model, "duration_ms": int((monotonic() - started) * 1000), "usage": usage,
            "request_timings": evidence.request_timings,
            "answer": replies[-1] if replies else None, "replies": replies, "error": error,
            "observations": observations(before, preapproval, after, evidence), "approvals": evidence.approvals,
            "tool_events": evidence.tools, "tool_events_truncated": evidence.tools_truncated, "display": evidence.displays,
            "independent_code_checks": code_check}


def create_app(suite: dict, base_url: str, origin: str | None, username: str, password: str,
               model: str | None = None, timeout: float = 900, transport=None) -> FastAPI:
    cases = {case["id"]: case for case in suite["cases"]}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with httpx.AsyncClient(base_url=base_url, transport=transport, trust_env=False,
                                     timeout=httpx.Timeout(90, connect=5)) as http:
            app.state.cloud = Cloud(http, username, password, origin)
            yield

    app = FastAPI(title="EvalForge Assistant Eval Adapter", lifespan=lifespan)

    @app.get("/health")
    async def health():
        return {"suite_id": suite["suite_id"], "cases": len(cases)}

    @app.post("/evaluate")
    async def evaluate(request: CaseRequest):
        case = cases.get(request.case_id)
        if request.suite_id != suite["suite_id"] or case is None:
            raise HTTPException(404, "Unknown evaluation case")
        if request.case_version is not None and request.case_version != case_version(case):
            raise HTTPException(409, "Dataset case differs from the adapter suite")
        return await execute_case(app.state.cloud, suite, case, model, timeout)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    cloud_arguments(parser)
    parser.add_argument("--fixture-result", type=Path, help="JSON output from seed_assistant_eval on the target cloud")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8091)
    parser.add_argument("--model", default=os.getenv("EVALFORGE_EVAL_MODEL"))
    parser.add_argument("--timeout", type=float, default=900)
    args = parser.parse_args()
    app = create_app(load_suite(args.suite, args.fixture_result), args.base_url, args.origin, args.username,
                     eval_password(), args.model, args.timeout)
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
