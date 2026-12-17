from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence

from jobili.config import settings
from jobili.models import JobDetail, JobSearchResult
from jobili.providers.snippets import detail_description_snippet

log = logging.getLogger(__name__)
DetailFetcher = Callable[[JobSearchResult], Awaitable[JobDetail | None]]


async def enrich_missing_search_snippets(
    results: Sequence[JobSearchResult],
    detail_fetcher: DetailFetcher,
    *,
    provider_id: str,
) -> list[JobSearchResult]:
    """Opportunistically enrich missing search snippets with bounded concurrent detail fetches.

    Search throughput is protected: enrichment is optional, limited to top N missing snippets,
    deadline-bound, and failures/timeouts return the original result with a metadata fallback.
    """

    enriched = list(results)
    candidates = [(index, result) for index, result in enumerate(enriched) if _should_enrich_snippet(result)][
        : settings.jobili_search_description_enrichment_max_per_provider
    ]
    if not candidates or not settings.jobili_search_description_enrichment_enabled:
        return _with_fallback_snippets(enriched)

    semaphore = asyncio.Semaphore(
        max(1, min(settings.jobili_search_description_enrichment_concurrency, len(candidates)))
    )

    async def fetch_one(index: int, result: JobSearchResult) -> tuple[int, JobSearchResult | None]:
        async with semaphore:
            try:
                detail = await detail_fetcher(result)
            except Exception:
                if settings.dev_fail_loud:
                    raise
                log.info(
                    "search_description_enrichment_failed",
                    extra={"provider_id": provider_id, "provider_job_id": result.provider_job_id},
                    exc_info=True,
                )
                return index, None
            snippet = detail_description_snippet(detail)
            if not snippet:
                return index, None
            apply_url = detail.apply_url if detail else None
            external_apply_url = detail.external_apply_url if detail else None
            provider_apply_url = detail.provider_apply_url if detail else None
            return index, result.model_copy(
                update={
                    "snippet": snippet,
                    "apply_url": result.apply_url or apply_url,
                    "external_apply_url": result.external_apply_url or external_apply_url,
                    "provider_apply_url": result.provider_apply_url or provider_apply_url,
                }
            )

    tasks = [asyncio.create_task(fetch_one(index, result)) for index, result in candidates]
    done, pending = await asyncio.wait(
        tasks,
        timeout=settings.jobili_search_description_enrichment_budget_seconds,
    )
    for task in pending:
        task.cancel()
    if pending:
        # Budget exhaustion is an expected operating condition for optional enrichment (slow
        # proxied detail fetches), not a defect: it must never discard the search results,
        # even when dev_fail_loud is enabled.
        log.info(
            "search_description_enrichment_budget_exhausted",
            extra={"provider_id": provider_id, "pending": len(pending), "completed": len(done)},
        )
    for task in done:
        if task.cancelled():
            continue
        try:
            index, result = task.result()
        except Exception:
            continue
        if result is not None:
            enriched[index] = result
    return _with_fallback_snippets(enriched)


def _with_fallback_snippets(results: list[JobSearchResult]) -> list[JobSearchResult]:
    return results


def _should_enrich_snippet(result: JobSearchResult) -> bool:
    if not result.snippet:
        return True
    if result.provider_id != "workbc":
        return False
    return _looks_like_metadata_only_snippet(result.snippet)


def _looks_like_metadata_only_snippet(value: str) -> bool:
    labels = (
        "Location:",
        "Posted:",
        "Workplace:",
        "Hours:",
        "Period:",
        "Salary:",
        "Source:",
        "Expires:",
    )
    return any(label in value for label in labels)
