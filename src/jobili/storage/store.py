from __future__ import annotations

import asyncio
from pathlib import Path

from asynctinydb import TinyDB

from jobili.config import settings

ALIASES_TABLE = "job_aliases"
DETAILS_TABLE = "job_details"
EXIT_BUDGETS_TABLE = "exit_budgets"
MUNICIPALITIES_TABLE = "jobbank_municipalities"

_store: TinyDB | None = None
_store_path: Path | None = None
_store_lock = asyncio.Lock()
_write_lock = asyncio.Lock()


async def get_store() -> TinyDB:
    global _store, _store_path

    path = Path(settings.jobili_data_path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    async with _store_lock:
        if _store is not None and _store_path == path:
            return _store
        if _store is not None:
            await _store.close()

        store = TinyDB(path)
        store.isolevel = 1
        try:
            await store.tables()
        except Exception:
            await store.close()
            raise

        _store = store
        _store_path = path
        return store


async def close_store() -> None:
    global _store, _store_path

    async with _store_lock:
        if _store is not None:
            await _store.close()
        _store = None
        _store_path = None


def configured_store_path() -> Path:
    return Path(settings.jobili_data_path).expanduser()


def store_write_lock() -> asyncio.Lock:
    return _write_lock
