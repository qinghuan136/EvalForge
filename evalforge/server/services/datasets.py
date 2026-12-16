"""数据集写入、归属检查和版本快照查询。"""

from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from evalforge.db import Database
from evalforge.db.models import Dataset, DatasetExample, DatasetExampleRevision, DatasetVersion

from ..dataset_import import ExampleDraft
from ..errors import APIError
from ..schemas.datasets import (
    DatasetAppendResult, DatasetCreate, DatasetDetail, DatasetExampleFromJob, DatasetExamplePage, DatasetExampleResponse,
    DatasetExampleRevisionResult, DatasetExamplesAppend, DatasetExampleUpdate, DatasetImportOptions, DatasetImportResult,
    DatasetPage, DatasetSummary, DatasetUpdate, DatasetVersionPage, DatasetVersionSummary,
)
from ..schemas.experiments import JobDetail
from .auth import locked_user


async def require_owned_dataset(db: AsyncSession, owner_id: int, dataset_id: int, *, lock: bool = False) -> None:
    query = select(Dataset.id).where(Dataset.id == dataset_id, Dataset.user_id == owner_id)
    if lock:
        query = query.with_for_update(read=True)
    if await db.scalar(query) is None:
        raise APIError(404, "dataset_not_found", "数据集不存在")


def dataset_snapshot(dataset_id: int, version_id: int):
    revision = DatasetExampleRevision
    ranked = (
        select(revision.dataset_example_id, revision.id.label("revision_id"), revision.revision_kind,
               func.row_number().over(partition_by=revision.dataset_example_id,
                                      order_by=revision.dataset_version_id.desc()).label("rank"))
        .join(DatasetExample, DatasetExample.id == revision.dataset_example_id)
        .join(DatasetVersion, DatasetVersion.id == revision.dataset_version_id)
        .where(DatasetExample.dataset_id == dataset_id, DatasetVersion.dataset_id == dataset_id,
               revision.dataset_version_id <= version_id)
        .subquery()
    )
    # 先选最新修订再排除 DELETE，否则会复活已删除的样本。
    return (select(ranked.c.dataset_example_id, ranked.c.revision_id)
            .where(ranked.c.rank == 1, ranked.c.revision_kind != "DELETE"))


def _dataset_summary_query(owner_id: int):
    latest = (select(func.max(DatasetVersion.id)).where(DatasetVersion.dataset_id == Dataset.id)
              .scalar_subquery().label("latest_version_id"))
    return (select(Dataset.id, Dataset.name, Dataset.description, Dataset.created_at, Dataset.updated_at, latest)
            .where(Dataset.user_id == owner_id))


async def _dataset_detail(db: AsyncSession, owner_id: int, dataset_id: int) -> DatasetDetail:
    row = (await db.execute(_dataset_summary_query(owner_id)
        .add_columns(Dataset.metadata_.label("metadata")).where(Dataset.id == dataset_id))).mappings().one_or_none()
    if row is None:
        raise APIError(404, "dataset_not_found", "数据集不存在")
    count = 0
    if row["latest_version_id"] is not None:
        snapshot = dataset_snapshot(dataset_id, row["latest_version_id"]).subquery()
        count = await db.scalar(select(func.count()).select_from(snapshot))
    return DatasetDetail(**row, example_count=count)


async def _update_owned_dataset(db: AsyncSession, owner_id: int, dataset_id: int, **fields) -> None:
    # 在分配新版本之前锁定数据集，更新时间随同一事务提交。
    owned = await db.scalar(update(Dataset).where(Dataset.id == dataset_id, Dataset.user_id == owner_id)
                            .values(updated_at=func.now(), **fields).returning(Dataset.id))
    if owned is None:
        raise APIError(404, "dataset_not_found", "数据集不存在")


async def _new_version(db: AsyncSession, owner_id: int, dataset_id: int) -> int:
    version = DatasetVersion(dataset_id=dataset_id, user_id=owner_id)
    db.add(version)
    await db.flush()
    return version.id


async def _insert_version(db: AsyncSession, owner_id: int, dataset_id: int,
                          drafts: list[ExampleDraft]) -> DatasetAppendResult:
    version_id = await _new_version(db, owner_id, dataset_id)
    examples = [DatasetExample(dataset_id=dataset_id) for _ in drafts]
    if examples:
        db.add_all(examples)
        await db.flush()
        await db.execute(insert(DatasetExampleRevision), [
            {"dataset_example_id": example.id, "dataset_version_id": version_id, "revision_kind": "CREATE",
             "input": draft.input, "output": draft.output, "metadata_": draft.metadata}
            for example, draft in zip(examples, drafts, strict=True)
        ])
    return DatasetAppendResult(dataset_id=dataset_id, dataset_version_id=version_id,
                               example_ids=[example.id for example in examples])


class DatasetService:
    def __init__(self, database: Database):
        self.database = database

    async def list_datasets(self, owner_id: int, page: int, pagesize: int) -> DatasetPage:
        async with self.database.transaction() as db:
            total = await db.scalar(select(func.count()).select_from(Dataset).where(Dataset.user_id == owner_id))
            rows = (await db.execute(_dataset_summary_query(owner_id)
                .order_by(Dataset.created_at.desc(), Dataset.id.desc())
                .offset((page - 1) * pagesize).limit(pagesize))).mappings()
            return DatasetPage(items=[DatasetSummary.model_validate(row) for row in rows],
                               page=page, pagesize=pagesize, total=total)

    async def get(self, owner_id: int, dataset_id: int) -> DatasetDetail:
        async with self.database.transaction() as db:
            return await _dataset_detail(db, owner_id, dataset_id)

    async def list_versions(self, owner_id: int, dataset_id: int, page: int, pagesize: int) -> DatasetVersionPage:
        async with self.database.transaction() as db:
            await require_owned_dataset(db, owner_id, dataset_id)
            versions = select(DatasetVersion.id, DatasetVersion.description, DatasetVersion.created_at).where(
                DatasetVersion.dataset_id == dataset_id,
            )
            total = await db.scalar(select(func.count()).select_from(DatasetVersion)
                                    .where(DatasetVersion.dataset_id == dataset_id))
            rows = (await db.execute(versions.order_by(DatasetVersion.id.desc())
                .offset((page - 1) * pagesize).limit(pagesize))).mappings()
            return DatasetVersionPage(dataset_id=dataset_id, items=[DatasetVersionSummary.model_validate(row) for row in rows],
                                      page=page, pagesize=pagesize, total=total)

    async def list_examples(self, owner_id: int, dataset_id: int, version_id: int | None,
                            page: int, pagesize: int) -> DatasetExamplePage:
        async with self.database.transaction() as db:
            await require_owned_dataset(db, owner_id, dataset_id)
            versions = select(DatasetVersion.id).where(DatasetVersion.dataset_id == dataset_id)
            if version_id is None:
                version = await db.scalar(versions.order_by(DatasetVersion.id.desc()).limit(1))
            else:
                version = await db.scalar(versions.where(DatasetVersion.id == version_id))
                if version is None:
                    raise APIError(404, "dataset_version_not_found", "数据集版本不存在")

            items = []
            total = 0
            if version is not None:
                snapshot = dataset_snapshot(dataset_id, version).subquery()
                total = await db.scalar(select(func.count()).select_from(snapshot))
                revision = DatasetExampleRevision
                rows = (await db.execute(select(
                    snapshot.c.dataset_example_id.label("example_id"),
                    revision.input, revision.output, revision.metadata_.label("metadata"),
                ).join(revision, revision.id == snapshot.c.revision_id)
                    .order_by(snapshot.c.dataset_example_id)
                    .offset((page - 1) * pagesize).limit(pagesize))).mappings()
                items = [DatasetExampleResponse.model_validate(row) for row in rows]
            return DatasetExamplePage(dataset_id=dataset_id, dataset_version_id=version, items=items,
                                      page=page, pagesize=pagesize, total=total)

    async def import_dataset(self, owner_id: int, auth_version: int, options: DatasetImportOptions,
                             drafts: list[ExampleDraft]) -> DatasetImportResult:
        _, saved = await self._create_dataset(owner_id, auth_version, options, drafts)
        return DatasetImportResult(dataset_id=saved.dataset_id, dataset_version_id=saved.dataset_version_id,
                                   example_count=len(saved.example_ids))

    async def create(self, owner_id: int, auth_version: int, data: DatasetCreate) -> DatasetDetail:
        dataset, saved = await self._create_dataset(owner_id, auth_version, data, [])
        return DatasetDetail(id=dataset.id, name=dataset.name, description=dataset.description,
                             latest_version_id=saved.dataset_version_id, created_at=dataset.created_at,
                             updated_at=dataset.updated_at, metadata=dataset.metadata_, example_count=0)

    async def append_examples(self, owner_id: int, auth_version: int, dataset_id: int,
                              drafts: list[ExampleDraft]) -> DatasetAppendResult:
        async with self.database.transaction() as db:
            await locked_user(db, owner_id, auth_version)
            await _update_owned_dataset(db, owner_id, dataset_id)
            return await _insert_version(db, owner_id, dataset_id, drafts)

    async def append_submitted_examples(self, owner_id: int, auth_version: int, dataset_id: int,
                                        data: DatasetExamplesAppend) -> DatasetAppendResult:
        drafts = [ExampleDraft(example.input, example.output, example.metadata) for example in data.examples]
        return await self.append_examples(owner_id, auth_version, dataset_id, drafts)

    async def append_example_from_job(self, owner_id: int, auth_version: int, dataset_id: int,
                                      data: DatasetExampleFromJob, job: JobDetail) -> DatasetAppendResult:
        draft = ExampleDraft(
            input=job.input if data.input is None else data.input,
            output=job.reference if data.output is None else data.output,
            metadata={**job.metadata, "source_job": {
                "experiment_id": data.experiment_id, "job_id": job.job_id, "trace_id": job.trace_id,
            }},
        )
        return await self.append_examples(owner_id, auth_version, dataset_id, [draft])

    async def update_dataset(self, owner_id: int, auth_version: int, dataset_id: int,
                             data: DatasetUpdate) -> DatasetDetail:
        try:
            async with self.database.transaction() as db:
                await locked_user(db, owner_id, auth_version)
                await _update_owned_dataset(db, owner_id, dataset_id, **data.model_dump(exclude_unset=True))
                return await _dataset_detail(db, owner_id, dataset_id)
        except IntegrityError:
            if data.name is not None:
                await self._check_name_conflict(data.name, exclude_id=dataset_id)
            raise

    async def revise_example(self, owner_id: int, auth_version: int, dataset_id: int, example_id: int,
                             data: DatasetExampleUpdate | None) -> DatasetExampleRevisionResult:
        async with self.database.transaction() as db:
            await locked_user(db, owner_id, auth_version)
            await _update_owned_dataset(db, owner_id, dataset_id)
            revision = DatasetExampleRevision
            current = await db.scalar(select(revision)
                .join(DatasetExample, DatasetExample.id == revision.dataset_example_id)
                .join(DatasetVersion, DatasetVersion.id == revision.dataset_version_id)
                .where(revision.dataset_example_id == example_id, DatasetExample.dataset_id == dataset_id,
                       DatasetVersion.dataset_id == dataset_id)
                .order_by(revision.dataset_version_id.desc()).limit(1))
            if current is None or current.revision_kind == "DELETE":
                raise APIError(404, "dataset_example_not_found", "样本不存在")

            if data is None:
                kind = "DELETE"
                content = ExampleDraft({}, {}, {})
            else:
                kind = "PATCH"
                changes = data.model_dump(exclude_unset=True)
                content = ExampleDraft(changes.get("input", current.input), changes.get("output", current.output),
                                       changes.get("metadata", current.metadata_))
            version_id = await _new_version(db, owner_id, dataset_id)
            db.add(revision(dataset_example_id=example_id, dataset_version_id=version_id, revision_kind=kind,
                            input=content.input, output=content.output, metadata_=content.metadata))
            return DatasetExampleRevisionResult(dataset_id=dataset_id, dataset_version_id=version_id, example_id=example_id)

    async def _create_dataset(self, owner_id: int, auth_version: int, data: DatasetCreate,
                              drafts: list[ExampleDraft]) -> tuple[Dataset, DatasetAppendResult]:
        try:
            async with self.database.transaction() as db:
                await locked_user(db, owner_id, auth_version)
                dataset = Dataset(name=data.name, description=data.description, user_id=owner_id)
                db.add(dataset)
                await db.flush()
                return dataset, await _insert_version(db, owner_id, dataset.id, drafts)
        except IntegrityError:
            await self._check_name_conflict(data.name)
            raise

    async def _check_name_conflict(self, name: str, *, exclude_id: int | None = None) -> None:
        # 数据集名称是全局唯一的，在回滚后确认是否为名称冲突。
        query = select(Dataset.id).where(Dataset.name == name)
        if exclude_id is not None:
            query = query.where(Dataset.id != exclude_id)
        async with self.database.transaction() as db:
            existing = await db.scalar(query)
        if existing is not None:
            raise APIError(409, "dataset_name_conflict", "数据集名称已被使用") from None
