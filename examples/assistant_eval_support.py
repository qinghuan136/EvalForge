"""Shared case loading and browser API access for the assistant benchmark."""

import argparse
import asyncio
import hashlib
import json
import os
from getpass import getpass
from pathlib import Path

import httpx
from dotenv import dotenv_values

SUITE_PATH = Path(__file__).with_name("assistant_eval_cases.json")


def load_suite(path: Path, fixture_result: Path | None = None) -> dict:
    suite = json.loads(path.read_text(encoding="utf-8-sig"))
    if fixture_result is not None:
        seeded = json.loads(fixture_result.read_text(encoding="utf-8-sig"))
        fixtures = suite["fixtures"]
        fixtures.update(customer_dataset=seeded["dataset_id"], regression_dataset=seeded["regression_dataset_id"],
                        runner_id=seeded["runner_id"])
        fixtures["runs"] = {**seeded["runs"], **{f"expanded_{key}": value for key, value in seeded["expanded_runs"].items()}}
    return suite


def case_version(case: dict) -> str:
    return hashlib.sha256(json.dumps(case, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class CloudError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(f"HTTP {status} ({code})")
        self.status = status
        self.code = code


async def check_response(response: httpx.Response) -> None:
    if response.is_success:
        return
    await response.aread()
    try:
        code = response.json()["error"]["code"]
        if not isinstance(code, str) or not code.replace("_", "").isalnum() or len(code) > 100:
            code = "cloud_error"
    except (ValueError, KeyError, TypeError):
        code = "cloud_error"
    raise CloudError(response.status_code, code)


class Cloud:
    def __init__(self, http: httpx.AsyncClient, username: str, password: str, origin: str | None):
        self.http = http
        self.username = username
        self.password = password
        self.lock = asyncio.Lock()
        self.logged_in = False
        url = http.base_url
        self.http.headers["Origin"] = origin or str(url.copy_with(path="/", query=None, fragment=None)).rstrip("/")

    async def login(self) -> None:
        async with self.lock:
            if self.logged_in:
                return
            csrf = await self.request("GET", "/auth/csrf")
            self.http.headers["X-CSRF-Token"] = csrf["csrf_token"]
            session = await self.request("POST", "/auth/login", json={"username": self.username, "password": self.password})
            self.http.headers["X-CSRF-Token"] = session["csrf_token"]
            self.logged_in = True

    async def request(self, method: str, path: str, **kwargs) -> dict:
        response = await self.http.request(method, f"/api/v1{path}", **kwargs)
        await check_response(response)
        return response.json()

    async def get(self, path: str, **params) -> dict:
        return await self.request("GET", path, params=params)

    async def pages(self, path: str, **params):
        page = 1
        while True:
            data = await self.get(path, page=page, pagesize=100, **params)
            for item in data["items"]:
                yield item
            if not data["items"] or page * data["pagesize"] >= data["total"]:
                return
            page += 1


def cloud_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--base-url", default=os.getenv("EVALFORGE_EVAL_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--origin", default=os.getenv("EVALFORGE_EVAL_ORIGIN"), help="Cloud's allowed browser Origin")
    parser.add_argument("--username", default=os.getenv("EVALFORGE_EVAL_USERNAME", "qinghuan"))
    parser.add_argument("--suite", default=SUITE_PATH, type=Path)


def eval_password() -> str:
    password = (os.getenv("EVALFORGE_EVAL_PASSWORD") or dotenv_values(".env").get("EVALFORGE_EVAL_PASSWORD")
                or getpass("EvalForge password: "))
    if not password:
        raise SystemExit("Set EVALFORGE_EVAL_PASSWORD or enter the account password.")
    return password
