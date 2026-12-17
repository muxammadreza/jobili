from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

import jobili.proxy as _proxy_api
from jobili.config import Settings, settings
from jobili.proxy import ProxyPool as _ProxyPool
from jobili.proxy.capabilities import QualificationRecord as _QualificationRecord
from jobili.proxy.capabilities import RouteCapability as _RouteCapability


@pytest.fixture(autouse=True)
async def close_shared_store_between_tests() -> None:
    # Standalone provider tests may lazily open the process-wide Async-TinyDB store.
    # Production runtime owns and closes it, but pytest must provide equivalent
    # ownership so Async-TinyDB's AsinkRunner cannot survive into interpreter
    # finalization.
    from jobili.storage.store import close_store

    await close_store()
    try:
        yield
    finally:
        await close_store()


@pytest.fixture(autouse=True)
def test_settings(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    live = request.node.get_closest_marker("live") is not None
    configured = Settings() if live else None
    monkeypatch.setattr(settings, "jobili_env", "test")
    monkeypatch.setattr(settings, "jobili_job_id_secret", "")
    monkeypatch.setattr(settings, "jobili_browser_oxide_profile_file", None)
    monkeypatch.setattr(settings, "jobili_browser_oxide_max_iterations", 5)
    monkeypatch.setattr(
        settings,
        "jobili_browser_attempt_budget_seconds",
        configured.jobili_browser_attempt_budget_seconds if configured is not None else 3.5,
    )
    monkeypatch.setattr(
        settings,
        "jobili_browser_oxide_concurrency",
        configured.jobili_browser_oxide_concurrency if configured is not None else 1,
    )
    monkeypatch.setattr(settings, "jobili_browser_oxide_raise_on_challenge", True)
    monkeypatch.setattr(settings, "jobili_browser_oxide_retry_on_incomplete", False)
    monkeypatch.setattr(settings, "jobili_browser_oxide_retry_initial_seconds", 0)
    monkeypatch.setattr(settings, "jobili_browser_oxide_retry_max_seconds", 0)
    if not live:
        monkeypatch.setattr(settings, "jobili_nord_egress_enabled", False)
        monkeypatch.setattr(settings, "jobili_tor_egress_enabled", False)
        monkeypatch.setattr(settings, "jobili_warp_egress_enabled", False)
        monkeypatch.setattr(settings, "jobili_public_proxy_enabled", False)
    monkeypatch.setattr(settings, "jobili_eluta_persist_data", False)
    monkeypatch.setattr(settings, "jobili_job_retention_days", 0)
    monkeypatch.setattr(settings, "jobili_job_retention_cleanup_interval_seconds", 86400)
    monkeypatch.setattr(settings, "jobili_jobbank_municipality_refresh_enabled", True)
    monkeypatch.setattr(settings, "jobili_jobbank_municipality_refresh_ttl_seconds", 21600)

# Test-only compatibility for historical proxy-pool regression tests. Production
# code intentionally no longer exposes source policies or direct leases.



@dataclass(frozen=True)
class _LegacyRouteSelectionPolicy:
    consumer_id: str
    allowed_sources: frozenset[str] | None = None
    source_priorities: dict[str, int] | None = None
    allow_direct: bool = False
    allow_untrusted_public: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_priorities", self.source_priorities or {})


def _legacy_state_matches(state: Any, policy: _LegacyRouteSelectionPolicy, modes: frozenset[str], now: float) -> bool:
    endpoint = state.endpoint
    if state.retired or not all(endpoint.supports(mode) for mode in modes):
        return False
    if state.cooldown_until is not None and state.cooldown_until > now:
        return False
    if endpoint.observed_exit_ip is not None and state.endpoint.observed_exit_ip in getattr(state, "_excluded", ()):
        return False
    if policy.allowed_sources is not None and endpoint.source not in policy.allowed_sources:
        return False
    return not (
        endpoint.trust_class == "untrusted_public" and not policy.allow_untrusted_public
    )


def _legacy_capability(policy: _LegacyRouteSelectionPolicy, modes: frozenset[str]) -> _RouteCapability:
    mode = "browser" if "browser" in modes else "static"
    sources = "*" if policy.allowed_sources is None else ",".join(sorted(policy.allowed_sources))
    priorities = ",".join(
        f"{source}:{priority}" for source, priority in sorted((policy.source_priorities or {}).items())
    )
    identity = f"{policy.consumer_id}:{','.join(sorted(modes))}:{sources}:{priorities}:{policy.allow_direct}"
    return _RouteCapability(f"legacy-test:{identity}", mode, mode)


async def _legacy_bind_route(
    self: _ProxyPool,
    *,
    policy: _LegacyRouteSelectionPolicy,
    operation_key: str | None,
    required_modes: frozenset[str],
    exclude_route_ids: frozenset[str] = frozenset(),
    exclude_exit_ips: frozenset[str] = frozenset(),
    wait_for_capacity: bool = False,
):
    capability = _legacy_capability(policy, required_modes)
    if wait_for_capacity:
        async with self._capacity_condition:
            while True:
                now = self._clock()
                structural = [
                    state
                    for state in self._states.values()
                    if _legacy_state_matches(state, policy, required_modes, now)
                    and state.endpoint.id not in exclude_route_ids
                    and (
                        state.endpoint.observed_exit_ip is None
                        or state.endpoint.observed_exit_ip not in exclude_exit_ips
                    )
                ]
                priorities = policy.source_priorities or {}
                if structural:
                    primary = structural
                    if priorities:
                        primary_priority = min(
                            priorities.get(state.endpoint.source, 50) for state in structural
                        )
                        primary = [
                            state
                            for state in structural
                            if priorities.get(state.endpoint.source, 50) == primary_priority
                        ]
                    if primary and all(self._is_overcommitted(state) for state in primary):
                        await self._capacity_condition.wait()
                        continue
                if not structural:
                    allowed = policy.allowed_sources
                    replaceable = self._replaceable_sources if allowed is None else self._replaceable_sources.intersection(allowed)
                    if replaceable:
                        await self._capacity_condition.wait()
                        continue
                break
    now = self._clock()
    for state in self._states.values():
        if (
            _legacy_state_matches(state, policy, required_modes, now)
            and state.endpoint.id not in exclude_route_ids
            and (
                state.endpoint.observed_exit_ip is None
                or state.endpoint.observed_exit_ip not in exclude_exit_ips
            )
        ):
            state.qualifications[capability] = _QualificationRecord(now, 10**12, 1.0)
    preferred_sources = tuple(
        source
        for source, _priority in sorted(
            (policy.source_priorities or {}).items(), key=lambda item: item[1]
        )
    )
    try:
        requirement = _proxy_api.RouteRequirement(
            consumer_id=policy.consumer_id,
            capability=capability,
            preferred_sources=preferred_sources,
        )
        return await self.bind_capability_route(
            requirement=requirement,
            operation_key=operation_key,
            exclude_route_ids=exclude_route_ids,
            exclude_exit_ips=exclude_exit_ips,
            wait_for_capacity=False,
        )
    except _proxy_api.ProxyUnavailableError:
        if policy.allow_direct:
            return _LegacyDirectBoundRoute(policy.consumer_id, operation_key)
        raise


class _LegacyDirectBoundRoute:
    endpoint = None

    def __init__(self, consumer_id: str, operation_key: str | None) -> None:
        self.consumer_id = consumer_id
        self.operation_key = operation_key

    async def release(self) -> None:
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


class _LegacyDirectLease:
    endpoint = None

    async def mark_success(self, **_kwargs: object) -> None:
        return None

    async def mark_failure(self, **_kwargs: object) -> None:
        return None

    async def release(self) -> None:
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


async def _legacy_lease(
    self: _ProxyPool,
    consumer_id: str,
    session_key: str | None,
    mode: str,
    *,
    policy: _LegacyRouteSelectionPolicy | None = None,
):
    if policy is None:
        return _LegacyDirectLease()
    route = await _legacy_bind_route(
        self,
        policy=policy,
        operation_key=session_key,
        required_modes=frozenset({mode}),
    )
    if route.endpoint is None:
        return _LegacyDirectLease()
    lease = await self.lease_request(route, requirement=route.requirement)
    original_release = lease.release

    async def release_with_route() -> None:
        await original_release()
        await route.release()

    lease.release = release_with_route  # type: ignore[method-assign]
    return lease


def _legacy_eligible(self: _ProxyPool, policy: _LegacyRouteSelectionPolicy, modes: frozenset[str]) -> list[Any]:
    now = self._clock()
    return [state for state in self._states.values() if _legacy_state_matches(state, policy, modes, now)]


def _legacy_can_bind(self: _ProxyPool, policy: _LegacyRouteSelectionPolicy, modes: frozenset[str]) -> bool:
    return policy.allow_direct or bool(_legacy_eligible(self, policy, modes))


def _legacy_available_route_count(
    self: _ProxyPool,
    policy: _LegacyRouteSelectionPolicy,
    modes: frozenset[str],
    *,
    source: str | None = None,
) -> int:
    states = _legacy_eligible(self, policy, modes)
    if source is not None:
        states = [state for state in states if state.endpoint.source == source]
    return len(states)


def _legacy_available_exit_count(self: _ProxyPool, policy: _LegacyRouteSelectionPolicy, modes: frozenset[str]) -> int:
    states = _legacy_eligible(self, policy, modes)
    return len({state.endpoint.observed_exit_ip or f"route:{state.endpoint.id}" for state in states})


_proxy_api.RouteSelectionPolicy = _LegacyRouteSelectionPolicy  # type: ignore[attr-defined]
_ProxyPool.bind_route = _legacy_bind_route  # type: ignore[attr-defined]
_ProxyPool.lease = _legacy_lease  # type: ignore[attr-defined]
_ProxyPool.can_bind = _legacy_can_bind  # type: ignore[attr-defined]
_ProxyPool.available_route_count = _legacy_available_route_count  # type: ignore[attr-defined]
_ProxyPool.available_exit_count = _legacy_available_exit_count  # type: ignore[attr-defined]
