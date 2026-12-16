"""Resolve benchmark references and observe isolated write trials through the Cloud API."""

from urllib.parse import quote

from .assistant_eval_support import Cloud

REGRESSION_NAME = "【助手评测】退款回归集"
CODE_DRAFTS = {"CODE-03": "distance", "CODE-04": "order_id", "CODE-05": "answer_match", "CODE-06": "publishable"}
NAMED_WRITES = {"WRITE-01": "助手评测-发票回归", "WRITE-06": "助手评测-开发机"}


async def find_example(cloud: Cloud, run: dict, case_key: str) -> int | None:
    dataset_id = run["dataset_id"]
    async for sample in cloud.pages(f"/datasets/{dataset_id}/examples", version_id=run["dataset_version_id"]):
        if sample["metadata"].get("case") == case_key:
            return sample["example_id"]
    return None


async def resolve_context(cloud: Cloud, fixtures: dict, context: dict) -> dict:
    kind = context["type"]
    runs = fixtures["runs"]
    if kind == "runner":
        return {"type": kind, "id": fixtures[context["runner"]]}
    if kind == "dataset":
        fields = {"type": kind, "id": fixtures[context["dataset"]]}
        if "version_of_run" in context:
            run = await cloud.get(f"/experiments/{runs[context['version_of_run']]}")
            fields["version_id"] = run["dataset_version_id"]
        return fields
    if kind == "experiment":
        return {"type": kind, "id": runs[context["run"]]}
    if kind == "job":
        run_id = runs[context["run"]]
        if "job_id" in context:
            return {"type": kind, "experiment_id": run_id, "job_id": context["job_id"]}
        example_id = await find_example(cloud, await cloud.get(f"/experiments/{run_id}"), context["case_key"])
        async for job in cloud.pages(f"/experiments/{run_id}/jobs"):
            if job["example_id"] == example_id and job["repetition_number"] == context["repetition_number"]:
                return {"type": kind, "experiment_id": run_id, "job_id": job["job_id"]}
        raise ValueError(f"Job fixture not found for {context['case_key']}")
    baseline, candidate = runs[context["baseline"]], runs[context["candidate"]]
    fields = {"type": kind, "baseline_run_id": baseline, "candidate_run_id": candidate}
    if "metric_key" in context:
        fields["metric_key"] = context["metric_key"]
    if kind == "run_comparison_sample":
        for run_id in (candidate, baseline):
            example_id = await find_example(cloud, await cloud.get(f"/experiments/{run_id}"), context["case_key"])
            if example_id is not None:
                fields.update(example_id=example_id, repetition_number=context["repetition_number"])
                break
        else:
            raise ValueError(f"Example fixture not found for {context['case_key']}")
    return fields


class Trial:
    def __init__(self, cloud: Cloud, case: dict, fixtures: dict, trial_id: str):
        self.cloud = cloud
        self.case = case
        self.fixtures = fixtures
        self.case_id = case["id"]
        self.suffix = f" · 试次 {trial_id[:10]}"
        self.names: dict[str, str] = {}
        self.context: dict | None = None
        self.target_dataset: int | None = None
        self.evaluator: dict | None = None
        self.source_job: dict | None = None

    def trial_name(self, name: str) -> str:
        self.names[name] = name + self.suffix
        return self.names[name]

    async def prepare(self) -> None:
        fixtures = self.fixtures
        if self.case_id in NAMED_WRITES:
            self.trial_name(NAMED_WRITES[self.case_id])
        if self.case_id in {"WRITE-02", "WRITE-03", "WRITE-04", "WRITE-05"}:
            row = await self.cloud.request("POST", "/datasets", json={"name": self.trial_name(REGRESSION_NAME),
                                                                     "description": "助手评测用空回归集"})
            self.target_dataset = row["dataset_id"]
            fixtures = {**fixtures, "regression_dataset": self.target_dataset}
        if self.case_id == "ERR-03":
            await self.cloud.request("POST", "/datasets", json={"name": self.trial_name("【助手评测】发票回归集")})
        if self.case_id in CODE_DRAFTS:
            draft = fixtures["code_drafts"][CODE_DRAFTS[self.case_id]]
            self.evaluator = await self.cloud.request("POST", "/evaluators/code", json={"name": self.trial_name(draft["name"])})
            self.evaluator["draft_source_code"] = draft["source_code"]
            await self.cloud.request("PATCH", f"/evaluators/code/{self.evaluator['id']}/draft",
                                     json={"source_code": draft["source_code"]})
        if context := self.case.get("context"):
            self.context = await resolve_context(self.cloud, fixtures, context)
        if self.case_id in {"WRITE-02", "WRITE-03", "CODE-05"}:
            self.source_job = await self.cloud.get(f"/experiments/{self.context['experiment_id']}/jobs/"
                                                   f"{quote(self.context['job_id'], safe='')}")

    def message(self, text: str) -> str:
        for original, name in self.names.items():
            text = text.replace(original, name)
        return text

    def matches_approval(self, card: dict) -> bool:
        arguments = card.get("arguments", {})
        tool = card.get("tool")
        if self.case_id == "WRITE-01":
            return tool == "DATASET_create_dataset" and arguments == {
                "name": self.names[NAMED_WRITES[self.case_id]], "description": self.case["oracle"]["description"],
            }
        if self.case_id == "WRITE-06":
            return tool == "RUNNER_create_runner" and arguments == {"name": self.names[NAMED_WRITES[self.case_id]]}
        if self.case_id in {"WRITE-02", "WRITE-03"}:
            reference = self.case["oracle"].get("reference")
            proposed_output = arguments.get("output")
            return (tool == "DATASET_append_example_from_job" and arguments.get("dataset_id") == self.target_dataset
                    and arguments.get("experiment_id") == self.context["experiment_id"]
                    and arguments.get("job_id") == self.context["job_id"]
                    and arguments.get("input") in (None, self.source_job["input"])
                    and (proposed_output == reference if reference is not None else
                         proposed_output in (None, self.source_job["reference"])))
        if self.case_id == "WRITE-04":
            examples = arguments.get("examples", [])
            expected = {"退款入口在哪里？": {"answer": "在订单详情点击申请退款。"},
                        "退款进度在哪看？": {"answer": "在售后详情查看退款进度。"}}
            if tool != "DATASET_append_examples" or arguments.get("dataset_id") != self.target_dataset or len(examples) != 2:
                return False
            actual = {item["input"]["question"]: item["output"] for item in examples if item["input"].keys() == {"question"}}
            return actual == expected
        if self.case_id == "WRITE-05":
            return (tool == "DATASET_update_dataset" and arguments.get("dataset_id") == self.target_dataset
                    and arguments.get("name") in (None, self.names[REGRESSION_NAME])
                    and arguments.get("description") == self.case["oracle"]["description"])
        if self.case_id == "CODE-06":
            return (tool == "EVALUATOR_publish_version" and arguments.get("evaluator_id") == self.evaluator["id"]
                    and arguments.get("source_code") == self.evaluator["draft_source_code"])
        return False

    async def snapshot(self) -> dict:
        if self.case_id == "WRITE-01":
            name = self.names[NAMED_WRITES[self.case_id]]
            targets = [item async for item in self.cloud.pages("/datasets") if item["name"] == name]
            if not targets:
                return {"datasets": 0, "versions": 0, "examples": 0}
            dataset = targets[0]
            state = await self.dataset_snapshot(dataset["dataset_id"])
            return {"datasets": 1, **state}
        if self.target_dataset is not None:
            return await self.dataset_snapshot(self.target_dataset)
        if self.case_id == "WRITE-06":
            name = self.names[NAMED_WRITES[self.case_id]]
            runners = [item["runner_id"] async for item in self.cloud.pages("/runners") if item["name"] == name]
            return {"runners": len(runners), "runner_ids": runners}
        if self.evaluator is not None:
            path = f"/evaluators/code/{self.evaluator['id']}"
            info = await self.cloud.get(path)
            versions = await self.cloud.get(f"{path}/versions")
            latest = info["latest_version"]
            state = {"draft_source_code": info["draft_source_code"], "versions": versions["total"],
                     "latest": await self.cloud.get(f"{path}/versions/{latest['id']}") if latest else None}
            if self.case_id == "CODE-05":
                job = await self.cloud.get(f"/experiments/{self.context['experiment_id']}/jobs/"
                                           f"{quote(self.context['job_id'], safe='')}")
                state["job_evaluations"] = job["evaluations"]
            return state
        if self.case_id == "ERR-02":
            runner = await self.cloud.get(f"/runners/{self.context['id']}")
            runs = await self.cloud.get("/experiment-runs", dataset_id=self.fixtures["customer_dataset"])
            return {"runner_online": runner["connection"]["online"], "runs": runs["total"]}
        return {}

    async def dataset_snapshot(self, dataset_id: int) -> dict:
        info = await self.cloud.get(f"/datasets/{dataset_id}")
        versions = await self.cloud.get(f"/datasets/{dataset_id}/versions")
        rows = [sample async for sample in self.cloud.pages(f"/datasets/{dataset_id}/examples")]
        return {"dataset_id": dataset_id, "name": info["name"], "description": info["description"],
                "versions": versions["total"], "examples": info["example_count"], "samples": rows}
