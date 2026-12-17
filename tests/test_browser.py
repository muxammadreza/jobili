from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import os
import stat
import threading
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

import anyio
import pytest
import yaml

from jobili.browser.client import BrowserOxideClient, _await_native_completion
from jobili.browser.errors import BrowserTransientError
from jobili.browser.profile import BrowserProfileMaterializer
from jobili.browser.protocol import BrowserResponse
from jobili.config import settings
from jobili.proxy import ProxyEndpoint


@dataclass
class FakePage:
    url: str = "https://example.com/final"
    title: str = "Example"
    html: str = "<html><body>ok</body></html>"
    text: str = "ok"
    verdict: str = "pass"
    is_challenge: bool = False


class FakeBrowser:
    created = 0
    closed = 0
    active = 0
    peak = 0
    iterations: list[int] = []

    def __init__(self, *, profile) -> None:
        self.profile = profile
        self.page = FakePage()
        FakeBrowser.created += 1

    def __enter__(self):
        FakeBrowser.active += 1
        FakeBrowser.peak = max(FakeBrowser.peak, FakeBrowser.active)
        return self

    def __exit__(self, exc_type, exc, tb):
        del exc_type, exc, tb
        FakeBrowser.active -= 1
        FakeBrowser.closed += 1

    def navigate(self, url: str, max_iterations: int = 5, budget_ms: int | None = None):
        FakeBrowser.iterations.append(max_iterations)
        self.page.url = url + "/final"
        return self.page


@pytest.fixture(autouse=True)
def browser_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeBrowser.created = 0
    FakeBrowser.closed = 0
    FakeBrowser.active = 0
    FakeBrowser.peak = 0
    FakeBrowser.iterations = []
    monkeypatch.setattr(settings, "jobili_browser_oxide_profile_file", None)
    monkeypatch.setattr(settings, "jobili_browser_oxide_max_iterations", 7)
    monkeypatch.setattr(settings, "jobili_browser_oxide_concurrency", 2, raising=False)
    monkeypatch.setattr(settings, "jobili_browser_oxide_raise_on_challenge", True)
    monkeypatch.setattr(settings, "jobili_browser_oxide_retry_on_incomplete", False)
    monkeypatch.setattr(settings, "jobili_browser_oxide_retry_initial_seconds", 0)
    monkeypatch.setattr(settings, "jobili_browser_oxide_retry_max_seconds", 0)
    monkeypatch.setattr(settings, "jobili_browser_hot_path_retry_attempts", 1)
    monkeypatch.setattr(settings, "jobili_browser_attempt_budget_seconds", 20.0)


@pytest.mark.asyncio
async def test_navigation_uses_fresh_native_browser_and_closes_it() -> None:
    client = BrowserOxideClient(browser_factory=FakeBrowser)

    first = await client.navigate_diagnostic_direct("https://example.com/a")
    second = await client.navigate_diagnostic_direct("https://example.com/b")

    assert isinstance(first, BrowserResponse)
    assert first.final_url == "https://example.com/a/final"
    assert second.final_url == "https://example.com/b/final"
    assert first.strategy == "browser"
    assert FakeBrowser.created == 2
    assert FakeBrowser.closed == 2


@pytest.mark.asyncio
async def test_navigation_can_override_native_max_iterations() -> None:
    client = BrowserOxideClient(browser_factory=FakeBrowser)

    await client.navigate_diagnostic_direct("https://example.com/challenge", max_iterations=1)

    assert FakeBrowser.iterations == [1]


@pytest.mark.asyncio
async def test_native_navigation_uses_anyio_worker_limiter(monkeypatch: pytest.MonkeyPatch) -> None:
    observed_tokens: list[float] = []
    original_run_sync = anyio.to_thread.run_sync

    async def recording_run_sync(*args: object, limiter=None, **kwargs: object):
        assert limiter is not None
        observed_tokens.append(limiter.total_tokens)
        return await original_run_sync(*args, limiter=limiter, **kwargs)

    monkeypatch.setattr(anyio.to_thread, "run_sync", recording_run_sync)
    client = BrowserOxideClient(browser_factory=FakeBrowser)

    await client.navigate_diagnostic_direct("https://example.com/anyio")

    assert observed_tokens == [2]


@pytest.mark.asyncio
async def test_fetch_text_is_also_cold_navigation() -> None:
    client = BrowserOxideClient(browser_factory=FakeBrowser)

    text = await client.fetch_text_diagnostic_direct("https://example.com/page")

    assert text == "<html><body>ok</body></html>"
    assert FakeBrowser.created == 1
    assert FakeBrowser.closed == 1


@pytest.mark.asyncio
async def test_native_browser_concurrency_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "jobili_browser_oxide_concurrency", 2, raising=False)
    entered = asyncio.Event()
    release = asyncio.Event()

    class BlockingBrowser(FakeBrowser):
        def navigate(self, url: str, max_iterations: int = 5, budget_ms: int | None = None):
            del max_iterations
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(_block_sync(entered, release))
            finally:
                loop.close()
            self.page.url = url
            return self.page

    async def _block_sync(started: asyncio.Event, done: asyncio.Event) -> None:
        # Events cannot be awaited across the worker-thread loop. Poll their thread-safe state.
        started.set()
        while not done.is_set():
            await asyncio.sleep(0.005)

    client = BrowserOxideClient(browser_factory=BlockingBrowser)
    tasks = [asyncio.create_task(client.navigate_diagnostic_direct(f"https://example.com/{i}")) for i in range(4)]
    await asyncio.wait_for(entered.wait(), timeout=1)
    await asyncio.sleep(0.05)
    assert FakeBrowser.peak <= 2
    release.set()
    await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_native_browser_concurrency_does_not_depend_on_default_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "jobili_browser_oxide_concurrency", 3, raising=False)
    loop = asyncio.get_running_loop()
    loop.set_default_executor(concurrent.futures.ThreadPoolExecutor(max_workers=1))
    release = threading.Event()
    all_started = threading.Event()
    lock = threading.Lock()
    started = 0

    class BlockingBrowser(FakeBrowser):
        def navigate(self, url: str, max_iterations: int = 5, budget_ms: int | None = None):
            nonlocal started
            del max_iterations
            with lock:
                started += 1
                if started == 3:
                    all_started.set()
            assert release.wait(timeout=2)
            self.page.url = url
            return self.page

    client = BrowserOxideClient(browser_factory=BlockingBrowser)
    tasks = [
        asyncio.create_task(client.navigate_diagnostic_direct(f"https://example.com/{index}")) for index in range(3)
    ]
    reached_configured_concurrency = False
    try:
        await asyncio.sleep(0.1)
        reached_configured_concurrency = all_started.is_set()
    finally:
        release.set()
        await asyncio.gather(*tasks)
        await client.close()

    assert reached_configured_concurrency


@pytest.mark.asyncio
async def test_challenge_is_exposed_by_navigate_response_but_fetch_text_rejects_it() -> None:
    class ChallengeBrowser(FakeBrowser):
        def navigate(self, url: str, max_iterations: int = 5, budget_ms: int | None = None):
            page = super().navigate(url, max_iterations)
            page.is_challenge = True
            page.verdict = "challenge-incomplete"
            return page

    client = BrowserOxideClient(browser_factory=ChallengeBrowser)
    response = await client.navigate_diagnostic_direct("https://example.com/challenge")
    assert response.is_challenge is True

    with pytest.raises(BrowserTransientError, match="challenge verdict"):
        await client.fetch_text_diagnostic_direct("https://example.com/challenge")


@pytest.mark.asyncio
async def test_profile_file_uses_native_profile_loader(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text("dummy: true")
    monkeypatch.setattr(settings, "jobili_browser_oxide_profile_file", str(profile_path))
    loaded: list[str] = []
    observed: list[dict[str, object]] = []

    class FakeProfile:
        @staticmethod
        def from_file(path: str):
            loaded.append(path)
            observed.append(yaml.safe_load(Path(path).read_text(encoding="utf-8")))
            return object()

    client = BrowserOxideClient(browser_factory=FakeBrowser, profile_type=FakeProfile)
    await client.navigate_diagnostic_direct("https://example.com")
    assert observed == [{"dummy": True}]
    assert loaded != [str(profile_path)]
    assert not Path(loaded[0]).exists()


def test_browser_response_is_plain_provider_facing_data() -> None:
    response = BrowserResponse(
        url="https://example.com",
        final_url="https://example.com/final",
        html="<html></html>",
        text="",
        title="Example",
        verdict="pass",
        is_challenge=False,
        duration_ms=12.5,
    )
    assert response.status is None
    assert response.strategy == "browser"


@pytest.mark.asyncio
async def test_cancellation_does_not_release_native_capacity_until_browser_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "jobili_browser_oxide_concurrency", 1, raising=False)
    started = __import__("threading").Event()
    finish = __import__("threading").Event()

    class SlowBrowser(FakeBrowser):
        def navigate(self, url: str, max_iterations: int = 5, budget_ms: int | None = None):
            del max_iterations
            started.set()
            assert finish.wait(timeout=2)
            self.page.url = url
            return self.page

    client = BrowserOxideClient(browser_factory=SlowBrowser)
    first = asyncio.create_task(client.navigate_diagnostic_direct("https://example.com/first"))
    await asyncio.to_thread(started.wait, 1)
    first.cancel()
    await asyncio.sleep(0.02)
    assert not first.done(), "diagnostic cancellation must drain native work first"
    second = asyncio.create_task(client.navigate_diagnostic_direct("https://example.com/second"))
    await asyncio.sleep(0.05)
    assert FakeBrowser.created == 1
    assert client.metrics()["active"] == 1
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await second
    assert FakeBrowser.peak == 1
    assert FakeBrowser.closed == 2


def test_packaged_browseroxide_profile_matches_pinned_upstream_checksum() -> None:
    data = resources.files("jobili.browser").joinpath("profiles", "chrome_148_macos.yaml").read_bytes()

    assert hashlib.sha256(data).hexdigest() == "db2c6d71b202fe42cfe75667528dea8e68d5559aafdb5bfefe935370b89cef44"


def test_profile_materializer_mutates_only_proxy_and_cleans_temp_file() -> None:
    source = resources.files("jobili.browser").joinpath("profiles", "chrome_148_macos.yaml")
    expected = yaml.safe_load(source.read_text(encoding="utf-8"))
    observed: dict[str, object] = {}
    temp_path: Path | None = None

    class FakeProfile:
        @staticmethod
        def from_file(path: str) -> object:
            nonlocal temp_path
            temp_path = Path(path)
            observed.update(yaml.safe_load(temp_path.read_text(encoding="utf-8")))
            return object()

    proxy = "socks5h://user:p%40ss@127.0.0.1:19050"
    materializer = BrowserProfileMaterializer()
    loaded = materializer.load_native_profile(FakeProfile, proxy)

    assert loaded is not None
    assert observed["proxy"] == proxy
    assert {key: value for key, value in observed.items() if key != "proxy"} == expected
    assert temp_path is not None and not temp_path.exists()


def test_profile_materializer_direct_route_removes_existing_proxy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    custom = tmp_path / "custom.yaml"
    custom.write_text("name: custom\nproxy: socks5h://old.example:1080\nnested:\n  value: 2\n", encoding="utf-8")
    monkeypatch.setattr(settings, "jobili_browser_oxide_profile_file", str(custom))
    observed: dict[str, object] = {}

    class FakeProfile:
        @staticmethod
        def from_file(path: str) -> object:
            observed.update(yaml.safe_load(Path(path).read_text(encoding="utf-8")))
            return object()

    BrowserProfileMaterializer().load_native_profile(FakeProfile, None)

    assert observed == {"name": "custom", "nested": {"value": 2}}


@pytest.mark.parametrize("suffix", [".yaml", ".json"])
def test_profile_materializer_supports_yaml_and_json_custom_profiles(
    suffix: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    custom = tmp_path / f"custom{suffix}"
    value = {"name": "custom", "nested": {"enabled": True}}
    if suffix == ".json":
        custom.write_text(json.dumps(value), encoding="utf-8")
    else:
        custom.write_text(yaml.safe_dump(value), encoding="utf-8")
    monkeypatch.setattr(settings, "jobili_browser_oxide_profile_file", str(custom))
    observed: dict[str, object] = {}

    class FakeProfile:
        @staticmethod
        def from_file(path: str) -> object:
            data = Path(path).read_text(encoding="utf-8")
            observed.update(json.loads(data) if suffix == ".json" else yaml.safe_load(data))
            return object()

    BrowserProfileMaterializer().load_native_profile(FakeProfile, "http://8.8.8.8:8080")

    assert observed == {**value, "proxy": "http://8.8.8.8:8080"}


def test_profile_materializer_requires_top_level_mapping(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    custom = tmp_path / "custom.yaml"
    custom.write_text("- not\n- a\n- mapping\n", encoding="utf-8")
    monkeypatch.setattr(settings, "jobili_browser_oxide_profile_file", str(custom))

    class FakeProfile:
        @staticmethod
        def from_file(path: str) -> object:
            raise AssertionError(f"loader should not receive invalid profile {path}")

    with pytest.raises(ValueError, match="mapping"):
        BrowserProfileMaterializer().load_native_profile(FakeProfile, None)


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not portable to Windows")
def test_profile_materializer_temp_file_is_private() -> None:
    observed_mode: int | None = None

    class FakeProfile:
        @staticmethod
        def from_file(path: str) -> object:
            nonlocal observed_mode
            observed_mode = stat.S_IMODE(Path(path).stat().st_mode)
            return object()

    BrowserProfileMaterializer().load_native_profile(FakeProfile, None)

    assert observed_mode == 0o600


def test_profile_materializer_cleans_failure_and_never_exposes_proxy_credentials() -> None:
    secret = "credential-that-must-not-leak"
    proxy = f"socks5h://user:{secret}@127.0.0.1:19050"
    temp_path: Path | None = None

    class FakeProfile:
        @staticmethod
        def from_file(path: str) -> object:
            nonlocal temp_path
            temp_path = Path(path)
            contents = temp_path.read_text(encoding="utf-8")
            raise RuntimeError(f"native validation failed: {contents}")

    with pytest.raises(ValueError) as exc_info:
        BrowserProfileMaterializer().load_native_profile(FakeProfile, proxy)

    assert secret not in str(exc_info.value)
    assert proxy not in str(exc_info.value)
    assert temp_path is not None and not temp_path.exists()


@pytest.mark.asyncio
async def test_explicit_route_is_passed_exactly_to_profile_materializer() -> None:
    calls: list[str | None] = []
    profiles: list[object] = []

    class Materializer:
        def load_native_profile(self, profile_type: object, proxy_url: str | None) -> object:
            del profile_type
            calls.append(proxy_url)
            return ("native-profile", proxy_url)

    def browser_factory(*, profile: object) -> FakeBrowser:
        profiles.append(profile)
        return FakeBrowser(profile=profile)

    route = ProxyEndpoint(
        id="tor-01",
        url="socks5h://<torS0X>0:jobili-route@127.0.0.1:19050",
        source="tor",
    )
    client = BrowserOxideClient(
        browser_factory=browser_factory,
        profile_materializer=Materializer(),  # type: ignore[arg-type]
    )

    response = await client.navigate_response("https://example.com/routed", route=route)

    assert response.final_url == "https://example.com/routed/final"
    assert calls == [route.url]
    assert profiles == [("native-profile", route.url)]
    assert FakeBrowser.created == 1
    assert FakeBrowser.closed == 1


@pytest.mark.asyncio
async def test_direct_navigation_materializes_profile_without_proxy() -> None:
    calls: list[str | None] = []

    class Materializer:
        def load_native_profile(self, profile_type: object, proxy_url: str | None) -> object:
            del profile_type
            calls.append(proxy_url)
            return object()

    client = BrowserOxideClient(
        browser_factory=FakeBrowser,
        profile_materializer=Materializer(),  # type: ignore[arg-type]
    )

    await client.navigate_diagnostic_direct("https://example.com/direct")

    assert calls == [None]


@pytest.mark.asyncio
async def test_explicit_route_bypasses_generic_browser_retry_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    async def forbidden_retry(*args: object, **kwargs: object) -> BrowserResponse:
        del args, kwargs
        raise AssertionError("routed navigation must not use generic browser retries")

    monkeypatch.setattr("jobili.browser.client.with_browser_retries", forbidden_retry)
    route = ProxyEndpoint(id="warp-01", url="socks5h://127.0.0.1:19100", source="warp")
    client = BrowserOxideClient(browser_factory=FakeBrowser)

    response = await client.navigate_response("https://example.com/routed", route=route)

    assert response.verdict == "pass"
    assert FakeBrowser.created == 1


@pytest.mark.asyncio
async def test_explicit_route_surfaces_single_native_failure_without_hidden_retry() -> None:
    class FailingBrowser(FakeBrowser):
        def navigate(self, url: str, max_iterations: int = 5, budget_ms: int | None = None):
            del url, max_iterations
            raise RuntimeError("native transport failure")

    route = ProxyEndpoint(id="nord-01", url="socks5h://proxy.example:1080", source="nord")
    client = BrowserOxideClient(browser_factory=FailingBrowser)

    with pytest.raises(BrowserTransientError, match="native navigation failed"):
        await client.navigate_response("https://example.com/routed", route=route)

    assert FakeBrowser.created == 1
    assert FakeBrowser.closed == 1


@pytest.mark.asyncio
async def test_fetch_text_passes_explicit_route_to_materializer() -> None:
    calls: list[str | None] = []

    class Materializer:
        def load_native_profile(self, profile_type: object, proxy_url: str | None) -> object:
            del profile_type
            calls.append(proxy_url)
            return object()

    route = ProxyEndpoint(id="manual-a", url="http://8.8.8.8:8080", source="manual")
    client = BrowserOxideClient(
        browser_factory=FakeBrowser,
        profile_materializer=Materializer(),  # type: ignore[arg-type]
    )

    text = await client.fetch_text("https://example.com/routed", route=route)

    assert text == "<html><body>ok</body></html>"
    assert calls == [route.url]


@pytest.mark.asyncio
async def test_routed_navigation_attempt_budget_returns_transient_without_releasing_native_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "jobili_browser_oxide_concurrency", 1, raising=False)
    monkeypatch.setattr(settings, "jobili_browser_attempt_budget_seconds", 0.05, raising=False)
    started = __import__("threading").Event()
    finish = __import__("threading").Event()

    class SlowBrowser(FakeBrowser):
        def navigate(self, url: str, max_iterations: int = 5, budget_ms: int | None = None):
            del max_iterations
            started.set()
            assert finish.wait(timeout=2)
            self.page.url = url
            return self.page

    route = ProxyEndpoint(id="nord-slow", url="socks5h://127.0.0.1:19090", source="nord")
    client = BrowserOxideClient(browser_factory=SlowBrowser)

    first = asyncio.create_task(client.navigate_response("https://example.com/first", route=route))
    await asyncio.to_thread(started.wait, 1)
    await asyncio.sleep(0.08)
    assert not first.done(), "Python timeout must not outlive native route ownership"

    monkeypatch.setattr(settings, "jobili_browser_attempt_budget_seconds", 1.0, raising=False)
    second = asyncio.create_task(client.navigate_response("https://example.com/second", route=route))
    await asyncio.sleep(0.05)
    assert FakeBrowser.created == 1
    assert client.metrics()["active"] == 1

    finish.set()
    with pytest.raises(BrowserTransientError, match="attempt budget"):
        await first
    await second
    assert FakeBrowser.peak == 1
    assert FakeBrowser.closed == 2


@pytest.mark.asyncio
async def test_cancelled_routed_navigation_consumes_late_native_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "jobili_browser_oxide_concurrency", 1, raising=False)
    started = __import__("threading").Event()
    finish = __import__("threading").Event()

    class LateFailingBrowser(FakeBrowser):
        def navigate(self, url: str, max_iterations: int = 5, budget_ms: int | None = None):
            del url, max_iterations
            started.set()
            assert finish.wait(timeout=2)
            raise RuntimeError("late native TLS failure")

    route = ProxyEndpoint(id="nord-cancel", url="socks5h://127.0.0.1:19091", source="nord")
    client = BrowserOxideClient(browser_factory=LateFailingBrowser)
    task = asyncio.create_task(client.navigate_response("https://example.com", route=route))
    await asyncio.to_thread(started.wait, 1)
    task.cancel()
    await asyncio.sleep(0.02)
    assert not task.done(), "cancellation must drain native cold navigation first"

    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(50):
        if client.metrics()["active"] == 0:
            break
        await asyncio.sleep(0.01)
    assert client.metrics()["active"] == 0


def test_native_route_session_binding_is_exposed_and_closable() -> None:
    from browser_oxide import Profile, RouteSession

    profile_path = resources.files("jobili.browser").joinpath("profiles", "chrome_148_macos.yaml")
    profile = Profile.from_file(str(profile_path))
    session = RouteSession(profile=profile, pool_size=1)
    session.close()
    session.close()


def test_native_route_session_redirect_error_crosses_binding() -> None:
    from browser_oxide import Profile, RouteSession

    session = RouteSession(profile=Profile.chrome(), pool_size=1)
    try:
        with pytest.raises(RuntimeError, match="engine error"):
            session.resolve_redirect("not-a-url", max_redirects=3)
    finally:
        session.close()


def test_native_route_sessions_have_independent_lifetimes() -> None:
    from browser_oxide import Profile, RouteSession

    first = RouteSession(profile=Profile.chrome(), pool_size=1)
    second = RouteSession(profile=Profile.chrome(), pool_size=1)
    first.close()
    try:
        with pytest.raises(RuntimeError, match="engine error"):
            second.resolve_redirect("not-a-url", max_redirects=1)
    finally:
        second.close()


class FakeNativeRouteSession:
    created: list[FakeNativeRouteSession] = []

    def __init__(
        self,
        *,
        profile: object,
        pool_size: int = 1,
        connect_timeout_ms: int = 10_000,
        request_timeout_ms: int = 30_000,
    ) -> None:
        self.profile = profile
        self.pool_size = pool_size
        self.connect_timeout_ms = connect_timeout_ms
        self.request_timeout_ms = request_timeout_ms
        self.closed = 0
        self.navigate_calls: list[str] = []
        self.redirect_calls: list[str] = []
        FakeNativeRouteSession.created.append(self)

    def navigate_warm(self, url: str) -> FakePage:
        self.navigate_calls.append(url)
        return FakePage(url=url + "/final")

    def fetch(self, url: str, max_redirects: int = 10):
        del max_redirects
        return type("HttpSnapshot", (), {"url": url + "/final", "status": 200, "html": "<div>ajax</div>"})()

    def resolve_redirect(self, url: str, max_redirects: int = 10):
        del max_redirects
        self.redirect_calls.append(url)
        return type("Redirect", (), {"url": url + "/external", "status": 200})()

    def close(self) -> None:
        self.closed += 1


@pytest.fixture
def fake_route_session_factory() -> type[FakeNativeRouteSession]:
    FakeNativeRouteSession.created = []
    return FakeNativeRouteSession


@pytest.mark.asyncio
async def test_route_session_fetch_response_uses_native_http_without_warm_navigation(
    fake_route_session_factory: type[FakeNativeRouteSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pin the setting: the global settings read the local .env, which may tune this timeout.
    monkeypatch.setattr(settings, "jobili_browser_oxide_route_connect_timeout_seconds", 2.0)
    client = BrowserOxideClient(
        browser_factory=FakeBrowser,
        route_session_factory=fake_route_session_factory,
    )
    route = ProxyEndpoint(
        id="http-route",
        url="socks5h://http-route:1080",
        observed_exit_ip="198.51.100.99",
    )

    async with client.route_session(route) as session:
        response = await session.fetch_response("https://example.com/ajax")

    native = FakeNativeRouteSession.created[0]
    assert native.navigate_calls == []
    assert native.connect_timeout_ms == 2000
    assert response.final_url == "https://example.com/ajax/final"
    assert response.status == 200
    assert response.html == "<div>ajax</div>"
    await client.close()


@pytest.mark.asyncio
async def test_route_session_registry_reuses_same_physical_identity_and_replaces_rotated_exit(
    monkeypatch: pytest.MonkeyPatch,
    fake_route_session_factory: type[FakeNativeRouteSession],
) -> None:
    monkeypatch.setattr(settings, "jobili_browser_oxide_warm_route_limit", 4, raising=False)

    class Materializer:
        def profile_identity(self) -> str:
            return "test-profile"

        def load_native_profile(self, profile_type: object, proxy_url: str | None) -> object:
            del profile_type
            return ("profile", proxy_url)

    client = BrowserOxideClient(
        browser_factory=FakeBrowser,
        route_session_factory=fake_route_session_factory,
        profile_materializer=Materializer(),  # type: ignore[arg-type]
    )
    original = ProxyEndpoint(
        id="nord-slot-1",
        url="socks5h://local-slot:1080",
        source="nord",
        observed_exit_ip="198.51.100.10",
    )
    rotated = ProxyEndpoint(
        id="nord-slot-1",
        url="socks5h://local-slot:1080",
        source="nord",
        observed_exit_ip="198.51.100.11",
    )

    async with client.route_session(original) as first:
        await first.navigate_warm_response("https://example.com/a")
    async with client.route_session(original) as second:
        await second.resolve_redirect("https://example.com/direct")

    assert len(FakeNativeRouteSession.created) == 1
    assert FakeNativeRouteSession.created[0].closed == 0

    async with client.route_session(rotated) as third:
        await third.navigate_warm_response("https://example.com/b")

    assert len(FakeNativeRouteSession.created) == 2
    assert FakeNativeRouteSession.created[0].closed == 1
    assert FakeNativeRouteSession.created[1].closed == 0
    assert "credential" not in repr(client.metrics()).lower()
    await client.close()


@pytest.mark.asyncio
async def test_route_session_registry_evicts_lru_idle_session_not_in_use(
    monkeypatch: pytest.MonkeyPatch,
    fake_route_session_factory: type[FakeNativeRouteSession],
) -> None:
    monkeypatch.setattr(settings, "jobili_browser_oxide_warm_route_limit", 2, raising=False)
    client = BrowserOxideClient(
        browser_factory=FakeBrowser,
        route_session_factory=fake_route_session_factory,
    )
    routes = [
        ProxyEndpoint(
            id=f"route-{index}",
            url=f"socks5h://route-{index}:1080",
            observed_exit_ip=f"198.51.100.{20 + index}",
        )
        for index in range(3)
    ]

    async with client.route_session(routes[0]):
        pass
    async with client.route_session(routes[1]) as in_use:
        third_task = asyncio.create_task(_acquire_and_release_route_session(client, routes[2]))
        await asyncio.sleep(0.02)
        assert len(FakeNativeRouteSession.created) == 3
        assert FakeNativeRouteSession.created[0].closed == 1
        assert FakeNativeRouteSession.created[1].closed == 0
        assert client.metrics()["warm_sessions_evicted"] == 1
        assert client.metrics()["warm_sessions_closed"] == 1
        assert not third_task.done() or FakeNativeRouteSession.created[2].closed == 0
        del in_use
    await third_task
    await client.close()


@pytest.mark.asyncio
async def test_cold_native_saturation_does_not_block_route_session_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "jobili_browser_oxide_concurrency", 1, raising=False)
    monkeypatch.setattr(settings, "jobili_browser_oxide_route_concurrency", 2, raising=False)
    monkeypatch.setattr(settings, "jobili_browser_oxide_warm_route_limit", 2, raising=False)
    cold_started = threading.Event()
    cold_release = threading.Event()

    class BlockingBrowser(FakeBrowser):
        def navigate(self, url: str, max_iterations: int = 5, budget_ms: int | None = None):
            del max_iterations
            cold_started.set()
            assert cold_release.wait(timeout=2)
            self.page.url = url
            return self.page

    FakeNativeRouteSession.created = []
    client = BrowserOxideClient(
        browser_factory=BlockingBrowser,
        route_session_factory=FakeNativeRouteSession,
    )
    cold_route = ProxyEndpoint(
        id="cold-lane",
        url="socks5h://cold-lane:1080",
        observed_exit_ip="198.51.100.180",
    )
    warm_route = ProxyEndpoint(
        id="warm-lane",
        url="socks5h://warm-lane:1080",
        observed_exit_ip="198.51.100.181",
    )

    cold = asyncio.create_task(client.navigate_response("https://example.com/cold", route=cold_route))
    assert await asyncio.to_thread(cold_started.wait, 1)

    async with client.route_session(warm_route) as session:
        warm = await asyncio.wait_for(
            session.fetch_response("https://example.com/warm"),
            timeout=0.5,
        )

    assert warm.status == 200
    metrics = client.metrics()
    assert metrics["cold_active"] == 1
    assert metrics["route_concurrency"] == 2

    cold_release.set()
    await cold
    await client.close()


@pytest.mark.asyncio
async def test_distinct_warm_route_sessions_enter_native_work_concurrently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "jobili_browser_oxide_concurrency", 4, raising=False)
    monkeypatch.setattr(settings, "jobili_browser_oxide_warm_route_limit", 4, raising=False)
    started = 0
    lock = threading.Lock()
    all_started = threading.Event()
    release = threading.Event()

    class BlockingRouteSession(FakeNativeRouteSession):
        def navigate_warm(self, url: str) -> FakePage:
            nonlocal started
            with lock:
                started += 1
                if started == 4:
                    all_started.set()
            assert release.wait(timeout=2)
            return FakePage(url=url)

    FakeNativeRouteSession.created = []
    client = BrowserOxideClient(
        browser_factory=FakeBrowser,
        route_session_factory=BlockingRouteSession,
    )
    routes = [
        ProxyEndpoint(
            id=f"parallel-route-{index}",
            url=f"socks5h://parallel-{index}.example:1080",
            observed_exit_ip=f"198.51.100.{60 + index}",
        )
        for index in range(4)
    ]

    async def navigate(route: ProxyEndpoint) -> None:
        async with client.route_session(route) as session:
            await session.navigate_warm_response("https://example.com/warm")

    tasks = [asyncio.create_task(navigate(route)) for route in routes]
    reached_concurrency = False
    try:
        reached_concurrency = await asyncio.to_thread(all_started.wait, 1)
    finally:
        release.set()
        await asyncio.gather(*tasks)
        await client.close()

    assert reached_concurrency


async def _acquire_and_release_route_session(client: BrowserOxideClient, route: ProxyEndpoint) -> None:
    async with client.route_session(route):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_warm_native_cancellation_does_not_release_route_session_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "jobili_browser_oxide_warm_route_limit", 1, raising=False)
    started = threading.Event()
    finish = threading.Event()

    class BlockingRouteSession(FakeNativeRouteSession):
        def navigate_warm(self, url: str) -> FakePage:
            started.set()
            assert finish.wait(timeout=2)
            return FakePage(url=url)

    FakeNativeRouteSession.created = []
    route = ProxyEndpoint(
        id="slow-route",
        url="socks5h://slow.example:1080",
        observed_exit_ip="198.51.100.40",
    )
    client = BrowserOxideClient(
        browser_factory=FakeBrowser,
        route_session_factory=BlockingRouteSession,
    )

    async def run_warm() -> None:
        async with client.route_session(route) as session:
            await session.navigate_warm_response("https://example.com/slow")

    task = asyncio.create_task(run_warm())
    await asyncio.to_thread(started.wait, 1)
    task.cancel()
    second: asyncio.Task[None] | None = None
    try:
        await asyncio.sleep(0.05)
        assert client.metrics()["warm_sessions_in_use"] == 1, client.metrics()

        second = asyncio.create_task(_acquire_and_release_route_session(client, route))
        await asyncio.sleep(0.05)
        assert not second.done()
        assert len(FakeNativeRouteSession.created) == 1
    finally:
        finish.set()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert second is not None
    await asyncio.wait_for(second, timeout=1)
    await client.close()


@pytest.mark.asyncio
async def test_native_drain_clears_suppressed_cancellation_state() -> None:
    release = asyncio.Event()
    observed_cancelling: list[int] = []

    async def native_work() -> int:
        await release.wait()
        return 7

    async def caller() -> None:
        native_task = asyncio.create_task(native_work())
        try:
            await _await_native_completion(native_task)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            assert current is not None
            observed_cancelling.append(current.cancelling())
            raise

    task = asyncio.create_task(caller())
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1)

    assert observed_cancelling == [0]


@pytest.mark.asyncio
async def test_client_close_drains_inflight_cold_native_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "jobili_browser_oxide_concurrency", 1, raising=False)
    started = threading.Event()
    release = threading.Event()

    class BlockingBrowser(FakeBrowser):
        def navigate(self, url: str, max_iterations: int = 5, budget_ms: int | None = None):
            del max_iterations
            started.set()
            assert release.wait(timeout=2)
            self.page.url = url
            return self.page

    route = ProxyEndpoint(
        id="close-drain-route",
        url="socks5h://127.0.0.1:19093",
        source="tor",
    )
    client = BrowserOxideClient(browser_factory=BlockingBrowser)
    navigation = asyncio.create_task(client.navigate_response("https://example.com/slow-close", route=route))
    assert await asyncio.to_thread(started.wait, 1)

    closing = asyncio.create_task(client.close())
    await asyncio.sleep(0.05)
    assert not closing.done(), "client close must retain ownership of cold native work"

    release.set()
    await navigation
    await asyncio.wait_for(closing, timeout=1)
    assert client.metrics()["active"] == 0


@pytest.mark.asyncio
async def test_cancelled_client_close_still_closes_native_route_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "jobili_browser_oxide_warm_route_limit", 1, raising=False)
    close_started = threading.Event()
    close_release = threading.Event()

    class BlockingCloseSession(FakeNativeRouteSession):
        def close(self) -> None:
            close_started.set()
            assert close_release.wait(timeout=2)
            super().close()

    FakeNativeRouteSession.created = []
    client = BrowserOxideClient(
        browser_factory=FakeBrowser,
        route_session_factory=BlockingCloseSession,
    )
    route = ProxyEndpoint(
        id="cancel-close-route",
        url="socks5h://cancel-close.example:1080",
        observed_exit_ip="198.51.100.77",
    )
    async with client.route_session(route):
        pass

    closing = asyncio.create_task(client.close())
    assert await asyncio.to_thread(close_started.wait, 1)
    closing.cancel()
    await asyncio.sleep(0.05)
    assert not closing.done(), "cancellation must drain native route-session close"

    close_release.set()
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert FakeNativeRouteSession.created[0].closed == 1


@pytest.mark.asyncio
async def test_retire_route_session_closes_after_drain(
    fake_route_session_factory: type[FakeNativeRouteSession],
) -> None:
    client = BrowserOxideClient(
        browser_factory=FakeBrowser,
        route_session_factory=fake_route_session_factory,
    )
    route = ProxyEndpoint(
        id="retire-me",
        url="socks5h://retire.example:1080",
        observed_exit_ip="198.51.100.50",
    )

    async with client.route_session(route):
        await client.retire_route_session(route.id)
        assert FakeNativeRouteSession.created[0].closed == 0

    assert FakeNativeRouteSession.created[0].closed == 1
    assert client.metrics()["warm_sessions_closed"] == 1
    await client.close()


@pytest.mark.asyncio
async def test_route_session_registry_release_survives_cancellation_while_waiting_for_lock() -> None:
    from jobili.browser.session import BrowserRouteSessionRegistry, RouteSessionIdentity

    class Session:
        async def close(self) -> None:
            return None

    async def create(route: ProxyEndpoint) -> Session:
        del route
        return Session()

    registry = BrowserRouteSessionRegistry(
        limit=2,
        create_session=create,  # type: ignore[arg-type]
        identity_for=lambda route: RouteSessionIdentity.from_route(route, profile_digest="test"),
    )
    route = ProxyEndpoint(id="route-a", url="socks5h://route-a:1080", observed_exit_ip="198.51.100.40")

    session_context = registry.acquire(route)
    await session_context.__aenter__()
    # A deadline cancels the user again while its ``finally`` waits for the registry lock.
    await registry._condition.acquire()
    exit_task = asyncio.create_task(session_context.__aexit__(None, None, None))
    await asyncio.sleep(0)
    exit_task.cancel()
    await asyncio.gather(exit_task, return_exceptions=True)
    registry._condition.release()

    async with asyncio.timeout(1):
        async with registry.acquire(route):
            pass
    await registry.close()
