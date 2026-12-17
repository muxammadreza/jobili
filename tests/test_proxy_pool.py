from __future__ import annotations

import asyncio
import random

import pytest

import jobili.proxy as proxy_api
from jobili.egress.qualification import ELUTA_FULL_DETAIL
from jobili.proxy import ProxyPool, ProxyUnavailableError, RouteRequirement
from jobili.proxy.models import ProxyEndpoint


def _endpoint(endpoint_id: str, *, supports_browser: bool = True, supports_static: bool = True) -> ProxyEndpoint:
    return ProxyEndpoint(
        id=endpoint_id,
        url="socks" + f"5h://127.0.0.1:{11000 + int(endpoint_id[-1])}",
        max_concurrency=1,
        rps=100,
        supports_browser=supports_browser,
        supports_static=supports_static,
    )


@pytest.mark.asyncio
async def test_proxy_pool_respects_endpoint_modes() -> None:
    pool = ProxyPool([_endpoint("p1", supports_browser=False), _endpoint("p2", supports_static=False)])
    policy = _policy(allowed_sources=frozenset({"manual"}))

    static_route = await pool.bind_route(
        policy=policy,
        operation_key="rss",
        required_modes=frozenset({"static"}),
    )
    browser_route = await pool.bind_route(
        policy=policy,
        operation_key="search",
        required_modes=frozenset({"browser"}),
    )
    static_lease = await pool.lease_request(static_route, requirement=static_route.requirement)
    browser_lease = await pool.lease_request(browser_route, requirement=browser_route.requirement)

    assert static_lease.endpoint is not None
    assert browser_lease.endpoint is not None
    assert static_lease.endpoint.id == "p1"
    assert browser_lease.endpoint.id == "p2"

    await static_lease.release()
    await browser_lease.release()
    await static_route.release()
    await browser_route.release()


@pytest.mark.asyncio
async def test_proxy_pool_cools_down_failed_endpoint() -> None:
    now = 100.0

    def clock() -> float:
        return now

    pool = ProxyPool([_endpoint("p1")], failure_threshold=1, cooldown_seconds=30, clock=clock)
    policy = _policy(allowed_sources=frozenset({"manual"}))
    route = await pool.bind_route(
        policy=policy,
        operation_key="rss",
        required_modes=frozenset({"static"}),
    )
    lease = await pool.lease_request(route, requirement=route.requirement)
    await lease.mark_failure()
    await lease.release()
    await route.release()

    with pytest.raises(ProxyUnavailableError):
        await pool.bind_route(
            policy=policy,
            operation_key="other",
            required_modes=frozenset({"static"}),
        )


@pytest.mark.asyncio
async def test_proxy_pool_enforces_source_wide_concurrency_and_overflows_to_next_source() -> None:
    nord = [
        ProxyEndpoint(
            id=f"nord-{index}",
            url=f"socks5h://nord-{index}:1080",
            source="nord",
            max_concurrency=1,
            rps=100,
        )
        for index in range(10)
    ]
    warp = ProxyEndpoint(
        id="warp-1",
        url="socks5h://warp:1080",
        source="warp",
        max_concurrency=8,
        rps=100,
    )
    pool = ProxyPool(
        [*nord, warp],
        source_max_concurrency={"nord": 8},
        rng=random.Random(0),
    )
    policy = _policy(
        allowed_sources=frozenset({"nord", "warp"}),
        source_priorities={"nord": 10, "warp": 20},
    )

    bound = [
        await pool.bind_route(
            policy=policy,
            operation_key=f"detail-{index}",
            required_modes=frozenset({"browser"}),
        )
        for index in range(8)
    ]
    assert all(route.endpoint is not None and route.endpoint.source == "nord" for route in bound)

    overflow = await pool.bind_route(
        policy=policy,
        operation_key="detail-overflow",
        required_modes=frozenset({"browser"}),
    )
    assert overflow.endpoint is not None
    assert overflow.endpoint.source == "warp"

    await bound[0].release()
    replacement = await pool.bind_route(
        policy=policy,
        operation_key="detail-replacement",
        required_modes=frozenset({"browser"}),
    )
    assert replacement.endpoint is not None
    assert replacement.endpoint.source == "nord"

    for route in bound[1:]:
        await route.release()
    await overflow.release()
    await replacement.release()
    assert pool.metrics()["source_bound_operations"] == {"nord": 0, "warp": 0}


@pytest.mark.asyncio
async def test_source_capacity_is_restored_even_when_bound_release_is_cancelled() -> None:
    endpoint = ProxyEndpoint(
        id="nord-1",
        url="socks5h://nord-1:1080",
        source="nord",
        max_concurrency=1,
        rps=100,
    )
    pool = ProxyPool([endpoint], source_max_concurrency={"nord": 1})
    policy = _policy(allowed_sources=frozenset({"nord"}), source_priorities={"nord": 10})
    route = await pool.bind_route(
        policy=policy,
        operation_key="first",
        required_modes=frozenset({"browser"}),
    )

    # The release is cancelled while it waits for the pool lock (a deadline firing inside a
    # ``finally``). The capacity must already be booked back, or the route stays bound forever.
    await pool._lock.acquire()
    release_task = asyncio.create_task(route.release())
    await asyncio.sleep(0)
    release_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await release_task
    pool._lock.release()

    assert pool.metrics()["source_bound_operations"] == {"nord": 0}
    await route.release()  # A retried release is a no-op, not a second decrement.
    next_route = await pool.bind_route(
        policy=policy,
        operation_key="next",
        required_modes=frozenset({"browser"}),
    )
    assert pool.metrics()["source_bound_operations"] == {"nord": 1}
    await next_route.release()
    assert pool.metrics()["source_bound_operations"] == {"nord": 0}


@pytest.mark.asyncio
async def test_source_capacity_reservation_shares_budget_with_bound_operations() -> None:
    nord = [
        ProxyEndpoint(
            id=f"nord-r-{index}",
            url=f"socks5h://nord-r-{index}:1080",
            source="nord",
            max_concurrency=1,
            rps=100,
        )
        for index in range(10)
    ]
    warp = ProxyEndpoint(
        id="warp-r-1",
        url="socks5h://warp-r:1080",
        source="warp",
        max_concurrency=8,
        rps=100,
    )
    pool = ProxyPool([*nord, warp], source_max_concurrency={"nord": 8}, rng=random.Random(0))
    policy = _policy(
        allowed_sources=frozenset({"nord", "warp"}),
        source_priorities={"nord": 10, "warp": 20},
    )

    reservation = await pool.reserve_source_capacity("nord", 2)
    assert reservation.count == 2
    routes = [
        await pool.bind_route(
            policy=policy,
            operation_key=f"reserved-{index}",
            required_modes=frozenset({"browser"}),
        )
        for index in range(7)
    ]
    assert sum(route.endpoint is not None and route.endpoint.source == "nord" for route in routes) == 6
    assert routes[-1].endpoint is not None and routes[-1].endpoint.source == "warp"

    await reservation.release()
    replacement = await pool.bind_route(
        policy=policy,
        operation_key="after-reservation",
        required_modes=frozenset({"browser"}),
    )
    assert replacement.endpoint is not None and replacement.endpoint.source == "nord"

    for route in routes:
        await route.release()
    await replacement.release()
    assert pool.metrics()["source_reserved_operations"] == {}


@pytest.mark.asyncio
async def test_source_capacity_reservation_grants_only_available_slots() -> None:
    endpoint = ProxyEndpoint(
        id="nord-r-1",
        url="socks5h://nord-r-1:1080",
        source="nord",
        max_concurrency=1,
        rps=100,
    )
    pool = ProxyPool([endpoint], source_max_concurrency={"nord": 2})
    policy = _policy(allowed_sources=frozenset({"nord"}), source_priorities={"nord": 10})
    route = await pool.bind_route(
        policy=policy,
        operation_key="active",
        required_modes=frozenset({"browser"}),
    )

    reservation = await pool.reserve_source_capacity("nord", 8)
    assert reservation.count == 1
    second = await pool.reserve_source_capacity("nord", 1)
    assert second.count == 0

    await reservation.release()
    await second.release()
    await route.release()


@pytest.mark.asyncio
async def test_proxy_pool_serializes_per_endpoint_concurrency() -> None:
    pool = ProxyPool([_endpoint("p1")])
    route = await pool.bind_route(
        policy=_policy(allowed_sources=frozenset({"manual"})),
        operation_key="a",
        required_modes=frozenset({"static"}),
    )
    lease = await pool.lease_request(route, requirement=route.requirement)

    waiter = asyncio.create_task(pool.lease_request(route, requirement=route.requirement))
    await asyncio.sleep(0)
    assert not waiter.done()

    await lease.release()
    second = await asyncio.wait_for(waiter, timeout=1)
    await second.release()
    await route.release()


@pytest.mark.asyncio
async def test_proxy_partial_acquisition_cancellation_restores_semaphore_capacity() -> None:
    pool = ProxyPool([_endpoint("p1")])
    state = pool._states["p1"]
    entered = asyncio.Event()
    block = asyncio.Event()

    class BlockingLimiter:
        async def acquire(self) -> None:
            entered.set()
            await block.wait()

    state.limiter = BlockingLimiter()  # type: ignore[assignment]
    route = await pool.bind_route(
        policy=_policy(allowed_sources=frozenset({"manual"})),
        operation_key=None,
        required_modes=frozenset({"static"}),
    )
    task = asyncio.create_task(pool.lease_request(route, requirement=route.requirement))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    class InstantLimiter:
        async def acquire(self) -> None:
            return None

    state.limiter = InstantLimiter()  # type: ignore[assignment]
    lease = await asyncio.wait_for(pool.lease_request(route, requirement=route.requirement), timeout=0.1)
    await lease.release()
    await route.release()
    assert pool.metrics()["in_flight"] == 0


@pytest.mark.asyncio
async def test_proxy_lease_release_can_retry_after_cancellation_while_waiting_for_pool_lock() -> None:
    pool = ProxyPool([_endpoint("p1")])
    route = await pool.bind_route(
        policy=_policy(allowed_sources=frozenset({"manual"})),
        operation_key="release-cancel",
        required_modes=frozenset({"static"}),
    )
    lease = await pool.lease_request(route, requirement=route.requirement)

    await pool._lock.acquire()
    release_task = asyncio.create_task(lease.release())
    await asyncio.sleep(0)
    release_task.cancel()
    await asyncio.gather(release_task, return_exceptions=True)
    pool._lock.release()

    # The lease is returned without waiting for the pool lock, so a cancellation cannot leak it.
    assert pool.metrics()["in_flight"] == 0
    await lease.release()  # A retried release is a no-op.
    await route.release()

    assert pool.metrics()["in_flight"] == 0
    assert pool.metrics()["bound_operations"] == 0


@pytest.mark.asyncio
async def test_bound_route_release_can_retry_after_cancellation_while_waiting_for_pool_lock() -> None:
    pool = ProxyPool([_endpoint("p1")])
    route = await pool.bind_route(
        policy=_policy(allowed_sources=frozenset({"manual"})),
        operation_key="bound-release-cancel",
        required_modes=frozenset({"static"}),
    )

    await pool._lock.acquire()
    release_task = asyncio.create_task(route.release())
    await asyncio.sleep(0)
    release_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await release_task
    pool._lock.release()

    await route.release()

    assert pool.metrics()["bound_operations"] == 0


@pytest.mark.asyncio
async def test_proxy_lease_failure_recording_can_retry_after_cancellation_while_waiting_for_pool_lock() -> None:
    pool = ProxyPool([_endpoint("p1")])
    route = await pool.bind_route(
        policy=_policy(allowed_sources=frozenset({"manual"})),
        operation_key="outcome-cancel",
        required_modes=frozenset({"static"}),
    )
    lease = await pool.lease_request(route, requirement=route.requirement)

    await pool._lock.acquire()
    record_task = asyncio.create_task(lease.mark_failure())
    await asyncio.sleep(0)
    record_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await record_task
    pool._lock.release()

    await lease.mark_failure()
    await lease.release()
    await route.release()

    assert pool.metrics()["route_transport_failure_events_total"] == 1
    assert pool.metrics()["route_consecutive_failure_streak_sum"] == 1
    assert pool.metrics()["in_flight"] == 0
    assert pool.metrics()["bound_operations"] == 0


@pytest.mark.asyncio
async def test_proxy_lease_context_does_not_poison_route_for_application_exception() -> None:
    pool = ProxyPool([_endpoint("p1")], failure_threshold=1)
    policy = _policy(allowed_sources=frozenset({"manual"}))
    route = await pool.bind_route(
        policy=policy,
        operation_key=None,
        required_modes=frozenset({"static"}),
    )

    with pytest.raises(ValueError):
        async with await pool.lease_request(route, requirement=route.requirement):
            raise ValueError("parser bug")

    next_lease = await pool.lease_request(route, requirement=route.requirement)
    await next_lease.release()
    await route.release()


def _policy(
    *,
    allowed_sources: frozenset[str] | None = None,
    allow_direct: bool = False,
    allow_untrusted_public: bool = False,
    source_priorities: dict[str, int] | None = None,
) -> object:
    return proxy_api.RouteSelectionPolicy(
        consumer_id="consumer-a",
        allowed_sources=allowed_sources,
        source_priorities=source_priorities or {},
        allow_direct=allow_direct,
        allow_untrusted_public=allow_untrusted_public,
    )


@pytest.mark.asyncio
async def test_bind_route_requires_all_modes_and_honors_source_policy() -> None:
    nord = ProxyEndpoint(
        id="nord-a",
        url="socks5h://nord-a:1080",
        source="nord",
        supports_static=True,
        supports_browser=True,
    )
    public_static = ProxyEndpoint(
        id="public-a",
        url="https://public-a:443",
        source="public",
        supports_static=True,
        supports_browser=False,
        trust_class="untrusted_public",
    )
    pool = ProxyPool([nord, public_static])

    route = await pool.bind_route(
        policy=_policy(
            allowed_sources=frozenset({"nord", "public"}),
            allow_untrusted_public=True,
            source_priorities={"nord": 10, "public": 100},
        ),
        operation_key="op-1",
        required_modes=frozenset({"static", "browser"}),
    )

    assert route.endpoint == nord
    await route.release()


@pytest.mark.asyncio
async def test_bind_route_honors_route_and_exit_exclusions() -> None:
    endpoints = [
        ProxyEndpoint(
            id="nord-a",
            url="socks5h://nord-a:1080",
            source="nord",
            observed_exit_ip="203.0.113.1",
        ),
        ProxyEndpoint(
            id="nord-b",
            url="socks5h://nord-b:1080",
            source="nord",
            observed_exit_ip="203.0.113.2",
        ),
    ]
    pool = ProxyPool(endpoints)
    policy = _policy(allowed_sources=frozenset({"nord"}))

    by_id = await pool.bind_route(
        policy=policy,
        operation_key="op-id",
        required_modes=frozenset({"static"}),
        exclude_route_ids=frozenset({"nord-a"}),
    )
    by_exit = await pool.bind_route(
        policy=policy,
        operation_key="op-exit",
        required_modes=frozenset({"static"}),
        exclude_exit_ips=frozenset({"203.0.113.1"}),
    )

    assert by_id.endpoint == endpoints[1]
    assert by_exit.endpoint == endpoints[1]
    await by_id.release()
    await by_exit.release()


@pytest.mark.asyncio
async def test_bind_route_filters_untrusted_public_unless_policy_opts_in() -> None:
    public = ProxyEndpoint(
        id="public-a",
        url="http://8.8.8.8:8080",
        source="public",
        trust_class="untrusted_public",
    )
    pool = ProxyPool([public])

    with pytest.raises(ProxyUnavailableError):
        await pool.bind_route(
            policy=_policy(allowed_sources=frozenset({"public"})),
            operation_key="op-1",
            required_modes=frozenset({"static"}),
        )

    route = await pool.bind_route(
        policy=_policy(
            allowed_sources=frozenset({"public"}),
            allow_untrusted_public=True,
        ),
        operation_key="op-2",
        required_modes=frozenset({"static"}),
    )
    assert route.endpoint == public
    await route.release()


@pytest.mark.asyncio
async def test_bind_route_uses_caller_source_priority_and_direct_fallback() -> None:
    nord = ProxyEndpoint(id="nord-a", url="socks5h://nord-a:1080", source="nord")
    tor = ProxyEndpoint(id="tor-a", url="socks5h://tor-a:1080", source="tor")
    pool = ProxyPool([nord, tor])

    route = await pool.bind_route(
        policy=_policy(
            allowed_sources=frozenset({"nord", "tor"}),
            source_priorities={"nord": 10, "tor": 30},
        ),
        operation_key="op-1",
        required_modes=frozenset({"static"}),
    )
    assert route.endpoint == nord
    await route.release()

    direct = await pool.bind_route(
        policy=_policy(allowed_sources=frozenset(), allow_direct=True),
        operation_key="op-direct",
        required_modes=frozenset({"static"}),
    )
    assert direct.endpoint is None
    await direct.release()


@pytest.mark.asyncio
async def test_can_bind_matches_policy_without_mutating_bound_operations() -> None:
    endpoint = ProxyEndpoint(id="nord-a", url="socks5h://nord-a:1080", source="nord")
    pool = ProxyPool([endpoint])
    policy = _policy(allowed_sources=frozenset({"nord"}))

    assert pool.can_bind(policy, frozenset({"static", "browser"})) is True
    assert pool._states[endpoint.id].bound_operations == 0


@pytest.mark.asyncio
async def test_can_bind_reports_structural_capability_while_route_capacity_is_busy() -> None:
    endpoint = ProxyEndpoint(
        id="nord-readiness",
        url="socks5h://nord-readiness:1080",
        source="nord",
        max_concurrency=1,
        rps=100,
    )
    pool = ProxyPool([endpoint], source_max_concurrency={"nord": 1})
    policy = _policy(allowed_sources=frozenset({"nord"}))

    route = await pool.bind_route(
        policy=policy,
        operation_key="busy",
        required_modes=frozenset({"static", "browser"}),
    )

    assert pool.can_bind(policy, frozenset({"static", "browser"})) is True

    await route.release()


@pytest.mark.asyncio
async def test_can_bind_reports_structural_capability_while_source_capacity_is_reserved() -> None:
    endpoint = ProxyEndpoint(
        id="nord-readiness-reserved",
        url="socks5h://nord-readiness-reserved:1080",
        source="nord",
        max_concurrency=1,
        rps=100,
    )
    pool = ProxyPool([endpoint], source_max_concurrency={"nord": 1})
    policy = _policy(allowed_sources=frozenset({"nord"}))
    reservation = await pool.reserve_source_capacity("nord", 1)

    assert pool.can_bind(policy, frozenset({"static", "browser"})) is True

    await reservation.release()


@pytest.mark.asyncio
async def test_bound_route_count_is_independent_from_request_capacity() -> None:
    endpoint = ProxyEndpoint(
        id="nord-a",
        url="socks5h://nord-a:1080",
        source="nord",
        max_concurrency=1,
        rps=100,
    )
    pool = ProxyPool([endpoint])
    policy = _policy(allowed_sources=frozenset({"nord"}))

    route = await pool.bind_route(
        policy=policy,
        operation_key="op-1",
        required_modes=frozenset({"static", "browser"}),
    )
    assert pool._states[endpoint.id].bound_operations == 1
    assert pool._states[endpoint.id].in_flight == 0

    first = await pool.lease_request(route, requirement=route.requirement)
    waiter = asyncio.create_task(pool.lease_request(route, requirement=route.requirement))
    await asyncio.sleep(0)
    assert not waiter.done()

    await first.release()
    second = await asyncio.wait_for(waiter, timeout=1)
    await second.release()
    await route.release()
    await route.release()
    assert pool._states[endpoint.id].bound_operations == 0


@pytest.mark.asyncio
async def test_requests_sharing_observed_exit_are_spaced_by_exit_limiter() -> None:
    first = ProxyEndpoint(
        id="warp-spacing-a",
        url="socks5h://127.0.0.1:19100",
        source="warp",
        observed_exit_ip="8.8.8.8",
        max_concurrency=1,
        rps=100,
    )
    second = ProxyEndpoint(
        id="warp-spacing-b",
        url="socks5h://127.0.0.1:19101",
        source="warp",
        observed_exit_ip="8.8.8.8",
        max_concurrency=1,
        rps=100,
    )
    pool = ProxyPool([first, second], exit_min_interval_seconds=0.05, rng=random.Random(0))
    policy = _policy(allowed_sources=frozenset({"warp"}))
    route_a = await pool.bind_route(policy=policy, operation_key="spacing-a", required_modes=frozenset({"static"}))
    route_b = await pool.bind_route(policy=policy, operation_key="spacing-b", required_modes=frozenset({"static"}))

    first_lease = await pool.lease_request(route_a, requirement=route_a.requirement)
    started = asyncio.get_running_loop().time()
    second_task = asyncio.create_task(pool.lease_request(route_b, requirement=route_b.requirement))
    await asyncio.sleep(0.01)
    assert not second_task.done()
    second_lease = await asyncio.wait_for(second_task, timeout=0.2)
    elapsed = asyncio.get_running_loop().time() - started

    assert elapsed >= 0.035
    await first_lease.release()
    await second_lease.release()
    await route_a.release()
    await route_b.release()


@pytest.mark.asyncio
async def test_distinct_observed_exits_do_not_share_spacing_limiter() -> None:
    first = ProxyEndpoint(
        id="nord-spacing-a",
        url="socks5h://nord-a:1080",
        source="nord",
        observed_exit_ip="8.8.8.8",
        max_concurrency=1,
        rps=100,
    )
    second = ProxyEndpoint(
        id="nord-spacing-b",
        url="socks5h://nord-b:1080",
        source="nord",
        observed_exit_ip="9.9.9.9",
        max_concurrency=1,
        rps=100,
    )
    pool = ProxyPool([first, second], exit_min_interval_seconds=0.2, rng=random.Random(0))
    policy = _policy(allowed_sources=frozenset({"nord"}))
    route_a = await pool.bind_route(policy=policy, operation_key="distinct-a", required_modes=frozenset({"static"}))
    route_b = await pool.bind_route(policy=policy, operation_key="distinct-b", required_modes=frozenset({"static"}))

    started = asyncio.get_running_loop().time()
    lease_a, lease_b = await asyncio.gather(
        pool.lease_request(route_a, requirement=route_a.requirement),
        pool.lease_request(route_b, requirement=route_b.requirement),
    )
    elapsed = asyncio.get_running_loop().time() - started

    assert elapsed < 0.1
    await lease_a.release()
    await lease_b.release()
    await route_a.release()
    await route_b.release()


@pytest.mark.asyncio
async def test_reputation_failure_uses_long_default_quarantine_and_recovers_after_expiry() -> None:
    now = 100.0

    def clock() -> float:
        return now

    endpoint = ProxyEndpoint(
        id="nord-reputation-a",
        url="socks5h://nord-a:1080",
        source="nord",
        observed_exit_ip="8.8.8.8",
    )
    pool = ProxyPool(
        [endpoint],
        cooldown_seconds=60,
        reputation_cooldown_seconds=86400,
        clock=clock,
    )
    policy = _policy(allowed_sources=frozenset({"nord"}))
    route = await pool.bind_route(policy=policy, operation_key="reputation", required_modes=frozenset({"static"}))
    lease = await pool.lease_request(route, requirement=route.requirement)
    await lease.mark_reputation_failure()
    await lease.release()
    await route.release()

    assert pool._states[endpoint.id].cooldown_until == 86500.0
    with pytest.raises(ProxyUnavailableError):
        await pool.bind_route(policy=policy, operation_key="too-soon", required_modes=frozenset({"static"}))

    now = 86500.1
    recovered = await pool.bind_route(policy=policy, operation_key="recovered", required_modes=frozenset({"static"}))
    await recovered.release()


@pytest.mark.asyncio
async def test_explicit_retry_after_overrides_default_reputation_quarantine() -> None:
    now = 100.0

    def clock() -> float:
        return now

    endpoint = ProxyEndpoint(
        id="nord-retry-after",
        url="socks5h://nord-a:1080",
        source="nord",
        observed_exit_ip="8.8.8.8",
    )
    pool = ProxyPool([endpoint], reputation_cooldown_seconds=86400, clock=clock)
    route = await pool.bind_route(
        policy=_policy(allowed_sources=frozenset({"nord"})),
        operation_key="retry-after",
        required_modes=frozenset({"static"}),
    )
    lease = await pool.lease_request(route, requirement=route.requirement)
    await lease.mark_reputation_failure(cooldown_seconds=3600)
    await lease.release()
    await route.release()

    assert pool._states[endpoint.id].cooldown_until == 3700.0


@pytest.mark.asyncio
async def test_exit_quarantine_survives_route_replacement_with_same_observed_ip() -> None:
    now = 100.0

    def clock() -> float:
        return now

    first = ProxyEndpoint(
        id="nord-old",
        url="socks5h://127.0.0.1:19110",
        source="nord",
        observed_exit_ip="8.8.8.8",
        max_concurrency=1,
    )
    pool = ProxyPool([first], reputation_cooldown_seconds=86400, clock=clock)
    policy = _policy(allowed_sources=frozenset({"nord"}))
    route = await pool.bind_route(policy=policy, operation_key="old", required_modes=frozenset({"browser"}))
    lease = await pool.lease_request(route, requirement=route.requirement)
    await lease.mark_reputation_failure()
    await lease.release()
    await route.release()

    replacement = ProxyEndpoint(
        id="nord-new",
        url="socks5h://127.0.0.1:19111",
        source="nord",
        observed_exit_ip="8.8.8.8",
        max_concurrency=1,
    )
    await pool.reconcile_source("nord", [replacement])

    with pytest.raises(ProxyUnavailableError):
        await pool.bind_route(policy=policy, operation_key="replacement", required_modes=frozenset({"browser"}))

    now = 86500.1
    recovered = await pool.bind_route(policy=policy, operation_key="recovered", required_modes=frozenset({"browser"}))
    await recovered.release()


@pytest.mark.asyncio
async def test_route_retires_after_success_budget_and_emits_only_after_drain() -> None:
    endpoint = ProxyEndpoint(
        id="nord-rotating",
        url="socks5h://127.0.0.1:19112",
        source="nord",
        observed_exit_ip="9.9.9.9",
        max_concurrency=1,
        retire_after_successes=2,
        replaceable=True,
    )
    pool = ProxyPool([endpoint])
    policy = _policy(allowed_sources=frozenset({"nord"}))

    first = await pool.bind_route(policy=policy, operation_key="first", required_modes=frozenset({"browser"}))
    first_lease = await pool.lease_request(first, requirement=first.requirement)
    await first_lease.mark_success()
    await first_lease.release()
    await first.release()

    second = await pool.bind_route(policy=policy, operation_key="second", required_modes=frozenset({"browser"}))
    second_lease = await pool.lease_request(second, requirement=second.requirement)
    await second_lease.mark_success()

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(pool.next_retired_route(), timeout=0.01)
    with pytest.raises(ProxyUnavailableError):
        await pool.bind_route(policy=policy, operation_key="third", required_modes=frozenset({"browser"}))

    await second_lease.release()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(pool.next_retired_route(), timeout=0.01)
    await second.release()

    retired = await asyncio.wait_for(pool.next_retired_route(), timeout=0.2)
    assert retired.source == "nord"
    assert retired.route_id == "nord-rotating"
    assert retired.reason == "success_budget"


@pytest.mark.asyncio
async def test_reputation_failure_retires_rotating_route_after_drain() -> None:
    endpoint = ProxyEndpoint(
        id="nord-challenge-rotate",
        url="socks5h://127.0.0.1:19113",
        source="nord",
        observed_exit_ip="7.7.7.7",
        max_concurrency=1,
        retire_after_successes=4,
        replaceable=True,
    )
    pool = ProxyPool([endpoint], reputation_cooldown_seconds=86400)
    policy = _policy(allowed_sources=frozenset({"nord"}))
    route = await pool.bind_route(policy=policy, operation_key="challenged", required_modes=frozenset({"browser"}))
    lease = await pool.lease_request(route, requirement=route.requirement)
    await lease.mark_reputation_failure()
    await lease.release()
    await route.release()

    retired = await asyncio.wait_for(pool.next_retired_route(), timeout=0.2)
    assert retired.route_id == endpoint.id
    assert retired.reason == "reputation_failure"


@pytest.mark.asyncio
async def test_capability_transport_failure_revokes_semantic_capability_immediately() -> None:
    endpoint = ProxyEndpoint(
        id="flaky-detail",
        url="http://flaky.example:8080",
        observed_exit_ip="198.51.100.90",
        rps=100,
    )
    pool = ProxyPool([endpoint], failure_threshold=3)
    await pool.qualify(endpoint.id, ELUTA_FULL_DETAIL, ttl_seconds=900, latency_ms=100)
    requirement = RouteRequirement(
        consumer_id="eluta-detail",
        capability=ELUTA_FULL_DETAIL,
        max_in_flight_per_exit=1,
        apply_exit_spacing=False,
    )
    route = await pool.bind_capability_route(requirement=requirement, operation_key="detail")
    lease = await pool.lease_request(route, requirement=requirement)

    await lease.mark_capability_transport_failure(
        ELUTA_FULL_DETAIL,
        cooldown_seconds=60,
    )
    await lease.release()
    await route.release()

    assert pool.metrics()["route_transport_failure_events_total"] == 1
    assert pool._states[endpoint.id].consecutive_failures == 1
    assert not pool.has_capability(endpoint.id, ELUTA_FULL_DETAIL)
    assert pool.capability_is_in_cooldown(endpoint.id, ELUTA_FULL_DETAIL)


@pytest.mark.asyncio
async def test_reputation_failure_is_distinct_from_transport_failure() -> None:
    endpoint = ProxyEndpoint(id="nord-a", url="socks5h://nord-a:1080", source="nord")
    pool = ProxyPool([endpoint], failure_threshold=1)
    route = await pool.bind_route(
        policy=_policy(allowed_sources=frozenset({"nord"})),
        operation_key="op-1",
        required_modes=frozenset({"static"}),
    )
    lease = await pool.lease_request(route, requirement=route.requirement)

    await lease.mark_reputation_failure(cooldown_seconds=30)
    await lease.release()
    await route.release()

    state = pool._states[endpoint.id]
    assert state.consecutive_failures == 0
    assert state.reputation_failures == 1
    assert "socks5h://" not in repr(pool.metrics())


@pytest.mark.asyncio
async def test_reputation_failure_quarantines_every_route_on_same_observed_exit() -> None:
    first = ProxyEndpoint(
        id="warp-a",
        url="socks5h://127.0.0.1:19100",
        source="warp",
        observed_exit_ip="8.8.8.8",
    )
    second = ProxyEndpoint(
        id="warp-b",
        url="socks5h://127.0.0.1:19101",
        source="warp",
        observed_exit_ip="8.8.8.8",
    )
    third = ProxyEndpoint(
        id="nord-a",
        url="socks5h://nord.example:1080",
        source="nord",
        observed_exit_ip="9.9.9.9",
    )
    pool = ProxyPool([first, second, third], rng=random.Random(0))
    policy = _policy(
        allowed_sources=frozenset({"warp", "nord"}),
        source_priorities={"warp": 10, "nord": 20},
    )
    route = await pool.bind_route(
        policy=policy,
        operation_key="op",
        required_modes=frozenset({"static"}),
    )
    lease = await pool.lease_request(route, requirement=route.requirement)

    await lease.mark_reputation_failure(cooldown_seconds=30)
    await lease.release()
    await route.release()

    assert pool._states["warp-a"].cooldown_until is not None
    assert pool._states["warp-b"].cooldown_until is not None
    fallback = await pool.bind_route(
        policy=policy,
        operation_key="fallback",
        required_modes=frozenset({"static"}),
    )
    assert fallback.endpoint == third
    await fallback.release()


@pytest.mark.asyncio
async def test_bind_route_distributes_bound_operations_across_available_routes() -> None:
    first = ProxyEndpoint(
        id="nord-a",
        url="socks5h://nord-a:1080",
        source="nord",
        max_concurrency=2,
    )
    second = ProxyEndpoint(
        id="nord-b",
        url="socks5h://nord-b:1080",
        source="nord",
        max_concurrency=2,
    )
    pool = ProxyPool([first, second], rng=random.Random(0))
    policy = _policy(allowed_sources=frozenset({"nord"}))

    route_a = await pool.bind_route(
        policy=policy,
        operation_key="op-a",
        required_modes=frozenset({"static"}),
    )
    route_b = await pool.bind_route(
        policy=policy,
        operation_key="op-b",
        required_modes=frozenset({"static"}),
    )

    assert {route_a.endpoint.id, route_b.endpoint.id} == {"nord-a", "nord-b"}  # type: ignore[union-attr]
    await route_a.release()
    await route_b.release()


@pytest.mark.asyncio
async def test_bind_route_waits_for_hard_route_capacity_instead_of_overcommitting() -> None:
    endpoint = ProxyEndpoint(
        id="nord-hard-cap",
        url="socks5h://nord-hard-cap:1080",
        source="nord",
        max_concurrency=1,
        rps=100,
    )
    pool = ProxyPool([endpoint])
    policy = _policy(allowed_sources=frozenset({"nord"}))

    first = await pool.bind_route(
        policy=policy,
        operation_key="first",
        required_modes=frozenset({"static"}),
    )
    waiter = asyncio.create_task(
        pool.bind_route(
            policy=policy,
            operation_key="second",
            required_modes=frozenset({"static"}),
            wait_for_capacity=True,
        )
    )
    await asyncio.sleep(0.01)
    assert not waiter.done()

    await first.release()
    second = await asyncio.wait_for(waiter, timeout=0.2)
    assert second.endpoint == endpoint
    await second.release()


@pytest.mark.asyncio
async def test_bind_route_waiter_prefers_released_nord_slot_over_single_warp_exit() -> None:
    nord = ProxyEndpoint(
        id="nord-wait",
        url="socks5h://nord-wait:1080",
        source="nord",
        max_concurrency=1,
        rps=100,
    )
    warp = ProxyEndpoint(
        id="warp-wait",
        url="socks5h://warp-wait:1080",
        source="warp",
        max_concurrency=1,
        rps=100,
    )
    pool = ProxyPool([nord, warp], source_max_concurrency={"nord": 1}, rng=random.Random(0))
    policy = _policy(
        allowed_sources=frozenset({"nord", "warp"}),
        source_priorities={"nord": 10, "warp": 20},
    )

    first = await pool.bind_route(policy=policy, operation_key="nord-first", required_modes=frozenset({"static"}))
    overflow = await pool.bind_route(policy=policy, operation_key="warp-overflow", required_modes=frozenset({"static"}))
    assert first.endpoint == nord
    assert overflow.endpoint == warp

    waiter = asyncio.create_task(
        pool.bind_route(
            policy=policy,
            operation_key="waiter",
            required_modes=frozenset({"static"}),
            wait_for_capacity=True,
        )
    )
    await asyncio.sleep(0.01)
    assert not waiter.done()

    await first.release()
    selected = await asyncio.wait_for(waiter, timeout=0.2)
    assert selected.endpoint == nord

    await overflow.release()
    await selected.release()


@pytest.mark.asyncio
async def test_bind_route_falls_through_when_preferred_tier_is_saturated() -> None:
    nord = ProxyEndpoint(
        id="nord-a",
        url="socks5h://nord-a:1080",
        source="nord",
        max_concurrency=1,
    )
    tor = ProxyEndpoint(
        id="tor-a",
        url="socks5h://tor-a:1080",
        source="tor",
        max_concurrency=1,
    )
    pool = ProxyPool([nord, tor], rng=random.Random(0))
    policy = _policy(
        allowed_sources=frozenset({"nord", "tor"}),
        source_priorities={"nord": 10, "tor": 30},
    )

    preferred = await pool.bind_route(
        policy=policy,
        operation_key="preferred",
        required_modes=frozenset({"static"}),
    )
    fallback = await pool.bind_route(
        policy=policy,
        operation_key="fallback",
        required_modes=frozenset({"static"}),
    )

    assert preferred.endpoint == nord
    assert fallback.endpoint == tor
    await preferred.release()
    await fallback.release()


@pytest.mark.asyncio
async def test_active_request_does_not_double_count_its_bound_operation_capacity() -> None:
    warp = ProxyEndpoint(
        id="warp-a",
        url="socks5h://warp-a:1080",
        source="warp",
        max_concurrency=2,
    )
    nord = ProxyEndpoint(
        id="nord-a",
        url="socks5h://nord-a:1080",
        source="nord",
        max_concurrency=2,
    )
    pool = ProxyPool([warp, nord], rng=random.Random(0))
    policy = _policy(
        allowed_sources=frozenset({"warp", "nord"}),
        source_priorities={"warp": 10, "nord": 20},
    )

    first = await pool.bind_route(
        policy=policy,
        operation_key="first",
        required_modes=frozenset({"static"}),
    )
    request = await pool.lease_request(first, requirement=first.requirement)
    second = await pool.bind_route(
        policy=policy,
        operation_key="second",
        required_modes=frozenset({"static"}),
    )

    assert first.endpoint == warp
    assert second.endpoint == warp
    await request.release()
    await first.release()
    await second.release()


@pytest.mark.asyncio
async def test_reconcile_preserves_state_for_unchanged_route_ids() -> None:
    endpoint = ProxyEndpoint(
        id="manual-a",
        url="http://203.0.113.10:8080",
        source="manual",
        observed_exit_ip="203.0.113.20",
    )
    pool = ProxyPool([endpoint])
    state_before = pool._states[endpoint.id]
    state_before.ewma_latency_ms = 42.0

    updated = ProxyEndpoint(
        id="manual-a",
        url="http://203.0.113.10:8080",
        source="manual",
        observed_exit_ip="203.0.113.21",
    )
    await pool.reconcile_source("manual", [updated])

    assert pool._states[endpoint.id] is state_before
    assert pool._states[endpoint.id].endpoint == updated
    assert pool._states[endpoint.id].ewma_latency_ms == 42.0


@pytest.mark.asyncio
async def test_reconcile_retires_removed_route_but_bound_operation_can_drain() -> None:
    endpoint = ProxyEndpoint(
        id="manual-a",
        url="http://203.0.113.10:8080",
        source="manual",
    )
    pool = ProxyPool([endpoint])
    policy = _policy(allowed_sources=frozenset({"manual"}))
    route = await pool.bind_route(
        policy=policy,
        operation_key="detail-a",
        required_modes=frozenset({"static"}),
    )

    await pool.reconcile_source("manual", [])
    assert pool._states[endpoint.id].retired is True
    with pytest.raises(ProxyUnavailableError):
        await pool.bind_route(
            policy=policy,
            operation_key="detail-b",
            required_modes=frozenset({"static"}),
        )

    lease = await pool.lease_request(route, requirement=route.requirement)
    await lease.release()
    assert endpoint.id in pool._states
    await route.release()
    assert endpoint.id not in pool._states


@pytest.mark.asyncio
async def test_retired_state_is_removed_only_after_binding_and_requests_drain() -> None:
    endpoint = ProxyEndpoint(
        id="manual-a",
        url="http://203.0.113.10:8080",
        source="manual",
    )
    pool = ProxyPool([endpoint])
    route = await pool.bind_route(
        policy=_policy(allowed_sources=frozenset({"manual"})),
        operation_key="op",
        required_modes=frozenset({"static"}),
    )
    lease = await pool.lease_request(route, requirement=route.requirement)

    await pool.reconcile_source("manual", [])
    await route.release()
    assert endpoint.id in pool._states
    await lease.release()
    assert endpoint.id not in pool._states


@pytest.mark.asyncio
async def test_compatibility_lease_without_policy_is_direct_even_when_routes_exist() -> None:
    pool = ProxyPool([_endpoint("p1")])

    lease = await pool.lease(
        consumer_id="workbc",
        session_key="search",
        mode="static",
        policy=None,
    )

    assert lease.endpoint is None
    await lease.release()


def test_proxy_endpoint_has_no_embedded_priority_policy() -> None:
    assert "priority" not in ProxyEndpoint.__dataclass_fields__


@pytest.mark.asyncio
async def test_proxy_credentials_never_appear_in_repr_metrics_or_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "super-secret-proxy-pass"
    endpoint = ProxyEndpoint(
        id="manual-secret-test",
        url=f"socks5h://user:{secret}@proxy.example:1080",
        source="manual",
    )
    pool = ProxyPool([endpoint], failure_threshold=1)
    policy = _policy(allowed_sources=frozenset({"manual"}))
    route = await pool.bind_route(
        policy=policy,
        operation_key="secret-audit",
        required_modes=frozenset({"static"}),
    )
    lease = await pool.lease_request(route, requirement=route.requirement)
    await lease.mark_failure()
    await lease.release()
    await route.release()

    with pytest.raises(ProxyUnavailableError) as exc_info:
        await pool.bind_route(
            policy=policy,
            operation_key="secret-audit-2",
            required_modes=frozenset({"static"}),
        )

    surfaces = (
        repr(endpoint),
        repr(route),
        repr(pool.metrics()),
        str(exc_info.value),
        caplog.text,
    )
    assert all(secret not in surface for surface in surfaces)


@pytest.mark.asyncio
async def test_healthy_retirement_cools_observed_exit_before_reuse() -> None:
    now = 100.0

    def clock() -> float:
        return now

    endpoint = ProxyEndpoint(
        id="nord-healthy-a",
        url="socks5h://127.0.0.1:19300",
        source="nord",
        observed_exit_ip="203.0.113.44",
        max_concurrency=1,
        retire_after_successes=1,
    )
    pool = ProxyPool(
        [endpoint],
        healthy_retirement_cooldown_seconds=300.0,
        clock=clock,
    )
    policy = _policy(allowed_sources=frozenset({"nord"}))

    route = await pool.bind_route(
        policy=policy,
        operation_key="healthy-retire",
        required_modes=frozenset({"browser"}),
    )
    lease = await pool.lease_request(route, requirement=route.requirement)
    await lease.mark_success()
    await lease.release()
    await route.release()
    await asyncio.wait_for(pool.next_retired_route(), timeout=0.2)

    replacement = ProxyEndpoint(
        id="nord-healthy-b",
        url="socks5h://127.0.0.1:19301",
        source="nord",
        observed_exit_ip="203.0.113.44",
        max_concurrency=1,
        retire_after_successes=1,
    )
    await pool.reconcile_source("nord", [replacement])

    with pytest.raises(ProxyUnavailableError):
        await pool.bind_route(
            policy=policy,
            operation_key="too-soon",
            required_modes=frozenset({"browser"}),
        )

    now = 400.1
    reused = await pool.bind_route(
        policy=policy,
        operation_key="after-cooldown",
        required_modes=frozenset({"browser"}),
    )
    assert reused.endpoint is not None
    assert reused.endpoint.id == replacement.id
    await reused.release()


@pytest.mark.asyncio
async def test_wait_for_capacity_does_not_spill_to_lower_priority_while_primary_is_only_busy() -> None:
    nord = ProxyEndpoint(
        id="nord-primary-busy",
        url="socks5h://nord-primary-busy:1080",
        source="nord",
        max_concurrency=1,
        rps=100,
    )
    fallback = ProxyEndpoint(
        id="nord-socks-free",
        url="socks5h://nord-socks-free:1080",
        source="nord_socks",
        max_concurrency=1,
        rps=100,
    )
    pool = ProxyPool(
        [nord, fallback],
        source_max_concurrency={"nord": 1, "nord_socks": 1},
        rng=random.Random(0),
    )
    policy = _policy(
        allowed_sources=frozenset({"nord", "nord_socks"}),
        source_priorities={"nord": 10, "nord_socks": 15},
    )

    first = await pool.bind_route(
        policy=policy,
        operation_key="primary",
        required_modes=frozenset({"browser"}),
    )
    assert first.endpoint == nord

    waiter = asyncio.create_task(
        pool.bind_route(
            policy=policy,
            operation_key="wait-primary",
            required_modes=frozenset({"browser"}),
            wait_for_capacity=True,
        )
    )
    await asyncio.sleep(0.01)
    assert not waiter.done()

    await first.release()
    selected = await asyncio.wait_for(waiter, timeout=0.2)
    assert selected.endpoint == nord
    await selected.release()


@pytest.mark.asyncio
async def test_wait_for_capacity_waits_through_rotating_source_replacement_gap() -> None:
    endpoint = ProxyEndpoint(
        id="nord-rotating-a",
        url="socks5h://nord-rotating-a:1080",
        source="nord",
        max_concurrency=1,
        retire_after_successes=1,
        replaceable=True,
    )
    pool = ProxyPool([endpoint], source_max_concurrency={"nord": 1})
    policy = _policy(
        allowed_sources=frozenset({"nord"}),
        source_priorities={"nord": 10},
    )

    first = await pool.bind_route(
        policy=policy,
        operation_key="retire",
        required_modes=frozenset({"browser"}),
        wait_for_capacity=True,
    )
    lease = await pool.lease_request(first, requirement=first.requirement)
    await lease.mark_success()
    await lease.release()
    await first.release()
    retired = await asyncio.wait_for(pool.next_retired_route(), timeout=0.2)
    assert retired.route_id == endpoint.id

    waiter = asyncio.create_task(
        pool.bind_route(
            policy=policy,
            operation_key="replacement-gap",
            required_modes=frozenset({"browser"}),
            wait_for_capacity=True,
        )
    )
    await asyncio.sleep(0.01)
    assert not waiter.done()

    replacement = ProxyEndpoint(
        id="nord-rotating-b",
        url="socks5h://nord-rotating-b:1080",
        source="nord",
        max_concurrency=1,
        retire_after_successes=1,
        replaceable=True,
    )
    await pool.reconcile_source("nord", [replacement])

    rebound = await asyncio.wait_for(waiter, timeout=0.2)
    assert rebound.endpoint == replacement
    await rebound.release()


@pytest.mark.asyncio
async def test_healthy_rotation_never_retires_below_source_serving_floor() -> None:
    first_endpoint = ProxyEndpoint(
        id="nord-floor-a",
        url="socks5h://nord-floor-a:1080",
        source="nord",
        observed_exit_ip="203.0.113.61",
        max_concurrency=1,
        retire_after_successes=1,
    )
    second_endpoint = ProxyEndpoint(
        id="nord-floor-b",
        url="socks5h://nord-floor-b:1080",
        source="nord",
        observed_exit_ip="203.0.113.62",
        max_concurrency=1,
        retire_after_successes=1,
    )
    pool = ProxyPool(
        [first_endpoint, second_endpoint],
        source_healthy_retirement_floor={"nord": 1},
    )
    policy = _policy(allowed_sources=frozenset({"nord"}), source_priorities={"nord": 10})

    first = await pool.bind_route(
        policy=policy,
        operation_key="first",
        required_modes=frozenset({"browser"}),
    )
    first_lease = await pool.lease_request(first, requirement=first.requirement)
    await first_lease.mark_success()
    await first_lease.release()
    await first.release()
    retired = await asyncio.wait_for(pool.next_retired_route(), timeout=0.2)
    assert retired.route_id == first_endpoint.id

    second = await pool.bind_route(
        policy=policy,
        operation_key="second",
        required_modes=frozenset({"browser"}),
    )
    second_lease = await pool.lease_request(second, requirement=second.requirement)
    await second_lease.mark_success()
    await second_lease.release()
    await second.release()

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(pool.next_retired_route(), timeout=0.02)
    assert pool._states[second_endpoint.id].retired is False
    assert pool._states[second_endpoint.id].successful_requests == 1

    replacement = ProxyEndpoint(
        id="nord-floor-c",
        url="socks5h://nord-floor-c:1080",
        source="nord",
        observed_exit_ip="203.0.113.63",
        max_concurrency=1,
        retire_after_successes=1,
    )
    await pool.reconcile_source("nord", [second_endpoint, replacement])

    second_again = await pool.bind_route(
        policy=policy,
        operation_key="second-again",
        required_modes=frozenset({"browser"}),
    )
    assert second_again.endpoint == second_endpoint
    second_again_lease = await pool.lease_request(second_again, requirement=second_again.requirement)
    await second_again_lease.mark_success()
    await second_again_lease.release()
    await second_again.release()
    next_retired = await asyncio.wait_for(pool.next_retired_route(), timeout=0.2)
    assert next_retired.route_id == second_endpoint.id


def test_available_route_count_can_scope_to_primary_source() -> None:
    routes = (
        ProxyEndpoint(id="nord-a", url="socks5h://nord-a:1080", source="nord"),
        ProxyEndpoint(id="nord-b", url="socks5h://nord-b:1080", source="nord"),
        ProxyEndpoint(id="warp-a", url="socks5h://warp-a:1080", source="warp"),
    )
    pool = ProxyPool(routes)
    policy = _policy(
        allowed_sources=frozenset({"nord", "warp"}),
        source_priorities={"nord": 10, "warp": 30},
    )

    assert pool.available_route_count(policy, frozenset({"browser"})) == 3
    assert pool.available_route_count(policy, frozenset({"browser"}), source="nord") == 2


@pytest.mark.asyncio
async def test_reputation_failure_retires_replaceable_route_without_success_budget() -> None:
    endpoint = ProxyEndpoint(
        id="tor-managed-a",
        url="socks5h://127.0.0.1:19400",
        source="tor",
        observed_exit_ip="198.51.100.40",
        replaceable=True,
    )
    pool = ProxyPool([endpoint], reputation_cooldown_seconds=86400)
    route = await pool.bind_route(
        policy=_policy(allowed_sources=frozenset({"tor"})),
        operation_key="challenge",
        required_modes=frozenset({"browser"}),
    )
    lease = await pool.lease_request(route, requirement=route.requirement)

    await lease.mark_reputation_failure()
    await lease.release()
    await route.release()

    retired = await asyncio.wait_for(pool.next_retired_route(), timeout=0.2)
    assert retired.route_id == endpoint.id
    assert retired.reason == "reputation_failure"


@pytest.mark.asyncio
async def test_reputation_failure_does_not_retire_non_replaceable_route() -> None:
    endpoint = ProxyEndpoint(
        id="manual-static-a",
        url="socks5h://127.0.0.1:19401",
        source="manual",
        observed_exit_ip="198.51.100.41",
    )
    pool = ProxyPool([endpoint], reputation_cooldown_seconds=86400)
    route = await pool.bind_route(
        policy=_policy(allowed_sources=frozenset({"manual"})),
        operation_key="challenge",
        required_modes=frozenset({"browser"}),
    )
    lease = await pool.lease_request(route, requirement=route.requirement)

    await lease.mark_reputation_failure()
    await lease.release()
    await route.release()

    assert pool.drain_retired_routes() == ()


def test_available_exit_count_deduplicates_observed_exit_ips() -> None:
    routes = (
        ProxyEndpoint(id="nord-a", url="socks5h://nord-a:1080", source="nord", observed_exit_ip="203.0.113.1"),
        ProxyEndpoint(id="tor-a", url="socks5h://tor-a:1080", source="tor", observed_exit_ip="203.0.113.1"),
        ProxyEndpoint(id="tor-b", url="socks5h://tor-b:1080", source="tor", observed_exit_ip="203.0.113.2"),
        ProxyEndpoint(id="manual-a", url="socks5h://manual-a:1080", source="manual"),
    )
    pool = ProxyPool(routes)
    policy = _policy(allowed_sources=frozenset({"nord", "tor", "manual"}))

    assert pool.available_exit_count(policy, frozenset({"browser"})) == 3


@pytest.mark.asyncio
async def test_route_requires_non_expired_capability() -> None:
    from jobili.proxy import RouteCapability

    now = 100.0
    pool = ProxyPool(clock=lambda: now)
    route = ProxyEndpoint(
        id="public-cap-1",
        url="http://127.0.0.1:19001",
        source="public",
        observed_exit_ip="198.51.100.11",
        trust_class="untrusted_public",
        rps=100,
    )
    capability = RouteCapability(provider_id="eluta", name="browser", transport_mode="browser")

    await pool.reconcile_source("public", (route,))
    assert pool.available_capability_exit_count(capability) == 0
    await pool.qualify(route.id, capability, ttl_seconds=900, latency_ms=120)
    assert pool.available_capability_exit_count(capability) == 1

    now = 1000.0
    assert pool.available_capability_exit_count(capability) == 0


@pytest.mark.asyncio
async def test_capability_invalidation_is_scoped_by_exit() -> None:
    from jobili.proxy import RouteCapability

    pool = ProxyPool(clock=lambda: 100.0)
    route_a = ProxyEndpoint(
        id="public-cap-a",
        url="http://127.0.0.1:19002",
        source="public",
        observed_exit_ip="198.51.100.12",
        trust_class="untrusted_public",
        rps=100,
    )
    route_b = ProxyEndpoint(
        id="tor-cap-b",
        url="socks5h://127.0.0.1:19003",
        source="tor",
        observed_exit_ip="198.51.100.12",
        rps=100,
    )
    generic = RouteCapability(provider_id=None, name="static", transport_mode="static")
    eluta = RouteCapability(provider_id="eluta", name="browser", transport_mode="browser")
    jobbank = RouteCapability(provider_id="jobbank", name="browser", transport_mode="browser")

    await pool.reconcile_source("public", (route_a,))
    await pool.reconcile_source("tor", (route_b,))
    for route in (route_a, route_b):
        await pool.qualify(route.id, generic, ttl_seconds=900, latency_ms=30)
        await pool.qualify(route.id, eluta, ttl_seconds=900, latency_ms=50)
        await pool.qualify(route.id, jobbank, ttl_seconds=900, latency_ms=60)

    await pool.invalidate_capability(route_a.id, eluta, cooldown_seconds=300, by_exit_ip=True)

    assert pool.available_capability_exit_count(eluta) == 0
    assert pool.available_capability_exit_count(jobbank) == 1
    assert pool.available_capability_exit_count(generic) == 1


@pytest.mark.asyncio
async def test_egress_router_prefers_public_then_falls_back_on_capacity() -> None:
    from jobili.proxy import EgressRouter, RouteCapability, RouteRequirement

    public = ProxyEndpoint(
        id="public-router-1",
        url="http://127.0.0.1:19101",
        source="public",
        observed_exit_ip="198.51.100.21",
        trust_class="untrusted_public",
        max_concurrency=1,
        rps=100,
    )
    nord = ProxyEndpoint(
        id="nord-router-1",
        url="socks5h://127.0.0.1:19102",
        source="nord",
        observed_exit_ip="198.51.100.22",
        max_concurrency=1,
        rps=100,
    )
    pool = ProxyPool((public, nord), rng=random.Random(0))
    capability = RouteCapability(provider_id=None, name="static", transport_mode="static")
    for endpoint in (public, nord):
        await pool.qualify(endpoint.id, capability, ttl_seconds=900, latency_ms=20)
    router = EgressRouter(pool)
    requirement = RouteRequirement(
        consumer_id="control-plane",
        capability=capability,
        preferred_sources=("public",),
    )

    first = await router.bind(requirement, "first")
    second = await router.bind(requirement, "second")
    assert first.endpoint is not None and first.endpoint.source == "public"
    assert second.endpoint is not None and second.endpoint.source == "nord"
    await first.release()
    await second.release()


@pytest.mark.asyncio
async def test_egress_router_sensitive_capability_is_source_agnostic() -> None:
    from jobili.proxy import EgressRouter, RouteCapability, RouteRequirement

    endpoints = (
        ProxyEndpoint(
            id="public-eluta-1",
            url="http://127.0.0.1:19201",
            source="public",
            observed_exit_ip="198.51.100.31",
            trust_class="untrusted_public",
            rps=100,
        ),
        ProxyEndpoint(
            id="tor-eluta-1",
            url="socks5h://127.0.0.1:19202",
            source="tor",
            observed_exit_ip="198.51.100.32",
            rps=100,
        ),
        ProxyEndpoint(
            id="nord-eluta-1",
            url="socks5h://127.0.0.1:19203",
            source="nord",
            observed_exit_ip="198.51.100.33",
            rps=100,
        ),
    )
    pool = ProxyPool(endpoints, rng=random.Random(0))
    capability = RouteCapability(provider_id="eluta", name="browser", transport_mode="browser")
    for endpoint in endpoints:
        await pool.qualify(endpoint.id, capability, ttl_seconds=900, latency_ms=30)
    router = EgressRouter(pool)
    requirement = RouteRequirement(consumer_id="eluta-detail", capability=capability)

    selected_sources: set[str] = set()
    excluded_routes: set[str] = set()
    excluded_exits: set[str] = set()
    for index in range(3):
        route = await router.bind(
            requirement,
            f"detail-{index}",
            exclude_route_ids=frozenset(excluded_routes),
            exclude_exit_ips=frozenset(excluded_exits),
        )
        assert route.endpoint is not None
        selected_sources.add(route.endpoint.source)
        excluded_routes.add(route.endpoint.id)
        if route.endpoint.observed_exit_ip:
            excluded_exits.add(route.endpoint.observed_exit_ip)
        await route.release()

    assert selected_sources == {"public", "tor", "nord"}


@pytest.mark.asyncio
async def test_capability_metrics_report_proxy_only_selection_and_expiry() -> None:
    from jobili.egress.qualification import GENERIC_STATIC, WORKBC_STATIC
    from jobili.proxy import EgressRouter, RouteRequirement

    now = 100.0
    public = ProxyEndpoint(
        id="metrics-public",
        url="http://public.example:8080",
        source="public",
        observed_exit_ip="198.51.100.150",
        trust_class="untrusted_public",
        max_concurrency=1,
        rps=100,
    )
    nord = ProxyEndpoint(
        id="metrics-nord",
        url="socks5h://nord.example:1080",
        source="nord",
        observed_exit_ip="198.51.100.151",
        max_concurrency=1,
        rps=100,
    )
    pool = ProxyPool((public, nord), clock=lambda: now)
    for route in (public, nord):
        await pool.qualify(route.id, GENERIC_STATIC, ttl_seconds=900, latency_ms=10)
    await pool.qualify(public.id, WORKBC_STATIC, ttl_seconds=50, latency_ms=20)

    router = EgressRouter(pool)
    requirement = RouteRequirement(
        consumer_id="metrics-generic",
        capability=GENERIC_STATIC,
        preferred_sources=("public",),
    )
    first = await router.bind(requirement, "first")
    second = await router.bind(requirement, "second")
    assert first.endpoint.source == "public"
    assert second.endpoint.source == "nord"

    await pool.invalidate_capability(public.id, WORKBC_STATIC, cooldown_seconds=300, by_exit_ip=True)
    metrics = pool.metrics()
    assert metrics["qualified_routes_by_capability"] == {"generic/static": 2}
    assert metrics["qualified_exits_by_capability"] == {"generic/static": 2}
    assert metrics["qualification_success_total"] == 3
    assert metrics["qualification_failure_total"] == 1
    assert metrics["capability_reputation_cooldown_count"] == 1
    assert metrics["selected_source_counts_by_capability"] == {"generic/static": {"public": 1, "nord": 1}}
    assert metrics["generic_public_first_hit_count"] == 1
    assert metrics["generic_public_first_fallback_count"] == 1
    assert metrics["direct_route_count"] == 0

    await first.release()
    await second.release()
    now = 1001.0
    expired = pool.metrics()
    assert expired["qualification_expired_count"] == 2


def test_route_capability_separates_semantic_name_from_transport_mode() -> None:
    from jobili.proxy import RouteCapability

    capability = RouteCapability(
        provider_id="eluta",
        name="full-detail",
        transport_mode="browser",
    )
    browser = ProxyEndpoint(
        id="semantic-browser",
        url="socks5h://browser.example:1080",
        supports_browser=True,
        supports_static=False,
    )
    static = ProxyEndpoint(
        id="semantic-static",
        url="http://static.example:8080",
        supports_browser=False,
        supports_static=True,
    )

    assert capability.key == "eluta/full-detail"
    assert browser.supports(capability.transport_mode)
    assert not static.supports(capability.transport_mode)
    assert capability.transport_mode == "browser"


@pytest.mark.asyncio
async def test_requirement_derived_binding_rejects_busy_same_exit_without_exit_spacing() -> None:
    from jobili.proxy import EgressRouter, RouteCapability, RouteRequirement

    capability = RouteCapability("eluta", "full-detail", "browser")
    requirement = RouteRequirement(
        consumer_id="eluta-detail",
        capability=capability,
        apply_exit_spacing=False,
        max_in_flight_per_exit=1,
    )
    routes = (
        ProxyEndpoint(
            id="same-exit-a",
            url="socks5h://a.example:1080",
            source="tor",
            observed_exit_ip="198.51.100.90",
            max_concurrency=4,
            rps=100,
        ),
        ProxyEndpoint(
            id="same-exit-b",
            url="socks5h://b.example:1080",
            source="public",
            observed_exit_ip="198.51.100.90",
            max_concurrency=4,
            rps=100,
        ),
        ProxyEndpoint(
            id="other-exit",
            url="socks5h://c.example:1080",
            source="nord",
            observed_exit_ip="198.51.100.91",
            max_concurrency=4,
            rps=100,
        ),
    )
    pool = ProxyPool(routes, exit_min_interval_seconds=2.0, rng=random.Random(0))
    for endpoint in routes:
        await pool.qualify(endpoint.id, capability, ttl_seconds=900, latency_ms=20)
    router = EgressRouter(pool)

    first_route = await router.bind(requirement, "first", exclude_route_ids=frozenset({"other-exit"}))
    first = await pool.lease_request(first_route, requirement=requirement)

    with pytest.raises(ProxyUnavailableError):
        await router.bind(
            requirement,
            "same",
            exclude_route_ids=frozenset({first_route.endpoint.id, "other-exit"}),
            wait_for_capacity=False,
        )

    other_route = await router.bind(
        requirement,
        "other",
        exclude_route_ids=frozenset({"same-exit-a", "same-exit-b"}),
    )
    other = await asyncio.wait_for(pool.lease_request(other_route, requirement=requirement), timeout=0.2)

    await first.release()
    await other.release()
    await first_route.release()
    await other_route.release()


@pytest.mark.asyncio
async def test_requirement_capacity_is_applied_during_binding_per_physical_exit() -> None:
    from jobili.proxy import EgressRouter, RouteCapability, RouteRequirement

    capability = RouteCapability("eluta", "full-detail", "browser")
    requirement = RouteRequirement(
        consumer_id="eluta-detail",
        capability=capability,
        apply_exit_spacing=False,
        max_in_flight_per_exit=1,
    )
    routes = (
        ProxyEndpoint(
            id="exit-a-primary",
            url="socks5h://a-primary.example:1080",
            source="public",
            observed_exit_ip="198.51.100.201",
            max_concurrency=4,
            rps=100,
        ),
        ProxyEndpoint(
            id="exit-a-duplicate",
            url="socks5h://a-duplicate.example:1080",
            source="tor",
            observed_exit_ip="198.51.100.201",
            max_concurrency=4,
            rps=100,
        ),
        ProxyEndpoint(
            id="exit-b",
            url="socks5h://b.example:1080",
            source="nord",
            observed_exit_ip="198.51.100.202",
            max_concurrency=4,
            rps=100,
        ),
    )
    pool = ProxyPool(routes, rng=random.Random(0))
    for endpoint in routes:
        await pool.qualify(endpoint.id, capability, ttl_seconds=900, latency_ms=20)
    router = EgressRouter(pool)

    first = await router.bind(requirement, "first")
    second = await router.bind(requirement, "second")

    assert first.endpoint.observed_exit_ip != second.endpoint.observed_exit_ip

    third_task = asyncio.create_task(router.bind(requirement, "third"))
    await asyncio.sleep(0.02)
    assert not third_task.done()

    await first.release()
    third = await asyncio.wait_for(third_task, timeout=0.2)
    assert third.endpoint.observed_exit_ip == first.endpoint.observed_exit_ip

    await second.release()
    await third.release()


@pytest.mark.asyncio
async def test_static_requirement_preserves_full_detail_capable_routes() -> None:
    from jobili.proxy import EgressRouter, RouteCapability, RouteRequirement

    static_capability = RouteCapability("eluta", "static", "static")
    full_detail = RouteCapability("eluta", "full-detail", "browser")
    scarce = ProxyEndpoint(
        id="scarce-full-detail",
        url="socks5h://scarce.example:1080",
        source="nord",
        observed_exit_ip="198.51.100.101",
        max_concurrency=1,
        rps=100,
    )
    ordinary = ProxyEndpoint(
        id="ordinary-static",
        url="http://ordinary.example:8080",
        source="public",
        observed_exit_ip="198.51.100.102",
        supports_browser=False,
        max_concurrency=1,
        rps=100,
    )
    pool = ProxyPool((scarce, ordinary), rng=random.Random(0))
    for endpoint in (scarce, ordinary):
        await pool.qualify(endpoint.id, static_capability, ttl_seconds=900, latency_ms=20)
    await pool.qualify(scarce.id, full_detail, ttl_seconds=900, latency_ms=20)
    requirement = RouteRequirement(
        consumer_id="eluta-search",
        capability=static_capability,
        preserve_capabilities=(full_detail,),
    )
    router = EgressRouter(pool)

    first = await router.bind(requirement, "first")
    assert first.endpoint.id == ordinary.id

    second = await router.bind(requirement, "second")
    assert second.endpoint.id == scarce.id

    await first.release()
    await second.release()


@pytest.mark.asyncio
async def test_capability_binding_prefers_lower_capability_latency() -> None:
    from jobili.proxy import EgressRouter, RouteCapability, RouteRequirement

    capability = RouteCapability("eluta", "full-detail", "browser")
    slow = ProxyEndpoint(
        id="a-slow",
        url="socks5h://slow.example:1080",
        observed_exit_ip="198.51.100.111",
        rps=100,
    )
    fast = ProxyEndpoint(
        id="z-fast",
        url="socks5h://fast.example:1080",
        observed_exit_ip="198.51.100.112",
        rps=100,
    )
    pool = ProxyPool((slow, fast), rng=random.Random(0))
    await pool.qualify(slow.id, capability, ttl_seconds=900, latency_ms=900)
    await pool.qualify(fast.id, capability, ttl_seconds=900, latency_ms=40)
    router = EgressRouter(pool)
    requirement = RouteRequirement(
        consumer_id="eluta-detail",
        capability=capability,
        apply_exit_spacing=False,
        max_in_flight_per_exit=1,
    )

    bound = await router.bind(requirement, "detail")

    assert bound.endpoint.id == fast.id
    await bound.release()


@pytest.mark.asyncio
async def test_capability_estimated_capacity_uses_unique_exit_latency_and_rps_limits() -> None:
    from jobili.proxy import RouteCapability

    capability = RouteCapability("eluta", "full-detail", "browser")
    routes = (
        ProxyEndpoint(
            id="fast-a",
            url="socks5h://fast-a.example:1080",
            observed_exit_ip="198.51.100.240",
            rps=100,
        ),
        ProxyEndpoint(
            id="fast-a-duplicate",
            url="socks5h://fast-a-duplicate.example:1080",
            observed_exit_ip="198.51.100.240",
            rps=100,
        ),
        ProxyEndpoint(
            id="slow-b",
            url="socks5h://slow-b.example:1080",
            observed_exit_ip="198.51.100.241",
            rps=0.5,
        ),
        ProxyEndpoint(
            id="unknown-c",
            url="socks5h://unknown-c.example:1080",
            observed_exit_ip="198.51.100.242",
            rps=100,
        ),
    )
    pool = ProxyPool(routes)
    await pool.qualify(routes[0].id, capability, ttl_seconds=900, latency_ms=500)
    await pool.qualify(routes[1].id, capability, ttl_seconds=900, latency_ms=250)
    await pool.qualify(routes[2].id, capability, ttl_seconds=900, latency_ms=1000)
    await pool.qualify(routes[3].id, capability, ttl_seconds=900, latency_ms=None)

    assert pool.estimated_capability_capacity_rps(capability, max_in_flight_per_exit=1) == pytest.approx(4.5)


@pytest.mark.asyncio
async def test_capability_binding_spreads_concurrent_load_across_sources() -> None:
    from jobili.proxy import EgressRouter, RouteCapability, RouteRequirement

    capability = RouteCapability("eluta", "full-detail", "browser")
    routes = (
        ProxyEndpoint(id="tor-a", url="socks5h://tor-a:1080", source="tor", rps=100),
        ProxyEndpoint(id="tor-b", url="socks5h://tor-b:1080", source="tor", rps=100),
        ProxyEndpoint(id="public-a", url="http://public-a:8080", source="public", rps=100),
    )
    pool = ProxyPool(routes, rng=random.Random(0))
    for route in routes:
        await pool.qualify(route.id, capability, ttl_seconds=900, latency_ms=100)
    router = EgressRouter(pool)
    requirement = RouteRequirement(
        consumer_id="eluta-detail",
        capability=capability,
        apply_exit_spacing=False,
        max_in_flight_per_exit=1,
    )

    bound = [await router.bind(requirement, f"detail-{index}") for index in range(3)]

    assert [route.endpoint.source for route in bound].count("public") == 1
    assert [route.endpoint.source for route in bound].count("tor") == 2
    for route in bound:
        await route.release()


@pytest.mark.asyncio
async def test_provider_reputation_invalidation_cools_all_provider_capabilities_on_exit() -> None:
    from jobili.proxy import RouteCapability

    static = RouteCapability("eluta", "static", "static")
    full_detail = RouteCapability("eluta", "full-detail", "browser")
    routes = (
        ProxyEndpoint(
            id="route-a",
            url="http://a.example:8080",
            observed_exit_ip="198.51.100.150",
        ),
        ProxyEndpoint(
            id="route-b",
            url="http://b.example:8080",
            observed_exit_ip="198.51.100.150",
        ),
    )
    pool = ProxyPool(routes)
    for route in routes:
        await pool.qualify(route.id, static, ttl_seconds=900, latency_ms=10)
        await pool.qualify(route.id, full_detail, ttl_seconds=900, latency_ms=20)

    await pool.invalidate_capabilities(
        routes[0].id,
        (static, full_detail),
        cooldown_seconds=300,
        by_exit_ip=True,
    )

    for route in routes:
        assert pool.has_capability(route.id, static) is False
        assert pool.has_capability(route.id, full_detail) is False
        assert pool.capability_is_in_cooldown(route.id, static) is True
        assert pool.capability_is_in_cooldown(route.id, full_detail) is True


@pytest.mark.asyncio
async def test_transport_failure_events_are_cumulative_while_streak_resets() -> None:
    endpoint = ProxyEndpoint(id="metric-route", url="http://metric.example:8080", rps=100)
    pool = ProxyPool((endpoint,), failure_threshold=10)

    await pool.record_failure(endpoint)
    await pool.record_failure(endpoint)
    before = pool.metrics()
    assert before["route_transport_failure_events_total"] == 2
    assert before["route_consecutive_failure_streak_sum"] == 2
    assert "transport_failures" not in before

    await pool.record_success(endpoint)
    after = pool.metrics()
    assert after["route_transport_failure_events_total"] == 2
    assert after["route_consecutive_failure_streak_sum"] == 0
