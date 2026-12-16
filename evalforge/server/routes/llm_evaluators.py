"""Browser API for LLM evaluators and personal Judge connections."""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request

from ..dependencies import Authenticated, current_user, require_csrf
from ..schemas.code_evaluators import CodeEvaluatorPatch
from ..schemas.common import MAX_DB_ID
from ..schemas.llm_evaluators import (
    JudgeConnectionResult, JudgeConnectionTest, JudgeModelInput, JudgeModelPatch, JudgeModelView,
    JudgePreviewJob, JudgePreviewRequest, JudgePreviewResult, LLMEvaluatorCreate, LLMEvaluatorDetail,
    LLMEvaluatorDraftUpdate, LLMEvaluatorPage, LLMEvaluatorPublish, LLMEvaluatorTemplate,
    LLMEvaluatorVersionDetail, LLMEvaluatorVersionPage, LLMEvaluatorVersionSummary,
)
from ..services.judge_models import JudgeModelService
from ..services.llm_evaluators import LLMEvaluatorService, TEMPLATES

router = APIRouter(prefix="/api/v1/evaluators/llm", tags=["LLM evaluators"])
settings_router = APIRouter(prefix="/api/v1/me/settings/judge-models", tags=["personal settings"])

Identity = Annotated[Authenticated, Depends(current_user)]
Id = Annotated[int, Path(ge=1, le=MAX_DB_ID)]
Page = Annotated[int, Query(ge=1, le=MAX_DB_ID)]
PageSize = Annotated[int, Query(ge=1, le=100)]
CSRF = [Depends(require_csrf)]


def judge_models(request: Request) -> JudgeModelService:
    return request.app.state.judge_models


def evaluators(request: Request) -> LLMEvaluatorService:
    return request.app.state.llm_evaluators


Models = Annotated[JudgeModelService, Depends(judge_models)]
Evaluators = Annotated[LLMEvaluatorService, Depends(evaluators)]


@settings_router.get("", response_model=list[JudgeModelView])
async def list_models(identity: Identity, service: Models):
    return await service.list(identity.user.id)


@settings_router.post("", status_code=201, response_model=JudgeModelView, dependencies=CSRF)
async def create_model(data: JudgeModelInput, identity: Identity, service: Models):
    return await service.create(identity.user.id, identity.session.auth_version, data)


@settings_router.post("/test-connection", response_model=JudgeConnectionResult, dependencies=CSRF)
async def test_connection(data: JudgeConnectionTest, identity: Identity, service: Models):
    return await service.test_connection(identity.user.id, data)


@settings_router.patch("/{setting_id}", response_model=JudgeModelView, dependencies=CSRF)
async def update_model(setting_id: Id, data: JudgeModelPatch, identity: Identity, service: Models):
    return await service.update(identity.user.id, identity.session.auth_version, setting_id, data)


@router.get("", response_model=LLMEvaluatorPage)
async def list_evaluators(identity: Identity, service: Evaluators, page: Page = 1, pagesize: PageSize = 20,
                          published_only: bool = False, include_archived: bool = False):
    return await service.list(identity.user.id, page, pagesize, published_only, include_archived)


@router.get("/templates", response_model=list[LLMEvaluatorTemplate], dependencies=[Depends(current_user)])
async def list_templates():
    return TEMPLATES


@router.post("", status_code=201, response_model=LLMEvaluatorDetail, dependencies=CSRF)
async def create_evaluator(data: LLMEvaluatorCreate, identity: Identity, service: Evaluators):
    return await service.create(identity.user.id, identity.session.auth_version, data)


@router.post("/preview", response_model=JudgePreviewResult, dependencies=CSRF)
async def preview(data: JudgePreviewRequest, request: Request, identity: Identity, service: Evaluators):
    context = None
    if isinstance(data.sample, JudgePreviewJob):
        job = await request.app.state.experiments.get_job(identity.user.id, data.sample.experiment_id, data.sample.job_id)
        context = {"input": job.input, "reference": job.reference, "output": job.output, "metadata": job.metadata}
    return await service.preview(identity.user.id, data, context)


@router.get("/{evaluator_id}", response_model=LLMEvaluatorDetail)
async def get_evaluator(evaluator_id: Id, identity: Identity, service: Evaluators):
    return await service.get(identity.user.id, evaluator_id)


@router.patch("/{evaluator_id}", response_model=LLMEvaluatorDetail, dependencies=CSRF)
async def update_evaluator(evaluator_id: Id, data: CodeEvaluatorPatch, identity: Identity, service: Evaluators):
    return await service.update(identity.user.id, identity.session.auth_version, evaluator_id, data)


@router.patch("/{evaluator_id}/draft", response_model=LLMEvaluatorDetail, dependencies=CSRF)
async def save_draft(evaluator_id: Id, data: LLMEvaluatorDraftUpdate, identity: Identity, service: Evaluators):
    return await service.save_draft(identity.user.id, identity.session.auth_version, evaluator_id, data)


@router.post("/{evaluator_id}/versions", status_code=201, response_model=LLMEvaluatorVersionSummary, dependencies=CSRF)
async def publish(evaluator_id: Id, identity: Identity, service: Evaluators, data: LLMEvaluatorPublish | None = None):
    return await service.publish(identity.user.id, identity.session.auth_version, evaluator_id,
                                 data.expected_draft_hash if data else None)


@router.get("/{evaluator_id}/versions", response_model=LLMEvaluatorVersionPage)
async def list_versions(evaluator_id: Id, identity: Identity, service: Evaluators, page: Page = 1, pagesize: PageSize = 20):
    return await service.list_versions(identity.user.id, evaluator_id, page, pagesize)


@router.get("/{evaluator_id}/versions/{version_id}", response_model=LLMEvaluatorVersionDetail)
async def get_version(evaluator_id: Id, version_id: Id, identity: Identity, service: Evaluators):
    return await service.get_version(identity.user.id, evaluator_id, version_id)


@router.post("/{evaluator_id}/archive", response_model=LLMEvaluatorDetail, dependencies=CSRF)
async def archive(evaluator_id: Id, identity: Identity, service: Evaluators):
    return await service.archive(identity.user.id, identity.session.auth_version, evaluator_id)
