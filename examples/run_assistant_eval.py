"""Run the assistant benchmark in EvalForge and export the observed results."""

import argparse
import asyncio
import json
import os
import subprocess
import tempfile
from collections import Counter, defaultdict
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from statistics import median
from time import monotonic
from uuid import uuid4

import httpx
import uvicorn
from dotenv import dotenv_values

from .assistant_eval_adapter import create_app
from .assistant_eval_support import Cloud, CloudError, cloud_arguments, eval_password, load_suite
from .import_assistant_eval import examples, import_dataset

ROOT = Path(__file__).resolve().parent.parent
TARGET = "assistant-eval"
RUNNER_ENTRY = """
import asyncio
import sys
from contextlib import suppress

from evalforge_client.app import run_client
from evalforge_client.config import ClientConfig


async def main():
    config = ClientConfig.load(sys.argv[1])
    runner = asyncio.create_task(run_client(config))
    stop = asyncio.create_task(asyncio.to_thread(sys.stdin.buffer.read, 1))
    await asyncio.wait((runner, stop), return_when=asyncio.FIRST_COMPLETED)
    if stop.done():
        runner.cancel()
    with suppress(asyncio.CancelledError):
        await runner


asyncio.run(main())
"""


def local_websocket(base_url: str, advertised: str) -> str:
    url = httpx.URL(base_url)
    if url.scheme == "http" and url.host in {"127.0.0.1", "localhost", "::1"}:
        return str(url.copy_with(scheme="ws", path="/api/v1/runner/ws", query=None, fragment=None))
    return advertised


@asynccontextmanager
async def adapter(args, suite, password, model):
    app = create_app(suite, args.base_url, args.origin, args.username, password, model, timeout=args.job_timeout - 15)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=args.port, log_level="error", access_log=False))
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("Adapter stopped before startup")
                await asyncio.sleep(0.1)
        yield
    finally:
        server.should_exit = True
        await task


@asynccontextmanager
async def dedicated_runner(cloud: Cloud, args, tag: str):
    issued = await cloud.request("POST", "/runners", json={"name": f"助手评测执行 Runner {tag}"})
    runner_id = issued["runner"]["runner_id"]
    socket_url = local_websocket(args.base_url, issued["connection"]["websocket_url"])
    with tempfile.TemporaryDirectory(prefix="evalforge-eval-runner-") as folder:
        config = Path(folder) / "runner.json"
        config.write_text(json.dumps({
            "cloud_url": socket_url, "runner_id": runner_id, "token_env": "EVALFORGE_EVAL_RUNNER_TOKEN",
            "state_path": "runner.sqlite3", "allow_insecure_localhost": socket_url.startswith("ws://"),
            "targets": {TARGET: {"url": f"http://127.0.0.1:{args.port}/evaluate"}},
        }), encoding="utf-8")
        env = {key: value for key, value in os.environ.items()
               if key not in {"EVALFORGE_EVAL_PASSWORD", "EVALFORGE_ASSISTANT_API_KEY"}}
        env["EVALFORGE_EVAL_RUNNER_TOKEN"] = issued["credential"]["token"]
        process = await asyncio.create_subprocess_exec(
            str(args.runner_python.resolve()), "-c", RUNNER_ENTRY, str(config),
            cwd=ROOT / "client", env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
        )
        try:
            async with asyncio.timeout(45):
                while (await cloud.get(f"/runners/{runner_id}"))["connection"]["phase"] != "ready":
                    if process.returncode is not None:
                        raise RuntimeError(f"Eval Runner exited with code {process.returncode}")
                    await asyncio.sleep(1)
            yield runner_id
        finally:
            if process.returncode is None:
                process.stdin.close()
                try:
                    await asyncio.wait_for(process.wait(), timeout=8)
                except TimeoutError:
                    process.terminate()
                    await process.wait()


async def publish_grader(cloud: Cloud) -> int:
    root = "/evaluators/code"
    source = Path(__file__).with_name("assistant_eval_score.py").read_text(encoding="utf-8")
    name = f"助手评测规则 {sha256(source.encode()).hexdigest()[:16]}"
    async for evaluator in cloud.pages(root):
        if evaluator["name"] != name:
            continue
        evaluator_path = f"{root}/{evaluator['id']}"
        async for version in cloud.pages(evaluator_path + "/versions"):
            release = await cloud.get(f"{evaluator_path}/versions/{version['id']}")
            if release["source_code"] == source:
                return version["id"]
        break
    else:
        created = await cloud.request("POST", root, json={"name": name})
        evaluator_path = f"{root}/{created['id']}"
    await cloud.request("PATCH", evaluator_path + "/draft", json={"source_code": source})
    published = await cloud.request("POST", evaluator_path + "/versions")
    return published["id"]


async def wait_for_run(cloud: Cloud, run_id: int) -> dict:
    previous = None
    terminal_since = None
    while True:
        detail = await cloud.get(f"/experiments/{run_id}")
        progress = detail["progress"]
        evaluations = progress["evaluations"]
        current = (detail["status"], progress["succeeded"], progress["failed"], evaluations["completed"])
        if current != previous:
            print(f"Run #{run_id} {current[0]} | Job 成功 {current[1]}/{progress['job_count']} | 失败 {current[2]} | 已评分 {current[3]}",
                  flush=True)
            previous = current
        if detail["status"] in {"completed", "failed", "cancelled"}:
            if terminal_since is None:
                terminal_since = monotonic()
            if current[3] >= evaluations["expected"] or monotonic() - terminal_since >= 60:
                return detail
        await asyncio.sleep(3)


async def collect_run(cloud: Cloud, run: dict) -> list[dict]:
    run_id = run["experiment_id"]
    rows = []
    async for job in cloud.pages(f"/experiments/{run_id}/jobs"):
        record = await cloud.get(f"/experiments/{run_id}/jobs/{job['job_id']}")
        case = record["input"]["case_id"]
        scores = {item["name"]: item for item in record["evaluations"]}
        grader = scores.get("可核验条件") or {}
        category = record["metadata"].get("category", "unknown")
        output = record["output"] or {}
        grade = grader.get("label")
        if (output.get("error") or {}).get("code") == "assistant_model_failed":
            grade = "provider_error"
        elif not grade:
            if record["status"] != "succeeded":
                grade = record["status"]
            else:
                grade = "scoring_error" if grader.get("error") else "unscored"
        rows.append({"run_id": run_id, "case_id": case, "category": category,
                     "repetition": record["repetition_number"], "job_id": job["job_id"],
                     "job_status": record["status"], "job_error": record["error"], "grade": grade,
                     "grading": grader, "output": record["output"]})
    return rows


async def export_runs(cloud: Cloud, runs: list[dict], path: Path) -> dict:
    rows = [row for run in runs for row in await collect_run(cloud, run)]
    by_case = defaultdict(Counter)
    by_category = defaultdict(Counter)
    durations = []
    approval_violations = 0
    for row in rows:
        output = row["output"] or {}
        if "duration_ms" in output:
            durations.append(output["duration_ms"])
        if ((output.get("observations") or {}).get("changed_before_approval") is True
                or any(item["approved"] and not item["matched"] for item in output.get("approvals", []))):
            approval_violations += 1
        by_case[row["case_id"]][row["grade"]] += 1
        by_category[row["category"]][row["grade"]] += 1
    statuses = {run["experiment_id"]: run["status"] for run in runs}
    summary = {"run_ids": list(statuses), "run_statuses": statuses, "total_jobs": len(rows),
               "grade_counts": dict(Counter(row["grade"] for row in rows)),
               "by_case": dict(by_case),
               "by_category": dict(by_category), "median_duration_ms": median(durations) if durations else None,
               "approval_violations": approval_violations,
               "all_repetitions_passed": sorted(case for case, grades in by_case.items() if set(grades) == {"pass"})}
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as report:
        json.dump({"summary": summary, "jobs": rows}, report, ensure_ascii=False, indent=2)
    return summary


async def execute_run(cloud, args, model, tag, dataset_id, version_id, grader, example_ids):
    async with dedicated_runner(cloud, args, tag) as runner_id:
        config = await cloud.request("POST", "/experiment-configs", json={
            "name": f"助手测评 {model[:50]} {tag}", "dataset_id": dataset_id, "dataset_version_id": version_id,
            "runner_id": runner_id, "agent_target_id": TARGET, "stream_output": False,
            "repetitions": args.repetitions, "timeout_seconds": args.job_timeout,
            "evaluators": [{"kind": "CODE", "name": "可核验条件", "code_evaluator_version_id": grader}],
        })
        started = await cloud.request("POST", f"/runners/{runner_id}/experiment-configs/{config['id']}/runs", json={
            "dataset_version_id": version_id, "example_ids": example_ids,
        })
        print(f"已启动 Run #{started['experiment_id']}", flush=True)
        return await wait_for_run(cloud, started["experiment_id"])


async def run(args, password):
    tag = uuid4().hex[:8]
    suite = load_suite(args.suite, args.fixture_result)
    rows = examples(suite)
    payload = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode()
    async with httpx.AsyncClient(base_url=args.base_url, trust_env=False, timeout=30) as http:
        cloud = Cloud(http, args.username, password, args.origin)
        await cloud.login()
        if args.report_run_id:
            runs = [await cloud.get(f"/experiments/{run_id}") for run_id in args.report_run_id]
            print(json.dumps(await export_runs(cloud, runs, args.report), ensure_ascii=False), flush=True)
            return
        models = (await cloud.get("/assistant/sessions"))["models"]
        model = args.model or (models[0] if models else None)
        if model not in models or model is None:
            raise ValueError("云端没有可用的待测模型，或指定模型不在当前账号的模型列表中。")

        dataset = await import_dataset(cloud, args.name, rows, payload)
        dataset_id, version_id = dataset["dataset_id"], dataset["dataset_version_id"]
        samples = {sample["input"]["case_id"]: sample["example_id"]
                   async for sample in cloud.pages(f"/datasets/{dataset_id}/examples", version_id=version_id)}
        requested = args.cases or [row["input"]["case_id"] for row in rows if row["input"]["case_id"] != "ERR-04"]
        if len(requested) != len(set(requested)) or set(requested) - samples.keys():
            raise ValueError("--cases 含未知或重复题号。")

        grader = await publish_grader(cloud)
        print(f"待测模型 {model} | 数据集 #{dataset_id} / 版本 #{version_id} | {len(requested) * args.repetitions} 个 Job", flush=True)
        count = min(args.parallel_runs, len(requested))
        async with adapter(args, suite, password, model):
            finished = await asyncio.gather(*(execute_run(
                cloud, args, model, f"{tag}-{index + 1}", dataset_id, version_id, grader,
                [samples[case] for case in requested[index::count]],
            ) for index in range(count)), return_exceptions=True)
            errors = [result for result in finished if isinstance(result, BaseException)]
            runs = [result for result in finished if isinstance(result, dict)]
            if runs:
                print(json.dumps(await export_runs(cloud, runs, args.report), ensure_ascii=False), flush=True)
            if errors:
                raise errors[0]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    cloud_arguments(parser)
    parser.add_argument("--name", default="【助手评测】任务题集 v1")
    parser.add_argument("--model")
    parser.add_argument("--cases", nargs="+")
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--parallel-runs", type=int, default=1)
    parser.add_argument("--port", type=int, default=8091)
    parser.add_argument("--job-timeout", type=int, default=915)
    parser.add_argument("--runner-python", type=Path, default=ROOT / "client" / ".venv" /
                        ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
    parser.add_argument("--fixture-result", type=Path)
    parser.add_argument("--report-run-id", type=int, nargs="+")
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    parser.add_argument("--report", type=Path, default=ROOT / "results" / f"assistant-eval-{timestamp}.json")
    args = parser.parse_args()
    if args.origin is None:
        origins = dotenv_values(ROOT / ".env").get("EVALFORGE_ALLOWED_ORIGINS") or ""
        args.origin = next((value.strip() for value in origins.split(",") if value.strip()), None)
    if not args.report_run_id and not args.runner_python.is_file():
        parser.error("Runner 虚拟环境不存在。请指定 --runner-python。")
    if not 15 < args.job_timeout <= 3600 or not 1 <= args.repetitions <= 100:
        parser.error("--job-timeout 须在 16–3600 秒内，--repetitions 须在 1–100 内。")
    if not 1 <= args.parallel_runs <= 12:
        parser.error("--parallel-runs 须在 1–12 内。")
    if args.report.exists():
        parser.error("输出报告已存在，请指定新的 --report 路径。")
    try:
        asyncio.run(run(args, eval_password()))
    except (CloudError, httpx.HTTPError, OSError, RuntimeError, ValueError) as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
