from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime

from asynctinydb import Query
from cachetools import TTLCache

from jobili.cache_identity import DetailCacheIdentity
from jobili.models import JobDetail, JobSearchResult
from jobili.providers.policy import provider_policy
from jobili.storage.models import PersistedJobDetail
from jobili.storage.store import DETAILS_TABLE, get_store, store_write_lock
from jobili.storage.validation import dump_persisted, validate_persisted


def now_utc() -> datetime:
    return datetime.now(UTC)


def _detail_seed(opaque_id: str, detail: JobDetail, *, now: datetime) -> PersistedJobDetail:
    return PersistedJobDetail(
        opaque_id=opaque_id,
        provider_id=detail.provider_id,
        provider_job_id=detail.provider_job_id,
        title=detail.title,
        employer=detail.employer,
        location=detail.location,
        salary=detail.salary,
        posting_date=detail.posting_date,
        employment_types=list(detail.employment_types),
        employment_term=detail.employment_term,
        work_arrangement=detail.work_arrangement,
        work_hours=detail.work_hours,
        apply_mode=detail.apply_mode,
        how_to_apply=detail.how_to_apply,
        closing_date=detail.closing_date,
        vacancies=detail.vacancies,
        direct_apply=detail.direct_apply,
        posted_on_jobbank=detail.posted_on_jobbank,
        posting_url=detail.posting_url,
        brief_description=detail.brief_description,
        apply_url=detail.apply_url,
        source_url=detail.source_url,
        detail_url=detail.detail_url,
        provider_apply_url=detail.provider_apply_url,
        external_apply_url=detail.external_apply_url,
        description=None,
        sections=[],
        last_seen_at=now,
        created_at=now,
        updated_at=now,
    )


class JobDetailRepository:
    def __init__(self) -> None:
        self._memory: TTLCache[str, PersistedJobDetail] = TTLCache(maxsize=10_000, ttl=3600)
        self._memory_lock = asyncio.Lock()

    async def _get_record(self, opaque_id: str) -> PersistedJobDetail | None:
        async with self._memory_lock:
            cached = self._memory.get(opaque_id)
        if cached is not None:
            return cached
        table = (await get_store()).table(DETAILS_TABLE)
        row = await table.get(Query().opaque_id == opaque_id)
        if row is None:
            return None
        return validate_persisted(PersistedJobDetail, dict(row), table=DETAILS_TABLE)

    @staticmethod
    def _is_fresh_full(record: PersistedJobDetail | None, *, now: datetime) -> bool:
        return bool(
            record is not None
            and record.is_full_detail
            and (record.description or record.sections)
            and record.detail_expires_at is not None
            and record.detail_expires_at > now
        )

    async def get_fresh_full_identity(self, opaque_id: str) -> DetailCacheIdentity | None:
        record = await self._get_record(opaque_id)
        if not self._is_fresh_full(record, now=now_utc()) or record is None:
            return None
        return record.detail_cache_identity

    async def get_fresh_full(
        self,
        opaque_id: str,
        expected_identity: DetailCacheIdentity | None,
    ) -> JobDetail | None:
        record = await self._get_record(opaque_id)
        if (
            not self._is_fresh_full(record, now=now_utc())
            or record is None
            or expected_identity is None
            or record.detail_cache_identity != expected_identity
        ):
            return None
        await self.mark_accessed(opaque_id)
        return record.to_detail()

    async def get_any_full(self, opaque_id: str) -> JobDetail | None:
        record = await self._get_record(opaque_id)
        if record is None or not record.is_full_detail or not (record.description or record.sections):
            return None
        await self.mark_accessed(opaque_id)
        return record.to_detail()

    async def get_any_listing(self, opaque_id: str) -> JobDetail | None:
        record = await self._get_record(opaque_id)
        if record is None:
            return None
        await self.mark_accessed(opaque_id)
        return record.to_detail(listing_fallback=True)

    async def upsert_from_search(self, opaque_id: str, result: JobSearchResult) -> None:
        now = now_utc()
        if not provider_policy(result.provider_id).persist_details:
            async with self._memory_lock:
                existing = self._memory.get(opaque_id)
                self._memory[opaque_id] = (
                    existing.merge_search(result, now=now)
                    if existing is not None
                    else PersistedJobDetail.from_search(opaque_id, result, now=now)
                )
            return

        table = (await get_store()).table(DETAILS_TABLE)
        query = Query().opaque_id == opaque_id
        async with store_write_lock():
            existing_doc = await table.get(query)
            existing = (
                validate_persisted(PersistedJobDetail, dict(existing_doc), table=DETAILS_TABLE)
                if existing_doc is not None
                else None
            )
            record = (
                existing.merge_search(result, now=now)
                if existing is not None
                else PersistedJobDetail.from_search(opaque_id, result, now=now)
            )
            await table.upsert(dump_persisted(record), query)

    async def upsert_many_from_search(self, entries: Sequence[tuple[str, JobSearchResult]]) -> None:
        """Batch form of ``upsert_from_search`` writing disk-persisted rows with one update/insert."""
        disk_entries: list[tuple[str, JobSearchResult]] = []
        for opaque_id, result in entries:
            if provider_policy(result.provider_id).persist_details:
                disk_entries.append((opaque_id, result))
            else:
                await self.upsert_from_search(opaque_id, result)
        if not disk_entries:
            return

        now = now_utc()
        table = (await get_store()).table(DETAILS_TABLE)
        async with store_write_lock():
            rows = await table.search(Query().opaque_id.one_of(sorted({opaque_id for opaque_id, _ in disk_entries})))
            existing: dict[str, PersistedJobDetail | None] = {
                str(row.get("opaque_id")): validate_persisted(PersistedJobDetail, dict(row), table=DETAILS_TABLE)
                for row in rows
            }
            pending: dict[str, PersistedJobDetail] = {}
            for opaque_id, result in disk_entries:
                current = pending.get(opaque_id) or existing.get(opaque_id)
                pending[opaque_id] = (
                    current.merge_search(result, now=now)
                    if current is not None
                    else PersistedJobDetail.from_search(opaque_id, result, now=now)
                )

            for opaque_id in [key for key in pending if key in existing and existing[key] is None]:
                await table.remove(Query().opaque_id == opaque_id)
            updates = [
                (dump_persisted(record), Query().opaque_id == opaque_id)
                for opaque_id, record in pending.items()
                if existing.get(opaque_id) is not None
            ]
            inserts = [
                dump_persisted(record) for opaque_id, record in pending.items() if existing.get(opaque_id) is None
            ]
            if updates:
                await table.update_multiple(updates)
            if inserts:
                await table.insert_multiple(inserts)

    async def upsert_full(self, opaque_id: str, detail: JobDetail, *, ttl_seconds: int) -> None:
        now = now_utc()
        if not provider_policy(detail.provider_id).persist_details:
            async with self._memory_lock:
                existing = self._memory.get(opaque_id) or _detail_seed(opaque_id, detail, now=now)
                self._memory[opaque_id] = existing.merge_full(detail, now=now, ttl_seconds=ttl_seconds)
            return

        table = (await get_store()).table(DETAILS_TABLE)
        query = Query().opaque_id == opaque_id
        async with store_write_lock():
            existing_doc = await table.get(query)
            disk_existing = (
                validate_persisted(PersistedJobDetail, dict(existing_doc), table=DETAILS_TABLE)
                if existing_doc is not None
                else None
            )
            base = disk_existing or _detail_seed(opaque_id, detail, now=now)
            record = base.merge_full(detail, now=now, ttl_seconds=ttl_seconds)
            await table.upsert(dump_persisted(record), query)

    async def mark_accessed(self, opaque_id: str) -> None:
        now = now_utc()
        async with self._memory_lock:
            cached = self._memory.get(opaque_id)
            if cached is not None:
                self._memory[opaque_id] = cached.model_copy(
                    update={
                        "last_accessed_at": now,
                        "access_count": cached.access_count + 1,
                        "updated_at": now,
                    }
                )
                return

        table = (await get_store()).table(DETAILS_TABLE)
        query = Query().opaque_id == opaque_id
        async with store_write_lock():
            row = await table.get(query)
            if row is None:
                return
            record = validate_persisted(PersistedJobDetail, dict(row), table=DETAILS_TABLE)
            if record is None:
                await table.remove(query)
                return
            record = record.model_copy(
                update={"last_accessed_at": now, "access_count": record.access_count + 1, "updated_at": now}
            )
            await table.update(dump_persisted(record), query)

    async def mark_fetch_error(self, opaque_id: str, error: str) -> None:
        now = now_utc()
        async with self._memory_lock:
            cached = self._memory.get(opaque_id)
            if cached is not None:
                self._memory[opaque_id] = cached.model_copy(update={"fetch_error": error[:4000], "updated_at": now})
                return
        table = (await get_store()).table(DETAILS_TABLE)
        query = Query().opaque_id == opaque_id
        async with store_write_lock():
            row = await table.get(query)
            if row is None:
                return
            record = validate_persisted(PersistedJobDetail, dict(row), table=DETAILS_TABLE)
            if record is None:
                await table.remove(query)
                return
            await table.update(
                dump_persisted(record.model_copy(update={"fetch_error": error[:4000], "updated_at": now})),
                query,
            )
