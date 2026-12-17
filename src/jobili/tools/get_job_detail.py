from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from time import perf_counter
from typing import Annotated

from fastmcp import Context
from fastmcp.dependencies import CurrentContext, Depends
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult, tool
from pydantic import Field

from jobili.async_utils import gather_limited_ordered
from jobili.config import settings
from jobili.detail_completeness import has_linked_description, is_summary_only, with_linked_description
from jobili.job_id import resolve_job_id
from jobili.lifecycle import get_app_runtime
from jobili.models import JobDetail, JobDetailFailure, JobDetailOutput, JobDetailsOutput, JobDetailStatus
from jobili.presentation import detail_to_output, format_details_text, safe_public_apply_url
from jobili.providers.base import ProviderBinding, ProviderBindingError, ProviderDetailRequest
from jobili.providers.policy import provider_policy
from jobili.providers.registry import get_provider_binding
from jobili.providers.response import ProviderOperationError, ProviderResponseKind
from jobili.runtime import JobiliRuntime
from jobili.storage.job_aliases import JobAlias, JobAliasRepository, JobAliasUpsert
from jobili.storage.job_details import JobDetailRepository
from jobili.tool_descriptors import DETAIL_TOOL_META, READ_ONLY_OPEN_WORLD_ANNOTATIONS
from jobili.tools.posting_page import read_posting_text

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class FetchDetailRequest:
    runtime: JobiliRuntime
    ctx: Context
    job_id: str
    provider_id: str
    provider_job_id: str
    provider_request: ProviderDetailRequest
    detail_repo: JobDetailRepository
    # Loop time by which this item must finish (route wait and fetch included), so an item never
    # outlives its caller's per-call timeout.
    deadline: float | None = None


@tool(
    name="get_job_detail",
    title="Get job details",
    description=(
        "Get full details for one to five jobs using exact jobId values returned by search_jobs. Batch requests "
        "may return successful results alongside per-job failures."
    ),
    annotations=READ_ONLY_OPEN_WORLD_ANNOTATIONS,
    meta=DETAIL_TOOL_META,
    output_schema=JobDetailsOutput.model_json_schema(),
)
async def get_job_detail(
    job_ids: Annotated[
        list[Annotated[str, Field(min_length=1)]],
        Field(
            min_length=1,
            max_length=5,
            description="One to five exact opaque jobId values returned by search_jobs. Do not invent or derive IDs.",
            examples=[["j_0MlGCOumFtYa9kaJiy4KkA"], ["j_LBUyrKCqz9hy9iKpYFTzZQ"]],
        ),
    ],
    ctx: Context = CurrentContext(),
    runtime: JobiliRuntime = Depends(get_app_runtime),
) -> ToolResult:
    normalized_job_ids = _normalize_job_ids(job_ids)
    await ctx.info(
        f"get_job_detail.start total_ids={len(normalized_job_ids)}",
        extra={"request_id": ctx.request_id, "job_count": len(normalized_job_ids)},
    )
    log.info("get_job_detail_start", extra={"job_count": len(normalized_job_ids)})

    outputs, failures = await _fetch_detail_outputs(
        runtime,
        ctx,
        runtime.alias_repo,
        runtime.detail_repo,
        normalized_job_ids,
    )
    await ctx.info(
        f"get_job_detail.done total_results={len(outputs)} failed_results={len(failures)}",
        extra={
            "request_id": ctx.request_id,
            "total_results": len(outputs),
            "failed_results": len(failures),
        },
    )
    log.info(
        "get_job_detail_done",
        extra={"total_results": len(outputs), "failed_results": len(failures)},
    )
    return _tool_result(normalized_job_ids, outputs, failures)


def _normalize_job_ids(job_ids: list[str]) -> list[str]:
    cleaned = [value.strip() for value in job_ids]
    if not cleaned or any(not value for value in cleaned):
        raise ToolError("Pass one to five job_ids returned by search_jobs.")

    max_ids = settings.jobili_get_detail_max_ids
    if len(cleaned) > max_ids:
        raise ToolError(f"get_job_detail accepts at most {max_ids} job_ids per call.")
    return cleaned


async def _fetch_detail_outputs(
    runtime: JobiliRuntime,
    ctx: Context,
    alias_repo: JobAliasRepository,
    detail_repo: JobDetailRepository,
    job_ids: list[str],
) -> tuple[list[JobDetailOutput], list[JobDetailFailure]]:
    async def fetch_one(job_id: str) -> JobDetailOutput:
        return await _get_one_detail_output(runtime, ctx, alias_repo, detail_repo, job_id)

    results = await gather_limited_ordered(
        job_ids,
        fetch_one,
        concurrency=settings.jobili_detail_fetch_concurrency,
        return_exceptions=True,
    )

    outputs: list[JobDetailOutput] = []
    failures: list[JobDetailFailure] = []
    for job_id, result in zip(job_ids, results, strict=True):
        if isinstance(result, JobDetailOutput):
            outputs.append(result)
        elif isinstance(result, Exception):
            message = _public_batch_failure_message(result)
            failures.append(JobDetailFailure(jobId=job_id, message=message))
            await ctx.warning(
                f"get_job_detail.batch_item_failed job_id={job_id} message={message}",
                extra={"request_id": ctx.request_id, "job_id": job_id},
            )
            log.warning(
                "get_job_detail_batch_item_failed",
                extra={"job_id": job_id, "error_type": type(result).__name__},
            )
        elif isinstance(result, BaseException):
            raise result

    log.info(
        "get_job_detail_batch_outcomes",
        extra={"requested": len(job_ids), "succeeded": len(outputs), "failed": len(failures)},
    )
    return outputs, failures


def _public_batch_failure_message(exc: Exception) -> str:
    if isinstance(exc, ToolError):
        return str(exc)
    return "Job detail is temporarily unavailable. Retry shortly."


async def _get_one_detail_output(
    runtime: JobiliRuntime,
    ctx: Context,
    alias_repo: JobAliasRepository,
    detail_repo: JobDetailRepository,
    job_id: str,
) -> JobDetailOutput:
    started_at = perf_counter()
    deadline = asyncio.get_running_loop().time() + settings.jobili_detail_item_budget_seconds
    await ctx.info(
        f"get_job_detail.item_start job_id={job_id}",
        extra={"request_id": ctx.request_id, "job_id": job_id},
    )
    resolved = await resolve_job_id(job_id, alias_repo=alias_repo)
    if resolved is None:
        raise ToolError("Invalid or expired job ID. Use search_jobs to get fresh job IDs.")

    provider_id, provider_job_id = resolved
    alias = await alias_repo.get(job_id)
    provider_request = _provider_detail_request(provider_job_id, alias)
    candidate_identity = await detail_repo.get_fresh_full_identity(job_id)
    expected_identity = None
    miss_reason = "no_fresh_identity"

    if candidate_identity is not None:
        # Cache validation is local (the identity comes from the stored posting and applicant
        # URLs), so a hit never waits for a provider route and never spends provider quota.
        binding = _provider_binding(runtime, provider_id)
        expected_identity = await binding.resolve_detail_cache_identity(provider_request)
        if expected_identity is None:
            miss_reason = "validator_unavailable"
        else:
            provider_request = replace(provider_request, external_apply_url=expected_identity.final_apply_url)
            if candidate_identity.posting_url != expected_identity.posting_url:
                miss_reason = "posting_url_changed"
            elif candidate_identity.final_apply_url != expected_identity.final_apply_url:
                miss_reason = "final_apply_url_changed"
            elif candidate_identity != expected_identity:
                miss_reason = "identity_changed"
            else:
                cached_detail = await detail_repo.get_fresh_full(job_id, expected_identity)
                if cached_detail is not None and _is_summary(cached_detail):
                    # Cached before summaries were told apart from job text: the provider's answer
                    # stands, but the linked posting page is read again for the description.
                    log.info(
                        "get_job_detail_cache_summary_only",
                        extra={"job_id": job_id, "provider_id": provider_id},
                    )
                    return await _summary_detail_output(
                        runtime,
                        detail_repo,
                        job_id,
                        _detail_with_required_apply_url(cached_detail),
                        deadline=deadline,
                    )
                if cached_detail is not None:
                    elapsed_ms = int((perf_counter() - started_at) * 1000)
                    await ctx.info(
                        "get_job_detail.cache_hit",
                        extra={"request_id": ctx.request_id, "job_id": job_id},
                    )
                    log.info(
                        "get_job_detail_cache_hit",
                        extra={"job_id": job_id, "provider_id": provider_id, "elapsed_ms": elapsed_ms},
                    )
                    return _detail_output_with_required_apply_url(
                        job_id,
                        cached_detail,
                        status="employer_page" if has_linked_description(cached_detail) else "full",
                    )
                miss_reason = "expired_or_replaced"

    if provider_id == "eluta" and expected_identity is None:
        provider_request = replace(provider_request, external_apply_url=None)

    log.info(
        "get_job_detail_cache_miss",
        extra={"job_id": job_id, "provider_id": provider_id, "reason": miss_reason},
    )

    detail, detail_status = await _fetch_detail(
        FetchDetailRequest(
            runtime=runtime,
            ctx=ctx,
            job_id=job_id,
            provider_id=provider_id,
            provider_job_id=provider_job_id,
            provider_request=provider_request,
            detail_repo=detail_repo,
            deadline=deadline,
        )
    )
    if detail_status != "full":
        if detail_status == "stale_full" and _is_summary(detail):
            detail_status = "summary_only"
        elapsed_ms = int((perf_counter() - started_at) * 1000)
        log.info(
            "get_job_detail_fallback",
            extra={
                "job_id": job_id,
                "provider_id": provider_id,
                "detail_status": detail_status,
                "elapsed_ms": elapsed_ms,
            },
        )
        return _detail_output_with_required_apply_url(job_id, detail, status=detail_status)

    if provider_id == "jobbank":
        listing = await detail_repo.get_any_listing(job_id)
        if listing is not None:
            updates = {
                name: getattr(listing, name)
                for name in ("direct_apply", "posted_on_jobbank")
                if getattr(detail, name) is None and getattr(listing, name) is not None
            }
            if detail.apply_mode is None and updates.get("direct_apply"):
                updates["apply_mode"] = "job_bank"
            detail = detail.model_copy(update=updates)
    detail = _detail_with_required_apply_url(await _resolve_apply_url(runtime, detail))
    if not detail.external_apply_url and provider_policy(provider_id).cache_requires_apply_url:
        # A posting whose applicant link the provider withheld is served, but neither cached nor
        # recorded on the alias: the link may be released later, and a cached copy would hide it.
        log.info(
            "get_job_detail_item_done",
            extra={
                "job_id": job_id,
                "provider_id": provider_id,
                "elapsed_ms": int((perf_counter() - started_at) * 1000),
            },
        )
        return detail_to_output(job_id, detail)
    canonical_job_id = await alias_repo.upsert(
        JobAliasUpsert(
            opaque_id=job_id,
            provider_id=detail.provider_id,
            provider_job_id=detail.provider_job_id,
            source_url=alias.source_url if alias else detail.source_url,
            detail_url=detail.detail_url or (alias.detail_url if alias else None),
            provider_apply_url=detail.provider_apply_url or (alias.provider_apply_url if alias else None),
            external_apply_url=detail.external_apply_url,
        )
    )
    if _is_summary(detail):
        return await _summary_detail_output(runtime, detail_repo, canonical_job_id, detail, deadline=deadline)
    await detail_repo.upsert_full(canonical_job_id, detail, ttl_seconds=settings.jobili_detail_cache_ttl_seconds)

    elapsed_ms = int((perf_counter() - started_at) * 1000)
    log.info(
        "get_job_detail_item_done",
        extra={"job_id": canonical_job_id, "provider_id": provider_id, "elapsed_ms": elapsed_ms},
    )
    return detail_to_output(canonical_job_id, detail)


def _is_summary(detail: JobDetail) -> bool:
    return is_summary_only(detail, min_chars=settings.jobili_detail_min_job_text_chars)


async def _summary_detail_output(
    runtime: JobiliRuntime,
    detail_repo: JobDetailRepository,
    job_id: str,
    detail: JobDetail,
    *,
    deadline: float,
) -> JobDetailOutput:
    """Serve a provider summary with the linked posting page's job text, or as summary_only.

    Only a detail with job text is cached: a summary is served, never stored as a full detail, so
    the next request reads the linked page again instead of returning the summary from the cache.
    """
    started_at = perf_counter()
    loop_now = asyncio.get_running_loop().time()
    # The read starts after the provider fetch, which ends by the item deadline; ending it no
    # later than the fallback budget after that keeps the item inside the caller's call timeout.
    read_deadline = min(loop_now, deadline) + settings.jobili_detail_fallback_budget_seconds
    linked_url = safe_public_apply_url(detail.external_apply_url)
    outcome = "no_linked_url"
    enriched: JobDetail | None = None
    if linked_url is not None:
        read = await read_posting_text(runtime, linked_url, deadline=read_deadline)
        outcome = read.outcome
        if read.text:
            enriched = with_linked_description(detail, read.text)
    log.info(
        "get_job_detail_summary_detail",
        extra={
            "job_id": job_id,
            "provider_id": detail.provider_id,
            "outcome": outcome,
            "detail_status": "employer_page" if enriched is not None else "summary_only",
            "elapsed_ms": int((perf_counter() - started_at) * 1000),
        },
    )
    if enriched is None:
        return detail_to_output(job_id, detail, status="summary_only")
    await detail_repo.upsert_full(job_id, enriched, ttl_seconds=settings.jobili_detail_cache_ttl_seconds)
    return detail_to_output(job_id, enriched, status="employer_page")


async def _resolve_apply_url(runtime: JobiliRuntime, detail: JobDetail) -> JobDetail:
    """Replace a tracking/redirect apply hop with its final employer URL when one is knowable.

    Resolution is best-effort and bounded inside the resolver: any failure keeps the provider's
    URL, so it can never fail or drop the job detail. The resolved URL is what gets stored on
    the alias and in the detail cache, so a cache hit does not repeat the hops.
    """
    resolver = getattr(runtime, "apply_url_resolver", None)
    if resolver is None or not detail.external_apply_url:
        return detail
    try:
        resolution = await resolver.resolve(detail.external_apply_url)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.warning("apply_url_resolution_failed", extra={"provider_id": detail.provider_id}, exc_info=True)
        return detail
    if resolution is None or not resolution.changed:
        return detail
    return detail.model_copy(update={"apply_url": resolution.url, "external_apply_url": resolution.url})


def _detail_with_required_apply_url(detail: JobDetail) -> JobDetail:
    final_apply_url = safe_public_apply_url(detail.external_apply_url)
    if final_apply_url is None:
        if detail.provider_id != "eluta" or detail.description or detail.sections:
            # Other providers legitimately publish postings without a web application link
            # (apply by email, in person, or via the provider's own button); returning the
            # detail with no applyUrl is the honest answer, and "retry shortly" would just make
            # callers repeat a request that cannot change. Eluta's redirect contract yields an
            # applicant URL, except for postings whose link Eluta withholds on every exit; the
            # provider returns those with their full description and no applicant URL.
            return detail.model_copy(update={"apply_url": None, "external_apply_url": detail.external_apply_url})
        raise ToolError("Final application URL is temporarily unavailable. Retry this job detail shortly.")
    return detail.model_copy(
        update={
            "apply_url": final_apply_url,
            "external_apply_url": final_apply_url,
        }
    )


def _detail_output_with_required_apply_url(
    job_id: str,
    detail: JobDetail,
    *,
    status: JobDetailStatus = "full",
) -> JobDetailOutput:
    return detail_to_output(job_id, _detail_with_required_apply_url(detail), status=status)


def _tool_result(
    job_ids: list[str],
    outputs: list[JobDetailOutput],
    failures: list[JobDetailFailure],
) -> ToolResult:
    output = JobDetailsOutput(
        requestedCount=len(job_ids),
        totalResults=len(outputs),
        failedCount=len(failures),
        results=outputs,
        failures=failures,
    )
    content_parts: list[str] = []
    if failures:
        content_parts.append(
            f"Returned {len(outputs)} of {len(job_ids)} requested job details; {len(failures)} failed."
        )
    details_text = format_details_text(outputs)
    if details_text:
        content_parts.append(details_text)
    if failures:
        failure_lines = ["Failed job IDs:"]
        failure_lines.extend(f"- {failure.jobId}: {failure.message}" for failure in failures)
        content_parts.append("\n".join(failure_lines))
    content = "\n\n".join(content_parts)
    return ToolResult(
        content=content,
        structured_content=output.model_dump(mode="json", exclude_none=True),
    )


async def _fetch_detail(request: FetchDetailRequest) -> tuple[JobDetail, JobDetailStatus]:
    try:
        await request.ctx.info(
            f"get_job_detail.fetch_start provider={request.provider_id}",
            extra={
                "request_id": request.ctx.request_id,
                "job_id": request.job_id,
                "provider_id": request.provider_id,
            },
        )
        log.info(
            "get_job_detail_fetch_start",
            extra={
                "job_id": request.job_id,
                "provider_id": request.provider_id,
                "provider_job_id": request.provider_job_id,
            },
        )
        deadline = request.deadline
        if deadline is None:
            deadline = asyncio.get_running_loop().time() + settings.jobili_detail_item_budget_seconds
        async with asyncio.timeout_at(deadline):
            detail = await _fetch_provider_detail(
                request.runtime,
                request.provider_id,
                request.provider_request,
            )
    except ToolError:
        raise
    except ProviderOperationError as exc:
        await request.detail_repo.mark_fetch_error(request.job_id, f"{request.provider_id}: {exc.kind.value}")
        log.warning(
            "job detail provider unavailable",
            extra={
                "job_id": request.job_id,
                "provider_id": request.provider_id,
                "failure_category": exc.kind.value,
            },
        )
        if exc.kind is ProviderResponseKind.NOT_FOUND:
            raise ToolError("Job listing not found — it may have expired. Search for jobs again.") from exc
        fallback = await _detail_fallback(request)
        if fallback is not None:
            return fallback
        raise ToolError("Job detail is temporarily unavailable. Try again later or choose another job.") from exc
    except TimeoutError as exc:
        await request.ctx.warning(
            f"get_job_detail.timeout provider={request.provider_id}",
            extra={
                "request_id": request.ctx.request_id,
                "job_id": request.job_id,
                "provider_id": request.provider_id,
            },
        )
        log.warning(
            "job detail fetch timed out",
            extra={
                "job_id": request.job_id,
                "provider_id": request.provider_id,
                "timeout_seconds": settings.jobili_detail_item_budget_seconds,
            },
        )
        await request.detail_repo.mark_fetch_error(request.job_id, f"{request.provider_id}: detail fetch timed out")
        fallback = await _detail_fallback(request)
        if fallback is not None:
            return fallback
        if settings.dev_fail_loud:
            raise
        raise ToolError("Job detail fetch timed out. Search for jobs again or try a different job.") from exc
    except Exception as exc:
        log.exception("Failed to fetch job detail for %s", request.job_id)
        await request.detail_repo.mark_fetch_error(request.job_id, str(exc))
        fallback = await _detail_fallback(request)
        if fallback is not None:
            return fallback
        if settings.dev_fail_loud:
            raise
        raise ToolError("Job detail fetch failed. Search for jobs again or try a different job.") from exc

    if detail is None:
        await request.detail_repo.mark_fetch_error(request.job_id, f"{request.provider_id}: returned no detail")
        fallback = await _detail_fallback(request)
        if fallback is not None:
            return fallback
        if settings.dev_fail_loud:
            raise ToolError("Provider returned no detail")
        raise ToolError("Job listing not found — it may have expired. Search for jobs again.")
    return detail, "full"


async def _detail_fallback(
    request: FetchDetailRequest,
) -> tuple[JobDetail, JobDetailStatus] | None:
    stale_detail = await request.detail_repo.get_any_full(request.job_id)
    detail = stale_detail
    status: JobDetailStatus = "stale_full"
    if detail is None:
        detail = await request.detail_repo.get_any_listing(request.job_id)
        status = "listing_fallback"
    if detail is None:
        return None

    binding = _provider_binding(request.runtime, request.provider_id)
    if binding.detail_identity_resolver is None:
        return None
    try:
        identity = await binding.resolve_detail_cache_identity(request.provider_request)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.info(
            "get_job_detail_fallback_apply_validation_failed",
            extra={"job_id": request.job_id, "provider_id": request.provider_id},
        )
        return None
    final_apply_url = safe_public_apply_url(identity.final_apply_url) if identity is not None else None
    if final_apply_url is None and status == "listing_fallback":
        return await _employer_page_fallback(request, binding, detail)
    if final_apply_url is None:
        return None

    detail = detail.model_copy(
        update={
            "apply_url": final_apply_url,
            "external_apply_url": final_apply_url,
        }
    )
    if status == "listing_fallback":
        log.info(
            "get_job_detail_listing_fallback",
            extra={"job_id": request.job_id, "provider_id": request.provider_id},
        )
    return detail, status


async def _employer_page_fallback(
    request: FetchDetailRequest,
    binding: ProviderBinding,
    listing: JobDetail,
) -> tuple[JobDetail, JobDetailStatus] | None:
    """Serve the employer's own posting when the provider detail failed and only a listing is held.

    The provider resolves its apply redirect alone (cheaper than a full detail) to the employer or
    ATS posting, which is read through the provider-neutral page path. Without a readable page the
    listing is still served with the resolved applicant URL; None only when nothing resolved.
    """
    resolver = binding.employer_apply_url_resolver
    if resolver is None:
        return None
    read_deadline = asyncio.get_running_loop().time() + settings.jobili_detail_fallback_budget_seconds
    try:
        async with asyncio.timeout_at(read_deadline):
            employer_url = safe_public_apply_url(await resolver(request.provider_request))
            if employer_url is None:
                return None
            text = (await read_posting_text(request.runtime, employer_url, deadline=read_deadline)).text
    except asyncio.CancelledError:
        raise
    except Exception:
        log.info(
            "get_job_detail_employer_fallback_failed",
            extra={"job_id": request.job_id, "provider_id": request.provider_id},
        )
        return None
    update: dict[str, object] = {"apply_url": employer_url, "external_apply_url": employer_url}
    status: JobDetailStatus = "listing_fallback"
    if text:
        listing = with_linked_description(listing, text)
        status = "employer_page"
    log.info(
        "get_job_detail_employer_fallback",
        extra={"job_id": request.job_id, "provider_id": request.provider_id, "detail_status": status},
    )
    return listing.model_copy(update=update), status


def _provider_binding(runtime: JobiliRuntime, provider_id: str) -> ProviderBinding:
    try:
        return get_provider_binding(runtime, provider_id)
    except ProviderBindingError as exc:
        raise ToolError(str(exc)) from exc


def _provider_detail_request(provider_job_id: str, alias: JobAlias | None) -> ProviderDetailRequest:
    return ProviderDetailRequest(
        provider_job_id=provider_job_id,
        detail_url=alias.detail_url if alias else None,
        provider_apply_url=alias.provider_apply_url if alias else None,
        external_apply_url=alias.external_apply_url if alias else None,
    )


async def _fetch_provider_detail(
    runtime: JobiliRuntime,
    provider_id: str,
    request: ProviderDetailRequest,
) -> JobDetail | None:
    await runtime.wait_for_provider_routes(provider_id, operation="detail")
    binding = _provider_binding(runtime, provider_id)

    async def fetch() -> JobDetail | None:
        return await binding.get_detail(request)

    return await runtime.detail_fetch_coalescer.get_or_fetch(
        provider_id=provider_id,
        provider_job_id=request.provider_job_id,
        detail_url=request.detail_url,
        provider_apply_url=request.provider_apply_url,
        external_apply_url=request.external_apply_url,
        factory=fetch,
    )
