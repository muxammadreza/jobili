from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from async_lru import alru_cache

from jobili.models import JobResultItem, SearchJobsOutput

SearchFactory = Callable[[int], Awaitable[list[JobResultItem] | SearchJobsOutput]]


@dataclass(frozen=True, slots=True)
class _FillRequest:
    key: tuple[str, str, str, tuple[str, ...], int]
    factory: SearchFactory = field(compare=False, hash=False, repr=False)

    @property
    def fetch_limit(self) -> int:
        return self.key[-1]


class SearchResultCache:
    def __init__(self, *, ttl_seconds: float, maxsize: int = 256, provider_ids: tuple[str, ...] = ()) -> None:
        self._provider_ids = tuple(sorted(provider_ids))

        async def load(request: _FillRequest) -> tuple[JobResultItem, ...] | SearchJobsOutput:
            items = await request.factory(request.fetch_limit)
            if isinstance(items, SearchJobsOutput):
                return items.model_copy(deep=True)
            return tuple(item.model_copy(deep=True) for item in items)

        self._load = alru_cache(maxsize=maxsize, ttl=ttl_seconds)(load)

    @staticmethod
    def canonical_fetch_limit(max_results: int) -> int:
        if max_results < 1:
            raise ValueError("max_results must be positive")
        return min(100, ((max_results + 9) // 10) * 10)

    async def get_or_fill(
        self,
        query: str,
        location: str | None,
        max_results: int,
        factory: SearchFactory,
        *,
        variant: str = "",
    ) -> list[JobResultItem] | SearchJobsOutput:
        fetch_limit = self.canonical_fetch_limit(max_results)
        key = (
            " ".join(query.casefold().split()),
            " ".join((location or "").casefold().split()),
            variant,
            self._provider_ids,
            fetch_limit,
        )
        request = _FillRequest(key=key, factory=factory)
        cached = await asyncio.shield(self._load(request))
        if isinstance(cached, SearchJobsOutput):
            result = cached.model_copy(deep=True)
            result.results = result.results[:max_results]
            result.totalResults = len(result.results)
            return result
        return [item.model_copy(deep=True) for item in cached[:max_results]]

    async def close(self) -> None:
        await self._load.cache_close()

    def metrics(self) -> dict[str, int]:
        info = self._load.cache_info()
        return {
            "search_cache_hits": int(info.hits),
            "search_cache_misses": int(info.misses),
            "search_cache_maxsize": int(info.maxsize or 0),
            "search_cache_size": int(info.currsize),
        }
