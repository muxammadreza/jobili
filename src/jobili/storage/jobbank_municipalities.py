from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from asynctinydb import Query

from jobili.geo import normalize_lookup_name
from jobili.storage.job_details import now_utc
from jobili.storage.store import MUNICIPALITIES_TABLE, get_store, store_write_lock


@dataclass(frozen=True, slots=True)
class JobBankMunicipality:
    municipality_id: int
    province_code: str
    name: str
    normalized_name: str
    job_count: int | None = None
    source_url: str | None = None
    discovered_at: datetime | None = None
    updated_at: datetime | None = None


def _parse_datetime(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    return datetime.fromisoformat(value)


def _row_to_municipality(row: dict[str, Any]) -> JobBankMunicipality:
    job_count = row.get("job_count")
    return JobBankMunicipality(
        municipality_id=int(row["municipality_id"]),
        province_code=str(row["province_code"]),
        name=str(row["name"]),
        normalized_name=str(row["normalized_name"]),
        job_count=int(job_count) if isinstance(job_count, int | str) else None,
        source_url=row.get("source_url") if isinstance(row.get("source_url"), str) else None,
        discovered_at=_parse_datetime(row.get("discovered_at")),
        updated_at=_parse_datetime(row.get("updated_at")),
    )


def _normalized_row(row: dict[str, object], *, default_province: str | None = None) -> dict[str, Any]:
    municipality_id = row.get("municipality_id")
    if isinstance(municipality_id, int):
        normalized_id = municipality_id
    elif isinstance(municipality_id, str):
        normalized_id = int(municipality_id)
    else:
        msg = f"Invalid Job Bank municipality_id type: {type(municipality_id).__name__}"
        raise ValueError(msg)

    province = row.get("province_code")
    if isinstance(province, str):
        province_code = province.upper()
    elif default_province is not None:
        province_code = default_province.upper()
    else:
        msg = "Job Bank municipality province_code is required"
        raise ValueError(msg)

    name = row.get("name")
    if not isinstance(name, str):
        msg = "Job Bank municipality name is required"
        raise ValueError(msg)
    normalized_name = row.get("normalized_name")
    if not isinstance(normalized_name, str):
        normalized_name = normalize_lookup_name(name)

    job_count = row.get("job_count")
    return {
        "municipality_id": normalized_id,
        "province_code": province_code,
        "name": name,
        "normalized_name": normalized_name,
        "job_count": int(job_count) if isinstance(job_count, int | str) else None,
        "source_url": row.get("source_url") if isinstance(row.get("source_url"), str) else None,
    }


class JobBankMunicipalityRepository:
    async def count(self) -> int:
        table = (await get_store()).table(MUNICIPALITIES_TABLE)
        return len(await table.all())

    async def province_last_updated_at(self, province_code: str) -> datetime | None:
        table = (await get_store()).table(MUNICIPALITIES_TABLE)
        rows = await table.search(Query().province_code == province_code.upper())
        timestamps = [
            parsed
            for row in rows
            if (parsed := _parse_datetime(row.get("updated_at"))) is not None
        ]
        return min(timestamps) if timestamps else None

    async def is_province_stale(self, province_code: str, ttl_seconds: int) -> bool:
        last_updated_at = await self.province_last_updated_at(province_code)
        if last_updated_at is None:
            return True
        if ttl_seconds <= 0:
            return False
        return last_updated_at <= now_utc() - timedelta(seconds=ttl_seconds)

    async def get_by_name(
        self,
        name: str,
        province_code: str | None = None,
    ) -> JobBankMunicipality | None:
        table = (await get_store()).table(MUNICIPALITIES_TABLE)
        query = Query().normalized_name == normalize_lookup_name(name)
        if province_code:
            query = query & (Query().province_code == province_code.upper())
        rows = await table.search(query)
        if not rows:
            return None
        best = max(rows, key=lambda row: int(row.get("job_count") or -1))
        return _row_to_municipality(dict(best))

    async def upsert_many(self, municipalities: list[dict[str, object]]) -> None:
        if not municipalities:
            return
        table = (await get_store()).table(MUNICIPALITIES_TABLE)
        async with store_write_lock():
            for raw_row in municipalities:
                row = _normalized_row(raw_row)
                query = Query().municipality_id == row["municipality_id"]
                existing_doc = await table.get(query)
                existing = dict(existing_doc) if existing_doc is not None else {}
                now = now_utc().isoformat()
                row["discovered_at"] = existing.get("discovered_at", now)
                row["updated_at"] = now
                await table.upsert(row, query)

    async def replace_province(self, province_code: str, municipalities: list[dict[str, object]]) -> int:
        province_code = province_code.upper()
        province_rows = [
            _normalized_row(row, default_province=province_code)
            for row in municipalities
            if not isinstance(row.get("province_code"), str)
            or str(row["province_code"]).upper() == province_code
        ]
        if not province_rows:
            return 0

        table = (await get_store()).table(MUNICIPALITIES_TABLE)
        ids = [int(row["municipality_id"]) for row in province_rows]
        async with store_write_lock():
            now = now_utc().isoformat()
            for row in province_rows:
                query = Query().municipality_id == row["municipality_id"]
                existing_doc = await table.get(query)
                existing = dict(existing_doc) if existing_doc is not None else {}
                row["province_code"] = province_code
                row["discovered_at"] = existing.get("discovered_at", now)
                row["updated_at"] = now
                await table.upsert(row, query)
            await table.remove(
                (Query().province_code == province_code) & (~Query().municipality_id.one_of(ids))
            )
        return len(province_rows)
