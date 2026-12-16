"""Export or import the benchmark suite through the existing Dataset API."""

import argparse
import asyncio
import json
from pathlib import Path

import httpx

from .assistant_eval_support import Cloud, CloudError, case_version, cloud_arguments, eval_password, load_suite


def examples(suite: dict) -> list[dict]:
    return [{
        "input": {"suite_id": suite["suite_id"], "case_id": case["id"], "case_version": case_version(case),
                  "turns": case["turns"], **({"context": case["context"]} if "context" in case else {})},
        "output": {"oracle": case["oracle"], "checks": case["checks"]},
        "metadata": {"suite_id": suite["suite_id"], "case_id": case["id"], "category": case["category"]},
    } for case in suite["cases"]]


async def import_dataset(cloud: Cloud, name: str, rows: list[dict], payload: bytes) -> dict:
    await cloud.login()
    try:
        result = await cloud.request("POST", "/datasets/import", data={"name": name, "format": "jsonl"},
                                     files={"file": ("assistant-eval.jsonl", payload, "application/x-ndjson")})
        return {"status": "created", **result}
    except CloudError as exc:
        if exc.status != 409:
            raise
    async for dataset in cloud.pages("/datasets"):
        if dataset["name"] != name:
            continue
        dataset_id = dataset["dataset_id"]
        version_id = dataset["latest_version_id"]
        fields = ("input", "output", "metadata")
        existing = [{key: sample[key] for key in fields}
                    async for sample in cloud.pages(f"/datasets/{dataset_id}/examples", version_id=version_id)]
        if existing != rows:
            raise ValueError("Dataset name already exists with different contents. Choose a new --name.")
        return {"status": "already_present", "dataset_id": dataset_id, "dataset_version_id": version_id,
                "example_count": len(rows)}
    raise ValueError("Dataset name is already in use. Choose a new --name.")


async def upload(args, rows: list[dict], payload: bytes) -> None:
    password = eval_password()
    async with httpx.AsyncClient(base_url=args.base_url, trust_env=False, timeout=30) as http:
        cloud = Cloud(http, args.username, password, args.origin)
        print(json.dumps(await import_dataset(cloud, args.name, rows, payload), ensure_ascii=False))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    cloud_arguments(parser)
    parser.add_argument("--name", default="【助手评测】任务题集 v1")
    parser.add_argument("--output", type=Path, help="Write JSONL locally instead of uploading")
    args = parser.parse_args()
    rows = examples(load_suite(args.suite))
    payload = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode()
    try:
        if args.output:
            with args.output.open("xb") as output:
                output.write(payload)
            print(f"{len(rows)} examples written to {args.output}")
        else:
            asyncio.run(upload(args, rows, payload))
    except (CloudError, httpx.HTTPError, ValueError, FileExistsError) as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
