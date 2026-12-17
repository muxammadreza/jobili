from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import stamina

from jobili.browser.errors import BrowserAdmissionTimeoutError, BrowserBudgetExhaustedError, BrowserTransientError
from jobili.browser.protocol import BrowserClient, BrowserResponse
from jobili.config import settings
from jobili.egress.qualification import JOBBANK_BROWSER
from jobili.geo import PROVINCE_CODES, split_location
from jobili.models import JobDetail, JobSearchResult
from jobili.providers.rate_limits import make_limiter
from jobili.providers.response import ProviderOperationError, ProviderResponseKind
from jobili.proxy import EgressRouter, ProxyUnavailableError, RouteCapability, RouteRequirement
from jobili.retrieval.protocol import RouteSessionSource
from jobili.retrieval.strategy import (
    BrowserFallbackBudget,
    BrowserFallbackGate,
    RetrievalMetrics,
    RetrievalStrategy,
)
from jobili.search_deadline import run_within_search_deadline
from jobili.search_query import SearchSort, parse_search_query, title_tokens
from jobili.storage.jobbank_municipalities import JobBankMunicipalityRepository

from .constants import BROWSE_PROVINCE_URL, DEFAULT_CITY_RADIUS_KM, ITEMS_PER_PAGE
from .detail import parse_detail_page
from .mapping import payload_to_detail, search_card_to_result
from .models import JobBankSearchParams
from .municipalities import parse_municipalities
from .search import parse_search_page
from .urls import build_detail_url, build_search_url

log = logging.getLogger(__name__)
# A search page has only search_jobs' 20 s budget. Qualified public proxies answered about a third
# of Job Bank search attempts in the production mix (2026-10-19), the trusted sources about two
# thirds, so a search takes a trusted exit while one is free and falls back to public ones.
# Details have the item deadline to absorb a bad exit and keep the plain load order.
_SEARCH_PREFERRED_SOURCES = ("nord", "nord_socks", "warp", "manual", "tor", "public")

_CHALLENGE_STATUSES = frozenset({403, 429})


def _is_search_page(html: str) -> bool:
    return 'id="results-list-content"' in html or 'id="results-count"' in html


class _RenderRequired(Exception):
    """The fast native-HTTP response was not a usable Job Bank page; render it instead."""


class _RenderFallbackFailed(BrowserTransientError):
    """The browser fallback for a page HTTP could not serve failed (render budget, cold slot).

    The route already answered over HTTP, so this says nothing about the exit: it is retried on
    another route like any transient failure, but the route is not marked failed.
    """


def _jobbank_retryable(exc: Exception) -> bool:
    # A page that is not a Job Bank page after the operation's browser fallback is spent is a
    # contract drift; another exit would only fetch the same markup, so it is not retried.
    if isinstance(exc, ProviderOperationError):
        return exc.kind is not ProviderResponseKind.CONTRACT_DRIFT
    return isinstance(exc, BrowserTransientError)


@dataclass(slots=True)
class _Operation:
    """State one Job Bank fetch shares across its route attempts (sequential or hedged)."""

    route_wait_deadline: float
    render_budget: BrowserFallbackBudget
    attempted_route_ids: set[str] = field(default_factory=set)
    attempted_exit_ips: set[str] = field(default_factory=set)
    last_provider_error: ProviderOperationError | None = None


class BackgroundTaskScheduler(Protocol):
    def create_task(self, coro: Coroutine[Any, Any, None], *, name: str) -> object: ...


class JobBankProvider:
    """Job Bank search, detail and municipality discovery.

    Every page Job Bank serves is server-rendered HTML. With ``http_sessions`` (the HTTP-first
    runtime, capability ``jobbank/http``) a page is fetched over the exit's HTTP route session and
    rendered by BrowserOxide only when that answer is a 200 that is not a recognisable Job Bank
    page, at most ``fallback_gate``'s per-operation budget times, under its engine-wide
    concurrency. A 403/429 is a challenge/rate limit (another exit, never a render), a 5xx is
    upstream, and a 404 is served as is. Without ``http_sessions`` the legacy path runs:
    BrowserOxide's native route session, then a cold render (capability ``jobbank/browser``).
    """

    def __init__(
        self,
        browser: BrowserClient,
        municipalities: JobBankMunicipalityRepository | None = None,
        background_tasks: BackgroundTaskScheduler | None = None,
        *,
        router: EgressRouter,
        http_sessions: RouteSessionSource | None = None,
        capability: RouteCapability | None = None,
        fallback_gate: BrowserFallbackGate | None = None,
        retrieval_metrics: RetrievalMetrics | None = None,
    ) -> None:
        from jobili.egress.qualification import JOBBANK_HTTP

        self.browser = browser
        self._router = router
        self._http_sessions = http_sessions
        self.capability = capability or (JOBBANK_HTTP if http_sessions is not None else JOBBANK_BROWSER)
        self._fallback_gate = fallback_gate or BrowserFallbackGate(
            concurrency=settings.jobili_browser_fallback_concurrency,
            per_operation=settings.jobili_jobbank_browser_fallbacks_per_operation,
            enabled=settings.jobili_jobbank_browser_fallback,
        )
        self._retrieval_metrics = retrieval_metrics if retrieval_metrics is not None else RetrievalMetrics()
        self._abandoned_attempts: set[asyncio.Task[str]] = set()
        self._search_limiter = make_limiter(
            settings.jobili_jobbank_search_rate_limit_calls,
            settings.jobili_jobbank_search_rate_limit_period_seconds,
        )
        self._detail_limiter = make_limiter(
            settings.jobili_jobbank_detail_rate_limit_calls,
            settings.jobili_jobbank_detail_rate_limit_period_seconds,
        )
        self._support_limiter = make_limiter(
            settings.jobili_jobbank_support_rate_limit_calls,
            settings.jobili_jobbank_support_rate_limit_period_seconds,
        )
        self._municipalities = municipalities or JobBankMunicipalityRepository()
        self._background_tasks = background_tasks
        self._municipality_cache_checked = False
        self._province_refresh_locks: dict[str, asyncio.Lock] = {}
        self._scheduled_province_refreshes: set[str] = set()

    async def search(
        self,
        query: str,
        location: str | None = None,
        max_results: int = 20,
        *,
        sort: SearchSort = "relevance",
        title_only: bool = False,
    ) -> list[JobSearchResult]:
        results: list[JobSearchResult] = []
        page = 1
        total_results: int | None = None
        unhonoured: tuple[str, ...] = ()

        while len(results) < max_results:
            params = await self._resolve_search_params(query, location, page, sort=sort)
            fetch = self._fetch_search_page(build_search_url(params), page)
            if page == 1:
                raw_html = await fetch
            else:
                # Later pages are best effort: when the search budget is nearly spent, return the
                # results already collected instead of letting the whole provider time out.
                page_html = await run_within_search_deadline(fetch)
                if page_html is None:
                    log.info(
                        "jobbank_search_partial",
                        extra={"pages": page - 1, "result_count": len(results), "reason": "search budget"},
                    )
                    break
                raw_html = page_html

            parsed = parse_search_page(raw_html)
            if total_results is None:
                total_results = parsed.total_results
            if not parsed.cards:
                break
            if page == 1:
                phrases = _unhonoured_phrases(query, parsed.searched_keywords, parsed.page_title)
                if phrases is None:
                    # Job Bank dropped every keyword and listed all postings (e.g. 72,610 results for
                    # a quoted phrase it cannot map); none of them is a match.
                    log.info("jobbank_search_keywords_ignored", extra={"total_results": total_results})
                    return []
                unhonoured = phrases
                if unhonoured:
                    log.info(
                        "jobbank_search_phrase_not_honoured",
                        extra={"phrases": len(unhonoured), "searched_keywords": list(parsed.searched_keywords)},
                    )

            for card in parsed.cards:
                if unhonoured and not _title_has_phrases(card.title, unhonoured):
                    continue
                results.append(search_card_to_result(card))
                if len(results) >= max_results:
                    break

            if len(parsed.cards) < ITEMS_PER_PAGE:
                break
            if total_results is not None and page >= (total_results + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE:
                break
            page += 1

        return results

    async def _fetch_search_page(self, url: str, page: int) -> str:
        async with self._search_limiter:
            return await self._fetch_browser_html(
                url,
                session_key="jobbank_search",
                operation_key=f"search:{page}",
                validate=_is_search_page,
            )

    async def get_detail(self, provider_job_id: str) -> JobDetail | None:
        async with self._detail_limiter:
            raw_html = await self._fetch_browser_html(
                build_detail_url(provider_job_id),
                session_key="jobbank_detail",
                operation_key=f"detail:{provider_job_id}",
                validate=lambda html: parse_detail_page(html, provider_job_id) is not None,
            )
        payload = parse_detail_page(raw_html, provider_job_id)
        if payload is None:
            return None
        return payload_to_detail(payload)

    async def _fetch_browser_html(
        self,
        url: str,
        *,
        session_key: str,
        operation_key: str,
        validate: Callable[[str], bool] | None = None,
    ) -> str:
        operation = _Operation(
            route_wait_deadline=asyncio.get_running_loop().time() + settings.jobili_jobbank_route_retry_timeout_seconds,
            # One budget for the whole operation, across its route attempts: a page that keeps
            # coming back unusable cannot turn rotation into a render loop.
            render_budget=self._fallback_gate.budget(),
        )
        if session_key == "jobbank_search" and settings.jobili_jobbank_search_hedge_after_seconds > 0:
            return await self._fetch_hedged(url, session_key, operation_key, validate, operation)
        try:
            async for attempt in stamina.retry_context(
                on=_jobbank_retryable,
                attempts=settings.jobili_jobbank_route_max_attempts,
                timeout=settings.jobili_jobbank_route_retry_timeout_seconds,
            ):
                with attempt:
                    return await self._attempt(url, session_key, operation_key, validate, operation)
        except ProxyUnavailableError as exc:
            if operation.last_provider_error is not None:
                raise operation.last_provider_error from exc
            raise
        raise RuntimeError("Job Bank route retry exhausted without a response")

    async def _fetch_hedged(
        self,
        url: str,
        session_key: str,
        operation_key: str,
        validate: Callable[[str], bool] | None,
        operation: _Operation,
    ) -> str:
        """Fetch a search page with hedged attempts on distinct exits; the first good answer wins.

        A search runs inside search_jobs' provider budget (20 s), and one Job Bank request can take
        longer than that on a slow exit. An attempt that has not answered after the hedge delay is
        kept running while another starts on a different exit (each attempt excludes the exits
        the earlier ones bound), up to ``jobili_jobbank_search_hedge_parallel`` at once; a failed
        attempt is replaced at once. Every attempt is plain route-bound retrieval, never a render
        to dodge a slow exit, and the number started is bounded by the route attempt limit.
        """
        loop = asyncio.get_running_loop()
        hedge_after = settings.jobili_jobbank_search_hedge_after_seconds
        parallel = settings.jobili_jobbank_search_hedge_parallel
        max_attempts = settings.jobili_jobbank_route_max_attempts
        pending: dict[asyncio.Task[str], float] = {}
        started = 0
        next_start = loop.time()
        last_error: Exception | None = None
        try:
            while True:
                now = loop.time()
                if started < max_attempts and len(pending) < parallel and now >= next_start:
                    if pending:
                        log.info(
                            "jobbank_search_hedged",
                            extra={"operation": operation_key, "attempt": started + 1, "in_flight": len(pending)},
                        )
                    task = asyncio.create_task(
                        self._attempt(url, session_key, operation_key, validate, operation),
                        name=f"jobbank-{operation_key}-attempt-{started + 1}",
                    )
                    pending[task] = now
                    started += 1
                    next_start = now + hedge_after
                if not pending:
                    break
                can_start_more = started < max_attempts and len(pending) < parallel
                timeout = max(next_start - loop.time(), 0.0) if can_start_more else None
                done, _ = await asyncio.wait(pending, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    pending.pop(task)
                    error = task.exception()
                    if error is None:
                        return task.result()
                    if not isinstance(error, Exception):
                        raise error
                    if not (_jobbank_retryable(error) or isinstance(error, ProxyUnavailableError)):
                        raise error
                    last_error = error
                    # A failed attempt is replaced at once. When no exit could be bound in time,
                    # another attempt would only wait for the same routes: leave the ones in
                    # flight to answer, and stop when none is left.
                    if not isinstance(error, ProxyUnavailableError):
                        next_start = loop.time()
                if isinstance(last_error, ProxyUnavailableError) and not pending:
                    break
        finally:
            if pending:
                self._abandon_attempts(pending, session_key, operation_key, loop.time())
        # Job Bank's own refusal (challenge, rate limit) explains the failure better than the
        # route shortage it caused, exactly as on the sequential path.
        if operation.last_provider_error is not None:
            raise operation.last_provider_error
        if last_error is not None:
            raise last_error
        raise RuntimeError("Job Bank route retry exhausted without a response")

    def _abandon_attempts(
        self, pending: dict[asyncio.Task[str], float], session_key: str, operation_key: str, now: float
    ) -> None:
        """Cancel attempts that lost the race (or outlived the caller) without waiting for them.

        An HTTP attempt unwinds at once; a BrowserOxide native fetch cannot be interrupted and
        drains to completion, so waiting for it here would hold the winning answer until the slow
        exit gave up. Each attempt releases its own lease and route when it finishes.
        """
        for task, task_started in pending.items():
            if task.done():
                continue
            task.cancel()
            self._abandoned_attempts.add(task)
            task.add_done_callback(self._forget_abandoned_attempt)
            log.info(
                "jobbank_search_attempt_abandoned",
                extra={"operation": operation_key, "elapsed_ms": round((now - task_started) * 1000)},
            )
            self._record(session_key, "abandoned")

    def _forget_abandoned_attempt(self, task: asyncio.Task[str]) -> None:
        self._abandoned_attempts.discard(task)
        if not task.cancelled():
            task.exception()  # retrieved: a loser's failure is not the operation's

    async def _attempt(
        self,
        url: str,
        session_key: str,
        operation_key: str,
        validate: Callable[[str], bool] | None,
        operation: _Operation,
    ) -> str:
        """One route attempt: bind an exit not tried yet in this operation, fetch, classify."""
        capability = self.capability
        requirement = RouteRequirement(
            consumer_id=f"jobbank-{session_key}",
            capability=capability,
            preferred_sources=_SEARCH_PREFERRED_SOURCES if session_key == "jobbank_search" else (),
        )
        # Until Job Bank itself refuses (challenge, rate limit), wait for a route to (re)qualify
        # instead of failing at once: Job Bank has only a handful of qualified exits, so right
        # after startup, or after a route's transport failure, a fast failure here failed the
        # whole call. The wait shares the retry budget; callers bound it further (search budget,
        # item deadline).
        bind = self._router.bind(
            requirement,
            operation_key,
            exclude_route_ids=frozenset(operation.attempted_route_ids),
            exclude_exit_ips=frozenset(operation.attempted_exit_ips),
            wait_for_capacity=True,
            wait_for_qualification=operation.last_provider_error is None,
        )
        try:
            async with asyncio.timeout_at(operation.route_wait_deadline):
                route = await bind
        except TimeoutError:
            raise ProxyUnavailableError("No Job Bank route became available in time") from None
        endpoint = route.endpoint
        assert endpoint is not None
        operation.attempted_route_ids.add(endpoint.id)
        if endpoint.observed_exit_ip is not None:
            operation.attempted_exit_ips.add(endpoint.observed_exit_ip)
        try:
            lease = await self._router.pool.lease_request(route, requirement=requirement)
        except BaseException:
            await route.release()
            raise
        started = time.monotonic()
        try:
            try:
                if self._http_sessions is not None:
                    response = await self._fetch_http_first(
                        url, lease.endpoint, session_key, validate, operation.render_budget
                    )
                else:
                    response = await self._fetch_page(url, lease.endpoint, session_key, validate)
            except (BrowserAdmissionTimeoutError, _RenderFallbackFailed):
                # No cold slot within the budget, or the render fallback failed after the route
                # answered over HTTP: neither is the route's failure.
                raise
            except BrowserTransientError:
                self._record(session_key, "transport_failure")
                await lease.mark_failure()
                raise
            except asyncio.CancelledError:
                # A hedged search attempt still running this long was cancelled (it lost, or the
                # search budget ran out) on an exit that was not answering: count it like the
                # request timeout it would have hit, so the next search binds another exit first.
                if (
                    session_key == "jobbank_search"
                    and time.monotonic() - started >= settings.jobili_jobbank_search_slow_attempt_seconds
                ):
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await asyncio.shield(lease.mark_failure())
                raise
            if response.is_challenge or response.status == 429:
                error = ProviderOperationError(
                    provider_id="jobbank",
                    operation=session_key,
                    kind=(
                        ProviderResponseKind.RATE_LIMITED if response.status == 429 else ProviderResponseKind.CHALLENGE
                    ),
                    reason="Job Bank browser route was challenged",
                    retry_after_seconds=response.retry_after_seconds,
                )
                operation.last_provider_error = error
                self._record(session_key, error.kind.value, response.strategy)
                await lease.mark_capability_failure(
                    capability,
                    cooldown_seconds=(
                        response.retry_after_seconds
                        if response.retry_after_seconds is not None
                        else settings.jobili_route_qualification_reputation_cooldown_seconds
                    ),
                )
                raise error
            if response.status is not None and response.status >= 500:
                self._record(session_key, "retryable_upstream", response.strategy)
                raise ProviderOperationError(
                    provider_id="jobbank",
                    operation=session_key,
                    kind=ProviderResponseKind.RETRYABLE_UPSTREAM,
                    reason=f"Job Bank returned HTTP {response.status}",
                )
            await lease.mark_capability_success(
                capability,
                ttl_seconds=settings.jobili_route_qualification_ttl_seconds,
                latency_ms=response.duration_ms,
            )
            self._record(session_key, "ok", response.strategy, latency_ms=(time.monotonic() - started) * 1000)
            return response.html
        finally:
            await lease.release()
            await route.release()

    def _record(
        self, session_key: str, outcome: str, strategy: str | None = None, *, latency_ms: float | None = None
    ) -> None:
        label = _strategy_label(strategy, http_first=self._http_sessions is not None)
        self._retrieval_metrics.record(
            "jobbank", session_key.removeprefix("jobbank_"), label, outcome, latency_ms=latency_ms
        )

    @property
    def retrieval_metrics(self) -> RetrievalMetrics:
        return self._retrieval_metrics

    def metrics(self) -> dict[str, object]:
        return {"jobbank_capability": self.capability.key, **self._fallback_gate.metrics()}

    async def _fetch_http_first(
        self,
        url: str,
        route: Any,
        session_key: str,
        validate: Callable[[str], bool] | None,
        render_budget: BrowserFallbackBudget,
    ) -> BrowserResponse:
        """HTTP on the route's session; a render only for a 200 that is not a Job Bank page."""
        assert self._http_sessions is not None
        async with self._http_sessions.route_session(route) as session:
            fetched = await session.fetch_response(url)
        response = BrowserResponse(
            url=fetched.url,
            final_url=fetched.final_url,
            html=fetched.html,
            text="",
            title="",
            verdict=fetched.verdict,
            is_challenge=fetched.is_challenge or fetched.status == 403,
            duration_ms=fetched.duration_ms,
            status=fetched.status,
            strategy=fetched.strategy,
            retry_after_seconds=fetched.retry_after_seconds,
        )
        if response.status != 200 or validate is None or validate(response.html):
            # Challenges, rate limits, upstream errors and 404s are answers, classified by the
            # caller; rendering would not change them.
            return response
        if not render_budget.try_spend():
            self._fallback_gate.refused += 1
            self._record(session_key, "contract_drift")
            raise ProviderOperationError(
                provider_id="jobbank",
                operation=session_key,
                kind=ProviderResponseKind.CONTRACT_DRIFT,
                reason="Job Bank page did not match the expected markup over HTTP",
            )
        log.info("jobbank_browser_fallback", extra={"operation": session_key, "status": response.status})
        try:
            async with self._fallback_gate.slot():
                return await self.browser.navigate_response(
                    url,
                    session_key=session_key,
                    route=route,
                    max_iterations=1,
                    attempt_budget_seconds=settings.jobili_jobbank_browser_attempt_budget_seconds,
                )
        except BrowserBudgetExhaustedError as exc:
            self._record(session_key, "render_budget_exhausted", "browser")
            raise _RenderFallbackFailed("Job Bank browser fallback ran out of its budget") from exc

    async def _fetch_page(
        self,
        url: str,
        route: Any,
        session_key: str,
        validate: Callable[[str], bool] | None,
    ) -> BrowserResponse:
        """Fetch a Job Bank page, preferring the route session's native HTTP over rendering.

        Job Bank search and posting pages are server-rendered. A cold rendered navigation runs
        the page's JavaScript and pulls tag-manager/analytics bundles (~1 MB per page through the
        proxy) and takes 10-20 s; the native fetch returns the same HTML in ~1-2 s. Rendering is
        kept as the fallback whenever the fast response is not a recognisable Job Bank page.
        """
        if validate is not None:
            try:
                response = await self._fetch_native(url, route, validate)
            except _RenderRequired:
                pass
            else:
                return response
        return await self.browser.navigate_response(
            url,
            session_key=session_key,
            route=route,
            max_iterations=1,
            attempt_budget_seconds=settings.jobili_jobbank_browser_attempt_budget_seconds,
        )

    async def _fetch_native(self, url: str, route: Any, validate: Callable[[str], bool]) -> BrowserResponse:
        route_session = getattr(self.browser, "route_session", None)
        if not callable(route_session):
            raise _RenderRequired
        # A transport failure here (proxy connect timeout, reset) is the route's, not the page's:
        # it propagates so the route is marked failed and the next attempt uses another route.
        # Rendering on the same route instead spent the attempt's whole render budget on a route
        # that could not connect, and ended the item with BrowserBudgetExhaustedError.
        async with route_session(route) as session:
            response: BrowserResponse = await session.fetch_response(url)
        if response.status in _CHALLENGE_STATUSES:
            # Surface blocks exactly as the rendered path does (challenge/rate-limit handling).
            return BrowserResponse(
                url=response.url,
                final_url=response.final_url,
                html=response.html,
                text="",
                title="",
                verdict="",
                is_challenge=response.status == 403,
                duration_ms=response.duration_ms,
                status=response.status,
                strategy=response.strategy,
            )
        if response.status != 200 or not validate(response.html):
            log.info("jobbank_native_fetch_fallback", extra={"status": response.status})
            raise _RenderRequired
        return response

    async def sync_municipalities(self, *, force: bool = False) -> int:
        if not force and await self._municipalities.count() > 0:
            return 0
        total = 0
        for province_code in sorted(PROVINCE_CODES):
            total += await self._refresh_province_municipalities(province_code)
        self._municipality_cache_checked = True
        return total

    async def _ensure_municipality_cache(self) -> None:
        if self._municipality_cache_checked:
            return
        if await self._municipalities.count() == 0:
            await self.sync_municipalities(force=True)
        self._municipality_cache_checked = True

    def _province_refresh_lock(self, province_code: str) -> asyncio.Lock:
        province_code = province_code.upper()
        lock = self._province_refresh_locks.get(province_code)
        if lock is None:
            lock = asyncio.Lock()
            self._province_refresh_locks[province_code] = lock
        return lock

    async def _refresh_province_municipalities(self, province_code: str) -> int:
        province_code = province_code.upper()
        async with self._support_limiter:
            html = await self._fetch_browser_html(
                BROWSE_PROVINCE_URL.format(province_code=province_code),
                session_key="jobbank_municipality_discovery",
                operation_key=f"municipalities:{province_code}",
                # HTTP-first: the province browse page is server-rendered too, so it is fetched
                # over HTTP and rendered only when no municipality parses from it. The legacy path
                # keeps rendering it cold.
                validate=(
                    (lambda page: bool(parse_municipalities(page, province_code)))
                    if self._http_sessions is not None
                    else None
                ),
            )
        records = parse_municipalities(html, province_code)
        if not records:
            log.warning("Job Bank municipality refresh returned no records for %s", province_code)
            return 0
        return await self._municipalities.replace_province(
            province_code,
            [record.model_dump() for record in records],
        )

    async def _ensure_province_municipalities(self, province_code: str | None) -> None:
        if not province_code or not settings.jobili_jobbank_municipality_refresh_enabled:
            return
        ttl_seconds = settings.jobili_jobbank_municipality_refresh_ttl_seconds
        if not await self._municipalities.is_province_stale(province_code, ttl_seconds):
            return

        async with self._province_refresh_lock(province_code):
            if not await self._municipalities.is_province_stale(province_code, ttl_seconds):
                return
            try:
                await self._refresh_province_municipalities(province_code)
            except Exception:
                log.warning("Job Bank municipality refresh failed for %s", province_code, exc_info=True)

    async def _resolve_search_params(
        self,
        query: str,
        location: str | None,
        page: int,
        *,
        sort: SearchSort = "relevance",
    ) -> JobBankSearchParams:
        # Job Bank's own sort options are "M" (best match) and "D" (date posted); "P" is the
        # long-standing relevance order this adapter has always used.
        sort_code: Literal["D", "P"] = "D" if sort == "newest" else "P"
        city, province = split_location(location)
        if city:
            municipality = await self._municipalities.get_by_name(city, province)
            if municipality is not None:
                return JobBankSearchParams(
                    keywords=query,
                    page=page,
                    municipality_id=municipality.municipality_id,
                    radius_km=DEFAULT_CITY_RADIUS_KM,
                    sort=sort_code,
                )
            if province:
                await self._schedule_province_municipalities_refresh(province)
            log.warning(
                "Job Bank municipality not found for city=%r province=%r; falling back to province search",
                city,
                province,
            )
        return JobBankSearchParams(keywords=query, page=page, province_code=province, sort=sort_code)

    async def _schedule_province_municipalities_refresh(self, province_code: str) -> None:
        province_code = province_code.upper()
        if not settings.jobili_jobbank_municipality_refresh_enabled:
            return
        ttl_seconds = settings.jobili_jobbank_municipality_refresh_ttl_seconds
        if not await self._municipalities.is_province_stale(province_code, ttl_seconds):
            return
        if self._province_refresh_lock(province_code).locked() or province_code in self._scheduled_province_refreshes:
            return
        self._scheduled_province_refreshes.add(province_code)
        coro = self._refresh_province_municipalities_task(province_code)
        if self._background_tasks is not None:
            self._background_tasks.create_task(
                coro,
                name=f"jobbank-municipality-refresh-{province_code.upper()}",
            )
        else:
            asyncio.create_task(coro)

    async def _refresh_province_municipalities_task(self, province_code: str) -> None:
        province_code = province_code.upper()
        try:
            await self._ensure_province_municipalities(province_code)
        except Exception:
            log.warning("Job Bank municipality refresh task failed", exc_info=True)
        finally:
            self._scheduled_province_refreshes.discard(province_code)


def _strategy_label(strategy: str | None, *, http_first: bool) -> str:
    """The transport that actually served a page: ``http`` (curl route session) or ``browser``.

    ``browser-http`` - BrowserOxide's native route-session fetch - is still the browser engine's
    transport, so it is labelled ``browser``; the legacy path is all ``browser``.
    """
    if strategy == "http":
        return RetrievalStrategy.HTTP.value
    if strategy is None:
        return RetrievalStrategy.HTTP.value if http_first else RetrievalStrategy.BROWSER.value
    return RetrievalStrategy.BROWSER.value


def _unhonoured_phrases(query: str, searched_keywords: tuple[str, ...], page_title: str) -> tuple[str, ...] | None:
    """Quoted phrases Job Bank did not search as phrases; None when it searched no keyword at all.

    Job Bank echoes what it searched as keyword chips and in the page title ("{keywords} in
    {location} - Search", or "Available jobs - Search" when it searched none). A phrase it honoured
    is one chip; a phrase it split into words, or dropped, is not, and its results do not contain
    the phrase, so the caller keeps only titles that do.
    """
    parsed = parse_search_query(query)
    if not parsed.plain_text:
        return ()
    if not searched_keywords:
        # No chips and a page title without any of the query's words: the keywords were dropped.
        # Chips missing while the title echoes the query, or no title at all, is a markup change
        # rather than evidence of a dropped query, so the results stand.
        title = set(title_tokens(page_title))
        if not title or any(token in title for token in title_tokens(parsed.plain_text)):
            return ()
        return None
    searched = {" ".join(title_tokens(keyword)) for keyword in searched_keywords}
    return tuple(phrase for phrase in parsed.phrases if " ".join(title_tokens(phrase)) not in searched)


def _title_has_phrases(title: str, phrases: tuple[str, ...]) -> bool:
    padded = f" {' '.join(title_tokens(title))} "
    return all(f" {' '.join(title_tokens(phrase))} " in padded for phrase in phrases)
