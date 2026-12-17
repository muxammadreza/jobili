from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from time import perf_counter
from typing import Annotated, Literal

from fastmcp import Context
from fastmcp.dependencies import CurrentContext, Depends
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult, tool
from pydantic import Field

from jobili.config import settings
from jobili.job_id import make_job_id
from jobili.lifecycle import get_app_runtime
from jobili.models import JobResultItem, JobSearchResult, ProviderFailure, SearchJobsOutput
from jobili.presentation import format_search_text
from jobili.providers.base import ProviderBinding
from jobili.providers.registry import get_provider_bindings
from jobili.providers.response import ProviderOperationError
from jobili.ranking import merge_search_results
from jobili.runtime import JobiliRuntime, schedule_stale_job_prune
from jobili.search_deadline import search_deadline
from jobili.search_query import SearchQuery, SearchSort, parse_search_query, title_matches
from jobili.storage.job_aliases import JobAliasRepository, JobAliasUpsert
from jobili.storage.job_details import JobDetailRepository
from jobili.tool_descriptors import READ_ONLY_OPEN_WORLD_ANNOTATIONS, SEARCH_TOOL_META

log = logging.getLogger(__name__)

ProviderSearchStatus = Literal["live", "empty", "failed", "timed_out"]


@dataclass(frozen=True, slots=True)
class ProviderSearchOutcome:
    provider_id: str
    status: ProviderSearchStatus
    results: list[JobSearchResult]
    elapsed_ms: int
    failure_category: str | None = None


@tool(
    name="search_jobs",
    title="Search Canadian jobs",
    description=(
        "Search Canadian job listings by role, skill, or employer. Returns ordered results with opaque jobId "
        "values for get_job_detail."
    ),
    annotations=READ_ONLY_OPEN_WORLD_ANNOTATIONS,
    meta=SEARCH_TOOL_META,
    output_schema=SearchJobsOutput.model_json_schema(),
)
async def search_jobs(
    query: Annotated[
        str,
        Field(
            min_length=1,
            description=(
                "Job title, role, skill, or employer keywords. Do not include geography; use location instead. "
                'Wrap an exact phrase in double quotes ("data analyst"). Inline operators are also accepted: '
                '`title:"phrase"` (same as title_only=true) and `sort:post` (same as sort="newest").'
            ),
            examples=["research assistant", '"data analyst"', 'title:"research coordinator" sort:post'],
        ),
    ],
    ctx: Context = CurrentContext(),
    runtime: JobiliRuntime = Depends(get_app_runtime),
    location: Annotated[
        str | None,
        Field(
            description=(
                "Optional Canadian geography: city, 'City, Province', province, postal code, or 'Canada'. "
                "This is a search area, not an exact-city filter; nearby municipalities may be returned. "
                "Omit for Canada-wide search."
            ),
            examples=["Vancouver", "Vancouver, BC", "British Columbia", "V5K 0A1", "Canada"],
        ),
    ] = None,
    max_results: Annotated[
        int,
        Field(
            ge=1,
            le=100,
            description="Maximum number of results to return (1-100). Use 5-20 for typical searches.",
            examples=[5, 10, 20],
        ),
    ] = 20,
    sort: Annotated[
        SearchSort | None,
        Field(
            description=(
                "Result order: 'relevance' (default) or 'newest' (most recently posted first). "
                "Overrides an inline sort: operator."
            ),
            examples=["relevance", "newest"],
        ),
    ] = None,
    title_only: Annotated[
        bool | None,
        Field(
            description=(
                "Match only job titles. Every returned title contains each quoted phrase contiguously and every "
                "other keyword. Overrides an inline title: operator. Default false (full-text search)."
            ),
        ),
    ] = None,
) -> ToolResult:
    parsed = parse_search_query(query, sort=sort, title_only=title_only)
    if not parsed.plain_text:
        raise ToolError("query must contain at least one keyword besides search operators.")
    await ctx.info(
        f"search_jobs.start query={query!r} location={location!r} max_results={max_results} "
        f"sort={parsed.sort} title_only={parsed.title_only}"
    )
    log.info(
        "search_jobs_start",
        extra={
            "query": query,
            "location": location,
            "max_results": max_results,
            "sort": parsed.sort,
            "title_only": parsed.title_only,
        },
    )
    search_cache = runtime.search_cache

    async def fill_search(fetch_limit: int) -> SearchJobsOutput:
        schedule_stale_job_prune(runtime, runtime.maintenance_repo)

        outcomes = await _search_providers(runtime, ctx, parsed, location, fetch_limit)
        provider_result_lists = [
            [result for result in outcome.results if not parsed.title_only or title_matches(result.title, parsed)]
            for outcome in outcomes
            if outcome.results
        ]
        failures = [
            (outcome.provider_id, outcome.failure_category or outcome.status)
            for outcome in outcomes
            if outcome.status in {"failed", "timed_out"}
        ]
        successful_provider_ids = [outcome.provider_id for outcome in outcomes if outcome.status in {"live", "empty"}]
        log.info(
            "search_provider_outcomes",
            extra={
                "outcome_count": len(outcomes),
                "live": sum(1 for outcome in outcomes if outcome.status == "live"),
                "empty": sum(1 for outcome in outcomes if outcome.status == "empty"),
                "failed": sum(1 for outcome in outcomes if outcome.status == "failed"),
                "timed_out": sum(1 for outcome in outcomes if outcome.status == "timed_out"),
            },
        )
        results = merge_search_results(provider_result_lists, fetch_limit, query=parsed.plain_text, sort=parsed.sort)

        if not results and failures and not successful_provider_ids:
            raise ToolError("Search is temporarily unavailable. Please retry shortly.")

        items = await _persist_search_results(results, runtime.alias_repo, runtime.detail_repo)
        public_failures = [
            ProviderFailure(provider=provider, reason=_failure_reason(category)) for provider, category in failures
        ]
        return SearchJobsOutput(
            totalResults=len(items),
            results=items,
            providerFailures=public_failures,
            capped=any(len(outcome.results) >= fetch_limit for outcome in outcomes),
        )

    output = await search_cache.get_or_fill(
        parsed.text, location, max_results, fill_search, variant=parsed.cache_variant
    )
    assert isinstance(output, SearchJobsOutput)
    items = output.results
    log.info("search_cache_state", extra=search_cache.metrics())
    await ctx.info(f"search_jobs.done total_results={len(items)}")
    log.info("search_jobs_done", extra={"total_results": len(items)})
    return _tool_result(items, query, location, output=output)


def _failure_reason(category: str) -> Literal["timeout", "unavailable", "rate_limited", "error"]:
    if category == "timeout":
        return "timeout"
    if category == "rate_limited":
        return "rate_limited"
    if category in {"challenge", "retryable_upstream", "unavailable"}:
        return "unavailable"
    return "error"


def _tool_result(
    items: list[JobResultItem], query: str, location: str | None, *, output: SearchJobsOutput | None = None
) -> ToolResult:
    output = output or SearchJobsOutput(totalResults=len(items), results=items, capped=False)
    return ToolResult(
        content=format_search_text(items, query, location),
        structured_content=output.model_dump(mode="json", exclude_none=True),
    )


async def _search_providers(
    runtime: JobiliRuntime,
    ctx: Context,
    query: SearchQuery | str,
    location: str | None,
    max_results: int,
) -> list[ProviderSearchOutcome]:
    if isinstance(query, str):
        query = parse_search_query(query)
    providers = get_provider_bindings(runtime)
    raw_outcomes = await asyncio.gather(
        *(_search_one_provider(runtime, ctx, provider, query, location, max_results) for provider in providers),
        return_exceptions=True,
    )

    outcomes: list[ProviderSearchOutcome] = []
    for provider, raw_outcome in zip(providers, raw_outcomes, strict=True):
        if isinstance(raw_outcome, ProviderSearchOutcome):
            outcomes.append(raw_outcome)
            continue

        failure_category = type(raw_outcome).__name__ if isinstance(raw_outcome, BaseException) else "unexpected"
        if settings.dev_fail_loud:
            raise ToolError(f"{provider.provider_id} search failed before outcome: {failure_category}")
        await ctx.warning(f"search_jobs.provider_failed provider={provider.provider_id} category={failure_category}")
        log.warning(
            "job search provider task failed before producing an outcome",
            extra={"provider_id": provider.provider_id, "failure_category": failure_category},
        )
        outcomes.append(ProviderSearchOutcome(provider.provider_id, "failed", [], 0, failure_category))

    return outcomes


async def _search_one_provider(
    runtime: JobiliRuntime,
    ctx: Context,
    provider: ProviderBinding,
    query: SearchQuery,
    location: str | None,
    max_results: int,
) -> ProviderSearchOutcome:
    started_at = perf_counter()
    provider_id = provider.provider_id
    log.info("search_provider_start", extra={"provider_id": provider_id, "requested": max_results})
    budget_seconds = min(
        float(settings.jobili_search_provider_budget_seconds),
        float(settings.jobili_search_tool_budget_seconds),
    )
    try:
        with search_deadline(budget_seconds):
            async with asyncio.timeout(budget_seconds):
                await runtime.wait_for_provider_routes(provider_id, operation="search")
                options: dict[str, object] = {}
                if query.sort != "relevance":
                    options["sort"] = query.sort
                if query.title_only:
                    options["title_only"] = True
                provider_results = await provider.search(
                    query=query.text,
                    location=location,
                    max_results=max_results,
                    **options,  # type: ignore[arg-type]
                )
        elapsed_ms = int((perf_counter() - started_at) * 1000)
        status: ProviderSearchStatus = "live" if provider_results else "empty"
        log.info(
            "search_provider_success",
            extra={
                "provider_id": provider_id,
                "status": status,
                "result_count": len(provider_results),
                "elapsed_ms": elapsed_ms,
            },
        )
        return ProviderSearchOutcome(
            provider_id=provider_id, status=status, results=provider_results, elapsed_ms=elapsed_ms
        )
    except TimeoutError:
        elapsed_ms = int((perf_counter() - started_at) * 1000)
        await ctx.warning(f"search_jobs.provider_timeout provider={provider_id}")
        log.warning("job search provider timed out", extra={"provider_id": provider_id, "elapsed_ms": elapsed_ms})
        return ProviderSearchOutcome(provider_id, "timed_out", [], elapsed_ms, "timeout")
    except ProviderOperationError as exc:
        elapsed_ms = int((perf_counter() - started_at) * 1000)
        await ctx.warning(f"search_jobs.provider_unavailable provider={provider_id} category={exc.kind.value}")
        log.warning(
            "job search provider temporarily unavailable",
            extra={"provider_id": provider_id, "failure_category": exc.kind.value, "elapsed_ms": elapsed_ms},
            exc_info=True,
        )
        return ProviderSearchOutcome(provider_id, "failed", [], elapsed_ms, exc.kind.value)
    except Exception as exc:
        elapsed_ms = int((perf_counter() - started_at) * 1000)
        log.warning(
            "unexpected job search provider failure",
            extra={"provider_id": provider_id, "elapsed_ms": elapsed_ms},
            exc_info=True,
        )
        if settings.dev_fail_loud:
            raise ToolError(f"{provider_id} search failed: {type(exc).__name__}") from exc
        return ProviderSearchOutcome(provider_id, "failed", [], elapsed_ms, "unexpected")


async def _persist_search_results(
    results: list[JobSearchResult],
    alias_repo: JobAliasRepository,
    detail_repo: JobDetailRepository,
) -> list[JobResultItem]:
    # One batched write per repository: Async-TinyDB rewrites the whole JSON file on every write,
    # so per-result upserts made a 100-result search spend ~15 s persisting.
    opaque_ids = await alias_repo.upsert_many_from_search(
        [
            JobAliasUpsert(
                opaque_id=make_job_id(result.provider_id, result.provider_job_id),
                provider_id=result.provider_id,
                provider_job_id=result.provider_job_id,
                source_url=result.source_url,
                detail_url=result.detail_url,
                provider_apply_url=result.provider_apply_url,
                external_apply_url=result.external_apply_url,
            )
            for result in results
        ]
    )
    await detail_repo.upsert_many_from_search(list(zip(opaque_ids, results, strict=True)))

    items: list[JobResultItem] = []
    for opaque_id, result in zip(opaque_ids, results, strict=True):
        items.append(
            JobResultItem(
                jobId=opaque_id,
                title=result.title,
                employer=result.employer,
                location=result.location,
                salary=result.salary,
                postingDate=str(result.posting_date) if result.posting_date else None,
                postingUrl=result.posting_url,
                closingDate=str(result.closing_date) if result.closing_date else None,
                employmentTypes=result.employment_types,
                employmentTerm=result.employment_term,
                workArrangement=result.work_arrangement,
                workHours=result.work_hours,
                snippet=result.snippet or None,
                applyUrl=result.apply_url or None,
            )
        )
    return items
