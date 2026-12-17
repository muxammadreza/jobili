from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

import aiolimiter
import stamina

from jobili.browser.errors import BrowserTransientError
from jobili.browser.protocol import BrowserClient
from jobili.cache_identity import DetailCacheIdentity, detail_cache_identity_from_urls
from jobili.config import settings
from jobili.egress.qualification import ELUTA_FULL_DETAIL_REQUESTS
from jobili.models import JobDetail, JobSearchResult
from jobili.providers.rate_limits import make_limiter
from jobili.providers.response import ProviderOperationError, ProviderResponseKind
from jobili.proxy import BoundRoute, EgressRouter, ProxyLease, ProxyUnavailableError, RouteRequirement
from jobili.retrieval.protocol import RouteFetchSession, RouteSessionSource
from jobili.retrieval.strategy import RetrievalMetrics, RetrievalStrategy
from jobili.search_deadline import run_within_search_deadline
from jobili.search_query import SearchSort

from .classifier import classify_eluta_response
from .html_search import build_html_search_url, parse_html_search_or_raise
from .http import ElutaHttpClient
from .mapping import ajax_detail_to_job_detail, rss_item_to_result
from .models import ElutaAjaxDetail
from .parsers import parse_ajax_detail_html, parse_opensearch
from .retry import classify_eluta_retry, sanitize_eluta_retry
from .urls import (
    build_opensearch_url,
    detail_url_from_provider_job_id,
    external_applicant_url,
    to_ajax_detail_url,
)
from .urls import provider_apply_url as build_provider_apply_url

log = logging.getLogger(__name__)

# Distinct exits whose apply redirect must stay on Eluta before a posting's applicant link counts
# as withheld by Eluta rather than gated on the exit.
_WITHHELD_LINK_EXITS = 3


@dataclass(slots=True)
class _DetailProgress:
    """What one detail operation already holds across its attempts on different exits."""

    parsed: ElutaAjaxDetail | None = None
    detail_ms: float = 0.0
    # Exits whose apply redirect stayed on Eluta for this posting.
    gated_redirect_exits: set[str] = field(default_factory=set)

    def applicant_link_withheld(self) -> bool:
        """The detail parsed, but distinct exits all saw the redirect stay on Eluta.

        Eluta sandboxes some postings' /direct/i link on every exit while the same exits resolve
        other postings' links in the same seconds: an exit-level gate would not be this selective,
        and our exit budgets keep exits under Eluta's quota. Retrying such a posting only spends
        quota and ends the item in a failure, so it is served without an applicant URL instead.
        """
        return self.parsed is not None and len(self.gated_redirect_exits) >= _WITHHELD_LINK_EXITS

    def requests_needed(self, known_external_apply_url: str | None) -> int:
        """Eluta origin requests the next attempt makes, which it reserves from the exit budget."""
        needed = ELUTA_FULL_DETAIL_REQUESTS
        if self.parsed is not None:
            needed -= 1
        if known_external_apply_url is not None:
            needed -= 1
        return max(needed, 1)


ElutaSearchSource = Literal["opensearch", "html"]


class ElutaProvider:
    """Eluta search (OpenSearch RSS, or the ``/search`` HTML listing) and full detail.

    Full detail is one route-affine transaction - the Ajax detail and the ``/direct/i`` apply
    redirect on the same exit - served by ``detail_sessions``: the HTTP-first runtime passes its
    ``HttpRouteSessionClient``; without it the BrowserOxide client's native route sessions serve it
    (the legacy path, ``JOBILI_ELUTA_RETRIEVAL=browser``). Neither path renders: every Eluta
    failure that reaches a usable exit is an exit-level answer (sandbox, quota, 403/429), which a
    renderer cannot legitimately turn into a page, so there is no per-request browser fallback.
    """

    def __init__(
        self,
        browser: BrowserClient,
        *,
        router: EgressRouter,
        search_requirement: RouteRequirement,
        detail_requirement: RouteRequirement,
        http: ElutaHttpClient | None = None,
        search_limiter: aiolimiter.AsyncLimiter | None = None,
        detail_limiter: aiolimiter.AsyncLimiter | None = None,
        origin_limiter: aiolimiter.AsyncLimiter | None = None,
        detail_sessions: RouteSessionSource | None = None,
        search_source: ElutaSearchSource = "opensearch",
        search_html_fallback: bool = False,
        retrieval_metrics: RetrievalMetrics | None = None,
    ) -> None:
        self.browser = browser
        self._detail_sessions: RouteSessionSource = detail_sessions if detail_sessions is not None else browser
        self.detail_strategy = RetrievalStrategy.HTTP if detail_sessions is not None else RetrievalStrategy.BROWSER
        self._search_source: ElutaSearchSource = search_source
        self._search_html_fallback = search_html_fallback
        self._retrieval_metrics = retrieval_metrics if retrieval_metrics is not None else RetrievalMetrics()
        self._search_html_fallbacks = 0
        # Ceiling on Eluta origin requests (Ajax detail, apply redirect) across every exit, shared
        # with full-detail qualification.
        self._origin_limiter = origin_limiter
        self._router = router
        self._proxy_pool = router.pool
        self._search_requirement = search_requirement
        self._detail_requirement = detail_requirement
        self.http = http or ElutaHttpClient(proxy_pool=self._proxy_pool)
        self._search_limiter = search_limiter or make_limiter(
            settings.jobili_eluta_search_rate_limit_calls,
            settings.jobili_eluta_search_rate_limit_period_seconds,
        )
        self._detail_limiter = detail_limiter or make_limiter(
            settings.jobili_eluta_detail_rate_limit_calls,
            settings.jobili_eluta_detail_rate_limit_period_seconds,
        )
        self._detail_semaphore = asyncio.Semaphore(settings.jobili_eluta_detail_concurrency)
        self._full_detail_attempts = 0
        self._full_detail_successes = 0
        self._full_detail_transport_failures = 0
        self._full_detail_reputation_failures = 0
        self._full_detail_contract_drift = 0
        self._apply_redirect_successes = 0
        self._apply_redirect_failures = 0

    async def search(
        self,
        query: str,
        location: str | None = None,
        max_results: int = 20,
        *,
        sort: SearchSort = "relevance",
        title_only: bool = False,
    ) -> list[JobSearchResult]:
        if self._search_source == "html":
            return await self._search_html(query, location, max_results, sort=sort, title_only=title_only)
        try:
            return await self._search_opensearch(query, location, max_results, sort=sort, title_only=title_only)
        except ProviderOperationError as exc:
            # Only a feed whose payload stopped matching the RSS contract falls back. A challenge,
            # quota or rate limit is an answer about the exit or the query, and asking the HTML
            # listing instead would only spend the same exits' quota a second time.
            if not self._search_html_fallback or exc.kind is not ProviderResponseKind.CONTRACT_DRIFT:
                raise
            self._search_html_fallbacks += 1
            log.warning("eluta_search_html_fallback", extra={"reason": exc.reason})
            return await self._search_html(query, location, max_results, sort=sort, title_only=title_only)

    async def _search_opensearch(
        self,
        query: str,
        location: str | None,
        max_results: int,
        *,
        sort: SearchSort,
        title_only: bool,
    ) -> list[JobSearchResult]:
        results: list[JobSearchResult] = []
        page_number = 1

        while len(results) < max_results:
            url = build_opensearch_url(query, location, page_number, sort=sort, title_only=title_only)
            try:
                fetch = self._fetch_search_page_with_failover(
                    url, page_number=page_number, parse=parse_opensearch, strategy=RetrievalStrategy.API
                )
                if page_number == 1:
                    parsed_page = await fetch
                else:
                    later_page = await run_within_search_deadline(fetch)
                    if later_page is None:
                        log.info(
                            "eluta_search_partial",
                            extra={"pages": page_number - 1, "result_count": len(results), "reason": "search budget"},
                        )
                        break
                    parsed_page = later_page
            except Exception:
                if not results:
                    raise
                log.warning(
                    "eluta_search_later_page_failed",
                    extra={"page_number": page_number, "partial_result_count": len(results)},
                    exc_info=True,
                )
                break
            if not parsed_page.items:
                break

            for item in parsed_page.items:
                results.append(rss_item_to_result(item))
                if len(results) >= max_results:
                    break

            last_item_index = parsed_page.start_index + len(parsed_page.items) - 1
            if last_item_index >= parsed_page.total_results:
                break
            page_number += 1

        return results

    async def _search_html(
        self,
        query: str,
        location: str | None,
        max_results: int,
        *,
        sort: SearchSort,
        title_only: bool,
    ) -> list[JobSearchResult]:
        """The ``/search`` listing, page by page through its own pager link (salaries, no dates)."""
        results: list[JobSearchResult] = []
        seen: set[str] = set()
        page_number = 1
        url: str | None = build_html_search_url(query, location, page=1, sort=sort, title_only=title_only)
        while url is not None and len(results) < max_results:
            try:
                fetch = self._fetch_search_page_with_failover(
                    url, page_number=page_number, parse=parse_html_search_or_raise, strategy=RetrievalStrategy.HTTP
                )
                if page_number == 1:
                    page = await fetch
                else:
                    later_page = await run_within_search_deadline(fetch)
                    if later_page is None:
                        log.info(
                            "eluta_search_partial",
                            extra={"pages": page_number - 1, "result_count": len(results), "reason": "search budget"},
                        )
                        break
                    page = later_page
            except Exception:
                if not results:
                    raise
                log.warning(
                    "eluta_search_later_page_failed",
                    extra={"page_number": page_number, "partial_result_count": len(results)},
                    exc_info=True,
                )
                break
            fresh = [item for item in page.items if item.provider_job_id not in seen]
            if not fresh:
                break
            for item in fresh:
                seen.add(item.provider_job_id)
                results.append(item)
                if len(results) >= max_results:
                    break
            url = page.next_url
            page_number += 1
        return results

    async def _fetch_search_page_with_failover[PageT](
        self,
        url: str,
        *,
        page_number: int,
        parse: Callable[[str], PageT],
        strategy: RetrievalStrategy,
    ) -> PageT:
        attempted_route_ids: set[str] = set()
        attempted_exit_ips: set[str] = set()
        last_provider_error: ProviderOperationError | None = None
        try:
            async for attempt in stamina.retry_context(
                on=classify_eluta_retry,
                attempts=settings.jobili_eluta_search_max_attempts,
                timeout=settings.jobili_eluta_search_retry_timeout_seconds,
            ):
                with attempt:
                    route = await self._bind_untried_route(
                        route_requirement=self._search_requirement,
                        operation_key=f"search:{page_number}:{url}",
                        attempted_route_ids=attempted_route_ids,
                        attempted_exit_ips=attempted_exit_ips,
                    )
                    started = time.monotonic()
                    try:
                        async with self._search_limiter:
                            response = await self.http.get(
                                url,
                                route=route,
                                timeout_seconds=settings.jobili_search_provider_budget_seconds,
                                capability=self._search_requirement.capability,
                                reputation_capabilities=(
                                    self._search_requirement.capability,
                                    self._detail_requirement.capability,
                                ),
                                capability_ttl_seconds=settings.jobili_route_qualification_ttl_seconds,
                                capability_cooldown_seconds=(
                                    settings.jobili_route_qualification_reputation_cooldown_seconds
                                ),
                            )
                        classification = classify_eluta_response(response)
                        if classification.kind is not ProviderResponseKind.OK:
                            raise ProviderOperationError(
                                provider_id="eluta",
                                operation="search",
                                kind=classification.kind,
                                reason=classification.reason or "Eluta search request was unavailable",
                                retry_after_seconds=classification.retry_after_seconds,
                            )
                        parsed_page = parse(response.html)
                        self._retrieval_metrics.record(
                            "eluta", "search", strategy, "ok", latency_ms=(time.monotonic() - started) * 1000
                        )
                        return parsed_page
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        self._retrieval_metrics.record("eluta", "search", strategy, _outcome_label(exc))
                        if isinstance(exc, ProviderOperationError):
                            last_provider_error = exc
                        self._record_reputation_exit_failure(route, exc, attempted_exit_ips)
                        self._log_attempt_failure("search", attempt.num, route, exc)
                        raise
                    finally:
                        await route.release()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if isinstance(exc, ProxyUnavailableError) and last_provider_error is not None:
                self._log_final_failure("search", last_provider_error)
                raise last_provider_error from exc
            self._log_final_failure("search", exc)
            raise
        raise RuntimeError("Stamina retry context exited without a result")

    async def resolve_detail_cache_identity(
        self,
        provider_job_id: str,
        *,
        detail_url: str | None = None,
        provider_apply_url: str | None = None,
        external_apply_url: str | None = None,
    ) -> DetailCacheIdentity | None:
        del provider_apply_url
        authoritative_url = detail_url or detail_url_from_provider_job_id(provider_job_id)
        validated_external = external_applicant_url(external_apply_url) if external_apply_url else None
        if not authoritative_url or validated_external is None:
            return None
        return detail_cache_identity_from_urls(
            provider_id="eluta",
            provider_job_id=provider_job_id,
            posting_url=authoritative_url,
            final_apply_url=validated_external,
        )

    async def get_detail(
        self,
        provider_job_id: str,
        *,
        detail_url: str | None = None,
        provider_apply_url: str | None = None,
        external_apply_url: str | None = None,
    ) -> JobDetail | None:
        authoritative_url = detail_url or detail_url_from_provider_job_id(provider_job_id)
        if not authoritative_url:
            return None
        ajax_url = to_ajax_detail_url(authoritative_url)
        known_external = external_applicant_url(external_apply_url) if external_apply_url else None
        if external_apply_url is not None and known_external is None:
            raise ProviderOperationError(
                provider_id="eluta",
                operation="apply",
                kind=ProviderResponseKind.CONTRACT_DRIFT,
                reason="Provided applicant URL is not a valid external HTTP(S) URL",
            )

        attempted_route_ids: set[str] = set()
        attempted_exit_ips: set[str] = set()
        last_provider_error: ProviderOperationError | None = None
        progress = _DetailProgress()
        # Waiting for an exit (one back from cooldown or re-qualification, or with budget left)
        # shares the retry budget, so the provider stays bounded without a caller deadline.
        route_wait_deadline = asyncio.get_running_loop().time() + settings.jobili_eluta_detail_retry_timeout_seconds
        async with self._detail_semaphore:
            try:
                async for attempt in stamina.retry_context(
                    on=classify_eluta_retry,
                    attempts=settings.jobili_eluta_detail_max_attempts,
                    timeout=settings.jobili_eluta_detail_retry_timeout_seconds,
                ):
                    with attempt:
                        route = await self._bind_untried_route(
                            route_requirement=self._detail_requirement,
                            operation_key=f"detail:{provider_job_id}",
                            attempted_route_ids=attempted_route_ids,
                            attempted_exit_ips=attempted_exit_ips,
                            wait_deadline=route_wait_deadline,
                            exit_cost=progress.requests_needed(known_external),
                        )
                        try:
                            async with self._detail_limiter:
                                parsed, direct_apply_url, resolved_apply_url = await self._execute_full_detail_attempt(
                                    provider_job_id,
                                    ajax_url,
                                    route=route,
                                    provider_apply_url=provider_apply_url,
                                    known_external_apply_url=known_external,
                                    attempt_number=attempt.num,
                                    progress=progress,
                                )
                            return ajax_detail_to_job_detail(
                                parsed,
                                provider_job_id=provider_job_id,
                                detail_url=authoritative_url,
                                direct_apply_url=direct_apply_url,
                                resolved_apply_url=resolved_apply_url,
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            if isinstance(exc, ProviderOperationError):
                                last_provider_error = exc
                            self._record_reputation_exit_failure(route, exc, attempted_exit_ips)
                            self._log_attempt_failure("detail", attempt.num, route, exc)
                            if progress.applicant_link_withheld() and progress.parsed is not None:
                                log.warning(
                                    "eluta_applicant_link_withheld",
                                    extra={"gated_exits": len(progress.gated_redirect_exits)},
                                )
                                return ajax_detail_to_job_detail(
                                    progress.parsed,
                                    provider_job_id=provider_job_id,
                                    detail_url=authoritative_url,
                                    direct_apply_url=(
                                        provider_apply_url
                                        or progress.parsed.provider_apply_url
                                        or build_provider_apply_url(
                                            progress.parsed.provider_job_id or provider_job_id
                                        )
                                    ),
                                    resolved_apply_url=None,
                                )
                            raise
                        finally:
                            await route.release()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if isinstance(exc, ProxyUnavailableError) and last_provider_error is not None:
                    self._log_final_failure("detail", last_provider_error)
                    raise last_provider_error from exc
                self._log_final_failure("detail", exc)
                raise
        raise RuntimeError("Stamina retry context exited without a detail result")

    async def resolve_employer_apply_url(
        self,
        provider_job_id: str,
        *,
        provider_apply_url: str | None = None,
    ) -> str | None:
        """Resolve only the posting's /direct/i redirect to the employer or ATS posting URL.

        The fallback when a full detail could not be served: one origin request on an exit with
        budget left, instead of the two a full detail costs. None when no exit resolves it.
        """
        direct_apply_url = provider_apply_url or build_provider_apply_url(provider_job_id)
        if not direct_apply_url:
            return None
        attempted_route_ids: set[str] = set()
        attempted_exit_ips: set[str] = set()
        for attempt_number in (1, 2):
            try:
                route = await self._bind_untried_route(
                    route_requirement=self._detail_requirement,
                    operation_key=f"employer-apply:{provider_job_id}",
                    attempted_route_ids=attempted_route_ids,
                    attempted_exit_ips=attempted_exit_ips,
                    wait_deadline=asyncio.get_running_loop().time() + settings.jobili_detail_fallback_budget_seconds,
                    exit_cost=1,
                )
            except ProxyUnavailableError:
                return None
            try:
                lease = await self._proxy_pool.lease_request(route, requirement=self._detail_requirement)
                try:
                    await self._origin_request()
                    async with self._detail_sessions.route_session(lease.endpoint) as session:
                        redirect = await session.resolve_redirect(direct_apply_url)
                    resolved = external_applicant_url(redirect.final_url)
                    if resolved is not None:
                        self._log_full_detail_stage(
                            lease.endpoint, "employer_apply", "success", latency_ms=redirect.duration_ms
                        )
                        return resolved
                    await lease.mark_capability_failure(
                        self._detail_requirement.capability,
                        cooldown_seconds=settings.jobili_route_qualification_reputation_cooldown_seconds,
                    )
                    self._log_full_detail_stage(
                        lease.endpoint, "employer_apply", "reputation_failure", attempt_number=attempt_number
                    )
                except BrowserTransientError:
                    await lease.mark_capability_transport_failure(
                        self._detail_requirement.capability,
                        cooldown_seconds=settings.jobili_proxy_cooldown_seconds,
                    )
                    self._log_full_detail_stage(
                        lease.endpoint, "employer_apply", "transport_failure", attempt_number=attempt_number
                    )
                finally:
                    await lease.release()
            finally:
                await route.release()
        return None

    async def _origin_request(self) -> None:
        if self._origin_limiter is not None:
            await self._origin_limiter.acquire()

    async def _execute_full_detail_attempt(
        self,
        provider_job_id: str,
        ajax_url: str,
        *,
        route: BoundRoute,
        provider_apply_url: str | None,
        known_external_apply_url: str | None,
        attempt_number: int,
        progress: _DetailProgress | None = None,
    ) -> tuple[ElutaAjaxDetail, str, str]:
        self._full_detail_attempts += 1
        progress = progress if progress is not None else _DetailProgress()
        lease = await self._proxy_pool.lease_request(route, requirement=self._detail_requirement)
        try:
            async with self._detail_sessions.route_session(lease.endpoint) as session:
                if progress.parsed is None:
                    parsed, detail_ms = await self._fetch_ajax_detail(
                        session, lease, ajax_url, provider_job_id, attempt_number=attempt_number
                    )
                    # Kept across attempts: when only the apply redirect fails, the next exit
                    # resolves the redirect alone instead of paying for the detail again.
                    progress.parsed = parsed
                    progress.detail_ms = detail_ms
                parsed = progress.parsed
                detail_ms = progress.detail_ms
                direct_apply_url = (
                    provider_apply_url
                    or parsed.provider_apply_url
                    or build_provider_apply_url(parsed.provider_job_id or provider_job_id)
                )
                if not direct_apply_url:
                    self._full_detail_contract_drift += 1
                    self._log_full_detail_stage(
                        lease.endpoint, "apply_redirect", "contract_drift", attempt_number=attempt_number
                    )
                    raise ProviderOperationError(
                        provider_id="eluta",
                        operation="apply",
                        kind=ProviderResponseKind.CONTRACT_DRIFT,
                        reason="Eluta detail did not provide an authoritative apply redirect",
                    )

                resolved_apply_url = known_external_apply_url
                redirect_duration_ms = 0.0
                if resolved_apply_url is None:
                    await self._origin_request()
                    try:
                        redirect = await session.resolve_redirect(direct_apply_url)
                    except BrowserTransientError:
                        self._apply_redirect_failures += 1
                        self._full_detail_transport_failures += 1
                        self._log_full_detail_stage(
                            lease.endpoint,
                            "apply_redirect",
                            "transport_failure",
                            attempt_number=attempt_number,
                        )
                        await lease.mark_capability_transport_failure(
                            self._detail_requirement.capability,
                            cooldown_seconds=settings.jobili_proxy_cooldown_seconds,
                        )
                        raise
                    redirect_duration_ms = redirect.duration_ms
                    resolved_apply_url = external_applicant_url(redirect.final_url)
                    if resolved_apply_url is None:
                        self._apply_redirect_failures += 1
                        self._full_detail_reputation_failures += 1
                        progress.gated_redirect_exits.add(lease.endpoint.observed_exit_ip or lease.endpoint.id)
                        self._log_full_detail_stage(
                            lease.endpoint,
                            "apply_redirect",
                            "reputation_failure",
                            attempt_number=attempt_number,
                        )
                        await lease.mark_capability_failure(
                            self._detail_requirement.capability,
                            cooldown_seconds=(settings.jobili_route_qualification_reputation_cooldown_seconds),
                        )
                        raise ProviderOperationError(
                            provider_id="eluta",
                            operation="apply",
                            kind=ProviderResponseKind.RETRYABLE_UPSTREAM,
                            reason="Final applicant URL did not resolve outside Eluta",
                        )

                if known_external_apply_url is None:
                    self._apply_redirect_successes += 1
                    self._log_full_detail_stage(
                        lease.endpoint,
                        "apply_redirect",
                        "success",
                        latency_ms=redirect_duration_ms,
                        attempt_number=attempt_number,
                    )
                await lease.mark_capability_success(
                    self._detail_requirement.capability,
                    ttl_seconds=settings.jobili_route_qualification_ttl_seconds,
                    latency_ms=detail_ms + redirect_duration_ms,
                )
                self._full_detail_successes += 1
                self._log_full_detail_stage(
                    lease.endpoint,
                    "full_detail",
                    "success",
                    latency_ms=detail_ms + redirect_duration_ms,
                )
                return parsed, direct_apply_url, resolved_apply_url
        finally:
            await lease.release()

    async def _fetch_ajax_detail(
        self,
        session: RouteFetchSession,
        lease: ProxyLease,
        ajax_url: str,
        provider_job_id: str,
        *,
        attempt_number: int,
    ) -> tuple[ElutaAjaxDetail, float]:
        await self._origin_request()
        try:
            response = await session.fetch_response(ajax_url)
        except BrowserTransientError:
            self._full_detail_transport_failures += 1
            self._log_full_detail_stage(lease.endpoint, "detail", "transport_failure", attempt_number=attempt_number)
            await lease.mark_capability_transport_failure(
                self._detail_requirement.capability,
                cooldown_seconds=settings.jobili_proxy_cooldown_seconds,
            )
            raise

        classification = classify_eluta_response(response)
        if classification.kind in {
            ProviderResponseKind.CHALLENGE,
            ProviderResponseKind.RATE_LIMITED,
        }:
            self._full_detail_reputation_failures += 1
            self._log_full_detail_stage(
                lease.endpoint,
                "detail",
                classification.kind.value,
                attempt_number=attempt_number,
            )
            await lease.mark_capabilities_failure(
                (
                    self._search_requirement.capability,
                    self._detail_requirement.capability,
                ),
                cooldown_seconds=(
                    classification.retry_after_seconds
                    if classification.retry_after_seconds is not None
                    else settings.jobili_route_qualification_reputation_cooldown_seconds
                ),
            )
            raise ProviderOperationError(
                provider_id="eluta",
                operation="detail",
                kind=classification.kind,
                reason=classification.reason or "Eluta route reputation failure",
                retry_after_seconds=classification.retry_after_seconds,
            )
        if classification.kind is not ProviderResponseKind.OK:
            self._full_detail_contract_drift += 1
            self._log_full_detail_stage(
                lease.endpoint,
                "detail",
                classification.kind.value,
                attempt_number=attempt_number,
            )
            raise ProviderOperationError(
                provider_id="eluta",
                operation="detail",
                kind=classification.kind,
                reason="Eluta detail request did not produce a usable response",
                retry_after_seconds=classification.retry_after_seconds,
            )

        parsed = parse_ajax_detail_html(response.html, fallback_provider_job_id=provider_job_id)
        if parsed is None:
            self._full_detail_contract_drift += 1
            self._log_full_detail_stage(lease.endpoint, "detail", "contract_drift", attempt_number=attempt_number)
            raise ProviderOperationError(
                provider_id="eluta",
                operation="detail",
                kind=ProviderResponseKind.CONTRACT_DRIFT,
                reason="Eluta Ajax detail DOM did not match the expected contract",
            )
        return parsed, response.duration_ms

    def metrics(self) -> dict[str, int]:
        return {
            "eluta_search_html_fallback_total": self._search_html_fallbacks,
            "eluta_full_detail_attempts_total": self._full_detail_attempts,
            "eluta_full_detail_success_total": self._full_detail_successes,
            "eluta_full_detail_transport_failure_total": self._full_detail_transport_failures,
            "eluta_full_detail_reputation_failure_total": self._full_detail_reputation_failures,
            "eluta_full_detail_contract_drift_total": self._full_detail_contract_drift,
            "eluta_apply_redirect_success_total": self._apply_redirect_successes,
            "eluta_apply_redirect_failure_total": self._apply_redirect_failures,
        }

    @property
    def retrieval_metrics(self) -> RetrievalMetrics:
        return self._retrieval_metrics

    def _log_full_detail_stage(
        self,
        endpoint: object,
        stage: str,
        outcome: str,
        *,
        latency_ms: float | None = None,
        attempt_number: int | None = None,
    ) -> None:
        route = endpoint
        self._retrieval_metrics.record(
            "eluta", stage, self.detail_strategy, "ok" if outcome == "success" else outcome, latency_ms=latency_ms
        )
        log.info(
            "eluta_full_detail_stage",
            extra={
                "operation": "eluta/full-detail",
                "capability": "eluta/full-detail",
                "strategy": self.detail_strategy.value,
                "route_id": getattr(route, "id", "unknown"),
                "route_source": getattr(route, "source", "unknown"),
                "exit_identity": getattr(route, "observed_exit_ip", None),
                "stage": stage,
                "outcome": outcome,
                "latency_ms": latency_ms,
                "attempt_number": attempt_number,
            },
        )

    async def _bind_untried_route(
        self,
        *,
        route_requirement: RouteRequirement,
        operation_key: str,
        attempted_route_ids: set[str],
        attempted_exit_ips: set[str],
        wait_deadline: float | None = None,
        exit_cost: int = 1,
    ) -> BoundRoute:
        """Bind a route this operation has not tried yet.

        With ``wait_deadline`` (loop time) the bind waits until then for a usable exit instead of
        failing as soon as none holds the capability: exits return from cooldown and
        re-qualification within seconds to minutes, which is far cheaper than failing the item.
        """
        bind = self._router.bind(
            route_requirement,
            operation_key,
            exclude_route_ids=frozenset(attempted_route_ids),
            exclude_exit_ips=frozenset(attempted_exit_ips),
            wait_for_capacity=True,
            wait_for_qualification=wait_deadline is not None,
            exit_cost=exit_cost,
        )
        if wait_deadline is None:
            route = await bind
        else:
            try:
                async with asyncio.timeout_at(wait_deadline):
                    route = await bind
            except TimeoutError:
                raise ProxyUnavailableError("No Eluta route became available within the detail budget") from None
        if route.endpoint is None:
            return route
        route_id = route.endpoint.id
        exit_ip = route.endpoint.observed_exit_ip
        if route_id in attempted_route_ids or (exit_ip is not None and exit_ip in attempted_exit_ips):
            await route.release()
            raise ProxyUnavailableError("No untried Eluta route remains")
        attempted_route_ids.add(route_id)
        return route

    @staticmethod
    def _record_reputation_exit_failure(
        route: BoundRoute,
        exc: Exception,
        attempted_exit_ips: set[str],
    ) -> None:
        endpoint = route.endpoint
        if endpoint is None or endpoint.observed_exit_ip is None:
            return
        if isinstance(exc, ProviderOperationError) and exc.kind in {
            ProviderResponseKind.CHALLENGE,
            ProviderResponseKind.RATE_LIMITED,
        }:
            attempted_exit_ips.add(endpoint.observed_exit_ip)

    @staticmethod
    def _route_log_fields(route: BoundRoute) -> dict[str, object]:
        if route.endpoint is None:
            return {"route_id": "__direct__", "route_source": "direct"}
        return {"route_id": route.endpoint.id, "route_source": route.endpoint.source}

    def _log_attempt_failure(self, operation: str, attempt_number: int, route: BoundRoute, exc: Exception) -> None:
        extra: dict[str, object] = {
            "operation": operation,
            "attempt": attempt_number,
            **self._route_log_fields(route),
            **sanitize_eluta_retry(exc),
        }
        log.info("eluta_route_attempt_failed", extra=extra)

    @staticmethod
    def _log_final_failure(operation: str, exc: Exception) -> None:
        extra: dict[str, object] = {"operation": operation, **sanitize_eluta_retry(exc)}
        log.info("eluta_route_retry_exhausted", extra=extra)

    async def close(self) -> None:
        await self.http.close()


def _outcome_label(exc: Exception) -> str:
    if isinstance(exc, ProviderOperationError):
        return exc.kind.value
    return "transport_failure"
