from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from asynctinydb import Query

from jobili.storage.job_details import now_utc
from jobili.storage.models import PersistedJobAlias, PersistedJobDetail
from jobili.storage.store import ALIASES_TABLE, DETAILS_TABLE, get_store, store_write_lock
from jobili.storage.validation import validate_persisted


@dataclass(frozen=True)
class JobRetentionCleanupResult:
    cutoff: datetime
    deleted_details: int
    deleted_aliases: int


def _detail_freshness(record: PersistedJobDetail) -> datetime:
    return max(
        value
        for value in (record.last_seen_at, record.last_accessed_at, record.updated_at)
        if value is not None
    )


class JobMaintenanceRepository:
    async def prune_stale_jobs(self, *, retention_days: int) -> JobRetentionCleanupResult:
        cutoff = now_utc() - timedelta(days=retention_days)
        if retention_days <= 0:
            return JobRetentionCleanupResult(cutoff=cutoff, deleted_details=0, deleted_aliases=0)

        store = await get_store()
        details = store.table(DETAILS_TABLE)
        aliases = store.table(ALIASES_TABLE)
        async with store_write_lock():
            detail_rows = await details.all()
            corrupt_detail_doc_ids: list[Any] = []
            stale_detail_ids: list[str] = []
            for row in detail_rows:
                record = validate_persisted(PersistedJobDetail, dict(row), table=DETAILS_TABLE)
                if record is None:
                    doc_id = getattr(row, "doc_id", None)
                    if doc_id is not None:
                        corrupt_detail_doc_ids.append(doc_id)
                    continue
                if _detail_freshness(record) < cutoff:
                    stale_detail_ids.append(record.opaque_id)

            deleted_detail_doc_ids = []
            if corrupt_detail_doc_ids:
                deleted_detail_doc_ids.extend(await details.remove(doc_ids=corrupt_detail_doc_ids))
            if stale_detail_ids:
                deleted_detail_doc_ids.extend(await details.remove(Query().opaque_id.one_of(stale_detail_ids)))

            retained_detail_ids = {
                record.opaque_id
                for row in await details.all()
                if (record := validate_persisted(PersistedJobDetail, dict(row), table=DETAILS_TABLE)) is not None
            }

            corrupt_alias_doc_ids: list[Any] = []
            stale_alias_ids: list[str] = []
            for row in await aliases.all():
                alias_record = validate_persisted(PersistedJobAlias, dict(row), table=ALIASES_TABLE)
                if alias_record is None:
                    doc_id = getattr(row, "doc_id", None)
                    if doc_id is not None:
                        corrupt_alias_doc_ids.append(doc_id)
                    continue
                if alias_record.opaque_id not in retained_detail_ids and alias_record.updated_at < cutoff:
                    stale_alias_ids.append(alias_record.opaque_id)

            deleted_alias_doc_ids = []
            if corrupt_alias_doc_ids:
                deleted_alias_doc_ids.extend(await aliases.remove(doc_ids=corrupt_alias_doc_ids))
            if stale_alias_ids:
                deleted_alias_doc_ids.extend(await aliases.remove(Query().opaque_id.one_of(stale_alias_ids)))

        return JobRetentionCleanupResult(
            cutoff=cutoff,
            deleted_details=len(deleted_detail_doc_ids),
            deleted_aliases=len(deleted_alias_doc_ids),
        )
