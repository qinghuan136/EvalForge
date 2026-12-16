"""助手的一轮对话、隔离和租约；用 FunctionModel 跑真实 Pydantic AI 工具循环。"""

import asyncio
import base64
import json
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import httpx
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai import ModelMessagesTypeAdapter
from pydantic_ai.messages import ModelRequest
from evalforge.db.models import AssistantMessage as LegacyMessage, AssistantSession as LegacySession
from sqlalchemy import func, select, update
from sqlalchemy.exc import OperationalError

from api_support import APITestCase
from evalforge.db.models import AssistantConversationEntry as AssistantMessage, AssistantConversationRecord as AssistantSession, Dataset, DatasetExample, DatasetExampleRevision, DatasetVersion, Experiment, ExperimentConfig, ExperimentDatasetExample, Job, JobEvaluation, Runner
from evalforge.server.assistant.prompts import PLATFORM_SKILL
from evalforge.server.assistant.tools import ASSISTANT_TOOLS
from evalforge.server.evaluators.snekbox import SnekboxClient
from evalforge.server.schemas.page_context import PageContextCatalog

SESSIONS = "/api/v1/assistant/sessions"
SSE = {"Accept": "text/event-stream"}


class AssistantAPITests(APITestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.register()
        await self.login()
        self.user_id = (await self.user()).id
        async with self.database.transaction() as db:
            dataset = Dataset(name="助手数据集", user_id=self.user_id)
            version = DatasetVersion(dataset=dataset)
            config = ExperimentConfig(config_group_id=uuid4(), version=1, user_id=self.user_id, dataset=dataset,
                                      runner=Runner(owner_user_id=self.user_id, name="测试 Runner"),
                                      name="问答实验", agent_target_id="test")
            experiment = Experiment(experiment_config=config, name="问答实验", dataset=dataset, dataset_version=version,
                                    user_id=self.user_id, repetitions=1, status="running")
            db.add(experiment)
            await db.flush()
            self.experiment_id = experiment.id
        self.service = self.app.state.assistant
        self.service.config = replace(self.config, assistant_api_key="unused", assistant_models=("model-a", "model-b"))
        response = await self.client.post(SESSIONS, json={"title": "实验会话"})
        self.assertEqual(response.status_code, 201, response.text)
        self.session_id = response.json()["conversation_id"]
        self.revisions = {0: response.json()["revision"]}
        self.path = f"{SESSIONS}/{self.session_id}"

    async def chat(self, version=0, text="跑到哪里了？", model="model-a", **overrides):
        response = await self.client.post(self.path + "/chat", json=self.chat_body(version, text, model, **overrides))
        if response.status_code == 200:
            self.revisions[version + 1] = response.json()["revision"]
        return response

    def chat_body(self, version=0, text="跑到哪里了？", model="model-a", **overrides):
        return {
            "experiment_id": self.experiment_id, "expected_revision": self.revisions[version],
            "message": text, "model_name": model, **overrides,
        }

    async def open_asgi_stream(self, received: asyncio.Queue, disconnected: asyncio.Event):
        body = self.chat_body(experiment_id=None, page_context={"type": "experiment", "id": self.experiment_id})
        request = self.client.build_request("POST", self.path + "/chat", headers=SSE, json=body)
        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
            "method": request.method, "headers": [(key.lower(), value) for key, value in request.headers.raw],
            "scheme": request.url.scheme,
            "path": request.url.path, "raw_path": request.url.raw_path, "query_string": b"",
            "server": (request.url.host, request.url.port), "client": ("127.0.0.1", 1234), "root_path": "",
        }
        body_sent = False

        async def receive():
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": request.content}
            await disconnected.wait()
            return {"type": "http.disconnect"}

        # HTTPX ASGITransport buffers the entire response, so observe raw ASGI frames here.
        await self.app(scope, receive, received.put)

    async def test_real_tool_calls_round_trip_in_history_and_allow_model_switch(self):
        seen_history = []

        def build_model(name, *_):
            def respond(messages, info):
                tail = messages[-1].parts[-1]
                if not isinstance(tail, ToolReturnPart):
                    seen_history.append([part.tool_call_id for message in messages for part in message.parts
                                         if isinstance(part, ToolReturnPart)])
                    self.assertIn("EXPERIMENT_get_experiment_detail", {tool.name for tool in info.function_tools})
                    return ModelResponse(parts=[ToolCallPart("EXPERIMENT_get_experiment_detail",
                                                          {"experiment_id": self.experiment_id}, tool_call_id=name)])
                self.assertEqual(tail.content["experiment_id"], self.experiment_id)
                self.assertEqual(tail.content["status"], "running")
                return ModelResponse(parts=[TextPart("实验正在执行")], provider_name="test-provider")
            return FunctionModel(respond, model_name=f"{name}-resolved")

        with patch("evalforge.server.services.assistant.build_model", side_effect=build_model):
            first = await self.chat()
            self.assertEqual(first.status_code, 200, first.text)
            blocked = await self.chat()
            self.assertEqual(blocked.json()["error"]["code"], "assistant_history_changed")
            second = await self.chat(version=1, text="再核对一下。", model="model-b")
            self.assertEqual(second.status_code, 200, second.text)

        self.assertEqual(seen_history, [[], ["model-a"]])
        detail = await self.client.get(self.path)
        self.assertEqual(detail.headers.get("cache-control"), "no-store")
        self.assertEqual(detail.json()["revision"], second.json()["revision"])
        self.assertNotEqual(detail.json()["revision"], first.json()["revision"])
        visible = detail.json()["messages"]
        self.assertEqual([m["role"] for m in visible], ["user", "assistant", "user", "assistant"])
        self.assertEqual([m["model_name"] for m in visible], [None, "model-a-resolved", None, "model-b-resolved"])
        self.assertEqual(visible[-1]["source_experiment_id"], self.experiment_id)
        conversation = detail.json()["conversation"]
        self.assertEqual(conversation["conversation_id"], self.session_id)
        self.assertEqual(conversation["revision"], detail.json()["revision"])
        self.assertEqual([part["tool_call_id"] for message in conversation["messages"] for part in message["parts"]
                          if part["part_kind"] == "tool-return"], ["model-a", "model-b"])
        self.assertTrue(all(message["run_id"] for message in conversation["messages"]))
        self.assertFalse(any("instructions" in message for message in conversation["messages"]))
        async with self.database.transaction() as db:
            rows = (await db.scalars(select(AssistantMessage).order_by(AssistantMessage.id))).all()
            self.assertEqual([m.message["kind"] for m in rows], ["request", "response", "request", "response"] * 2)

    async def test_runner_tool_checks_ownership_without_page_context(self):
        own = (await self.client.post("/api/v1/runners", json={"name": "本人的 Runner"})).json()
        other = self.new_client()
        await self.register("bob", other)
        await self.login(other, username="bob")
        foreign = (await other.post("/api/v1/runners", json={"name": "别人的 Runner"})).json()

        def respond(messages, _):
            returns = [part for part in messages[-1].parts if isinstance(part, ToolReturnPart)]
            if not returns:
                return ModelResponse(parts=[
                    ToolCallPart("RUNNER_get_runner_detail", {"runner_id": record["runner"]["runner_id"]}, tool_call_id=key)
                    for key, record in (("own", own), ("foreign", foreign))
                ])
            by_id = {part.tool_call_id: part.content for part in returns}
            self.assertEqual(by_id["own"]["name"], "本人的 Runner")
            self.assertEqual(by_id["own"]["connection"]["phase"], "disconnected")
            self.assertNotIn("credential", by_id["own"])
            self.assertEqual(by_id["foreign"]["error"]["code"], "runner_not_found")
            return ModelResponse(parts=[TextPart("查询完成")])

        with patch("evalforge.server.services.assistant.build_model", return_value=FunctionModel(respond)):
            response = await self.chat(experiment_id=None)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["actions"], [])

    async def test_comparison_tools_read_owned_runs_and_return_both_trace_ids(self):
        async with self.database.transaction() as db:
            baseline = await db.get(Experiment, self.experiment_id)
            baseline.status = "completed"
            baseline.execution_config = {"evaluators": [{
                "name": "match", "evaluator_key": "exact_match", "input_mapping": {},
                "output_configs": [{"name": "match", "optimization_direction": "MAXIMIZE"}],
            }]}
            candidate = Experiment(experiment_config_id=baseline.experiment_config_id, name="对比 Run",
                                   dataset_id=baseline.dataset_id, dataset_version_id=baseline.dataset_version_id,
                                   user_id=self.user_id, repetitions=1, status="completed",
                                   execution_config=baseline.execution_config)
            example = DatasetExample(dataset_id=baseline.dataset_id)
            db.add_all([candidate, example])
            await db.flush()
            revision = DatasetExampleRevision(dataset_example_id=example.id,
                                              dataset_version_id=baseline.dataset_version_id,
                                              revision_kind="CREATE", input={"question": "test"}, output={"answer": "yes"})
            db.add(revision)
            await db.flush()
            traces = ["1" * 32, "2" * 32]
            for run, trace_id, score in zip((baseline, candidate), traces, (1, 0), strict=True):
                db.add(ExperimentDatasetExample(experiment_id=run.id, dataset_example_id=example.id,
                                                dataset_example_revision_id=revision.id))
                job = Job(experiment_id=run.id, dataset_example_id=example.id, repetition_number=1, status="succeeded",
                          trace_id=trace_id, output={"task_output": {"score": score}})
                db.add(job)
                await db.flush()
                db.add(JobEvaluation(experiment_run_id=job.id, name="match", annotator_kind="CODE", score=score,
                                     start_time=job.created_at, end_time=job.created_at))
            pair = {"baseline_run_id": baseline.id, "candidate_run_id": candidate.id}
            sample = {"example_id": example.id, "repetition_number": 1}
            dataset_id = baseline.dataset_id

        calls = {
            "list": ("EXPERIMENT_list_runs", {"dataset_id": dataset_id, "status": "completed", "pagesize": 2}),
            "summary": ("EXPERIMENT_get_run_comparison_summary", pair),
            "samples": ("EXPERIMENT_list_run_comparison_samples",
                        {**pair, "metric_key": "match", "change": "regressed", "pagesize": 1}),
            "detail": ("EXPERIMENT_get_run_comparison_sample_detail", {**pair, **sample}),
        }

        async def read(client, path, revision):
            results = {}

            def respond(messages, info):
                returns = [part for part in messages[-1].parts if isinstance(part, ToolReturnPart)]
                if returns:
                    results.update((part.tool_call_id, part.content) for part in returns)
                    return ModelResponse(parts=[TextPart("对比查询完成")])
                self.assertTrue({name for name, _ in calls.values()} <= {tool.name for tool in info.function_tools})
                return ModelResponse(parts=[ToolCallPart(name, arguments, tool_call_id=key)
                                            for key, (name, arguments) in calls.items()])

            with patch("evalforge.server.services.assistant.build_model", return_value=FunctionModel(respond)):
                response = await client.post(path + "/chat", json={"expected_revision": revision, "message": "对比两次 Run"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["actions"], [])
            self.assertEqual(results.keys(), calls.keys())
            return results

        results = await read(self.client, self.path, self.revisions[0])
        self.assertEqual({run["experiment_id"] for run in results["list"]["items"]}, set(pair.values()))
        metric = results["summary"]["metrics"][0]
        self.assertEqual((metric["valid_pairs"], metric["delta"], metric["regressed_pairs"]), (1, -1, 1))
        rows = results["samples"]["items"]
        self.assertEqual(results["samples"]["total"], 1)
        self.assertEqual({key: rows[0][key] for key in sample}, sample)
        detail = results["detail"]
        self.assertEqual(detail["shared_sample"]["input"], {"question": "test"})
        self.assertEqual([detail[side]["trace_id"] for side in ("baseline", "candidate")], traces)

        other = self.new_client()
        await self.register("bob", other)
        await self.login(other, username="bob")
        session = (await other.post(SESSIONS, json={})).json()
        denied = await read(other, f"{SESSIONS}/{session['conversation_id']}", session["revision"])
        self.assertEqual(denied["list"]["total"], 0)
        for key in ("summary", "samples", "detail"):
            self.assertEqual(denied[key]["error"]["code"], "experiment_not_found")

    async def call_evaluator_tool(self, name, cases, client=None):
        client = self.client if client is None else client
        session = await client.post(SESSIONS, json={"title": "评分器测试"})
        self.assertEqual(session.status_code, 201, session.text)
        session = session.json()
        results = {}

        def respond(messages, _):
            returns = [part for part in messages[-1].parts if isinstance(part, ToolReturnPart)]
            if returns:
                results.update((part.tool_call_id, part.content) for part in returns)
                return ModelResponse(parts=[TextPart("测试结束")])
            return ModelResponse(parts=[ToolCallPart(name, arguments, tool_call_id=key)
                                        for key, arguments in cases.items()])

        with patch("evalforge.server.services.assistant.build_model", return_value=FunctionModel(respond)):
            response = await client.post(f"{SESSIONS}/{session['conversation_id']}/chat", json={
                "message": "测试评分器", "expected_revision": session["revision"],
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["actions"], [])
        self.assertEqual(results.keys(), cases.keys())
        return results

    async def test_evaluator_unit_tool_runs_multiple_files_and_reports_failures(self):
        normal_test = {"name": "test_value.py", "source_code":
                       "import unittest\nfrom evaluator import value\n"
                       "class TestValue(unittest.TestCase):\n"
                       "    def test_value(self): self.assertEqual(value(), 2)\n"}
        second_test = {"name": "test_other.py", "source_code":
                       "import unittest\nfrom evaluator import value\n"
                       "class TestOther(unittest.TestCase):\n"
                       "    def test_type(self): self.assertIsInstance(value(), int)\n"}
        source = "def value(): return 1"

        async def sandbox(request):
            self.assertEqual(request.url.path, "/eval")
            payload = json.loads(request.content)
            files = {item["path"]: base64.b64decode(item["content"]) for item in payload["files"]}
            self.assertEqual(payload["args"], ["run_tests.py", *(
                name.removesuffix(".py") for name in files if name.startswith("test_")
            )])
            if "test_resource.py" in files:
                return httpx.Response(200, json={"returncode": 137, "stdout": "", "files": []})
            # Execute only the fixtures supplied by this test, emulating Snekbox's file transport.
            with TemporaryDirectory() as directory:
                for name, contents in files.items():
                    (Path(directory) / name).write_bytes(contents)
                run = await asyncio.to_thread(
                    subprocess.run, [sys.executable, *payload["args"]], cwd=directory,
                    capture_output=True, text=True, encoding="utf-8", timeout=10,
                )
                report = (Path(directory) / "test_report.json").read_bytes()
            return httpx.Response(200, json={"returncode": run.returncode, "stdout": run.stdout + run.stderr, "files": [
                {"path": "test_report.json", "content": base64.b64encode(report).decode("ascii")},
            ]})

        cases = {
            "before": {"source_code": source, "test_files": [normal_test, second_test]},
            "after": {"source_code": source.replace("1", "2"), "test_files": [normal_test, second_test]},
            "syntax": {"source_code": source, "test_files": [{"name": "test_broken.py", "source_code": "def ("}]},
            "empty": {"source_code": source, "test_files": [{"name": "test_empty.py", "source_code": "# no test"}]},
            "duplicate": {"source_code": source, "test_files": [normal_test, normal_test]},
            "limit": {"source_code": source, "test_files": [{"name": "test_resource.py", "source_code": "# limit"}]},
        }
        async with httpx.AsyncClient(base_url="http://snekbox.test", transport=httpx.MockTransport(sandbox)) as http:
            self.service.sandbox = SnekboxClient(http)
            results = await self.call_evaluator_tool("EVALUATOR_run_unit_tests", cases)

        self.assertEqual(results["before"]["status"], "failed")
        self.assertEqual(results["before"]["report"]["tests_run"], 2)
        self.assertEqual(results["before"]["report"]["passed"], 1)
        issue = results["before"]["report"]["issues"][0]
        self.assertEqual(issue["test"], "test_value.TestValue.test_value")
        self.assertIn("1 != 2", issue["message"])
        self.assertEqual((results["after"]["status"], results["after"]["report"]["passed"]), ("passed", 2))
        self.assertEqual(results["syntax"]["status"], "test_load_failed")
        self.assertIn("SyntaxError", results["syntax"]["report"]["issues"][0]["message"])
        self.assertEqual(results["empty"]["status"], "no_tests_found")
        self.assertEqual(results["duplicate"]["error"]["code"], "invalid_request")
        self.assertEqual(results["limit"]["error"]["code"], "sandbox_resource_limit")

    async def test_evaluator_preview_tool_runs_owned_job_snapshot_without_saving_scores(self):
        inline = {"input": {}, "reference": {}, "output": None, "metadata": {}}
        snapshot = {"input": {"q": "hello"}, "reference": {"answer": "yes"},
                    "output": ["no"], "metadata": {"original": True}}
        async with self.database.transaction() as db:
            experiment = await db.get(Experiment, self.experiment_id)
            example = DatasetExample(dataset_id=experiment.dataset_id)
            revision = DatasetExampleRevision(
                dataset_example=example, dataset_version_id=experiment.dataset_version_id, revision_kind="CREATE",
                input=snapshot["input"], output=snapshot["reference"], metadata_=snapshot["metadata"],
            )
            job = Job(experiment=experiment, dataset_example=example, repetition_number=1,
                      status="succeeded", output={"task_output": snapshot["output"]})
            db.add_all([job, ExperimentDatasetExample(experiment=experiment, dataset_example=example,
                                                      dataset_example_revision=revision)])
            await db.flush()
            historical = {"experiment_id": experiment.id, "job_id": job.job_id}

        received = []
        source = "def evaluate(context): return {'score': 0}"

        def sandbox(request):
            payload = json.loads(request.content)
            files = {item["path"]: base64.b64decode(item["content"]) for item in payload["files"]}
            self.assertEqual(payload["args"], ["main.py"])
            self.assertEqual(files["evaluator.py"].decode(), source)
            received.append(json.loads(files["context.json"]))
            return httpx.Response(200, json={"returncode": 0, "stdout": "", "files": [
                {"path": "result.json", "content": base64.b64encode(b'{"score":0}').decode("ascii")},
            ]})

        other = self.new_client()
        await self.register("bob", other)
        await self.login(other, username="bob")
        tool_name = "EVALUATOR_test_code_evaluator"
        async with httpx.AsyncClient(base_url="http://snekbox.test", transport=httpx.MockTransport(sandbox)) as http:
            self.service.sandbox = SnekboxClient(http)
            results = await self.call_evaluator_tool(tool_name, {
                "job": {"source_code": source, **historical},
                "inline": {"source_code": source, "context": inline},
                "mixed": {"source_code": source, "context": inline, **historical},
            })
            foreign = await self.call_evaluator_tool(tool_name, {"job": {"source_code": source, **historical}}, other)
        self.assertCountEqual(received, [inline, snapshot])
        for key in ("job", "inline"):
            self.assertEqual((results[key]["status"], results[key]["result"]["score"]), ("succeeded", 0))
        self.assertEqual(results["mixed"]["error"]["code"], "invalid_request")
        self.assertEqual(foreign["job"]["error"]["code"], "experiment_not_found")
        async with self.database.transaction() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(JobEvaluation)), 0)

    async def test_evaluator_lookup_returns_owner_draft_with_hash(self):
        root = "/api/v1/evaluators/code"
        item = (await self.client.post(root, json={"name": "状态评分"})).json()
        source = "def evaluate(context): return {'label': '通过'}"
        self.assertEqual((await self.client.patch(f"{root}/{item['id']}/draft", json={"source_code": source})).status_code, 200)
        listing = await self.call_evaluator_tool("EVALUATOR_list_evaluators", {"list": {}})
        self.assertEqual([row["id"] for row in listing["list"]["items"]], [item["id"]])
        self.assertNotIn("draft_source_code", listing["list"]["items"][0])
        cases = {"get": {"evaluator_id": item["id"]}}
        detail = (await self.call_evaluator_tool("EVALUATOR_get_evaluator_detail", cases))["get"]
        self.assertEqual(detail["draft_source_code"], source)
        self.assertEqual(detail["draft_hash"], sha256(source.encode()).hexdigest())

        other = self.new_client()
        await self.register("bob", other)
        await self.login(other, username="bob")
        result = await self.call_evaluator_tool("EVALUATOR_get_evaluator_detail", cases, other)
        self.assertEqual(result["get"]["error"]["code"], "code_evaluator_not_found")

    async def test_write_tools_are_deferred_without_writing(self):
        runner = (await self.client.post("/api/v1/runners", json={"name": "测试 Runner"})).json()["runner"]
        content = '{"input":{"question":"hello"}}\n'
        imported = await self.client.post("/api/v1/datasets/import", data={"name": "源数据集", "format": "jsonl"},
                                          files={"file": ("sample.jsonl", content)})
        self.assertEqual(imported.status_code, 201, imported.text)
        dataset = imported.json()
        requests = {
            "RUNNER_create_runner": {"name": "待创建"},
            "RUNNER_delete_runner": {"runner_id": runner["runner_id"]},
            "DATASET_import_dataset": {"name": "待导入", "format": "jsonl", "content": content},
            "EXPERIMENT_create_experiment": {"dataset_id": dataset["dataset_id"], "name": "待启动",
                                             "dataset_version_id": dataset["dataset_version_id"],
                                             "execution_config": {"runner_id": runner["runner_id"], "agent_target_id": "agent"}},
            "EXPERIMENT_start_run": {"config_id": 1, "runner_id": runner["runner_id"],
                                      "dataset_version_id": dataset["dataset_version_id"]},
            "EXPERIMENT_cancel_experiment": {"experiment_id": self.experiment_id},
        }

        def respond(messages, _):
            returns = [part for part in messages[-1].parts if isinstance(part, ToolReturnPart)]
            if not returns:
                return ModelResponse(parts=[ToolCallPart(tool, args, tool_call_id=tool) for tool, args in requests.items()])
            self.fail("Deferred tools must end the run before a model receives tool results")

        with patch("evalforge.server.services.assistant.build_model", return_value=FunctionModel(respond)):
            response = await self.chat(experiment_id=None)
        self.assertEqual(response.status_code, 200, response.text)
        actions = {action["tool"]: action["arguments"] for action in response.json()["actions"]}
        self.assertEqual(response.json()["status"], "awaiting_approval")
        self.assertEqual(actions.keys(), requests.keys())
        self.assertEqual(actions["EXPERIMENT_create_experiment"]["dataset_version_id"], dataset["dataset_version_id"])
        self.assertEqual(actions["DATASET_import_dataset"]["content"], content)
        async with self.database.transaction() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Runner)), 2)
            self.assertTrue(await db.scalar(select(Runner.enabled).where(Runner.runner_id == runner["runner_id"])))
            self.assertEqual(await db.scalar(select(func.count()).select_from(Dataset)), 2)
            self.assertEqual(await db.scalar(select(func.count()).select_from(Experiment)), 1)
            self.assertEqual(await db.scalar(select(Experiment.status).where(Experiment.id == self.experiment_id)), "running")

    async def test_auth_csrf_session_ownership_and_model_allowlist(self):
        self.assertEqual((await self.new_client().get(self.path)).status_code, 401)
        other = self.new_client()
        await self.register("bob", other)
        await self.login(other, username="bob")
        self.assertEqual((await other.get(self.path)).status_code, 404)
        self.assertEqual((await other.get(SESSIONS)).json()["items"], [])
        their_record = (await other.post(SESSIONS, json={})).json()
        their_session = their_record["conversation_id"]
        payload = {"experiment_id": self.experiment_id, "expected_revision": self.revisions[0], "message": "hello"}
        self.assertEqual((await other.post(self.path + "/chat", json=payload)).status_code, 404)

        def respond(_, info):
            self.assertIn('"status":"unavailable","requested_type":"experiment","effective_context":null', info.instructions)
            return ModelResponse(parts=[TextPart("当前无法读取这个 Run。")])

        with patch("evalforge.server.services.assistant.build_model", return_value=FunctionModel(respond)):
            degraded = await other.post(f"{SESSIONS}/{their_session}/chat", json={
                **payload, "expected_revision": their_record["revision"],
            })
        self.assertEqual(degraded.status_code, 200, degraded.text)
        self.assertIsNone(degraded.json()["messages"][0]["page_context"])
        self.assertEqual((await self.chat(model="unlisted")).status_code, 422)
        self.client.headers.pop("X-CSRF-Token")
        self.assertEqual((await self.chat()).status_code, 403)

    async def test_legacy_history_remains_readable_without_replaying_tools(self):
        async with self.database.transaction() as db:
            session = LegacySession(user_id=self.user_id, title="旧会话", version=1)
            db.add(session)
            await db.flush()
            old_id = session.id
            encoded = ModelMessagesTypeAdapter.dump_python([ModelRequest(parts=[UserPromptPart("旧问题")])], mode="json")[0]
            db.add(LegacyMessage(session_id=old_id, role="user", content={"v": 1, "message": encoded, "text": "旧问题"}))
        listing = (await self.client.get(SESSIONS)).json()
        legacy = next(item for item in listing["items"] if item["conversation_id"] == f"legacy-{old_id}")
        detail = (await self.client.get(f"{SESSIONS}/{old_id}")).json()
        self.assertEqual(detail["messages"][0]["text"], "旧问题")
        self.assertEqual(detail["error"]["code"], "assistant_legacy_read_only")
        blocked = await self.client.post(f"{SESSIONS}/{legacy['conversation_id']}/chat", json={
            "expected_revision": legacy["revision"], "message": "继续"})
        self.assertEqual(blocked.json()["error"]["code"], "assistant_legacy_read_only")

    async def page_contexts(self) -> tuple[list[dict], list[tuple[dict, dict | None]]]:
        async with self.database.transaction() as db:
            experiment = await db.get(Experiment, self.experiment_id)
            experiment.status = "completed"
            experiment.execution_config = {"evaluators": [{"name": "match"}]}
            candidate = Experiment(
                experiment_config_id=experiment.experiment_config_id, name="对比 Run", dataset_id=experiment.dataset_id,
                dataset_version_id=experiment.dataset_version_id, user_id=self.user_id, repetitions=1, status="completed",
            )
            other_dataset = Dataset(name="另一数据集", user_id=self.user_id)
            other_version = DatasetVersion(dataset=other_dataset)
            runner = Runner(owner_user_id=self.user_id, name="本地 Runner")
            config = ExperimentConfig(config_group_id=uuid4(), version=1, user_id=self.user_id, dataset=other_dataset,
                                      runner=runner, name="另一实验", agent_target_id="test")
            other_experiment = Experiment(
                experiment_config=config, name="另一实验", dataset=other_dataset, dataset_version=other_version,
                user_id=self.user_id, repetitions=1, status="completed",
            )
            example = DatasetExample(dataset_id=experiment.dataset_id)
            job = Job(experiment=experiment, dataset_example=example, repetition_number=1)
            deleted = Runner(owner_user_id=self.user_id, name="已删 Runner", enabled=False,
                             deleted_at=datetime.now(timezone.utc))
            db.add_all([candidate, other_experiment, job, runner, deleted])
            await db.flush()
            comparison = {"type": "run_comparison", "baseline_run_id": experiment.id, "candidate_run_id": candidate.id,
                          "metric_key": "match", "change": "regressed"}
            sample = {**comparison, "type": "run_comparison_sample", "example_id": example.id, "repetition_number": 1}
            contexts = [
                {"type": "experiment", "id": experiment.id},
                {"type": "job", "experiment_id": experiment.id, "job_id": job.job_id},
                {"type": "dataset", "id": experiment.dataset_id, "version_id": experiment.dataset_version_id},
                {"type": "runner", "id": runner.runner_id},
                comparison,
                sample,
            ]
            mismatches = [
                ({**contexts[1], "experiment_id": other_experiment.id}, {"type": "experiment", "id": other_experiment.id}),
                ({**contexts[1], "job_id": "missing-job"}, contexts[0]),
                ({**contexts[2], "version_id": other_version.id}, {"type": "dataset", "id": experiment.dataset_id}),
                ({"type": "runner", "id": deleted.runner_id}, None),
                ({**sample, "repetition_number": 2}, comparison),
                ({**comparison, "candidate_run_id": other_experiment.id}, None),
                ({**comparison, "candidate_run_id": experiment.id}, None),
                ({**sample, "metric_key": "absent"}, {key: value for key, value in sample.items()
                                                      if key not in ("metric_key", "change")}),
            ]
        return contexts, mismatches

    async def test_typed_page_context_is_saved_and_replayed_per_user_message(self):
        contexts, _ = await self.page_contexts()
        self.assertEqual(set(PageContextCatalog.list_types()), {context["type"] for context in contexts})
        seen = []

        def respond(messages, info):
            seen.append((
                [part.content for message in messages for part in message.parts if isinstance(part, UserPromptPart)],
                [tool.name for tool in info.function_tools],
            ))
            return ModelResponse(parts=[TextPart("收到")])

        with patch("evalforge.server.services.assistant.build_model", return_value=FunctionModel(respond)):
            for version, context in enumerate([*contexts, None]):
                body = {"expected_revision": self.revisions[version], "message": f"问题 {version}"}
                if context is not None:
                    body["page_context"] = context
                response = await self.client.post(self.path + "/chat", json=body)
                self.assertEqual(response.status_code, 200, response.text)
                self.revisions[version + 1] = response.json()["revision"]
                user_message, assistant_message = response.json()["messages"]
                self.assertEqual(user_message["text"], f"问题 {version}")
                self.assertEqual(user_message["page_context"], context)
                self.assertIsNone(assistant_message["page_context"])

        registered = [tool.__name__ for tool in ASSISTANT_TOOLS]
        self.assertEqual(len(set(registered)), 38)
        self.assertTrue(all(tools == registered for _, tools in seen))
        all_prompts = seen[-1][0]
        for index, context in enumerate(contexts):
            block, text = all_prompts[index].split("\n\n", 1)
            self.assertEqual(json.loads(block.removeprefix("<page_context>").removesuffix("</page_context>")), context)
            self.assertEqual(text, f"问题 {index}")
        self.assertEqual(all_prompts[-1], f"问题 {len(contexts)}")
        saved = (await self.client.get(self.path)).json()["messages"]
        self.assertEqual([m["page_context"] for m in saved if m["role"] == "user"], [*contexts, None])
        async with self.database.transaction() as db:
            rows = (await db.scalars(select(AssistantMessage))).all()
            for row in rows:
                metadata = (row.message.get("metadata") or {}).get("evalforge", {})
                if row.message["kind"] == "request" and "text" in metadata:
                    self.assertTrue(metadata["text"].startswith("问题 "))

    async def test_unavailable_context_degrades_inside_sse_without_exposing_unverified_ids(self):
        contexts, mismatches = await self.page_contexts()
        seen = []

        async def respond(messages, info):
            self.assertEqual((info.instructions or "").count(PLATFORM_SKILL), 1)
            notice = next((line for line in (info.instructions or "").splitlines()
                           if line.startswith("<page_context_resolution>")), None)
            resolution = json.loads(notice.removeprefix("<page_context_resolution>").removesuffix(
                "</page_context_resolution>")) if notice else None
            seen.append((messages[-1].parts[-1].content, resolution))
            yield "收到"

        expected_metadata = {}

        async def check(client, session_id, revision, cases):
            for requested, effective in cases:
                text = f"检查上下文 {len(expected_metadata)}"
                response = await client.post("/api/v1/assistant/stream", json={
                    "type": "message", "conversation_id": session_id, "expected_revision": revision,
                    "message": text, "page_context": requested,
                })
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
                event, payload = response.text.strip().split("\n\n")[-1].splitlines()
                self.assertEqual(event, "event: done")
                revision = json.loads(payload.removeprefix("data: "))["revision"]
                history = (await client.get(f"{SESSIONS}/{session_id}")).json()
                user_message = history["messages"][-2]
                history_context = effective
                if effective and effective["type"] == "dataset":
                    history_context = {"version_id": None, **effective}
                elif effective and effective["type"] in ("run_comparison", "run_comparison_sample"):
                    history_context = {"metric_key": None, "change": None, **effective}
                self.assertEqual((user_message["text"], user_message["page_context"]), (text, history_context))

                prompt, actual_notice = seen[-1]
                if effective:
                    block, prompt = prompt.split("\n\n", 1)
                    self.assertEqual(json.loads(block.removeprefix("<page_context>").removesuffix("</page_context>")),
                                     effective)
                degradation = {"status": "fallback" if effective else "unavailable",
                               "requested_type": requested["type"]} if requested else None
                notice = {**degradation, "effective_context": effective} if degradation else None
                self.assertEqual((prompt, actual_notice), (text, notice))
                expected_metadata[text] = (effective, degradation)

        other = self.new_client()
        await self.register("bob", other)
        await self.login(other, username="bob")
        session = (await other.post(SESSIONS, json={})).json()
        with patch("evalforge.server.services.assistant.build_model", return_value=FunctionModel(stream_function=respond)):
            await check(self.client, self.session_id, self.revisions[0], [*mismatches, (None, None)])
            await check(other, session["conversation_id"], session["revision"], [(context, None) for context in contexts])
        self.assertEqual(len(seen), len(expected_metadata))
        async with self.database.transaction() as db:
            metadata = [row.message["metadata"]["evalforge"] for row in await db.scalars(select(AssistantMessage))
                        if row.message["kind"] == "request"]
        self.assertEqual({item["text"]: (item["page_context"], item.get("page_context_resolution")) for item in metadata},
                         expected_metadata)

    async def test_context_requests_reject_invalid_shape_and_propagate_db_failure(self):
        contexts, _ = await self.page_contexts()
        body = {"expected_revision": self.revisions[0], "message": "检查上下文"}
        ours = self.path + "/chat"
        with patch("evalforge.server.services.assistant.build_model") as build:
            for invalid in (
                {"page_context": {"type": "trace", "id": 1}},
                {"page_context": {**contexts[0], "owner_id": self.user_id}},
                {"page_context": {"type": "job", "job_id": "job-without-parent"}},
                {"page_context": contexts[1], "experiment_id": self.experiment_id},
                {"page_context": {key: value for key, value in contexts[-1].items() if key != "repetition_number"}},
                {"page_context": {**contexts[-2], "change": "invalid"}},
            ):
                self.assertEqual((await self.client.post(ours, json={**body, **invalid})).status_code, 422)
            with patch("evalforge.server.assistant.context.require_accessible_page_context",
                       side_effect=OperationalError(None, None, RuntimeError("database unavailable"))):
                response = await self.client.post(ours, json={**body, "page_context": contexts[1]}, headers=SSE)
            self.assertEqual(response.status_code, 503, response.text)
            build.assert_not_called()
        detail = (await self.client.get(self.path)).json()
        self.assertEqual((detail["revision"], detail["messages"]), (self.revisions[0], []))

    async def test_busy_request_and_late_holder_cannot_save_or_clear_new_lease(self):
        started, reply = asyncio.Event(), asyncio.Event()

        async def hold(*_):
            started.set()
            await reply.wait()
            return ModelResponse(parts=[TextPart("旧执行")])

        with patch("evalforge.server.services.assistant.build_model", return_value=FunctionModel(hold)):
            task = asyncio.create_task(self.chat())
            try:
                await asyncio.wait_for(started.wait(), 5)
                self.assertEqual((await self.chat()).json()["error"]["code"], "assistant_session_busy")
                successor = uuid4()
                async with self.database.transaction() as db:
                    await db.execute(update(AssistantSession).where(AssistantSession.conversation_id == self.session_id).values(
                        active_run_id=successor, lease_expires_at=func.datetime("now", "+30 seconds"),
                    ))
                reply.set()
                self.assertEqual((await asyncio.wait_for(task, 5)).json()["error"]["code"], "assistant_run_expired")
            finally:
                reply.set()
                await asyncio.gather(task, return_exceptions=True)
        async with self.database.transaction() as db:
            row = await db.get(AssistantSession, self.session_id)
            self.assertEqual((row.active_run_id, row.revision), (successor, self.revisions[0]))
            self.assertEqual(await db.scalar(select(func.count()).select_from(AssistantMessage)), 0)
            await db.execute(update(AssistantSession).where(AssistantSession.conversation_id == self.session_id)
                             .values(lease_expires_at=func.datetime("now", "-2 seconds")))
        with patch("evalforge.server.services.assistant.build_model", return_value=FunctionModel(
            lambda *_: ModelResponse(parts=[TextPart("接管成功")])
        )):
            taken_over = await self.chat()
        self.assertEqual(taken_over.status_code, 200, taken_over.text)
        self.assertNotEqual(taken_over.json()["revision"], self.revisions[0])

    async def test_model_timeout_releases_lease_without_committing_partial_turn(self):
        self.service.config = replace(self.service.config, assistant_timeout_seconds=1)

        async def hold(*_):
            await asyncio.Event().wait()

        with patch("evalforge.server.services.assistant.build_model", return_value=FunctionModel(hold)):
            response = await self.chat()
        self.assertEqual(response.status_code, 504, response.text)
        detail = (await self.client.get(self.path)).json()
        self.assertEqual(detail["messages"], [])
        self.assertEqual(detail["error"], response.json()["error"])
        self.assertEqual(detail["error"]["code"], "assistant_timeout")
        async with self.database.transaction() as db:
            row = await db.get(AssistantSession, self.session_id)
            self.assertEqual((row.active_run_id, row.lease_expires_at, row.revision), (None, None, self.revisions[0]))

    async def test_sse_streams_tool_answer_before_commit_and_returns_saved_turn(self):
        continue_model, tool_entered, continue_tool = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_get = self.service.experiments.get

        async def slow_get(*args):
            tool_entered.set()
            await continue_tool.wait()
            return await original_get(*args)

        async def model(messages, _):
            if not isinstance(messages[-1].parts[-1], ToolReturnPart):
                yield {0: DeltaToolCall(name="EXPERIMENT_get_experiment_detail",
                                        json_args=json.dumps({"experiment_id": self.experiment_id}),
                                        tool_call_id="progress")}
                return
            self.assertEqual(messages[-1].parts[-1].content["experiment_id"], self.experiment_id)
            yield "实验"
            await continue_model.wait()
            yield "正在执行"

        frames, disconnected = asyncio.Queue(), asyncio.Event()
        with patch("evalforge.server.services.assistant.build_model", return_value=FunctionModel(stream_function=model)), \
                patch.object(self.service.experiments, "get", side_effect=slow_get):
            task = asyncio.create_task(self.open_asgi_stream(frames, disconnected))
            try:
                start = await asyncio.wait_for(frames.get(), 5)
                self.assertEqual(start["status"], 200)
                headers = dict(start["headers"])
                self.assertTrue(headers[b"content-type"].startswith(b"text/event-stream"))
                self.assertEqual(headers[b"x-accel-buffering"], b"no")
                call = await asyncio.wait_for(frames.get(), 5)
                self.assertIn(b"event: tool_call\n", call["body"])
                call_data = json.loads(call["body"].decode().splitlines()[1].removeprefix("data: "))
                self.assertEqual(call_data["conversation_id"], self.session_id)
                self.assertEqual(call_data["part"]["tool_call_id"], "progress")
                self.assertTrue(call_data["args_valid"])
                await asyncio.wait_for(tool_entered.wait(), 5)
                self.assertTrue(frames.empty(), "Tool call must arrive while the tool is still waiting")
                continue_tool.set()
                result = await asyncio.wait_for(frames.get(), 5)
                self.assertIn(b"event: tool_result\n", result["body"])
                result_data = json.loads(result["body"].decode().splitlines()[1].removeprefix("data: "))
                self.assertEqual(result_data["run_id"], call_data["run_id"])
                self.assertEqual(result_data["part"]["tool_call_id"], "progress")
                first = await asyncio.wait_for(frames.get(), 5)
                self.assertIn("event: text_delta\ndata: {\"text\":\"实验\"}", first["body"].decode())
                detail = await self.client.get(self.path)
                self.assertEqual((detail.json()["revision"], detail.json()["messages"]), (self.revisions[0], []))
                conflicting = await self.client.post(self.path + "/chat", json=self.chat_body(), headers=SSE)
                self.assertEqual(conflicting.status_code, 409)
                self.assertEqual(conflicting.json()["error"]["code"], "assistant_session_busy")
                continue_model.set()
                second = await asyncio.wait_for(frames.get(), 5)
                self.assertIn("正在执行", second["body"].decode())
                completed = (await asyncio.wait_for(frames.get(), 5))["body"].decode()
                self.assertTrue(completed.startswith("event: done\n"))
                result = json.loads(completed.splitlines()[1].removeprefix("data: "))
                detail = (await self.client.get(self.path)).json()
                self.assertEqual(result, {"revision": detail["revision"], "status": "completed"})
                self.assertNotEqual(result["revision"], self.revisions[0])
                self.assertEqual(detail["messages"][-1]["source_experiment_id"], self.experiment_id)
                self.assertEqual(detail["messages"][-1]["text"], "实验正在执行")
                native = detail["conversation"]["messages"]
                self.assertEqual({m["run_id"] for m in native}, {call_data["run_id"]})
                self.assertEqual(next(p for m in native for p in m["parts"] if p["part_kind"] == "tool-call"), call_data["part"])
                self.assertEqual(next(p for m in native for p in m["parts"] if p["part_kind"] == "tool-return"), result_data["part"])
                await asyncio.wait_for(task, 5)
            finally:
                continue_tool.set()
                continue_model.set()
                disconnected.set()
                await asyncio.gather(task, return_exceptions=True)

    async def test_sse_disconnect_cancels_generation_and_releases_lease(self):
        stopped = asyncio.Event()

        async def model(*_):
            try:
                yield "部分回答"
                await asyncio.Event().wait()
            finally:
                stopped.set()

        frames, disconnected = asyncio.Queue(), asyncio.Event()
        with patch("evalforge.server.services.assistant.build_model", return_value=FunctionModel(stream_function=model)):
            task = asyncio.create_task(self.open_asgi_stream(frames, disconnected))
            try:
                self.assertEqual((await asyncio.wait_for(frames.get(), 5))["status"], 200)
                self.assertIn(b"event: text_delta", (await asyncio.wait_for(frames.get(), 5))["body"])
                disconnected.set()
                await asyncio.wait_for(task, 5)
                self.assertTrue(stopped.is_set())
            finally:
                disconnected.set()
                await asyncio.gather(task, return_exceptions=True)

        async with self.database.transaction() as db:
            row = await db.get(AssistantSession, self.session_id)
            self.assertEqual((row.active_run_id, row.lease_expires_at, row.revision), (None, None, self.revisions[0]))
            self.assertEqual(await db.scalar(select(func.count()).select_from(AssistantMessage)), 0)
            self.assertEqual(row.last_error["code"], "assistant_run_interrupted")

    async def test_sse_errors_use_http_before_start_and_event_after_start(self):
        rejected = await self.client.post(self.path + "/chat", json=self.chat_body(model="other"), headers=SSE)
        self.assertEqual(rejected.status_code, 422)
        self.assertEqual(rejected.json()["error"]["code"], "assistant_model_unsupported")

        async def model(*_):
            yield "未保存"
            raise ModelHTTPError(503, "model-a", body="private provider details")

        with patch("evalforge.server.services.assistant.build_model", return_value=FunctionModel(stream_function=model)):
            failed = await self.client.post(self.path + "/chat", json=self.chat_body(), headers=SSE)
        self.assertEqual(failed.status_code, 200)
        self.assertIn("event: text_delta", failed.text)
        self.assertIn('event: error\ndata: {"code":"assistant_model_failed"', failed.text)
        self.assertNotIn("private provider details", failed.text)
        self.assertNotIn("event: done", failed.text)
        detail = (await self.client.get(self.path)).json()
        self.assertEqual(detail["messages"], [])
        self.assertEqual(detail["error"]["code"], "assistant_model_failed")

    async def test_save_timeout_is_reported_as_storage_failure(self):
        with patch("evalforge.server.services.assistant.build_model", return_value=FunctionModel(
            lambda *_: ModelResponse(parts=[TextPart("answered")]),
        )), patch.object(self.service, "_save", side_effect=TimeoutError):
            response = await self.chat()
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json()["error"]["code"], "service_unavailable")
        self.assertEqual((await self.client.get(self.path)).json()["error"], response.json()["error"])
