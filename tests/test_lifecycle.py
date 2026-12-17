from __future__ import annotations

import asyncio
import os

import pytest
from fastmcp import FastMCP

import jobili.runtime as runtime_module
from jobili.config import Settings
from jobili.lifecycle import create_app_lifespan
from jobili.runtime import ServiceReadiness, configure_browseroxide_process_state


class _LifecycleQualificationRuntime:
    def __init__(self, *_args: object, **_kwargs: object) -> None:
        return None

    def notify_routes_changed(self) -> None:
        return None

    async def start(self) -> None:
        return None

    async def ensure_warm(self, *_args: object, **_kwargs: object) -> None:
        return None

    async def close(self) -> None:
        return None


@pytest.fixture(autouse=True)
def _isolate_lifecycle_from_qualification_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime_module, "RouteQualificationRuntime", _LifecycleQualificationRuntime)
    monkeypatch.setattr(runtime_module, "require_bootstrap_seed", lambda _pool: None)


@pytest.mark.asyncio
async def test_service_readiness_recovers_when_route_capability_recovers() -> None:
    route_available = False
    readiness = ServiceReadiness()
    readiness.bind_route_check(lambda: route_available)
    readiness.mark_degraded("routes unavailable")

    assert readiness.ready is False

    route_available = True

    assert readiness.ready is True
    await readiness.wait_until_ready()


@pytest.mark.asyncio
async def test_app_lifespan_yields_without_waiting_for_egress_qualification(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    egress_started = asyncio.Event()
    allow_egress_finish = asyncio.Event()
    route_available = False
    closed: list[str] = []

    class FakeRuntime:
        def __init__(self) -> None:
            self._routes_updated = lambda: None

        @classmethod
        def from_settings(cls, *_args: object, **_kwargs: object) -> FakeRuntime:
            return cls()

        async def start(self) -> tuple[object, ...]:
            nonlocal route_available
            egress_started.set()
            route_available = True
            self._routes_updated()
            await allow_egress_finish.wait()
            return ()

        def attach_pool(self, _pool: object) -> None:
            return None

        def bind_routes_updated(self, callback) -> None:
            self._routes_updated = callback

        def bind_route_retirement_observer(self, _callback) -> None:
            return None

        async def start_retirement_task(self, _tasks: object) -> None:
            return None

        async def start_capacity_tasks(self, _tasks: object) -> None:
            return None

        async def start_remote_sources(self, _transport: object) -> tuple[object, ...]:
            return ()

        async def start_refresh_tasks(self, _tasks: object) -> None:
            return None

        async def close(self) -> None:
            closed.append("egress")

    class FakePool:
        def __init__(self, _routes: object = (), **_kwargs: object) -> None:
            return None

        def register_requirement(self, _requirement: object) -> None:
            return None

        exit_budgets_dirty = False

        def import_exit_budgets(self, _rows: object, *, wall_now: float) -> int:
            return 0

        def export_exit_budgets(self, *, wall_now: float) -> tuple[()]:
            return ()

        def can_bind(self, _policy: object, _modes: frozenset[str]) -> bool:
            return route_available

        def available_exit_count(self, _policy: object, _modes: frozenset[str]) -> int:
            return 7 if route_available else 0

        def available_capability_exit_count(self, capability: object) -> int:
            del capability
            return 7 if route_available else 0

    class FakeBrowser:
        async def retire_route_session(self, route_id: str) -> None:
            del route_id

        async def close(self) -> None:
            closed.append("browser")

    class FakeTransport:
        def __init__(self, *, router: object, **_options: object) -> None:
            assert router is not None

        async def close(self) -> None:
            closed.append("transport")

    search_cache_kwargs: dict[str, object] = {}

    class FakeSearchCache:
        def __init__(self, **kwargs: object) -> None:
            search_cache_kwargs.update(kwargs)

        async def close(self) -> None:
            closed.append("cache")

    async def fake_get_store() -> object:
        return object()

    async def fake_close_store() -> None:
        closed.append("store")

    async def fake_prune(*_args: object, **_kwargs: object) -> None:
        return None

    configured = Settings(
        _env_file=None,
        jobili_data_path=tmp_path / "store.json",
        jobili_eluta_enabled=True,
        jobili_search_cache_ttl_seconds=45,
        jobili_search_cache_maxsize=77,
    )
    monkeypatch.setattr(runtime_module, "settings", configured)
    monkeypatch.setattr(runtime_module, "EgressRuntime", FakeRuntime)
    monkeypatch.setattr(runtime_module, "ProxyPool", FakePool)
    monkeypatch.setattr(runtime_module, "BrowserOxideClient", FakeBrowser)
    monkeypatch.setattr(runtime_module, "HttpTransport", FakeTransport)
    monkeypatch.setattr(runtime_module, "SearchResultCache", FakeSearchCache)
    monkeypatch.setattr(runtime_module, "get_store", fake_get_store)
    monkeypatch.setattr(runtime_module, "close_store", fake_close_store)
    monkeypatch.setattr(runtime_module, "_run_stale_job_prune", fake_prune)
    monkeypatch.setattr(runtime_module, "configure_browseroxide_process_state", lambda: None)

    manager = create_app_lifespan(ServiceReadiness())(FastMCP("non-blocking-startup"))
    try:
        async with asyncio.timeout(0.25):
            context = await manager.__aenter__()
        runtime = context["runtime"]
        assert isinstance(runtime, runtime_module.JobiliRuntime)
        async with asyncio.timeout(0.25):
            await egress_started.wait()
            await runtime.readiness.wait_until_ready()
        assert allow_egress_finish.is_set() is False
        assert search_cache_kwargs["ttl_seconds"] == 45.0
        assert search_cache_kwargs["maxsize"] == 77
    finally:
        async with asyncio.timeout(0.25):
            await manager.__aexit__(None, None, None)
    assert closed == ["egress", "browser", "cache", "transport", "store"]


@pytest.mark.asyncio
async def test_app_lifespan_closes_egress_and_browser_while_bootstrap_cancellation_is_still_draining(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    egress_closed = asyncio.Event()
    browser_closed = asyncio.Event()

    class FakeRuntime:
        @classmethod
        def from_settings(cls, *_args: object, **_kwargs: object) -> FakeRuntime:
            return cls()

        async def start(self) -> tuple[object, ...]:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await egress_closed.wait()
                await browser_closed.wait()
                raise

        def attach_pool(self, _pool: object) -> None:
            return None

        def bind_routes_updated(self, _callback) -> None:
            return None

        def bind_route_retirement_observer(self, _callback) -> None:
            return None

        async def start_retirement_task(self, _tasks: object) -> None:
            return None

        async def start_capacity_tasks(self, _tasks: object) -> None:
            return None

        async def start_remote_sources(self, _transport: object) -> tuple[object, ...]:
            return ()

        async def start_refresh_tasks(self, _tasks: object) -> None:
            return None

        async def close(self) -> None:
            egress_closed.set()

    class FakePool:
        def __init__(self, _routes: object = (), **_kwargs: object) -> None:
            return None

        def register_requirement(self, _requirement: object) -> None:
            return None

        exit_budgets_dirty = False

        def import_exit_budgets(self, _rows: object, *, wall_now: float) -> int:
            return 0

        def export_exit_budgets(self, *, wall_now: float) -> tuple[()]:
            return ()

        def can_bind(self, _policy: object, _modes: frozenset[str]) -> bool:
            return True

        def available_capability_exit_count(self, _capability: object) -> int:
            return 5

    class FakeBrowser:
        async def retire_route_session(self, route_id: str) -> None:
            del route_id

        async def close(self) -> None:
            browser_closed.set()

    class FakeTransport:
        def __init__(self, *, router: object, **_options: object) -> None:
            assert router is not None

        async def close(self) -> None:
            return None

    class FakeSearchCache:
        def __init__(self, **_kwargs: object) -> None:
            return None

        async def close(self) -> None:
            return None

    async def fake_get_store() -> object:
        return object()

    async def fake_close_store() -> None:
        return None

    async def fake_prune(*_args: object, **_kwargs: object) -> None:
        return None

    configured = Settings(
        _env_file=None,
        jobili_data_path=tmp_path / "store.json",
        jobili_eluta_enabled=False,
    )
    monkeypatch.setattr(runtime_module, "settings", configured)
    monkeypatch.setattr(runtime_module, "EgressRuntime", FakeRuntime)
    monkeypatch.setattr(runtime_module, "ProxyPool", FakePool)
    monkeypatch.setattr(runtime_module, "BrowserOxideClient", FakeBrowser)
    monkeypatch.setattr(runtime_module, "HttpTransport", FakeTransport)
    monkeypatch.setattr(runtime_module, "SearchResultCache", FakeSearchCache)
    monkeypatch.setattr(runtime_module, "get_store", fake_get_store)
    monkeypatch.setattr(runtime_module, "close_store", fake_close_store)
    monkeypatch.setattr(runtime_module, "_run_stale_job_prune", fake_prune)
    monkeypatch.setattr(runtime_module, "configure_browseroxide_process_state", lambda: None)

    manager = create_app_lifespan(ServiceReadiness())(FastMCP("shutdown-order"))
    await manager.__aenter__()
    await asyncio.sleep(0)

    async with asyncio.timeout(0.5):
        await manager.__aexit__(None, None, None)

    assert egress_closed.is_set()
    assert browser_closed.is_set()


@pytest.mark.asyncio
async def test_app_lifespan_attempts_all_resource_closes_when_one_close_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    closed: list[str] = []

    class FakeRuntime:
        @classmethod
        def from_settings(cls, *_args: object, **_kwargs: object) -> FakeRuntime:
            return cls()

        async def start(self) -> tuple[object, ...]:
            return ()

        def attach_pool(self, _pool: object) -> None:
            return None

        def bind_routes_updated(self, _callback) -> None:
            return None

        def bind_route_retirement_observer(self, _callback) -> None:
            return None

        async def start_retirement_task(self, _tasks: object) -> None:
            return None

        async def start_capacity_tasks(self, _tasks: object) -> None:
            return None

        async def start_remote_sources(self, _transport: object) -> tuple[object, ...]:
            return ()

        async def start_refresh_tasks(self, _tasks: object) -> None:
            return None

        async def close(self) -> None:
            closed.append("egress")

    class FakePool:
        def __init__(self, _routes: object = (), **_kwargs: object) -> None:
            return None

        def register_requirement(self, _requirement: object) -> None:
            return None

        exit_budgets_dirty = False

        def import_exit_budgets(self, _rows: object, *, wall_now: float) -> int:
            return 0

        def export_exit_budgets(self, *, wall_now: float) -> tuple[()]:
            return ()

        def can_bind(self, _policy: object, _modes: frozenset[str]) -> bool:
            return True

        def available_capability_exit_count(self, _capability: object) -> int:
            return 5

    class FakeBrowser:
        async def retire_route_session(self, route_id: str) -> None:
            del route_id

        async def close(self) -> None:
            closed.append("browser")

    class FakeTransport:
        def __init__(self, *, router: object, **_options: object) -> None:
            assert router is not None

        async def close(self) -> None:
            closed.append("transport")

    class FailingSearchCache:
        def __init__(self, **_kwargs: object) -> None:
            return None

        async def close(self) -> None:
            closed.append("cache")
            raise RuntimeError("cache close failed")

    async def fake_get_store() -> object:
        return object()

    async def fake_close_store() -> None:
        closed.append("store")

    async def fake_prune(*_args: object, **_kwargs: object) -> None:
        return None

    configured = Settings(
        _env_file=None,
        jobili_data_path=tmp_path / "store.json",
        jobili_eluta_enabled=False,
    )
    monkeypatch.setattr(runtime_module, "settings", configured)
    monkeypatch.setattr(runtime_module, "EgressRuntime", FakeRuntime)
    monkeypatch.setattr(runtime_module, "ProxyPool", FakePool)
    monkeypatch.setattr(runtime_module, "BrowserOxideClient", FakeBrowser)
    monkeypatch.setattr(runtime_module, "HttpTransport", FakeTransport)
    monkeypatch.setattr(runtime_module, "SearchResultCache", FailingSearchCache)
    monkeypatch.setattr(runtime_module, "get_store", fake_get_store)
    monkeypatch.setattr(runtime_module, "close_store", fake_close_store)
    monkeypatch.setattr(runtime_module, "_run_stale_job_prune", fake_prune)
    monkeypatch.setattr(runtime_module, "configure_browseroxide_process_state", lambda: None)

    manager = create_app_lifespan(ServiceReadiness())(FastMCP("close-all-resources"))
    await manager.__aenter__()
    await manager.__aexit__(None, None, None)

    assert "egress" in closed
    assert "cache" in closed
    assert "browser" in closed
    assert "transport" in closed
    assert closed[-1] == "store"


def test_browseroxide_process_state_disables_all_shared_navigation_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (
        "BROWSER_OXIDE_NO_SHARED_COOKIES",
        "BROWSER_OXIDE_NO_SHARED_SESSION",
        "BROWSER_OXIDE_NO_SHARED_ACCEPT_CH",
        "BROWSER_OXIDE_NAV_BUDGET_MS",
        "BROWSER_OXIDE_USE_SNAPSHOT",
        "BROWSER_OXIDE_PROXY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(runtime_module.settings, "jobili_browser_attempt_budget_seconds", 4.0)

    configure_browseroxide_process_state()

    assert os.environ["BROWSER_OXIDE_NO_SHARED_COOKIES"] == "1"
    assert os.environ["BROWSER_OXIDE_NO_SHARED_SESSION"] == "1"
    assert os.environ["BROWSER_OXIDE_NO_SHARED_ACCEPT_CH"] == "1"
    assert os.environ["BROWSER_OXIDE_NAV_BUDGET_MS"] == "4000"
    assert "BROWSER_OXIDE_USE_SNAPSHOT" not in os.environ
    assert "BROWSER_OXIDE_PROXY" not in os.environ


def test_browseroxide_process_state_rejects_ambient_global_proxy_without_leaking_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "proxy-password-must-not-leak"
    monkeypatch.setenv("BROWSER_OXIDE_PROXY", f"socks5h://user:{secret}@127.0.0.1:19050")

    with pytest.raises(ValueError, match="BROWSER_OXIDE_PROXY") as exc_info:
        configure_browseroxide_process_state()

    assert secret not in str(exc_info.value)


def test_browseroxide_process_state_forces_snapshot_back_to_documented_off_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BROWSER_OXIDE_PROXY", raising=False)
    monkeypatch.setenv("BROWSER_OXIDE_USE_SNAPSHOT", "1")

    configure_browseroxide_process_state()

    assert "BROWSER_OXIDE_USE_SNAPSHOT" not in os.environ


@pytest.mark.asyncio
async def test_app_lifespan_builds_local_runtime_then_bootstraps_egress_in_background(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    events: list[str] = []
    bind_checks: list[frozenset[str]] = []

    class FakeRuntime:
        @classmethod
        def from_settings(
            cls,
            configured: Settings | None = None,
            **kwargs: object,
        ) -> FakeRuntime:
            assert configured is runtime_module.settings
            assert "browser_probe" not in kwargs
            events.append("egress-construct")
            return cls()

        async def start(self) -> tuple[object, ...]:
            events.append("egress-start")
            return ()

        def attach_pool(self, _pool: object) -> None:
            events.append("egress-attach")

        def bind_routes_updated(self, _callback) -> None:
            return None

        def bind_route_retirement_observer(self, _callback) -> None:
            return None

        async def start_retirement_task(self, _tasks: object) -> None:
            return None

        async def start_capacity_tasks(self, _tasks: object) -> None:
            return None

        async def start_remote_sources(self, _transport: object) -> tuple[object, ...]:
            return ()

        async def start_refresh_tasks(self, _tasks: object) -> None:
            events.append("egress-refresh")

        async def close(self) -> None:
            events.append("egress-close")

    class FakePool:
        def __init__(self, _routes: object = (), **_kwargs: object) -> None:
            events.append("pool")

        def register_requirement(self, _requirement: object) -> None:
            return None

        exit_budgets_dirty = False

        def import_exit_budgets(self, _rows: object, *, wall_now: float) -> int:
            return 0

        def export_exit_budgets(self, *, wall_now: float) -> tuple[()]:
            return ()

        @classmethod
        def from_settings(cls) -> FakePool:
            events.append("legacy-pool-from-settings")
            return cls()

        def can_bind(self, _policy: object, modes: frozenset[str]) -> bool:
            bind_checks.append(modes)
            return True

        def available_exit_count(self, _policy: object, _modes: frozenset[str]) -> int:
            return 7

        def available_capability_exit_count(self, capability: object) -> int:
            del capability
            return 7

        async def reconcile_source(self, _source: str, _routes: object) -> None:
            events.append("pool-reconcile")

    class FakeBrowser:
        async def retire_route_session(self, route_id: str) -> None:
            del route_id

        def __init__(self) -> None:
            events.append("browser")

        async def close(self) -> None:
            events.append("browser-close")

    class FakeTransport:
        def __init__(self, *, router: object, **_options: object) -> None:
            assert router is not None
            events.append("transport")

        async def close(self) -> None:
            events.append("transport-close")

    class FakeSearchCache:
        def __init__(self, **_kwargs: object) -> None:
            events.append("cache")

        async def close(self) -> None:
            events.append("cache-close")

    async def fake_get_store() -> object:
        events.append("store")
        return object()

    async def fake_close_store() -> None:
        events.append("store-close")

    async def fake_prune(*_args: object, **_kwargs: object) -> None:
        events.append("prune")

    def fake_configure_browseroxide_process_state() -> None:
        events.append("browser-state")

    configured = Settings(
        _env_file=None,
        jobili_data_path=tmp_path / "store.json",
        jobili_eluta_enabled=True,
    )
    monkeypatch.setattr(runtime_module, "settings", configured)
    monkeypatch.setattr(runtime_module, "EgressRuntime", FakeRuntime, raising=False)
    monkeypatch.setattr(runtime_module, "ProxyPool", FakePool)
    monkeypatch.setattr(runtime_module, "BrowserOxideClient", FakeBrowser)
    monkeypatch.setattr(runtime_module, "HttpTransport", FakeTransport)
    monkeypatch.setattr(runtime_module, "SearchResultCache", FakeSearchCache)
    monkeypatch.setattr(runtime_module, "get_store", fake_get_store)
    monkeypatch.setattr(runtime_module, "close_store", fake_close_store)
    monkeypatch.setattr(runtime_module, "_run_stale_job_prune", fake_prune)
    monkeypatch.setattr(
        runtime_module,
        "configure_browseroxide_process_state",
        fake_configure_browseroxide_process_state,
    )

    readiness = ServiceReadiness()
    async with create_app_lifespan(readiness)(FastMCP("lifecycle-test")) as context:
        runtime = context["runtime"]
        assert isinstance(runtime, runtime_module.JobiliRuntime)
        assert runtime.egress_runtime.__class__ is FakeRuntime
        assert isinstance(runtime.proxy_pool, FakePool)
        assert events[:8] == [
            "store",
            "browser-state",
            "browser",
            "egress-construct",
            "pool",
            "egress-attach",
            "transport",
            "cache",
        ]
        await asyncio.sleep(0)
        assert "egress-start" in events
        assert "egress-refresh" in events
        assert "prune" in events
        assert readiness.ready is True
        assert bind_checks == []  # capability readiness no longer uses legacy policy binding

    assert "legacy-pool-from-settings" not in events
    assert events.index("egress-close") < events.index("browser-close")
    assert events.index("egress-close") < events.index("transport-close")
    assert events[-1] == "store-close"


@pytest.mark.asyncio
async def test_app_lifespan_reports_degraded_readiness_when_egress_bootstrap_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    class FakeRuntime:
        @classmethod
        def from_settings(
            cls,
            _configured: Settings | None = None,
            **_kwargs: object,
        ) -> FakeRuntime:
            return cls()

        async def start(self) -> tuple[object, ...]:
            events.append("egress-start")
            raise RuntimeError("startup failed")

        def attach_pool(self, _pool: object) -> None:
            events.append("egress-attach")

        def bind_routes_updated(self, _callback) -> None:
            return None

        def bind_route_retirement_observer(self, _callback) -> None:
            return None

        async def start_retirement_task(self, _tasks: object) -> None:
            return None

        async def start_capacity_tasks(self, _tasks: object) -> None:
            return None

        async def start_remote_sources(self, _transport: object) -> tuple[object, ...]:
            return ()

        async def start_refresh_tasks(self, _tasks: object) -> None:
            pytest.fail("refresh tasks must not start after failed bootstrap")

        async def close(self) -> None:
            events.append("egress-close")

    async def fake_get_store() -> object:
        events.append("store")
        return object()

    async def fake_close_store() -> None:
        events.append("store-close")

    async def fake_prune(*_args: object, **_kwargs: object) -> None:
        events.append("prune")

    class FakeBrowser:
        async def retire_route_session(self, route_id: str) -> None:
            del route_id

        async def close(self) -> None:
            events.append("browser-close")

    class FakeTransport:
        def __init__(self, *, router: object, **_options: object) -> None:
            return None

        async def close(self) -> None:
            events.append("transport-close")

    class FakeSearchCache:
        def __init__(self, **_kwargs: object) -> None:
            return None

        async def close(self) -> None:
            events.append("cache-close")

    class FakePool:
        def __init__(self, _routes: object = (), **_kwargs: object) -> None:
            return None

        def register_requirement(self, _requirement: object) -> None:
            return None

        exit_budgets_dirty = False

        def import_exit_budgets(self, _rows: object, *, wall_now: float) -> int:
            return 0

        def export_exit_budgets(self, *, wall_now: float) -> tuple[()]:
            return ()

        def can_bind(self, _policy: object, _modes: frozenset[str]) -> bool:
            return False

        def available_capability_exit_count(self, capability: object) -> int:
            del capability
            return 0

    monkeypatch.setattr(runtime_module, "EgressRuntime", FakeRuntime)
    monkeypatch.setattr(runtime_module, "BrowserOxideClient", FakeBrowser)
    monkeypatch.setattr(runtime_module, "HttpTransport", FakeTransport)
    monkeypatch.setattr(runtime_module, "SearchResultCache", FakeSearchCache)
    monkeypatch.setattr(runtime_module, "ProxyPool", FakePool)
    monkeypatch.setattr(runtime_module, "get_store", fake_get_store)
    monkeypatch.setattr(runtime_module, "close_store", fake_close_store)
    monkeypatch.setattr(runtime_module, "_run_stale_job_prune", fake_prune)
    monkeypatch.setattr(runtime_module, "configure_browseroxide_process_state", lambda: None)
    monkeypatch.setattr(runtime_module.settings, "jobili_eluta_enabled", True)

    readiness = ServiceReadiness()
    async with create_app_lifespan(readiness)(FastMCP("startup-failure")):
        await asyncio.sleep(0)
        assert readiness.state == "degraded"
        assert readiness.ready is False

    assert "egress-start" in events
    assert events[-1] == "store-close"


def test_enabled_provider_routes_use_capability_qualified_unique_exit_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    class Pool:
        def __init__(self, static_exits: int, browser_exits: int) -> None:
            self.static_exits = static_exits
            self.browser_exits = browser_exits

        def available_capability_exit_count(self, capability: object) -> int:
            from jobili.retrieval.plan import active_plan

            full_detail = active_plan().eluta_full_detail_capability
            return self.browser_exits if capability == full_detail else self.static_exits

    monkeypatch.setattr(runtime_module.settings, "jobili_eluta_enabled", True)
    monkeypatch.setattr(runtime_module.settings, "jobili_nord_egress_enabled", True)
    monkeypatch.setattr(runtime_module.settings, "jobili_egress_startup_ready_exit_count", 5)

    runtime = SimpleNamespace(proxy_pool=Pool(4, 1))
    assert runtime_module._enabled_provider_routes_ready(runtime) is False

    runtime.proxy_pool.static_exits = 5
    assert runtime_module._enabled_provider_routes_ready(runtime) is True

    runtime.proxy_pool.browser_exits = 0
    assert runtime_module._enabled_provider_routes_ready(runtime) is False


def test_enabled_provider_routes_never_fall_back_to_direct_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    class Pool:
        def available_capability_exit_count(self, _capability: object) -> int:
            return 0

    monkeypatch.setattr(runtime_module.settings, "jobili_eluta_enabled", True)
    monkeypatch.setattr(runtime_module.settings, "jobili_nord_egress_enabled", False)
    monkeypatch.setattr(runtime_module.settings, "jobili_tor_egress_enabled", False)
    monkeypatch.setattr(runtime_module.settings, "jobili_warp_egress_enabled", False)
    monkeypatch.setattr(runtime_module.settings, "jobili_public_proxy_enabled", False)

    runtime = SimpleNamespace(proxy_pool=Pool())
    assert runtime_module._enabled_provider_routes_ready(runtime) is False


def test_capability_readiness_matrix_and_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from jobili.egress.qualification import ELUTA_STATIC, GENERIC_STATIC
    from jobili.proxy import ProxyEndpoint, ProxyPool, QualificationRecord
    from jobili.retrieval.plan import active_plan

    ELUTA_FULL_DETAIL = active_plan().eluta_full_detail_capability

    now = 100.0
    routes = tuple(
        ProxyEndpoint(
            id=f"ready-{index}",
            url=f"socks5h://127.0.0.1:{24000 + index}",
            source="manual",
            observed_exit_ip=f"198.51.100.{80 + index}",
            rps=100,
        )
        for index in range(5)
    )
    pool = ProxyPool(routes, clock=lambda: now)
    for route in routes:
        pool._states[route.id].qualifications[GENERIC_STATIC] = QualificationRecord(0, 1000, 5)

    monkeypatch.setattr(runtime_module.settings, "jobili_eluta_enabled", True)
    monkeypatch.setattr(runtime_module.settings, "jobili_jobbank_enabled", False)
    monkeypatch.setattr(runtime_module.settings, "jobili_workbc_enabled", False)
    monkeypatch.setattr(runtime_module.settings, "jobili_egress_startup_ready_exit_count", 5)
    runtime = SimpleNamespace(proxy_pool=pool)

    assert runtime_module._enabled_provider_routes_ready(runtime) is False

    pool._states[routes[0].id].qualifications[ELUTA_STATIC] = QualificationRecord(100, 200, 7)
    pool._states[routes[0].id].qualifications[ELUTA_FULL_DETAIL] = QualificationRecord(100, 200, 8)
    assert pool.available_capability_exit_count(ELUTA_FULL_DETAIL) == 1
    assert pool.available_capability_exit_count(ELUTA_FULL_DETAIL) < 64
    assert runtime_module._enabled_provider_routes_ready(runtime) is True

    now = 201.0
    assert runtime_module._enabled_provider_routes_ready(runtime) is False

    pool._states[routes[1].id].qualifications[ELUTA_STATIC] = QualificationRecord(201, 1101, 6)
    pool._states[routes[1].id].qualifications[ELUTA_FULL_DETAIL] = QualificationRecord(201, 1101, 6)
    assert runtime_module._enabled_provider_routes_ready(runtime) is True


def test_capability_readiness_derives_all_enabled_provider_requirements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from jobili.egress.qualification import (
        ELUTA_STATIC,
        GENERIC_STATIC,
        WORKBC_STATIC,
    )
    from jobili.proxy import ProxyEndpoint, ProxyPool, QualificationRecord
    from jobili.retrieval.plan import active_plan

    ELUTA_FULL_DETAIL = active_plan().eluta_full_detail_capability
    JOBBANK_BROWSER = active_plan().jobbank_capability

    routes = tuple(
        ProxyEndpoint(
            id=f"provider-ready-{index}",
            url=f"socks5h://127.0.0.1:{24100 + index}",
            source="manual",
            observed_exit_ip=f"198.51.100.{90 + index}",
            rps=100,
        )
        for index in range(5)
    )
    pool = ProxyPool(routes, clock=lambda: 100.0)
    for route in routes:
        pool._states[route.id].qualifications[GENERIC_STATIC] = QualificationRecord(0, 1000, 5)
    for capability in (ELUTA_STATIC, ELUTA_FULL_DETAIL):
        pool._states[routes[0].id].qualifications[capability] = QualificationRecord(0, 1000, 5)

    monkeypatch.setattr(runtime_module.settings, "jobili_eluta_enabled", True)
    monkeypatch.setattr(runtime_module.settings, "jobili_jobbank_enabled", True)
    monkeypatch.setattr(runtime_module.settings, "jobili_workbc_enabled", True)
    monkeypatch.setattr(runtime_module.settings, "jobili_egress_startup_ready_exit_count", 5)
    runtime = SimpleNamespace(proxy_pool=pool)

    assert runtime_module._enabled_provider_routes_ready(runtime) is False
    pool._states[routes[1].id].qualifications[JOBBANK_BROWSER] = QualificationRecord(0, 1000, 5)
    assert runtime_module._enabled_provider_routes_ready(runtime) is False
    pool._states[routes[2].id].qualifications[WORKBC_STATIC] = QualificationRecord(0, 1000, 5)
    assert runtime_module._enabled_provider_routes_ready(runtime) is True
