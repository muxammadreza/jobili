from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from jobili.runtime import ApplicationTaskSpawner, JobiliRuntime, _shutdown_network_runtime


def test_runtime_module_is_fastmcp_agnostic() -> None:
    runtime_path = Path("src/jobili/runtime.py")

    assert runtime_path.exists()
    runtime_source = runtime_path.read_text(encoding="utf-8")
    assert "fastmcp" not in runtime_source.casefold()
    assert "class JobiliRuntime" in runtime_source
    assert "async def jobili_runtime" in runtime_source


@pytest.mark.asyncio
async def test_application_background_task_failure_does_not_poison_lifespan_task_group() -> None:
    async def fail() -> None:
        raise RuntimeError("background boom")

    async with asyncio.TaskGroup() as task_group:
        spawner = ApplicationTaskSpawner(task_group)
        task = spawner.create_task(fail(), name="failing-background-task")
        await asyncio.sleep(0)

    assert task.done()
    assert not task.cancelled()


@pytest.mark.asyncio
async def test_application_background_task_cancel_before_start_closes_inner_coroutine(
    recwarn: pytest.WarningsRecorder,
) -> None:
    async def never_started() -> None:
        await asyncio.sleep(0)

    async with asyncio.TaskGroup() as task_group:
        spawner = ApplicationTaskSpawner(task_group)
        spawner.create_task(never_started(), name="cancel-before-start")
        spawner.cancel()
        await spawner.drain()

    import gc

    gc.collect()
    assert not [warning for warning in recwarn if issubclass(warning.category, RuntimeWarning)]


class _QualificationNotifier:
    def __init__(self) -> None:
        self.capabilities: list[object] = []

    def notify_capability_changed(self, capability: object) -> None:
        self.capabilities.append(capability)


@pytest.mark.asyncio
async def test_provider_route_waits_do_not_cross_block_on_eluta() -> None:
    from jobili.egress.qualification import WORKBC_STATIC
    from jobili.proxy import ProxyEndpoint, ProxyPool
    from jobili.retrieval.plan import active_plan
    from jobili.runtime import JobiliRuntime

    JOBBANK_BROWSER = active_plan().jobbank_capability

    routes = (
        ProxyEndpoint(
            id="jobbank-ready",
            url="socks5h://jobbank.example:1080",
            observed_exit_ip="198.51.100.201",
            rps=100,
        ),
        ProxyEndpoint(
            id="workbc-ready",
            url="http://workbc.example:8080",
            observed_exit_ip="198.51.100.202",
            rps=100,
        ),
    )
    pool = ProxyPool(routes)
    await pool.qualify(routes[0].id, JOBBANK_BROWSER, ttl_seconds=900, latency_ms=1)
    await pool.qualify(routes[1].id, WORKBC_STATIC, ttl_seconds=900, latency_ms=1)
    notifier = _QualificationNotifier()
    runtime = object.__new__(JobiliRuntime)
    runtime.proxy_pool = pool
    runtime.qualification_runtime = notifier  # type: ignore[assignment]

    await asyncio.wait_for(runtime.wait_for_provider_routes("jobbank", operation="search"), timeout=0.1)
    await asyncio.wait_for(runtime.wait_for_provider_routes("workbc", operation="search"), timeout=0.1)
    eluta = asyncio.create_task(runtime.wait_for_provider_routes("eluta", operation="search"))
    await asyncio.sleep(0.02)
    assert not eluta.done()
    eluta.cancel()
    with pytest.raises(asyncio.CancelledError):
        await eluta


@pytest.mark.asyncio
async def test_eluta_operation_route_waits_are_independent() -> None:
    from jobili.egress.qualification import ELUTA_STATIC
    from jobili.proxy import ProxyEndpoint, ProxyPool
    from jobili.retrieval.plan import active_plan
    from jobili.runtime import JobiliRuntime

    ELUTA_FULL_DETAIL = active_plan().eluta_full_detail_capability

    route = ProxyEndpoint(
        id="eluta-static-ready",
        url="http://eluta.example:8080",
        observed_exit_ip="198.51.100.209",
        rps=100,
    )
    pool = ProxyPool((route,))
    await pool.qualify(route.id, ELUTA_STATIC, ttl_seconds=900, latency_ms=1)
    notifier = _QualificationNotifier()
    runtime = object.__new__(JobiliRuntime)
    runtime.proxy_pool = pool
    runtime.qualification_runtime = notifier  # type: ignore[assignment]

    await asyncio.wait_for(runtime.wait_for_provider_routes("eluta", operation="search"), timeout=0.1)
    assert notifier.capabilities == [ELUTA_STATIC]

    detail_wait = asyncio.create_task(runtime.wait_for_provider_routes("eluta", operation="detail"))
    await asyncio.sleep(0.02)
    assert not detail_wait.done()
    assert notifier.capabilities[-1] == ELUTA_FULL_DETAIL

    await pool.qualify(route.id, ELUTA_FULL_DETAIL, ttl_seconds=900, latency_ms=1)
    await asyncio.wait_for(detail_wait, timeout=0.1)


@pytest.mark.asyncio
async def test_eluta_functional_readiness_is_distinct_from_slo_capacity() -> None:
    from jobili.egress.qualification import ELUTA_STATIC
    from jobili.proxy import ProxyEndpoint, ProxyPool
    from jobili.retrieval.plan import active_plan
    from jobili.runtime import JobiliRuntime

    ELUTA_FULL_DETAIL = active_plan().eluta_full_detail_capability

    route = ProxyEndpoint(
        id="one-eluta",
        url="socks5h://eluta.example:1080",
        observed_exit_ip="198.51.100.210",
        rps=100,
    )
    pool = ProxyPool((route,))
    await pool.qualify(route.id, ELUTA_STATIC, ttl_seconds=900, latency_ms=1)
    await pool.qualify(route.id, ELUTA_FULL_DETAIL, ttl_seconds=900, latency_ms=1000)
    runtime = object.__new__(JobiliRuntime)
    runtime.proxy_pool = pool
    runtime.qualification_runtime = _QualificationNotifier()  # type: ignore[assignment]

    snapshot = runtime.provider_capacity_snapshot("eluta")
    assert snapshot.functional_ready is True
    assert snapshot.slo_ready is False
    assert snapshot.qualified_exits[ELUTA_FULL_DETAIL.key] == 1
    assert snapshot.operating_target_rps == 8.0
    assert snapshot.estimated_capacity_rps == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_eluta_slo_capacity_requires_operating_target_headroom() -> None:
    from jobili.egress.qualification import ELUTA_STATIC
    from jobili.proxy import ProxyEndpoint, ProxyPool
    from jobili.retrieval.plan import active_plan
    from jobili.runtime import JobiliRuntime

    ELUTA_FULL_DETAIL = active_plan().eluta_full_detail_capability

    routes = tuple(
        ProxyEndpoint(
            id=f"eluta-capacity-{index}",
            url=f"socks5h://eluta-{index}.example:1080",
            observed_exit_ip=f"198.51.100.{220 + index}",
            rps=100,
        )
        for index in range(16)
    )
    pool = ProxyPool(routes)
    await pool.qualify(routes[0].id, ELUTA_STATIC, ttl_seconds=900, latency_ms=1)
    for route in routes[:8]:
        await pool.qualify(route.id, ELUTA_FULL_DETAIL, ttl_seconds=900, latency_ms=2000)
    runtime = object.__new__(JobiliRuntime)
    runtime.proxy_pool = pool
    runtime.qualification_runtime = _QualificationNotifier()  # type: ignore[assignment]

    assert runtime.provider_capacity_snapshot("eluta").slo_ready is False

    for route in routes[8:]:
        await pool.qualify(route.id, ELUTA_FULL_DETAIL, ttl_seconds=900, latency_ms=2000)

    assert runtime.provider_capacity_snapshot("eluta").slo_ready is True


@pytest.mark.asyncio
async def test_eluta_slo_capacity_requires_measured_service_capacity_after_warm_floor() -> None:
    from jobili.egress.qualification import ELUTA_STATIC
    from jobili.proxy import ProxyEndpoint, ProxyPool
    from jobili.retrieval.plan import active_plan
    from jobili.runtime import JobiliRuntime

    ELUTA_FULL_DETAIL = active_plan().eluta_full_detail_capability

    routes = tuple(
        ProxyEndpoint(
            id=f"eluta-measured-{index}",
            url=f"socks5h://measured-{index}.example:1080",
            observed_exit_ip=f"203.0.113.{index + 1}",
            rps=100,
        )
        for index in range(16)
    )
    pool = ProxyPool(routes)
    await pool.qualify(routes[0].id, ELUTA_STATIC, ttl_seconds=900, latency_ms=50)
    for route in routes:
        await pool.qualify(route.id, ELUTA_FULL_DETAIL, ttl_seconds=900, latency_ms=3000)
    runtime = object.__new__(JobiliRuntime)
    runtime.proxy_pool = pool
    runtime.qualification_runtime = _QualificationNotifier()  # type: ignore[assignment]

    slow_snapshot = runtime.provider_capacity_snapshot("eluta")
    assert slow_snapshot.qualified_exits[ELUTA_FULL_DETAIL.key] == 16
    assert slow_snapshot.estimated_capacity_rps == pytest.approx(16 / 3)
    assert slow_snapshot.slo_ready is False

    for _ in range(5):
        for route in routes:
            await pool.qualify(route.id, ELUTA_FULL_DETAIL, ttl_seconds=900, latency_ms=100)

    fast_snapshot = runtime.provider_capacity_snapshot("eluta")
    assert fast_snapshot.qualified_exits[ELUTA_FULL_DETAIL.key] == 16
    assert fast_snapshot.estimated_capacity_rps > 8.0
    assert fast_snapshot.slo_ready is True


@pytest.mark.asyncio
async def test_eluta_slo_readiness_requires_source_diversity_when_multiple_sources_exist() -> None:
    from jobili.egress.qualification import ELUTA_STATIC
    from jobili.proxy import ProxyEndpoint, ProxyPool
    from jobili.retrieval.plan import active_plan
    from jobili.runtime import JobiliRuntime

    ELUTA_FULL_DETAIL = active_plan().eluta_full_detail_capability

    tor_routes = tuple(
        ProxyEndpoint(
            id=f"tor-capacity-{index}",
            url=f"socks5h://tor-{index}:1080",
            source="tor",
            observed_exit_ip=f"198.51.100.{index + 1}",
            rps=100,
        )
        for index in range(15)
    )
    public_route = ProxyEndpoint(
        id="public-capacity",
        url="http://public:8080",
        source="public",
        observed_exit_ip="203.0.113.200",
        rps=100,
    )
    pool = ProxyPool((*tor_routes, public_route))
    await pool.qualify(tor_routes[0].id, ELUTA_STATIC, ttl_seconds=900, latency_ms=20)
    for route in tor_routes:
        await pool.qualify(route.id, ELUTA_FULL_DETAIL, ttl_seconds=900, latency_ms=250)
    runtime = object.__new__(JobiliRuntime)
    runtime.proxy_pool = pool
    runtime.qualification_runtime = _QualificationNotifier()  # type: ignore[assignment]

    assert runtime.provider_capacity_snapshot("eluta").slo_ready is False

    await pool.qualify(public_route.id, ELUTA_FULL_DETAIL, ttl_seconds=900, latency_ms=250)

    snapshot = runtime.provider_capacity_snapshot("eluta")
    assert snapshot.qualified_exits[ELUTA_FULL_DETAIL.key] == 16
    assert snapshot.qualified_sources[ELUTA_FULL_DETAIL.key] == 2
    assert snapshot.slo_ready is True


@pytest.mark.asyncio
async def test_runtime_shutdown_orders_browser_dependents_before_browser_close() -> None:
    events: list[str] = []

    class Component:
        def __init__(self, name: str) -> None:
            self.name = name

        async def close(self) -> None:
            events.append(self.name)

    class BackgroundTasks:
        def cancel(self) -> None:
            events.append("background-cancel")

        async def drain(self) -> None:
            events.append("background-drain")

    runtime = object.__new__(JobiliRuntime)
    runtime.background_tasks = BackgroundTasks()  # type: ignore[assignment]
    runtime.qualification_runtime = Component("qualification")  # type: ignore[assignment]
    runtime.egress_runtime = Component("egress")  # type: ignore[assignment]
    runtime.browser = Component("browser")  # type: ignore[assignment]

    errors = await _shutdown_network_runtime(runtime)

    assert errors == {}
    assert events == ["background-cancel", "qualification", "egress", "browser", "background-drain"]
