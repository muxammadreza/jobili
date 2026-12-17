from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from jobili.cache_identity import DetailCacheIdentity, detail_cache_identity_from_urls
from jobili.models import JobDetail, JobSearchResult
from jobili.search_query import SearchSort


class ProviderBindingError(RuntimeError):
    """Domain error for unavailable or disabled provider bindings."""


@dataclass(frozen=True, slots=True)
class ProviderDetailRequest:
    provider_job_id: str
    detail_url: str | None = None
    provider_apply_url: str | None = None
    external_apply_url: str | None = None


class SearchProvider(Protocol):
    async def search(
        self,
        query: str,
        location: str | None = None,
        max_results: int = 20,
        *,
        sort: SearchSort = "relevance",
        title_only: bool = False,
    ) -> list[JobSearchResult]: ...


DetailFetcher = Callable[[ProviderDetailRequest], Awaitable[JobDetail | None]]
DetailIdentityResolver = Callable[[ProviderDetailRequest], Awaitable[DetailCacheIdentity | None]]
EmployerApplyUrlResolver = Callable[[ProviderDetailRequest], Awaitable[str | None]]


@dataclass(frozen=True, slots=True)
class ProviderBinding:
    provider_id: str
    search_provider: SearchProvider
    detail_fetcher: DetailFetcher
    detail_identity_resolver: DetailIdentityResolver | None = None
    # Resolves the employer/ATS posting URL alone, for the fallback when the full detail failed.
    employer_apply_url_resolver: EmployerApplyUrlResolver | None = None

    async def search(
        self,
        query: str,
        location: str | None = None,
        max_results: int = 20,
        *,
        sort: SearchSort = "relevance",
        title_only: bool = False,
    ) -> list[JobSearchResult]:
        # Options are forwarded only when set so providers that predate them keep working.
        options: dict[str, object] = {}
        if sort != "relevance":
            options["sort"] = sort
        if title_only:
            options["title_only"] = title_only
        return await self.search_provider.search(
            query=query,
            location=location,
            max_results=max_results,
            **options,  # type: ignore[arg-type]
        )

    async def get_detail(self, request: ProviderDetailRequest) -> JobDetail | None:
        return await self.detail_fetcher(request)

    async def resolve_detail_cache_identity(
        self,
        request: ProviderDetailRequest,
    ) -> DetailCacheIdentity | None:
        if self.detail_identity_resolver is not None:
            return await self.detail_identity_resolver(request)
        return detail_cache_identity_from_urls(
            provider_id=self.provider_id,
            provider_job_id=request.provider_job_id,
            posting_url=request.detail_url,
            final_apply_url=request.external_apply_url,
        )
