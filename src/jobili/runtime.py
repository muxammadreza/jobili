from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

import aiolimiter

from jobili.apply_resolution import ApplyUrlResolver
from jobili.browser.client import BrowserOxideClient
from jobili.browser.protocol import BrowserClient
from jobili.config import RuntimeConfigurationError, settings
from jobili.detail_fetch import DetailFetchCoalescer
from jobili.egress import EgressRuntime
from jobili.egress.bootstrap import require_bootstrap_seed
from jobili.egress.process import configure_helper_supervision
from jobili.egress.qualification import (
    ELUTA_STATIC,
    GENERIC_STATIC,
    WORKBC_STATIC,
    CapabilityProbe,
    ElutaFullDetailProbe,
    ElutaProbeTargetSupplier,
    ElutaStaticProbe,
    GenericHttpxProbe,
    JobBankBrowserProbe,
    JobBankHttpProbe,
    RouteQualificationRuntime,
    WorkBcStaticProbe,
)
from jobili.presentation import INTERNAL_PROVIDER_HOSTS
from jobili.providers.eluta.http import ElutaHttpClient
from jobili.providers.eluta.provider import ElutaProvider
from jobili.providers.eluta.routing import (
    build_eluta_detail_requirement,
    build_eluta_search_requirement,
)
from jobili.providers.jobbank.provider import JobBankProvider
from jobili.providers.rate_limits import make_limiter
from jobili.providers.workbc.provider import WorkBCProvider
from jobili.proxy import EgressRouter, ProxyPool, RouteCapability, RouteRequirement
from jobili.retrieval.plan import RetrievalPlan, active_plan
from jobili.retrieval.strategy import BrowserFallbackGate, RetrievalMetrics
from jobili.search_cache import SearchResultCache
from jobili.storage.exit_budgets import ExitBudgetRepository
from jobili.storage.job_aliases import JobAliasRepository
from jobili.storage.job_details import JobDetailRepository
from jobili.storage.maintenance import JobMaintenanceRepository
from jobili.storage.store import close_store, get_store
from jobili.transport.http import HttpTransport
from jobili.transport.route_session import HttpRouteSessionClient

log = logging.getLogger(__name__)


class CacheMaintenance:
    def __init__(self) -> None:
        self.last_job_retention_cleanup_at: datetime | None = None
        self.lock = asyncio.Lock()


class ApplicationTaskSpawner:
    """Spawn application tasks inside the lifespan-owned asyncio task group."""

    def __init__(self, task_group: asyncio.TaskGroup) -> None:
        self._task_group = task_group
        self._tasks: set[asyncio.Task[None]] = set()

    def create_task(self, coro: Coroutine[Any, Any, None], *, name: str) -> asyncio.Task[None]:
        supervised = self._supervise(coro, name=name)
        try:
            task = self._task_group.create_task(supervised, name=name)
        except BaseException:
            supervised.close()
            coro.close()
            raise
        self._tasks.add(task)

        def on_done(finished: asyncio.Task[None]) -> None:
            self._task_done(finished, coro)

        task.add_done_callback(on_done)
        return task

    @staticmethod
    async def _supervise(coro: Coroutine[Any, Any, None], *, name: str) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning(
                "background task failed",
                extra={"task_name": name},
                exc_info=True,
            )

    def _task_done(self, task: asyncio.Task[None], inner: Coroutine[Any, Any, None]) -> None:
        self._tasks.discard(task)
        if inspect.getcoroutinestate(inner) == inspect.CORO_CREATED:
            inner.close()
        if task.cancelled():
            return
        try:
            error = task.exception()
        except Exception:
            log.warning("background task result inspection failed", exc_info=True)
            return
        if error is not None:
            log.warning(
                "background task escaped supervision",
                extra={"task_name": task.get_name(), "error_type": type(error).__name__},
            )

    def cancel(self) -> None:
        for task in tuple(self._tasks):
            task.cancel()

    async def drain(self) -> None:
        tasks = tuple(self._tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


ReadinessState = Literal["initializing", "ready", "degraded"]
ProviderRouteOperation = Literal["search", "detail"]


@dataclass(slots=True)
class ServiceReadiness:
    state: ReadinessState = "initializing"
    reason: str | None = None
    _settled: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    _route_check: Callable[[], bool] | None = field(default=None, repr=False)
    _diagnostics: Callable[[], dict[str, object]] | None = field(default=None, repr=False)

    @property
    def ready(self) -> bool:
        if self._route_check is not None:
            return self.state != "initializing" and self._route_check()
        return self.state == "ready"

    def bind_route_check(self, route_check: Callable[[], bool]) -> None:
        self._route_check = route_check

    def bind_diagnostics(self, diagnostics: Callable[[], dict[str, object]]) -> None:
        self._diagnostics = diagnostics

    def diagnostics(self) -> dict[str, object]:
        return self._diagnostics() if self._diagnostics is not None else {}

    def mark_ready(self) -> None:
        self.state = "ready"
        self.reason = None
        self._settled.set()

    def mark_degraded(self, reason: str) -> None:
        self.state = "degraded"
        self.reason = reason
        self._settled.set()

    async def wait_until_ready(self) -> None:
        await self._settled.wait()
        if not self.ready:
            from jobili.proxy import ProxyUnavailableError

            raise ProxyUnavailableError("Required egress routes are not ready")


@dataclass(frozen=True, slots=True)
class ProviderCapacitySnapshot:
    provider_id: str
    functional_ready: bool
    slo_ready: bool
    operating_target_rps: float | None
    estimated_capacity_rps: float | None
    qualified_exits: dict[str, int]
    qualified_sources: dict[str, int]


@dataclass(slots=True)
class JobiliRuntime:
    alias_repo: JobAliasRepository
    detail_repo: JobDetailRepository
    maintenance_repo: JobMaintenanceRepository
    browser: BrowserClient
    http_transport: HttpTransport
    maintenance: CacheMaintenance
    search_cache: SearchResultCache
    detail_fetch_coalescer: DetailFetchCoalescer
    background_tasks: ApplicationTaskSpawner
    proxy_pool: ProxyPool
    egress_router: EgressRouter
    egress_runtime: EgressRuntime
    qualification_runtime: RouteQualificationRuntime
    eluta_search_requirement: RouteRequirement
    eluta_detail_requirement: RouteRequirement
    eluta_search_limiter: aiolimiter.AsyncLimiter
    eluta_detail_limiter: aiolimiter.AsyncLimiter
    readiness: ServiceReadiness
    eluta_origin_limiter: aiolimiter.AsyncLimiter | None = None
    providers: dict[str, object] = field(default_factory=dict, repr=False)
    apply_url_resolver: ApplyUrlResolver | None = None
    # HTTP-first retrieval (see jobili.retrieval): the plan chosen at startup, the route-affine
    # HTTP sessions it serves through (None when every area runs on BrowserOxide), per-strategy
    # metrics shared by every provider, and the engine-wide browser-fallback gate.
    retrieval_plan: RetrievalPlan = field(default_factory=active_plan)
    http_sessions: HttpRouteSessionClient | None = None
    retrieval_metrics: RetrievalMetrics = field(default_factory=RetrievalMetrics)
    browser_fallback_gate: BrowserFallbackGate | None = None

    async def wait_for_provider_routes(
        self,
        provider_id: str,
        *,
        operation: ProviderRouteOperation,
    ) -> None:
        if provider_id not in settings.enabled_provider_ids:
            return
        for capability in _provider_operation_capabilities(provider_id, operation, _plan_of(self)):
            self.qualification_runtime.notify_capability_changed(capability)
            await self.proxy_pool.wait_for_capability(capability)

    def provider_routes_ready(self, provider_id: str) -> bool:
        if provider_id not in settings.enabled_provider_ids:
            return False
        return all(
            self.proxy_pool.available_capability_exit_count(capability) >= 1
            for capability in _provider_capabilities(provider_id, _plan_of(self))
        )

    def provider_capacity_snapshot(self, provider_id: str) -> ProviderCapacitySnapshot:
        capabilities = _provider_capabilities(provider_id, _plan_of(self))
        counts = {
            capability.key: self.proxy_pool.available_capability_exit_count(capability) for capability in capabilities
        }
        source_counts = {
            capability.key: self.proxy_pool.available_capability_source_count(capability) for capability in capabilities
        }
        functional = bool(capabilities) and all(count >= 1 for count in counts.values())
        if provider_id == "eluta":
            full_detail = _plan_of(self).eluta_full_detail_capability
            target_rps = settings.jobili_eluta_detail_operating_target_rps
            estimated_capacity_rps = self.proxy_pool.estimated_capability_capacity_rps(
                full_detail,
                max_in_flight_per_exit=1,
            )
            detail_exits = counts.get(full_detail.key, 0)
            available_transport_sources = max(
                self.proxy_pool.available_transport_source_count(full_detail.transport_mode),
                1,
            )
            required_detail_sources = min(2, available_transport_sources)
            detail_sources = source_counts.get(full_detail.key, 0)
            slo_ready = (
                functional
                and detail_exits >= settings.jobili_eluta_full_detail_capacity_target
                and detail_sources >= required_detail_sources
                and estimated_capacity_rps >= target_rps
            )
        else:
            target_rps = None
            estimated_capacity_rps = None
            slo_ready = functional
        return ProviderCapacitySnapshot(
            provider_id=provider_id,
            functional_ready=functional,
            slo_ready=slo_ready,
            operating_target_rps=target_rps,
            estimated_capacity_rps=estimated_capacity_rps,
            qualified_exits=counts,
            qualified_sources=source_counts,
        )

    def get_eluta_provider(self) -> ElutaProvider:
        provider = self.providers.get("eluta")
        if provider is None:
            plan = self.retrieval_plan
            http_detail = plan.eluta == "http" and self.http_sessions is not None
            provider = ElutaProvider(
                self.browser,
                router=self.egress_router,
                search_requirement=self.eluta_search_requirement,
                detail_requirement=self.eluta_detail_requirement,
                http=ElutaHttpClient(
                    proxy_pool=self.proxy_pool,
                    route_sessions=self.http_sessions if http_detail else None,
                ),
                search_limiter=self.eluta_search_limiter,
                detail_limiter=self.eluta_detail_limiter,
                origin_limiter=self.eluta_origin_limiter,
                detail_sessions=self.http_sessions if http_detail else None,
                search_source=plan.eluta_search_source,
                search_html_fallback=plan.eluta_search_html_fallback,
                retrieval_metrics=self.retrieval_metrics,
            )
            self.providers["eluta"] = provider
        return cast(ElutaProvider, provider)

    def get_jobbank_provider(self) -> JobBankProvider:
        provider = self.providers.get("jobbank")
        if provider is None:
            http_pages = self.retrieval_plan.jobbank == "http" and self.http_sessions is not None
            provider = JobBankProvider(
                self.browser,
                background_tasks=self.background_tasks,
                router=self.egress_router,
                http_sessions=self.http_sessions if http_pages else None,
                capability=self.retrieval_plan.jobbank_capability if http_pages else None,
                fallback_gate=self.browser_fallback_gate,
                retrieval_metrics=self.retrieval_metrics,
            )
            self.providers["jobbank"] = provider
        return cast(JobBankProvider, provider)

    def get_workbc_provider(self) -> WorkBCProvider:
        provider = self.providers.get("workbc")
        if provider is None:
            provider = WorkBCProvider(self.http_transport)
            self.providers["workbc"] = provider
        return cast(WorkBCProvider, provider)

    def retrieval_snapshot(self) -> dict[str, object]:
        """Which engine served what: the plan, per-strategy counts/latency, HTTP sessions, fallbacks."""
        snapshot: dict[str, object] = {
            "plan": self.retrieval_plan.describe(),
            "strategies": self.retrieval_metrics.snapshot(),
        }
        if self.http_sessions is not None:
            snapshot["http_sessions"] = self.http_sessions.metrics()
        if self.browser_fallback_gate is not None:
            snapshot["browser_fallback"] = self.browser_fallback_gate.metrics()
        eluta = self.providers.get("eluta")
        if isinstance(eluta, ElutaProvider):
            snapshot["eluta"] = eluta.metrics()
        return snapshot

    async def close_providers(self) -> None:
        provider = self.providers.get("eluta")
        if provider is not None:
            await cast(ElutaProvider, provider).close()


_NETWORK_SHUTDOWN_DEADLINE_SECONDS = 10.0


def _log_egress_summary(runtime: JobiliRuntime) -> None:
    """Log which egress sources carried this run (an on-demand run has no other record of it)."""
    try:
        log.info("retrieval_summary", extra={"retrieval": runtime.retrieval_snapshot()})
    except Exception:
        log.debug("retrieval summary unavailable", exc_info=True)
    try:
        metrics = runtime.egress_runtime.metrics()
    except Exception:
        log.debug("egress summary unavailable", exc_info=True)
        return
    log.info(
        "egress_summary",
        extra={
            key: metrics.get(key)
            for key in (
                "routes_by_source",
                "source_errors",
                "qualified_exits_by_capability",
                "selected_source_counts_by_capability",
                "direct_route_count",
            )
            if key in metrics
        },
    )


async def _shutdown_network_runtime(
    runtime: JobiliRuntime,
    *,
    deadline_seconds: float = _NETWORK_SHUTDOWN_DEADLINE_SECONDS,
) -> dict[str, Exception]:
    """Stop network producers and consumers concurrently, bounded by a deadline.

    Background/qualification tasks may be parked on shielded native BrowserOxide calls that only
    return once the browser is closed, so their cancellation must drain *while* egress routes are
    retired and the browser is closed — never before. Running the steps sequentially (qualification
    drain first, browser close later) let one stuck native navigation hang shutdown forever, which
    made SIGTERM/SIGINT appear to be ignored. The deadline bounds what remains of a stuck native
    call; process exit then does not wait for it (see ``jobili.app.run``).
    """

    errors: dict[str, Exception] = {}
    _log_egress_summary(runtime)
    runtime.background_tasks.cancel()
    steps: tuple[tuple[str, Callable[[], Coroutine[Any, Any, None]]], ...] = (
        ("qualification", runtime.qualification_runtime.close),
        ("egress", runtime.egress_runtime.close),
        ("browser", runtime.browser.close),
        ("background", runtime.background_tasks.drain),
    )
    http_sessions = getattr(runtime, "http_sessions", None)
    if http_sessions is not None:
        steps = (*steps, ("http_sessions", http_sessions.close))

    async def run_step(name: str, close: Callable[[], Coroutine[Any, Any, None]]) -> None:
        started = time.monotonic()
        try:
            await close()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            errors[name] = exc
        finally:
            log.info(
                "jobili runtime shutdown step finished",
                extra={"step": name, "elapsed_ms": round((time.monotonic() - started) * 1000)},
            )

    tasks = {name: asyncio.ensure_future(run_step(name, close)) for name, close in steps}
    _done, pending = await asyncio.wait(tasks.values(), timeout=max(deadline_seconds, 0.0))
    if pending:
        pending_names = sorted(name for name, task in tasks.items() if task in pending)
        log.warning(
            "jobili runtime shutdown deadline exceeded; abandoning stuck steps",
            extra={"pending_steps": pending_names, "deadline_seconds": deadline_seconds},
        )
        for name in pending_names:
            tasks[name].cancel()
            errors.setdefault(name, TimeoutError(f"shutdown step {name!r} exceeded its deadline"))
        # Give cancellation one short chance to unwind; do not wait on shielded native work.
        await asyncio.wait(pending, timeout=1.0)
    return errors


def configure_browseroxide_process_state() -> None:
    """Configure BrowserOxide's documented process-wide isolation controls."""
    if "BROWSER_OXIDE_PROXY" in os.environ:
        raise RuntimeConfigurationError(
            "BROWSER_OXIDE_PROXY",
            "must be unset because Jobili routes BrowserOxide through explicit native profiles",
        )
    os.environ["BROWSER_OXIDE_NO_SHARED_COOKIES"] = "1"
    os.environ["BROWSER_OXIDE_NO_SHARED_SESSION"] = "1"
    os.environ["BROWSER_OXIDE_NO_SHARED_ACCEPT_CH"] = "1"
    os.environ["BROWSER_OXIDE_NAV_BUDGET_MS"] = str(
        max(1, round(settings.jobili_browser_attempt_budget_seconds * 1000))
    )
    os.environ.pop("BROWSER_OXIDE_USE_SNAPSHOT", None)
    # Behind a proxy, an origin the exit cannot reach (commonly a blocked analytics host)
    # hangs until the connect timeout while the page's synchronous script loads wait on it.
    os.environ["BROWSER_OXIDE_CONNECT_TIMEOUT_MS"] = str(settings.jobili_browser_oxide_connect_timeout_ms)
    # Jobili routes around challenges rather than waiting them out; the engine's default
    # 90 s self-solve poll would otherwise hold every challenged page, outside any budget.
    os.environ["BROWSER_OXIDE_CHALLENGE_POLL_MS"] = str(settings.jobili_browser_oxide_challenge_poll_ms)


@asynccontextmanager
async def jobili_runtime(
    readiness: ServiceReadiness | None = None,
) -> AsyncIterator[JobiliRuntime]:
    readiness = readiness or ServiceReadiness()
    alias_repo = JobAliasRepository()
    detail_repo = JobDetailRepository()
    maintenance_repo = JobMaintenanceRepository()
    await get_store()
    configure_browseroxide_process_state()
    # BrowserOxide stays: it renders whatever HTTP cannot serve (browse_page render mode, the
    # employer-page fallback, Job Bank's bounded fallback) and is the whole engine when a rollout
    # switch sends an area back to "browser".
    browser = BrowserOxideClient()
    retrieval_plan = RetrievalPlan.from_settings(settings)
    http_sessions = (
        HttpRouteSessionClient(
            limit=settings.jobili_http_route_session_limit,
            concurrency=settings.jobili_http_route_concurrency,
            connect_timeout_seconds=settings.jobili_http_route_connect_timeout_seconds,
            request_timeout_seconds=settings.jobili_http_route_request_timeout_seconds,
            max_response_bytes=settings.jobili_http_route_max_response_bytes,
        )
        if retrieval_plan.needs_http_sessions
        else None
    )
    retrieval_metrics = RetrievalMetrics()
    browser_fallback_gate = BrowserFallbackGate(
        concurrency=settings.jobili_browser_fallback_concurrency,
        per_operation=retrieval_plan.jobbank_browser_fallbacks_per_operation,
        enabled=retrieval_plan.jobbank_browser_fallback,
    )
    log.info("jobili retrieval plan", extra={"retrieval_plan": retrieval_plan.describe()})
    egress = EgressRuntime.from_settings(settings)
    proxy_pool = ProxyPool(
        (),
        cooldown_seconds=settings.jobili_proxy_cooldown_seconds,
        failure_threshold=settings.jobili_proxy_failure_threshold,
        reputation_cooldown_seconds=settings.jobili_proxy_reputation_cooldown_seconds,
        healthy_retirement_cooldown_seconds=(settings.jobili_nord_openvpn_healthy_reuse_cooldown_seconds),
        exit_min_interval_seconds=settings.jobili_proxy_exit_min_interval_seconds,
        source_max_concurrency=getattr(egress, "pool_source_max_concurrency", None),
        source_healthy_retirement_floor=getattr(
            egress,
            "pool_source_healthy_retirement_floor",
            None,
        ),
        source_exit_budget_rotation_interval=getattr(
            egress,
            "pool_source_exit_budget_rotation_interval",
            None,
        ),
    )
    egress.attach_pool(proxy_pool)
    egress_router = EgressRouter(proxy_pool)
    full_detail = retrieval_plan.eluta_full_detail_capability
    jobbank_capability = retrieval_plan.jobbank_capability
    eluta_search_requirement = build_eluta_search_requirement(detail_capability=full_detail)
    eluta_detail_requirement = build_eluta_detail_requirement(detail_capability=full_detail)
    # Declared up front: qualification pays the same per-exit budget and sizes the warm fleet by it.
    proxy_pool.register_requirement(eluta_detail_requirement)
    eluta_search_limiter = make_limiter(
        settings.jobili_eluta_search_rate_limit_calls,
        settings.jobili_eluta_search_rate_limit_period_seconds,
    )
    eluta_detail_limiter = make_limiter(
        settings.jobili_eluta_detail_rate_limit_calls,
        settings.jobili_eluta_detail_rate_limit_period_seconds,
    )
    eluta_qualification_limiter = make_limiter(
        settings.jobili_eluta_qualification_rate_limit_calls,
        settings.jobili_eluta_qualification_rate_limit_period_seconds,
    )
    # One ceiling on Eluta origin requests across every exit, serving and qualification alike.
    eluta_origin_limiter = make_limiter(
        settings.jobili_eluta_origin_rate_limit_calls,
        settings.jobili_eluta_origin_rate_limit_period_seconds,
    )
    http_transport = HttpTransport(
        router=egress_router,
        retry_attempts=settings.jobili_proxy_request_route_attempts,
        connect_timeout_seconds=settings.jobili_proxy_request_connect_timeout_seconds,
    )
    # A retired route's sessions go with it, in every engine that holds one: BrowserOxide's
    # native sessions, the HTTP route sessions, and the httpx clients pooled per proxy.
    egress.bind_route_retirement_observer(_route_retirement_observer(browser, http_sessions, http_transport))
    qualification_probes: dict[RouteCapability, CapabilityProbe] = {
        GENERIC_STATIC: GenericHttpxProbe(
            url=settings.jobili_egress_probe_url,
            timeout_seconds=settings.jobili_egress_probe_timeout_seconds,
        )
    }
    enabled_provider_ids = set(settings.enabled_provider_ids)
    eluta_http = retrieval_plan.eluta == "http" and http_sessions is not None
    if "eluta" in enabled_provider_ids:
        qualification_probes[ELUTA_STATIC] = ElutaStaticProbe(
            pool=proxy_pool,
            timeout_seconds=settings.jobili_egress_probe_timeout_seconds,
            limiter=eluta_search_limiter,
            background_limiter=eluta_qualification_limiter,
            route_sessions=http_sessions if eluta_http else None,
        )
        eluta_probe_targets = ElutaProbeTargetSupplier(
            egress_router,
            proxy_pool,
            timeout_seconds=settings.jobili_egress_probe_timeout_seconds,
            http=(ElutaHttpClient(proxy_pool=proxy_pool, route_sessions=http_sessions) if eluta_http else None),
        )
        qualification_probes[full_detail] = ElutaFullDetailProbe(
            browser,
            eluta_probe_targets,
            pool=proxy_pool,
            timeout_seconds=settings.jobili_eluta_full_detail_cold_budget_seconds,
            limiter=eluta_detail_limiter,
            background_limiter=eluta_qualification_limiter,
            origin_limiter=eluta_origin_limiter,
            sessions=http_sessions if eluta_http else None,
            capability=full_detail,
        )
    if "jobbank" in enabled_provider_ids:
        if retrieval_plan.jobbank == "http" and http_sessions is not None:
            qualification_probes[jobbank_capability] = JobBankHttpProbe(
                http_sessions, timeout_seconds=settings.jobili_jobbank_browser_attempt_budget_seconds
            )
        else:
            qualification_probes[jobbank_capability] = JobBankBrowserProbe(
                browser, timeout_seconds=settings.jobili_jobbank_browser_attempt_budget_seconds
            )
    if "workbc" in enabled_provider_ids:
        qualification_probes[WORKBC_STATIC] = WorkBcStaticProbe(
            timeout_seconds=settings.jobili_egress_probe_timeout_seconds
        )
    qualification_runtime = RouteQualificationRuntime(
        proxy_pool,
        qualification_probes,
        ttl_seconds=settings.jobili_route_qualification_ttl_seconds,
        reputation_cooldown_seconds=(settings.jobili_route_qualification_reputation_cooldown_seconds),
        concurrency=settings.jobili_route_qualification_concurrency,
        warm_target=settings.jobili_route_qualification_warm_target,
        warm_targets={
            ELUTA_STATIC: settings.jobili_eluta_full_detail_capacity_target,
            full_detail: settings.jobili_eluta_full_detail_capacity_target,
        },
        capacity_targets_rps={
            full_detail: settings.jobili_eluta_detail_operating_target_rps,
        },
        capacity_max_in_flight_per_exit={
            full_detail: 1,
        },
        source_diversity_targets={
            ELUTA_STATIC: 2,
            full_detail: 2,
        },
        candidate_preferences={
            full_detail: (ELUTA_STATIC, GENERIC_STATIC),
            jobbank_capability: (GENERIC_STATIC,),
            WORKBC_STATIC: (GENERIC_STATIC,),
        },
    )
    search_cache = SearchResultCache(
        ttl_seconds=settings.jobili_search_cache_ttl_seconds,
        maxsize=settings.jobili_search_cache_maxsize,
        provider_ids=settings.enabled_provider_ids,
    )
    detail_fetch_coalescer = DetailFetchCoalescer()

    async with asyncio.TaskGroup() as task_group:
        background_tasks = ApplicationTaskSpawner(task_group)
        runtime = JobiliRuntime(
            alias_repo=alias_repo,
            detail_repo=detail_repo,
            maintenance_repo=maintenance_repo,
            browser=browser,
            http_transport=http_transport,
            maintenance=CacheMaintenance(),
            search_cache=search_cache,
            detail_fetch_coalescer=detail_fetch_coalescer,
            background_tasks=background_tasks,
            proxy_pool=proxy_pool,
            egress_router=egress_router,
            egress_runtime=egress,
            qualification_runtime=qualification_runtime,
            eluta_search_requirement=eluta_search_requirement,
            eluta_detail_requirement=eluta_detail_requirement,
            eluta_search_limiter=eluta_search_limiter,
            eluta_detail_limiter=eluta_detail_limiter,
            eluta_origin_limiter=eluta_origin_limiter,
            readiness=readiness,
            apply_url_resolver=ApplyUrlResolver(
                http_transport,
                excluded_hosts=INTERNAL_PROVIDER_HOSTS,
            ),
            retrieval_plan=retrieval_plan,
            http_sessions=http_sessions,
            retrieval_metrics=retrieval_metrics,
            browser_fallback_gate=browser_fallback_gate,
        )
        readiness.bind_route_check(lambda: _enabled_provider_routes_ready(runtime))
        readiness.bind_diagnostics(
            lambda: {
                provider_id: {
                    "functional_ready": snapshot.functional_ready,
                    "slo_ready": snapshot.slo_ready,
                    "operating_target_rps": snapshot.operating_target_rps,
                    "estimated_capacity_rps": snapshot.estimated_capacity_rps,
                    "qualified_exits": snapshot.qualified_exits,
                    "qualified_sources": snapshot.qualified_sources,
                }
                for provider_id in settings.enabled_provider_ids
                for snapshot in (runtime.provider_capacity_snapshot(provider_id),)
            }
        )

        def update_readiness_from_routes() -> None:
            qualification_runtime.notify_routes_changed()
            if _enabled_provider_routes_ready(runtime):
                readiness.mark_ready()

        egress.bind_routes_updated(update_readiness_from_routes)
        update_readiness_from_routes()
        # Before any exit qualifies (a local store read): a provider remembers the exits it gated
        # across our restarts.
        await _restore_exit_budgets(runtime)
        background_tasks.create_task(_persist_exit_budgets_periodically(runtime), name="exit-budget-persistence")
        background_tasks.create_task(_bootstrap_egress(runtime), name="egress-bootstrap")
        background_tasks.create_task(
            _run_stale_job_prune(
                maintenance_repo,
                retention_days=settings.jobili_job_retention_days,
            ),
            name="job-retention-startup-cleanup",
        )
        log.info(
            "jobili runtime initialized",
            extra={"enabled_provider_ids": settings.enabled_provider_ids},
        )
        try:
            yield runtime
        finally:
            log.info("jobili runtime shutdown started")
            log.info("jobili runtime egress shutdown starting")
            network_errors = await _shutdown_network_runtime(runtime)
            log.info("jobili runtime background tasks stopped")
            if "egress" in network_errors:
                log.warning(
                    "jobili runtime egress shutdown failed",
                    extra={"error_type": type(network_errors["egress"]).__name__},
                )
            else:
                log.info("jobili runtime egress shutdown completed")
            if "browser" in network_errors:
                log.warning(
                    "jobili runtime browser shutdown failed",
                    extra={"error_type": type(network_errors["browser"]).__name__},
                )
            try:
                resource_names = (
                    "providers",
                    "search_cache",
                    "detail_fetch_coalescer",
                    "http_transport",
                )
                resource_results = await asyncio.gather(
                    runtime.close_providers(),
                    search_cache.close(),
                    detail_fetch_coalescer.close(),
                    http_transport.close(),
                    return_exceptions=True,
                )
                for resource_name, resource_result in zip(
                    resource_names,
                    resource_results,
                    strict=True,
                ):
                    if isinstance(resource_result, BaseException):
                        log.warning(
                            "jobili runtime resource shutdown failed",
                            extra={
                                "resource": resource_name,
                                "error_type": type(resource_result).__name__,
                            },
                        )
            finally:
                if runtime.proxy_pool.exit_budgets_dirty:
                    await _save_exit_budgets(runtime)
                await close_store()
                log.info("jobili runtime shutdown completed")


EXIT_BUDGET_SAVE_INTERVAL_SECONDS = 30.0


async def _restore_exit_budgets(runtime: JobiliRuntime) -> None:
    try:
        rows = await ExitBudgetRepository(get_store).load()
        restored = runtime.proxy_pool.import_exit_budgets(rows, wall_now=time.time())
    except Exception:
        log.warning("exit budget restore failed", exc_info=True)
        return
    if restored:
        log.info("exit budgets restored", extra={"exits": restored})


async def _save_exit_budgets(runtime: JobiliRuntime) -> None:
    try:
        await ExitBudgetRepository(get_store).replace(runtime.proxy_pool.export_exit_budgets(wall_now=time.time()))
    except Exception:
        log.warning("exit budget save failed", exc_info=True)


async def _persist_exit_budgets_periodically(runtime: JobiliRuntime) -> None:
    while True:
        await asyncio.sleep(EXIT_BUDGET_SAVE_INTERVAL_SECONDS)
        if runtime.proxy_pool.exit_budgets_dirty:
            await _save_exit_budgets(runtime)


async def _bootstrap_egress(runtime: JobiliRuntime) -> None:
    try:
        # Stop helpers orphaned by an earlier SIGKILLed run (they would otherwise hold the
        # helper ports) and make sure this run's helpers die with it.
        configure_helper_supervision(settings.jobili_egress_state_dir / "run")
        await runtime.egress_runtime.start_retirement_task(runtime.background_tasks)
        await runtime.egress_runtime.start_capacity_tasks(runtime.background_tasks)
        await runtime.qualification_runtime.start()
        await runtime.egress_runtime.start()
        await runtime.qualification_runtime.ensure_warm(GENERIC_STATIC, target=1)
        require_bootstrap_seed(runtime.proxy_pool)
        await runtime.egress_runtime.start_remote_sources(runtime.http_transport)
        runtime.qualification_runtime.notify_routes_changed()
        await runtime.egress_runtime.start_refresh_tasks(runtime.background_tasks)
        if _enabled_provider_routes_ready(runtime):
            runtime.readiness.mark_ready()
            return
        runtime.readiness.mark_degraded("required routes unavailable")
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("egress bootstrap failed", extra={"error_type": type(exc).__name__})
        if _enabled_provider_routes_ready(runtime):
            runtime.readiness.mark_ready()
        else:
            runtime.readiness.mark_degraded(type(exc).__name__)


def _plan_of(runtime: object) -> RetrievalPlan:
    """The runtime's startup plan (the current settings' plan for a partially built runtime)."""
    plan = getattr(runtime, "retrieval_plan", None)
    return plan if isinstance(plan, RetrievalPlan) else active_plan()


def _route_retirement_observer(
    browser: BrowserClient,
    http_sessions: HttpRouteSessionClient | None,
    http_transport: HttpTransport,
) -> Callable[[str], Coroutine[Any, Any, None]]:
    async def retire(route_id: str) -> None:
        errors: list[BaseException] = []
        for retire_one in (
            browser.retire_route_session,
            *((http_sessions.retire_route_session,) if http_sessions is not None else ()),
            http_transport.retire_route,
        ):
            try:
                await retire_one(route_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # one engine failing must not keep the others' sessions alive
                errors.append(exc)
        if errors:
            raise errors[0]

    return retire


def _provider_capabilities(provider_id: str, plan: RetrievalPlan | None = None) -> tuple[RouteCapability, ...]:
    plan = plan or active_plan()
    if provider_id == "eluta":
        return (ELUTA_STATIC, plan.eluta_full_detail_capability)
    if provider_id == "jobbank":
        return (plan.jobbank_capability,)
    if provider_id == "workbc":
        return (WORKBC_STATIC,)
    return ()


def _provider_operation_capabilities(
    provider_id: str,
    operation: ProviderRouteOperation,
    plan: RetrievalPlan | None = None,
) -> tuple[RouteCapability, ...]:
    plan = plan or active_plan()
    if provider_id == "eluta":
        return (ELUTA_STATIC,) if operation == "search" else (plan.eluta_full_detail_capability,)
    return _provider_capabilities(provider_id, plan)


def _required_provider_capabilities(plan: RetrievalPlan | None = None) -> tuple[RouteCapability, ...]:
    return tuple(
        capability
        for provider_id in settings.enabled_provider_ids
        for capability in _provider_capabilities(provider_id, plan)
    )


def _enabled_provider_routes_ready(runtime: JobiliRuntime) -> bool:
    if (
        runtime.proxy_pool.available_capability_exit_count(GENERIC_STATIC)
        < settings.jobili_egress_startup_ready_exit_count
    ):
        return False
    return all(
        runtime.proxy_pool.available_capability_exit_count(capability) >= 1
        for capability in _required_provider_capabilities(_plan_of(runtime))
    )


def schedule_stale_job_prune(runtime: JobiliRuntime, repo: JobMaintenanceRepository) -> None:
    retention_days = settings.jobili_job_retention_days
    if retention_days <= 0:
        return

    maintenance = runtime.maintenance
    now = datetime.now(UTC)
    interval = timedelta(seconds=max(settings.jobili_job_retention_cleanup_interval_seconds, 0))
    if (
        maintenance.last_job_retention_cleanup_at is not None
        and now - maintenance.last_job_retention_cleanup_at < interval
    ):
        return
    if maintenance.lock.locked():
        return

    maintenance.last_job_retention_cleanup_at = now
    runtime.background_tasks.create_task(
        _prune_stale_jobs_task(runtime, repo, retention_days=retention_days),
        name="job-retention-cleanup",
    )


async def maybe_prune_stale_jobs(runtime: JobiliRuntime, repo: JobMaintenanceRepository) -> None:
    retention_days = settings.jobili_job_retention_days
    if retention_days <= 0:
        return

    maintenance = runtime.maintenance
    now = datetime.now(UTC)
    interval = timedelta(seconds=max(settings.jobili_job_retention_cleanup_interval_seconds, 0))
    if (
        maintenance.last_job_retention_cleanup_at is not None
        and now - maintenance.last_job_retention_cleanup_at < interval
    ):
        return
    if maintenance.lock.locked():
        return

    async with maintenance.lock:
        now = datetime.now(UTC)
        if (
            maintenance.last_job_retention_cleanup_at is not None
            and now - maintenance.last_job_retention_cleanup_at < interval
        ):
            return
        maintenance.last_job_retention_cleanup_at = now
        await _run_stale_job_prune(repo, retention_days=retention_days)


async def _prune_stale_jobs_task(
    runtime: JobiliRuntime, repo: JobMaintenanceRepository, *, retention_days: int
) -> None:
    maintenance = runtime.maintenance
    async with maintenance.lock:
        await _run_stale_job_prune(repo, retention_days=retention_days)


async def _run_stale_job_prune(repo: JobMaintenanceRepository, *, retention_days: int) -> None:
    try:
        result = await repo.prune_stale_jobs(retention_days=retention_days)
    except Exception:
        log.warning("job retention cleanup failed", exc_info=True)
        return
    if result.deleted_details or result.deleted_aliases:
        log.info(
            "job retention cleanup pruned stale jobs",
            extra={
                "deleted_details": result.deleted_details,
                "deleted_aliases": result.deleted_aliases,
                "cutoff": result.cutoff.isoformat(),
            },
        )
