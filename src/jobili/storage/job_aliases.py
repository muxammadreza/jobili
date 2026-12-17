from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from asynctinydb import Query
from cachetools import TTLCache

from jobili.providers.policy import provider_policy
from jobili.storage.models import PersistedJobAlias
from jobili.storage.store import ALIASES_TABLE, get_store, store_write_lock
from jobili.storage.validation import dump_persisted, validate_persisted


@dataclass(frozen=True)
class JobAliasUpsert:
    opaque_id: str
    provider_id: str
    provider_job_id: str
    source_url: str | None = None
    detail_url: str | None = None
    provider_apply_url: str | None = None
    external_apply_url: str | None = None


@dataclass(frozen=True, slots=True)
class JobAlias:
    opaque_id: str
    provider_id: str
    provider_job_id: str
    source_url: str | None = None
    detail_url: str | None = None
    provider_apply_url: str | None = None
    external_apply_url: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


def _to_alias(value: PersistedJobAlias) -> JobAlias:
    return JobAlias(
        opaque_id=value.opaque_id,
        provider_id=value.provider_id,
        provider_job_id=value.provider_job_id,
        source_url=value.source_url,
        detail_url=value.detail_url,
        provider_apply_url=value.provider_apply_url,
        external_apply_url=value.external_apply_url,
        created_at=value.created_at,
        updated_at=value.updated_at,
    )


class JobAliasRepository:
    def __init__(self) -> None:
        self._memory: TTLCache[str, PersistedJobAlias] = TTLCache(maxsize=10_000, ttl=3600)
        self._memory_lock = asyncio.Lock()

    async def get(self, opaque_id: str) -> JobAlias | None:
        async with self._memory_lock:
            cached = self._memory.get(opaque_id)
        if cached is not None:
            return _to_alias(cached)

        table = (await get_store()).table(ALIASES_TABLE)
        row = await table.get(Query().opaque_id == opaque_id)
        if row is None:
            return None
        persisted = validate_persisted(PersistedJobAlias, dict(row), table=ALIASES_TABLE)
        return _to_alias(persisted) if persisted is not None else None

    async def upsert(self, alias: JobAliasUpsert) -> str:
        if not provider_policy(alias.provider_id).persist_aliases:
            return await self._upsert_memory(alias, replace_urls=False)
        return await self._upsert_disk(alias, replace_urls=False)

    async def upsert_from_search(self, alias: JobAliasUpsert) -> str:
        if not provider_policy(alias.provider_id).persist_aliases:
            return await self._upsert_memory(alias, replace_urls=True)
        return await self._upsert_disk(alias, replace_urls=True)

    async def upsert_many_from_search(self, aliases: Sequence[JobAliasUpsert]) -> list[str]:
        """Batch form of ``upsert_from_search``; returns opaque IDs in input order.

        Every Async-TinyDB write re-reads and rewrites the whole JSON file, so persisting a
        100-result search one alias at a time costs seconds. Disk-persisted aliases are written
        here with one update and one insert instead.
        """
        opaque_ids: list[str] = [alias.opaque_id for alias in aliases]
        disk_indexes: list[int] = []
        for index, alias in enumerate(aliases):
            if provider_policy(alias.provider_id).persist_aliases:
                disk_indexes.append(index)
            else:
                opaque_ids[index] = await self._upsert_memory(alias, replace_urls=True)
        if disk_indexes:
            disk_ids = await self._upsert_disk_many([aliases[index] for index in disk_indexes])
            for index, opaque_id in zip(disk_indexes, disk_ids, strict=True):
                opaque_ids[index] = opaque_id
        return opaque_ids

    async def _upsert_disk_many(self, aliases: Sequence[JobAliasUpsert]) -> list[str]:
        table = (await get_store()).table(ALIASES_TABLE)
        provider_ids = sorted({alias.provider_id for alias in aliases})
        provider_job_ids = sorted({alias.provider_job_id for alias in aliases})
        async with store_write_lock():
            rows = await table.search(
                Query().provider_id.one_of(provider_ids) & Query().provider_job_id.one_of(provider_job_ids)
            )
            existing: dict[tuple[str, str], PersistedJobAlias | None] = {}
            for row in rows:
                key = (str(row.get("provider_id")), str(row.get("provider_job_id")))
                existing[key] = validate_persisted(PersistedJobAlias, dict(row), table=ALIASES_TABLE)

            now = datetime.now(UTC)
            pending: dict[tuple[str, str], PersistedJobAlias] = {}
            invalid_keys: set[tuple[str, str]] = set()
            opaque_ids: list[str] = []
            for alias in aliases:
                key = (alias.provider_id, alias.provider_job_id)
                current = pending.get(key)
                if current is None and key in existing:
                    current = existing[key]
                    if current is None:
                        invalid_keys.add(key)
                if current is None:
                    value = PersistedJobAlias(
                        opaque_id=alias.opaque_id,
                        provider_id=alias.provider_id,
                        provider_job_id=alias.provider_job_id,
                        source_url=alias.source_url,
                        detail_url=alias.detail_url,
                        provider_apply_url=alias.provider_apply_url,
                        external_apply_url=alias.external_apply_url,
                        created_at=now,
                        updated_at=now,
                    )
                else:
                    value = current.model_copy(
                        update={
                            "source_url": alias.source_url,
                            "detail_url": alias.detail_url,
                            "provider_apply_url": alias.provider_apply_url,
                            "external_apply_url": self._merged_external_apply_url(
                                alias, current, replace_urls=True
                            ),
                            "updated_at": now,
                        }
                    )
                pending[key] = value
                opaque_ids.append(value.opaque_id)

            for provider_id, provider_job_id in invalid_keys:
                await table.remove((Query().provider_id == provider_id) & (Query().provider_job_id == provider_job_id))
            updates = [
                (
                    dump_persisted(value),
                    (Query().provider_id == key[0]) & (Query().provider_job_id == key[1]),
                )
                for key, value in pending.items()
                if existing.get(key) is not None
            ]
            inserts = [dump_persisted(value) for key, value in pending.items() if existing.get(key) is None]
            if updates:
                await table.update_multiple(updates)
            if inserts:
                await table.insert_multiple(inserts)
            return opaque_ids

    @staticmethod
    def _merged_url(new_value: str | None, old_value: str | None, *, replace_urls: bool) -> str | None:
        return new_value if replace_urls else new_value or old_value

    @staticmethod
    def _merged_external_apply_url(
        alias: JobAliasUpsert, existing: PersistedJobAlias, *, replace_urls: bool
    ) -> str | None:
        """The applicant URL a detail fetch resolved survives a search that does not carry one.

        Search results carry the posting and provider apply URLs but usually no final applicant
        URL (Eluta's needs a redirect), so replacing it with the search's ``None`` erased the
        detail cache's local validator: every repeat search turned the cached detail into a
        ``validator_unavailable`` miss and spent provider quota again. It is kept only while the
        search still reports the same posting; a changed posting or provider apply URL drops it.
        """
        if alias.external_apply_url or not replace_urls:
            return alias.external_apply_url or existing.external_apply_url
        # A search that carries no provider apply URL (WorkBC's) says nothing about it either.
        same_posting = alias.detail_url == existing.detail_url and (
            alias.provider_apply_url is None or alias.provider_apply_url == existing.provider_apply_url
        )
        return existing.external_apply_url if same_posting else None

    async def _upsert_memory(self, alias: JobAliasUpsert, *, replace_urls: bool) -> str:
        async with self._memory_lock:
            existing = next(
                (
                    value
                    for value in self._memory.values()
                    if value.provider_id == alias.provider_id and value.provider_job_id == alias.provider_job_id
                ),
                None,
            )
            now = datetime.now(UTC)
            if existing is None:
                value = PersistedJobAlias(
                    opaque_id=alias.opaque_id,
                    provider_id=alias.provider_id,
                    provider_job_id=alias.provider_job_id,
                    source_url=alias.source_url,
                    detail_url=alias.detail_url,
                    provider_apply_url=alias.provider_apply_url,
                    external_apply_url=alias.external_apply_url,
                    created_at=now,
                    updated_at=now,
                )
            else:
                value = existing.model_copy(
                    update={
                        "source_url": self._merged_url(alias.source_url, existing.source_url, replace_urls=replace_urls),
                        "detail_url": self._merged_url(alias.detail_url, existing.detail_url, replace_urls=replace_urls),
                        "provider_apply_url": self._merged_url(
                            alias.provider_apply_url, existing.provider_apply_url, replace_urls=replace_urls
                        ),
                        "external_apply_url": self._merged_external_apply_url(
                            alias, existing, replace_urls=replace_urls
                        ),
                        "updated_at": now,
                    }
                )
            self._memory[value.opaque_id] = value
            return value.opaque_id

    async def _upsert_disk(self, alias: JobAliasUpsert, *, replace_urls: bool) -> str:
        table = (await get_store()).table(ALIASES_TABLE)
        query = (Query().provider_id == alias.provider_id) & (Query().provider_job_id == alias.provider_job_id)
        async with store_write_lock():
            existing_doc = await table.get(query)
            now = datetime.now(UTC)
            if existing_doc is None:
                value = PersistedJobAlias(
                    opaque_id=alias.opaque_id,
                    provider_id=alias.provider_id,
                    provider_job_id=alias.provider_job_id,
                    source_url=alias.source_url,
                    detail_url=alias.detail_url,
                    provider_apply_url=alias.provider_apply_url,
                    external_apply_url=alias.external_apply_url,
                    created_at=now,
                    updated_at=now,
                )
            else:
                existing = validate_persisted(PersistedJobAlias, dict(existing_doc), table=ALIASES_TABLE)
                if existing is None:
                    await table.remove(query)
                    return await self._insert_disk(alias, now)
                value = existing.model_copy(
                    update={
                        "source_url": self._merged_url(alias.source_url, existing.source_url, replace_urls=replace_urls),
                        "detail_url": self._merged_url(alias.detail_url, existing.detail_url, replace_urls=replace_urls),
                        "provider_apply_url": self._merged_url(
                            alias.provider_apply_url, existing.provider_apply_url, replace_urls=replace_urls
                        ),
                        "external_apply_url": self._merged_external_apply_url(
                            alias, existing, replace_urls=replace_urls
                        ),
                        "updated_at": now,
                    }
                )
            await table.upsert(dump_persisted(value), query)
            return value.opaque_id

    async def _insert_disk(self, alias: JobAliasUpsert, now: datetime) -> str:
        table = (await get_store()).table(ALIASES_TABLE)
        value = PersistedJobAlias(
            opaque_id=alias.opaque_id,
            provider_id=alias.provider_id,
            provider_job_id=alias.provider_job_id,
            source_url=alias.source_url,
            detail_url=alias.detail_url,
            provider_apply_url=alias.provider_apply_url,
            external_apply_url=alias.external_apply_url,
            created_at=now,
            updated_at=now,
        )
        await table.insert(dump_persisted(value))
        return alias.opaque_id

    async def update_external_apply_url(
        self,
        opaque_id: str,
        external_apply_url: str | None,
        *,
        provider_apply_url: str | None = None,
        detail_url: str | None = None,
    ) -> None:
        alias = await self.get(opaque_id)
        if alias is None:
            return
        await self.upsert(
            JobAliasUpsert(
                opaque_id=opaque_id,
                provider_id=alias.provider_id,
                provider_job_id=alias.provider_job_id,
                source_url=alias.source_url,
                detail_url=detail_url or alias.detail_url,
                provider_apply_url=provider_apply_url or alias.provider_apply_url,
                external_apply_url=external_apply_url,
            )
        )
