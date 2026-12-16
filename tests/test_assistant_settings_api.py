import asyncio
import json
import socket
from dataclasses import replace
from unittest.mock import patch

import httpx2
from cryptography.fernet import Fernet
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from sqlalchemy import func, select

from api_support import APITestCase, ORIGIN
from evalforge.db.models import Runner, UserSetting
from evalforge.server.assistant.provider_http import personal_model_http
from evalforge.server.errors import APIError


SETTINGS = "/api/v1/me/settings/assistant"
FIELDS = {"protocol": "openai_chat_completions", "base_url": "https://provider.example/v1", "model_name": "personal-a"}
KEY = "test-key-only"


class AssistantSettingsTests(APITestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.register()
        await self.login()
        self.assistant = self.app.state.assistant
        key = Fernet.generate_key()
        self.fernet = Fernet(key)
        self.assistant.config = replace(self.config, assistant_models=("platform",), assistant_api_key="platform-test-key",
                                        assistant_settings_key=key.decode("ascii"))

    async def test_encrypted_settings_are_owner_scoped_and_can_be_cleared(self):
        self.assertEqual((await self.new_client().get(SETTINGS)).status_code, 401)
        self.assertEqual((await self.new_client().put(SETTINGS, json=FIELDS)).status_code, 401)
        self.assertEqual((await self.client.put(SETTINGS, json=FIELDS, headers={"X-CSRF-Token": "invalid"})).status_code, 403)
        preflight = await self.client.options(SETTINGS, headers={
            "Origin": ORIGIN, "Access-Control-Request-Method": "PUT", "Access-Control-Request-Headers": "X-CSRF-Token",
        })
        self.assertEqual(preflight.status_code, 200, preflight.text)
        self.assertEqual((await self.client.get(SETTINGS)).json(), {"settings": None, "effective_source": "platform"})

        saved = await self.client.put(SETTINGS, json={**FIELDS, "base_url": FIELDS["base_url"] + "/", "api_key": KEY})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.headers["cache-control"], "no-store")
        self.assertEqual(saved.json()["effective_source"], "personal")
        self.assertEqual(saved.json()["settings"]["base_url"], FIELDS["base_url"])
        self.assertTrue(saved.json()["settings"]["has_api_key"])
        self.assertNotIn(KEY, saved.text)
        self.assertNotIn("ciphertext", saved.text)
        user_id = (await self.user()).id
        assistant_setting = select(UserSetting).where(UserSetting.user_id == user_id, UserSetting.type == "assistant",
                                                       UserSetting.setting_key == "default")
        async with self.database.transaction() as db:
            row = await db.scalar(assistant_setting)
            saved_key = row.api_key_ciphertext
            self.assertEqual(row.config, FIELDS)
            db.add(UserSetting(user_id=user_id, type="judge_model", setting_key="default",
                               config={**FIELDS, "model_name": "judge-only"}))
        self.assertNotIn(KEY.encode(), saved_key)
        self.assertEqual(self.fernet.decrypt(saved_key), KEY.encode())

        bob = self.new_client()
        await self.register("bob", bob)
        await self.login(bob, username="bob")
        self.assertEqual((await bob.get(SETTINGS)).json(), {"settings": None, "effective_source": "platform"})
        self.assertEqual((await bob.get("/api/v1/assistant/sessions")).json()["models"], ["platform"])
        self.assertEqual((await self.client.get("/api/v1/assistant/sessions")).json()["models"], ["personal-a"])

        retained = await self.client.put(SETTINGS, json={**FIELDS, "model_name": "personal-b"})
        self.assertTrue(retained.json()["settings"]["has_api_key"])
        async with self.database.transaction() as db:
            self.assertEqual((await db.scalar(assistant_setting)).api_key_ciphertext, saved_key)
        changed = await self.client.put(SETTINGS, json={**FIELDS, "base_url": "https://other.example/v2"})
        self.assertEqual(changed.json()["error"]["code"], "assistant_model_origin_changed")
        cleared = await self.client.put(SETTINGS, json={**FIELDS, "base_url": "https://other.example/v2", "api_key": None})
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertEqual(cleared.json()["effective_source"], "platform")
        self.assertFalse(cleared.json()["settings"]["has_api_key"])

    async def test_connection_probe_uses_candidate_or_matching_key_without_saving(self):
        observed = []

        def respond(request):
            observed.append((str(request.url), request.headers["authorization"], json.loads(request.content)["model"]))
            return httpx2.Response(200, json={
                "id": "test", "object": "chat.completion", "created": 1, "model": "personal-a",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
            })

        def client(*_):
            return httpx2.AsyncClient(transport=httpx2.MockTransport(respond))

        with patch("evalforge.server.services.assistant_settings.personal_model_http", side_effect=client):
            probe = await self.client.post(SETTINGS + "/test-connection", json={**FIELDS, "api_key": KEY})
            self.assertEqual(probe.status_code, 200, probe.text)
            self.assertEqual(probe.json(), {"ok": True})
            self.assertIsNone((await self.client.get(SETTINGS)).json()["settings"])
            self.assertEqual((await self.client.put(SETTINGS, json={**FIELDS, "api_key": KEY})).status_code, 200)
            self.assertEqual((await self.client.post(SETTINGS + "/test-connection", json=FIELDS)).status_code, 200)
            for change, code in (({"base_url": "https://other.example/v1"}, "assistant_model_origin_changed"),
                                 ({"api_key": None}, "assistant_api_key_required")):
                denied = await self.client.post(SETTINGS + "/test-connection", json={**FIELDS, **change})
                self.assertEqual(denied.json()["error"]["code"], code)
        self.assertEqual(observed, [("https://provider.example/v1/chat/completions", f"Bearer {KEY}", "personal-a")] * 2)

        failures = []

        def reject(request):
            failures.append(request.url)
            return httpx2.Response(503, json={"error": {"message": KEY}})

        with patch("evalforge.server.services.assistant_settings.personal_model_http",
                   return_value=httpx2.AsyncClient(transport=httpx2.MockTransport(reject))):
            failed = await self.client.post(SETTINGS + "/test-connection", json=FIELDS)
        self.assertEqual(failed.status_code, 502, failed.text)
        self.assertEqual(failed.json()["error"]["code"], "assistant_connection_failed")
        self.assertNotIn(KEY, failed.text)
        self.assertEqual(len(failures), 1)

    async def test_approval_preserves_original_model_and_rejects_unavailable_model(self):
        self.assertEqual((await self.client.put(SETTINGS, json={**FIELDS, "api_key": KEY})).status_code, 200)
        session = (await self.client.post("/api/v1/assistant/sessions", json={})).json()

        async def propose(*_):
            yield {0: DeltaToolCall(name="RUNNER_create_runner", json_args='{"name":"demo"}', tool_call_id="create")}

        with patch("evalforge.server.assistant.provider_http._public_address", return_value="93.184.215.14"), \
             patch("evalforge.server.services.assistant.build_model", return_value=FunctionModel(stream_function=propose)) as model:
            response = await self.client.post("/api/v1/assistant/stream", json={
                "type": "message", "conversation_id": session["conversation_id"],
                "expected_revision": session["revision"], "message": "创建 Runner",
            })
        self.assertIn("event: approval_required", response.text)
        self.assertEqual(model.call_args.args, ("personal-a", KEY, FIELDS["base_url"]))
        self.assertIn("http_client", model.call_args.kwargs)
        detail = (await self.client.get(f"/api/v1/assistant/sessions/{session['conversation_id']}")).json()
        self.assertEqual((await self.client.put(SETTINGS, json={**FIELDS, "model_name": "personal-b"})).status_code, 200)
        decision = {
            "type": "decision", "conversation_id": session["conversation_id"], "expected_revision": detail["revision"],
            "decisions": {"create": True},
        }
        rejected = await self.client.post("/api/v1/assistant/stream", json=decision)
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.assertEqual(rejected.json()["error"]["code"], "assistant_resume_model_unavailable")
        async with self.database.transaction() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Runner)), 0)

        async def resume(*_):
            yield "创建完成"

        edited = {**FIELDS, "base_url": "https://other.example/v2", "api_key": "replacement-key"}
        self.assertEqual((await self.client.put(SETTINGS, json=edited)).status_code, 200)
        with patch("evalforge.server.assistant.provider_http._public_address", return_value="93.184.215.14"), \
             patch("evalforge.server.services.assistant.build_model", return_value=FunctionModel(stream_function=resume)) as model:
            resumed = await self.client.post("/api/v1/assistant/stream", json=decision)
        self.assertIn('"status":"completed"', resumed.text)
        self.assertEqual(model.call_args.args, ("personal-a", "replacement-key", edited["base_url"]))
        async with self.database.transaction() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Runner)), 1)

    async def test_model_transport_pins_public_dns_and_blocks_private_answers(self):
        seen = []

        def respond(request):
            seen.append((request.url.host, request.headers["host"], request.extensions["sni_hostname"]))
            return httpx2.Response(307, headers={"location": "http://127.0.0.1"})

        loop = asyncio.get_running_loop()
        public = (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.215.14", 443))
        private = (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 443))
        with patch.object(loop, "getaddrinfo", return_value=[public]):
            async with personal_model_http(FIELDS["base_url"], ()) as client:
                await client._transport.transport.aclose()
                client._transport.transport = httpx2.MockTransport(respond)
                returned = await client.get(FIELDS["base_url"])
                self.assertEqual(returned.status_code, 307)
        with patch.object(loop, "getaddrinfo", return_value=[public, private]):
            with self.assertRaisesRegex(APIError, "非公网"):
                async with personal_model_http(FIELDS["base_url"], ()):
                    self.fail("Private address must not open a model client")
            response = await self.client.post(SETTINGS + "/test-connection", json={**FIELDS, "api_key": KEY})
            self.assertEqual(response.status_code, 422, response.text)
            self.assertEqual(response.json()["error"]["code"], "assistant_model_origin_forbidden")
        self.assertEqual(seen, [("93.184.215.14", "provider.example", "provider.example")])
