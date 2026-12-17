from __future__ import annotations

import asyncio
import contextlib
import random
from dataclasses import replace
from typing import Any

import pytest

from jobili.config import Settings
from jobili.egress.errors import EgressQualificationError, EgressSourceError
from jobili.egress.runtime import EgressRuntime
from jobili.proxy import ProxyEndpoint, ProxyPool


class _Probe:
    async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
        return replace(route, observed_exit_ip=f"203.0.113.{10 + len(route.id)}")

    async def close(self) -> None:
        return None


class _Source:
    refresh_interval_seconds = 30.0

    def __init__(
        self,
        source: str,
        routes: tuple[ProxyEndpoint, ...] = (),
        *,
        fail_start: bool = False,
    ) -> None:
        self.source = source
        self.routes = routes
        self.fail_start = fail_start
        self.fail_refresh = False
        self.started = False
        self.closed = 0

    async def start(self) -> tuple[ProxyEndpoint, ...]:
        self.started = True
        if self.fail_start:
            raise EgressSourceError(self.source, "startup failed")
        return self.routes

    async def refresh(self) -> tuple[ProxyEndpoint, ...]:
        if self.fail_refresh:
            raise EgressSourceError(self.source, "refresh failed")
        return self.routes

    async def close(self) -> None:
        self.closed += 1


def _route(route_id: str, source: str) -> ProxyEndpoint:
    return ProxyEndpoint(id=route_id, url=f"http://{route_id}.example:8080", source=source)


@pytest.mark.asyncio
async def test_runtime_degrades_one_optional_source_and_keeps_others() -> None:
    broken = _Source("broken", fail_start=True)
    healthy = _Source("healthy", (_route("healthy-a", "healthy"),))
    runtime = EgressRuntime([broken, healthy], probe=_Probe(), strict_sources=False)  # type: ignore[arg-type]

    routes = await runtime.start()

    assert tuple(route.id for route in routes) == ("healthy-a",)
    assert runtime.snapshots["broken"].degraded is True
    assert runtime.snapshots["healthy"].active_count == 1
    await runtime.close()


@pytest.mark.asyncio
async def test_runtime_strict_mode_raises_on_enabled_source_failure() -> None:
    broken = _Source("broken", fail_start=True)
    runtime = EgressRuntime([broken], probe=_Probe(), strict_sources=True)  # type: ignore[arg-type]

    with pytest.raises(EgressSourceError, match="broken"):
        await runtime.start()

    assert broken.closed == 1


@pytest.mark.asyncio
async def test_runtime_unwinds_started_sources_on_later_start_failure() -> None:
    healthy = _Source("healthy", (_route("healthy-a", "healthy"),))
    broken = _Source("broken", fail_start=True)
    runtime = EgressRuntime([healthy, broken], probe=_Probe(), strict_sources=True)  # type: ignore[arg-type]

    with pytest.raises(EgressSourceError):
        await runtime.start()

    assert healthy.closed == 1
    assert broken.closed == 1


@pytest.mark.asyncio
async def test_runtime_starts_independent_sources_concurrently() -> None:
    both_started = asyncio.Event()
    started: set[str] = set()

    class BarrierSource(_Source):
        async def start(self) -> tuple[ProxyEndpoint, ...]:
            started.add(self.source)
            if len(started) == 2:
                both_started.set()
            await both_started.wait()
            return self.routes

    first = BarrierSource("first", (_route("first-a", "first"),))
    second = BarrierSource("second", (_route("second-a", "second"),))
    runtime = EgressRuntime([first, second], probe=_Probe(), strict_sources=False)  # type: ignore[arg-type]

    routes = await asyncio.wait_for(runtime.start(), timeout=0.5)

    assert tuple(route.id for route in routes) == ("first-a", "second-a")
    await runtime.close()


@pytest.mark.asyncio
async def test_runtime_publishes_completed_priority_group_before_late_group_finishes() -> None:
    late_started = asyncio.Event()
    release_late = asyncio.Event()

    class LateSource(_Source):
        startup_priority = 100

        async def start(self) -> tuple[ProxyEndpoint, ...]:
            late_started.set()
            await release_late.wait()
            return self.routes

    managed = _Source("managed", (_route("managed-a", "managed"),))
    late = LateSource("late", (_route("late-a", "late"),))
    runtime = EgressRuntime([managed, late], probe=_Probe(), strict_sources=False)  # type: ignore[arg-type]
    pool = ProxyPool(())
    runtime.attach_pool(pool)

    start_task = asyncio.create_task(runtime.start())
    await asyncio.wait_for(late_started.wait(), timeout=0.5)

    assert tuple(route.id for route in pool.endpoints_for("static")) == ("managed-a",)

    release_late.set()
    await asyncio.wait_for(start_task, timeout=0.5)
    assert tuple(route.id for route in pool.endpoints_for("static")) == ("managed-a", "late-a")
    await runtime.close()


@pytest.mark.asyncio
async def test_runtime_defers_lower_startup_priority_until_managed_qualification_finishes() -> None:
    managed_qualified = asyncio.Event()

    class PriorityProbe:
        async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
            if route.source == "managed":
                managed_qualified.set()
            return replace(route, observed_exit_ip="8.8.8.8" if route.source == "managed" else "9.9.9.9")

        async def close(self) -> None:
            return None

    class LateSource(_Source):
        startup_priority = 100

        async def start(self) -> tuple[ProxyEndpoint, ...]:
            assert managed_qualified.is_set(), "lower-priority source started before managed qualification"
            return self.routes

    managed = _Source("managed", (_route("managed-a", "managed"),))
    public = LateSource("public", (_route("public-a", "public"),))
    runtime = EgressRuntime([managed, public], probe=PriorityProbe(), strict_sources=False)  # type: ignore[arg-type]

    routes = await runtime.start()

    assert tuple(route.id for route in routes) == ("managed-a", "public-a")
    await runtime.close()


@pytest.mark.asyncio
async def test_runtime_refresh_failure_retains_last_known_good_pool_snapshot() -> None:
    source = _Source("manual", (_route("manual-a", "manual"),))
    runtime = EgressRuntime([source], probe=_Probe(), strict_sources=False)  # type: ignore[arg-type]
    startup = await runtime.start()
    pool = ProxyPool(startup)
    runtime.attach_pool(pool)
    source.fail_refresh = True

    changed = await runtime.refresh_source("manual")

    assert changed is False
    assert tuple(route.id for route in pool.endpoints_for("static")) == ("manual-a",)
    assert runtime.snapshots["manual"].degraded is True
    await runtime.close()


@pytest.mark.asyncio
async def test_runtime_close_removes_published_routes_from_attached_pool() -> None:
    source = _Source("manual", (_route("manual-a", "manual"),))
    runtime = EgressRuntime([source], probe=_Probe(), strict_sources=False)  # type: ignore[arg-type]
    pool = ProxyPool(())
    runtime.attach_pool(pool)

    await runtime.start()
    assert tuple(route.id for route in pool.endpoints_for("static")) == ("manual-a",)

    await runtime.close()

    assert pool.endpoints_for("static") == ()


@pytest.mark.asyncio
async def test_runtime_close_is_idempotent() -> None:
    source = _Source("manual", (_route("manual-a", "manual"),))
    probe = _Probe()
    runtime = EgressRuntime([source], probe=probe, strict_sources=False)  # type: ignore[arg-type]
    await runtime.start()

    await runtime.close()
    await runtime.close()

    assert source.closed == 1


@pytest.mark.asyncio
async def test_runtime_closes_independent_sources_concurrently() -> None:
    both_closing = asyncio.Event()
    closing: set[str] = set()

    class BarrierSource(_Source):
        async def close(self) -> None:
            closing.add(self.source)
            if len(closing) == 2:
                both_closing.set()
            await both_closing.wait()
            await super().close()

    first = BarrierSource("first")
    second = BarrierSource("second")
    runtime = EgressRuntime([first, second], probe=_Probe(), strict_sources=False)  # type: ignore[arg-type]

    await asyncio.wait_for(runtime.close(), timeout=0.5)

    assert first.closed == 1
    assert second.closed == 1


@pytest.mark.asyncio
async def test_runtime_reports_close_failures_after_closing_all_sources() -> None:
    healthy = _Source("healthy")

    class FailingCloseSource(_Source):
        async def close(self) -> None:
            self.closed += 1
            raise RuntimeError("close failed")

    broken = FailingCloseSource("broken")
    runtime = EgressRuntime([broken, healthy], probe=_Probe(), strict_sources=False)  # type: ignore[arg-type]

    with pytest.raises(ExceptionGroup, match="egress sources") as exc_info:
        await runtime.close()

    assert broken.closed == 1
    assert healthy.closed == 1
    assert len(exc_info.value.exceptions) == 1


@pytest.mark.asyncio
async def test_runtime_starts_event_driven_source_watcher() -> None:
    class WatchSource:
        source = "manual"

        def __init__(self) -> None:
            self.callback: Any = None

        async def start(self) -> tuple[ProxyEndpoint, ...]:
            return ()

        async def refresh(self) -> tuple[ProxyEndpoint, ...]:
            return ()

        async def watch(self, callback: Any) -> None:
            self.callback = callback

        async def close(self) -> None:
            return None

    class Spawner:
        def __init__(self) -> None:
            self.names: list[str] = []
            self.coroutines: list[Any] = []

        def create_task(self, coro: Any, *, name: str) -> object:
            self.names.append(name)
            self.coroutines.append(coro)
            return object()

    source = WatchSource()
    runtime = EgressRuntime([source], probe=_Probe(), strict_sources=False)  # type: ignore[arg-type]
    await runtime.start()
    spawner = Spawner()

    await runtime.start_refresh_tasks(spawner)  # type: ignore[arg-type]

    assert spawner.names == ["egress-watch-manual"]
    for coro in spawner.coroutines:
        coro.close()
    await runtime.close()


@pytest.mark.asyncio
async def test_runtime_contains_unexpected_watcher_failure() -> None:
    class WatchSource:
        source = "manual"

        async def start(self) -> tuple[ProxyEndpoint, ...]:
            return ()

        async def refresh(self) -> tuple[ProxyEndpoint, ...]:
            return ()

        async def watch(self, _callback: Any) -> None:
            raise RuntimeError("watcher failed")

        async def close(self) -> None:
            return None

    class Spawner:
        def __init__(self) -> None:
            self.coroutines: list[Any] = []

        def create_task(self, coro: Any, *, name: str) -> object:
            assert name == "egress-watch-manual"
            self.coroutines.append(coro)
            return object()

    runtime = EgressRuntime([WatchSource()], probe=_Probe(), strict_sources=False)  # type: ignore[arg-type]
    await runtime.start()
    spawner = Spawner()
    await runtime.start_refresh_tasks(spawner)  # type: ignore[arg-type]

    assert len(spawner.coroutines) == 1
    watcher = asyncio.create_task(spawner.coroutines[0])
    await asyncio.sleep(0.01)
    # The failure is contained: the supervised watcher keeps running (and will re-watch) instead
    # of propagating the exception or silently ending.
    assert not watcher.done()
    watcher.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await watcher
    await runtime.close()


@pytest.mark.asyncio
async def test_runtime_honors_source_qualification_target_and_probe_bound() -> None:
    class CountingProbe:
        def __init__(self) -> None:
            self.route_ids: list[str] = []

        async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
            self.route_ids.append(route.id)
            suffix = len(self.route_ids)
            return replace(route, observed_exit_ip=f"8.8.8.{suffix}")

        async def close(self) -> None:
            return None

    class BoundedSource(_Source):
        qualification_target_routes = 2
        qualification_concurrency = 2

    source = BoundedSource(
        "public",
        tuple(_route(f"public-{index}", "public") for index in range(6)),
    )
    probe = CountingProbe()
    runtime = EgressRuntime([source], probe=probe, strict_sources=False)  # type: ignore[arg-type]

    routes = await runtime.start()

    assert len(routes) == 2
    assert len(probe.route_ids) <= 2
    await runtime.close()


@pytest.mark.asyncio
async def test_runtime_backfills_candidate_when_browser_transport_qualification_fails() -> None:
    class BrowserProbe:
        def __init__(self) -> None:
            self.route_ids: list[str] = []

        async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
            self.route_ids.append(route.id)
            if route.id == "nord-a":
                raise EgressQualificationError(route.id)
            return route

    class BoundedSource(_Source):
        qualification_target_routes = 1
        qualification_concurrency = 1

    source = BoundedSource(
        "nord",
        (_route("nord-a", "nord"), _route("nord-b", "nord")),
    )
    browser_probe = BrowserProbe()
    runtime = EgressRuntime(
        [source],
        probe=_Probe(),  # type: ignore[arg-type]
        browser_probe=browser_probe,  # type: ignore[arg-type]
        strict_sources=False,
    )

    routes = await runtime.start()

    assert tuple(route.id for route in routes) == ("nord-b",)
    assert browser_probe.route_ids == ["nord-a", "nord-b"]
    await runtime.close()


@pytest.mark.asyncio
async def test_runtime_preserves_parallel_source_routes_that_share_an_exit() -> None:
    class SameExitProbe:
        async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
            return replace(route, observed_exit_ip="8.8.8.8")

        async def close(self) -> None:
            return None

    class ParallelSource(_Source):
        qualification_target_routes = 2
        qualification_concurrency = 2
        deduplicate_exit_ips = False

    source = ParallelSource(
        "warp",
        (_route("warp-a", "warp"), _route("warp-b", "warp")),
    )
    runtime = EgressRuntime([source], probe=SameExitProbe(), strict_sources=False)  # type: ignore[arg-type]

    routes = await runtime.start()

    assert tuple(route.id for route in routes) == ("warp-a", "warp-b")
    assert runtime.metrics()["unique_observed_exit_count"] == 1
    await runtime.close()


@pytest.mark.asyncio
async def test_runtime_honors_source_qualification_attempts() -> None:
    attempts = 0

    class FlakyProbe:
        async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                from jobili.egress.errors import EgressQualificationError

                raise EgressQualificationError(route.id)
            return replace(route, observed_exit_ip="8.8.8.8")

        async def close(self) -> None:
            return None

    class RetriedSource(_Source):
        qualification_target_routes = 1
        qualification_concurrency = 1
        qualification_attempts = 2

    source = RetriedSource("nord", (_route("nord-a", "nord"),))
    runtime = EgressRuntime([source], probe=FlakyProbe(), strict_sources=False)  # type: ignore[arg-type]

    routes = await runtime.start()

    assert tuple(route.id for route in routes) == ("nord-a",)
    assert attempts == 2
    await runtime.close()


@pytest.mark.asyncio
async def test_runtime_retries_empty_source_snapshot_when_configured() -> None:
    calls = 0

    class RecoveringProbe:
        async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
            nonlocal calls
            calls += 1
            if calls == 1:
                from jobili.egress.errors import EgressQualificationError

                raise EgressQualificationError(route.id)
            return replace(route, observed_exit_ip="8.8.8.8")

        async def close(self) -> None:
            return None

    class RecoveringSource(_Source):
        qualification_target_routes = 1
        qualification_concurrency = 1
        qualification_snapshot_attempts = 2
        qualification_snapshot_wait_seconds = 0.0

    source = RecoveringSource("nord", (_route("nord-a", "nord"),))
    runtime = EgressRuntime([source], probe=RecoveringProbe(), strict_sources=False)  # type: ignore[arg-type]

    routes = await runtime.start()

    assert tuple(route.id for route in routes) == ("nord-a",)
    assert calls == 2
    await runtime.close()


def test_runtime_from_settings_builds_only_enabled_sources(tmp_path) -> None:
    configured = Settings(
        _env_file=None,
        jobili_proxy_file=tmp_path / "proxy.txt",
        jobili_nord_egress_enabled=True,
        nord_access_token="token-secret",
        jobili_tor_egress_enabled=True,
        jobili_warp_egress_enabled=True,
        jobili_public_proxy_enabled=True,
    )

    runtime = EgressRuntime.from_settings(configured)

    assert tuple(source.source for source in runtime._sources) == (
        "manual",
        "nord",
        "nord_socks",
        "tor",
        "warp",
        "public",
    )


def test_runtime_from_settings_wires_openvpn_and_socks_nord_sources(tmp_path) -> None:
    configured = Settings(
        _env_file=None,
        jobili_proxy_file=tmp_path / "proxy.txt",
        jobili_nord_egress_enabled=True,
        nord_access_token="token-secret",
        jobili_nord_openvpn_active_tunnels=8,
        jobili_nord_openvpn_serving_min_tunnels=7,
        jobili_nord_openvpn_candidate_limit=300,
        jobili_nord_socks_max_routes=24,
        jobili_nord_socks_catalog_limit=150,
        jobili_nord_socks_qualification_concurrency=6,
        jobili_nord_socks_refresh_seconds=900,
    )

    runtime = EgressRuntime.from_settings(configured)
    nord = next(source for source in runtime._sources if source.source == "nord")
    nord_socks = next(source for source in runtime._sources if source.source == "nord_socks")

    assert nord.active_route_target == 8  # type: ignore[attr-defined]
    assert nord.qualification_target_routes == 1  # type: ignore[attr-defined]
    assert nord._candidate_limit == 300  # type: ignore[attr-defined]
    assert nord_socks.qualification_target_routes == 24  # type: ignore[attr-defined]
    assert nord_socks.qualification_concurrency == 6  # type: ignore[attr-defined]
    assert nord_socks.refresh_interval_seconds == 900  # type: ignore[attr-defined]
    assert nord_socks._catalog_limit == 150  # type: ignore[attr-defined]
    assert runtime.pool_source_max_concurrency == {"nord": 8, "nord_socks": 4}
    assert runtime.pool_source_healthy_retirement_floor == {"nord": 7}


def test_runtime_from_settings_always_includes_manual_source(tmp_path) -> None:
    configured = Settings(_env_file=None, jobili_proxy_file=tmp_path / "proxy.txt")

    runtime = EgressRuntime.from_settings(configured)

    assert tuple(source.source for source in runtime._sources) == ("manual",)


def test_runtime_from_settings_wires_public_refresh_jitter(tmp_path) -> None:
    configured = Settings(
        _env_file=None,
        jobili_proxy_file=tmp_path / "proxy.txt",
        jobili_public_proxy_enabled=True,
        jobili_public_proxy_feed_format="hproxy_json",
        jobili_public_proxy_target_routes=120,
        jobili_public_proxy_serving_min_routes=12,
        jobili_public_proxy_max_candidates_per_refresh=3000,
        jobili_public_proxy_probe_concurrency=32,
        jobili_public_proxy_refresh_jitter_seconds=77.0,
        jobili_public_proxy_failure_cooldown_seconds=1234.0,
    )

    runtime = EgressRuntime.from_settings(configured)
    public = next(source for source in runtime._sources if source.source == "public")

    assert public.feed_format == "hproxy_json"  # type: ignore[attr-defined]
    assert public.refresh_jitter_seconds == 77.0  # type: ignore[attr-defined]
    assert public._failed_candidates.ttl == 1234.0  # type: ignore[attr-defined]
    assert public.active_route_target == 120  # type: ignore[attr-defined]
    assert public.serving_route_floor == 12  # type: ignore[attr-defined]
    assert public.qualification_target_routes == 12  # type: ignore[attr-defined]
    assert public.qualification_concurrency == 32  # type: ignore[attr-defined]
    assert public.refresh_immediately is True  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_refresh_loop_applies_bounded_source_jitter() -> None:
    source = _Source("public")
    source.refresh_interval_seconds = 1800.0
    source.refresh_jitter_seconds = 120.0  # type: ignore[attr-defined]
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) > 1:
            raise asyncio.CancelledError

    runtime = EgressRuntime(
        [source],
        probe=_Probe(),  # type: ignore[arg-type]
        strict_sources=False,
        sleep=fake_sleep,
        rng=random.Random(0),
    )

    with pytest.raises(asyncio.CancelledError):
        await runtime._refresh_loop(source)  # type: ignore[arg-type]

    assert 1680.0 <= delays[0] <= 1920.0
    assert delays[0] != 1800.0


@pytest.mark.asyncio
async def test_runtime_metrics_are_secret_blind_and_include_source_health() -> None:
    source = _Source("manual", (_route("manual-a", "manual"),))
    runtime = EgressRuntime([source], probe=_Probe(), strict_sources=False)  # type: ignore[arg-type]
    startup = await runtime.start()
    pool = ProxyPool(startup)
    runtime.attach_pool(pool)

    metrics = runtime.metrics()

    assert metrics["source_count"] == 1
    assert metrics["active_route_count"] == 1
    assert metrics["unique_observed_exit_count"] == 1
    assert metrics["routes_by_source"] == {"manual": 1}
    assert "http://manual-a.example:8080" not in repr(metrics)
    await runtime.close()


@pytest.mark.asyncio
async def test_runtime_metrics_report_degraded_source_errors_without_route_secrets() -> None:
    broken = _Source("broken", fail_start=True)
    runtime = EgressRuntime([broken], probe=_Probe(), strict_sources=False)  # type: ignore[arg-type]

    await runtime.start()
    metrics = runtime.metrics()

    assert metrics["source_errors"] == {"broken": "startup failed"}
    assert "http://" not in repr(metrics["source_errors"])
    assert "socks5" not in repr(metrics["source_errors"])
    await runtime.close()


@pytest.mark.asyncio
async def test_runtime_backfills_rotating_source_until_active_target_is_qualified() -> None:
    class BrowserProbe:
        async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
            if route.id == "nord-a":
                raise EgressQualificationError(route.id)
            suffix = {"nord-b": "11", "nord-c": "12"}[route.id]
            return replace(route, observed_exit_ip=f"203.0.113.{suffix}")

    class RotatingSource(_Source):
        active_route_target = 2
        serving_route_floor = 2
        qualification_target_routes = 2
        qualification_concurrency = 2

        def __init__(self) -> None:
            super().__init__(
                "nord",
                (
                    ProxyEndpoint(
                        id="nord-a",
                        url="socks5h://127.0.0.1:19200",
                        source="nord",
                        max_concurrency=1,
                        supports_static=False,
                        retire_after_successes=4,
                        replaceable=True,
                    ),
                    ProxyEndpoint(
                        id="nord-b",
                        url="socks5h://127.0.0.1:19201",
                        source="nord",
                        max_concurrency=1,
                        supports_static=False,
                        retire_after_successes=4,
                        replaceable=True,
                    ),
                ),
            )
            self.replaced: list[tuple[str, ...]] = []

        async def replace_routes(self, route_ids: tuple[str, ...]) -> tuple[ProxyEndpoint, ...]:
            self.replaced.append(route_ids)
            return (
                ProxyEndpoint(
                    id="nord-c",
                    url="socks5h://127.0.0.1:19200",
                    source="nord",
                    max_concurrency=1,
                    supports_static=False,
                    retire_after_successes=4,
                    replaceable=True,
                ),
            )

    source = RotatingSource()
    runtime = EgressRuntime(
        [source],
        probe=_Probe(),  # type: ignore[arg-type]
        browser_probe=BrowserProbe(),  # type: ignore[arg-type]
        strict_sources=False,
    )
    pool = ProxyPool(())
    runtime.attach_pool(pool)

    routes = await runtime.start()

    assert {route.id for route in routes} == {"nord-b"}
    assert source.replaced == []

    refreshed = await runtime.refresh_source("nord")
    assert refreshed is True
    assert {route.id for route in pool.endpoints_for("browser")} == {"nord-b", "nord-c"}
    assert source.replaced == [("nord-a",)]
    await runtime.close()


@pytest.mark.asyncio
async def test_runtime_replaces_drained_retired_route_and_reconciles_pool() -> None:
    class BrowserProbe:
        async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
            exit_ip = "203.0.113.21" if route.id == "nord-a" else "203.0.113.22"
            return replace(route, observed_exit_ip=exit_ip)

    class RotatingSource(_Source):
        active_route_target = 1
        serving_route_floor = 1
        qualification_target_routes = 1
        qualification_concurrency = 1

        def __init__(self) -> None:
            super().__init__(
                "nord",
                (
                    ProxyEndpoint(
                        id="nord-a",
                        url="socks5h://127.0.0.1:19200",
                        source="nord",
                        max_concurrency=1,
                        supports_static=False,
                        retire_after_successes=1,
                        replaceable=True,
                    ),
                ),
            )
            self.replaced: list[tuple[str, ...]] = []

        async def replace_routes(self, route_ids: tuple[str, ...]) -> tuple[ProxyEndpoint, ...]:
            self.replaced.append(route_ids)
            return (
                ProxyEndpoint(
                    id="nord-b",
                    url="socks5h://127.0.0.1:19200",
                    source="nord",
                    max_concurrency=1,
                    supports_static=False,
                    retire_after_successes=1,
                    replaceable=True,
                ),
            )

    class Spawner:
        def __init__(self) -> None:
            self.tasks: list[asyncio.Task[None]] = []

        def create_task(self, coro, *, name: str):  # type: ignore[no-untyped-def]
            task = asyncio.create_task(coro, name=name)
            self.tasks.append(task)
            return task

    source = RotatingSource()
    runtime = EgressRuntime(
        [source],
        probe=_Probe(),  # type: ignore[arg-type]
        browser_probe=BrowserProbe(),  # type: ignore[arg-type]
        strict_sources=False,
    )
    pool = ProxyPool((), healthy_retirement_cooldown_seconds=300.0)
    runtime.attach_pool(pool)
    retired_route_ids: list[str] = []

    async def observe_retirement(route_id: str) -> None:
        retired_route_ids.append(route_id)

    runtime.bind_route_retirement_observer(observe_retirement)
    await runtime.start()
    spawner = Spawner()
    await runtime.start_refresh_tasks(spawner)  # type: ignore[arg-type]

    policy = _policy_for_runtime("nord")
    bound = await pool.bind_route(
        policy=policy,
        operation_key="rotate",
        required_modes=frozenset({"browser"}),
    )
    lease = await pool.lease_request(bound, requirement=bound.requirement)
    await lease.mark_success()
    await lease.release()
    await bound.release()

    async def replacement_published() -> None:
        while tuple(route.id for route in pool.endpoints_for("browser")) != ("nord-b",):
            await asyncio.sleep(0)

    await asyncio.wait_for(replacement_published(), timeout=0.5)
    assert source.replaced == [("nord-a",)]
    assert retired_route_ids == ["nord-a"]
    metrics = runtime.metrics()
    assert metrics["route_retirement_count"] == 1
    assert metrics["route_replacement_count"] == 1
    assert metrics["route_replacement_failure_count"] == 0

    for task in spawner.tasks:
        task.cancel()
    await asyncio.gather(*spawner.tasks, return_exceptions=True)
    await runtime.close()


def _policy_for_runtime(source: str):
    from jobili.proxy import RouteSelectionPolicy

    return RouteSelectionPolicy(
        consumer_id="runtime-test",
        allowed_sources=frozenset({source}),
        source_priorities={source: 1},
        allow_direct=False,
        allow_untrusted_public=False,
    )


@pytest.mark.asyncio
async def test_runtime_treats_serving_floor_replacement_gap_as_deferred_not_failed() -> None:
    class RotatingSource(_Source):
        active_route_target = 2
        serving_route_floor = 2
        serving_route_floor = 1
        qualification_target_routes = 2
        qualification_concurrency = 2

        def __init__(self) -> None:
            super().__init__(
                "nord",
                (
                    ProxyEndpoint(
                        id="nord-a",
                        url="socks5h://127.0.0.1:19200",
                        source="nord",
                        max_concurrency=1,
                        supports_static=False,
                        retire_after_successes=1,
                    ),
                    ProxyEndpoint(
                        id="nord-b",
                        url="socks5h://127.0.0.1:19201",
                        source="nord",
                        max_concurrency=1,
                        supports_static=False,
                        retire_after_successes=5,
                    ),
                ),
            )
            self.replaced: list[tuple[str, ...]] = []

        async def replace_routes(self, route_ids: tuple[str, ...]) -> tuple[ProxyEndpoint, ...]:
            self.replaced.append(route_ids)
            return ()

    class Spawner:
        def __init__(self) -> None:
            self.tasks: list[asyncio.Task[None]] = []

        def create_task(self, coro, *, name: str):  # type: ignore[no-untyped-def]
            task = asyncio.create_task(coro, name=name)
            self.tasks.append(task)
            return task

    class UniqueProbe:
        async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
            suffix = {"nord-a": "41", "nord-b": "42"}[route.id]
            return replace(route, observed_exit_ip=f"203.0.113.{suffix}")

    source = RotatingSource()
    runtime = EgressRuntime([source], probe=UniqueProbe(), strict_sources=False)  # type: ignore[arg-type]
    pool = ProxyPool((), source_healthy_retirement_floor={"nord": 1})
    runtime.attach_pool(pool)
    await runtime.start()
    spawner = Spawner()
    await runtime.start_refresh_tasks(spawner)  # type: ignore[arg-type]

    policy = _policy_for_runtime("nord")
    bound = await pool.bind_route(policy=policy, operation_key="rotate", required_modes=frozenset({"browser"}))
    lease = await pool.lease_request(bound, requirement=bound.requirement)
    await lease.mark_success()
    await lease.release()
    await bound.release()

    async def deferred_recorded() -> None:
        while runtime.metrics().get("route_replacement_deferred_count") != 1:
            await asyncio.sleep(0)

    await asyncio.wait_for(deferred_recorded(), timeout=0.5)
    metrics = runtime.metrics()
    assert metrics["route_replacement_failure_count"] == 0
    assert metrics["route_replacement_count"] == 0
    assert metrics["route_replacement_deferred_count"] == 1
    assert tuple(route.id for route in pool.endpoints_for("browser")) == ("nord-b",)

    for task in spawner.tasks:
        task.cancel()
    await asyncio.gather(*spawner.tasks, return_exceptions=True)
    await runtime.close()


@pytest.mark.asyncio
async def test_runtime_rejects_replacement_on_recently_retired_exit_and_backfills_again() -> None:
    class BrowserProbe:
        async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
            exit_ip = {
                "nord-a": "203.0.113.31",
                "nord-b": "203.0.113.31",
                "nord-c": "203.0.113.32",
            }[route.id]
            return replace(route, observed_exit_ip=exit_ip)

    class RotatingSource(_Source):
        active_route_target = 1
        serving_route_floor = 1
        qualification_target_routes = 1
        qualification_concurrency = 1

        def __init__(self) -> None:
            super().__init__(
                "nord",
                (
                    ProxyEndpoint(
                        id="nord-a",
                        url="socks5h://127.0.0.1:19200",
                        source="nord",
                        max_concurrency=1,
                        supports_static=False,
                        retire_after_successes=1,
                        replaceable=True,
                    ),
                ),
            )
            self.replacements = ["nord-b", "nord-c"]
            self.replaced: list[tuple[str, ...]] = []

        async def replace_routes(self, route_ids: tuple[str, ...]) -> tuple[ProxyEndpoint, ...]:
            self.replaced.append(route_ids)
            route_id = self.replacements.pop(0)
            return (
                ProxyEndpoint(
                    id=route_id,
                    url="socks5h://127.0.0.1:19200",
                    source="nord",
                    max_concurrency=1,
                    supports_static=False,
                    retire_after_successes=1,
                    replaceable=True,
                ),
            )

    class Spawner:
        def __init__(self) -> None:
            self.tasks: list[asyncio.Task[None]] = []

        def create_task(self, coro, *, name: str):  # type: ignore[no-untyped-def]
            task = asyncio.create_task(coro, name=name)
            self.tasks.append(task)
            return task

    source = RotatingSource()
    runtime = EgressRuntime(
        [source],
        probe=_Probe(),  # type: ignore[arg-type]
        browser_probe=BrowserProbe(),  # type: ignore[arg-type]
        strict_sources=False,
    )
    pool = ProxyPool((), healthy_retirement_cooldown_seconds=300.0)
    runtime.attach_pool(pool)
    await runtime.start()
    spawner = Spawner()
    await runtime.start_refresh_tasks(spawner)  # type: ignore[arg-type]

    policy = _policy_for_runtime("nord")
    bound = await pool.bind_route(
        policy=policy,
        operation_key="rotate",
        required_modes=frozenset({"browser"}),
    )
    lease = await pool.lease_request(bound, requirement=bound.requirement)
    await lease.mark_success()
    await lease.release()
    await bound.release()

    async def replacement_published() -> None:
        while tuple(route.id for route in pool.endpoints_for("browser")) != ("nord-c",):
            await asyncio.sleep(0)

    await asyncio.wait_for(replacement_published(), timeout=0.5)
    assert source.replaced == [("nord-a",), ("nord-b",)]

    for task in spawner.tasks:
        task.cancel()
    await asyncio.gather(*spawner.tasks, return_exceptions=True)
    await runtime.close()


@pytest.mark.asyncio
async def test_refreshable_source_bootstraps_five_routes_then_warms_full_pool_in_background() -> None:
    class UniqueProbe:
        async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
            suffix = int(route.id.rsplit("-", 1)[-1])
            return replace(route, observed_exit_ip=f"203.0.113.{suffix}")

    class WarmableSource(_Source):
        qualification_target_routes = 12
        qualification_concurrency = 4
        publish_qualification_progress = True
        qualification_publish_batch_size = 1
        refresh_immediately = True
        refresh_interval_seconds = 3600.0

    class Spawner:
        def __init__(self) -> None:
            self.tasks: list[asyncio.Task[None]] = []

        def create_task(self, coro, *, name: str):  # type: ignore[no-untyped-def]
            task = asyncio.create_task(coro, name=name)
            self.tasks.append(task)
            return task

    routes = tuple(
        ProxyEndpoint(
            id=f"nord_socks-{index}",
            url=f"socks5h://127.0.0.1:{19400 + index}",
            source="nord_socks",
            supports_static=True,
            supports_browser=True,
        )
        for index in range(1, 13)
    )
    source = WarmableSource("nord_socks", routes)
    runtime = EgressRuntime(
        [source],
        probe=UniqueProbe(),  # type: ignore[arg-type]
        strict_sources=False,
        startup_qualification_target_routes=5,
    )
    pool = ProxyPool(())
    runtime.attach_pool(pool)
    published_counts: list[int] = []
    runtime.bind_routes_updated(
        lambda: published_counts.append(
            pool.available_route_count(
                _policy_for_runtime("nord_socks"),
                frozenset({"browser"}),
            )
        )
    )

    startup = await runtime.start()

    assert len(startup) == 5
    assert 5 in published_counts
    assert max(published_counts) == 5
    assert len(pool.endpoints_for("browser")) == 5

    spawner = Spawner()
    await runtime.start_refresh_tasks(spawner)  # type: ignore[arg-type]

    async def warmed() -> None:
        while len(pool.endpoints_for("browser")) < 12:
            await asyncio.sleep(0)

    await asyncio.wait_for(warmed(), timeout=0.5)
    assert len(pool.endpoints_for("browser")) == 12
    assert 6 in published_counts

    for task in spawner.tasks:
        task.cancel()
    await asyncio.gather(*spawner.tasks, return_exceptions=True)
    await runtime.close()


@pytest.mark.asyncio
async def test_capacity_spawner_warms_refreshable_source_immediately_after_bootstrap_snapshot() -> None:
    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()

    class UniqueProbe:
        async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
            suffix = int(route.id.rsplit("-", 1)[-1])
            return replace(route, observed_exit_ip=f"203.0.113.{suffix}")

    class WarmableSource(_Source):
        qualification_target_routes = 12
        qualification_concurrency = 4
        refresh_immediately = True
        refresh_interval_seconds = 3600.0

        async def refresh(self) -> tuple[ProxyEndpoint, ...]:
            refresh_started.set()
            await release_refresh.wait()
            return self.routes

    class Spawner:
        def __init__(self) -> None:
            self.tasks: list[asyncio.Task[None]] = []

        def create_task(self, coro, *, name: str):  # type: ignore[no-untyped-def]
            task = asyncio.create_task(coro, name=name)
            self.tasks.append(task)
            return task

    routes = tuple(
        ProxyEndpoint(
            id=f"nord_socks-{index}",
            url=f"socks5h://127.0.0.1:{19500 + index}",
            source="nord_socks",
            supports_static=True,
            supports_browser=True,
        )
        for index in range(1, 13)
    )
    source = WarmableSource("nord_socks", routes)
    runtime = EgressRuntime(
        [source],
        probe=UniqueProbe(),  # type: ignore[arg-type]
        strict_sources=False,
        startup_qualification_target_routes=5,
    )
    pool = ProxyPool(())
    runtime.attach_pool(pool)
    spawner = Spawner()

    await runtime.start_capacity_tasks(spawner)  # type: ignore[arg-type]
    startup = await runtime.start()

    assert len(startup) == 5
    assert len(pool.endpoints_for("browser")) == 5
    await asyncio.wait_for(refresh_started.wait(), timeout=0.5)

    release_refresh.set()

    async def warmed() -> None:
        while len(pool.endpoints_for("browser")) < 12:
            await asyncio.sleep(0)

    await asyncio.wait_for(warmed(), timeout=0.5)
    assert len(pool.endpoints_for("browser")) == 12

    for task in spawner.tasks:
        task.cancel()
    await asyncio.gather(*spawner.tasks, return_exceptions=True)
    await runtime.close()


@pytest.mark.asyncio
async def test_source_warm_does_not_wait_for_sibling_in_same_startup_priority_group() -> None:
    warm_started = asyncio.Event()
    release_warm = asyncio.Event()
    slow_started = asyncio.Event()
    release_slow = asyncio.Event()

    class UniqueProbe:
        async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
            suffix = int(route.id.rsplit("-", 1)[-1])
            return replace(route, observed_exit_ip=f"203.0.113.{suffix}")

    class FastSource(_Source):
        startup_priority = 0
        qualification_target_routes = 8
        qualification_concurrency = 4
        refresh_immediately = True
        refresh_interval_seconds = 3600.0

        async def refresh(self) -> tuple[ProxyEndpoint, ...]:
            warm_started.set()
            await release_warm.wait()
            return self.routes

    class SlowSource(_Source):
        startup_priority = 0
        qualification_target_routes = 1
        qualification_concurrency = 1
        refresh_interval_seconds = 3600.0

        async def start(self) -> tuple[ProxyEndpoint, ...]:
            slow_started.set()
            await release_slow.wait()
            return self.routes

    class Spawner:
        def __init__(self) -> None:
            self.tasks: list[asyncio.Task[None]] = []

        def create_task(self, coro, *, name: str):  # type: ignore[no-untyped-def]
            task = asyncio.create_task(coro, name=name)
            self.tasks.append(task)
            return task

    fast_routes = tuple(
        ProxyEndpoint(
            id=f"fast-{index}",
            url=f"socks5h://127.0.0.1:{19600 + index}",
            source="fast",
            supports_browser=True,
        )
        for index in range(1, 9)
    )
    slow_routes = (
        ProxyEndpoint(
            id="slow-20",
            url="socks5h://127.0.0.1:19700",
            source="slow",
            supports_browser=True,
        ),
    )
    runtime = EgressRuntime(
        [FastSource("fast", fast_routes), SlowSource("slow", slow_routes)],
        probe=UniqueProbe(),  # type: ignore[arg-type]
        strict_sources=False,
        startup_qualification_target_routes=5,
    )
    runtime.attach_pool(ProxyPool(()))
    spawner = Spawner()
    await runtime.start_capacity_tasks(spawner)  # type: ignore[arg-type]

    startup_task = asyncio.create_task(runtime.start())
    await asyncio.wait_for(slow_started.wait(), timeout=0.5)
    await asyncio.wait_for(warm_started.wait(), timeout=0.5)
    assert startup_task.done() is False

    release_warm.set()
    release_slow.set()
    await asyncio.wait_for(startup_task, timeout=0.5)

    for task in spawner.tasks:
        task.cancel()
    await asyncio.gather(*spawner.tasks, return_exceptions=True)
    await runtime.close()


@pytest.mark.asyncio
async def test_rotating_source_startup_stops_at_initial_qualification_target() -> None:
    class RotatingSource(_Source):
        active_route_target = 2
        serving_route_floor = 2
        qualification_target_routes = 1
        qualification_concurrency = 2

        def __init__(self) -> None:
            super().__init__(
                "nord",
                (
                    ProxyEndpoint(
                        id="nord-a",
                        url="socks5h://127.0.0.1:19310",
                        source="nord",
                        max_concurrency=1,
                        retire_after_successes=5,
                    ),
                ),
            )
            self.replaced: list[tuple[str, ...]] = []

        async def replace_routes(self, route_ids: tuple[str, ...]) -> tuple[ProxyEndpoint, ...]:
            self.replaced.append(route_ids)
            return (
                ProxyEndpoint(
                    id="nord-b",
                    url="socks5h://127.0.0.1:19311",
                    source="nord",
                    max_concurrency=1,
                    retire_after_successes=5,
                ),
            )

    source = RotatingSource()
    runtime = EgressRuntime([source], probe=_Probe(), strict_sources=False)  # type: ignore[arg-type]

    routes = await runtime.start()

    assert [route.id for route in routes] == ["nord-a"]
    assert source.replaced == []
    await runtime.close()


@pytest.mark.asyncio
async def test_rotating_candidate_qualification_stops_after_bounded_replacement_waves() -> None:
    class RejectProbe:
        async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
            raise EgressQualificationError(route.id, "unusable")

    class RotatingSource(_Source):
        active_route_target = 2
        serving_route_floor = 2
        qualification_concurrency = 1

        def __init__(self) -> None:
            super().__init__(
                "nord",
                (ProxyEndpoint(id="nord-a", url="socks5h://127.0.0.1:19315", source="nord"),),
            )
            self.replaced: list[tuple[str, ...]] = []
            self.counter = 0

        async def replace_routes(self, route_ids: tuple[str, ...]) -> tuple[ProxyEndpoint, ...]:
            self.replaced.append(route_ids)
            self.counter += 1
            return (
                ProxyEndpoint(
                    id=f"nord-r{self.counter}", url=f"socks5h://127.0.0.1:{19315 + self.counter}", source="nord"
                ),
            )

    source = RotatingSource()
    runtime = EgressRuntime([source], probe=RejectProbe(), strict_sources=False)  # type: ignore[arg-type]

    qualified = await runtime._qualify_rotating_candidates(
        source,
        source.routes,
        existing=(),
        replace_operation=source.replace_routes,
        target_routes=2,
        max_replacement_waves=2,
    )

    assert qualified == ()
    assert len(source.replaced) == 2


@pytest.mark.asyncio
async def test_rotating_source_refresh_preserves_qualified_routes_and_fills_active_target() -> None:
    class BrowserProbe:
        async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
            suffix = {"nord-a": "71", "nord-b": "72", "nord-c": "73"}[route.id]
            return replace(route, observed_exit_ip=f"203.0.113.{suffix}")

    class RotatingSource(_Source):
        active_route_target = 3
        serving_route_floor = 3
        qualification_target_routes = 1
        qualification_concurrency = 3
        publish_qualification_progress = True
        qualification_publish_batch_size = 1
        refresh_interval_seconds = 5.0

        def __init__(self) -> None:
            self._all_routes = (
                ProxyEndpoint(
                    id="nord-a",
                    url="socks5h://127.0.0.1:19320",
                    source="nord",
                    max_concurrency=1,
                    retire_after_successes=5,
                ),
                ProxyEndpoint(
                    id="nord-b",
                    url="socks5h://127.0.0.1:19321",
                    source="nord",
                    max_concurrency=1,
                    retire_after_successes=5,
                ),
                ProxyEndpoint(
                    id="nord-c",
                    url="socks5h://127.0.0.1:19322",
                    source="nord",
                    max_concurrency=1,
                    retire_after_successes=5,
                ),
            )
            super().__init__("nord", (self._all_routes[0],))
            self.replaced: list[tuple[str, ...]] = []

        async def refresh(self) -> tuple[ProxyEndpoint, ...]:
            return self._all_routes

        async def replace_routes(self, route_ids: tuple[str, ...]) -> tuple[ProxyEndpoint, ...]:
            self.replaced.append(route_ids)
            return ()

    source = RotatingSource()
    runtime = EgressRuntime(
        [source],
        probe=_Probe(),  # type: ignore[arg-type]
        browser_probe=BrowserProbe(),  # type: ignore[arg-type]
        strict_sources=False,
    )
    pool = ProxyPool(())
    runtime.attach_pool(pool)
    startup = await runtime.start()
    assert [route.id for route in startup] == ["nord-a"]
    published_counts: list[int] = []
    runtime.bind_routes_updated(lambda: published_counts.append(len(pool.endpoints_for("browser"))))

    refreshed = await runtime.refresh_source("nord")

    assert refreshed is True
    assert {route.id for route in pool.endpoints_for("browser")} == {"nord-a", "nord-b", "nord-c"}
    assert 2 in published_counts
    assert 3 in published_counts
    assert source.replaced == []
    await runtime.close()


@pytest.mark.asyncio
async def test_capacity_tasks_start_only_early_refresh_sources_and_are_not_duplicated() -> None:
    class EarlySource(_Source):
        refresh_interval_seconds = 5.0
        refresh_immediately = True
        refresh_during_start = True

        async def refresh(self) -> tuple[ProxyEndpoint, ...]:
            return ()

    class NormalSource(_Source):
        refresh_interval_seconds = 5.0

        async def refresh(self) -> tuple[ProxyEndpoint, ...]:
            return ()

    class Spawner:
        def __init__(self) -> None:
            self.names: list[str] = []
            self.tasks: list[asyncio.Task[None]] = []

        def create_task(self, coro, *, name: str):  # type: ignore[no-untyped-def]
            self.names.append(name)
            task = asyncio.create_task(coro, name=name)
            self.tasks.append(task)
            return task

    runtime = EgressRuntime(
        [EarlySource("early", ()), NormalSource("normal", ())],
        probe=_Probe(),  # type: ignore[arg-type]
        strict_sources=False,
    )
    spawner = Spawner()

    await runtime.start_capacity_tasks(spawner)  # type: ignore[arg-type]
    await runtime.start_refresh_tasks(spawner)  # type: ignore[arg-type]

    assert spawner.names.count("egress-refresh-early") == 1
    assert spawner.names.count("egress-refresh-normal") == 1
    for task in spawner.tasks:
        task.cancel()
    await asyncio.gather(*spawner.tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_post_bootstrap_warm_does_not_duplicate_early_refresh_source() -> None:
    release_refresh = asyncio.Event()

    class EarlySource(_Source):
        active_route_target = 2
        qualification_target_routes = 1
        refresh_interval_seconds = 3600.0
        refresh_immediately = True
        refresh_during_start = True

        async def refresh(self) -> tuple[ProxyEndpoint, ...]:
            await release_refresh.wait()
            return self.routes

    class Spawner:
        def __init__(self) -> None:
            self.names: list[str] = []
            self.tasks: list[asyncio.Task[None]] = []

        def create_task(self, coro, *, name: str):  # type: ignore[no-untyped-def]
            self.names.append(name)
            task = asyncio.create_task(coro, name=name)
            self.tasks.append(task)
            return task

    source = EarlySource(
        "early",
        (
            ProxyEndpoint(
                id="early-1",
                url="socks5h://127.0.0.1:19801",
                source="early",
                supports_browser=True,
            ),
        ),
    )
    runtime = EgressRuntime(
        [source],
        probe=_Probe(),  # type: ignore[arg-type]
        strict_sources=False,
        startup_qualification_target_routes=1,
    )
    runtime.attach_pool(ProxyPool(()))
    spawner = Spawner()

    await runtime.start_capacity_tasks(spawner)  # type: ignore[arg-type]
    await runtime.start()

    assert spawner.names.count("egress-refresh-early") == 1
    assert spawner.names.count("egress-warm-early") == 0

    release_refresh.set()
    for task in spawner.tasks:
        task.cancel()
    await asyncio.gather(*spawner.tasks, return_exceptions=True)
    await runtime.close()


def test_runtime_uses_typed_replaceable_source_contract() -> None:
    from pathlib import Path

    from jobili.egress.models import ReplaceableEgressSource

    assert ReplaceableEgressSource is not None
    runtime_source = Path("src/jobili/egress/runtime.py").read_text(encoding="utf-8")
    assert 'getattr(source, "replace_routes"' not in runtime_source


@pytest.mark.asyncio
async def test_proxy_only_bootstrap_fails_closed_before_remote_sources() -> None:
    from jobili.egress.bootstrap import ProxyBootstrapUnavailable, require_bootstrap_seed

    remote_calls = 0

    class RemoteSource(_Source):
        requires_routed_http = True

        async def start(self) -> tuple[ProxyEndpoint, ...]:
            return ()

        async def start_remote(self) -> tuple[ProxyEndpoint, ...]:
            nonlocal remote_calls
            remote_calls += 1
            return self.routes

    source = RemoteSource("remote", (_route("remote-a", "remote"),))
    runtime = EgressRuntime([source], probe=_Probe(), strict_sources=False)  # type: ignore[arg-type]
    pool = ProxyPool(())
    runtime.attach_pool(pool)

    await runtime.start()
    with pytest.raises(ProxyBootstrapUnavailable):
        require_bootstrap_seed(pool)

    assert remote_calls == 0
    await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("source_name", ["manual", "tor", "warp", "public"])
async def test_local_seed_sources_publish_generic_static_capability(source_name: str) -> None:
    from jobili.egress.bootstrap import GENERIC_STATIC

    source = _Source(source_name, (_route(f"{source_name}-seed", source_name),))
    runtime = EgressRuntime([source], probe=_Probe(), strict_sources=False)  # type: ignore[arg-type]
    pool = ProxyPool(())
    runtime.attach_pool(pool)

    await runtime.start()

    from jobili.egress.qualification import RouteQualificationRuntime

    class GenericProbe:
        async def qualify(self, _route: ProxyEndpoint) -> float:
            return 1.0

    qualification = RouteQualificationRuntime(
        pool,
        {GENERIC_STATIC: GenericProbe()},
        ttl_seconds=900,
        reputation_cooldown_seconds=300,
        concurrency=8,
        warm_target=64,
    )
    await qualification.ensure_warm(GENERIC_STATIC)
    assert pool.available_capability_exit_count(GENERIC_STATIC) == 1
    await qualification.close()
    await runtime.close()


@pytest.mark.asyncio
async def test_phase_b_remote_source_is_not_capped_by_startup_qualification_target() -> None:
    from jobili.proxy import EgressRouter
    from jobili.transport.http import HttpTransport

    routes = tuple(
        ProxyEndpoint(
            id=f"public-{index}",
            url=f"http://127.0.0.1:{26000 + index}",
            source="public",
            observed_exit_ip=f"198.51.100.{10 + index}",
            rps=100,
        )
        for index in range(8)
    )

    class RemoteSource(_Source):
        refresh_interval_seconds = 300.0
        qualification_target_routes = 1
        active_route_target = 8

        async def start(self) -> tuple[ProxyEndpoint, ...]:
            return self.routes

        def bind_http_transport(self, _transport: HttpTransport) -> None:
            return None

        async def start_remote(self) -> tuple[ProxyEndpoint, ...]:
            return self.routes

    class DistinctProbe:
        async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
            return route

        async def close(self) -> None:
            return None

    source = RemoteSource("public", routes)
    runtime = EgressRuntime(
        [source],
        probe=DistinctProbe(),
        strict_sources=False,
        startup_qualification_target_routes=5,
    )  # type: ignore[arg-type]
    pool = ProxyPool(())
    runtime.attach_pool(pool)
    transport = HttpTransport(router=EgressRouter(pool))

    initial = await runtime.start()
    assert len(initial) == 1  # serving/bootstrap floor, not steady-state target

    expanded = await runtime.start_remote_sources(transport)
    assert len(expanded) == 8
    assert len(pool.endpoints_for("static")) == 8

    await transport.close()
    await runtime.close()


@pytest.mark.asyncio
async def test_phase_b_remote_sources_start_concurrently_and_publish_independently() -> None:
    from jobili.proxy import EgressRouter
    from jobili.transport.http import HttpTransport

    both_started = asyncio.Event()
    release_first = asyncio.Event()
    started: set[str] = set()

    class RemoteSource(_Source):
        qualification_target_routes = 1

        def bind_http_transport(self, _transport: HttpTransport) -> None:
            return None

        async def start(self) -> tuple[ProxyEndpoint, ...]:
            return ()

        async def start_remote(self) -> tuple[ProxyEndpoint, ...]:
            started.add(self.source)
            if len(started) == 2:
                both_started.set()
            if self.source == "first":
                await release_first.wait()
            return self.routes

    first = RemoteSource("first", (_route("first-remote", "first"),))
    second = RemoteSource("second", (_route("second-remote", "second"),))
    runtime = EgressRuntime([first, second], probe=_Probe(), strict_sources=False)  # type: ignore[arg-type]
    pool = ProxyPool(())
    runtime.attach_pool(pool)
    transport = HttpTransport(router=EgressRouter(pool))

    start_task = asyncio.create_task(runtime.start_remote_sources(transport))
    await asyncio.wait_for(both_started.wait(), timeout=0.5)

    # The fast source publishes while the first remote source is still blocked.
    async with asyncio.timeout(0.5):
        while not pool.endpoints_for("static"):
            await asyncio.sleep(0)
    assert tuple(route.id for route in pool.endpoints_for("static")) == ("second-remote",)

    release_first.set()
    expanded = await asyncio.wait_for(start_task, timeout=0.5)
    assert {route.id for route in expanded} == {"first-remote", "second-remote"}

    await transport.close()
    await runtime.close()


@pytest.mark.asyncio
async def test_routed_httpx_client_does_not_double_decode_transport_body() -> None:
    from jobili.egress.bootstrap import RoutedHttpxClient
    from jobili.transport.models import HttpResponse

    class DecodedTransport:
        async def request(self, *_args: object, **_kwargs: object) -> HttpResponse:
            return HttpResponse(
                request_url="https://example.test/feed",
                final_url="https://example.test/feed",
                status_code=200,
                headers={
                    "content-encoding": "gzip",
                    "content-length": "999",
                    "etag": '"feed-v1"',
                },
                history=(),
                body=b"198.51.100.10:8080\n",
                elapsed_seconds=0.01,
                route_id="seed-proxy",
            )

    client = RoutedHttpxClient(DecodedTransport())  # type: ignore[arg-type]
    response = await client.get("https://example.test/feed")

    assert response.text == "198.51.100.10:8080\n"
    assert response.headers["etag"] == '"feed-v1"'
    assert "content-encoding" not in response.headers
    assert response.headers["content-length"] == str(len(response.content))


@pytest.mark.asyncio
async def test_routed_httpx_client_forwards_explicit_response_body_budget() -> None:
    from jobili.egress.bootstrap import RoutedHttpxClient
    from jobili.transport.models import HttpRequest, HttpResponse

    seen: list[HttpRequest] = []

    class RecordingTransport:
        async def request(self, request: HttpRequest, **_kwargs: object) -> HttpResponse:
            seen.append(request)
            return HttpResponse(
                request_url=request.url,
                final_url=request.url,
                status_code=200,
                headers={},
                history=(),
                body=b"artifact",
                elapsed_seconds=0.01,
                route_id="seed-proxy",
            )

    client = RoutedHttpxClient(RecordingTransport())  # type: ignore[arg-type]
    await client.get("https://example.test/artifact", max_response_bytes=64 * 1024 * 1024)

    assert seen[0].max_response_bytes == 64 * 1024 * 1024
