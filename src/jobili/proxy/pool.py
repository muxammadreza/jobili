from __future__ import annotations

import asyncio
import random
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from time import monotonic
from types import TracebackType

from aiolimiter import AsyncLimiter

from .capabilities import QualificationRecord, RouteCapability
from .errors import ProxyUnavailableError
from .models import ProxyEndpoint, ProxyMode, RetiredRoute, RouteRetirementReason
from .policy import ExitBudget, RouteRequirement

# Ceiling for a backed-off capability cooldown (see ProxyPool.invalidate_capabilities).
CAPABILITY_BACKOFF_MAX_SECONDS = 3600.0
# Longest a capability waiter sleeps before re-reading clock-based state (qualification expiry,
# cooldowns, exit budgets) on its own; waiters are otherwise woken by pool events.
CAPABILITY_WAIT_RECHECK_SECONDS = 5.0


@dataclass(slots=True)
class _ProxyState:
    endpoint: ProxyEndpoint
    semaphore: asyncio.Semaphore
    limiter: AsyncLimiter
    in_flight: int = 0
    bound_operations: int = 0
    consecutive_failures: int = 0
    reputation_failures: int = 0
    cooldown_until: float | None = None
    last_success_at: float | None = None
    ewma_latency_ms: float | None = None
    retired: bool = False
    successful_requests: int = 0
    retirement_reason: RouteRetirementReason | None = None
    qualifications: dict[RouteCapability, QualificationRecord] = field(default_factory=dict)

    def is_available(self, now: float, mode: ProxyMode) -> bool:
        return (
            not self.retired
            and self.endpoint.supports(mode)
            and (self.cooldown_until is None or self.cooldown_until <= now)
        )

    def supports_all(self, modes: frozenset[ProxyMode]) -> bool:
        return all(self.endpoint.supports(mode) for mode in modes)


@dataclass(eq=False, slots=True)
class _CapabilityWaiter:
    """A caller waiting in ``bind_capability_route``, in arrival order per capability."""

    requirement: RouteRequirement
    exclude_route_ids: frozenset[str]
    exclude_exit_ips: frozenset[str]
    exit_cost: int = 1


@dataclass(slots=True)
class SourceCapacityReservation:
    pool: ProxyPool
    source: str
    count: int
    _released: bool = False

    async def __aenter__(self) -> SourceCapacityReservation:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.release()

    async def release(self) -> None:
        if self._released:
            return
        # Marked first: the pool books the release before its first await, so a cancellation
        # arriving while it waits to wake waiters must not lead to a second release.
        self._released = True
        await self.pool.release_source_capacity(self.source, self.count)


@dataclass(slots=True)
class BoundRoute:
    pool: ProxyPool
    endpoint: ProxyEndpoint
    requirement: RouteRequirement
    operation_key: str | None
    _released: bool = False

    @property
    def consumer_id(self) -> str:
        return self.requirement.consumer_id

    async def __aenter__(self) -> BoundRoute:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.release()

    async def release(self) -> None:
        if self._released:
            return
        self._released = True
        await self.pool.release_bound_route(self.endpoint, requirement=self.requirement)


@dataclass(slots=True)
class ProxyLease:
    pool: ProxyPool
    endpoint: ProxyEndpoint
    consumer_id: str
    session_key: str | None
    mode: ProxyMode
    _capability_semaphore: asyncio.Semaphore | None = field(default=None, repr=False)
    _released: bool = False
    _outcome_recorded: bool = False

    async def __aenter__(self) -> ProxyLease:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.release()

    async def mark_success(self, *, latency_ms: float | None = None) -> None:
        if self._outcome_recorded:
            return
        await self.pool.record_success(self.endpoint, latency_ms=latency_ms)
        self._outcome_recorded = True

    async def mark_failure(self, *, cooldown_seconds: float | None = None) -> None:
        if self._outcome_recorded:
            return
        await self.pool.record_failure(self.endpoint, cooldown_seconds=cooldown_seconds)
        self._outcome_recorded = True

    async def mark_reputation_failure(self, *, cooldown_seconds: float | None = None) -> None:
        if self._outcome_recorded:
            return
        await self.pool.record_reputation_failure(self.endpoint, cooldown_seconds=cooldown_seconds)
        self._outcome_recorded = True

    async def mark_capability_transport_failure(
        self,
        capability: RouteCapability,
        *,
        cooldown_seconds: float,
    ) -> None:
        if self._outcome_recorded:
            return
        await self.pool.record_failure(self.endpoint, cooldown_seconds=cooldown_seconds)
        await self.pool.invalidate_capability(
            self.endpoint.id,
            capability,
            cooldown_seconds=cooldown_seconds,
            by_exit_ip=True,
            drain_exit_budget=False,
        )
        self._outcome_recorded = True

    async def mark_capability_success(
        self,
        capability: RouteCapability,
        *,
        ttl_seconds: float,
        latency_ms: float | None = None,
    ) -> None:
        if self._outcome_recorded:
            return
        # A served success refreshes the qualification only for a live route whose exit is not in a
        # capability cooldown: a request that started before a concurrent challenge on the same exit
        # must not cancel that invalidation, and a route retired mid-lease must not raise here.
        await self.pool.qualify(
            self.endpoint.id,
            capability,
            ttl_seconds=ttl_seconds,
            latency_ms=latency_ms,
            from_served_success=True,
        )
        await self.pool.record_success(self.endpoint, latency_ms=latency_ms)
        self._outcome_recorded = True

    async def mark_capability_failure(
        self,
        capability: RouteCapability,
        *,
        cooldown_seconds: float,
    ) -> None:
        await self.mark_capabilities_failure(
            (capability,),
            cooldown_seconds=cooldown_seconds,
        )

    async def mark_capabilities_failure(
        self,
        capabilities: Iterable[RouteCapability],
        *,
        cooldown_seconds: float,
    ) -> None:
        if self._outcome_recorded:
            return
        await self.pool.invalidate_capabilities(
            self.endpoint.id,
            capabilities,
            cooldown_seconds=cooldown_seconds,
            by_exit_ip=True,
        )
        self._outcome_recorded = True

    async def release(self) -> None:
        if self._released:
            return
        self._released = True
        await self.pool.release(self.endpoint, capability_semaphore=self._capability_semaphore)


class ProxyPool:
    def __init__(
        self,
        endpoints: Iterable[ProxyEndpoint] = (),
        *,
        cooldown_seconds: float = 60.0,
        failure_threshold: int = 3,
        clock: Callable[[], float] = monotonic,
        rng: random.Random | None = None,
        source_max_concurrency: Mapping[str, int] | None = None,
        source_healthy_retirement_floor: Mapping[str, int] | None = None,
        source_exit_budget_rotation_interval: Mapping[str, float] | None = None,
        exit_min_interval_seconds: float = 0.0,
        reputation_cooldown_seconds: float = 86400.0,
        healthy_retirement_cooldown_seconds: float = 300.0,
    ) -> None:
        self._source_max_concurrency = {source: int(limit) for source, limit in (source_max_concurrency or {}).items()}
        self._source_reserved_operations: dict[str, int] = {}
        self._source_healthy_retirement_floor = {
            source: int(floor) for source, floor in (source_healthy_retirement_floor or {}).items()
        }
        if any(floor < 0 for floor in self._source_healthy_retirement_floor.values()):
            raise ValueError("source healthy retirement floors must be non-negative")
        if any(limit < 1 for limit in self._source_max_concurrency.values()):
            raise ValueError("source concurrency limits must be positive")
        self._cooldown_seconds = max(cooldown_seconds, 0.0)
        self._reputation_cooldown_seconds = max(reputation_cooldown_seconds, 0.0)
        self._healthy_retirement_cooldown_seconds = max(healthy_retirement_cooldown_seconds, 0.0)
        self._exit_min_interval_seconds = max(exit_min_interval_seconds, 0.0)
        self._exit_limiters: dict[str, AsyncLimiter] = {}
        self._capability_exit_semaphores: dict[tuple[RouteCapability, str], asyncio.Semaphore] = {}
        self._capability_exit_bound_operations: dict[tuple[RouteCapability, str], int] = {}
        self._exit_cooldown_until: dict[str, float] = {}
        self._capability_cooldown_until: dict[tuple[str, RouteCapability], float] = {}
        # Consecutive backed-off failures per (exit, capability), cleared by a success. An exit a
        # provider keeps gating (Eluta's reCAPTCHA sandbox) is re-probed less and less often, which
        # gives the provider's flag a chance to lapse instead of being renewed every cooldown.
        self._capability_failure_streak: dict[tuple[str, RouteCapability], int] = {}
        # Per-(capability, exit) request budgets declared by provider requirements (see
        # ExitBudget): the times of the requests charged inside the current window, oldest first.
        self._capability_exit_budgets: dict[RouteCapability, ExitBudget] = {}
        self._exit_budget_spend_times: dict[tuple[RouteCapability, str], list[float]] = {}
        self._exit_budget_dirty = False
        self._exit_budget_retirement_count = 0
        self._source_exit_budget_rotation_interval = {
            source: max(float(interval), 0.0)
            for source, interval in (source_exit_budget_rotation_interval or {}).items()
        }
        self._last_exit_budget_rotation: dict[str, float] = {}
        # Callers waiting for a route, oldest first. A freed route or a refilled exit budget goes to
        # the oldest waiter that can use it; without the queue it went to whichever waiter's recheck
        # timer fired first, so under sustained demand an unlucky caller could wait out its whole
        # deadline while later arrivals were served.
        self._capability_waiters: dict[RouteCapability, list[_CapabilityWaiter]] = {}
        self._qualification_success_count = 0
        self._capability_change_callback: Callable[[RouteCapability], None] | None = None
        self._capability_failure_count = 0
        self._transport_failure_events_count = 0
        self._reputation_failure_events_count = 0
        self._qualification_expiry_seen: set[tuple[str, RouteCapability, float]] = set()
        self._qualification_expired_pruned = 0
        self._selected_source_counts: dict[tuple[str, str], int] = {}
        self._generic_preferred_hit_count = 0
        self._generic_preferred_fallback_count = 0
        self._retired_routes: asyncio.Queue[RetiredRoute] = asyncio.Queue()
        self._failure_threshold = max(failure_threshold, 1)
        self._clock = clock
        self._rng = rng or random.Random()
        self._lock = asyncio.Lock()
        self._capacity_condition = asyncio.Condition(self._lock)
        endpoint_tuple = tuple(endpoints)
        self._replaceable_sources = {endpoint.source for endpoint in endpoint_tuple if endpoint.replaceable}
        self._states = {
            endpoint.id: _ProxyState(
                endpoint=endpoint,
                semaphore=asyncio.Semaphore(max(endpoint.max_concurrency, 1)),
                limiter=AsyncLimiter(max(endpoint.rps, 0.001), 1.0),
            )
            for endpoint in endpoint_tuple
        }

    async def next_retired_route(self) -> RetiredRoute:
        return await self._retired_routes.get()

    def drain_retired_routes(self) -> tuple[RetiredRoute, ...]:
        drained: list[RetiredRoute] = []
        while True:
            try:
                drained.append(self._retired_routes.get_nowait())
            except asyncio.QueueEmpty:
                return tuple(drained)

    def exit_is_available(self, observed_exit_ip: str | None) -> bool:
        if observed_exit_ip is None:
            return True
        return self._exit_cooldown_until.get(observed_exit_ip, 0.0) <= self._clock()

    def endpoints_for(self, mode: ProxyMode) -> tuple[ProxyEndpoint, ...]:
        return tuple(state.endpoint for state in self._states.values() if state.endpoint.supports(mode))

    def available_endpoints_for(self, mode: ProxyMode) -> tuple[ProxyEndpoint, ...]:
        """Routes that are live (not retired) and outside a transport cooldown right now."""
        now = self._clock()
        return tuple(state.endpoint for state in self._states.values() if state.is_available(now, mode))

    @staticmethod
    def _capability_identity(endpoint: ProxyEndpoint) -> str:
        return endpoint.observed_exit_ip or f"route:{endpoint.id}"

    def _exit_is_cooled(self, state: _ProxyState, now: float) -> bool:
        exit_ip = state.endpoint.observed_exit_ip
        return exit_ip is not None and self._exit_cooldown_until.get(exit_ip, 0.0) > now

    def _capability_is_available(self, state: _ProxyState, capability: RouteCapability, now: float) -> bool:
        record = state.qualifications.get(capability)
        if record is None or record.expires_at <= now:
            return False
        key = (self._capability_identity(state.endpoint), capability)
        return self._capability_cooldown_until.get(key, 0.0) <= now

    def register_requirement(self, requirement: RouteRequirement) -> None:
        """Declare a requirement's per-exit budget before it is first bound.

        Qualification charges the same budget (a probe is a provider transaction too) and the
        capacity estimate depends on it, so both must know it before any serving happens.
        """
        if requirement.exit_budget is not None:
            self._capability_exit_budgets[requirement.capability] = requirement.exit_budget

    def _exit_budget_spend(self, capability: RouteCapability, identity: str, now: float) -> list[float] | None:
        """Times of the requests charged to this exit inside the budget window, oldest first."""
        budget = self._capability_exit_budgets.get(capability)
        if budget is None:
            return None
        key = (capability, identity)
        spend = self._exit_budget_spend_times.get(key)
        if spend is None:
            return []
        horizon = now - budget.window_seconds
        expired = 0
        while expired < len(spend) and spend[expired] <= horizon:
            expired += 1
        if expired:
            del spend[:expired]
            self._exit_budget_dirty = True
        if not spend:
            del self._exit_budget_spend_times[key]
            return []
        return spend

    def exit_budget_remaining(self, capability: RouteCapability, endpoint: ProxyEndpoint) -> int | None:
        """Requests this exit may still make for ``capability`` now, or None without a budget."""
        return self._exit_budget_remaining(capability, self._capability_identity(endpoint), self._clock())

    def _exit_budget_remaining(self, capability: RouteCapability, identity: str, now: float) -> int | None:
        budget = self._capability_exit_budgets.get(capability)
        spend = self._exit_budget_spend(capability, identity, now)
        if budget is None or spend is None:
            return None
        return budget.requests - len(spend)

    def _exit_budget_allows(
        self, capability: RouteCapability, endpoint: ProxyEndpoint, now: float, cost: int = 1
    ) -> bool:
        remaining = self._exit_budget_remaining(capability, self._capability_identity(endpoint), now)
        return remaining is None or remaining >= cost

    def exit_budget_spent(self, capability: RouteCapability, endpoint: ProxyEndpoint, *, reserve: int = 0) -> bool:
        """True when this exit cannot afford ``reserve`` requests plus the cheapest serving one."""
        budget = self._capability_exit_budgets.get(capability)
        if budget is None:
            return False
        remaining = self._exit_budget_remaining(capability, self._capability_identity(endpoint), self._clock())
        return remaining is not None and remaining < budget.serving_cost + max(reserve, 0)

    def exit_has_provider_budget(self, observed_exit_ip: str | None) -> bool:
        """False when the exit has spent its budget for any capability that declares one.

        Replacement uses it to refuse a fresh route that lands on an exit the provider would
        sandbox, so the source tries another exit instead of publishing a useless one.
        """
        if observed_exit_ip is None:
            return True
        now = self._clock()
        for capability, budget in self._capability_exit_budgets.items():
            remaining = self._exit_budget_remaining(capability, observed_exit_ip, now)
            if remaining is not None and remaining < budget.serving_cost:
                return False
        return True

    def _exit_budget_wait_seconds(
        self, capability: RouteCapability, endpoint: ProxyEndpoint, now: float, cost: int = 1
    ) -> float:
        budget = self._capability_exit_budgets.get(capability)
        spend = self._exit_budget_spend(capability, self._capability_identity(endpoint), now)
        if budget is None or spend is None:
            return 0.0
        must_expire = len(spend) + cost - budget.requests
        if must_expire <= 0:
            return 0.0
        if must_expire > len(spend):
            return budget.window_seconds
        return max(spend[must_expire - 1] + budget.window_seconds - now, 0.0)

    def charge_exit_budget(self, capability: RouteCapability, endpoint: ProxyEndpoint, cost: int = 1) -> None:
        """Charge provider requests to an exit as they are issued (a probe pays per request it sends)."""
        self._charge_exit_budget(capability, endpoint, self._clock(), cost)

    def _charge_exit_budget(
        self, capability: RouteCapability, endpoint: ProxyEndpoint, now: float, cost: int = 1
    ) -> None:
        if cost <= 0 or capability not in self._capability_exit_budgets:
            return
        key = (capability, self._capability_identity(endpoint))
        self._exit_budget_spend_times.setdefault(key, []).extend([now] * cost)
        self._exit_budget_dirty = True

    def _drain_exit_budget(self, capability: RouteCapability, identity: str, now: float) -> None:
        # The provider refused the exit: whatever the count says it had left is not really there.
        # The exit is treated as fully spent from now, so it rests a whole window before serving.
        budget = self._capability_exit_budgets.get(capability)
        if budget is None:
            return
        self._exit_budget_spend_times[(capability, identity)] = [now] * budget.requests
        self._exit_budget_dirty = True

    def export_exit_budgets(self, *, wall_now: float) -> tuple[dict[str, object], ...]:
        """Spend windows as wall-clock rows, for persisting across restarts.

        The provider remembers an exit across our restarts (Nord servers keep their IPs, Tor
        exits recur), so a restart that forgot the spend would re-qualify sandboxed exits.
        """
        now = self._clock()
        rows: list[dict[str, object]] = []
        for capability, identity in list(self._exit_budget_spend_times):
            spend = self._exit_budget_spend(capability, identity, now)
            if not spend or identity.startswith("route:"):
                continue
            rows.append(
                {
                    "capability": capability.key,
                    "identity": identity,
                    "spent_at": [wall_now - (now - value) for value in spend],
                }
            )
        self._exit_budget_dirty = False
        return tuple(rows)

    def import_exit_budgets(self, rows: Iterable[Mapping[str, object]], *, wall_now: float) -> int:
        by_key = {capability.key: capability for capability in self._capability_exit_budgets}
        now = self._clock()
        restored = 0
        for row in rows:
            capability = by_key.get(str(row.get("capability")))
            identity = row.get("identity")
            spent_at = row.get("spent_at")
            if capability is None or not isinstance(identity, str) or not isinstance(spent_at, list):
                continue
            window = self._capability_exit_budgets[capability].window_seconds
            times = sorted(
                now - (wall_now - float(value))
                for value in spent_at
                if isinstance(value, int | float) and 0.0 <= wall_now - float(value) < window
            )
            if times:
                key = (capability, identity)
                self._exit_budget_spend_times[key] = sorted(self._exit_budget_spend_times.get(key, []) + times)
                restored += 1
        return restored

    @property
    def exit_budgets_dirty(self) -> bool:
        return self._exit_budget_dirty

    def bind_capability_change_callback(self, callback: Callable[[RouteCapability], None]) -> None:
        self._capability_change_callback = callback

    def _notify_capability_changed(self, capability: RouteCapability) -> None:
        callback = self._capability_change_callback
        if callback is not None:
            callback(capability)

    async def qualify(
        self,
        endpoint_id: str,
        capability: RouteCapability,
        *,
        ttl_seconds: float,
        latency_ms: float | None,
        from_served_success: bool = False,
    ) -> None:
        now = self._clock()
        async with self._capacity_condition:
            state = self._states.get(endpoint_id)
            if state is None or state.retired:
                if from_served_success:
                    return
                raise ProxyUnavailableError(f"Unknown route {endpoint_id}")
            if from_served_success:
                cooldown_key = (self._capability_identity(state.endpoint), capability)
                if self._capability_cooldown_until.get(cooldown_key, 0.0) > now:
                    return
            record = state.qualifications.get(capability)
            if record is None:
                state.qualifications[capability] = QualificationRecord(
                    qualified_at=now,
                    expires_at=now + max(float(ttl_seconds), 0.0),
                    ewma_latency_ms=latency_ms,
                )
            else:
                record.refresh(now=now, ttl_seconds=ttl_seconds, latency_ms=latency_ms)
            self._qualification_success_count += 1
            success_key = (self._capability_identity(state.endpoint), capability)
            self._capability_cooldown_until.pop(success_key, None)
            self._capability_failure_streak.pop(success_key, None)
            self._capacity_condition.notify_all()
        self._notify_capability_changed(capability)

    async def invalidate_capability(
        self,
        endpoint_id: str,
        capability: RouteCapability,
        *,
        cooldown_seconds: float,
        by_exit_ip: bool = True,
        drain_exit_budget: bool = True,
    ) -> None:
        await self.invalidate_capabilities(
            endpoint_id,
            (capability,),
            cooldown_seconds=cooldown_seconds,
            by_exit_ip=by_exit_ip,
            drain_exit_budget=drain_exit_budget,
        )

    async def invalidate_capabilities(
        self,
        endpoint_id: str,
        capabilities: Iterable[RouteCapability],
        *,
        cooldown_seconds: float,
        by_exit_ip: bool = True,
        backoff: bool = False,
        drain_exit_budget: bool = True,
    ) -> None:
        """Cool the route's exit down for ``capabilities``.

        With ``backoff``, ``cooldown_seconds`` is the base: each consecutive failure of the same
        (exit, capability) doubles it, up to ``CAPABILITY_BACKOFF_MAX_SECONDS``, until a success
        clears the streak. A provider's own Retry-After should be passed without ``backoff``.
        ``drain_exit_budget`` (a provider refusal, not a transport failure) also empties the exit's
        budget for these capabilities.
        """
        affected = tuple(dict.fromkeys(capabilities))
        if not affected:
            return
        async with self._capacity_condition:
            state = self._states.get(endpoint_id)
            if state is None:
                return
            identity = self._capability_identity(state.endpoint) if by_exit_ip else f"route:{state.endpoint.id}"
            now = self._clock()
            base = max(float(cooldown_seconds), 0.0)
            self._capability_failure_count += len(affected)
            for capability in affected:
                key = (identity, capability)
                seconds = base
                if backoff:
                    streak = self._capability_failure_streak.get(key, 0) + 1
                    self._capability_failure_streak[key] = streak
                    seconds = min(base * 2 ** min(streak - 1, 16), max(CAPABILITY_BACKOFF_MAX_SECONDS, base))
                until = now + seconds
                self._capability_cooldown_until[key] = max(until, self._capability_cooldown_until.get(key, 0.0))
            for candidate in self._states.values():
                candidate_identity = (
                    self._capability_identity(candidate.endpoint) if by_exit_ip else f"route:{candidate.endpoint.id}"
                )
                if candidate_identity == identity:
                    for capability in affected:
                        candidate.qualifications.pop(capability, None)
            if drain_exit_budget:
                for capability in affected:
                    if capability not in self._capability_exit_budgets:
                        continue
                    self._drain_exit_budget(capability, identity, now)
                    # The refused exit rests a whole window; replaceable routes on it (idle ones
                    # now, busy ones when released) make way for a fresh exit meanwhile.
                    for candidate in list(self._states.values()):
                        if self._capability_identity(candidate.endpoint) == identity:
                            self._retire_spent_route(candidate, capability)
                            self._gc_retired_locked(candidate.endpoint.id)
            self._capacity_condition.notify_all()
        for capability in affected:
            self._notify_capability_changed(capability)

    def capability_is_in_cooldown(self, endpoint_id: str, capability: RouteCapability) -> bool:
        state = self._states.get(endpoint_id)
        if state is None:
            return False
        key = (self._capability_identity(state.endpoint), capability)
        return self._capability_cooldown_until.get(key, 0.0) > self._clock()

    def has_capability(self, endpoint_id: str, capability: RouteCapability) -> bool:
        state = self._states.get(endpoint_id)
        return (
            state is not None and not state.retired and self._capability_is_available(state, capability, self._clock())
        )

    def capability_record(self, endpoint_id: str, capability: RouteCapability) -> QualificationRecord | None:
        state = self._states.get(endpoint_id)
        if state is None:
            return None
        record = state.qualifications.get(capability)
        if record is None or not self._capability_is_available(state, capability, self._clock()):
            return None
        return record

    async def notify_waiters(self) -> None:
        """Wake capability/capacity waiters so they re-evaluate clock-based expiry and cooldowns."""
        async with self._capacity_condition:
            self._capacity_condition.notify_all()

    async def wait_for_capability(self, capability: RouteCapability, *, min_exits: int = 1) -> None:
        if min_exits < 1:
            raise ValueError("min_exits must be positive")
        async with self._capacity_condition:
            while self.available_capability_exit_count(capability) < min_exits:
                await self._capacity_condition.wait()

    def available_capability_exit_count(self, capability: RouteCapability) -> int:
        # Mirrors bind eligibility: an exit inside an exit-wide cooldown cannot be bound, so
        # counting it would report readiness (and wake capability waiters) for routes that a
        # bind would then refuse.
        now = self._clock()
        identities = {
            self._capability_identity(state.endpoint)
            for state in self._states.values()
            if not state.retired
            and state.is_available(now, capability.transport_mode)
            and self._capability_is_available(state, capability, now)
            and not self._exit_is_cooled(state, now)
        }
        return len(identities)

    def available_capability_source_count(self, capability: RouteCapability) -> int:
        now = self._clock()
        return len(
            {
                state.endpoint.source
                for state in self._states.values()
                if not state.retired
                and state.is_available(now, capability.transport_mode)
                and self._capability_is_available(state, capability, now)
                and not self._exit_is_cooled(state, now)
            }
        )

    def available_transport_source_count(self, mode: ProxyMode) -> int:
        now = self._clock()
        return len(
            {
                state.endpoint.source
                for state in self._states.values()
                if not state.retired
                and state.is_available(now, mode)
                and (
                    state.endpoint.observed_exit_ip is None
                    or self._exit_cooldown_until.get(state.endpoint.observed_exit_ip, 0.0) <= now
                )
            }
        )

    def estimated_capability_capacity_rps(
        self,
        capability: RouteCapability,
        *,
        max_in_flight_per_exit: int = 1,
    ) -> float:
        """Estimate sustainable capability throughput from measured service latency.

        Capacity is summed once per observed physical exit. Unknown-latency exits are
        deliberately excluded from the estimate until they produce a measurement.
        Each exit is bounded by both its configured RPS and the concurrency/latency
        service-rate limit.
        """
        if max_in_flight_per_exit < 1:
            raise ValueError("max_in_flight_per_exit must be positive")
        now = self._clock()
        capacity_by_identity: dict[str, float] = {}
        budget = self._capability_exit_budgets.get(capability)
        for state in self._states.values():
            if (
                state.retired
                or not state.is_available(now, capability.transport_mode)
                or not self._capability_is_available(state, capability, now)
            ):
                continue
            qualification = state.qualifications.get(capability)
            latency_ms = qualification.ewma_latency_ms if qualification is not None else None
            if latency_ms is None or latency_ms <= 0:
                continue
            service_rate = max_in_flight_per_exit * 1000.0 / latency_ms
            route_capacity = min(max(state.endpoint.rps, 0.0), service_rate)
            if budget is not None:
                # What the provider tolerates per exit, not what its latency would allow.
                route_capacity = min(route_capacity, budget.sustained_rps)
            identity = self._capability_identity(state.endpoint)
            capacity_by_identity[identity] = max(capacity_by_identity.get(identity, 0.0), route_capacity)
        return sum(capacity_by_identity.values())

    async def reserve_source_capacity(self, source: str, requested: int) -> SourceCapacityReservation:
        requested = max(int(requested), 0)
        if requested == 0:
            return SourceCapacityReservation(self, source, 0)
        async with self._lock:
            limit = self._source_max_concurrency.get(source)
            if limit is None:
                return SourceCapacityReservation(self, source, requested)
            bound = self._source_bound_operations().get(source, 0)
            reserved = self._source_reserved_operations.get(source, 0)
            granted = min(requested, max(limit - bound - reserved, 0))
            if granted:
                self._source_reserved_operations[source] = reserved + granted
            return SourceCapacityReservation(self, source, granted)

    async def release_source_capacity(self, source: str, count: int) -> None:
        if count <= 0:
            return
        # Releases are booked synchronously, before any await. Releases run in ``finally`` blocks
        # of operations that are often being cancelled by a deadline; a second cancellation while
        # waiting for the pool lock used to skip the booking and leak the capacity for good.
        # The event loop is single-threaded, so this cannot interleave with a locked section.
        current = self._source_reserved_operations.get(source)
        if current is None:
            return
        remaining = max(current - count, 0)
        if remaining:
            self._source_reserved_operations[source] = remaining
        else:
            self._source_reserved_operations.pop(source, None)
        await self._notify_capacity_waiters()

    async def _notify_capacity_waiters(self) -> None:
        # Best effort: if cancelled before the lock is acquired, the booking above already
        # happened and the qualification maintenance tick wakes waiters soon after.
        async with self._capacity_condition:
            self._capacity_condition.notify_all()

    def _eligible_capability_states(
        self,
        *,
        capability: RouteCapability,
        exclude_route_ids: frozenset[str],
        exclude_exit_ips: frozenset[str],
        now: float,
        respect_source_capacity: bool = True,
    ) -> list[_ProxyState]:
        source_bound_operations = self._source_bound_operations()
        return [
            state
            for state in self._states.values()
            if not state.retired
            and state.is_available(now, capability.transport_mode)
            and self._capability_is_available(state, capability, now)
            and (
                state.endpoint.observed_exit_ip is None
                or self._exit_cooldown_until.get(state.endpoint.observed_exit_ip, 0.0) <= now
            )
            and (
                not respect_source_capacity or self._source_has_capacity(state.endpoint.source, source_bound_operations)
            )
            and state.endpoint.id not in exclude_route_ids
            and (state.endpoint.observed_exit_ip is None or state.endpoint.observed_exit_ip not in exclude_exit_ips)
        ]

    def _select_capability_state(
        self,
        states: list[_ProxyState],
        capability: RouteCapability,
        preferred_sources: tuple[str, ...],
        preserve_capabilities: tuple[RouteCapability, ...] = (),
        now: float | None = None,
    ) -> _ProxyState:
        current_now = self._clock() if now is None else now
        preference = {source: index for index, source in enumerate(preferred_sources)}
        default_tier = len(preferred_sources)
        tiers: dict[tuple[int, int], list[_ProxyState]] = {}
        for state in states:
            preservation_cost = sum(
                1
                for capability in preserve_capabilities
                if self._capability_is_available(state, capability, current_now)
            )
            tiers.setdefault((preservation_cost, preference.get(state.endpoint.source, default_tier)), []).append(state)
        for tier_index in sorted(tiers):
            available = [state for state in tiers[tier_index] if not self._is_overcommitted(state)]
            if available:
                candidates = available if len(available) <= 2 else self._rng.sample(available, k=2)
                return min(
                    candidates,
                    key=lambda state: self._capability_state_load_score(state, capability),
                )
        candidates = states if len(states) <= 2 else self._rng.sample(states, k=2)
        return min(
            candidates,
            key=lambda state: self._capability_state_load_score(state, capability),
        )

    async def bind_capability_route(
        self,
        *,
        requirement: RouteRequirement,
        operation_key: str | None,
        exclude_route_ids: frozenset[str] = frozenset(),
        exclude_exit_ips: frozenset[str] = frozenset(),
        wait_for_capacity: bool = True,
        wait_for_qualification: bool = False,
        exit_cost: int = 1,
    ) -> BoundRoute:
        """Bind a qualified route for ``requirement``.

        With ``wait_for_capacity`` the call waits while qualified routes exist but are all busy or
        outside their exit budget. With ``wait_for_qualification`` it also waits, instead of
        failing, while no route holds the capability at all (every exit cooling down or awaiting
        re-qualification); such a caller must bound the wait with its own deadline.
        ``exit_cost`` is how many provider requests the bound operation makes on the exit; it is
        charged to the requirement's exit budget, and only exits that can afford it are bound.
        """
        capability = requirement.capability
        self.register_requirement(requirement)
        async with self._capacity_condition:
            waiter: _CapabilityWaiter | None = None
            if wait_for_capacity:
                waiter = _CapabilityWaiter(requirement, exclude_route_ids, exclude_exit_ips, exit_cost)
                self._capability_waiters.setdefault(capability, []).append(waiter)
            try:
                return await self._bind_capability_route_locked(
                    requirement=requirement,
                    operation_key=operation_key,
                    exclude_route_ids=exclude_route_ids,
                    exclude_exit_ips=exclude_exit_ips,
                    wait_for_capacity=wait_for_capacity,
                    wait_for_qualification=wait_for_qualification,
                    waiter=waiter,
                    exit_cost=exit_cost,
                )
            finally:
                if waiter is not None:
                    queue = self._capability_waiters.get(capability, [])
                    if waiter in queue:
                        queue.remove(waiter)
                    if queue:
                        # Whatever this caller was ahead of in line is now free for the next one.
                        self._capacity_condition.notify_all()
                    else:
                        self._capability_waiters.pop(capability, None)

    def _bindable_capability_states(
        self,
        requirement: RouteRequirement,
        exclude_route_ids: frozenset[str],
        exclude_exit_ips: frozenset[str],
        now: float,
        exit_cost: int = 1,
    ) -> list[_ProxyState]:
        capability = requirement.capability
        eligible = self._eligible_capability_states(
            capability=capability,
            exclude_route_ids=exclude_route_ids,
            exclude_exit_ips=exclude_exit_ips,
            now=now,
        )
        return [
            state
            for state in eligible
            if not self._is_overcommitted(state)
            and self._requirement_has_bound_capacity(requirement, state.endpoint)
            and self._exit_budget_allows(capability, state.endpoint, now, exit_cost)
        ]

    def _states_left_by_earlier_waiters(
        self,
        waiter: _CapabilityWaiter,
        available: list[_ProxyState],
        now: float,
    ) -> tuple[list[_ProxyState], bool]:
        """Drop from ``available`` the exits an earlier waiter of the same capability can take.

        Each earlier waiter, oldest first, claims one exit it can use, preferring one this caller
        cannot use so that both get served when both can be. Returns what is left for ``waiter``
        and whether any exit it could have used was left to an earlier waiter.
        """
        queue = self._capability_waiters.get(waiter.requirement.capability, [])
        if not available or not queue or queue[0] is waiter:
            return available, False
        own_identities = {self._capability_identity(state.endpoint) for state in available}
        claimed: set[str] = set()
        for earlier in queue:
            if earlier is waiter or own_identities <= claimed:
                break
            usable = [
                identity
                for identity in (
                    self._capability_identity(state.endpoint)
                    for state in self._bindable_capability_states(
                        earlier.requirement, earlier.exclude_route_ids, earlier.exclude_exit_ips, now, earlier.exit_cost
                    )
                )
                if identity not in claimed
            ]
            if usable:
                claimed.add(next((identity for identity in usable if identity not in own_identities), usable[0]))
        left = [state for state in available if self._capability_identity(state.endpoint) not in claimed]
        return left, len(left) < len(available)

    async def _bind_capability_route_locked(
        self,
        *,
        requirement: RouteRequirement,
        operation_key: str | None,
        exclude_route_ids: frozenset[str],
        exclude_exit_ips: frozenset[str],
        wait_for_capacity: bool,
        wait_for_qualification: bool,
        waiter: _CapabilityWaiter | None,
        exit_cost: int = 1,
    ) -> BoundRoute:
        capability = requirement.capability
        preferred_sources = requirement.preferred_sources
        preserve_capabilities = requirement.preserve_capabilities
        consumer_id = requirement.consumer_id
        requested_refill = False
        while True:
            now = self._clock()
            candidates = self._eligible_capability_states(
                capability=capability,
                exclude_route_ids=exclude_route_ids,
                exclude_exit_ips=exclude_exit_ips,
                now=now,
                respect_source_capacity=False,
            )
            available = self._bindable_capability_states(
                requirement, exclude_route_ids, exclude_exit_ips, now, exit_cost
            )
            if waiter is not None:
                available, deferred = self._states_left_by_earlier_waiters(waiter, available, now)
                if deferred:
                    # The exit is free but an earlier caller is first in line: wake it, since it
                    # may be asleep on a recheck timer rather than on a capacity notification.
                    self._capacity_condition.notify_all()
            if available:
                state = self._select_capability_state(
                    available, capability, preferred_sources, preserve_capabilities, now
                )
                self._charge_exit_budget(capability, state.endpoint, now, exit_cost)
                state.bound_operations += 1
                self._record_requirement_bound_operation(requirement, state.endpoint, 1)
                source_key = (capability.key, state.endpoint.source)
                self._selected_source_counts[source_key] = self._selected_source_counts.get(source_key, 0) + 1
                if preferred_sources:
                    if state.endpoint.source == preferred_sources[0]:
                        self._generic_preferred_hit_count += 1
                    else:
                        self._generic_preferred_fallback_count += 1
                return BoundRoute(
                    pool=self,
                    endpoint=state.endpoint,
                    requirement=requirement,
                    operation_key=operation_key,
                )
            if not wait_for_capacity or (not candidates and not wait_for_qualification):
                raise ProxyUnavailableError(f"No qualified route is available for {consumer_id} ({capability.key})")
            if not candidates and not requested_refill:
                # Nothing holds the capability: make sure re-qualification is running rather
                # than waiting for the next maintenance tick to notice.
                requested_refill = True
                self._notify_capability_changed(capability)
            budget_waits = [
                self._exit_budget_wait_seconds(capability, state.endpoint, now, exit_cost) for state in candidates
            ]
            delay = min([wait for wait in budget_waits if wait > 0.0] + [CAPABILITY_WAIT_RECHECK_SECONDS])
            try:
                async with asyncio.timeout(delay):
                    await self._capacity_condition.wait()
            except TimeoutError:
                pass

    async def lease_candidate_request(
        self, endpoint: ProxyEndpoint, *, requirement: RouteRequirement, exit_cost: int = 1
    ) -> ProxyLease:
        """Lease a known candidate before it owns the semantic capability."""
        state = self._states.get(endpoint.id)
        mode = requirement.capability.transport_mode
        if state is None or state.retired or not endpoint.supports(mode) or not state.is_available(self._clock(), mode):
            raise ProxyUnavailableError(f"Candidate route {endpoint.id} cannot serve {mode}")
        lease = await self._lease_state(
            state,
            consumer_id=requirement.consumer_id,
            operation_key=f"qualification:{requirement.capability.key}",
            requirement=requirement,
            allow_retired=False,
        )
        # A probe makes provider requests on the exit like serving does, so it is paid from the
        # same budget (``exit_cost`` requests). It is never refused here: the qualifier does not
        # probe spent exits, and the debt a probe leaves delays serving until the exit has rested.
        self._charge_exit_budget(requirement.capability, endpoint, self._clock(), exit_cost)
        return lease

    async def lease_request(self, route: BoundRoute, *, requirement: RouteRequirement) -> ProxyLease:
        endpoint = route.endpoint
        if route.requirement != requirement:
            raise ProxyUnavailableError(f"Bound route {endpoint.id} requirement does not match the lease requirement")
        state = self._states.get(endpoint.id)
        mode = requirement.capability.transport_mode
        if state is None or not endpoint.supports(mode):
            raise ProxyUnavailableError(f"Bound route {endpoint.id} cannot serve {mode}")
        return await self._lease_state(
            state,
            consumer_id=route.consumer_id,
            operation_key=route.operation_key,
            requirement=requirement,
            allow_retired=True,
        )

    async def _lease_state(
        self,
        state: _ProxyState,
        *,
        consumer_id: str,
        operation_key: str | None,
        requirement: RouteRequirement,
        allow_retired: bool,
    ) -> ProxyLease:
        endpoint = state.endpoint
        mode = requirement.capability.transport_mode
        semaphore_owned = False
        capability_semaphore: asyncio.Semaphore | None = None
        capability_semaphore_owned = False
        try:
            await state.semaphore.acquire()
            semaphore_owned = True
            if requirement.max_in_flight_per_exit is not None:
                capability_semaphore = self._capability_exit_semaphore_for(
                    requirement.capability, endpoint, requirement.max_in_flight_per_exit
                )
                await capability_semaphore.acquire()
                capability_semaphore_owned = True
            await state.limiter.acquire()
            if requirement.apply_exit_spacing:
                exit_limiter = self._exit_limiter_for(endpoint)
                if exit_limiter is not None:
                    await exit_limiter.acquire()
            async with self._lock:
                current = self._states.get(endpoint.id)
                if current is None or (current.retired and not allow_retired) or not current.endpoint.supports(mode):
                    raise ProxyUnavailableError(f"Route {endpoint.id} cannot serve {mode}")
                current.in_flight += 1
                semaphore_owned = False
                capability_semaphore_owned = False
                return ProxyLease(
                    self,
                    current.endpoint,
                    consumer_id,
                    operation_key,
                    mode,
                    _capability_semaphore=capability_semaphore,
                )
        finally:
            if capability_semaphore_owned and capability_semaphore is not None:
                capability_semaphore.release()
            if semaphore_owned:
                state.semaphore.release()

    async def release(
        self,
        endpoint: ProxyEndpoint,
        *,
        capability_semaphore: asyncio.Semaphore | None = None,
    ) -> None:
        # Booked without awaiting (see ``release_source_capacity``): a leaked route semaphore or
        # per-exit capability semaphore makes every later lease of that route wait forever.
        state = self._states.get(endpoint.id)
        if state is None:
            return
        state.in_flight = max(state.in_flight - 1, 0)
        state.semaphore.release()
        if capability_semaphore is not None:
            capability_semaphore.release()
        self._gc_retired_locked(endpoint.id)

    async def release_bound_route(
        self,
        endpoint: ProxyEndpoint,
        *,
        requirement: RouteRequirement,
    ) -> None:
        state = self._states.get(endpoint.id)
        if state is None:
            return
        state.bound_operations = max(state.bound_operations - 1, 0)
        self._record_requirement_bound_operation(requirement, endpoint, -1)
        self._retire_spent_route(state, requirement.capability)
        self._gc_retired_locked(endpoint.id)
        await self._notify_capacity_waiters()

    def _retire_spent_route(self, state: _ProxyState, capability: RouteCapability) -> None:
        """Retire a replaceable route whose exit has spent its budget for ``capability``.

        Waiting out the provider's window would leave the route useless to that provider for
        the window; a replaceable source can bring a fresh exit now instead. Like success-budget
        rotation this keeps the source's healthy floor, so other providers keep their capacity.
        """
        endpoint = state.endpoint
        if state.retired or not endpoint.replaceable or not self.exit_budget_spent(capability, endpoint):
            return
        if self._healthy_source_route_count(endpoint.source) <= self._source_healthy_retirement_floor.get(
            endpoint.source, 0
        ):
            return
        now = self._clock()
        interval = self._source_exit_budget_rotation_interval.get(endpoint.source, 0.0)
        last = self._last_exit_budget_rotation.get(endpoint.source)
        if interval > 0 and last is not None and now - last < interval:
            return
        self._last_exit_budget_rotation[endpoint.source] = now
        state.retired = True
        state.retirement_reason = "exit_budget"
        self._exit_budget_retirement_count += 1

    def retire_spent_routes(self) -> int:
        """Retire idle replaceable routes whose exit has spent a capability's budget."""
        retired = 0
        for capability in self._capability_exit_budgets:
            for state in list(self._states.values()):
                if state.retired or not state.endpoint.replaceable:
                    continue
                self._retire_spent_route(state, capability)
                if state.retired:
                    retired += 1
                    self._gc_retired_locked(state.endpoint.id)
        # Waiters are woken by the caller (the qualification maintenance tick notifies them).
        return retired

    def _healthy_source_route_count(self, source: str) -> int:
        now = self._clock()
        return sum(
            1
            for candidate in self._states.values()
            if candidate.endpoint.source == source
            and not candidate.retired
            and (candidate.cooldown_until is None or candidate.cooldown_until <= now)
            and (
                candidate.endpoint.observed_exit_ip is None
                or self._exit_cooldown_until.get(candidate.endpoint.observed_exit_ip, 0.0) <= now
            )
        )

    async def record_success(self, endpoint: ProxyEndpoint, *, latency_ms: float | None = None) -> None:
        async with self._capacity_condition:
            state = self._states.get(endpoint.id)
            if state is None:
                return
            state.consecutive_failures = 0
            exit_ip = endpoint.observed_exit_ip
            if exit_ip is None or self._exit_cooldown_until.get(exit_ip, 0.0) <= self._clock():
                state.cooldown_until = None
            state.last_success_at = self._clock()
            state.successful_requests += 1
            if latency_ms is not None:
                state.ewma_latency_ms = (
                    latency_ms if state.ewma_latency_ms is None else state.ewma_latency_ms * 0.8 + latency_ms * 0.2
                )
            success_budget = endpoint.retire_after_successes
            retirement_floor = self._source_healthy_retirement_floor.get(endpoint.source, 0)
            healthy_source_routes = sum(
                1
                for candidate in self._states.values()
                if candidate.endpoint.source == endpoint.source
                and not candidate.retired
                and (candidate.cooldown_until is None or candidate.cooldown_until <= self._clock())
                and (
                    candidate.endpoint.observed_exit_ip is None
                    or self._exit_cooldown_until.get(candidate.endpoint.observed_exit_ip, 0.0) <= self._clock()
                )
            )
            if (
                success_budget is not None
                and success_budget > 0
                and state.successful_requests >= success_budget
                and not state.retired
                and healthy_source_routes > retirement_floor
            ):
                state.retired = True
                state.retirement_reason = "success_budget"
                if exit_ip is not None and self._healthy_retirement_cooldown_seconds > 0:
                    healthy_cooldown_until = self._clock() + self._healthy_retirement_cooldown_seconds
                    self._exit_cooldown_until[exit_ip] = max(
                        healthy_cooldown_until,
                        self._exit_cooldown_until.get(exit_ip, 0.0),
                    )
                self._gc_retired_locked(endpoint.id)
            self._capacity_condition.notify_all()

    async def record_failure(self, endpoint: ProxyEndpoint | None, *, cooldown_seconds: float | None = None) -> None:
        if endpoint is None:
            return
        async with self._lock:
            state = self._states.get(endpoint.id)
            if state is None:
                return
            state.consecutive_failures += 1
            self._transport_failure_events_count += 1
            if state.consecutive_failures >= self._failure_threshold:
                state.cooldown_until = self._clock() + (
                    self._cooldown_seconds if cooldown_seconds is None else max(cooldown_seconds, 0.0)
                )

    async def record_reputation_failure(
        self,
        endpoint: ProxyEndpoint,
        *,
        cooldown_seconds: float | None = None,
    ) -> None:
        async with self._capacity_condition:
            state = self._states.get(endpoint.id)
            if state is None:
                return
            state.reputation_failures += 1
            self._reputation_failure_events_count += 1
            cooldown_until = self._clock() + (
                self._reputation_cooldown_seconds if cooldown_seconds is None else max(cooldown_seconds, 0.0)
            )
            exit_ip = endpoint.observed_exit_ip
            if exit_ip is None:
                state.cooldown_until = cooldown_until
            else:
                self._exit_cooldown_until[exit_ip] = max(cooldown_until, self._exit_cooldown_until.get(exit_ip, 0.0))
                for candidate in self._states.values():
                    if candidate.endpoint.observed_exit_ip == exit_ip:
                        candidate.cooldown_until = cooldown_until
            if endpoint.replaceable and not state.retired:
                state.retired = True
                state.retirement_reason = "reputation_failure"
                self._gc_retired_locked(endpoint.id)
            self._capacity_condition.notify_all()

    def prune_expired_state(self) -> int:
        """Drop bookkeeping that can no longer affect a decision.

        Cooldown maps are keyed by exit identity and only ever grew; Tor/Nord rotation keeps
        minting new exits, so a long-running process accumulated one entry per exit ever seen.
        An expired cooldown is equivalent to an absent one, and limiters/semaphores of exits
        that no route uses any more are recreated on demand.
        """
        now = self._clock()
        removed = 0
        expired_capabilities = [key for key, until in self._capability_cooldown_until.items() if until <= now]
        for capability_key in expired_capabilities:
            del self._capability_cooldown_until[capability_key]
        expired_exits = [key for key, until in self._exit_cooldown_until.items() if until <= now]
        for exit_key in expired_exits:
            del self._exit_cooldown_until[exit_key]
        removed += len(expired_capabilities) + len(expired_exits)
        live_identities = {self._capability_identity(state.endpoint) for state in self._states.values()}
        # A streak outlives its cooldown on purpose; it is dropped only with the exit itself.
        stale_streaks = [key for key in self._capability_failure_streak if key[0] not in live_identities]
        for streak_key in stale_streaks:
            del self._capability_failure_streak[streak_key]
        removed += len(stale_streaks)
        # A spent exit's route is retired when it is released; one that could not be retired then
        # (source floor, rotation spacing) is never bound again for that capability, so without
        # this sweep it would sit spent for the whole window instead of being replaced.
        self.retire_spent_routes()
        # Spend outside the window is equivalent to none. Spend of exits no route uses any more is
        # kept on purpose: a rotated source can land on the same exit again within the window.
        budget_keys_before = len(self._exit_budget_spend_times)
        for capability, identity in list(self._exit_budget_spend_times):
            self._exit_budget_spend(capability, identity, now)
        removed += budget_keys_before - len(self._exit_budget_spend_times)
        stale_limiters = [key for key in self._exit_limiters if key not in live_identities]
        for limiter_key in stale_limiters:
            del self._exit_limiters[limiter_key]
        stale_semaphores = [
            key
            for key, semaphore in self._capability_exit_semaphores.items()
            if key[1] not in live_identities
            and key not in self._capability_exit_bound_operations
            and not semaphore.locked()
        ]
        for semaphore_key in stale_semaphores:
            del self._capability_exit_semaphores[semaphore_key]
        stale_expiries = {entry for entry in self._qualification_expiry_seen if entry[0] not in self._states}
        if stale_expiries:
            self._qualification_expiry_seen -= stale_expiries
            self._qualification_expired_pruned += len(stale_expiries)
        return removed + len(stale_limiters) + len(stale_semaphores) + len(stale_expiries)

    def metrics(self) -> dict[str, object]:
        now = self._clock()
        qualified_routes: dict[str, int] = {}
        qualified_exits: dict[str, set[str]] = {}
        for state in self._states.values():
            for capability, record in state.qualifications.items():
                if record.expires_at <= now:
                    self._qualification_expiry_seen.add((state.endpoint.id, capability, record.expires_at))
                    continue
                if not self._capability_is_available(state, capability, now):
                    continue
                qualified_routes[capability.key] = qualified_routes.get(capability.key, 0) + 1
                qualified_exits.setdefault(capability.key, set()).add(self._capability_identity(state.endpoint))
        capability_cooldown_count = sum(1 for until in self._capability_cooldown_until.values() if until > now)
        selected_sources: dict[str, dict[str, int]] = {}
        for (capability_key, source), count in self._selected_source_counts.items():
            selected_sources.setdefault(capability_key, {})[source] = count
        return {
            "endpoint_count": len(self._states),
            "in_flight": sum(state.in_flight for state in self._states.values()),
            "bound_operations": sum(state.bound_operations for state in self._states.values()),
            "cooldown_count": sum(
                1 for state in self._states.values() if state.cooldown_until is not None and state.cooldown_until > now
            ),
            "route_transport_failure_events_total": self._transport_failure_events_count,
            "route_capability_failure_events_total": self._capability_failure_count,
            "route_reputation_failure_events_total": self._reputation_failure_events_count,
            "route_exit_budget_retirements_total": self._exit_budget_retirement_count,
            "route_consecutive_failure_streak_sum": sum(state.consecutive_failures for state in self._states.values()),
            "route_reputation_failure_streak_sum": sum(state.reputation_failures for state in self._states.values()),
            "source_bound_operations": self._source_bound_operations(),
            "source_reserved_operations": dict(self._source_reserved_operations),
            "qualified_routes_by_capability": dict(sorted(qualified_routes.items())),
            "qualified_exits_by_capability": {key: len(exits) for key, exits in sorted(qualified_exits.items())},
            "qualification_success_total": self._qualification_success_count,
            "qualification_failure_total": self._capability_failure_count,
            "qualification_expired_count": len(self._qualification_expiry_seen) + self._qualification_expired_pruned,
            "capability_reputation_cooldown_count": capability_cooldown_count,
            "selected_source_counts_by_capability": selected_sources,
            "generic_public_first_hit_count": self._generic_preferred_hit_count,
            "generic_public_first_fallback_count": self._generic_preferred_fallback_count,
            "direct_route_count": 0,
        }

    def _capability_exit_semaphore_for(
        self,
        capability: RouteCapability,
        endpoint: ProxyEndpoint,
        limit: int,
    ) -> asyncio.Semaphore:
        if limit < 1:
            raise ValueError("max_in_flight_per_exit must be positive")
        key = (capability, self._capability_identity(endpoint))
        semaphore = self._capability_exit_semaphores.get(key)
        if semaphore is None:
            semaphore = asyncio.Semaphore(limit)
            self._capability_exit_semaphores[key] = semaphore
        return semaphore

    def _requirement_has_bound_capacity(
        self,
        requirement: RouteRequirement,
        endpoint: ProxyEndpoint,
    ) -> bool:
        limit = requirement.max_in_flight_per_exit
        if limit is None:
            return True
        key = (requirement.capability, self._capability_identity(endpoint))
        return self._capability_exit_bound_operations.get(key, 0) < limit

    def _record_requirement_bound_operation(
        self,
        requirement: RouteRequirement,
        endpoint: ProxyEndpoint,
        delta: int,
    ) -> None:
        if requirement.max_in_flight_per_exit is None:
            return
        key = (requirement.capability, self._capability_identity(endpoint))
        current = max(self._capability_exit_bound_operations.get(key, 0) + delta, 0)
        if current:
            self._capability_exit_bound_operations[key] = current
        else:
            self._capability_exit_bound_operations.pop(key, None)

    def _exit_limiter_for(self, endpoint: ProxyEndpoint) -> AsyncLimiter | None:
        if self._exit_min_interval_seconds <= 0:
            return None
        key = endpoint.observed_exit_ip or f"route:{endpoint.id}"
        limiter = self._exit_limiters.get(key)
        if limiter is None:
            limiter = AsyncLimiter(1, self._exit_min_interval_seconds)
            self._exit_limiters[key] = limiter
        return limiter

    def _source_bound_operations(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for state in self._states.values():
            source = state.endpoint.source
            counts[source] = counts.get(source, 0) + state.bound_operations
        return counts

    def _source_has_capacity(self, source: str, source_bound_operations: Mapping[str, int]) -> bool:
        limit = self._source_max_concurrency.get(source)
        if limit is None:
            return True
        return source_bound_operations.get(source, 0) + self._source_reserved_operations.get(source, 0) < limit

    @staticmethod
    def _is_overcommitted(state: _ProxyState) -> bool:
        capacity = max(state.endpoint.max_concurrency, 1)
        return max(state.in_flight, state.bound_operations) >= capacity

    @staticmethod
    def _state_load_score(state: _ProxyState) -> tuple[float, int, bool, float, str]:
        capacity = max(state.endpoint.max_concurrency, 1)
        request_load = state.in_flight / capacity
        bound_load = state.bound_operations / capacity
        return (
            bound_load + request_load,
            state.consecutive_failures + state.reputation_failures,
            state.ewma_latency_ms is None,
            state.ewma_latency_ms or 0.0,
            state.endpoint.id,
        )

    @staticmethod
    def _capability_state_load_score(
        state: _ProxyState,
        capability: RouteCapability,
    ) -> tuple[float, int, bool, float, bool, float, str]:
        capacity = max(state.endpoint.max_concurrency, 1)
        request_load = state.in_flight / capacity
        bound_load = state.bound_operations / capacity
        qualification = state.qualifications.get(capability)
        capability_latency = qualification.ewma_latency_ms if qualification is not None else None
        return (
            bound_load + request_load,
            state.consecutive_failures + state.reputation_failures,
            capability_latency is None,
            capability_latency or 0.0,
            state.ewma_latency_ms is None,
            state.ewma_latency_ms or 0.0,
            state.endpoint.id,
        )

    async def reconcile_source(
        self,
        source: str,
        endpoints: Iterable[ProxyEndpoint],
    ) -> None:
        replacement = {endpoint.id: endpoint for endpoint in endpoints}
        if any(endpoint.replaceable for endpoint in replacement.values()):
            self._replaceable_sources.add(source)
        else:
            self._replaceable_sources.discard(source)
        if any(endpoint.source != source for endpoint in replacement.values()):
            raise ValueError("reconciled endpoint source must match source snapshot")

        async with self._capacity_condition:
            existing_source_ids = {
                endpoint_id for endpoint_id, state in self._states.items() if state.endpoint.source == source
            }

            for endpoint_id, endpoint in replacement.items():
                state = self._states.get(endpoint_id)
                if state is None:
                    self._states[endpoint_id] = self._new_state(endpoint)
                    continue
                if state.endpoint.source != source:
                    raise ValueError("route id is already owned by another source")
                if self._capacity_compatible(state.endpoint, endpoint):
                    identity_changed = (
                        state.endpoint.url != endpoint.url
                        or state.endpoint.observed_exit_ip != endpoint.observed_exit_ip
                    )
                    if identity_changed:
                        # Same route id, different physical exit: nothing measured on the old exit
                        # (capabilities, rotation budget, failure streak) applies to the new one.
                        state.qualifications.clear()
                        state.successful_requests = 0
                        state.consecutive_failures = 0
                        state.cooldown_until = None
                        state.retirement_reason = None
                        state.retired = False
                    elif state.retirement_reason is None:
                        # Only a route dropped by an earlier snapshot is revived; one retired for a
                        # reason (reputation, rotation budget, transport) stays retired until replaced.
                        state.retired = False
                    state.endpoint = endpoint
                elif state.bound_operations == 0 and state.in_flight == 0:
                    self._states[endpoint_id] = self._new_state(endpoint)
                else:
                    raise ValueError("cannot change route capacity while route is active")

            for endpoint_id in existing_source_ids - replacement.keys():
                state = self._states[endpoint_id]
                state.retired = True
                self._gc_retired_locked(endpoint_id)
            self._capacity_condition.notify_all()

    @staticmethod
    def _capacity_compatible(current: ProxyEndpoint, replacement: ProxyEndpoint) -> bool:
        return (
            current.max_concurrency == replacement.max_concurrency
            and current.rps == replacement.rps
            and current.retire_after_successes == replacement.retire_after_successes
            and current.replaceable == replacement.replaceable
        )

    @staticmethod
    def _build_limiter(endpoint: ProxyEndpoint) -> AsyncLimiter:
        return AsyncLimiter(max(endpoint.rps, 0.001), 1.0)

    @classmethod
    def _new_state(cls, endpoint: ProxyEndpoint) -> _ProxyState:
        return _ProxyState(
            endpoint=endpoint,
            semaphore=asyncio.Semaphore(max(endpoint.max_concurrency, 1)),
            limiter=cls._build_limiter(endpoint),
        )

    def _gc_retired_locked(self, endpoint_id: str) -> None:
        state = self._states.get(endpoint_id)
        if state is not None and state.retired and state.bound_operations == 0 and state.in_flight == 0:
            self._states.pop(endpoint_id, None)
            if state.retirement_reason is not None:
                self._retired_routes.put_nowait(
                    RetiredRoute(
                        source=state.endpoint.source,
                        route_id=state.endpoint.id,
                        reason=state.retirement_reason,
                    )
                )
