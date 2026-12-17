"""Per-provider search deadline shared with paginating providers.

``search_jobs`` bounds each provider with ``asyncio.timeout``; when that fires, everything the
provider had collected is lost. A provider that paginates can instead ask how much of its budget
remains and stop early with the pages it already has. The deadline lives in a context variable
so it reaches the provider without changing the provider protocol.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_SEARCH_DEADLINE: ContextVar[float | None] = ContextVar("jobili_search_deadline", default=None)

# Leave this much of the provider budget for the provider to return its partial results before
# the hard ``asyncio.timeout`` in the tool fires.
DEFAULT_MARGIN_SECONDS = 1.0


@contextmanager
def search_deadline(budget_seconds: float) -> Iterator[None]:
    token = _SEARCH_DEADLINE.set(asyncio.get_running_loop().time() + max(budget_seconds, 0.0))
    try:
        yield
    finally:
        _SEARCH_DEADLINE.reset(token)


def search_time_remaining() -> float | None:
    deadline = _SEARCH_DEADLINE.get()
    if deadline is None:
        return None
    return deadline - asyncio.get_running_loop().time()


async def run_within_search_deadline[T](
    operation: Coroutine[Any, Any, T],
    *,
    margin_seconds: float = DEFAULT_MARGIN_SECONDS,
) -> T | None:
    """Await ``operation`` unless the search deadline cuts it short; ``None`` means it was cut."""
    remaining = search_time_remaining()
    if remaining is None:
        return await operation
    available = remaining - margin_seconds
    if available <= 0:
        operation.close()
        return None
    try:
        async with asyncio.timeout(available) as scope:
            return await operation
    except TimeoutError:
        if scope.expired():
            return None
        raise
