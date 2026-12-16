"""实验 API 契约：版本快照、创建事务、归属、分页及 Job 进度。"""

import json
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import delete, event, func, select, update
from sqlalchemy.exc import OperationalError

from api_support import APITestCase
from evalforge.db.models import (
    BuiltinEvaluator, Dataset, DatasetEvaluators, DatasetExample, DatasetExampleRevision, DatasetVersion, Experiment,
    ExperimentConfig, ExperimentDatasetExample, Job, JobEvaluation, Runner, RunnerAttempt,
)
from evalforge.server.runner_connections import RUNNER_SESSION_PREFIX, RegisteredConnection, RunnerConnections
from evalforge.server.services.evaluation_queries import missing_evaluation_items
from evalforge.server.services.evaluations import EvaluationService
from test_llm_evaluator_api import (
    EVALUATORS as LLM_EVALUATORS, MODEL as JUDGE_MODEL, MODELS as JUDGE_MODELS, judge_response, mock_provider,
)


class ExperimentAPITests(APITestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.register()
        await self.login()
        self.owner_id = (await self.user()).id
        async with self.database.transaction() as db:
            dataset = Dataset(name="订单测试集", user_id=self.owner_id)
            runner = Runner(name="开发机", owner_user_id=self.owner_id)
            db.add_all([dataset, runner])
            await db.flush()
            self.dataset_id, self.runner_id = dataset.id, runner.runner_id
            self.v1 = await self.version(db, dataset.id)
            examples = [DatasetExample(dataset_id=dataset.id) for _ in range(3)]
            db.add_all(examples)
            await db.flush()
            self.example_ids = [row.id for row in examples]
            self.original_revisions = [await self.revise(db, row.id, self.v1, "CREATE") for row in examples]
            self.v2 = await self.version(db, dataset.id)
            self.updated_revision = await self.revise(db, self.example_ids[0], self.v2, "PATCH")
            await self.revise(db, self.example_ids[1], self.v2, "DELETE")
        self.path = f"/api/v1/datasets/{self.dataset_id}/experiments"
        self.evaluator_path = f"/api/v1/datasets/{self.dataset_id}/evaluators"
        self.connections = RunnerConnections(self.redis)
        await self.connect_runner(["http_json"])

    async def connect_runner(self, capabilities):
        await self.connections.register(self.runner_id, RegisteredConnection(
            session_id="test-session", phase="syncing", capabilities=capabilities,
        ), 60)

    @staticmethod
    async def version(db, dataset_id):
        version = DatasetVersion(dataset_id=dataset_id)
        db.add(version)
        await db.flush()
        return version.id

    @staticmethod
    async def revise(db, example_id, version_id, kind):
        revision = DatasetExampleRevision(dataset_example_id=example_id, dataset_version_id=version_id,
                                          revision_kind=kind, input={"version": version_id}, output={})
        db.add(revision)
        await db.flush()
        return revision.id

    def payload(self, **changes):
        return {"name": "  订单回归  ", "execution_config": {
            "runner_id": self.runner_id, "agent_target_id": "  order-agent  ",
        }, **changes}

    async def create_experiment(self, **changes):
        response = await self.client.post(self.path, json=self.payload(**changes))
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.headers["location"], f"/api/v1/experiments/{response.json()['experiment_id']}")
        self.assertEqual(response.headers["cache-control"], "no-store")
        return response

    def assert_error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.json()["error"]["code"], code)

    @staticmethod
    def evaluator_payload(**changes):
        return {"name": "category_match", "evaluator_key": "exact_match", "input_mapping": {
            "path_mapping": {"actual": "$.output.items[0].label", "expected": "$.reference.category"},
            "literal_mapping": {"case_sensitive": False},
        }, **changes}

    async def create_evaluator(self, path=None, **changes):
        response = await self.client.post(path or self.evaluator_path, json=self.evaluator_payload(**changes))
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def config_payload(self, **changes):
        return {"name": "订单回归", "dataset_id": self.dataset_id, "runner_id": self.runner_id,
                "agent_target_id": "order-agent", **changes}

    async def save_config(self, **changes):
        response = await self.client.post("/api/v1/experiment-configs", json=self.config_payload(**changes))
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        return response.json()

    async def test_llm_judge_uses_current_model_and_records_each_execution_model(self):
        models = self.app.state.judge_models
        models.config = replace(self.config, assistant_settings_key=Fernet.generate_key().decode())
        model = await self.client.post(JUDGE_MODELS, json=JUDGE_MODEL)
        self.assertEqual(model.status_code, 201, model.text)
        model_id = model.json()["id"]
        evaluator = await self.client.post(LLM_EVALUATORS, json={"name": "faithfulness", "template_key": "faithfulness"})
        self.assertEqual(evaluator.status_code, 201, evaluator.text)
        url = f"{LLM_EVALUATORS}/{evaluator.json()['id']}"
        saved = await self.client.patch(url + "/draft", json={"model_setting_id": model_id})
        self.assertEqual(saved.status_code, 200, saved.text)
        published = await self.client.post(url + "/versions")
        self.assertEqual(published.status_code, 201, published.text)
        mapping = {"path_mapping": {"answer": "$.output.answer"}, "literal_mapping": {"evidence": ["退货期为七天"]}}
        config = await self.save_config(evaluators=[{"kind": "LLM", "name": "faithfulness",
                                                    "llm_evaluator_version_id": published.json()["id"],
                                                    "input_mapping": mapping}])
        self.assertEqual(config["evaluators"][0]["llm_evaluator_version_number"], 1)
        runs = []
        with patch.object(self.app.state.scheduler, "has_ready_runner", return_value=True):
            for _ in range(2):
                response = await self.client.post(f"/api/v1/runners/{self.runner_id}/experiment-configs/{config['id']}/runs",
                                                  json={"dataset_version_id": self.v2})
                self.assertEqual(response.status_code, 201, response.text)
                runs.append(response.json()["experiment_id"])
        job_ids = []
        items = []
        async with self.database.transaction() as db:
            for run_id in runs:
                experiment = await db.get(Experiment, run_id)
                experiment.status = "running"
                job = await db.scalar(select(Job).where(Job.experiment_id == run_id,
                                                        Job.dataset_example_id == self.example_ids[0]))
                job.status = "succeeded"
                job.output = {"task_output": {"answer": "七天内可以退货"}}
                job_ids.append(job.job_id)
                await db.flush()
                items.append((await missing_evaluation_items(db, Job.id == job.id))[0][1])

        observed = []

        def respond(request):
            observed.append(json.loads(request.content)["model"])
            return judge_response("pass")

        preview_request = {"draft": saved.json()["draft"], "sample": {"type": "job", "experiment_id": runs[0],
                           "job_id": job_ids[0], "input_mapping": mapping}}
        service = EvaluationService(self.database, judge=models)
        with mock_provider(respond):
            await service.run(items[0])
            preview = await self.client.post(LLM_EVALUATORS + "/preview", json=preview_request)
            self.assertEqual(preview.status_code, 200, preview.text)
            self.assertEqual(preview.json()["inputs"]["answer"], "七天内可以退货")
            changed = await self.client.patch(f"{JUDGE_MODELS}/{model_id}", json={"model_name": "judge-b"})
            self.assertEqual(changed.status_code, 200, changed.text)
            self.assertEqual((await self.client.post(url + "/archive")).status_code, 200)
            await service.run(items[1])
        self.assertEqual(observed, ["judge-a", "judge-a", "judge-b"])
        for run_id, job_id, name in zip(runs, job_ids, ("judge-a", "judge-b")):
            detail = await self.client.get(f"/api/v1/experiments/{run_id}/jobs/{job_id}")
            self.assertEqual(detail.status_code, 200, detail.text)
            score, = detail.json()["evaluations"]
            self.assertEqual((score["score"], score["label"], score["error"]), (1.0, "pass", None))
            self.assertEqual(score["judge"]["model_name"], name)
        async with self.database.transaction() as db:
            self.assertEqual((await db.scalars(select(JobEvaluation.annotator_kind))).all(), ["LLM", "LLM"])

        bob = self.new_client()
        await self.register("bob", bob)
        await self.login(bob, username="bob")
        response = await bob.post(LLM_EVALUATORS + "/preview", json=preview_request)
        self.assertEqual(response.status_code, 404, response.text)

    async def test_config_revisions_only_advance_on_changes_and_list_latest_per_group(self):
        await self.redis.delete(RUNNER_SESSION_PREFIX + self.runner_id)
        first = await self.save_config(name="  订单回归  ")
        self.assertEqual((first["version"], first["name"], first["dataset_version_id"]), (1, "订单回归", None))
        group = f"/api/v1/experiment-configs/{first['config_group_id']}"
        unchanged = await self.client.post(group + "/versions", json={"base_version": 1, "config": self.config_payload()})
        self.assertEqual((unchanged.status_code, unchanged.json()), (200, first))
        async with self.database.transaction() as db:
            dataset = Dataset(name="另一数据集", user_id=self.owner_id)
            db.add(dataset)
            await db.flush()
            new_dataset_id = dataset.id
        revised = await self.client.post(group + "/versions", json={
            "base_version": 1, "config": self.config_payload(dataset_id=new_dataset_id),
        })
        self.assertEqual(revised.status_code, 201, revised.text)
        second = revised.json()
        self.assertEqual(second["version"], 2)
        self.assertEqual((await self.client.get(group)).json(), second)
        self.assertEqual((await self.client.get(group + "/versions")).json()["items"], [second, first])
        self.assertEqual((await self.client.get("/api/v1/experiment-configs",
                                                params={"dataset_id": self.dataset_id})).json()["items"], [])
        self.assertEqual((await self.client.get("/api/v1/experiment-configs")).json()["items"], [second])
        stale = await self.client.post(group + "/versions", json={"base_version": 1, "config": self.config_payload()})
        self.assert_error(stale, 409, "experiment_config_version_conflict")
        other = self.new_client()
        await self.register("bob", other)
        await self.login(other, username="bob")
        for suffix in ("", "/versions", "/runs"):
            self.assert_error(await other.get(group + suffix), 404, "experiment_config_not_found")

    async def test_start_runs_from_a_historical_config_with_exact_sample_revisions(self):
        first = await self.save_config(repetitions=2, evaluators=[self.evaluator_payload()])
        group = f"/api/v1/experiment-configs/{first['config_group_id']}"
        next_config = await self.client.post(group + "/versions", json={"base_version": 1, "config": self.config_payload(
            repetitions=3, agent_target_id="another-agent",
        )})
        self.assertEqual(next_config.status_code, 201, next_config.text)
        path = f"/api/v1/runners/{self.runner_id}/experiment-configs/{first['id']}/runs"
        notified = AsyncMock()
        with (patch.object(self.app.state.scheduler, "has_ready_runner", return_value=True) as ready,
              patch.object(self.app.state.experiments, "on_created", notified)):
            partial = await self.client.post(path, json={"dataset_version_id": self.v2, "example_ids": [self.example_ids[0]]})
            full = await self.client.post(path, json={"dataset_version_id": self.v1})
        self.assertEqual(partial.status_code, 201, partial.text)
        self.assertEqual(full.status_code, 201, full.text)
        ready.assert_called_with(self.runner_id, self.owner_id)
        result = partial.json()
        self.assertEqual(partial.headers["location"], f"/api/v1/experiments/{result['experiment_id']}")
        self.assertEqual((result["experiment_config_id"], result["config_version"]), (first["id"], 1))
        self.assertEqual(result["config_group_id"], first["config_group_id"])
        self.assertEqual(result["execution_config"]["agent_target_id"], "order-agent")
        self.assertEqual(result["evaluators"], first["evaluators"])
        self.assertEqual(result["progress"]["job_count"], 2)
        self.assertEqual(full.json()["progress"]["job_count"], 6)
        rows = (await self.client.get(partial.headers["location"] + "/jobs")).json()["items"]
        self.assertEqual({row["example_id"] for row in rows}, {self.example_ids[0]})
        detail = await self.client.get(partial.headers["location"] + "/jobs/" + rows[0]["job_id"])
        self.assertEqual(detail.json()["input"], {"version": self.v2})
        notified.assert_any_await(self.runner_id, result["experiment_id"])
        listing = await self.client.get(group + "/runs", params={"version": 1, "pagesize": 1})
        self.assertEqual(listing.json()["total"], 2)
        self.assertEqual(listing.json()["items"][0]["experiment_id"], full.json()["experiment_id"])
        self.assertEqual((await self.client.get(group + "/runs", params={"version": 2})).json()["total"], 0)

    async def test_code_evaluator_bindings_are_owned_and_archive_only_blocks_new_configs(self):
        root = "/api/v1/evaluators/code"

        async def publish(client, name):
            created = await client.post(root, json={"name": name})
            self.assertEqual(created.status_code, 201, created.text)
            path = f"{root}/{created.json()['id']}"
            draft = await client.patch(path + "/draft", json={"source_code": "def evaluate(context): return {'score': 1}"})
            self.assertEqual(draft.status_code, 200, draft.text)
            version = await client.post(path + "/versions")
            self.assertEqual(version.status_code, 201, version.text)
            return created.json()["id"], path, version.json()["id"]

        evaluator_id, path, version_id = await publish(self.client, "我的代码评分器")
        other = self.new_client()
        await self.register("bob", other)
        await self.login(other, username="bob")
        _, _, other_version = await publish(other, "他人的评分器")
        configs = "/api/v1/experiment-configs"
        code = {"kind": "CODE", "name": "订单得分", "code_evaluator_version_id": version_id}
        for denied_id in (other_version, 2_147_483_647):
            self.assert_error(await self.client.post(configs, json=self.config_payload(
                evaluators=[{**code, "code_evaluator_version_id": denied_id}],
            )), 404, "code_evaluator_version_not_found")
        metrics = [self.evaluator_payload(), code]
        config = await self.save_config(evaluators=metrics)
        self.assertEqual(config["evaluators"][1], {
            **code, "description": None, "code_evaluator_id": evaluator_id,
            "code_evaluator_name": "我的代码评分器", "code_evaluator_version_number": 1,
        })
        self.assertEqual((await self.client.post(path + "/archive")).status_code, 200)
        self.assert_error(await self.client.post(configs, json=self.config_payload(evaluators=metrics)),
                          409, "code_evaluator_archived")
        group = f"{configs}/{config['config_group_id']}"
        self.assert_error(await self.client.post(group + "/versions", json={
            "base_version": 1, "config": self.config_payload(description="草稿", evaluators=metrics),
        }), 409, "code_evaluator_archived")
        replacement = await self.client.post(group + "/versions", json={
            "base_version": 1, "config": self.config_payload(evaluators=[metrics[0]]),
        })
        self.assertEqual(replacement.status_code, 201, replacement.text)
        run_path = f"/api/v1/runners/{self.runner_id}/experiment-configs/{config['id']}/runs"
        with patch.object(self.app.state.scheduler, "has_ready_runner", return_value=True):
            run = await self.client.post(run_path, json={"dataset_version_id": self.v1})
        self.assertEqual(run.status_code, 201, run.text)
        self.assertEqual(run.json()["evaluators"], config["evaluators"])

    async def test_invalid_sample_scope_and_runner_leave_no_run(self):
        config = await self.save_config(dataset_version_id=self.v2)
        path = f"/api/v1/runners/{self.runner_id}/experiment-configs/{config['id']}/runs"
        with patch.object(self.app.state.scheduler, "has_ready_runner", return_value=True):
            for selection in ([], None, [self.example_ids[0]] * 2):
                response = await self.client.post(path, json={"dataset_version_id": self.v2, "example_ids": selection})
                self.assert_error(response, 422, "invalid_request")
            self.assert_error(await self.client.post(path, json={"dataset_version_id": self.v2,
                              "example_ids": self.example_ids}), 422, "invalid_experiment_examples")
            self.assert_error(await self.client.post(path, json={"dataset_version_id": self.v1}),
                              422, "dataset_version_mismatch")
            wrong_runner = f"/api/v1/runners/different/experiment-configs/{config['id']}/runs"
            self.assert_error(await self.client.post(wrong_runner, json={"dataset_version_id": self.v2}),
                              422, "runner_id_mismatch")
        self.assert_error(await self.client.post(path, json={"dataset_version_id": self.v2}), 503, "runner_not_ready_here")
        await self.redis.delete(RUNNER_SESSION_PREFIX + self.runner_id)
        self.assert_error(await self.client.post(path, json={"dataset_version_id": self.v2}), 409, "runner_offline")
        async with self.database.transaction() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Experiment)), 0)
            self.assertEqual(await db.scalar(select(func.count()).select_from(ExperimentConfig)), 1)

    async def test_evaluator_catalog_and_dataset_binding_list(self):
        catalog_path = "/api/v1/evaluators/builtin"
        self.assert_error(await self.new_client().get(catalog_path), 401, "not_authenticated")
        catalog = await self.client.get(catalog_path)
        self.assertEqual(catalog.status_code, 200, catalog.text)
        self.assertEqual(catalog.headers["cache-control"], "no-store")
        rules = {rule["key"]: rule for rule in catalog.json()}
        self.assertTrue({"json_schema", "json_subset", "numeric_match"} <= rules.keys())
        for key in ("list_f1", "retrieval_recall_at_k"):
            self.assertEqual(rules[key]["output_configs"], [{
                "name": key, "type": "CONTINUOUS", "optimization_direction": "MAXIMIZE",
                "lower_bound": 0.0, "upper_bound": 1.0,
            }])
        self.assertEqual(set(rules["exact_match"]["input_schema"]["required"]), {"actual", "expected"})
        self.assertEqual(rules["exact_match"]["output_configs"][0]["name"], "exact_match")
        first = await self.create_evaluator()
        second = await self.create_evaluator(name="  answer_match  ")
        self.assertEqual(second["name"], "answer_match")
        self.assertEqual(first["output_configs"][0]["name"], "category_match")
        page = await self.client.get(self.evaluator_path, params={"page": 2, "pagesize": 1})
        self.assertEqual(page.status_code, 200, page.text)
        self.assertEqual(page.json(), {"items": [second], "page": 2, "pagesize": 1, "total": 2})
        async with self.database.transaction() as db:
            rule, = (await db.scalars(select(BuiltinEvaluator))).all()
            self.assertEqual(rule.key, "exact_match")
            self.assertEqual(set((await db.scalars(select(DatasetEvaluators.evaluator_id))).all()), {rule.id})

    async def test_dataset_evaluator_access_and_validation(self):
        self.assert_error(await self.new_client().get(self.evaluator_path), 401, "not_authenticated")
        csrf = self.client.headers.pop("X-CSRF-Token")
        self.assert_error(await self.client.post(self.evaluator_path, json=self.evaluator_payload()), 403, "csrf_invalid")
        self.client.headers["X-CSRF-Token"] = csrf
        other = self.new_client()
        await self.register("bob", other)
        await self.login(other, username="bob")
        self.assert_error(await other.get(self.evaluator_path), 404, "dataset_not_found")
        self.assert_error(await other.post(self.evaluator_path, json=self.evaluator_payload()), 404, "dataset_not_found")
        self.assert_error(await self.client.post(self.evaluator_path, json=self.evaluator_payload(evaluator_key="missing")),
                          404, "builtin_evaluator_not_found")
        invalid_mappings = (
            {"path_mapping": {"actual": "$.output", "expected": "$.reference[*]"}},
            {"path_mapping": {"actual": "$.other", "expected": "$.reference"}},
            {"path_mapping": {"actual": "$.output"}},
            {"path_mapping": {"actual": "$.output", "expected": "$.reference"}, "literal_mapping": {"actual": "dup"}},
            {"literal_mapping": {"actual": "a", "expected": "a", "case_sensitive": "false"}},
            {"literal_mapping": {"actual": "a", "expected": "a", "typo": False}},
        )
        for mapping in invalid_mappings:
            with self.subTest(mapping=mapping):
                response = await self.client.post(self.evaluator_path, json=self.evaluator_payload(input_mapping=mapping))
                self.assert_error(response, 422, "invalid_input_mapping")
        await self.create_evaluator()
        self.assert_error(await self.client.post(self.evaluator_path, json=self.evaluator_payload()),
                          409, "dataset_evaluator_name_conflict")

    async def test_experiment_snapshots_order_and_scope_and_survives_configuration_changes(self):
        first = await self.create_evaluator()
        second = await self.create_evaluator(name="answer_match")
        async with self.database.transaction() as db:
            other = Dataset(name="另一个数据集", user_id=self.owner_id)
            db.add(other)
            await db.flush()
            other_path = f"/api/v1/datasets/{other.id}/evaluators"
        foreign = await self.create_evaluator(other_path)
        ids = [second["dataset_evaluator_id"], first["dataset_evaluator_id"]]
        self.assert_error(await self.client.post(self.path, json=self.payload(dataset_evaluator_ids=[ids[0], ids[0]])),
                          422, "invalid_request")
        self.assert_error(await self.client.post(self.path, json=self.payload(dataset_evaluator_ids=[foreign["dataset_evaluator_id"]])),
                          404, "dataset_evaluator_not_found")
        async with self.database.transaction() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Experiment)), 0)
        created = await self.create_experiment(dataset_evaluator_ids=ids)
        expected = [{key: value for key, value in row.items() if key != "dataset_id"} for row in (second, first)]
        self.assertEqual(created.json()["evaluators"], expected)
        async with self.database.transaction() as db:
            await db.execute(update(DatasetEvaluators).where(DatasetEvaluators.id == ids[0]).values(name="renamed"))
            await db.execute(delete(DatasetEvaluators).where(DatasetEvaluators.id == ids[1]))
        detail = await self.client.get(created.headers["location"])
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["evaluators"], expected)

    async def test_inline_evaluators_are_frozen_and_score_independent_fields(self):
        mappings = [
            self.evaluator_payload(name="answer", input_mapping={
                "path_mapping": {"actual": "$.output.answer", "expected": "$.reference.answer"},
            }),
            self.evaluator_payload(name="category", input_mapping={
                "path_mapping": {"actual": "$.output.category", "expected": "$.reference.category"},
                "literal_mapping": {"case_sensitive": False},
            }),
            self.evaluator_payload(name="schema", evaluator_key="json_schema", input_mapping={
                "path_mapping": {"actual": "$.output"},
                "literal_mapping": {"schema_definition": {
                    "type": "object", "properties": {"answer": {"enum": ["Paris"]}},
                }},
            }),
            self.evaluator_payload(name="subset", evaluator_key="json_subset", input_mapping={
                "path_mapping": {"actual": "$.output"},
                "literal_mapping": {"expected": {"category": "geography"}},
            }),
            self.evaluator_payload(name="amount", evaluator_key="numeric_match", input_mapping={
                "path_mapping": {"actual": "$.output.amount", "expected": "$.reference.amount"},
                "literal_mapping": {"tolerance": 0.01},
            }),
            self.evaluator_payload(name="f1", evaluator_key="list_f1", input_mapping={
                "path_mapping": {"actual": "$.output.topics", "expected": "$.reference.topics"},
            }),
            self.evaluator_payload(name="recall", evaluator_key="retrieval_recall_at_k", input_mapping={
                "path_mapping": {"actual": "$.output.retrieved_ids", "expected": "$.reference.relevant_ids"},
                "literal_mapping": {"k": 3},
            }),
        ]
        async with self.database.transaction() as db:
            revision = await db.get(DatasetExampleRevision, self.updated_revision)
            revision.output = {"answer": "Paris", "category": "Geography", "amount": 100,
                               "topics": ["travel", "museum"], "relevant_ids": ["p2", "p7"]}
        created = (await self.create_experiment(evaluators=mappings)).json()
        experiment_id = created["experiment_id"]
        self.assertEqual([row["name"] for row in created["evaluators"]],
                         ["answer", "category", "schema", "subset", "amount", "f1", "recall"])
        self.assertTrue(all(row["dataset_evaluator_id"] is None for row in created["evaluators"]))
        self.assertEqual(created["evaluators"][1]["output_configs"][0]["name"], "category")

        async with self.database.transaction() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(DatasetEvaluators)), 0)
            experiment = await db.get(Experiment, experiment_id)
            experiment.status = "running"
            job = await db.scalar(select(Job).where(Job.experiment_id == experiment_id,
                                                    Job.dataset_example_id == self.example_ids[0]))
            job.status = "succeeded"
            job.output = {"task_output": {"answer": "London", "category": "geography", "amount": 100.01,
                                         "topics": ["travel", "food"], "retrieved_ids": ["p2", "p2", "p9", "p7"]}}
            job_pk = job.id
            await db.flush()
            items = await missing_evaluation_items(db, Job.id == job_pk)

        service = EvaluationService(self.database)
        for _, item in items:
            await service.run(item)
        async with self.database.transaction() as db:
            scores = (await db.execute(select(JobEvaluation.name, JobEvaluation.score, JobEvaluation.error)
                                       .where(JobEvaluation.experiment_run_id == job_pk)
                                       .order_by(JobEvaluation.name))).all()
        self.assertEqual(scores, [
            ("amount", 1.0, None), ("answer", 0.0, None), ("category", 1.0, None),
            ("f1", 0.5, None), ("recall", 0.5, None), ("schema", 0.0, None), ("subset", 1.0, None),
        ])

    async def test_invalid_inline_evaluators_do_not_create_experiments(self):
        first = self.evaluator_payload()
        for changes, status, code in (
            ({"evaluators": [first, self.evaluator_payload(name=" category_match ")]}, 422, "invalid_request"),
            ({"evaluators": [first], "dataset_evaluator_ids": [1]}, 422, "invalid_request"),
            ({"evaluators": [self.evaluator_payload(evaluator_key="missing")]}, 404, "builtin_evaluator_not_found"),
            ({"evaluators": [self.evaluator_payload(input_mapping={"path_mapping": {"actual": "$.output"}})]},
             422, "invalid_input_mapping"),
            ({"evaluators": [self.evaluator_payload(evaluator_key="retrieval_recall_at_k", input_mapping={
                "path_mapping": {"actual": "$.output.retrieved_ids", "expected": "$.reference.relevant_ids"},
                "literal_mapping": {"k": 0},
            })]}, 422, "invalid_input_mapping"),
        ):
            with self.subTest(changes=changes):
                response = await self.client.post(self.path, json=self.payload(**changes))
                self.assert_error(response, status, code)
        async with self.database.transaction() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Experiment)), 0)

    async def test_binding_insert_failure_rolls_back_new_builtin_catalog_row(self):
        engine = self.database.engine.sync_engine

        def fail_binding_insert(_conn, _cursor, statement, params, _context, _many):
            if statement.lstrip().upper().startswith("INSERT INTO DATASET_EVALUATORS"):
                raise OperationalError(statement, params, RuntimeError("private failure details"))

        event.listen(engine, "before_cursor_execute", fail_binding_insert)
        try:
            response = await self.client.post(self.evaluator_path, json=self.evaluator_payload())
        finally:
            event.remove(engine, "before_cursor_execute", fail_binding_insert)
        self.assert_error(response, 503, "service_unavailable")
        async with self.database.transaction() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(BuiltinEvaluator)), 0)
        await self.create_evaluator()

    async def test_create_locks_version_and_revisions_and_queues_repetitions_without_dispatch(self):
        older = (await self.create_experiment(dataset_version_id=self.v1)).json()
        async with self.database.transaction() as db:
            foreign = Dataset(name="其他数据集", user_id=self.owner_id)
            db.add(foreign)
            await db.flush()
            foreign_version = await self.version(db, foreign.id)
            # 现有 ORM 的两个独立外键允许这种不一致的历史记录；快照不能选它。
            await self.revise(db, self.example_ids[2], foreign_version, "PATCH")
            newest = await self.version(db, self.dataset_id)
        created = await self.create_experiment(repetitions=2, metadata={"tags": ["回归", None]})
        detail = created.json()
        self.assertEqual(detail["dataset_version_id"], newest)
        self.assertEqual(detail["name"], "订单回归")
        self.assertEqual(detail["execution_config"], {
            "runner_id": self.runner_id, "agent_target_id": "order-agent", "timeout_seconds": 60, "stream_output": False,
        })
        self.assertEqual(detail["metadata"], {"tags": ["回归", None]})
        self.assertEqual(detail["evaluators"], [])
        self.assertEqual(detail["status"], "pending")
        self.assertEqual(detail["progress"], {"example_count": 2, "job_count": 4, "queued": 4,
                                             "assigned": 0, "running": 0, "succeeded": 0,
                                             "failed": 0, "cancelled": 0, "unknown": 0,
                                             "evaluations": {"expected": 0, "completed": 0, "errors": 0}})
        self.assertTrue(detail["created_at"].endswith("Z"))
        async with self.database.transaction() as db:
            links = ExperimentDatasetExample
            snapshot = {example_id: revision_id for example_id, revision_id in (await db.execute(
                select(links.dataset_example_id, links.dataset_example_revision_id)
                .where(links.experiment_id == detail["experiment_id"]))).all()}
            self.assertEqual(snapshot, {self.example_ids[0]: self.updated_revision,
                                        self.example_ids[2]: self.original_revisions[2]})
            original = {example_id: revision_id for example_id, revision_id in (await db.execute(
                select(links.dataset_example_id, links.dataset_example_revision_id)
                .where(links.experiment_id == older["experiment_id"]))).all()}
            self.assertEqual(original, dict(zip(self.example_ids, self.original_revisions)))
            jobs = (await db.scalars(select(Job).where(Job.experiment_id == detail["experiment_id"]))).all()
            self.assertEqual({(row.dataset_example_id, row.repetition_number) for row in jobs},
                             {(example_id, number) for example_id in snapshot for number in (1, 2)})
            self.assertEqual(len({row.job_id for row in jobs}), 4)
            self.assertTrue(all(row.status == "queued" and row.output is None for row in jobs))
            self.assertEqual(await db.scalar(select(func.count()).select_from(RunnerAttempt)), 0)
            future = await self.version(db, self.dataset_id)
            await self.revise(db, self.example_ids[0], future, "DELETE")
        response = await self.client.get(created.headers["location"])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), detail)

    async def test_stream_output_is_persisted_and_legacy_experiments_read_as_false(self):
        await self.connect_runner(["http_json", "http_sse"])
        config = self.payload()["execution_config"]
        created = await self.create_experiment(execution_config={**config, "stream_output": True})
        experiment_id = created.json()["experiment_id"]
        path = created.headers["location"]
        self.assertIs(created.json()["execution_config"]["stream_output"], True)
        self.assertIs((await self.client.get(path)).json()["execution_config"]["stream_output"], True)
        async with self.database.transaction() as db:
            row = await db.get(Experiment, experiment_id)
            self.assertIs(row.execution_config["stream_output"], True)
            row.execution_config = {key: value for key, value in row.execution_config.items() if key != "stream_output"}
        self.assertIs((await self.client.get(path)).json()["execution_config"]["stream_output"], False)
        async with self.database.transaction() as db:
            self.assertNotIn("stream_output", (await db.get(Experiment, experiment_id)).execution_config)

    async def test_submit_requires_online_runner_and_streaming_capability(self):
        config = self.payload()["execution_config"]
        streaming = self.payload(execution_config={**config, "stream_output": True})
        self.assert_error(await self.client.post(self.path, json=streaming), 409, "runner_streaming_unsupported")
        # 残留的无租期键不等于在线，和 WSS 会话有效性规则一致。
        await self.redis.persist(RUNNER_SESSION_PREFIX + self.runner_id)
        self.assert_error(await self.client.post(self.path, json=self.payload()), 409, "runner_offline")
        await self.connections.invalidate(self.runner_id)
        for payload in (self.payload(), streaming):
            self.assert_error(await self.client.post(self.path, json=payload), 409, "runner_offline")
        self.assertEqual((await self.client.get(self.path)).json()["total"], 0)

    async def test_stream_output_rejects_non_boolean_values(self):
        config = self.payload()["execution_config"]
        for value in ("true", 1, 0, None):
            with self.subTest(value=value):
                response = await self.client.post(self.path, json=self.payload(
                    execution_config={**config, "stream_output": value},
                ))
                self.assert_error(response, 422, "invalid_request")
        self.assertEqual((await self.client.get(self.path)).json()["total"], 0)

    async def test_list_orders_and_pages_across_versions_and_aggregates_job_states(self):
        self.assertEqual((await self.client.get(self.path)).json(), {"items": [], "page": 1, "pagesize": 20, "total": 0})
        first = (await self.create_experiment(dataset_version_id=self.v1)).json()
        second = (await self.create_experiment()).json()
        async with self.database.transaction() as db:
            await db.execute(update(Experiment).values(created_at=datetime(2026, 11, 8, tzinfo=timezone.utc)))
            rows = (await db.scalars(select(Job).where(Job.experiment_id == second["experiment_id"])
                                    .order_by(Job.id))).all()
            rows[0].status, rows[0].output = "succeeded", {"task_output": None}
            rows[1].status = "unknown"
            experiment = await db.get(Experiment, second["experiment_id"])
            experiment.execution_config = {**experiment.execution_config, "url": "private-url", "headers": {"token": "secret"}}
        p1 = (await self.client.get(self.path, params={"page": 1, "pagesize": 1})).json()
        p2 = (await self.client.get(self.path, params={"page": 2, "pagesize": 1})).json()
        empty = (await self.client.get(self.path, params={"page": 3, "pagesize": 1})).json()
        self.assertEqual([p1["items"][0]["experiment_id"], p2["items"][0]["experiment_id"]],
                         [second["experiment_id"], first["experiment_id"]])
        self.assertEqual(empty, {"items": [], "page": 3, "pagesize": 1, "total": 2})
        item = p1["items"][0]
        self.assertEqual((item["progress"]["example_count"], item["progress"]["job_count"]), (2, 2))
        self.assertEqual((item["progress"]["queued"], item["progress"]["succeeded"], item["progress"]["unknown"]), (0, 1, 1))
        self.assertEqual(item["status"], "pending")
        self.assertTrue({"description", "metadata", "execution_config", "runs", "attempts"}.isdisjoint(item))
        detail = (await self.client.get(f"/api/v1/experiments/{second['experiment_id']}")).json()
        self.assertEqual(detail["execution_config"], second["execution_config"])
        self.assertEqual(detail["progress"], {
            **item["progress"], "evaluations": {"expected": 0, "completed": 0, "errors": 0},
        })

    async def test_global_run_list_filters_across_groups_and_datasets(self):
        path = "/api/v1/experiment-runs"
        config = await self.save_config()
        group_id = config["config_group_id"]
        saved = await self.client.post(f"/api/v1/experiment-configs/{group_id}/versions", json={
            "base_version": 1, "config": self.config_payload(name="订单回归 v2"),
        })
        self.assertEqual(saved.status_code, 201, saved.text)

        async def start(config_id):
            response = await self.client.post(f"/api/v1/runners/{self.runner_id}/experiment-configs/{config_id}/runs",
                                              json={"dataset_version_id": self.v2})
            self.assertEqual(response.status_code, 201, response.text)
            return response.json()["experiment_id"]

        with patch.object(self.app.state.scheduler, "has_ready_runner", return_value=True):
            first_id = await start(config["id"])
            second_id = await start(saved.json()["id"])
        cancelled = await self.client.post(f"/api/v1/experiments/{second_id}/cancel")
        self.assertEqual(cancelled.status_code, 200, cancelled.text)

        imported = await self.client.post("/api/v1/datasets/import", data={"name": "另一个数据集", "format": "jsonl"},
                                          files={"file": ("sample.jsonl", '{"input":{"value":"example"}}\n')})
        self.assertEqual(imported.status_code, 201, imported.text)
        other_dataset_id = imported.json()["dataset_id"]
        third = await self.client.post(f"/api/v1/datasets/{other_dataset_id}/experiments", json=self.payload())
        self.assertEqual(third.status_code, 201, third.text)
        third_id = third.json()["experiment_id"]
        async with self.database.transaction() as db:
            await db.execute(update(Experiment).values(created_at=datetime(2026, 11, 19, tzinfo=timezone.utc)))

        response = await self.client.get(path, params={"pagesize": 2})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.json()["total"], 3)
        self.assertEqual([item["experiment_id"] for item in response.json()["items"]], [third_id, second_id])
        self.assertEqual(response.json()["items"][0]["dataset_id"], other_dataset_id)
        page_two = (await self.client.get(path, params={"page": 2, "pagesize": 2})).json()
        self.assertEqual([item["experiment_id"] for item in page_two["items"]], [first_id])

        for params, expected in (
            ({"group_id": group_id}, [second_id, first_id]),
            ({"version": 1}, [third_id, first_id]),
            ({"status": "cancelled"}, [second_id]),
            ({"group_id": group_id, "version": 2, "status": "cancelled"}, [second_id]),
            ({"group_id": group_id, "version": 2, "status": "pending"}, []),
            ({"dataset_id": self.dataset_id, "status": "cancelled"}, [second_id]),
            ({"dataset_id": other_dataset_id, "status": "cancelled"}, []),
            ({"dataset_id": other_dataset_id}, [third_id]),
        ):
            with self.subTest(params=params):
                result = await self.client.get(path, params=params)
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(result.json()["total"], len(expected))
                self.assertEqual([item["experiment_id"] for item in result.json()["items"]], expected)
        summary = response.json()["items"][1]
        self.assertEqual((summary["config_version"], summary["progress"]["cancelled"]), (2, 2))

        self.assert_error(await self.new_client().get(path), 401, "not_authenticated")
        other = self.new_client()
        await self.register("bob", other)
        await self.login(other, username="bob")
        self.assertEqual((await other.get(path)).json(), {"items": [], "page": 1, "pagesize": 20, "total": 0})
        self.assertEqual((await other.get(path, params={"dataset_id": self.dataset_id})).json()["total"], 0)
        self.assert_error(await other.get(path, params={"group_id": group_id}), 404, "experiment_config_not_found")
        for params in ({"group_id": "invalid"}, {"version": 0}, {"status": "succeeded"},
                       {"page": 0}, {"pagesize": 101}, {"dataset_id": 0}):
            self.assert_error(await self.client.get(path, params=params), 422, "invalid_request")

    async def test_run_comparison_pairs_repetitions_and_excludes_ineligible_scores(self):
        async with self.database.transaction() as db:
            new_example = DatasetExample(dataset_id=self.dataset_id)
            db.add(new_example)
            await db.flush()
            await self.revise(db, new_example.id, self.v2, "CREATE")
        match = self.evaluator_payload(name="match")
        distance = self.evaluator_payload(name="distance", evaluator_key="levenshtein_distance")
        recall = self.evaluator_payload(name="recall", evaluator_key="retrieval_recall_at_k", input_mapping={
            "path_mapping": {"actual": "$.output.retrieved_ids", "expected": "$.reference.relevant_ids"},
            "literal_mapping": {"k": 3},
        })
        baseline = (await self.create_experiment(dataset_version_id=self.v1, repetitions=4, evaluators=[
            match, distance, self.evaluator_payload(name="changed"), self.evaluator_payload(name="removed"), recall,
        ])).json()["experiment_id"]
        candidate = (await self.create_experiment(dataset_version_id=self.v2, repetitions=5, evaluators=[
            match, distance, self.evaluator_payload(name="changed", input_mapping={
                **match["input_mapping"], "literal_mapping": {"case_sensitive": True},
            }), self.evaluator_payload(name="added"), recall,
        ])).json()["experiment_id"]
        async with self.database.transaction() as db:
            await db.execute(update(Experiment).where(Experiment.id.in_((baseline, candidate))).values(status="completed"))
            jobs = await db.scalars(select(Job).where(Job.experiment_id.in_((baseline, candidate))))
            for job in jobs:
                on_candidate = job.experiment_id == candidate
                common = job.dataset_example_id == self.example_ids[2]
                repeat = job.repetition_number
                job.status = "succeeded"
                job.output = {"task_output": {}}
                job.duration_ms = 10 * repeat + (5 if on_candidate else 0)
                if on_candidate and common and repeat == 4:
                    job.status = "failed"
                    job.error = {"code": "exec_failed", "message": "failed"}
                    continue
                if on_candidate and common and repeat == 3:
                    job.duration_ms = None
                else:
                    match_error = "评分失败" if on_candidate and common and repeat == 2 else None
                    db.add(JobEvaluation(experiment_run_id=job.id, name="match", annotator_kind="CODE",
                                         score=None if match_error else int(on_candidate), error=match_error,
                                         start_time=job.created_at, end_time=job.created_at))
                if common and repeat <= 3:
                    db.add(JobEvaluation(experiment_run_id=job.id, name="distance", annotator_kind="CODE",
                                         score=(1, 2, 2)[repeat - 1] if on_candidate else (4, 1, 2)[repeat - 1],
                                         start_time=job.created_at, end_time=job.created_at))
                if common and repeat == 1:
                    db.add(JobEvaluation(experiment_run_id=job.id, name="recall", annotator_kind="CODE",
                                         score=1.0 if on_candidate else 0.5,
                                         start_time=job.created_at, end_time=job.created_at))

        await self.redis.delete(RUNNER_SESSION_PREFIX + self.runner_id)
        path = "/api/v1/experiment-runs"
        options = await self.client.get(path, params={"dataset_id": self.dataset_id, "status": "completed"})
        self.assertEqual({item["experiment_id"] for item in options.json()["items"]}, {baseline, candidate})
        path += "/compare/summary"
        response = await self.client.get(path, params={"baseline_run_id": baseline, "candidate_run_id": candidate})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        result = response.json()
        self.assertEqual(result["baseline"]["dataset_version_id"], self.v1)
        self.assertEqual(result["candidate"]["dataset_version_id"], self.v2)
        self.assertEqual(result["candidate"]["progress"]["failed"], 1)
        self.assertEqual(result["examples"], dict(
            matched=1, revision_changed=1, revision_unknown=0, baseline_only=1, candidate_only=1,
        ))
        self.assertEqual(result["executions"], dict(
            matched=4, revision_changed=4, revision_unknown=0, baseline_only=4, candidate_only=7,
        ))
        self.assertEqual(result["succeeded_pairs"], 3)
        self.assertEqual(result["duration_ms"], dict(baseline_value=15, candidate_value=20, delta=5, valid_pairs=2))
        by_key = {entry["metric_key"]: entry for entry in result["metrics"]}
        self.assertEqual(by_key["match"], dict(
            metric_key="match", reason=None, value_kind="pass_rate", optimization_direction="MAXIMIZE",
            baseline_value=0, candidate_value=1, delta=1, valid_pairs=1, missing_pairs=1, error_pairs=1,
            improved_pairs=1, regressed_pairs=0, unchanged_pairs=0,
        ))
        distance_summary = by_key["distance"]
        self.assertEqual(distance_summary["optimization_direction"], "MINIMIZE")
        self.assertAlmostEqual(distance_summary["delta"], -2 / 3)
        self.assertEqual((distance_summary["improved_pairs"], distance_summary["regressed_pairs"],
                          distance_summary["unchanged_pairs"]), (1, 1, 1))
        self.assertEqual(by_key["recall"], dict(
            metric_key="recall", reason=None, value_kind="mean_score", optimization_direction="MAXIMIZE",
            baseline_value=0.5, candidate_value=1.0, delta=0.5, valid_pairs=1, missing_pairs=2, error_pairs=0,
            improved_pairs=1, regressed_pairs=0, unchanged_pairs=0,
        ))
        self.assertEqual({key: by_key[key]["reason"] for key in ("changed", "removed", "added")}, {
            "changed": "different_configuration", "removed": "candidate_missing", "added": "baseline_missing",
        })
        swapped = await self.client.get(path, params={"baseline_run_id": candidate, "candidate_run_id": baseline})
        self.assertEqual(swapped.json()["duration_ms"]["delta"], -5)
        self.assertEqual(swapped.json()["metrics"][0]["regressed_pairs"], 1)

        samples_path = "/api/v1/experiment-runs/compare/samples"
        params = {"baseline_run_id": baseline, "candidate_run_id": candidate}
        listed = await self.client.get(samples_path, params={**params, "pagesize": 100})
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(listed.headers["cache-control"], "no-store")
        unfiltered = listed.json()
        self.assertEqual(unfiltered["total"], sum(result["executions"].values()))
        self.assertIsNone(unfiltered["items"][0]["baseline"]["evaluation"])
        for metric, change, count, repeats in (
            ("match", "improved", by_key["match"]["improved_pairs"], [1]),
            ("match", "evaluation_error", by_key["match"]["error_pairs"], [2]),
            ("match", "missing_score", by_key["match"]["missing_pairs"], [3]),
            ("match", "execution_error", 1, [4]),
            ("distance", "regressed", distance_summary["regressed_pairs"], [2]),
            ("distance", "unchanged", distance_summary["unchanged_pairs"], [3]),
            ("changed", "incomparable", 3, [1, 2, 3]),
        ):
            with self.subTest(metric=metric, change=change):
                response = await self.client.get(samples_path, params={**params, "metric_key": metric, "change": change})
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertEqual(body["total"], count)
                self.assertEqual([(item["example_id"], item["repetition_number"], item["change"]) for item in body["items"]],
                                 [(self.example_ids[2], repeat, change) for repeat in repeats])
                if change == "improved":
                    item = body["items"][0]
                    self.assertEqual(item["delta"], 1)
                    self.assertEqual(item["baseline"]["evaluation"], {"status": "scored", "score": 0, "label": None})
                    self.assertIn("version", item["baseline"]["input_preview"])
                if change == "evaluation_error":
                    self.assertEqual(body["items"][0]["candidate"]["evaluation"]["status"], "error")
                    self.assertIsNone(body["items"][0]["delta"])
                if change == "missing_score":
                    self.assertEqual(body["items"][0]["candidate"]["evaluation"]["status"], "missing")
        params = {**params, "change": "revision_changed", "pagesize": 1}
        for page, repeat in ((2, 2), (5, None)):
            response = await self.client.get(samples_path, params={**params, "page": page})
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertEqual(body["total"], 4)
            self.assertEqual([item["repetition_number"] for item in body["items"]], [] if repeat is None else [repeat])
        self.assert_error(await self.client.get(samples_path, params={**params, "change": "regressed"}),
                          422, "comparison_metric_required")
        self.assert_error(await self.client.get(samples_path, params={**params, "metric_key": "absent"}),
                          422, "comparison_metric_not_found")

    async def test_comparison_sample_detail_returns_frozen_snapshots_and_both_traces(self):
        metric = self.evaluator_payload()
        baseline = (await self.create_experiment(dataset_version_id=self.v1, repetitions=1, evaluators=[metric])).json()
        candidate = (await self.create_experiment(dataset_version_id=self.v2, repetitions=2, evaluators=[metric])).json()
        baseline_id, candidate_id = baseline["experiment_id"], candidate["experiment_id"]
        traces = {}
        async with self.database.transaction() as db:
            await db.execute(update(Experiment).values(status="completed"))
            for job in await db.scalars(select(Job)):
                job.status = "succeeded"
                job.trace_id = f"{job.id:032x}"
                job.output = {"task_output": {"run_id": job.experiment_id, "repeat": job.repetition_number}}
                traces[job.experiment_id, job.dataset_example_id, job.repetition_number] = job.trace_id
                db.add(JobEvaluation(experiment_run_id=job.id, name=metric["name"], annotator_kind="CODE",
                                     score=1, explanation="理由", start_time=job.created_at, end_time=job.created_at))
        await self.redis.delete(RUNNER_SESSION_PREFIX + self.runner_id)

        path = "/api/v1/experiment-runs/compare/samples"
        params = {"baseline_run_id": baseline_id, "candidate_run_id": candidate_id, "repetition_number": 1}
        common, revised, removed = self.example_ids[2], self.example_ids[0], self.example_ids[1]
        response = await self.client.get(f"{path}/{common}", params=params)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        result = response.json()
        self.assertEqual(result["alignment"], "matched")
        self.assertEqual(result["shared_sample"], {
            "revision_id": self.original_revisions[2], "input": {"version": self.v1}, "reference": {}, "metadata": {},
        })
        for side, run_id in (("baseline", baseline_id), ("candidate", candidate_id)):
            execution = result[side]
            self.assertIsNone(execution["sample"])
            self.assertEqual(execution["trace_id"], traces[run_id, common, 1])
            self.assertEqual(execution["output"], {"run_id": run_id, "repeat": 1})
            self.assertEqual(execution["evaluations"][0]["explanation"], "理由")

        result = (await self.client.get(f"{path}/{revised}", params=params)).json()
        self.assertEqual(result["alignment"], "revision_changed")
        self.assertIsNone(result["shared_sample"])
        self.assertEqual(result["baseline"]["sample"]["input"], {"version": self.v1})
        self.assertEqual(result["candidate"]["sample"]["revision_id"], self.updated_revision)
        self.assertEqual(result["candidate"]["sample"]["input"], {"version": self.v2})

        result = (await self.client.get(f"{path}/{removed}", params=params)).json()
        self.assertEqual(result["alignment"], "baseline_only")
        self.assertIsNone(result["candidate"])
        self.assertEqual(result["baseline"]["trace_id"], traces[baseline_id, removed, 1])
        self.assertEqual(result["baseline"]["sample"]["input"], {"version": self.v1})
        result = (await self.client.get(f"{path}/{common}", params={**params, "repetition_number": 2})).json()
        self.assertEqual(result["alignment"], "candidate_only")
        self.assertIsNone(result["baseline"])
        self.assertEqual(result["candidate"]["trace_id"], traces[candidate_id, common, 2])

        self.assert_error(await self.client.get(f"{path}/{common}", params={**params, "repetition_number": 3}),
                          404, "comparison_sample_not_found")
        self.assert_error(await self.client.get(f"{path}/{common}", params={**params, "repetition_number": 0}),
                          422, "invalid_request")
        other = self.new_client()
        await self.register("bob", other)
        await self.login(other, username="bob")
        for route in (path, f"{path}/{common}"):
            self.assert_error(await other.get(route, params=params), 404, "experiment_not_found")

    async def test_run_comparison_validates_runs_and_returns_empty_intersection(self):
        path = "/api/v1/experiment-runs/compare/summary"
        config = await self.save_config(evaluators=[self.evaluator_payload()])
        start_path = f"/api/v1/runners/{self.runner_id}/experiment-configs/{config['id']}/runs"

        async def start(example_id):
            result = await self.client.post(start_path, json={"dataset_version_id": self.v1, "example_ids": [example_id]})
            self.assertEqual(result.status_code, 201, result.text)
            return result.json()["experiment_id"]

        with patch.object(self.app.state.scheduler, "has_ready_runner", return_value=True):
            baseline, candidate = [await start(example_id) for example_id in self.example_ids[:2]]
        params = {"baseline_run_id": baseline, "candidate_run_id": candidate}
        self.assert_error(await self.client.get(path, params=params), 409, "comparison_run_not_completed")
        self.assert_error(await self.client.get(path, params={**params, "candidate_run_id": baseline}),
                          422, "same_experiment_runs")
        self.assert_error(await self.client.get(path, params={**params, "candidate_run_id": 2147483647}),
                          404, "experiment_not_found")
        self.assert_error(await self.new_client().get(path, params=params), 401, "not_authenticated")
        other = self.new_client()
        await self.register("bob", other)
        await self.login(other, username="bob")
        self.assert_error(await other.get(path, params=params), 404, "experiment_not_found")

        imported = await self.client.post("/api/v1/datasets/import", data={"name": "独立数据集", "format": "jsonl"},
                                          files={"file": ("sample.jsonl", '{"input":{"value":"example"}}\n')})
        other_dataset = imported.json()["dataset_id"]
        third = await self.client.post(f"/api/v1/datasets/{other_dataset}/experiments", json=self.payload())
        self.assertEqual(third.status_code, 201, third.text)
        async with self.database.transaction() as db:
            await db.execute(update(Experiment).values(status="completed"))
            await db.execute(update(Job).values(status="succeeded", output={}))
        self.assert_error(await self.client.get(path, params={**params, "candidate_run_id": third.json()["experiment_id"]}),
                          422, "comparison_dataset_mismatch")
        response = await self.client.get(path, params=params)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["executions"]["matched"], 0)
        self.assertEqual(result["metrics"][0]["missing_pairs"], 0)
        self.assertIsNone(result["metrics"][0]["delta"])

    async def test_detail_and_cancel_report_saved_evaluations_against_frozen_config(self):
        names = ("first", "second", "missing")
        ids = [(await self.create_evaluator(name=name))["dataset_evaluator_id"] for name in names]
        created = (await self.create_experiment(dataset_evaluator_ids=ids)).json()
        self.assertEqual(created["progress"]["evaluations"], {"expected": 0, "completed": 0, "errors": 0})
        experiment_id = created["experiment_id"]
        now = datetime.now(timezone.utc)
        async with self.database.transaction() as db:
            job = await db.scalar(select(Job).where(Job.experiment_id == experiment_id).order_by(Job.id).limit(1))
            job.status, job.output = "succeeded", {"task_output": {}}
            for name, error in ((names[0], None), (names[1], "scoring failed"), ("not_configured", None)):
                db.add(JobEvaluation(experiment_run_id=job.id, name=name, annotator_kind="CODE", error=error,
                                     start_time=now, end_time=now))
        path = f"/api/v1/experiments/{experiment_id}"
        detail = (await self.client.get(path)).json()["progress"]
        self.assertEqual((detail["job_count"], detail["succeeded"], detail["queued"]), (2, 1, 1))
        self.assertEqual(detail["evaluations"], {"expected": 3, "completed": 2, "errors": 1})
        self.assertNotIn("evaluations", (await self.client.get(self.path)).json()["items"][0]["progress"])
        cancelled = (await self.client.post(path + "/cancel")).json()
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["progress"]["evaluations"], detail["evaluations"])

    async def test_job_list_filters_paginates_and_counts_only_configured_scores(self):
        names = ("first", "second", "missing")
        ids = [(await self.create_evaluator(name=name))["dataset_evaluator_id"] for name in names]
        experiment_id = (await self.create_experiment(repetitions=2, dataset_evaluator_ids=ids)).json()["experiment_id"]
        now = datetime.now(timezone.utc)
        async with self.database.transaction() as db:
            jobs = (await db.scalars(select(Job).where(Job.experiment_id == experiment_id).order_by(Job.id))).all()
            first, second = jobs[0], jobs[2]
            first_id, second_id = first.job_id, second.job_id
            for job in (first, second):
                job.status, job.output = "succeeded", {"task_output": ["ok"]}
            first.duration_ms, first.http_status = 123.5, 200
            for job, name, error in ((first, "first", None), (first, "second", "failed"),
                                     (first, "not_configured", "ignored"), (second, "second", None)):
                db.add(JobEvaluation(experiment_run_id=job.id, name=name, annotator_kind="CODE",
                                     error=error, start_time=now, end_time=now))
        self.client.headers.pop("X-CSRF-Token")
        path = f"/api/v1/experiments/{experiment_id}/jobs"
        response = await self.client.get(path, params={"status": "succeeded", "pagesize": 1})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.json(), {"items": [{
            "job_id": first_id, "example_id": self.example_ids[0], "repetition_number": 1, "status": "succeeded",
            "duration_ms": 123.5, "http_status": 200,
            "evaluation_progress": {"expected": 3, "completed": 2, "errors": 1},
        }], "page": 1, "pagesize": 1, "total": 2})
        second_page = (await self.client.get(path, params={"status": "succeeded", "pagesize": 1, "page": 2})).json()
        self.assertEqual(second_page["items"][0]["job_id"], second_id)
        self.assertEqual(second_page["items"][0]["evaluation_progress"], {"expected": 3, "completed": 1, "errors": 0})
        empty = (await self.client.get(path, params={"status": "succeeded", "pagesize": 1, "page": 3})).json()
        self.assertEqual(empty, {"items": [], "page": 3, "pagesize": 1, "total": 2})
        unfiltered = (await self.client.get(path)).json()
        self.assertEqual((unfiltered["total"], unfiltered["pagesize"]), (4, 20))
        self.assertEqual(unfiltered["items"][1]["evaluation_progress"], {"expected": 0, "completed": 0, "errors": 0})

    async def test_job_detail_returns_frozen_input_raw_output_and_saved_scores(self):
        names = ("z_rule", "a_rule")
        ids = [(await self.create_evaluator(name=name))["dataset_evaluator_id"] for name in names]
        async with self.database.transaction() as db:
            revision = await db.get(DatasetExampleRevision, self.original_revisions[0])
            revision.output, revision.metadata_ = {"expected": "yes"}, {"tag": "frozen"}
        experiment_id = (await self.create_experiment(dataset_version_id=self.v1, dataset_evaluator_ids=ids)
                         ).json()["experiment_id"]
        now = datetime(2026, 11, 12, 8, tzinfo=timezone.utc)
        async with self.database.transaction() as db:
            success, failure, queued = (await db.scalars(select(Job).where(Job.experiment_id == experiment_id)
                                                         .order_by(Job.id))).all()
            success.status, success.output = "succeeded", {"task_output": [1, {"text": "yes"}, None]}
            success.trace_id = "a1" * 16
            success.start_time = success.end_time = now
            failure.status, failure.output = "failed", {"task_output": None}
            failure.error = {"code": "timeout", "message": "timed out"}
            for name, score, error in (("a_rule", None, "评分失败"), ("z_rule", 0.0, None)):
                db.add(JobEvaluation(experiment_run_id=success.id, name=name, annotator_kind="CODE", score=score,
                                     error=error, start_time=now, end_time=now))
        path = f"/api/v1/experiments/{experiment_id}/jobs"
        response = await self.client.get(f"{path}/{success.job_id}")
        self.assertEqual(response.status_code, 200, response.text)
        detail = response.json()
        self.assertEqual((detail["input"], detail["reference"], detail["metadata"]),
                         ({"version": self.v1}, {"expected": "yes"}, {"tag": "frozen"}))
        self.assertEqual(detail["output"], [1, {"text": "yes"}, None])
        self.assertEqual(detail["trace_id"], "a1" * 16)
        self.assertEqual(detail["started_at"], "2026-11-12T08:00:00Z")
        self.assertEqual(detail["ended_at"], detail["started_at"])
        self.assertIsNone(detail["error"])
        self.assertEqual(detail["evaluations"], [
            {"name": "z_rule", "score": 0.0, "label": None, "explanation": None, "error": None},
            {"name": "a_rule", "score": None, "label": None, "explanation": None, "error": "评分失败"},
        ])
        self.assertEqual(detail["evaluation_progress"], {"expected": 2, "completed": 2, "errors": 1})
        failed = (await self.client.get(f"{path}/{failure.job_id}")).json()
        self.assertEqual((failed["status"], failed["output"], failed["error"], failed["evaluations"]),
                         ("failed", None, failure.error, []))
        pending = (await self.client.get(f"{path}/{queued.job_id}")).json()
        self.assertIsNone(pending["trace_id"])
        self.assertEqual((pending["status"], pending["output"], pending["started_at"], pending["ended_at"]),
                         ("queued", None, None, None))

    async def test_job_queries_require_ownership_and_validate_params(self):
        first = (await self.create_experiment()).json()["experiment_id"]
        second = (await self.create_experiment()).json()["experiment_id"]
        path = f"/api/v1/experiments/{first}/jobs"
        job_id = (await self.client.get(path)).json()["items"][0]["job_id"]
        for url in (path, f"{path}/{job_id}"):
            self.assert_error(await self.new_client().get(url), 401, "not_authenticated")
        other = self.new_client()
        await self.register("bob", other)
        await self.login(other, username="bob")
        for url in (path, f"{path}/{job_id}"):
            self.assert_error(await other.get(url), 404, "experiment_not_found")
        self.assert_error(await self.client.get(f"/api/v1/experiments/{second}/jobs/{job_id}"), 404, "job_not_found")
        self.assert_error(await self.client.get(f"{path}/missing"), 404, "job_not_found")
        self.assert_error(await self.client.get(path, params={"status": "completed"}), 422, "invalid_request")
        self.assert_error(await self.client.get(path, params={"pagesize": 101}), 422, "invalid_request")
        self.assert_error(await self.client.get(f"{path}/" + "x" * 129), 422, "invalid_request")

    async def test_unauthenticated_requests_and_create_csrf_origin(self):
        anonymous = self.new_client()
        for response in (await anonymous.post(self.path, json=self.payload()),
                         await anonymous.get(self.path), await anonymous.get("/api/v1/experiments/1"),
                         await anonymous.post("/api/v1/experiments/1/cancel")):
            self.assert_error(response, 401, "not_authenticated")
        self.assert_error(await self.client.post(self.path, json=self.payload(), headers={"X-CSRF-Token": "bad"}),
                          403, "csrf_invalid")
        self.assert_error(await self.client.post(self.path, json=self.payload(), headers={"Origin": "https://other.example"}),
                          403, "origin_forbidden")
        self.assert_error(await self.client.post("/api/v1/experiments/1/cancel", headers={"X-CSRF-Token": "bad"}),
                          403, "csrf_invalid")

    async def test_dataset_experiment_version_and_runner_ownership(self):
        detail = await self.create_experiment()
        bob = self.new_client()
        await self.register("bob", bob)
        await self.login(bob, username="bob")
        bob_runner = (await bob.post("/api/v1/runners", json={"name": "其他用户"})).json()["runner"]["runner_id"]
        self.assert_error(await bob.post(self.path, json=self.payload()), 404, "dataset_not_found")
        self.assert_error(await bob.get(self.path), 404, "dataset_not_found")
        self.assert_error(await bob.get(detail.headers["location"]), 404, "experiment_not_found")
        self.assert_error(await bob.post(detail.headers["location"] + "/cancel"), 404, "experiment_not_found")
        async with self.database.transaction() as db:
            other = Dataset(name="另一个数据集", user_id=self.owner_id)
            ownerless = Dataset(name="没有归属的数据集")
            db.add_all([other, ownerless])
            await db.flush()
            other_version = await self.version(db, other.id)
            ownerless_id = ownerless.id
        self.assert_error(await self.client.get(f"/api/v1/datasets/{ownerless_id}/experiments"), 404, "dataset_not_found")
        self.assert_error(await self.client.post(self.path, json=self.payload(dataset_version_id=other_version)),
                          404, "dataset_version_not_found")
        self.assert_error(await self.client.post(self.path, json=self.payload(execution_config={
            "runner_id": bob_runner, "agent_target_id": "order-agent",
        })), 404, "runner_not_found")
        async with self.database.transaction() as db:
            await db.execute(update(Runner).where(Runner.runner_id == self.runner_id).values(enabled=False))
        self.assert_error(await self.client.post(self.path, json=self.payload()), 409, "runner_disabled")
        self.assertEqual((await self.client.get(self.path)).json()["total"], 1)

    async def test_cancel_pending_experiment_settles_all_queued_jobs_idempotently(self):
        created = await self.create_experiment(repetitions=2)
        path = created.headers["location"] + "/cancel"
        response = await self.client.post(path)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual((result["status"], result["progress"]["cancelled"], result["progress"]["queued"]),
                         ("cancelled", 4, 0))
        self.assertEqual((await self.client.post(path)).json(), result)
        async with self.database.transaction() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(RunnerAttempt)), 0)

    async def test_job_events_authorization_queued_and_terminal_responses(self):
        created = await self.create_experiment()
        base = created.headers["location"]
        jobs = (await self.client.get(base + "/jobs")).json()["items"]
        path = f"{base}/jobs/{jobs[0]['job_id']}/events"
        self.assert_error(await self.new_client().get(path), 401, "not_authenticated")
        other = self.new_client()
        await self.register("bob", other)
        await self.login(other, username="bob")
        self.assert_error(await other.get(path), 404, "job_not_found")
        self.assertEqual((await self.client.get(path)).status_code, 204)
        self.assertEqual((await self.client.post(base + "/cancel")).status_code, 200)
        finished = await self.client.get(path)
        self.assertEqual(finished.status_code, 200)
        self.assertEqual(finished.text, 'event: done\ndata: {"status":"cancelled"}\n\n')

    async def test_routed_create_rejects_remote_session_without_another_ownership_lookup(self):
        path = f"/api/v1/runners/{self.runner_id}/datasets/{self.dataset_id}/experiments"
        await self.connections.register(self.runner_id, RegisteredConnection(
            session_id="remote", phase="ready", capabilities=["http_json"], cloud_route_id="cloud-b",
        ), 60)
        with patch.object(RunnerConnections, "read_current") as read_current:
            self.assert_error(await self.client.post(path, json=self.payload()), 503, "runner_not_ready_here")
            self.app.state.settings = replace(self.config, internal_route_token="proxy-test-token")
            self.assert_error(await self.client.post(self.path, json=self.payload()), 503, "runner_not_ready_here")
            mismatched = self.payload(execution_config={"runner_id": "different", "agent_target_id": "order-agent"})
            self.assert_error(await self.client.post(path, json=mismatched), 422, "runner_id_mismatch")
            read_current.assert_not_called()
        async with self.database.transaction() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Experiment)), 0)

    async def test_internal_runner_lookup_routes_create_and_events_only(self):
        created = await self.create_experiment()
        base = created.headers["location"]
        creation_path = f"/api/v1/runners/{self.runner_id}/datasets/{self.dataset_id}/experiments"
        internal = "/internal/runner-route"
        client = self.new_client()

        async def lookup(path, token="proxy-test-token"):
            return await client.get(internal, headers={"X-Original-Path": path, "X-EvalForge-Route-Token": token})

        self.assert_error(await lookup(creation_path), 403, "route_lookup_forbidden")
        self.app.state.settings = replace(self.config, internal_route_token="proxy-test-token")
        with patch.object(RunnerConnections, "read_current") as read_current:
            self.assert_error(await lookup(creation_path, "wrong"), 403, "route_lookup_forbidden")
            for path in [base, base + "/cancel", base + "/jobs", self.path]:
                self.assert_error(await lookup(path), 403, "route_path_unsupported")
            self.assert_error(await lookup("/api/v1/experiments/2147483647/jobs/job/events"), 403, "runner_route_missing")
            read_current.assert_not_called()
        self.assert_error(await lookup(creation_path), 403, "runner_not_ready")
        record = RegisteredConnection(session_id="on-a", phase="ready", capabilities=["http_json"])
        await self.connections.register(self.runner_id, record, 60)
        self.assert_error(await lookup(creation_path), 503, "runner_route_unavailable")
        await self.connections.register(self.runner_id, record.model_copy(update={"cloud_route_id": "cloud-a"}), 60)
        for path in [creation_path, base + "/jobs/job/events",
                     f"/api/v1/runners/{self.runner_id}/experiment-configs/42/runs",
                     f"/api/v1/runners/{self.runner_id}/assistant/stream"]:
            result = await lookup(path)
            self.assertEqual(result.status_code, 204, result.text)
            self.assertEqual(result.headers["X-EvalForge-Cloud-Route-Id"], "cloud-a")
        with patch.object(self.redis, "pipeline", side_effect=RedisConnectionError):
            self.assert_error(await lookup(creation_path), 503, "runner_session_unavailable")
        await self.redis.delete(RUNNER_SESSION_PREFIX + self.runner_id)
        self.assert_error(await lookup(creation_path), 403, "runner_offline")
        with patch.object(RunnerConnections, "read_current") as read_current:
            cancelled = await self.client.post(base + "/cancel")
            self.assertEqual((cancelled.status_code, cancelled.json()["status"]), (200, "cancelled"))
            read_current.assert_not_called()

    async def test_request_validation_rejects_reserved_fields_invalid_ids_and_nonfinite_numbers(self):
        for changes in ({"status": "running"}, {"user_id": self.owner_id}, {"dataset_id": self.dataset_id},
                        {"name": "  "}, {"dataset_version_id": None}, {"repetitions": True}, {"repetitions": 101},
                        {"metadata": []}, {"description": "\x00"}, {"execution_config": {
                            "runner_id": self.runner_id, "agent_target_id": "agent", "url": "http://localhost/",
                        }}, {"execution_config": {"runner_id": self.runner_id, "agent_target_id": "agent", "timeout_seconds": True}}):
            with self.subTest(changes=changes):
                self.assert_error(await self.client.post(self.path, json=self.payload(**changes)), 422, "invalid_request")
        response = await self.client.post(self.path, content='{"name":"bad","metadata":{"nested":[1e999]},'
                                          '"execution_config":{"runner_id":"x","agent_target_id":"y"}}',
                                          headers={"Content-Type": "application/json"})
        self.assert_error(response, 422, "invalid_request")
        for path in (self.path + "?page=0", self.path + "?pagesize=101", "/api/v1/experiments/2147483648"):
            self.assert_error(await self.client.get(path), 422, "invalid_request")

    async def test_empty_snapshot_and_job_limit_leave_no_records(self):
        with patch("evalforge.server.services.experiments.MAX_EXPERIMENT_JOBS", 3):
            self.assert_error(await self.client.post(self.path, json=self.payload(repetitions=2)),
                              422, "experiment_job_limit_exceeded")
        async with self.database.transaction() as db:
            empty = Dataset(name="无版本", user_id=self.owner_id)
            db.add(empty)
            await db.flush()
            empty_path = f"/api/v1/datasets/{empty.id}/experiments"
            deleted = await self.version(db, self.dataset_id)
            for example_id in (self.example_ids[0], self.example_ids[2]):
                await self.revise(db, example_id, deleted, "DELETE")
        self.assert_error(await self.client.post(empty_path, json=self.payload()), 404, "dataset_version_not_found")
        self.assert_error(await self.client.post(self.path, json=self.payload()), 422, "empty_experiment_dataset")
        self.assertEqual((await self.client.get(self.path)).json()["total"], 0)

    async def test_job_insert_failure_rolls_back_experiment_and_snapshot(self):
        engine = self.database.engine.sync_engine

        def fail_job_insert(_conn, _cursor, statement, params, _context, _many):
            if statement.lstrip().upper().startswith("INSERT INTO EXPERIMENT_RUNS"):
                raise OperationalError(statement, params, RuntimeError("private failure details"))

        event.listen(engine, "before_cursor_execute", fail_job_insert)
        try:
            response = await self.client.post(self.path, json=self.payload())
        finally:
            event.remove(engine, "before_cursor_execute", fail_job_insert)
        self.assert_error(response, 503, "service_unavailable")
        self.assertNotIn("private failure details", response.text)
        async with self.database.transaction() as db:
            for table in (Experiment, ExperimentDatasetExample, Job):
                self.assertEqual(await db.scalar(select(func.count()).select_from(table)), 0)
        await self.create_experiment()
