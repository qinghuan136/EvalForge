"""Exercise native deferred approvals across separate authenticated HTTP requests."""

import asyncio
import json
import inspect
from dataclasses import replace
from hashlib import sha256
from unittest.mock import patch

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from sqlalchemy import func, select, update
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from api_support import APITestCase
from evalforge.db.models import (
    AssistantConversationEntry as AssistantMessage, AssistantConversationRecord as AssistantSession, Experiment, Job, Runner,
)
from evalforge.server.runner_connections import RegisteredConnection
from evalforge.server.assistant.conversation_store import DatabaseConversationStore
from evalforge.server.assistant.prompts import PLATFORM_SKILL
from evalforge.server.services.assistant import AssistantService


def frames(response):
    return [(block.splitlines()[0].removeprefix("event: "),
             json.loads(block.splitlines()[1].removeprefix("data: ")))
            for block in response.text.strip().split("\n\n") if block.startswith("event:")]


def streaming_model(respond):
    async def stream(messages, info):
        result = respond(messages, info)
        if inspect.isawaitable(result):
            result = await result
        for index, part in enumerate(result.parts):
            if isinstance(part, ToolCallPart):
                yield {index: DeltaToolCall(name=part.tool_name, json_args=json.dumps(part.args_as_dict()),
                                           tool_call_id=part.tool_call_id)}
            elif isinstance(part, TextPart):
                yield part.content
    return FunctionModel(stream_function=stream)


class DeferredAssistantTests(APITestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.register()
        await self.login()
        self.service = self.app.state.assistant
        self.service.config = replace(self.config, assistant_api_key="unused", assistant_models=("model-a",))
        created = (await self.client.post("/api/v1/assistant/sessions", json={})).json()
        self.session = created["conversation_id"]
        self.revisions = {0: created["revision"]}
        self.path = f"/api/v1/assistant/sessions/{self.session}"

    async def message(self, text="创建 Runner"):
        response = await self.client.post("/api/v1/assistant/stream", json={
            "type": "message", "conversation_id": self.session, "expected_revision": self.revisions[0], "message": text})
        if response.status_code == 200 and frames(response)[-1][0] == "done":
            self.revisions[1] = frames(response)[-1][1]["revision"]
        return response

    async def decide(self, decisions, version=1, client=None):
        revision = self.revisions.get(version, "outdated") if isinstance(version, int) else version
        response = await (client or self.client).post("/api/v1/assistant/stream", json={
            "type": "decision", "conversation_id": self.session, "expected_revision": revision, "decisions": decisions})
        if response.status_code == 200 and frames(response)[-1][0] == "done" and isinstance(version, int):
            self.revisions[version + 1] = frames(response)[-1][1]["revision"]
        return response

    def creator(self, messages, _):
        if not isinstance(messages[-1].parts[-1], ToolReturnPart):
            return ModelResponse(parts=[ToolCallPart("RUNNER_create_runner", {
                "name": "审批创建", "approval_description": "为本地测试创建 Runner。"}, tool_call_id="create")])
        result = messages[-1].parts[-1].content
        self.assertNotIn("credential", result)
        self.assertNotIn("efr.", json.dumps(result))
        return ModelResponse(parts=[TextPart("操作已处理")])

    async def runner_count(self):
        async with self.database.transaction() as db:
            return await db.scalar(select(func.count()).select_from(Runner))

    async def test_approve_restores_agent_executes_once_and_delivers_secret_outside_history(self):
        def model(messages, info):
            self.assertEqual((info.instructions or "").count(PLATFORM_SKILL), 1)
            return self.creator(messages, info)

        with patch("evalforge.server.services.assistant.build_model", return_value=streaming_model(model)):
            response = await self.message()
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual([event for event, _ in frames(response)], ["tool_call", "tool_deferred", "approval_required", "done"])
            approval = next(data for event, data in frames(response) if event == "approval_required")
            pending = next(data for event, data in frames(response) if event == "tool_deferred")
            self.assertEqual(pending["requests"]["approvals"][0]["tool_call_id"], "create")
            self.assertNotIn("tool_result", [event for event, _ in frames(response)])
            self.assertEqual(approval["cards"][0]["title"], "批准请求")
            self.assertEqual(approval["cards"][0]["description"], "为本地测试创建 Runner。")
            self.assertEqual(approval["cards"][0]["arguments"], {"name": "审批创建"})
            self.assertEqual(set(frames(response)[-1][1]), {"revision", "status"})
            self.assertEqual(await self.runner_count(), 0)
            detail = (await self.client.get(self.path)).json()
            self.assertEqual(detail["actions"][0]["tool_call_id"], "create")
            self.assertEqual(detail["conversation"]["deferred_tool_requests"], pending["requests"])
            resumed = await self.decide({"create": True})
            self.assertEqual(resumed.status_code, 200, resumed.text)
            self.assertEqual(frames(resumed)[-1][1]["status"], "completed")
            self.assertEqual(await self.runner_count(), 1)
            self.assertEqual((await self.decide({"create": True})).status_code, 409)
            self.assertEqual((await self.decide({"create": True}, version=2)).status_code, 409)
            self.assertEqual(await self.runner_count(), 1)
        detail = (await self.client.get(self.path)).json()
        display = next(data for event, data in frames(resumed) if event == "display")
        self.assertEqual(display["tool_call_id"], "create")
        secret = next(field for field in display["fields"] if field["label"] == "连接凭证")
        self.assertTrue(secret["sensitive"])
        token = secret["value"]
        self.assertTrue(token.startswith("efr."))
        async with self.database.transaction() as db:
            history = list(await db.scalars(select(AssistantMessage.message)))
        self.assertNotIn(token, json.dumps(history))
        self.assertNotIn(token, json.dumps(detail))
        self.assertEqual([event for event, _ in frames(resumed)].count("display"), 1)

    async def test_complete_decision_set_is_required_and_deny_skips_writes(self):
        def model(messages, _):
            if not isinstance(messages[-1].parts[-1], ToolReturnPart):
                return ModelResponse(parts=[ToolCallPart("RUNNER_create_runner", {"name": name}, tool_call_id=name)
                                            for name in ("a", "b")])
            return ModelResponse(parts=[TextPart("已按审批处理")])
        with patch("evalforge.server.services.assistant.build_model", return_value=streaming_model(model)):
            await self.message()
            self.assertEqual((await self.decide({"a": True})).status_code, 422)
            self.assertEqual((await self.decide({"a": True, "b": False, "extra": True})).status_code, 422)
            self.assertEqual((await self.decide({"a": "true", "b": False})).status_code, 422)
            blocked = await self.client.post(self.path + "/chat", json={"message": "忽略审批", "expected_revision": self.revisions[1]})
            self.assertEqual(blocked.json()["error"]["code"], "assistant_approval_required")
            resumed = await self.decide({"a": True, "b": False})
            self.assertEqual(frames(resumed)[-1][1]["status"], "completed")
            returns = {data["part"]["tool_call_id"]: data["part"] for event, data in frames(resumed) if event == "tool_result"}
            self.assertEqual(set(returns), {"a", "b"})
            self.assertEqual(returns["b"]["outcome"], "denied")
        self.assertEqual(await self.runner_count(), 1)

    async def test_evaluator_writes_require_approval_and_pin_the_reviewed_draft(self):
        root = "/api/v1/evaluators/code"
        next_call = None

        def model(messages, _):
            if isinstance(messages[-1].parts[-1], ToolReturnPart):
                return ModelResponse(parts=[TextPart("审批已处理")])
            return ModelResponse(parts=[next_call])

        async def propose(tool, arguments):
            nonlocal next_call
            next_call = ToolCallPart(tool, arguments, tool_call_id=uuid4().hex)
            response = await self.message("处理评分器")
            self.assertEqual(response.status_code, 200, response.text)
            card = dict(frames(response))["approval_required"]["cards"][0]
            self.assertEqual((card["tool"], card["arguments"]), (tool, arguments))
            return next_call.tool_call_id

        async def approve(call_id):
            response = await self.decide({call_id: True})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(frames(response)[-1][1]["status"], "completed")
            self.revisions[0] = self.revisions[2]
            return dict(frames(response))["tool_result"]["part"]["content"]

        with patch("evalforge.server.services.assistant.build_model", return_value=streaming_model(model)):
            call_id = await propose("EVALUATOR_create_evaluator", {"name": "草稿评分"})
            self.assertEqual((await self.client.get(root)).json()["total"], 0)
            created = await approve(call_id)
            path = f"{root}/{created['id']}"
            source = "def evaluate(context):\n    return {'score': 1}\n"
            web_source = source.replace("1", "0")
            args = {"evaluator_id": created["id"], "source_code": source, "expected_draft_hash": created["draft_hash"]}

            call_id = await propose("EVALUATOR_save_draft", args)
            self.assertIsNone((await self.client.get(path)).json()["draft_source_code"])
            response = await self.client.patch(path + "/draft", json={"source_code": web_source})
            self.assertEqual(response.status_code, 200, response.text)
            rejected = await approve(call_id)
            self.assertEqual(rejected["error"]["code"], "code_evaluator_draft_conflict")
            self.assertEqual((await self.client.get(path)).json()["draft_source_code"], web_source)

            call_id = await propose("EVALUATOR_save_draft", {**args, "expected_draft_hash": sha256(web_source.encode()).hexdigest()})
            saved = await approve(call_id)
            publish = {**args, "expected_draft_hash": saved["draft_hash"]}
            call_id = await propose("EVALUATOR_publish_version", {**publish, "source_code": web_source})
            self.assertEqual((await approve(call_id))["error"]["code"], "code_evaluator_draft_conflict")

            call_id = await propose("EVALUATOR_publish_version", publish)
            response = await self.client.patch(path + "/draft", json={"source_code": web_source})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual((await approve(call_id))["error"]["code"], "code_evaluator_draft_conflict")
            self.assertEqual((await self.client.get(path + "/versions")).json()["total"], 0)

            call_id = await propose("EVALUATOR_publish_version", {
                **publish, "source_code": web_source, "expected_draft_hash": sha256(web_source.encode()).hexdigest(),
            })
            self.assertEqual((await self.client.get(path + "/versions")).json()["total"], 0)
            version = await approve(call_id)
            self.assertEqual(version["version_number"], 1)
            detail = await self.client.get(f"{path}/versions/{version['id']}")
            self.assertEqual(detail.json()["source_code"], web_source)

    async def test_start_run_approval_routes_to_the_ready_runner_and_freezes_scope(self):
        runner = (await self.client.post("/api/v1/runners", json={"name": "测试 Runner"})).json()["runner"]
        runner_id = runner["runner_id"]
        imported = await self.client.post("/api/v1/datasets/import", data={"name": "源数据集", "format": "jsonl"},
                                          files={"file": ("sample.jsonl", '{"input":{"id":1}}\n{"input":{"id":2}}\n')})
        self.assertEqual(imported.status_code, 201, imported.text)
        dataset = imported.json()
        config = await self.client.post("/api/v1/experiment-configs", json={
            "name": "已保存配置", "dataset_id": dataset["dataset_id"], "runner_id": runner_id,
            "agent_target_id": "agent", "repetitions": 2,
        })
        self.assertEqual(config.status_code, 201, config.text)
        examples = (await self.client.get(f"/api/v1/datasets/{dataset['dataset_id']}/examples")).json()
        picked = examples["items"][1]["example_id"]
        args = {"config_id": config.json()["id"], "runner_id": runner_id,
                "dataset_version_id": dataset["dataset_version_id"], "example_ids": [picked]}
        await self.app.state.experiments.connections.register(runner_id, RegisteredConnection(
            session_id="on-a", phase="ready", capabilities=["http_json"], cloud_route_id="cloud-a",
        ), 60)

        def model(messages, _):
            if isinstance(messages[-1].parts[-1], ToolReturnPart):
                result = messages[-1].parts[-1].content
                self.assertEqual(result["progress"]["job_count"], 2)
                self.assertEqual(result["experiment_config_id"], args["config_id"])
                return ModelResponse(parts=[TextPart("Run 已启动")])
            return ModelResponse(parts=[ToolCallPart("EXPERIMENT_start_run", args, tool_call_id="run")])

        with patch("evalforge.server.services.assistant.build_model", return_value=streaming_model(model)):
            proposed = await self.message("只运行指定样本")
            card = next(data["cards"][0] for event, data in frames(proposed) if event == "approval_required")
            self.assertEqual(card["arguments"], args)
            wrong_instance = await self.decide({"run": True})
            self.assertEqual(wrong_instance.status_code, 503, wrong_instance.text)
            async with self.database.transaction() as db:
                self.assertEqual(await db.scalar(select(func.count()).select_from(Experiment)), 0)
            with patch.object(self.service, "has_ready_runner", return_value=True):
                approved = await self.client.post(f"/api/v1/runners/{runner_id}/assistant/stream", json={
                    "type": "decision", "conversation_id": self.session, "expected_revision": self.revisions[1],
                    "decisions": {"run": True},
                })
            self.assertEqual(approved.status_code, 200, approved.text)
            self.assertEqual(frames(approved)[-1][1]["status"], "completed")
        async with self.database.transaction() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Experiment)), 1)
            self.assertEqual(list(await db.scalars(select(Job.dataset_example_id))), [picked, picked])

    async def test_decision_and_secret_delivery_are_owner_scoped(self):
        with patch("evalforge.server.services.assistant.build_model", return_value=streaming_model(self.creator)):
            await self.message()
            other = self.new_client()
            await self.register("other", other)
            await self.login(other, username="other")
            self.assertEqual((await self.decide({"create": True}, client=other)).status_code, 404)
            await self.decide({"create": True})
            self.client.headers.pop("X-CSRF-Token")
            self.assertEqual((await self.decide({"create": True}, version=2)).status_code, 403)

    async def test_concurrent_restore_is_rejected_before_second_write(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def model(messages, info):
            if isinstance(messages[-1].parts[-1], ToolReturnPart):
                entered.set()
                await release.wait()
            return self.creator(messages, info)
        with patch("evalforge.server.services.assistant.build_model", return_value=streaming_model(model)):
            await self.message()
            running = asyncio.create_task(self.decide({"create": True}))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                duplicate = await self.decide({"create": True})
                self.assertEqual(duplicate.json()["error"]["code"], "assistant_session_busy")
                self.assertEqual(await self.runner_count(), 1)
            finally:
                release.set()
                await running

    async def test_failed_snapshot_save_never_reopens_approved_write(self):
        with patch("evalforge.server.services.assistant.build_model", return_value=streaming_model(self.creator)):
            await self.message()
            with patch.object(DatabaseConversationStore, "save", side_effect=RuntimeError("storage unavailable")):
                response = await self.decide({"create": True})
            event, error = frames(response)[-1]
            self.assertEqual(event, "error")
            self.assertEqual((error["code"], error["write_outcome"]), ("assistant_run_failed", "unknown"))
            self.assertIn("display", [event for event, _ in frames(response)])
            self.assertEqual(await self.runner_count(), 1)
            detail = (await self.client.get(self.path)).json()
            self.assertEqual(detail["status"], "failed")
            self.assertEqual(detail["actions"], [])
            self.assertEqual(detail["error"], error)
            replay = await self.decide({"create": True}, version=detail["revision"])
            self.assertEqual(replay.status_code, 409)
            self.assertEqual(await self.runner_count(), 1)

    async def test_display_is_delivered_before_model_finishes_and_survives_its_failure(self):
        failed, continue_model = asyncio.Event(), asyncio.Event()
        async def model(messages, info):
            if isinstance(messages[-1].parts[-1], ToolReturnPart):
                failed.set()
                await continue_model.wait()
                raise RuntimeError("model failed after the tool succeeded")
            return self.creator(messages, info)

        with patch("evalforge.server.services.assistant.build_model", return_value=streaming_model(model)):
            await self.message()
            request = self.client.build_request("POST", "/api/v1/assistant/stream", json={
                "type": "decision", "conversation_id": self.session, "expected_revision": self.revisions[1],
                "decisions": {"create": True}})
            scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
                "method": "POST", "headers": [(key.lower(), value) for key, value in request.headers.raw],
                "scheme": request.url.scheme, "path": request.url.path, "raw_path": request.url.raw_path,
                "query_string": b"", "server": (request.url.host, request.url.port),
                "client": ("127.0.0.1", 1234), "root_path": ""}
            sent = False
            disconnected, received = asyncio.Event(), asyncio.Queue()
            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": request.content}
                await disconnected.wait()
                return {"type": "http.disconnect"}
            task = asyncio.create_task(self.app(scope, receive, received.put))
            try:
                self.assertEqual((await asyncio.wait_for(received.get(), 5))["status"], 200)
                frame = (await asyncio.wait_for(received.get(), 5))["body"].decode()
                self.assertTrue(frame.startswith("event: tool_call\n"), frame)
                frame = (await asyncio.wait_for(received.get(), 5))["body"].decode()
                self.assertTrue(frame.startswith("event: display\n"), frame)
                card = json.loads(frame.splitlines()[1].removeprefix("data: "))
                token = next(field["value"] for field in card["fields"] if field["sensitive"])
                await asyncio.wait_for(failed.wait(), 5)
                self.assertEqual(await self.runner_count(), 1)
                tool_result = (await asyncio.wait_for(received.get(), 5))["body"].decode()
                self.assertTrue(tool_result.startswith("event: tool_result\n"), tool_result)
                self.assertNotIn(token, tool_result)
                continue_model.set()
                error = (await asyncio.wait_for(received.get(), 5))["body"].decode()
                self.assertTrue(error.startswith("event: error\n"), error)
                await asyncio.wait_for(task, 5)
                detail = (await self.client.get(self.path)).json()
                self.assertNotIn(token, json.dumps(detail))
                async with self.database.transaction() as db:
                    self.assertNotIn(token, json.dumps(list(await db.scalars(select(AssistantMessage.message)))))
            finally:
                continue_model.set()
                disconnected.set()
                await asyncio.gather(task, return_exceptions=True)
            detail = (await self.client.get(self.path)).json()
            self.assertEqual(detail["status"], "failed")
            self.assertEqual(detail["actions"], [])
            replay = await self.decide({"create": True}, version=detail["revision"])
            self.assertEqual(replay.status_code, 409)
            self.assertEqual(await self.runner_count(), 1)

    async def test_new_instance_restores_pending_call_and_saved_history(self):
        with patch("evalforge.server.services.assistant.build_model", return_value=streaming_model(self.creator)):
            await self.message()
            owner = (await self.user()).id
            loaded = await self.service.store(owner).load(self.session)
            loaded.messages.clear()
            self.app.state.assistant = AssistantService(self.database, self.service.experiments, self.service.config,
                runners=self.service.runners, datasets=self.service.datasets, traces=self.service.traces)
            detail = (await self.client.get(self.path)).json()
            self.assertEqual(detail["status"], "awaiting_approval")
            self.assertEqual(detail["actions"][0]["tool_call_id"], "create")
            self.assertEqual(await self.runner_count(), 0)
            resumed = await self.decide({"create": True})
            self.assertEqual(frames(resumed)[-1][1]["status"], "completed")
            self.assertEqual(await self.runner_count(), 1)
            self.assertEqual([event for event, _ in frames(resumed)].count("display"), 1)

    async def test_two_instances_cannot_restore_the_same_approval(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def model(messages, info):
            if isinstance(messages[-1].parts[-1], ToolReturnPart):
                entered.set()
                await release.wait()
            return self.creator(messages, info)
        with patch("evalforge.server.services.assistant.build_model", return_value=streaming_model(model)):
            await self.message()
            first = asyncio.create_task(self.decide({"create": True}))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                self.app.state.assistant = AssistantService(self.database, self.service.experiments, self.service.config,
                    runners=self.service.runners, datasets=self.service.datasets, traces=self.service.traces)
                duplicate = await self.decide({"create": True})
                self.assertEqual(duplicate.json()["error"]["code"], "assistant_session_busy")
                self.assertEqual(await self.runner_count(), 1)
            finally:
                release.set()
                await first
            self.assertEqual([event for event, _ in frames(first.result())].count("display"), 1)

    async def test_expired_approval_lease_is_persistently_uncertain(self):
        with patch("evalforge.server.services.assistant.build_model", return_value=streaming_model(self.creator)):
            await self.message()
            async with self.database.transaction() as db:
                await db.execute(update(AssistantSession).where(AssistantSession.conversation_id == self.session).values(
                    status="running", active_run_id=uuid4(), lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=10)))
            detail = (await self.client.get(self.path)).json()
            self.assertEqual(detail["status"], "failed")
            self.assertEqual(detail["error"]["code"], "assistant_run_expired")
            self.assertEqual(detail["error"]["write_outcome"], "unknown")
            self.assertEqual(detail["actions"], [])
            replay = await self.decide({"create": True})
            self.assertEqual(replay.json()["error"]["code"], "assistant_execution_uncertain")
            self.assertEqual(await self.runner_count(), 0)

    async def test_run_limits_report_which_budget_stopped_the_turn(self):
        for kind, batch in (("model_requests", 1), ("tool_calls", 21)):
            requests = 0

            def model(*_):
                nonlocal requests
                requests += 1
                return ModelResponse(parts=[ToolCallPart("DATASET_list_datasets", {}, tool_call_id=f"{requests}-{index}")
                                            for index in range(batch)])

            with patch("evalforge.server.services.assistant.build_model", return_value=streaming_model(model)):
                response = await self.message("检查执行预算")
            events = frames(response)
            event, error = events[-1]
            self.assertEqual(event, "error", response.text)
            self.assertEqual(error["code"], "assistant_limit_reached")
            self.assertEqual(error["limit_kind"], kind)
            self.assertEqual(requests, 10 if kind == "model_requests" else 1)
            self.assertEqual(sum(name == "tool_result" for name, _ in events), 10 if kind == "model_requests" else 0)
            self.assertEqual((await self.client.get(self.path)).json()["error"], error)

    async def test_tool_timeout_may_recover_or_exhaust_retries(self):
        async def stalled(*_):
            await asyncio.Event().wait()

        for recover in (True, False):
            def model(messages, _):
                if recover and any(isinstance(part, ToolReturnPart) for part in messages[-1].parts):
                    return ModelResponse(parts=[TextPart("查询超时，但仍可回答")])
                return ModelResponse(parts=[ToolCallPart("DATASET_list_datasets", {}, tool_call_id=uuid4().hex)])

            with patch("evalforge.server.assistant.agent._DEFAULT_READ_TOOL_TIMEOUT", 0.03), \
                 patch.object(self.service.datasets, "list_datasets", side_effect=stalled), \
                 patch("evalforge.server.services.assistant.build_model", return_value=streaming_model(model)):
                response = await self.message("查看数据集")
            events = frames(response)
            replies = [data["part"] for event, data in events if event == "tool_result"]
            self.assertEqual(replies[0]["outcome"], "retried", response.text)
            self.assertIn("Timed out", replies[0]["content"])
            if recover:
                self.assertEqual(events[-1][0], "done")
                self.revisions[0] = self.revisions[1]
            else:
                event, error = events[-1]
                self.assertEqual(event, "error")
                self.assertEqual((error["code"], error["tool_name"]), ("assistant_tool_retries_exhausted", "DATASET_list_datasets"))
                self.assertEqual((await self.client.get(self.path)).json()["error"], error)

    async def test_entry_and_state_failure_roll_back_as_one_transaction(self):
        with patch("evalforge.server.services.assistant.build_model", return_value=streaming_model(self.creator)):
            await self.message()
            before = await self.service.store((await self.user()).id).load(self.session)
            original = DatabaseConversationStore.save
            async def save_then_lose_lease(store, *args, **kwargs):
                entries = await original(store, *args, **kwargs)
                await store.session.execute(update(AssistantSession).where(
                    AssistantSession.conversation_id == self.session).values(active_run_id=uuid4()))
                return entries
            with patch.object(DatabaseConversationStore, "save", new=save_then_lose_lease):
                result = await self.decide({"create": True})
            self.assertEqual(frames(result)[-1][0], "error")
            restored = await self.service.store((await self.user()).id).load(self.session)
            self.assertEqual(restored.messages, before.messages)
            self.assertEqual(restored.revision, before.revision)
            self.assertEqual((await self.client.get(self.path)).json()["status"], "failed")

    async def test_import_create_cancel_and_delete_tools_call_real_services(self):
        runner = (await self.client.post('/api/v1/runners', json={'name': '用于实验'})).json()['runner']['runner_id']
        deleted = (await self.client.post('/api/v1/runners', json={'name': '准备删除'})).json()['runner']['runner_id']
        content = '{"input":{"question":"hello"}}\n'
        dataset = (await self.client.post('/api/v1/datasets/import', data={'name': '实验数据', 'format': 'jsonl'},
                    files={'file': ('sample.jsonl', content)})).json()
        await self.service.experiments.connections.register(runner, RegisteredConnection(
            session_id='ready', phase='ready', capabilities=['http_json']), 60)
        calls = [
            ToolCallPart('DATASET_import_dataset', {'name': '审批导入', 'format': 'jsonl', 'content': content}, tool_call_id='import'),
            ToolCallPart('EXPERIMENT_create_experiment', {'dataset_id': dataset['dataset_id'],
                'dataset_version_id': dataset['dataset_version_id'], 'name': '审批实验',
                'execution_config': {'runner_id': runner, 'agent_target_id': 'agent'}}, tool_call_id='experiment'),
            ToolCallPart('RUNNER_delete_runner', {'runner_id': deleted}, tool_call_id='delete'),
        ]
        results = {}
        def model(messages, _):
            if not isinstance(messages[-1].parts[-1], ToolReturnPart):
                return ModelResponse(parts=calls)
            results.update({part.tool_call_id: part.content for part in messages[-1].parts if isinstance(part, ToolReturnPart)})
            return ModelResponse(parts=[TextPart('业务操作已完成')])
        with patch('evalforge.server.services.assistant.build_model', return_value=streaming_model(model)):
            first = await self.message()
            self.assertEqual(frames(first)[-1][1]['status'], 'awaiting_approval')
            resumed = await self.decide({part.tool_call_id: True for part in calls})
            self.assertEqual(frames(resumed)[-1][1]['status'], 'completed', resumed.text)
        self.assertIn('example_count', results['import'], results)
        self.assertEqual(results['import']['example_count'], 1)
        self.assertTrue(results['delete']['deleted'])
        experiment_id = results['experiment']['experiment_id']
        def cancel_model(messages, _):
            if not isinstance(messages[-1].parts[-1], ToolReturnPart):
                return ModelResponse(parts=[ToolCallPart('EXPERIMENT_cancel_experiment', {'experiment_id': experiment_id}, tool_call_id='cancel')])
            self.assertEqual(messages[-1].parts[-1].content['status'], 'cancelled')
            return ModelResponse(parts=[TextPart('实验已取消')])
        with patch('evalforge.server.services.assistant.build_model', return_value=streaming_model(cancel_model)):
            first = await self.client.post('/api/v1/assistant/stream', json={
                'type': 'message', 'conversation_id': self.session, 'expected_revision': self.revisions[2], 'message': '取消刚才的实验'})
            self.assertEqual(frames(first)[-1][1]['status'], 'awaiting_approval')
            self.revisions[3] = frames(first)[-1][1]['revision']
            resumed = await self.decide({'cancel': True}, version=3)
            self.assertEqual(frames(resumed)[-1][1]['status'], 'completed')

    async def test_dataset_tools_defer_writes_and_keep_historical_snapshots(self):
        base = "/api/v1/datasets"
        reference = {"answer": "在订单页申请退款"}
        source_input = {"question": "怎么退款？"}
        source = (await self.client.post(f"{base}/import", data={"name": "来源集", "format": "jsonl"}, files={
            "file": ("cases.jsonl", json.dumps({"input": source_input, "output": reference, "metadata": {"topic": "退款"}})),
        })).json()
        runner = (await self.client.post("/api/v1/runners", json={"name": "Runner"})).json()["runner"]["runner_id"]
        await self.service.experiments.connections.register(runner, RegisteredConnection(
            session_id="syncing", phase="syncing", capabilities=["http_json"],
        ), 60)
        run = await self.client.post(f"{base}/{source['dataset_id']}/experiments", json={
            "name": "来源 Run", "execution_config": {"runner_id": runner, "agent_target_id": "agent"},
        })
        self.assertEqual(run.status_code, 201, run.text)
        experiment_id = run.json()["experiment_id"]
        async with self.database.transaction() as db:
            job = await db.scalar(select(Job).where(Job.experiment_id == experiment_id))
            job_id = job.job_id
            job.status = "succeeded"
            job.output, job.trace_id = {"task_output": {"answer": "实际执行输出"}}, "1" * 32

        results = {}

        def model(messages, _):
            returned = {part.tool_call_id: part.content for part in messages[-1].parts if isinstance(part, ToolReturnPart)}
            results.update(returned)
            if not returned:
                return ModelResponse(parts=[ToolCallPart("DATASET_create_dataset", {
                    "name": "回归集", "description": "初始说明",
                }, tool_call_id="create-dataset")])
            dataset_id = results["create-dataset"]["dataset_id"]
            if "create-dataset" in returned:
                job_args = {"dataset_id": dataset_id, "experiment_id": experiment_id, "job_id": job_id}
                return ModelResponse(parts=[
                    ToolCallPart("DATASET_update_dataset", {"dataset_id": dataset_id, "name": "退款回归集"}, tool_call_id="rename"),
                    ToolCallPart("DATASET_append_examples", {"dataset_id": dataset_id, "examples": [
                        {"input": {"id": 1}, "output": {"answer": 1}, "metadata": {"manual": True}},
                        {"input": {"id": 2}, "output": {}},
                    ]}, tool_call_id="append"),
                    ToolCallPart("DATASET_append_example_from_job", {**job_args, "input": {}}, tool_call_id="copy"),
                    ToolCallPart("DATASET_append_example_from_job", job_args, tool_call_id="denied"),
                    ToolCallPart("DATASET_append_example_from_job", {**job_args, "job_id": "missing"}, tool_call_id="missing"),
                ])
            if "copy" in returned:
                return ModelResponse(parts=[
                    ToolCallPart("DATASET_update_dataset", {"dataset_id": dataset_id, "description": None}, tool_call_id="clear"),
                    ToolCallPart("DATASET_update_example", {"dataset_id": dataset_id,
                        "example_id": results["append"]["example_ids"][0], "output": {}}, tool_call_id="edit"),
                    ToolCallPart("DATASET_delete_example", {"dataset_id": dataset_id,
                        "example_id": results["copy"]["example_ids"][0]}, tool_call_id="remove"),
                ])
            if "remove" in returned:
                return ModelResponse(parts=[ToolCallPart("DATASET_list_dataset_versions", {
                    "dataset_id": dataset_id, "page": 1, "pagesize": 2,
                }, tool_call_id="versions")])
            return ModelResponse(parts=[TextPart("回归集已更新")])

        with patch("evalforge.server.services.assistant.build_model", return_value=streaming_model(model)):
            requested = await self.message("维护退款回归数据集")
            self.assertEqual(frames(requested)[-1][1]["status"], "awaiting_approval", requested.text)
            self.assertEqual((await self.client.get(base)).json()["total"], 1)
            pending = await self.decide({"create-dataset": True})
            self.assertEqual(frames(pending)[-1][1]["status"], "awaiting_approval", pending.text)
            dataset_id = results["create-dataset"]["dataset_id"]
            path = f"{base}/{dataset_id}"
            self.assertEqual((await self.client.get(f"{path}/examples")).json()["total"], 0)
            cards = next(data["cards"] for event, data in frames(pending) if event == "approval_required")
            copy_card = next(card for card in cards if card["tool_call_id"] == "copy")
            self.assertEqual(copy_card["arguments"], {"dataset_id": dataset_id, "experiment_id": experiment_id,
                                                      "job_id": job_id, "input": {}})
            self.assertIn(f"数据集 #{dataset_id}", copy_card["description"])
            revised = await self.decide({"rename": True, "append": True, "copy": True, "denied": False, "missing": True}, version=2)
            self.assertEqual(frames(revised)[-1][1]["status"], "awaiting_approval", revised.text)
            self.assertEqual(results["rename"]["description"], "初始说明")
            self.assertEqual(results["missing"]["error"]["code"], "job_not_found")
            self.assertEqual((await self.client.get(f"{path}/examples")).json()["total"], 3)
            completed = await self.decide({"clear": True, "edit": True, "remove": True}, version=3)
            self.assertEqual(frames(completed)[-1][1]["status"], "completed", completed.text)
            self.assertNotIn("approval_required", [event for event, _ in frames(completed)])

        self.assertIsNone(results["clear"]["description"])
        self.assertEqual(results["clear"]["name"], "退款回归集")
        self.assertEqual(results["versions"]["total"], 5)
        self.assertEqual([item["dataset_version_id"] for item in results["versions"]["items"]],
                         [results["remove"]["dataset_version_id"], results["edit"]["dataset_version_id"]])
        first, second = (await self.client.get(f"{path}/examples")).json()["items"]
        self.assertEqual(first, {"example_id": results["edit"]["example_id"], "input": {"id": 1}, "output": {},
                                 "metadata": {"manual": True}})
        self.assertEqual(second["example_id"], results["append"]["example_ids"][1])
        old = (await self.client.get(f"{path}/examples", params={"version_id": results["copy"]["dataset_version_id"]})).json()
        saved = old["items"][-1]
        self.assertEqual(saved, {"example_id": results["remove"]["example_id"], "input": {}, "output": reference,
            "metadata": {"topic": "退款", "source_job": {"experiment_id": experiment_id, "job_id": job_id, "trace_id": "1" * 32}}})
