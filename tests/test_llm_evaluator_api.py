import json
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import patch

import httpx2
from cryptography.fernet import Fernet

from api_support import APITestCase
from evalforge.db.models import LLMEvaluator, UserSetting


MODELS = "/api/v1/me/settings/judge-models"
EVALUATORS = "/api/v1/evaluators/llm"
MODEL = {"name": "Judge", "protocol": "openai_chat_completions", "base_url": "https://models.example/v1",
         "model_name": "judge-a", "api_key": "test-key"}


def mock_provider(handler):
    @asynccontextmanager
    async def connection(*_):
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
            yield client
    return patch("evalforge.server.evaluators.judge.personal_model_http", connection)


def judge_response(label, explanation="评审理由"):
    return httpx2.Response(200, json={"model": "judge-resolved", "choices": [{"message": {
        "content": json.dumps({"label": label, "explanation": explanation}),
    }}]})


class LLMEvaluatorAPITests(APITestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.register()
        await self.login()
        key = Fernet.generate_key()
        self.fernet = Fernet(key)
        self.app.state.judge_models.config = replace(self.config, assistant_settings_key=key.decode())

    async def test_personal_model_crud_and_actual_connection_probe(self):
        saved = await self.client.post(MODELS, json=MODEL)
        self.assertEqual(saved.status_code, 201, saved.text)
        self.assertNotIn(MODEL["api_key"], saved.text)
        setting = saved.json()
        setting_id = setting["id"]
        self.assertEqual((await self.client.get(MODELS)).json(), [setting])
        async with self.database.transaction() as db:
            stored = await db.get(UserSetting, setting_id)
            self.assertNotIn("api_key", stored.config)
            self.assertEqual(self.fernet.decrypt(stored.api_key_ciphertext), b"test-key")

        def respond(request):
            self.assertEqual(request.headers["Authorization"], "Bearer test-key")
            self.assertEqual(request.url.path, "/v1/chat/completions")
            self.assertEqual(json.loads(request.content)["response_format"], {"type": "json_object"})
            return judge_response("pass")

        with mock_provider(respond):
            probe = await self.client.post(MODELS + "/test-connection", json={"model_setting_id": setting_id})
            self.assertEqual(probe.status_code, 200, probe.text)
            self.assertTrue(probe.json()["ok"])

        denied = await self.client.patch(f"{MODELS}/{setting_id}", json={"base_url": "https://other.example/v1"})
        self.assertEqual(denied.json()["error"]["code"], "judge_model_origin_changed")
        changed = await self.client.patch(f"{MODELS}/{setting_id}", json={"model_name": "judge-b"})
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertTrue(changed.json()["has_api_key"])
        self.assertEqual(changed.json()["model_name"], "judge-b")
        bob = self.new_client()
        await self.register("bob", bob)
        await self.login(bob, username="bob")
        self.assertEqual((await bob.get(MODELS)).json(), [])
        self.assertEqual((await bob.patch(f"{MODELS}/{setting_id}", json={"name": "changed"})).status_code, 404)
        self.assertEqual((await bob.post(MODELS + "/test-connection", json={"model_setting_id": setting_id})).status_code, 404)
        cleared = await self.client.patch(f"{MODELS}/{setting_id}", json={"api_key": None})
        self.assertFalse(cleared.json()["has_api_key"])

    async def test_templates_preview_publish_revision_and_archive(self):
        setting_id = (await self.client.post(MODELS, json=MODEL)).json()["id"]
        templates = (await self.client.get(EVALUATORS + "/templates")).json()
        self.assertEqual({item["key"] for item in templates}, {"correctness", "faithfulness"})
        response = await self.client.post(EVALUATORS, json={"name": "Judge of answers", "template_key": "faithfulness"})
        self.assertEqual(response.status_code, 201, response.text)
        initial = response.json()
        url = f"{EVALUATORS}/{initial['id']}"
        self.assertEqual((await self.client.get(url)).json(), initial)
        self.assertEqual((await self.client.post(url + "/versions")).status_code, 422)
        saved = await self.client.patch(url + "/draft", json={"model_setting_id": setting_id,
                                                            "expected_draft_hash": initial["draft_hash"]})
        self.assertEqual(saved.status_code, 200, saved.text)
        draft = saved.json()["draft"]
        inputs = {"answer": "不准确的答案", "evidence": "材料"}
        preview_request = {"draft": draft, "sample": {"type": "manual", "inputs": inputs}}

        def respond(request):
            messages = json.loads(request.content)["messages"]
            self.assertNotIn(inputs["answer"], messages[0]["content"])
            self.assertEqual(json.loads(messages[1]["content"]), inputs)
            return judge_response("fail")

        with mock_provider(respond):
            preview = await self.client.post(EVALUATORS + "/preview", json=preview_request)
            self.assertEqual(preview.status_code, 200, preview.text)
            self.assertEqual(preview.json()["result"]["score"], 0)
            self.assertEqual(preview.json()["judge"], {"model_name": "judge-a", "reported_model_name": "judge-resolved"})
        with mock_provider(lambda _: judge_response("invalid")):
            preview = await self.client.post(EVALUATORS + "/preview", json=preview_request)
            self.assertEqual(preview.json()["error"]["code"], "judge_invalid_response")

        conflict = await self.client.post(url + "/versions", json={"expected_draft_hash": initial["draft_hash"]})
        self.assertEqual(conflict.status_code, 409, conflict.text)
        release = await self.client.post(url + "/versions", json={"expected_draft_hash": saved.json()["draft_hash"]})
        self.assertEqual(release.status_code, 201, release.text)
        self.assertEqual((await self.client.get(url + "/versions")).json()["items"], [release.json()])
        self.assertEqual((await self.client.patch(url + "/draft", json={"prompt": "new draft"})).status_code, 200)
        self.assertEqual((await self.client.patch(url, json={"name": "Renamed"})).json()["name"], "Renamed")
        version_url = url + f"/versions/{release.json()['id']}"
        self.assertEqual((await self.client.get(version_url)).json()["prompt"], draft["prompt"])
        published = await self.client.get(EVALUATORS, params={"published_only": True})
        self.assertEqual(published.status_code, 200, published.text)
        self.assertEqual(published.json()["items"][0]["latest_version"], release.json())
        self.assertIsNotNone((await self.client.post(url + "/archive")).json()["archived_at"])
        self.assertEqual((await self.client.get(EVALUATORS)).json()["items"], [])
        self.assertEqual((await self.client.get(EVALUATORS, params={"include_archived": True})).json()["total"], 1)
        self.assertEqual((await self.client.get(version_url)).status_code, 200)
        self.assertEqual((await self.client.patch(url + "/draft", json={"prompt": "blocked"})).status_code, 409)

    async def test_legacy_prompt_reference_opens_as_an_editable_draft(self):
        owner_id = (await self.user()).id
        legacy_configs = [{"type": "CONTINUOUS", "upper_bound": 10}]
        async with self.database.transaction() as db:
            row = LLMEvaluator(name="Legacy", user_id=owner_id, prompt_id=1, draft_output_configs=legacy_configs)
            db.add(row)
            await db.flush()
            evaluator_id = row.id
        detail = await self.client.get(f"{EVALUATORS}/{evaluator_id}")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["draft"]["output_configs"], [])
        async with self.database.transaction() as db:
            self.assertEqual((await db.get(LLMEvaluator, evaluator_id)).draft_output_configs, legacy_configs)
