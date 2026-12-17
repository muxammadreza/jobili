from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol, cast

import aiolimiter
from curl_cffi.requests import Response
from curl_cffi.requests.exceptions import RequestException as CurlRequestException

from jobili.browser.errors import (
    BrowserAdmissionTimeoutError,
    BrowserBudgetExhaustedError,
    BrowserTransientError,
)
from jobili.browser.protocol import BrowserClient
from jobili.proxy import (
    EgressRouter,
    ProxyEndpoint,
    ProxyPool,
    ProxyUnavailableError,
    RouteCapability,
    RouteRequirement,
    RouteTransportError,
)
from jobili.transport.http import create_proxy_httpx_client

if TYPE_CHECKING:
    from jobili.retrieval.protocol import RouteSessionSource
    from jobili.transport.route_session import HttpRouteSessionClient, RoutedHttpResponse

# Route capabilities say what an exit has *proven* it can do for a provider, and over which
# transport (``transport_mode`` decides which endpoints are candidates: "static" = usable by the HTTP
# clients, "browser" = usable by BrowserOxide). They are kept apart on purpose:
#
# * reaching a provider over HTTP (search listings)        -> ``eluta/static``, ``workbc/static``
# * a complete job detail *and* its applicant link, as one -> ``eluta/full-detail``
#   transaction on one exit (Eluta counts both against one
#   per-exit quota, so they share one exit budget)
# * serving server-rendered pages over HTTP                 -> ``jobbank/http``
# * serving pages through BrowserOxide (rendering allowed)  -> ``jobbank/browser``
#
# An exit qualified for search is never treated as qualified for full detail, and an exit that
# serves HTTP is never required to pass a browser admission it would not use. The HTTP-first
# variants share the key of their browser twin where the provider's per-exit budget is the same
# (``eluta/full-detail``), so persisted exit spend carries over when the rollout switch flips.
# ``jobili.retrieval.plan.RetrievalPlan`` picks the active variant at startup.
GENERIC_STATIC = RouteCapability(None, "static", "static")
ELUTA_STATIC = RouteCapability("eluta", "static", "static")
ELUTA_FULL_DETAIL = RouteCapability("eluta", "full-detail", "browser")
ELUTA_FULL_DETAIL_HTTP = RouteCapability("eluta", "full-detail", "static")
JOBBANK_BROWSER = RouteCapability("jobbank", "browser", "browser")
JOBBANK_HTTP = RouteCapability("jobbank", "http", "static")
WORKBC_STATIC = RouteCapability("workbc", "static", "static")

log = logging.getLogger(__name__)


class CapabilityProbe(Protocol):
    async def qualify(self, route: ProxyEndpoint) -> float: ...


class QualificationFailureKind(StrEnum):
    TRANSPORT = "transport"
    REPUTATION = "reputation"
    RATE_LIMIT = "rate_limit"
    CONTRACT_DRIFT = "contract_drift"
    # The probe could not prove or disprove the capability (for example Eluta's
    # per-(exit, query) quota on the probe query). No penalty; retried later.
    INCONCLUSIVE = "inconclusive"


class QualificationFailure(Exception):
    """A probe verdict about one candidate route.

    ``capability_scoped`` limits a reputation/rate-limit penalty to the probed capability
    instead of every capability of the same provider: a provider can refuse one transaction
    (for example Eluta's apply-redirect gate) while still serving the others from that exit.
    ``prerequisite_unavailable`` marks an inconclusive result caused by something shared by
    every candidate (for example no probe target), so the rest of the refill pass would only
    repeat it.
    """

    def __init__(
        self,
        kind: QualificationFailureKind,
        reason: str,
        retry_after_seconds: float | None = None,
        *,
        capability_scoped: bool = False,
        prerequisite_unavailable: bool = False,
    ) -> None:
        super().__init__(f"{kind.value}: {reason}")
        self.kind = kind
        self.reason = reason
        self.retry_after_seconds = retry_after_seconds
        self.capability_scoped = capability_scoped
        self.prerequisite_unavailable = prerequisite_unavailable


class _ProbeDeadlineExceeded(Exception):
    """The runtime's own per-probe deadline expired (not a timeout raised by the probe)."""


@dataclass(frozen=True, slots=True)
class ElutaProbeTarget:
    provider_job_id: str
    detail_url: str
    apply_url: str


class ElutaProbeTargetProvider(Protocol):
    async def get(self) -> ElutaProbeTarget: ...


class RouteQualificationRuntime:
    def __init__(
        self,
        pool: ProxyPool,
        probes: Mapping[RouteCapability, CapabilityProbe],
        *,
        ttl_seconds: float = 900.0,
        reputation_cooldown_seconds: float = 300.0,
        concurrency: int = 8,
        warm_target: int = 64,
        warm_targets: Mapping[RouteCapability, int] | None = None,
        capacity_targets_rps: Mapping[RouteCapability, float] | None = None,
        capacity_max_in_flight_per_exit: Mapping[RouteCapability, int] | None = None,
        source_diversity_targets: Mapping[RouteCapability, int] | None = None,
        candidate_preferences: Mapping[RouteCapability, tuple[RouteCapability, ...]] | None = None,
        probe_timeout_seconds: float = 60.0,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("qualification TTL must be positive")
        if probe_timeout_seconds <= 0:
            raise ValueError("qualification probe timeout must be positive")
        if reputation_cooldown_seconds < 0:
            raise ValueError("qualification cooldown must be non-negative")
        if concurrency <= 0:
            raise ValueError("qualification concurrency must be positive")
        if warm_target <= 0:
            raise ValueError("qualification warm target must be positive")
        self._pool = pool
        self._probes = dict(probes)
        self._ttl_seconds = float(ttl_seconds)
        self._reputation_cooldown_seconds = float(reputation_cooldown_seconds)
        self._warm_target = int(warm_target)
        self._warm_targets = {
            capability: max(int(target), 1)
            for capability, target in (warm_targets or {}).items()
        }
        self._capacity_targets_rps = {
            capability: max(float(target), 0.0)
            for capability, target in (capacity_targets_rps or {}).items()
        }
        self._capacity_max_in_flight_per_exit = {
            capability: max(int(limit), 1)
            for capability, limit in (capacity_max_in_flight_per_exit or {}).items()
        }
        self._source_diversity_targets = {
            capability: max(int(target), 1)
            for capability, target in (source_diversity_targets or {}).items()
        }
        self._candidate_preferences = {
            capability: tuple(preferences)
            for capability, preferences in (candidate_preferences or {}).items()
        }
        self._concurrency = int(concurrency)
        # One probe that never returns (an unbounded lease/limiter/route-session wait, or a proxy
        # that accepts the connection and then stalls) would otherwise hold its refill pass, and
        # with it every later re-qualification of that capability, forever.
        self._probe_timeout_seconds = float(probe_timeout_seconds)
        # Last probe outcome per route, read once by the per-probe log line.
        self._last_outcome: dict[str, str] = {}
        self._semaphores = {
            capability: asyncio.Semaphore(int(concurrency)) for capability in self._probes
        }
        self._tasks: set[asyncio.Task[None]] = set()
        self._refill_tasks: dict[RouteCapability, asyncio.Task[None]] = {}
        self._refill_dirty: set[RouteCapability] = set()
        self._started = False
        self._closed = False
        self._ensure_locks = {capability: asyncio.Lock() for capability in self._probes}
        self.success_count = 0
        self.failure_count = 0
        self.transport_failure_count = 0
        self.reputation_failure_count = 0
        self.rate_limit_failure_count = 0
        self.contract_drift_count = 0
        self.probe_timeout_count = 0
        self._starved_capabilities: set[RouteCapability] = set()
        self._pool.bind_capability_change_callback(self.notify_capability_changed)

    @property
    def capabilities(self) -> tuple[RouteCapability, ...]:
        return tuple(self._probes)

    async def start(self) -> None:
        if self._closed:
            raise RuntimeError("qualification runtime is closed")
        self._started = True
        self.notify_routes_changed()
        maintenance = asyncio.create_task(self._run_maintenance(), name="qualification-maintenance")
        self._tasks.add(maintenance)
        maintenance.add_done_callback(self._tasks.discard)

    async def _run_maintenance(self) -> None:
        """Re-run warm-target checks on a timer.

        Refill is otherwise event-driven, but qualification TTLs and capability cooldowns expire by
        the clock: after a burst of challenges cools every exit, nothing would re-probe them or wake
        capability waiters until some unrelated event. The check is cheap when targets are met.
        """
        interval = min(max(self._reputation_cooldown_seconds / 4, 15.0), max(self._ttl_seconds / 4, 15.0), 60.0)
        while not self._closed:
            await asyncio.sleep(interval)
            prune = getattr(self._pool, "prune_expired_state", None)
            if callable(prune):
                prune()
            await self._pool.notify_waiters()
            self.notify_routes_changed()
            self._log_starvation_transitions()

    def _log_starvation_transitions(self) -> None:
        """Log when a capability loses (or regains) every bindable exit.

        Readiness only reports a sanitized 503; without this, a stalled refill was invisible.
        """
        for capability in self._probes:
            available = self._pool.available_capability_exit_count(capability)
            starved = available == 0
            if starved and capability not in self._starved_capabilities:
                self._starved_capabilities.add(capability)
                refill = self._refill_tasks.get(capability)
                log.warning(
                    "route_qualification_capability_starved",
                    extra={
                        "capability": capability.key,
                        "refill_active": refill is not None and not refill.done(),
                        "candidates": len(self._pool.available_endpoints_for(capability.transport_mode)),
                        **self.metrics(),
                    },
                )
            elif not starved and capability in self._starved_capabilities:
                self._starved_capabilities.discard(capability)
                log.info(
                    "route_qualification_capability_recovered",
                    extra={"capability": capability.key, "available_exits": available},
                )

    def notify_routes_changed(self) -> None:
        if not self._started or self._closed:
            return
        for capability in self._probes:
            self.notify_capability_changed(capability)

    def notify_capability_changed(self, capability: RouteCapability) -> None:
        if not self._started or self._closed or capability not in self._probes:
            return
        current = self._refill_tasks.get(capability)
        if current is not None and not current.done():
            self._refill_dirty.add(capability)
            return
        task = asyncio.create_task(
            self._run_refill(capability),
            name=f"qualify-{capability.key}",
        )
        self._refill_tasks[capability] = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run_refill(self, capability: RouteCapability) -> None:
        try:
            while True:
                self._refill_dirty.discard(capability)
                await self._ensure_warm_background(capability)
                if capability not in self._refill_dirty:
                    return
        finally:
            if self._refill_tasks.get(capability) is asyncio.current_task():
                self._refill_tasks.pop(capability, None)

    async def _ensure_warm_background(self, capability: RouteCapability) -> None:
        try:
            await self.ensure_warm(capability)
        except asyncio.CancelledError:
            raise
        except Exception:
            return

    def metrics(self) -> dict[str, object]:
        return {
            "active_refill_tasks": sum(
                1 for task in self._refill_tasks.values() if not task.done()
            ),
            "active_refill_capabilities": sorted(
                capability.key
                for capability, task in self._refill_tasks.items()
                if not task.done()
            ),
            "qualification_success_total": self.success_count,
            "qualification_failure_total": self.failure_count,
            "qualification_transport_failure_count": self.transport_failure_count,
            "qualification_reputation_failure_count": self.reputation_failure_count,
            "qualification_rate_limit_failure_count": self.rate_limit_failure_count,
            "qualification_contract_drift_count": self.contract_drift_count,
            "qualification_probe_timeout_count": self.probe_timeout_count,
        }

    @staticmethod
    def _identity(route: ProxyEndpoint) -> str:
        return route.observed_exit_ip or f"route:{route.id}"

    async def ensure_warm(
        self, capability: RouteCapability, *, target: int | None = None
    ) -> None:
        if self._closed:
            return
        probe = self._probes.get(capability)
        if probe is None:
            raise KeyError(f"no probe registered for {capability.key}")
        async with self._ensure_locks[capability]:
            target_count = (
                self._warm_targets.get(capability, self._warm_target)
                if target is None
                else max(int(target), 1)
            )
            capacity_target_rps = self._capacity_targets_rps.get(capability)
            max_in_flight_per_exit = self._capacity_max_in_flight_per_exit.get(capability, 1)

            def target_is_satisfied() -> bool:
                if self._pool.available_capability_exit_count(capability) < target_count:
                    return False
                source_target = self._source_diversity_targets.get(capability)
                if (
                    source_target is not None
                    and self._pool.available_capability_source_count(capability) < source_target
                ):
                    return False
                if capacity_target_rps is None:
                    return True
                return self._pool.estimated_capability_capacity_rps(
                    capability,
                    max_in_flight_per_exit=max_in_flight_per_exit,
                ) >= capacity_target_rps

            if target_is_satisfied():
                return
            # The candidate set is re-read before every batch rather than snapshotted once per
            # pass: a pass over a large public fleet can run for many minutes, and a snapshot
            # would hide routes added meanwhile (fresh tunnels, rotated circuits) and exits whose
            # cooldown expired, which is exactly the capacity that restores readiness.
            attempted_identities: set[str] = set()
            attempts_by_source: dict[str, int] = {}
            while True:
                if target_is_satisfied():
                    return
                candidates = self._pass_candidates(capability, attempted_identities, attempts_by_source)
                if not candidates:
                    return
                batch = candidates[: self._concurrency]
                for route in batch:
                    attempted_identities.add(self._identity(route))
                    attempts_by_source[route.source] = attempts_by_source.get(route.source, 0) + 1
                outcomes = await asyncio.gather(
                    *(self._qualify_one(capability, probe, route) for route in batch)
                )
                if any(outcomes):
                    # A shared prerequisite (such as the probe target) is unavailable, so every
                    # remaining candidate would fail the same way. The maintenance tick retries.
                    return

    def _pass_candidates(
        self,
        capability: RouteCapability,
        attempted_identities: set[str],
        attempts_by_source: Mapping[str, int],
    ) -> list[ProxyEndpoint]:
        representatives: dict[str, ProxyEndpoint] = {}
        # An exit is only worth probing if it can still serve after paying for the probe.
        probe_requests = int(getattr(self._probes.get(capability), "exit_cost", 0))
        # Retired or transport-cooled routes cannot be leased; probing them would only turn
        # local unavailability into a capability cooldown on their exit.
        for route in self._pool.available_endpoints_for(capability.transport_mode):
            identity = self._identity(route)
            if identity in attempted_identities:
                continue
            if self._pool.has_capability(route.id, capability):
                continue
            if self._pool.capability_is_in_cooldown(route.id, capability):
                continue
            if self._pool.exit_budget_spent(capability, route, reserve=probe_requests):
                # Probing would only spend what the provider has left for the exit and get it
                # sandboxed; it is qualified again once its budget window has passed.
                continue
            representatives.setdefault(identity, route)
        candidates = list(representatives.values())
        preferences = self._candidate_preferences.get(capability, ())
        if preferences:
            def preference_key(route: ProxyEndpoint) -> tuple[object, ...]:
                score: list[object] = []
                for preferred in preferences:
                    record = self._pool.capability_record(route.id, preferred)
                    latency = record.ewma_latency_ms if record is not None else None
                    score.extend(
                        (
                            record is None,
                            latency is None,
                            latency if latency is not None else float("inf"),
                        )
                    )
                score.append(route.id)
                return tuple(score)

            candidates.sort(key=preference_key)
        # Round-robin across sources, continuing the rotation of earlier batches in this pass so
        # one large source cannot crowd out the others.
        source_order: dict[str, int] = {}
        bucket_positions: dict[str, int] = {}
        ranked: list[tuple[int, int, int, ProxyEndpoint]] = []
        for index, route in enumerate(candidates):
            source_order.setdefault(route.source, len(source_order))
            position = bucket_positions.get(route.source, 0)
            bucket_positions[route.source] = position + 1
            ranked.append(
                (
                    attempts_by_source.get(route.source, 0) + position,
                    source_order[route.source],
                    index,
                    route,
                )
            )
        ranked.sort(key=lambda item: item[:3])
        return [route for *_, route in ranked]

    async def _run_probe(self, probe: CapabilityProbe, route: ProxyEndpoint) -> float:
        deadline = asyncio.timeout(self._probe_timeout_seconds)
        try:
            async with deadline:
                return await probe.qualify(route)
        except TimeoutError:
            if deadline.expired():
                raise _ProbeDeadlineExceeded from None
            raise

    async def _qualify_one(
        self,
        capability: RouteCapability,
        probe: CapabilityProbe,
        route: ProxyEndpoint,
    ) -> bool:
        """Probe one candidate; return True when the rest of the pass cannot succeed either."""
        semaphore = self._semaphores[capability]
        async with semaphore:
            started = time.monotonic()
            outcome = "error"
            try:
                return await self._qualify_one_locked(capability, probe, route, started)
            finally:
                if getattr(probe, "exit_cost", 0) or getattr(probe, "log_each_probe", False):
                    # Probes that spend a provider's per-exit budget, or that serve a capability
                    # with few exits, are logged one line each, so a stalled supply can be traced
                    # to its sources and failure kinds.
                    outcome = self._last_outcome.pop(route.id, outcome)
                    log.info(
                        "route_qualification_probe",
                        extra={
                            "capability": capability.key,
                            "route_id": route.id,
                            "route_source": route.source,
                            "outcome": outcome,
                            "elapsed_ms": round((time.monotonic() - started) * 1000),
                        },
                    )

    async def _qualify_one_locked(
        self,
        capability: RouteCapability,
        probe: CapabilityProbe,
        route: ProxyEndpoint,
        started: float,
    ) -> bool:
        outcomes = self._last_outcome
        try:
            latency_ms = await self._run_probe(probe, route)
            if latency_ms < 0:
                latency_ms = (time.monotonic() - started) * 1000
            await self._pool.qualify(
                route.id,
                capability,
                ttl_seconds=self._ttl_seconds,
                latency_ms=latency_ms,
            )
            self.success_count += 1
            outcomes[route.id] = "qualified"
        except asyncio.CancelledError:
            raise
        except QualificationFailure as exc:
            outcomes[route.id] = f"{exc.kind.value}: {exc}"
            self.failure_count += 1
            if exc.kind is QualificationFailureKind.TRANSPORT:
                self.transport_failure_count += 1
                await self._pool.record_failure(route)
            elif exc.kind is QualificationFailureKind.CONTRACT_DRIFT:
                self.contract_drift_count += 1
            elif exc.kind is QualificationFailureKind.INCONCLUSIVE:
                return exc.prerequisite_unavailable
            else:
                if exc.kind is QualificationFailureKind.RATE_LIMIT:
                    self.rate_limit_failure_count += 1
                else:
                    self.reputation_failure_count += 1
                provider_capabilities = (
                    (capability,)
                    if exc.capability_scoped
                    else tuple(
                        candidate
                        for candidate in self._probes
                        if candidate.provider_id == capability.provider_id
                    )
                )
                await self._pool.invalidate_capabilities(
                    route.id,
                    provider_capabilities,
                    cooldown_seconds=(
                        exc.retry_after_seconds
                        if exc.retry_after_seconds is not None
                        else self._reputation_cooldown_seconds
                    ),
                    by_exit_ip=True,
                    # A provider's Retry-After is used as given; our own cooldown doubles for an
                    # exit that keeps failing, so a gated exit is not re-flagged every 30 s.
                    backoff=exc.retry_after_seconds is None,
                )
        except _ProbeDeadlineExceeded:
            # Where the probe stalled is unknown (a local wait or the route itself), so the
            # exit is not penalised; the next pass simply tries it again.
            outcomes[route.id] = "probe_timeout"
            self.failure_count += 1
            self.probe_timeout_count += 1
            log.warning(
                "route_qualification_probe_timed_out",
                extra={
                    "capability": capability.key,
                    "route_id": route.id,
                    "route_source": route.source,
                    "timeout_seconds": self._probe_timeout_seconds,
                },
            )
        except ProxyUnavailableError:
            # The candidate could not be leased (retired/cooled down/replaced meanwhile). That is
            # local unavailability, not a verdict from the provider about the exit.
            outcomes[route.id] = "unleasable"
            self.failure_count += 1
        except (RouteTransportError, CurlRequestException):
            outcomes[route.id] = "transport"
            self.failure_count += 1
            self.transport_failure_count += 1
            await self._pool.record_failure(route)
        except Exception as exc:
            outcomes[route.id] = f"exception: {type(exc).__name__}"
            await self._pool.invalidate_capability(
                route.id,
                capability,
                cooldown_seconds=self._reputation_cooldown_seconds,
                by_exit_ip=True,
                drain_exit_budget=False,
            )
            self.failure_count += 1
        return False

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._refill_tasks.clear()
        self._refill_dirty.clear()
        closers = []
        for probe in self._probes.values():
            close = getattr(probe, "close", None)
            if callable(close):
                closers.append(close())
        if closers:
            await asyncio.gather(*closers, return_exceptions=True)


class GenericHttpxProbe:
    def __init__(self, *, url: str, timeout_seconds: float = 5.0) -> None:
        self._url = url
        self._timeout_seconds = timeout_seconds

    async def qualify(self, route: ProxyEndpoint) -> float:
        started = time.monotonic()
        async with create_proxy_httpx_client(route.url) as client:
            response = await client.get(
                self._url, timeout=self._timeout_seconds, follow_redirects=True
            )
            response.raise_for_status()
        return (time.monotonic() - started) * 1000


class ElutaStaticProbe:
    def __init__(
        self,
        *,
        pool: ProxyPool,
        timeout_seconds: float = 5.0,
        session: object | None = None,
        limiter: aiolimiter.AsyncLimiter | None = None,
        background_limiter: aiolimiter.AsyncLimiter | None = None,
        route_sessions: HttpRouteSessionClient | None = None,
    ) -> None:
        from curl_cffi.requests import AsyncSession

        self._pool = pool
        self._timeout_seconds = timeout_seconds
        # With ``route_sessions`` (HTTP-first) each candidate is probed on its own exit's session,
        # the one serving will reuse, so no cookie set for one exit is ever presented by another.
        self._route_sessions = route_sessions
        self._session = session or (
            None
            if route_sessions is not None
            else AsyncSession(impersonate="chrome", trust_env=False, max_clients=8)
        )
        self._owns_session = session is None and route_sessions is None
        self._limiter = limiter
        self._background_limiter = background_limiter
        self._requirement = RouteRequirement(
            consumer_id="eluta-static-qualification",
            capability=ELUTA_STATIC,
        )

    async def _request(self, route: ProxyEndpoint, url: str) -> Response | _RoutedProbeResponse:
        from jobili.providers.eluta.classifier import (
            SHARED_CACHE_BYPASS_HEADERS,
            served_from_shared_cache,
        )

        lease = await self._pool.lease_candidate_request(route, requirement=self._requirement)
        try:
            if self._route_sessions is not None:
                try:
                    async with self._route_sessions.route_session(route) as session:
                        routed = await session.get(url, timeout_seconds=self._timeout_seconds)
                        answer = _RoutedProbeResponse.of(routed)
                        if served_from_shared_cache(answer.headers) and _is_eluta_notice(url, answer):
                            routed = await session.get(
                                url, timeout_seconds=self._timeout_seconds, headers=SHARED_CACHE_BYPASS_HEADERS
                            )
                            answer = _RoutedProbeResponse.of(routed)
                except BrowserTransientError as exc:
                    raise QualificationFailure(
                        QualificationFailureKind.TRANSPORT, "Eluta static probe request failed"
                    ) from exc
                return answer
            response = cast(
                Response,
                await self._session.get(  # type: ignore[attr-defined]
                    url,
                    proxy=route.url,
                    timeout=self._timeout_seconds,
                    allow_redirects="safe",
                ),
            )
            if served_from_shared_cache({k: str(v) for k, v in response.headers.items()}) and _is_eluta_notice(
                url, response
            ):
                # A notice replayed by Eluta's shared cache was issued to another client;
                # only an origin answer through this candidate may qualify or penalise it.
                response = cast(
                    Response,
                    await self._session.get(  # type: ignore[attr-defined]
                        url,
                        proxy=route.url,
                        timeout=self._timeout_seconds,
                        allow_redirects="safe",
                        headers=dict(SHARED_CACHE_BYPASS_HEADERS),
                    ),
                )
            return response
        finally:
            await lease.release()

    async def qualify(self, route: ProxyEndpoint) -> float:
        from jobili.providers.eluta.classifier import classify_eluta_response
        from jobili.providers.eluta.http import ElutaHttpResponse
        from jobili.providers.eluta.parsers import parse_opensearch
        from jobili.providers.eluta.urls import build_opensearch_url
        from jobili.providers.response import ProviderResponseKind

        url = build_opensearch_url("nurse", "Vancouver", 1)
        started = time.monotonic()
        if self._limiter is None and self._background_limiter is None:
            response = await self._request(route, url)
        else:
            async with AsyncExitStack() as stack:
                if self._background_limiter is not None:
                    await stack.enter_async_context(self._background_limiter)
                if self._limiter is not None:
                    await stack.enter_async_context(self._limiter)
                response = await self._request(route, url)
        elapsed = (time.monotonic() - started) * 1000
        metadata = ElutaHttpResponse(
            url=url,
            final_url=str(response.url),
            status=int(response.status_code),
            html=str(response.text),
            headers={str(k).casefold(): str(v) for k, v in response.headers.items()},
            duration_ms=elapsed,
        )
        classification = classify_eluta_response(metadata)
        if classification.kind is ProviderResponseKind.RATE_LIMITED and classification.request_scoped:
            raise QualificationFailure(
                QualificationFailureKind.INCONCLUSIVE,
                "Eluta static probe query quota was exhausted for this exit",
            )
        if classification.kind is ProviderResponseKind.RATE_LIMITED:
            raise QualificationFailure(
                QualificationFailureKind.RATE_LIMIT,
                "Eluta static probe was rate limited",
                classification.retry_after_seconds,
            )
        if classification.kind is ProviderResponseKind.CHALLENGE:
            raise QualificationFailure(
                QualificationFailureKind.REPUTATION,
                "Eluta static probe was challenged",
                classification.retry_after_seconds,
            )
        if classification.kind is not ProviderResponseKind.OK:
            raise QualificationFailure(
                QualificationFailureKind.CONTRACT_DRIFT,
                f"Eluta static probe returned {classification.kind.value}",
            )
        if not parse_opensearch(metadata.html).items:
            raise QualificationFailure(
                QualificationFailureKind.CONTRACT_DRIFT,
                "Eluta static probe returned no parseable jobs",
            )
        return elapsed

    async def close(self) -> None:
        if self._owns_session and self._session is not None:
            await self._session.close()  # type: ignore[attr-defined]


@dataclass(frozen=True, slots=True)
class _RoutedProbeResponse:
    """A route-session answer in the shape the static probe reads from ``curl_cffi`` responses."""

    url: str
    status_code: int
    text: str
    headers: dict[str, str]

    @classmethod
    def of(cls, routed: RoutedHttpResponse) -> _RoutedProbeResponse:
        return cls(url=routed.final_url, status_code=routed.status, text=routed.html, headers=dict(routed.headers))


def _is_eluta_notice(url: str, response: Response | _RoutedProbeResponse) -> bool:
    from jobili.providers.eluta.classifier import classify_eluta_response
    from jobili.providers.eluta.http import ElutaHttpResponse
    from jobili.providers.response import ProviderResponseKind

    classification = classify_eluta_response(
        ElutaHttpResponse(
            url=url,
            final_url=str(response.url),
            status=int(response.status_code),
            html=str(response.text),
            headers={},
            duration_ms=0.0,
        )
    )
    return classification.kind in {ProviderResponseKind.CHALLENGE, ProviderResponseKind.RATE_LIMITED}


class ElutaProbeTargetSupplier:
    """Supply a current detail target without using the candidate being qualified."""

    def __init__(
        self,
        router: EgressRouter,
        pool: ProxyPool,
        *,
        timeout_seconds: float = 5.0,
        cache_seconds: float = 60.0,
        http: object | None = None,
    ) -> None:
        from jobili.providers.eluta.http import ElutaHttpClient

        self._router = router
        self._pool = pool
        self._timeout_seconds = timeout_seconds
        self._cache_seconds = max(cache_seconds, 0.0)
        self._http = http or ElutaHttpClient(proxy_pool=pool)
        self._owns_http = http is None
        self._cached: tuple[float, ElutaProbeTarget] | None = None
        self._lock = asyncio.Lock()

    def observe(self, target: ElutaProbeTarget) -> None:
        self._cached = (time.monotonic() + self._cache_seconds, target)

    async def get(self) -> ElutaProbeTarget:
        cached = self._cached
        if cached is not None and cached[0] > time.monotonic():
            return cached[1]
        async with self._lock:
            cached = self._cached
            if cached is not None and cached[0] > time.monotonic():
                return cached[1]
            target = await self._discover()
            self.observe(target)
            return target

    async def _discover(self) -> ElutaProbeTarget:
        from jobili.providers.eluta.classifier import classify_eluta_response
        from jobili.providers.eluta.parsers import parse_opensearch
        from jobili.providers.eluta.urls import (
            build_opensearch_url,
            provider_apply_url,
            to_ajax_detail_url,
        )
        from jobili.providers.response import ProviderResponseKind

        discovery_url = build_opensearch_url("nurse", "Vancouver, BC", 1)
        requirement = RouteRequirement(
            consumer_id="eluta-probe-target", capability=ELUTA_STATIC
        )
        route = await self._router.bind(
            requirement,
            discovery_url,
            wait_for_capacity=True,
        )
        try:
            response = await self._http.get(  # type: ignore[attr-defined]
                discovery_url,
                timeout_seconds=self._timeout_seconds,
                route=route,
                capability=ELUTA_STATIC,
            )
        finally:
            await route.release()
        classification = classify_eluta_response(response)
        if classification.kind is not ProviderResponseKind.OK:
            raise QualificationFailure(
                QualificationFailureKind.INCONCLUSIVE
                if classification.request_scoped
                else QualificationFailureKind.REPUTATION,
                f"probe-target discovery rejected: {classification.kind.value}",
                classification.retry_after_seconds,
            )
        page = parse_opensearch(response.html)
        if not page.items:
            raise QualificationFailure(
                QualificationFailureKind.CONTRACT_DRIFT,
                "probe-target discovery returned no current jobs",
            )
        item = page.items[0]
        return ElutaProbeTarget(
            provider_job_id=item.provider_job_id,
            detail_url=to_ajax_detail_url(item.detail_url),
            apply_url=item.provider_apply_url or provider_apply_url(item.provider_job_id),
        )

    async def close(self) -> None:
        if self._owns_http:
            await self._http.close()  # type: ignore[attr-defined]


# Provider requests one full-detail probe makes on the candidate exit: cold admission, the warm
# Ajax detail and the apply redirect. Cold admission may be answered from Eluta's shared cache,
# but it is charged anyway so the probe never leaves an exit short of what serving assumes.
ELUTA_FULL_DETAIL_PROBE_REQUESTS = 3
# Eluta origin requests one served full detail makes: the Ajax detail and the /direct/i redirect.
ELUTA_FULL_DETAIL_REQUESTS = 2


class ElutaFullDetailProbe:
    """Verify the exact serving transaction (detail + apply redirect) on the candidate exit.

    Browser mode (the default without ``sessions``) cold-admits the exit through BrowserOxide
    first and then runs the transaction on the BrowserOxide route session: 3 origin requests.
    HTTP mode (``sessions`` given, capability ``ELUTA_FULL_DETAIL_HTTP``) runs the same
    transaction on the HTTP route session that serving will use, without a cold render: serving
    never renders, so admission proved nothing serving relies on, and it costs one request of the
    exit's quota and a cold BrowserOxide slot. 2 origin requests.
    """

    exit_cost = ELUTA_FULL_DETAIL_PROBE_REQUESTS

    def __init__(
        self,
        browser: BrowserClient,
        target_supplier: ElutaProbeTargetProvider,
        *,
        pool: ProxyPool,
        timeout_seconds: float = 8.0,
        limiter: aiolimiter.AsyncLimiter | None = None,
        background_limiter: aiolimiter.AsyncLimiter | None = None,
        origin_limiter: aiolimiter.AsyncLimiter | None = None,
        sessions: RouteSessionSource | None = None,
        capability: RouteCapability = ELUTA_FULL_DETAIL,
    ) -> None:
        self._browser = browser
        self._sessions = sessions
        self._capability = capability
        self._cold_admission = sessions is None
        self.exit_cost = ELUTA_FULL_DETAIL_PROBE_REQUESTS if self._cold_admission else ELUTA_FULL_DETAIL_REQUESTS
        self._target_supplier = target_supplier
        # Shared with serving: the ceiling on Eluta origin requests across every exit.
        self._origin_limiter = origin_limiter
        self._pool = pool
        self._timeout_seconds = timeout_seconds
        self._limiter = limiter
        self._background_limiter = background_limiter
        self._requirement = RouteRequirement(
            consumer_id="eluta-full-detail-qualification",
            capability=capability,
            apply_exit_spacing=False,
            max_in_flight_per_exit=1,
        )

    async def qualify(self, route: ProxyEndpoint) -> float:
        # The target is shared by every candidate and cached, so it is resolved before the
        # candidate takes a slot of the background qualification budget.
        try:
            target = await self._target_supplier.get()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Target discovery runs through a *different* qualified route. Its failure says
            # nothing about the candidate being qualified, so it must not penalise it, and it
            # would fail identically for every other candidate in this pass.
            raise QualificationFailure(
                QualificationFailureKind.INCONCLUSIVE,
                "Eluta probe target is unavailable",
                prerequisite_unavailable=True,
            ) from exc
        if self._limiter is None and self._background_limiter is None:
            return await self._qualify(route, target)
        async with AsyncExitStack() as stack:
            if self._background_limiter is not None:
                await stack.enter_async_context(self._background_limiter)
            if self._limiter is not None:
                await stack.enter_async_context(self._limiter)
            return await self._qualify(route, target)

    async def _qualify(self, route: ProxyEndpoint, target: ElutaProbeTarget) -> float:
        # The serving transaction (warm detail + apply redirect) goes to the origin: the target is
        # shared by all probes, so otherwise every probe after the first is answered by Eluta's
        # shared cache and passes even on an exit the origin is sandboxing. That put gated exits
        # back into the serving pool after each cooldown, where the first uncached detail request
        # was sandboxed again. The probe is charged ``exit_cost`` requests against the exit's budget,
        # the same budget serving draws from.
        # Charged per request as it is sent, not up front: a probe that fails before reaching
        # Eluta (a dead proxy, a stalled render) must not spend the exit's budget.
        lease = await self._pool.lease_candidate_request(route, requirement=self._requirement, exit_cost=0)
        try:
            if self._cold_admission:
                await self._cold_admit(route, target)
            return await self._serving_transaction(route, target)
        finally:
            await lease.release()

    async def _cold_admit(self, route: ProxyEndpoint, target: ElutaProbeTarget) -> None:
        from jobili.providers.eluta.classifier import classify_eluta_response
        from jobili.providers.eluta.parsers import parse_ajax_detail_html

        await self._origin_request(route)
        try:
            cold = await self._browser.navigate_response(
                target.detail_url,
                route=route,
                max_iterations=1,
                attempt_budget_seconds=self._timeout_seconds,
            )
        except BrowserAdmissionTimeoutError as exc:
            # No cold slot within the budget: local saturation, not a verdict on the exit.
            raise QualificationFailure(
                QualificationFailureKind.INCONCLUSIVE,
                "no cold BrowserOxide slot within the attempt budget",
                prerequisite_unavailable=True,
            ) from exc
        except BrowserBudgetExhaustedError as exc:
            # Our own deadline: a slow exit and a loaded local engine look the same.
            raise QualificationFailure(
                QualificationFailureKind.INCONCLUSIVE,
                "cold BrowserOxide admission ran out of its attempt budget",
            ) from exc
        except BrowserTransientError as exc:
            raise QualificationFailure(
                QualificationFailureKind.TRANSPORT,
                "cold BrowserOxide admission failed",
            ) from exc
        self._require_ok(classify_eluta_response(cold), stage="cold admission")
        if parse_ajax_detail_html(
            cold.html, fallback_provider_job_id=target.provider_job_id
        ) is None:
            raise QualificationFailure(
                QualificationFailureKind.CONTRACT_DRIFT,
                "cold detail payload is not parseable",
            )

    async def _serving_transaction(self, route: ProxyEndpoint, target: ElutaProbeTarget) -> float:
        from jobili.providers.eluta.classifier import classify_eluta_response
        from jobili.providers.eluta.parsers import parse_ajax_detail_html
        from jobili.providers.eluta.urls import external_applicant_url, shared_cache_miss_url

        sessions: RouteSessionSource = self._sessions if self._sessions is not None else self._browser
        async with sessions.route_session(route) as session:
            await self._origin_request(route)
            try:
                warm = await session.fetch_response(shared_cache_miss_url(target.detail_url))
            except BrowserTransientError as exc:
                raise QualificationFailure(
                    QualificationFailureKind.TRANSPORT,
                    "route-session HTTP detail failed",
                ) from exc
            self._require_ok(classify_eluta_response(warm), stage="route-session HTTP detail")
            if parse_ajax_detail_html(
                warm.html, fallback_provider_job_id=target.provider_job_id
            ) is None:
                raise QualificationFailure(
                    QualificationFailureKind.CONTRACT_DRIFT,
                    "native HTTP detail payload is not parseable",
                )
            await self._origin_request(route)
            try:
                redirect = await session.resolve_redirect(shared_cache_miss_url(target.apply_url))
            except BrowserTransientError as exc:
                raise QualificationFailure(
                    QualificationFailureKind.TRANSPORT,
                    "apply redirect resolution failed",
                ) from exc
            if external_applicant_url(redirect.final_url) is None:
                # Eluta gates the apply redirect per exit (a "User Verification" sandbox)
                # while the same exit still serves search and detail pages. Like the serving
                # path, this penalises only full-detail, not the exit's static capability.
                raise QualificationFailure(
                    QualificationFailureKind.REPUTATION,
                    "apply redirect did not leave Eluta",
                    capability_scoped=True,
                )
        # Capability latency models the serving hot path. Cold admission is
        # qualification-only work and must not depress scheduler/capacity estimates.
        return float(warm.duration_ms + redirect.duration_ms)

    async def _origin_request(self, route: ProxyEndpoint) -> None:
        if self._origin_limiter is not None:
            await self._origin_limiter.acquire()
        self._pool.charge_exit_budget(self._capability, route)

    @staticmethod
    def _require_ok(classification: object, *, stage: str) -> None:
        from jobili.providers.response import ProviderResponseClassification, ProviderResponseKind

        value = classification
        if not isinstance(value, ProviderResponseClassification):
            raise QualificationFailure(
                QualificationFailureKind.CONTRACT_DRIFT,
                f"{stage} returned an unknown classifier result",
            )
        if value.kind is ProviderResponseKind.OK:
            return
        if value.kind is ProviderResponseKind.RATE_LIMITED:
            raise QualificationFailure(
                QualificationFailureKind.RATE_LIMIT,
                f"{stage} rate limited",
                value.retry_after_seconds,
            )
        if value.kind is ProviderResponseKind.CHALLENGE:
            raise QualificationFailure(
                QualificationFailureKind.REPUTATION,
                f"{stage} challenged",
                value.retry_after_seconds,
            )
        raise QualificationFailure(
            QualificationFailureKind.CONTRACT_DRIFT,
            f"{stage} returned {value.kind.value}",
        )

    async def close(self) -> None:
        close = getattr(self._target_supplier, "close", None)
        if callable(close):
            await close()


class JobBankBrowserProbe:
    def __init__(self, browser: BrowserClient, *, timeout_seconds: float = 8.0) -> None:
        self._browser = browser
        self._timeout_seconds = timeout_seconds

    # One log line per probe: Job Bank has few qualified exits, so a starved capability must be
    # traceable to its candidates' failure kinds.
    log_each_probe = True

    async def qualify(self, route: ProxyEndpoint) -> float:
        from jobili.providers.jobbank.constants import BASE_URL

        # Qualify the serving hot path. Serving fetches Job Bank pages with the route session's
        # native HTTP and renders only when that answer is not a usable page; the probe used to
        # render cold every time, which needs one of the few cold BrowserOxide slots. While the
        # Eluta refill held those slots, every Job Bank probe timed out on admission, the
        # capability starved with a hundred healthy candidates, and detail items waited out
        # their deadline for a route.
        native = await self._qualify_native(route, BASE_URL)
        if native is not None:
            return native
        try:
            response = await self._browser.navigate_response(
                BASE_URL,
                route=route,
                max_iterations=1,
                attempt_budget_seconds=self._timeout_seconds,
            )
        except BrowserAdmissionTimeoutError as exc:
            # Every cold slot was busy for the whole budget: local saturation that the rest of
            # this pass would only repeat. The maintenance tick retries.
            raise QualificationFailure(
                QualificationFailureKind.INCONCLUSIVE,
                "no cold BrowserOxide slot within the attempt budget",
                prerequisite_unavailable=True,
            ) from exc
        except BrowserBudgetExhaustedError as exc:
            # Our own deadline: a slow exit and a loaded local engine look the same, so the
            # exit is not penalised (like the runtime's per-probe deadline).
            raise QualificationFailure(
                QualificationFailureKind.INCONCLUSIVE,
                "Job Bank browser probe ran out of its attempt budget",
            ) from exc
        except BrowserTransientError as exc:
            raise QualificationFailure(
                QualificationFailureKind.TRANSPORT,
                "Job Bank browser navigation failed",
            ) from exc
        if response.status == 429:
            raise QualificationFailure(
                QualificationFailureKind.RATE_LIMIT,
                "Job Bank browser probe rate limited",
                response.retry_after_seconds,
            )
        if response.is_challenge or (response.status is not None and response.status >= 500):
            raise QualificationFailure(
                QualificationFailureKind.REPUTATION,
                "Job Bank browser probe rejected",
                response.retry_after_seconds,
            )
        return float(response.duration_ms)

    async def _qualify_native(self, route: ProxyEndpoint, url: str) -> float | None:
        """Probe with native HTTP; None when the answer needs a render to judge."""
        route_session = getattr(self._browser, "route_session", None)
        if not callable(route_session):
            return None
        try:
            async with asyncio.timeout(self._timeout_seconds), route_session(route) as session:
                response = await session.fetch_response(url)
        except TimeoutError as exc:
            raise QualificationFailure(
                QualificationFailureKind.INCONCLUSIVE,
                "Job Bank native probe ran out of its attempt budget",
            ) from exc
        except BrowserTransientError as exc:
            raise QualificationFailure(
                QualificationFailureKind.TRANSPORT,
                "Job Bank native fetch failed",
            ) from exc
        if response.status == 429:
            raise QualificationFailure(
                QualificationFailureKind.RATE_LIMIT,
                "Job Bank browser probe rate limited",
                response.retry_after_seconds,
            )
        if response.status == 403 or (response.status is not None and response.status >= 500):
            raise QualificationFailure(
                QualificationFailureKind.REPUTATION,
                "Job Bank browser probe rejected",
                response.retry_after_seconds,
            )
        if response.status == 200 and "jobbank" in response.html.lower():
            return float(response.duration_ms)
        return None


class JobBankHttpProbe:
    """Qualify ``jobbank/http``: the exit serves Job Bank's server-rendered pages over HTTP.

    Runs on the route's HTTP session (the one serving will reuse) and never renders, so it needs
    no cold BrowserOxide slot. A 200 that is not a Job Bank page is a contract drift for the probe:
    an exit is only qualified by an answer serving could use without a render.
    """

    log_each_probe = True

    def __init__(self, sessions: RouteSessionSource, *, timeout_seconds: float = 8.0) -> None:
        self._sessions = sessions
        self._timeout_seconds = timeout_seconds

    async def qualify(self, route: ProxyEndpoint) -> float:
        from jobili.providers.jobbank.constants import BASE_URL

        try:
            async with asyncio.timeout(self._timeout_seconds), self._sessions.route_session(route) as session:
                response = await session.fetch_response(BASE_URL)
        except TimeoutError as exc:
            raise QualificationFailure(
                QualificationFailureKind.INCONCLUSIVE,
                "Job Bank HTTP probe ran out of its attempt budget",
            ) from exc
        except BrowserTransientError as exc:
            raise QualificationFailure(QualificationFailureKind.TRANSPORT, "Job Bank HTTP fetch failed") from exc
        if response.status == 429:
            raise QualificationFailure(
                QualificationFailureKind.RATE_LIMIT,
                "Job Bank HTTP probe rate limited",
                response.retry_after_seconds,
            )
        if response.status == 403 or response.is_challenge or (response.status is not None and response.status >= 500):
            raise QualificationFailure(
                QualificationFailureKind.REPUTATION,
                "Job Bank HTTP probe rejected",
                response.retry_after_seconds,
            )
        if response.status == 200 and "jobbank" in response.html.lower():
            return float(response.duration_ms)
        raise QualificationFailure(
            QualificationFailureKind.CONTRACT_DRIFT,
            f"Job Bank HTTP probe returned an unrecognised page (HTTP {response.status})",
        )


class WorkBcStaticProbe:
    def __init__(self, *, timeout_seconds: float = 8.0) -> None:
        self._timeout_seconds = timeout_seconds

    async def qualify(self, route: ProxyEndpoint) -> float:
        from jobili.providers.response import parse_retry_after
        from jobili.providers.workbc.constants import PUBLIC_BASE_URL

        started = time.monotonic()
        # httpx applies its timeout per phase (connect, each read), so a proxy that trickles
        # bytes could hold the probe up to the runtime's 60 s deadline; this bounds the total.
        async with asyncio.timeout(self._timeout_seconds), create_proxy_httpx_client(route.url) as client:
            response = await client.get(
                PUBLIC_BASE_URL, timeout=self._timeout_seconds, follow_redirects=True
            )
        retry_after = parse_retry_after(response.headers.get("retry-after"))
        if response.status_code == 429:
            raise QualificationFailure(
                QualificationFailureKind.RATE_LIMIT, "WorkBC static probe rate limited", retry_after
            )
        if response.status_code >= 500:
            raise QualificationFailure(
                QualificationFailureKind.REPUTATION,
                f"WorkBC static probe rejected: {response.status_code}",
                retry_after,
            )
        return (time.monotonic() - started) * 1000
