from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from async_lru import alru_cache

from jobili.models import JobDetail

DetailFactory = Callable[[], Awaitable[JobDetail | None]]


@dataclass(frozen=True, slots=True)
class _DetailFetchRequest:
    key: tuple[str, str, str | None, str | None, str | None]
    factory: DetailFactory = field(compare=False, hash=False, repr=False)


class DetailFetchCoalescer:
    """Coalesce concurrent identical provider detail fetches without retaining results."""

    def __init__(self) -> None:
        async def load(request: _DetailFetchRequest) -> JobDetail | None:
            return await request.factory()

        self._load = alru_cache(maxsize=None, ttl=0.0)(load)

    async def get_or_fetch(
        self,
        *,
        provider_id: str,
        provider_job_id: str,
        detail_url: str | None,
        provider_apply_url: str | None,
        external_apply_url: str | None,
        factory: DetailFactory,
    ) -> JobDetail | None:
        request = _DetailFetchRequest(
            key=(provider_id, provider_job_id, detail_url, provider_apply_url, external_apply_url),
            factory=factory,
        )
        return await self._load(request)

    async def close(self) -> None:
        await self._load.cache_close()
