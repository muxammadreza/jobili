from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import UTC, datetime

from asynctinydb import TinyDB

from jobili.storage.store import EXIT_BUDGETS_TABLE, get_store, store_write_lock


def _to_iso(value: object) -> str | None:
    if not isinstance(value, int | float):
        return None
    return datetime.fromtimestamp(float(value), UTC).isoformat()


def _to_epoch(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


class ExitBudgetRepository:
    """Per-exit provider spend windows, kept so a restart does not hand spent exits back.

    Rows are what ``ProxyPool.export_exit_budgets`` returns (wall-clock epoch seconds), stored with
    ISO-8601 timestamps; the pool drops spend outside its window when it imports them.
    """

    def __init__(self, store: Callable[[], Awaitable[TinyDB]] = get_store) -> None:
        # The process store (store.py); injectable so the runtime passes the store it opened.
        self._store = store

    async def load(self) -> list[dict[str, object]]:
        table = (await self._store()).table(EXIT_BUDGETS_TABLE)
        rows: list[dict[str, object]] = []
        for row in await table.all():
            spent = row.get("spent_at")
            if not isinstance(spent, list):
                continue
            times = [epoch for value in spent if (epoch := _to_epoch(value)) is not None]
            if times:
                rows.append({"capability": row.get("capability"), "identity": row.get("identity"), "spent_at": times})
        return rows

    async def replace(self, rows: Iterable[Mapping[str, object]]) -> int:
        documents = []
        for row in rows:
            spent = row.get("spent_at")
            if not isinstance(spent, list | tuple):
                continue
            times = [iso for value in spent if (iso := _to_iso(value)) is not None]
            if times and isinstance(row.get("identity"), str):
                documents.append(
                    {"capability": str(row.get("capability")), "identity": row["identity"], "spent_at": times}
                )
        table = (await self._store()).table(EXIT_BUDGETS_TABLE)
        async with store_write_lock():
            await table.truncate()
            if documents:
                await table.insert_multiple(documents)
        return len(documents)
