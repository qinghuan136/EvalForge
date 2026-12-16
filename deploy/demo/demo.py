"""Local-only ASGI entry point. The production image does not copy this module."""

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import HTTPException
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from evalforge.db import Base
from evalforge.db.models import Dataset, Experiment, ExperimentConfig, User
from evalforge.server.app import create_app
from evalforge.server.dataset_import import ExampleDraft
from evalforge.server.schemas.auth import RegisterRequest
from evalforge.server.schemas.datasets import DatasetImportOptions
from evalforge.server.schemas.experiments import ExperimentConfigSave, ExperimentRunCreate
from evalforge_client.app import run_client
from evalforge_client.config import ClientConfig
from sample_agent import CASES, install_agent

STATE = Path("/state")
DATASET = "演示 · 客服意图分类"
TARGETS = {"rules": "客服路由 · 关键词", "context": "客服路由 · 组合规则"}
logger = logging.getLogger("uvicorn.error")


async def prepare(state):
    async with state.database.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with state.database.transaction() as db:
        user = await db.scalar(select(User).where(User.username == "demo"))
    if user is None:
        user = await state.auth.register(RegisterRequest(
            username="demo", password="EvalForge-Demo-2026", display_name="演示用户"))
    owner = (user.id, user.auth_version)
    credentials = STATE / "runner.json"
    if not credentials.exists():
        issued = await state.runners.create(*owner, "Demo Runner")
        temp = credentials.with_suffix(".tmp")
        temp.write_text(json.dumps({"runner_id": issued.runner.runner_id, "token": issued.credential.token}))
        temp.chmod(0o600)
        temp.replace(credentials)
    config = ClientConfig(
        **json.loads(credentials.read_text()), state_path=STATE / "runner.sqlite",
        cloud_url="ws://127.0.0.1:8000/api/v1/runner/ws", allow_insecure_localhost=True,
        targets={key: {"url": f"http://127.0.0.1:8000/demo/agent/{key}"} for key in TARGETS},
    )
    return owner, config


async def seed_runs(state, owner, runner_id):
    # Resume incomplete initialization after a restart without duplicating runs.
    async with state.database.transaction() as db:
        dataset_id = await db.scalar(select(Dataset.id).where(
            Dataset.user_id == owner[0], Dataset.name == DATASET))
    if dataset_id is None:
        dataset = await state.datasets.import_dataset(
            *owner, DatasetImportOptions(name=DATASET, format="jsonl", description="对比两组离线客服分类规则"),
            [ExampleDraft({"question": question}, {"intent": intent}, {}) for question, intent in CASES])
        dataset_id = dataset.dataset_id
    dataset = await state.datasets.get(owner[0], dataset_id)
    ids = []
    for key, name in TARGETS.items():
        async with state.database.transaction() as db:
            config = await db.scalar(select(ExperimentConfig).where(
                ExperimentConfig.user_id == owner[0], ExperimentConfig.dataset_id == dataset_id,
                ExperimentConfig.runner_id == runner_id, ExperimentConfig.agent_target_id == key,
                ExperimentConfig.name == name).order_by(ExperimentConfig.id))
        if config is None:
            config = await state.experiment_configs.create(*owner, ExperimentConfigSave(
                name=name, dataset_id=dataset_id, dataset_version_id=dataset.latest_version_id,
                runner_id=runner_id, agent_target_id=key, stream_output=True,
                evaluators=[{"name": "意图匹配", "evaluator_key": "exact_match", "input_mapping": {
                    "path_mapping": {"actual": "$.output.intent", "expected": "$.reference.intent"}}}]))
        async with state.database.transaction() as db:
            run_id = await db.scalar(select(Experiment.id).where(
                Experiment.experiment_config_id == config.id).order_by(Experiment.id))
        if run_id is None:
            result = await state.experiments.start_run(
                *owner, config.id, ExperimentRunCreate(dataset_version_id=config.dataset_version_id))
            run_id = result.experiment_id
        ids.append(run_id)
    for run_id in ids:
        while (await state.experiments.get(owner[0], run_id)).status in {"pending", "running", "cancelling"}:
            await asyncio.sleep(.3)
    return ids


async def bootstrap(state, owner, runner_id):
    try:
        async with asyncio.timeout(120):
            while not state.scheduler.has_ready_runner(runner_id, owner[0]):
                await asyncio.sleep(.2)
            marker = STATE / "runs.json"
            if not marker.exists():
                ids = await seed_runs(state, owner, runner_id)
                tmp = marker.with_suffix(".tmp")
                tmp.write_text(json.dumps(ids))
                tmp.replace(marker)
            baseline, candidate = json.loads(marker.read_text())
            state.start_url = f"/compare?baseline={baseline}&candidate={candidate}"
            logger.info("Demo ready: %s", state.start_url)
    except Exception:
        logger.exception("Could not prepare demo runs")


def create_demo():
    password = Path("/keys/db").read_text().strip()
    os.environ["EVALFORGE_DATABASE_URL"] = f"postgresql+asyncpg://evalforge:{password}@postgres/evalforge_demo"
    app = create_app()
    original = app.router.lifespan_context
    state = app.state
    state.start_url = None
    install_agent(app)

    @asynccontextmanager
    async def lifespan(app):
        async with original(app):
            owner, config = await prepare(state)
            state.token = config.token
            state.runner_id = config.runner_id
            state.owner_id = owner[0]
            # The socket starts accepting after lifespan yields. Never wait for ready here.
            tasks = [asyncio.create_task(run_client(config)),
                     asyncio.create_task(bootstrap(state, owner, config.runner_id))]
            try:
                yield
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    app.router.lifespan_context = lifespan

    @app.get("/demo/ready")
    async def ready():
        if not state.start_url or not state.scheduler.has_ready_runner(state.runner_id, state.owner_id):
            raise HTTPException(503)
        return {"ready": True}

    @app.get("/demo/start")
    async def start():
        return RedirectResponse(state.start_url or "/experiment-runs")

    return app
