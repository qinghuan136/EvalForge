"""数据集接口的格式、归属、版本快照与事务测试。"""

import json
from datetime import datetime, timezone
from unittest.mock import patch

from sqlalchemy import event, func, select
from sqlalchemy.exc import OperationalError

from api_support import APITestCase
from evalforge.db.models import Dataset, DatasetExample, DatasetExampleRevision, DatasetVersion, Job, Runner
from evalforge.server.runner_auth import RunnerIdentity
from evalforge.server.runner_connections import RegisteredConnection, RunnerConnections
from evalforge.server.services.dispatch import DispatchClaim, DispatchService
from evalforge.server.services.runtime_loader import RuntimeLoader

URL = "/api/v1/datasets/import"


class DatasetImportAPITests(APITestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.register()
        await self.login()

    async def upload(self, content, *, format="jsonl", client=None, **fields):
        if isinstance(content, str):
            content = content.encode("utf-8")
        return await (client or self.client).post(
            URL, data={"name": "测试集", "format": format, **fields}, files={"file": (f"cases.{format}", content)},
        )

    def assert_error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.json()["error"]["code"], code)

    async def assert_counts(self, *, datasets=0, samples=0):
        async with self.database.transaction() as db:
            for model, count in [(Dataset, datasets), (DatasetVersion, datasets),
                                 (DatasetExample, samples), (DatasetExampleRevision, samples)]:
                self.assertEqual(await db.scalar(select(func.count()).select_from(model)), count)

    async def test_csv_preserves_selected_column_names_values_and_version(self):
        response = await self.upload(
            '\ufeffquery,code,answer,category,ignore\r\n"你好,\r\n世界",00123,巴黎,地理,忽略\r\n'
            '再见,007,,问候,忽略\r\n',
            format="csv", input_keys=["query", "code"], output_keys=["answer"], metadata_keys=["category"],
            name="  问答用例  ", description="Agent 回归",
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        info = response.json()
        self.assertEqual(info["example_count"], 2)
        owner = await self.user()
        async with self.database.transaction() as db:
            dataset = await db.get(Dataset, info["dataset_id"])
            version = await db.get(DatasetVersion, info["dataset_version_id"])
            self.assertEqual((dataset.name, dataset.description, dataset.user_id), ("问答用例", "Agent 回归", owner.id))
            self.assertEqual((version.dataset_id, version.user_id), (dataset.id, owner.id))
            rows = (await db.scalars(select(DatasetExampleRevision).join(DatasetExample)
                                     .where(DatasetExample.dataset_id == dataset.id)
                                     .order_by(DatasetExample.id))).all()
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(row.revision_kind == "CREATE" and row.dataset_version_id == version.id for row in rows))
            self.assertEqual(rows[0].input, {"query": "你好,\r\n世界", "code": "00123"})
            self.assertEqual(rows[0].output, {"answer": "巴黎"})
            self.assertEqual(rows[0].metadata_, {"category": "地理"})
            self.assertEqual(rows[1].output, {"answer": ""})

    async def test_dataset_reads_are_owner_scoped_and_page_stably(self):
        path = "/api/v1/datasets"
        first = (await self.upload('{"input":{}}', name="first")).json()
        other = self.new_client()
        await self.register("bob", other)
        await self.login(other, username="bob")
        foreign = (await self.upload('{"input":{}}', name="foreign", client=other)).json()
        async with self.database.transaction() as db:
            original = await db.get(Dataset, first["dataset_id"])
            empty = Dataset(name="empty", user_id=original.user_id, created_at=original.created_at,
                            metadata_={"tags": ["demo"]})
            db.add(empty)
            await db.flush()
            empty_id = empty.id

        self.client.headers.pop("X-CSRF-Token")
        for page, expected in [(1, empty_id), (2, first["dataset_id"])]:
            response = await self.client.get(path, params={"page": page, "pagesize": 1})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(response.json()["total"], 2)
            item, = response.json()["items"]
            self.assertEqual(item["dataset_id"], expected)
            self.assertEqual(item["latest_version_id"], None if page == 1 else first["dataset_version_id"])
            self.assertNotIn("metadata", item)
            self.assertTrue(item["created_at"].endswith("Z"))

        for suffix in ("", "/examples", "/versions"):
            self.assert_error(await self.client.get(f"{path}/{foreign['dataset_id']}{suffix}"),
                              404, "dataset_not_found")
        for suffix in ("", f"/{empty_id}", f"/{empty_id}/examples", f"/{empty_id}/versions"):
            self.assert_error(await self.new_client().get(path + suffix), 401, "not_authenticated")
        self.assert_error(await self.client.get(path, params={"pagesize": 101}), 422, "invalid_request")
        self.assert_error(await self.client.get(f"{path}/{empty_id}/examples", params={"version_id": 0}),
                          422, "invalid_request")
        self.assert_error(await self.client.get(f"{path}/{empty_id}/examples",
                                               params={"version_id": foreign["dataset_version_id"]}),
                          404, "dataset_version_not_found")
        empty_detail = (await self.client.get(f"{path}/{empty_id}")).json()
        self.assertEqual((empty_detail["example_count"], empty_detail["metadata"]), (0, {"tags": ["demo"]}))
        self.assertEqual((await self.client.get(f"{path}/{empty_id}/examples")).json(), {
            "dataset_id": empty_id, "dataset_version_id": None, "items": [], "total": 0, "page": 1, "pagesize": 20,
        })
        self.assertEqual((await self.client.get(f"{path}/{empty_id}/versions")).json(), {
            "dataset_id": empty_id, "items": [], "total": 0, "page": 1, "pagesize": 20,
        })

    async def test_dataset_examples_use_latest_revision_at_selected_version(self):
        created = (await self.upload('\n'.join(json.dumps({
            "input": {"n": n}, "output": {"answer": n}, "metadata": {"tag": "original"},
        }) for n in (1, 2, 3)))).json()
        dataset_id, v1 = created["dataset_id"], created["dataset_version_id"]
        path = f"/api/v1/datasets/{dataset_id}"
        examples = path + "/examples"
        initial = (await self.client.get(examples)).json()["items"]
        first, second, third = (item["example_id"] for item in initial)
        for body in ({}, {"input": None}, {"output": []}, {"metadata": {"value": "\x00"}}):
            self.assert_error(await self.client.patch(f"{examples}/{first}", json=body), 422, "invalid_request")
        patched = await self.client.patch(f"{examples}/{first}", json={"input": {"n": 10}, "output": {}})
        self.assertEqual(patched.status_code, 200, patched.text)
        v2 = patched.json()["dataset_version_id"]
        self.assertEqual(patched.json(), {"dataset_id": dataset_id, "dataset_version_id": v2, "example_id": first})
        deleted = await self.client.delete(f"{examples}/{second}")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        v3 = deleted.json()["dataset_version_id"]
        self.assertEqual(deleted.json(), {"dataset_id": dataset_id, "dataset_version_id": v3, "example_id": second})
        self.assertLess(v1, v2)
        self.assertLess(v2, v3)
        self.assert_error(await self.client.delete(f"{examples}/{second}"), 404, "dataset_example_not_found")
        self.assert_error(await self.client.patch(f"{examples}/{second}", json={"input": {}}),
                          404, "dataset_example_not_found")

        detail = (await self.client.get(path)).json()
        self.assertEqual((detail["latest_version_id"], detail["example_count"]), (v3, 2))
        old = (await self.client.get(examples, params={"version_id": v1})).json()
        self.assertEqual((old["dataset_version_id"], old["total"]), (v1, 3))
        self.assertEqual(old["items"], initial)
        edited = {"example_id": first, "input": {"n": 10}, "output": {}, "metadata": {"tag": "original"}}
        self.assertEqual((await self.client.get(examples, params={"version_id": v2})).json()["items"],
                         [edited, initial[1], initial[2]])
        latest = (await self.client.get(examples, params={"pagesize": 1})).json()
        self.assertEqual((latest["dataset_version_id"], latest["total"], latest["items"]), (v3, 2, [edited]))
        next_page = (await self.client.get(examples, params={"page": 2, "pagesize": 1})).json()
        self.assertEqual(next_page["items"][0]["example_id"], third)

        for page, expected in ((1, [v3, v2]), (2, [v1]), (3, [])):
            response = await self.client.get(path + "/versions", params={"page": page, "pagesize": 2})
            self.assertEqual(response.status_code, 200, response.text)
            versions = response.json()
            self.assertEqual((versions["dataset_id"], versions["page"], versions["pagesize"], versions["total"]),
                             (dataset_id, page, 2, 3))
            self.assertEqual([item["dataset_version_id"] for item in versions["items"]], expected)
            self.assertTrue(all(item["created_at"].endswith("Z") for item in versions["items"]))

    async def test_dataset_metadata_update_and_example_mutations_are_owner_scoped(self):
        base = "/api/v1/datasets"
        dataset = (await self.client.post(base, json={"name": "源数据集", "description": "初始描述"})).json()
        own = (await self.client.post(base, json={"name": "同用户数据集"})).json()
        other = self.new_client()
        await self.register("bob", other)
        await self.login(other, username="bob")
        foreign = (await self.upload('{"input":{}}', name="其他用户数据集", client=other)).json()
        foreign_path = f"{base}/{foreign['dataset_id']}"
        foreign_examples = foreign_path + "/examples"
        foreign_example, = (await other.get(foreign_examples)).json()["items"]
        example_id = foreign_example["example_id"]

        path = f"{base}/{dataset['dataset_id']}"
        renamed = await self.client.patch(path, json={"name": "  改名后  "})
        self.assertEqual(renamed.status_code, 200, renamed.text)
        self.assertEqual((renamed.json()["name"], renamed.json()["description"]), ("改名后", "初始描述"))
        cleared = await self.client.patch(path, json={"description": None})
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertEqual((cleared.json()["name"], cleared.json()["description"]), ("改名后", None))
        self.assertEqual(cleared.json()["latest_version_id"], dataset["latest_version_id"])
        for body in ({}, {"name": None, "description": "有效"}, {"name": "   "}):
            self.assert_error(await self.client.patch(path, json=body), 422, "invalid_request")
        for duplicate in (own["name"], "其他用户数据集"):
            self.assert_error(await self.client.patch(path, json={"name": duplicate}), 409, "dataset_name_conflict")
        self.assertEqual((await self.client.get(path)).json(), cleared.json())
        self.assert_error(await self.client.patch(foreign_path, json={"name": "无权限"}), 404, "dataset_not_found")
        self.assert_error(await self.client.patch(f"{foreign_examples}/{example_id}", json={"input": {}}),
                          404, "dataset_not_found")
        self.assert_error(await self.client.delete(f"{foreign_examples}/{example_id}"), 404, "dataset_not_found")
        own_example_url = f"{path}/examples/{example_id}"
        self.assert_error(await self.client.patch(own_example_url, json={"input": {}}), 404, "dataset_example_not_found")
        self.assert_error(await self.client.delete(own_example_url), 404, "dataset_example_not_found")
        self.assertEqual((await self.client.get(path + "/versions")).json()["total"], 1)

    async def test_create_empty_dataset_and_append_batch_without_changing_old_versions(self):
        path = "/api/v1/datasets"
        created = await self.client.post(path, json={"name": "  空回归集  ", "description": "客服回归"})
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.headers["cache-control"], "no-store")
        dataset = created.json()
        self.assertEqual((dataset["name"], dataset["example_count"]), ("空回归集", 0))
        dataset_path = f"{path}/{dataset['dataset_id']}"
        self.assertEqual((await self.client.get(dataset_path)).json(), dataset)
        examples_url = dataset_path + "/examples"
        initial = (await self.client.get(examples_url)).json()
        self.assertEqual((initial["dataset_version_id"], initial["items"]), (dataset["latest_version_id"], []))
        self.assert_error(await self.client.post(path, json={"name": dataset["name"]}), 409, "dataset_name_conflict")

        samples = [
            {"input": {"question": "怎么退款？"}, "output": {"answer": "在订单页申请"}, "metadata": {"kind": "refund"}},
            {"input": {"messages": [{"role": "user", "content": "你好"}]}, "output": {}},
        ]
        added = await self.client.post(examples_url, json={"examples": samples})
        self.assertEqual(added.status_code, 201, added.text)
        first_batch = added.json()
        self.assertEqual(first_batch["dataset_id"], dataset["dataset_id"])
        self.assertEqual(len(first_batch["example_ids"]), 2)
        self.assertGreater(first_batch["dataset_version_id"], initial["dataset_version_id"])
        next_batch = await self.client.post(examples_url, json={"examples": [{"input": {"n": 3}, "output": {}}]})
        self.assertEqual(next_batch.status_code, 201, next_batch.text)
        latest = (await self.client.get(examples_url)).json()
        self.assertEqual(latest["dataset_version_id"], next_batch.json()["dataset_version_id"])
        self.assertEqual([item["example_id"] for item in latest["items"]],
                         first_batch["example_ids"] + next_batch.json()["example_ids"])
        self.assertEqual(latest["items"][0]["metadata"], samples[0]["metadata"])
        self.assertEqual(latest["items"][1]["metadata"], {})
        for version_id, total in ((initial["dataset_version_id"], 0), (first_batch["dataset_version_id"], 2)):
            old = (await self.client.get(examples_url, params={"version_id": version_id})).json()
            self.assertEqual(old["total"], total)

        for examples in ([], [{"input": {}, "output": []}], [{"input": {"value": "\x00"}, "output": {}}]):
            self.assert_error(await self.client.post(examples_url, json={"examples": examples}), 422, "invalid_request")
        self.assertEqual((await self.client.get(examples_url)).json(), latest)

    async def test_append_from_job_uses_frozen_reference_edits_and_verified_provenance(self):
        source_input = {"question": "怎么退款？"}
        reference = {"answer": "在订单页申请退款"}
        source = (await self.upload(json.dumps({
            "input": source_input, "output": reference, "metadata": {"topic": "refund", "source_job": {"job_id": "old"}},
        }), name="来源数据集")).json()
        target = (await self.client.post("/api/v1/datasets", json={"name": "客服回归集"})).json()
        owner = await self.user()
        async with self.database.transaction() as db:
            runner = Runner(name="开发机", owner_user_id=owner.id)
            db.add(runner)
            await db.flush()
        await RunnerConnections(self.redis).register(runner.runner_id, RegisteredConnection(
            session_id="test-session", phase="syncing", capabilities=["http_json"],
        ), 60)
        created = await self.client.post(f"/api/v1/datasets/{source['dataset_id']}/experiments", json={
            "name": "来源 Run", "execution_config": {"runner_id": runner.runner_id, "agent_target_id": "test-agent"},
        })
        self.assertEqual(created.status_code, 201, created.text)
        experiment_id = created.json()["experiment_id"]
        trace_id = "1" * 32
        async with self.database.transaction() as db:
            job = await db.scalar(select(Job).where(Job.experiment_id == experiment_id))
            job.status, job.output, job.trace_id = "succeeded", {"task_output": {"answer": "联系人工"}}, trace_id
            job_id, sample_id = job.job_id, job.dataset_example_id
        source_example = f"/api/v1/datasets/{source['dataset_id']}/examples/{sample_id}"
        patched = await self.client.patch(source_example, json={"input": {"question": "后来改了"}, "output": {}})
        self.assertEqual(patched.status_code, 200, patched.text)
        removed = await self.client.delete(source_example)
        self.assertEqual(removed.status_code, 200, removed.text)
        frozen = await self.client.get(f"/api/v1/experiments/{experiment_id}/jobs/{job_id}")
        self.assertEqual(frozen.status_code, 200, frozen.text)
        self.assertEqual((frozen.json()["input"], frozen.json()["reference"]), (source_input, reference))

        example_url = f"/api/v1/datasets/{target['dataset_id']}/examples"
        source_ids = {"experiment_id": experiment_id, "job_id": job_id}
        direct = await self.client.post(example_url + "/from-job", json=source_ids)
        self.assertEqual(direct.status_code, 201, direct.text)
        revised_reference = {"answer": "进入订单详情，点击申请退款"}
        edited = await self.client.post(example_url + "/from-job", json={
            **source_ids, "input": {}, "output": revised_reference,
        })
        self.assertEqual(edited.status_code, 201, edited.text)
        copied, corrected = (await self.client.get(example_url)).json()["items"]
        self.assertEqual((copied["input"], copied["output"]), (source_input, reference))
        self.assertEqual((corrected["input"], corrected["output"]), ({}, revised_reference))
        self.assertEqual(copied["metadata"], {"topic": "refund", "source_job": {**source_ids, "trace_id": trace_id}})
        self.assertEqual(corrected["metadata"], copied["metadata"])
        self.assert_error(await self.client.post(example_url + "/from-job", json={**source_ids, "job_id": "missing"}),
                          404, "job_not_found")

        other = self.new_client()
        await self.register("bob", other)
        await self.login(other, username="bob")
        foreign = (await other.post("/api/v1/datasets", json={"name": "其他人的回归集"})).json()
        foreign_url = f"/api/v1/datasets/{foreign['dataset_id']}/examples"
        self.assert_error(await other.post(example_url, json={"examples": [{"input": {}, "output": {}}]}),
                          404, "dataset_not_found")
        self.assert_error(await other.post(foreign_url + "/from-job", json=source_ids), 404, "experiment_not_found")
        self.assert_error(await self.client.post(foreign_url + "/from-job", json=source_ids), 404, "dataset_not_found")
        self.assertEqual((await other.get(foreign_url)).json()["total"], 0)

    async def test_dataset_json_writes_require_login_and_csrf(self):
        self.client.headers.pop("X-CSRF-Token")
        guest = self.new_client()
        for method, path, body in (
            ("POST", "/api/v1/datasets", {"name": "未授权"}),
            ("POST", "/api/v1/datasets/1/examples", {"examples": [{"input": {}, "output": {}}]}),
            ("POST", "/api/v1/datasets/1/examples/from-job", {"experiment_id": 1, "job_id": "job"}),
            ("PATCH", "/api/v1/datasets/1", {"description": "未授权"}),
            ("PATCH", "/api/v1/datasets/1/examples/1", {"input": {}}),
            ("DELETE", "/api/v1/datasets/1/examples/1", None),
        ):
            self.assert_error(await guest.request(method, path, json=body), 401, "not_authenticated")
            self.assert_error(await self.client.request(method, path, json=body), 403, "csrf_invalid")
        await self.assert_counts()

    async def test_jsonl_preserves_nested_objects_through_experiment_dispatch(self):
        sample = {"input": {"messages": [{"role": "user", "content": "你好"}], "max_tokens": 10, "verbose": False},
                  "output": {"answer": "你好", "citations": [{"source": 1}]},
                  "metadata": {"topic": "greeting"}}
        no_reference = {"input": {"messages": []}}
        response = await self.upload("\n\n".join(json.dumps(row, ensure_ascii=False) for row in (sample, no_reference)))
        self.assertEqual(response.status_code, 201, response.text)
        info = response.json()
        owner = await self.user()
        async with self.database.transaction() as db:
            first, second = (await db.scalars(select(DatasetExampleRevision).order_by(DatasetExampleRevision.id))).all()
            self.assertEqual((first.input, first.output, first.metadata_),
                             (sample["input"], sample["output"], sample["metadata"]))
            self.assertEqual((second.input, second.output, second.metadata_), (no_reference["input"], {}, {}))
            runner = Runner(name="开发机", owner_user_id=owner.id)
            db.add(runner)
            await db.flush()
        await RunnerConnections(self.redis).register(runner.runner_id, RegisteredConnection(
            session_id="test-session", phase="syncing", capabilities=["http_json"],
        ), 60)
        experiment = await self.client.post(f"/api/v1/datasets/{info['dataset_id']}/experiments", json={
            "name": "导入后运行",
            "dataset_version_id": info["dataset_version_id"],
            "execution_config": {"runner_id": runner.runner_id, "agent_target_id": "test-agent"},
        })
        self.assertEqual(experiment.status_code, 201, experiment.text)
        self.assertEqual(experiment.json()["progress"]["queued"], 2)
        identity = RunnerIdentity(runner.runner_id, owner.id, 1, datetime.max.replace(tzinfo=timezone.utc), b"")
        snapshot = await RuntimeLoader(self.database).load(identity)
        runtime = snapshot.experiments[experiment.json()["experiment_id"]]
        claim = await DispatchService(self.database).claim(identity, runtime, runtime.reserve_task())
        self.assertIsInstance(claim, DispatchClaim)
        self.assertEqual(claim.payload["input"], sample["input"])
        self.assertNotIn("output", claim.payload)

    async def test_invalid_jsonl_reports_line_and_does_not_save_valid_prefix(self):
        for bad, field in [
            ('{"input": {}, "output": "巴黎"}', "output"),
            ('{"input": {"n": NaN}}', "input"),
            ('{"input": {"n": "\\u0000"}}', "input"),
            ('{"input": {"n": 1, "n": 2}}', "重复字段"),
            ('{"output": {}}', "input"),
        ]:
            with self.subTest(bad=bad):
                response = await self.upload('{"input":{"query":"第一条"}}\n\n' + bad)
                self.assert_error(response, 422, "invalid_dataset_file")
                self.assertIn("第 3 行", response.json()["error"]["message"])
                self.assertIn(field, response.json()["error"]["message"])
        await self.assert_counts()

    async def test_csv_rejects_ambiguous_columns_and_malformed_rows(self):
        for fields in [{"input_keys": ["missing"]}, {"input_keys": ["query"], "output_keys": ["query"]}, {}]:
            self.assert_error(await self.upload("query,answer\nhi,hello\n", format="csv", **fields),
                              422, "invalid_dataset_columns")
        response = await self.upload("query,answer\nhi,hello\nbye\n", format="csv", input_keys=["query"])
        self.assert_error(response, 422, "invalid_dataset_file")
        self.assertIn("第 3 行", response.json()["error"]["message"])
        self.assert_error(await self.upload("query\n", format="csv", input_keys=["query"]),
                          422, "empty_dataset_file")
        await self.assert_counts()

    async def test_upload_requires_login_and_csrf_and_enforces_size_limits(self):
        content = '{"input":{"query":"hi"}}'
        self.assert_error(await self.upload(content, client=self.new_client()), 401, "not_authenticated")
        csrf = self.client.headers.pop("X-CSRF-Token")
        self.assert_error(await self.upload(content), 403, "csrf_invalid")
        self.client.headers["X-CSRF-Token"] = csrf
        with patch("evalforge.server.routes.datasets.MAX_DATASET_UPLOAD_BYTES", 100):
            for size in (101, 70_000):
                self.assert_error(await self.upload(b" " * size), 413, "dataset_file_too_large")
        with patch("evalforge.server.dataset_import.MAX_DATASET_EXAMPLES", 1):
            self.assert_error(await self.upload(f"{content}\n{content}"), 413, "dataset_too_many_examples")
        self.assert_error(await self.upload(b"\xff"), 422, "invalid_dataset_encoding")
        await self.assert_counts()

    async def test_duplicate_name_does_not_append_and_database_failure_rolls_back(self):
        sample = '{"input":{},"output":{"answer":"hello"}}'
        first = await self.upload(sample)
        self.assertEqual(first.status_code, 201, first.text)
        self.assert_error(await self.upload(sample), 409, "dataset_name_conflict")
        dataset_path = f"/api/v1/datasets/{first.json()['dataset_id']}"
        examples = dataset_path + "/examples"
        detail_before = (await self.client.get(dataset_path)).json()
        before = (await self.client.get(examples)).json()
        example_path = f"{examples}/{before['items'][0]['example_id']}"

        def fail_revision_insert(_conn, _cursor, statement, params, _context, _many):
            if statement.lstrip().upper().startswith("INSERT INTO DATASET_EXAMPLE_REVISIONS"):
                raise OperationalError(statement, params, RuntimeError("private failure details"))

        engine = self.database.engine.sync_engine
        event.listen(engine, "before_cursor_execute", fail_revision_insert)
        try:
            failed = await self.upload(sample, name="需要回滚")
            append_failed = await self.client.post(examples, json={
                "examples": [json.loads(sample), json.loads(sample)],
            })
            edit_failed = await self.client.patch(example_path, json={"output": {}})
            delete_failed = await self.client.delete(example_path)
        finally:
            event.remove(engine, "before_cursor_execute", fail_revision_insert)
        for response in (failed, append_failed, edit_failed, delete_failed):
            self.assert_error(response, 503, "service_unavailable")
            self.assertNotIn("private failure details", response.text)
        self.assertEqual((await self.client.get(dataset_path)).json(), detail_before)
        self.assertEqual((await self.client.get(examples)).json(), before)
        await self.assert_counts(datasets=1, samples=1)
