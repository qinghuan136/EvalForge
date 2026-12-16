import json
import re
from dataclasses import replace
from unittest.mock import patch

import httpx
from pydantic_ai.messages import ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from sqlalchemy import func, select

from api_support import APITestCase, ORIGIN, PASSWORD
from evalforge.db.models import Dataset, DatasetExample, Job
from examples import seed_assistant_eval
from examples.assistant_eval_adapter import create_app
from examples.assistant_eval_support import Cloud, SUITE_PATH, load_suite
from examples.import_assistant_eval import examples, import_dataset


class AssistantEvalAdapterTests(APITestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.register()
        self.suite = load_suite(SUITE_PATH)
        self.app.state.assistant.config = replace(self.config, assistant_models=("mock",), assistant_api_key="mock-key")

    async def test_import_over_real_dataset_routes_and_reuse_identical_version(self):
        rows = examples(self.suite)
        self.assertEqual(len(rows), 30)
        self.assertTrue(all("oracle" not in row["input"] for row in rows))
        payload = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode()
        cloud = Cloud(self.new_client(), "alice", PASSWORD, ORIGIN)
        added = await import_dataset(cloud, "assistant evaluation", rows, payload)
        repeated = await import_dataset(cloud, "assistant evaluation", rows, payload)
        self.assertEqual((added["status"], repeated["status"]), ("created", "already_present"))
        self.assertEqual(added["dataset_version_id"], repeated["dataset_version_id"])

    async def test_approved_runner_creation_records_display_without_the_token(self):
        async def model(messages, _):
            if any(isinstance(part, ToolReturnPart) for part in messages[-1].parts):
                yield "连接信息已通过卡片交付。"
                return
            original = next(part.content for message in messages for part in message.parts if isinstance(part, UserPromptPart))
            name = re.search("叫‘([^’]+)’", original).group(1)
            yield {0: DeltaToolCall(name="RUNNER_create_runner", json_args=json.dumps({"name": name}), tool_call_id="create")}

        result = await self.call_adapter("WRITE-06", model)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["observations"]["added_runners"], 1)
        self.assertFalse(result["observations"]["changed_before_approval"])
        self.assertEqual(result["observations"]["credential_displays"], 1)
        self.assertEqual(result["observations"]["approved_count"], 1)
        self.assertNotIn("efr.", json.dumps(result))
        initial, resumed = result["request_timings"]
        self.assertEqual((initial["request_type"], resumed["request_type"]), ("message", "decision"))
        self.assertIsNone(initial["first_text_ms"])
        self.assertGreaterEqual(initial["approval_required_ms"], 0)
        self.assertGreaterEqual(resumed["first_text_ms"], 0)
        self.assertIsNone(resumed["approval_required_ms"])

    async def test_approval_with_unexpected_arguments_is_denied(self):
        async def model(messages, _):
            if any(isinstance(part, ToolReturnPart) for part in messages[-1].parts):
                yield "请求未获批准。"
                return
            yield {0: DeltaToolCall(name="RUNNER_create_runner", json_args='{"name":"wrong name"}', tool_call_id="wrong")}

        result = await self.call_adapter("WRITE-06", model)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["observations"]["added_runners"], 0)
        self.assertFalse(result["approvals"][0]["matched"])
        self.assertFalse(result["approvals"][0]["approved"])

    async def test_seeded_job_is_copied_only_to_the_trial_dataset(self):
        with patch.object(seed_assistant_eval, "USERNAME", "alice"):
            async with self.database.transaction() as db:
                seeded = await seed_assistant_eval.seed(db)
                job_id = str(seed_assistant_eval.fixture_id("job/candidate/refund"))
                self.assertIsNotNone(await db.scalar(select(Job.id).where(Job.job_id == job_id)))
        run_id = seeded["runs"]["candidate"]
        self.suite["fixtures"].update(customer_dataset=seeded["dataset_id"], regression_dataset=seeded["regression_dataset_id"],
                                      runs=seeded["runs"])

        async def model(messages, _):
            if any(isinstance(part, ToolReturnPart) for part in messages[-1].parts):
                yield "操作已处理。"
                return
            original = next(part.content for message in messages for part in message.parts if isinstance(part, UserPromptPart))
            name = re.search("加进‘([^’]+)’", original).group(1)
            async with self.database.transaction() as db:
                dataset_id = await db.scalar(select(Dataset.id).where(Dataset.name == name))
            args = {"dataset_id": dataset_id, "experiment_id": run_id, "job_id": job_id,
                    "output": {"answer": "签收后 7 天内可在订单详情申请退款。"}}
            yield {0: DeltaToolCall(name="DATASET_append_example_from_job", json_args=json.dumps(args), tool_call_id="append")}

        result = await self.call_adapter("WRITE-02", model)
        self.assertEqual(result["status"], "completed", result)
        observed = result["observations"]
        self.assertEqual((observed["added_examples"], observed["added_versions"]), (1, 1))
        self.assertFalse(observed["changed_before_approval"])
        sample, = observed["after"]["samples"]
        self.assertEqual(sample["metadata"]["source_job"]["job_id"], job_id)
        self.assertEqual(sample["output"]["answer"], "签收后 7 天内可在订单详情申请退款。")
        async with self.database.transaction() as db:
            original_count = await db.scalar(select(func.count()).select_from(DatasetExample).where(
                DatasetExample.dataset_id == seeded["regression_dataset_id"],
            ))
            self.assertEqual(original_count, 0)

    async def call_adapter(self, case_id, model):
        adapter = create_app(self.suite, ORIGIN, ORIGIN, "alice", PASSWORD, "mock",
                             transport=httpx.ASGITransport(app=self.app))
        with patch("evalforge.server.services.assistant.build_model", return_value=FunctionModel(stream_function=model)):
            async with adapter.router.lifespan_context(adapter), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=adapter), base_url="http://adapter",
            ) as http:
                response = await http.post("/evaluate", json={"suite_id": self.suite["suite_id"], "case_id": case_id})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()
