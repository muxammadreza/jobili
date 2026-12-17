from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from jobili.browser.protocol import BrowserResponse
from jobili.egress.errors import EgressQualificationError
from jobili.egress.probe import BrowserExitProbe, ExitProbe, deduplicate_qualified_routes, qualify_routes
from jobili.proxy import ProxyEndpoint


class _Response:
    def __init__(self, payload: object) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> object:
        return self._payload


class _Session:
    def __init__(self, payload: object) -> None:
        self.payload = payload
        self.calls: list[dict[str, object]] = []
        self.closed = False

    async def get(self, url: str, **kwargs: object) -> _Response:
        self.calls.append({"url": url, **kwargs})
        return _Response(self.payload)

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_probe_uses_explicit_proxy_and_parses_ip() -> None:
    session = _Session({"ip": "203.0.113.42"})
    probe = ExitProbe(
        url="https://probe.example/ip",
        timeout_seconds=2.5,
        concurrency=2,
        session=session,  # type: ignore[arg-type]
    )
    route = ProxyEndpoint(id="manual-a", url="socks5h://user:secret@proxy.example:1080")

    qualified = await probe.qualify(route)

    assert qualified.observed_exit_ip == "203.0.113.42"
    assert session.calls == [
        {
            "url": "https://probe.example/ip",
            "proxy": route.url,
            "timeout": 2.5,
            "verify": True,
        }
    ]


@pytest.mark.asyncio
async def test_probe_rejects_non_ip_response_without_leaking_proxy_url() -> None:
    session = _Session({"ip": "not-an-ip"})
    probe = ExitProbe(
        url="https://probe.example/ip",
        timeout_seconds=2.5,
        concurrency=1,
        session=session,  # type: ignore[arg-type]
    )
    route = ProxyEndpoint(id="manual-a", url="socks5h://user:secret@proxy.example:1080")

    with pytest.raises(Exception) as exc_info:
        await probe.qualify(route)

    assert "manual-a" in str(exc_info.value)
    assert "secret" not in str(exc_info.value)
    assert route.url not in str(exc_info.value)


@pytest.mark.asyncio
async def test_browser_probe_uses_explicit_route_and_single_navigation_iteration() -> None:
    class Browser:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        async def navigate_response(self, url: str, **kwargs: object) -> BrowserResponse:
            self.calls.append({"url": url, **kwargs})
            return BrowserResponse(
                url=url,
                final_url=url,
                html="<html></html>",
                text="ok",
                title="",
                verdict="render-incomplete",
                is_challenge=False,
                duration_ms=10.0,
            )

    browser = Browser()
    probe = BrowserExitProbe(
        browser,
        url="https://probe.example/ip",
        attempt_budget_seconds=9.0,
    )  # type: ignore[arg-type]
    route = ProxyEndpoint(id="nord-a", url="socks5h://user:secret@proxy.example:1080")

    qualified = await probe.qualify(route)

    assert qualified is route
    assert browser.calls == [
        {
            "url": "https://probe.example/ip",
            "route": route,
            "max_iterations": 1,
            "attempt_budget_seconds": 9.0,
        }
    ]


@pytest.mark.asyncio
async def test_qualification_omits_failed_routes() -> None:
    class Probe:
        async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
            if route.id == "dead":
                raise RuntimeError("proxy failed")
            return replace(route, observed_exit_ip="203.0.113.10")

    routes = (
        ProxyEndpoint(id="alive", url="http://proxy-a.example:8080", source="manual"),
        ProxyEndpoint(id="dead", url="http://proxy-b.example:8080", source="manual"),
    )

    qualified = await qualify_routes(routes, Probe())  # type: ignore[arg-type]

    assert tuple(route.id for route in qualified) == ("alive",)


@pytest.mark.asyncio
async def test_qualification_keeps_configured_probe_window_full_until_target() -> None:
    active = 0
    max_active = 0
    release = asyncio.Event()
    first_window_started = asyncio.Event()

    class Probe:
        async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            if active == 3:
                first_window_started.set()
            try:
                if route.id in {"r1", "r2", "r3"}:
                    await release.wait()
                    raise RuntimeError("dead")
                return replace(route, observed_exit_ip=f"8.8.8.{route.id[-1]}")
            finally:
                active -= 1

    routes = tuple(
        ProxyEndpoint(id=f"r{index}", url=f"http://8.8.8.{index}:8080", source="public")
        for index in range(1, 7)
    )
    task = asyncio.create_task(
        qualify_routes(routes, Probe(), target_routes=2, concurrency=3)  # type: ignore[arg-type]
    )
    await asyncio.wait_for(first_window_started.wait(), timeout=1)
    release.set()
    qualified = await asyncio.wait_for(task, timeout=1)

    assert max_active == 3
    assert len(qualified) == 2


@pytest.mark.asyncio
async def test_qualification_retries_transient_managed_route_failure() -> None:
    attempts: dict[str, int] = {}

    class Probe:
        async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
            attempts[route.id] = attempts.get(route.id, 0) + 1
            if attempts[route.id] == 1:
                from jobili.egress.errors import EgressQualificationError

                raise EgressQualificationError(route.id)
            return replace(route, observed_exit_ip="8.8.8.8")

    route = ProxyEndpoint(id="managed-a", url="socks5h://proxy.example:1080", source="nord")

    qualified = await qualify_routes(
        (route,),
        Probe(),  # type: ignore[arg-type]
        target_routes=1,
        concurrency=1,
        attempts=2,
    )

    assert tuple(item.id for item in qualified) == ("managed-a",)
    assert attempts == {"managed-a": 2}


def test_dedup_collapses_same_source_same_exit_equivalent_routes() -> None:
    routes = (
        ProxyEndpoint(
            id="manual-b",
            url="http://proxy-b.example:8080",
            source="manual",
            observed_exit_ip="203.0.113.10",
        ),
        ProxyEndpoint(
            id="manual-a",
            url="http://proxy-a.example:8080",
            source="manual",
            observed_exit_ip="203.0.113.10",
        ),
    )

    assert tuple(route.id for route in deduplicate_qualified_routes(routes)) == ("manual-a",)


def test_dedup_can_preserve_parallel_routes_that_share_an_exit() -> None:
    routes = (
        ProxyEndpoint(
            id="warp-a",
            url="socks5h://127.0.0.1:19100",
            source="warp",
            observed_exit_ip="203.0.113.10",
        ),
        ProxyEndpoint(
            id="warp-b",
            url="socks5h://127.0.0.1:19101",
            source="warp",
            observed_exit_ip="203.0.113.10",
        ),
    )

    assert tuple(
        route.id for route in deduplicate_qualified_routes(routes, deduplicate_exit_ips=False)
    ) == ("warp-a", "warp-b")


def test_dedup_retains_cross_source_same_exit_routes_for_caller_policy() -> None:
    routes = (
        ProxyEndpoint(
            id="nord-a",
            url="socks5h://nord.example:1080",
            source="nord",
            observed_exit_ip="203.0.113.10",
        ),
        ProxyEndpoint(
            id="tor-a",
            url="socks5h://tor.example:1080",
            source="tor",
            observed_exit_ip="203.0.113.10",
        ),
    )

    assert tuple(route.id for route in deduplicate_qualified_routes(routes)) == ("nord-a", "tor-a")


def test_dedup_keeps_same_exit_when_capability_or_trust_class_differs() -> None:
    routes = (
        ProxyEndpoint(
            id="manual-browser",
            url="http://proxy-a.example:8080",
            source="manual",
            observed_exit_ip="203.0.113.10",
            supports_browser=True,
        ),
        ProxyEndpoint(
            id="manual-static",
            url="https://proxy-b.example:8443",
            source="manual",
            observed_exit_ip="203.0.113.10",
            supports_browser=False,
        ),
        ProxyEndpoint(
            id="manual-public",
            url="http://proxy-c.example:8080",
            source="manual",
            observed_exit_ip="203.0.113.10",
            trust_class="untrusted_public",
        ),
    )

    assert tuple(route.id for route in deduplicate_qualified_routes(routes)) == (
        "manual-browser",
        "manual-public",
        "manual-static",
    )


@pytest.mark.asyncio
async def test_browser_probe_rejects_challenge_response() -> None:
    class Browser:
        async def navigate_response(self, url: str, **kwargs: object) -> BrowserResponse:
            return BrowserResponse(
                url=url,
                final_url="https://www.eluta.ca/sandbox",
                html="verification",
                text="verification",
                title="",
                verdict="challenge",
                is_challenge=True,
                duration_ms=10.0,
            )

    probe = BrowserExitProbe(Browser(), url="https://www.eluta.ca/")  # type: ignore[arg-type]
    route = ProxyEndpoint(id="nord-challenge", url="socks5h://proxy.example:1080", source="nord")

    with pytest.raises(EgressQualificationError):
        await probe.qualify(route)


@pytest.mark.asyncio
async def test_route_qualification_runtime_limits_concurrency_and_skips_duplicate_exits() -> None:
    from jobili.egress.qualification import RouteQualificationRuntime
    from jobili.proxy import ProxyPool, RouteCapability

    capability = RouteCapability("eluta", "browser", "browser")
    active = 0
    peak = 0
    calls: list[str] = []
    release = asyncio.Event()

    class Probe:
        async def qualify(self, route: ProxyEndpoint) -> float:
            nonlocal active, peak
            calls.append(route.id)
            active += 1
            peak = max(peak, active)
            await release.wait()
            active -= 1
            return 25.0

    routes = tuple(
        ProxyEndpoint(
            id=f"route-{index}",
            url=f"socks5h://127.0.0.1:{20000 + index}",
            source="public" if index % 2 else "nord",
            observed_exit_ip=f"198.51.100.{1 + (index // 2)}",
            rps=100,
        )
        for index in range(20)
    )
    pool = ProxyPool(routes)
    runtime = RouteQualificationRuntime(
        pool,
        {capability: Probe()},
        ttl_seconds=900,
        reputation_cooldown_seconds=300,
        concurrency=8,
        warm_target=64,
    )

    task = asyncio.create_task(runtime.ensure_warm(capability))
    await asyncio.sleep(0.05)
    assert peak == 8
    release.set()
    await task

    assert len(calls) == 10  # 20 routes but only 10 distinct observed exits.
    assert pool.available_capability_exit_count(capability) == 10
    await runtime.close()


@pytest.mark.asyncio
async def test_route_qualification_runtime_respects_ttl_and_reprobes_expired_route() -> None:
    from jobili.egress.qualification import RouteQualificationRuntime
    from jobili.proxy import ProxyPool, RouteCapability

    now = 100.0
    capability = RouteCapability("jobbank", "browser", "browser")
    calls = 0

    class Probe:
        async def qualify(self, route: ProxyEndpoint) -> float:
            nonlocal calls
            calls += 1
            return 10.0

    route = ProxyEndpoint(
        id="jobbank-route",
        url="socks5h://127.0.0.1:21000",
        source="tor",
        observed_exit_ip="198.51.100.99",
        rps=100,
    )
    pool = ProxyPool((route,), clock=lambda: now)
    runtime = RouteQualificationRuntime(
        pool,
        {capability: Probe()},
        ttl_seconds=900,
        reputation_cooldown_seconds=300,
        concurrency=8,
        warm_target=64,
    )

    await runtime.ensure_warm(capability)
    await runtime.ensure_warm(capability)
    assert calls == 1

    now = 1000.0
    await runtime.ensure_warm(capability)
    assert calls == 2
    await runtime.close()


@pytest.mark.asyncio
async def test_route_qualification_runtime_notifies_new_routes_immediately() -> None:
    from jobili.egress.qualification import RouteQualificationRuntime
    from jobili.proxy import ProxyPool, RouteCapability

    capability = RouteCapability(None, "static", "static")
    called = asyncio.Event()

    class Probe:
        async def qualify(self, route: ProxyEndpoint) -> float:
            called.set()
            return 5.0

    route = ProxyEndpoint(
        id="new-static-route",
        url="http://127.0.0.1:22000",
        source="manual",
        observed_exit_ip="198.51.100.120",
        rps=100,
    )
    pool = ProxyPool(())
    runtime = RouteQualificationRuntime(
        pool,
        {capability: Probe()},
        ttl_seconds=900,
        reputation_cooldown_seconds=300,
        concurrency=8,
        warm_target=64,
    )
    await runtime.start()
    await pool.reconcile_source("manual", (route,))
    runtime.notify_routes_changed()

    await asyncio.wait_for(called.wait(), timeout=0.5)
    assert pool.available_capability_exit_count(capability) == 1
    await runtime.close()


@pytest.mark.asyncio
async def test_eluta_static_capability_probe_uses_proxy_and_existing_classifier() -> None:
    from jobili.egress.qualification import ELUTA_STATIC, ElutaStaticProbe

    fixture_dir = Path(__file__).parents[1] / "fixtures" / "eluta"
    opensearch_xml = (fixture_dir / "opensearch_success.xml").read_text()

    class Response:
        status_code = 200
        url = "https://www.eluta.ca/opensearch?q=nurse&l=Vancouver&pg=1&imo=4"
        headers: dict[str, str] = {}
        text = opensearch_xml

    class Session:
        def __init__(self) -> None:
            self.url = ""
            self.kwargs: dict[str, object] = {}

        async def get(self, url: str, **kwargs: object) -> Response:
            self.url = url
            self.kwargs = kwargs
            return Response()

    class Limiter:
        def __init__(self) -> None:
            self.entries = 0

        async def __aenter__(self) -> None:
            self.entries += 1

        async def __aexit__(self, *_args: object) -> None:
            return None

    class CandidateLease:
        def __init__(self) -> None:
            self.released = False

        async def release(self) -> None:
            self.released = True

    class Pool:
        def __init__(self) -> None:
            self.requirement = None
            self.lease = CandidateLease()

        async def lease_candidate_request(self, endpoint, *, requirement):
            assert endpoint is route
            self.requirement = requirement
            return self.lease

    session = Session()
    provider_limiter = Limiter()
    background_limiter = Limiter()
    pool = Pool()
    route = ProxyEndpoint(id="eluta-static", url="socks5h://127.0.0.1:23001", source="public")
    probe = ElutaStaticProbe(
        pool=pool,  # type: ignore[arg-type]
        session=session,
        limiter=provider_limiter,  # type: ignore[arg-type]
        background_limiter=background_limiter,  # type: ignore[arg-type]
    )

    latency = await probe.qualify(route)

    assert latency >= 0
    assert pool.requirement is not None
    assert pool.requirement.capability == ELUTA_STATIC
    assert pool.requirement.apply_exit_spacing is True
    assert pool.lease.released is True
    assert session.url == "https://www.eluta.ca/opensearch?q=nurse&pg=1&imo=4&l=Vancouver"
    assert session.kwargs["proxy"] == route.url
    assert session.kwargs["allow_redirects"] == "safe"
    assert provider_limiter.entries == 1
    assert background_limiter.entries == 1


@pytest.mark.asyncio
async def test_jobbank_browser_capability_probe_rejects_challenge() -> None:
    from jobili.browser.protocol import BrowserResponse
    from jobili.egress.qualification import (
        JobBankBrowserProbe,
        QualificationFailure,
        QualificationFailureKind,
    )

    class Browser:
        challenge = False

        async def navigate_response(self, url: str, **kwargs: object) -> BrowserResponse:
            return BrowserResponse(
                url=url,
                final_url=url,
                html="",
                text="",
                title="",
                verdict="challenge" if self.challenge else "pass",
                is_challenge=self.challenge,
                duration_ms=9,
                status=200,
            )

        async def close(self) -> None: ...
        async def reset_session(self) -> None: ...
        async def fetch_text(self, url: str, **kwargs: object) -> str: return url

    browser = Browser()
    probe = JobBankBrowserProbe(browser)  # type: ignore[arg-type]
    route = ProxyEndpoint(id="jobbank-browser", url="socks5h://127.0.0.1:23003", source="public")
    assert await probe.qualify(route) == 9
    browser.challenge = True
    with pytest.raises(QualificationFailure, match="rejected") as rejected:
        await probe.qualify(route)
    assert rejected.value.kind is QualificationFailureKind.REPUTATION


@pytest.mark.asyncio
async def test_capability_failure_does_not_globally_cool_route() -> None:
    from jobili.proxy import ProxyPool, RouteCapability, RouteRequirement

    route = ProxyEndpoint(
        id="scoped-failure",
        url="socks5h://127.0.0.1:23004",
        source="public",
        observed_exit_ip="198.51.100.230",
        rps=100,
    )
    pool = ProxyPool((route,))
    eluta = RouteCapability("eluta", "browser", "browser")
    jobbank = RouteCapability("jobbank", "browser", "browser")
    await pool.qualify(route.id, eluta, ttl_seconds=900, latency_ms=10)
    await pool.qualify(route.id, jobbank, ttl_seconds=900, latency_ms=10)
    requirement = RouteRequirement(consumer_id="eluta", capability=eluta)
    bound = await pool.bind_capability_route(
        requirement=requirement,
        operation_key="x",
        wait_for_capacity=False,
    )
    lease = await pool.lease_request(bound, requirement=bound.requirement)
    await lease.mark_capability_failure(eluta, cooldown_seconds=300)
    await lease.release()
    await bound.release()

    assert pool.available_capability_exit_count(eluta) == 0
    assert pool.available_capability_exit_count(jobbank) == 1
    assert pool.exit_is_available(route.observed_exit_ip)


@pytest.mark.asyncio
async def test_route_qualification_runtime_continues_after_failed_candidate_until_target() -> None:
    from jobili.egress.qualification import RouteQualificationRuntime
    from jobili.proxy import ProxyPool, RouteCapability

    capability = RouteCapability("eluta", "browser", "browser")
    calls: list[str] = []

    class Probe:
        async def qualify(self, route: ProxyEndpoint) -> float:
            calls.append(route.id)
            if route.id == "bad-first":
                raise RuntimeError("bad route")
            return 10.0

    routes = (
        ProxyEndpoint(id="bad-first", url="socks5h://127.0.0.1:25001", source="public", observed_exit_ip="198.51.100.201"),
        ProxyEndpoint(id="good-second", url="socks5h://127.0.0.1:25002", source="tor", observed_exit_ip="198.51.100.202"),
    )
    pool = ProxyPool(routes)
    runtime = RouteQualificationRuntime(
        pool, {capability: Probe()}, ttl_seconds=900,
        reputation_cooldown_seconds=300, concurrency=1, warm_target=64,
    )

    await runtime.ensure_warm(capability, target=1)

    assert calls == ["bad-first", "good-second"]
    assert pool.available_capability_exit_count(capability) == 1
    await runtime.close()


@pytest.mark.asyncio
async def test_route_qualification_uses_available_concurrency_when_target_is_one() -> None:
    from jobili.egress.qualification import RouteQualificationRuntime
    from jobili.proxy import ProxyPool, RouteCapability

    capability = RouteCapability("jobbank", "browser", "browser")
    started: list[str] = []
    release = asyncio.Event()

    class Probe:
        async def qualify(self, route: ProxyEndpoint) -> float:
            started.append(route.id)
            await release.wait()
            if route.id != "candidate-3":
                raise RuntimeError("candidate rejected")
            return 10.0

    routes = tuple(
        ProxyEndpoint(
            id=f"candidate-{index}",
            url=f"socks5h://127.0.0.1:{25110 + index}",
            source="public",
            observed_exit_ip=f"198.51.100.{210 + index}",
            rps=100,
        )
        for index in range(4)
    )
    pool = ProxyPool(routes)
    runtime = RouteQualificationRuntime(
        pool,
        {capability: Probe()},
        concurrency=4,
        warm_target=1,
    )

    task = asyncio.create_task(runtime.ensure_warm(capability, target=1))
    await asyncio.sleep(0.05)

    assert started == [route.id for route in routes]

    release.set()
    await task
    assert pool.available_capability_exit_count(capability) == 1
    await runtime.close()


@pytest.mark.asyncio
async def test_eluta_full_detail_probe_uses_supplied_target_and_candidate_for_browser_only() -> None:
    from contextlib import asynccontextmanager

    from jobili.browser.protocol import BrowserRedirectResponse, BrowserResponse
    from jobili.egress.qualification import ElutaFullDetailProbe, ElutaProbeTarget
    from jobili.proxy import ProxyPool

    fixture_dir = Path(__file__).parents[1] / "fixtures" / "eluta"
    detail_html = (fixture_dir / "ajax_detail.html").read_text()
    target = ElutaProbeTarget(
        provider_job_id="6f2d0463-ef18-4a18-af6e-47b75c55c15a",
        detail_url="https://www.eluta.ca/spl/6f2d0463-ef18-4a18-af6e-47b75c55c15a?ajax=1",
        apply_url="https://www.eluta.ca/direct/i?i=6f2d0463-ef18-4a18-af6e-47b75c55c15a&imo=12",
    )

    class Supplier:
        async def get(self) -> ElutaProbeTarget:
            return target

    class WarmSession:
        async def fetch_response(self, url: str, *, max_redirects: int = 10) -> BrowserResponse:
            del max_redirects
            return BrowserResponse(
                url=url, final_url=url, html=detail_html, text="", title="",
                verdict="", is_challenge=False, duration_ms=8, status=200, strategy="browser-http",
            )

        async def resolve_redirect(self, url: str, *, max_redirects: int = 10) -> BrowserRedirectResponse:
            del url, max_redirects
            return BrowserRedirectResponse(
                final_url="https://jobs.example.com/apply?id=123", status=200, duration_ms=4
            )

    class Browser:
        def __init__(self) -> None:
            self.cold_routes: list[ProxyEndpoint] = []
            self.warm_routes: list[ProxyEndpoint] = []

        async def navigate_response(self, url: str, **kwargs: object) -> BrowserResponse:
            self.cold_routes.append(kwargs["route"])  # type: ignore[arg-type]
            return BrowserResponse(
                url=url, final_url=url, html=detail_html, text="ok", title="ok",
                verdict="pass", is_challenge=False, duration_ms=10,
            )

        @asynccontextmanager
        async def route_session(self, route: ProxyEndpoint):
            self.warm_routes.append(route)
            yield WarmSession()

        async def close(self) -> None: ...
        async def reset_session(self) -> None: ...
        async def retire_route_session(self, route_id: str) -> None: del route_id
        async def fetch_text(self, url: str, **kwargs: object) -> str:
            del kwargs
            return url

    route = ProxyEndpoint(
        id="public-detail", url="socks5h://127.0.0.1:25090", source="public",
        observed_exit_ip="198.51.100.90", rps=100,
    )
    pool = ProxyPool((route,))
    browser = Browser()
    probe = ElutaFullDetailProbe(browser, Supplier(), pool=pool)  # type: ignore[arg-type]

    assert await probe.qualify(route) == pytest.approx(12.0)
    assert browser.cold_routes == [route]
    assert browser.warm_routes == [route]


@pytest.mark.asyncio
async def test_eluta_full_detail_probe_rejects_warm_challenge_without_source_branch() -> None:
    from contextlib import asynccontextmanager

    from jobili.browser.protocol import BrowserRedirectResponse, BrowserResponse
    from jobili.egress.qualification import (
        ElutaFullDetailProbe,
        ElutaProbeTarget,
        QualificationFailure,
        QualificationFailureKind,
    )
    from jobili.proxy import ProxyPool

    fixture_dir = Path(__file__).parents[1] / "fixtures" / "eluta"
    detail_html = (fixture_dir / "ajax_detail.html").read_text()
    target = ElutaProbeTarget(
        provider_job_id="6f2d0463-ef18-4a18-af6e-47b75c55c15a",
        detail_url="https://www.eluta.ca/spl/6f2d0463-ef18-4a18-af6e-47b75c55c15a?ajax=1",
        apply_url="https://www.eluta.ca/direct/i?i=6f2d0463-ef18-4a18-af6e-47b75c55c15a&imo=12",
    )

    class Supplier:
        async def get(self) -> ElutaProbeTarget: return target

    class WarmSession:
        async def fetch_response(self, url: str, *, max_redirects: int = 10) -> BrowserResponse:
            del max_redirects
            return BrowserResponse(
                url=url, final_url="https://www.eluta.ca/sandbox", html=detail_html,
                text="", title="", verdict="", is_challenge=False, duration_ms=5,
                status=200, strategy="browser-http",
            )
        async def resolve_redirect(self, url: str, *, max_redirects: int = 10) -> BrowserRedirectResponse:
            raise AssertionError("redirect must not run after warm challenge")

    class Browser:
        async def navigate_response(self, url: str, **kwargs: object) -> BrowserResponse:
            return BrowserResponse(
                url=url, final_url=url, html=detail_html, text="ok", title="ok",
                verdict="pass", is_challenge=False, duration_ms=5,
            )
        @asynccontextmanager
        async def route_session(self, route: ProxyEndpoint):
            del route
            yield WarmSession()
        async def close(self) -> None: ...
        async def reset_session(self) -> None: ...
        async def retire_route_session(self, route_id: str) -> None: del route_id
        async def fetch_text(self, url: str, **kwargs: object) -> str:
            del kwargs
            return url

    for source in ("public", "tor"):
        route = ProxyEndpoint(
            id=f"{source}-challenge", url=f"socks5h://{source}.example:1080",
            source=source, observed_exit_ip="198.51.100.91", rps=100,
        )
        pool = ProxyPool((route,))
        probe = ElutaFullDetailProbe(Browser(), Supplier(), pool=pool)  # type: ignore[arg-type]
        with pytest.raises(QualificationFailure) as exc_info:
            await probe.qualify(route)
        assert exc_info.value.kind is QualificationFailureKind.REPUTATION


@pytest.mark.asyncio
async def test_route_qualification_prefers_candidates_with_related_capability() -> None:
    from jobili.egress.qualification import RouteQualificationRuntime
    from jobili.proxy import ProxyPool, RouteCapability

    full_detail = RouteCapability("eluta", "full-detail", "browser")
    static = RouteCapability("eluta", "static", "static")
    first = ProxyEndpoint(
        id="first-unknown",
        url="http://first.example:8080",
        source="public",
        observed_exit_ip="198.51.100.210",
        rps=100,
    )
    second = ProxyEndpoint(
        id="second-static",
        url="http://second.example:8080",
        source="public",
        observed_exit_ip="198.51.100.211",
        rps=100,
    )
    third = ProxyEndpoint(
        id="third-static-slow",
        url="http://third.example:8080",
        source="public",
        observed_exit_ip="198.51.100.212",
        rps=100,
    )
    pool = ProxyPool((first, third, second))
    await pool.qualify(second.id, static, ttl_seconds=900, latency_ms=15)
    await pool.qualify(third.id, static, ttl_seconds=900, latency_ms=150)
    calls: list[str] = []

    class Probe:
        async def qualify(self, route: ProxyEndpoint) -> float:
            calls.append(route.id)
            return 10

    runtime = RouteQualificationRuntime(
        pool,
        {full_detail: Probe()},
        ttl_seconds=900,
        reputation_cooldown_seconds=300,
        concurrency=1,
        warm_target=1,
        candidate_preferences={full_detail: (static,)},
    )

    await runtime.ensure_warm(full_detail)

    assert calls == [second.id]
    await runtime.close()


@pytest.mark.asyncio
async def test_provider_reputation_probe_failure_invalidates_sibling_provider_capabilities() -> None:
    from jobili.egress.qualification import (
        QualificationFailure,
        QualificationFailureKind,
        RouteQualificationRuntime,
    )
    from jobili.proxy import ProxyPool, RouteCapability

    static = RouteCapability("eluta", "static", "static")
    full_detail = RouteCapability("eluta", "full-detail", "browser")
    route = ProxyEndpoint(
        id="eluta-shared-reputation",
        url="http://proxy.example:8080",
        observed_exit_ip="198.51.100.220",
        source="public",
        rps=100,
    )
    pool = ProxyPool((route,))
    await pool.qualify(route.id, static, ttl_seconds=900, latency_ms=10)

    class StaticProbe:
        async def qualify(self, candidate: ProxyEndpoint) -> float:
            del candidate
            return 10

    class FullDetailProbe:
        async def qualify(self, candidate: ProxyEndpoint) -> float:
            del candidate
            raise QualificationFailure(QualificationFailureKind.REPUTATION, "challenged")

    runtime = RouteQualificationRuntime(
        pool,
        {static: StaticProbe(), full_detail: FullDetailProbe()},
        warm_target=1,
    )

    await runtime.ensure_warm(full_detail)

    assert pool.has_capability(route.id, static) is False
    assert pool.capability_is_in_cooldown(route.id, static) is True
    assert pool.capability_is_in_cooldown(route.id, full_detail) is True
    await runtime.close()


@pytest.mark.asyncio
async def test_route_qualification_runtime_coalesces_refill_for_capability() -> None:
    from jobili.egress.qualification import RouteQualificationRuntime
    from jobili.proxy import ProxyPool, RouteCapability

    capability = RouteCapability("eluta", "full-detail", "browser")
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    class Probe:
        async def qualify(self, route: ProxyEndpoint) -> float:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return 1.0

    route = ProxyEndpoint(
        id="coalesce", url="socks5h://127.0.0.1:25100", source="public",
        observed_exit_ip="198.51.100.100", rps=100,
    )
    pool = ProxyPool((route,))
    runtime = RouteQualificationRuntime(pool, {capability: Probe()}, warm_target=1)
    await runtime.start()
    for _ in range(20):
        runtime.notify_routes_changed()
    await asyncio.wait_for(started.wait(), timeout=0.5)
    await asyncio.sleep(0.02)
    assert runtime.metrics()["active_refill_tasks"] == 1
    assert runtime.metrics()["active_refill_capabilities"] == [capability.key]
    release.set()
    await asyncio.sleep(0.05)
    assert calls == 1
    await runtime.close()


@pytest.mark.asyncio
async def test_route_qualification_continues_past_count_target_until_capacity_target_is_met() -> None:
    from jobili.egress.qualification import RouteQualificationRuntime
    from jobili.proxy import ProxyPool, RouteCapability

    capability = RouteCapability("eluta", "full-detail", "browser")
    routes = tuple(
        ProxyEndpoint(
            id=f"capacity-{index}",
            url=f"socks5h://capacity-{index}.example:1080",
            observed_exit_ip=f"198.51.100.{180 + index}",
            rps=100,
        )
        for index in range(3)
    )
    pool = ProxyPool(routes)
    calls: list[str] = []

    class Probe:
        async def qualify(self, route: ProxyEndpoint) -> float:
            calls.append(route.id)
            return 1000.0

    runtime = RouteQualificationRuntime(
        pool,
        {capability: Probe()},
        concurrency=1,
        warm_target=1,
        capacity_targets_rps={capability: 2.0},
        capacity_max_in_flight_per_exit={capability: 1},
    )

    await runtime.ensure_warm(capability)

    assert len(calls) == 2
    assert pool.available_capability_exit_count(capability) == 2
    assert pool.estimated_capability_capacity_rps(capability, max_in_flight_per_exit=1) == pytest.approx(2.0)
    await runtime.close()


@pytest.mark.asyncio
async def test_route_qualification_interleaves_sources_before_reusing_same_source() -> None:
    from jobili.egress.qualification import RouteQualificationRuntime
    from jobili.proxy import ProxyPool, RouteCapability

    capability = RouteCapability("eluta", "full-detail", "browser")
    routes = (
        ProxyEndpoint(id="public-1", url="http://p1:8080", source="public", rps=100),
        ProxyEndpoint(id="public-2", url="http://p2:8080", source="public", rps=100),
        ProxyEndpoint(id="tor-1", url="socks5h://t1:1080", source="tor", rps=100),
        ProxyEndpoint(id="tor-2", url="socks5h://t2:1080", source="tor", rps=100),
        ProxyEndpoint(id="nord-1", url="socks5h://n1:1080", source="nord_socks", rps=100),
    )
    pool = ProxyPool(routes)
    calls: list[str] = []

    class Probe:
        async def qualify(self, route: ProxyEndpoint) -> float:
            calls.append(route.source)
            return 100.0

    runtime = RouteQualificationRuntime(
        pool,
        {capability: Probe()},
        concurrency=1,
        warm_target=3,
        source_diversity_targets={capability: 3},
    )

    await runtime.ensure_warm(capability)

    assert calls[:3] == ["public", "tor", "nord_socks"]
    assert pool.available_capability_source_count(capability) == 3
    await runtime.close()


@pytest.mark.asyncio
async def test_route_qualification_bounds_a_stalled_probe_so_the_pass_continues() -> None:
    from jobili.egress.qualification import RouteQualificationRuntime
    from jobili.proxy import ProxyPool, RouteCapability

    capability = RouteCapability("eluta", "full-detail", "browser")
    never = asyncio.Event()
    calls: list[str] = []

    class Probe:
        async def qualify(self, route: ProxyEndpoint) -> float:
            calls.append(route.id)
            if route.id == "stalled":
                await never.wait()  # e.g. a lease or route session that is never released
            return 10.0

    stalled = ProxyEndpoint(
        id="stalled", url="socks5h://stalled.example:1080", source="public",
        observed_exit_ip="198.51.100.230", rps=100,
    )
    healthy = ProxyEndpoint(
        id="healthy", url="socks5h://healthy.example:1080", source="public",
        observed_exit_ip="198.51.100.231", rps=100,
    )
    pool = ProxyPool((stalled, healthy))
    runtime = RouteQualificationRuntime(
        pool, {capability: Probe()}, concurrency=1, warm_target=1, probe_timeout_seconds=0.05,
    )

    await asyncio.wait_for(runtime.ensure_warm(capability), timeout=2)

    assert calls == ["stalled", "healthy"]
    assert pool.available_capability_exit_count(capability) == 1
    assert runtime.metrics()["qualification_probe_timeout_count"] == 1
    # Where the probe stalled is unknown, so the exit is not penalised.
    assert pool.capability_is_in_cooldown(stalled.id, capability) is False
    await runtime.close()


@pytest.mark.asyncio
async def test_route_qualification_probe_timeout_raised_by_probe_is_still_a_failure() -> None:
    from jobili.egress.qualification import RouteQualificationRuntime
    from jobili.proxy import ProxyPool, RouteCapability

    capability = RouteCapability("jobbank", "browser", "browser")

    class Probe:
        async def qualify(self, route: ProxyEndpoint) -> float:
            del route
            raise TimeoutError("probe's own navigation budget")

    route = ProxyEndpoint(
        id="slow", url="socks5h://slow.example:1080", source="public",
        observed_exit_ip="198.51.100.232", rps=100,
    )
    pool = ProxyPool((route,))
    runtime = RouteQualificationRuntime(pool, {capability: Probe()}, warm_target=1)

    await runtime.ensure_warm(capability)

    assert runtime.metrics()["qualification_probe_timeout_count"] == 0
    assert pool.capability_is_in_cooldown(route.id, capability) is True
    await runtime.close()


@pytest.mark.asyncio
async def test_route_qualification_pass_picks_up_routes_added_while_it_runs() -> None:
    from jobili.egress.qualification import RouteQualificationRuntime
    from jobili.proxy import ProxyPool, RouteCapability

    capability = RouteCapability("eluta", "full-detail", "browser")
    calls: list[str] = []
    fresh = ProxyEndpoint(
        id="nord:fresh", url="socks5h://fresh.example:1080", source="nord",
        observed_exit_ip="198.51.100.241", rps=100,
    )
    pool = ProxyPool(
        tuple(
            ProxyEndpoint(
                id=f"gated-{index}", url=f"socks5h://gated-{index}.example:1080", source="public",
                observed_exit_ip=f"198.51.100.{242 + index}", rps=100,
            )
            for index in range(3)
        )
    )

    class Probe:
        async def qualify(self, route: ProxyEndpoint) -> float:
            calls.append(route.id)
            if route.id == "gated-0":
                # A rotated tunnel appears while the pass is still working through stale exits.
                await pool.reconcile_source("nord", (fresh,))
            if route.id.startswith("gated"):
                raise RuntimeError("apply gate")
            return 10.0

    runtime = RouteQualificationRuntime(pool, {capability: Probe()}, concurrency=1, warm_target=1)

    await runtime.ensure_warm(capability)

    # The new source is interleaved right after the first probe instead of waiting for the
    # next pass behind every stale public exit.
    assert calls[:2] == ["gated-0", fresh.id]
    assert pool.has_capability(fresh.id, capability) is True
    await runtime.close()


@pytest.mark.asyncio
async def test_route_qualification_stops_pass_when_shared_prerequisite_is_unavailable() -> None:
    from jobili.egress.qualification import (
        QualificationFailure,
        QualificationFailureKind,
        RouteQualificationRuntime,
    )
    from jobili.proxy import ProxyPool, RouteCapability

    capability = RouteCapability("eluta", "full-detail", "browser")
    calls: list[str] = []

    class Probe:
        async def qualify(self, route: ProxyEndpoint) -> float:
            calls.append(route.id)
            raise QualificationFailure(
                QualificationFailureKind.INCONCLUSIVE,
                "no probe target",
                prerequisite_unavailable=True,
            )

    routes = tuple(
        ProxyEndpoint(
            id=f"candidate-{index}", url=f"socks5h://candidate-{index}.example:1080",
            source="public", observed_exit_ip=f"198.51.100.{250 + index}", rps=100,
        )
        for index in range(5)
    )
    pool = ProxyPool(routes)
    runtime = RouteQualificationRuntime(pool, {capability: Probe()}, concurrency=2, warm_target=1)

    await runtime.ensure_warm(capability)

    assert calls == ["candidate-0", "candidate-1"]
    assert all(not pool.capability_is_in_cooldown(route.id, capability) for route in routes)
    await runtime.close()


@pytest.mark.asyncio
async def test_capability_scoped_probe_failure_keeps_sibling_provider_capability() -> None:
    from jobili.egress.qualification import (
        QualificationFailure,
        QualificationFailureKind,
        RouteQualificationRuntime,
    )
    from jobili.proxy import ProxyPool, RouteCapability

    static = RouteCapability("eluta", "static", "static")
    full_detail = RouteCapability("eluta", "full-detail", "browser")
    route = ProxyEndpoint(
        id="apply-gated", url="http://proxy.example:8080", observed_exit_ip="198.51.100.221",
        source="public", rps=100,
    )
    pool = ProxyPool((route,))
    await pool.qualify(route.id, static, ttl_seconds=900, latency_ms=10)

    class StaticProbe:
        async def qualify(self, candidate: ProxyEndpoint) -> float:
            del candidate
            return 10

    class FullDetailProbe:
        async def qualify(self, candidate: ProxyEndpoint) -> float:
            del candidate
            raise QualificationFailure(
                QualificationFailureKind.REPUTATION, "apply redirect did not leave Eluta",
                capability_scoped=True,
            )

    runtime = RouteQualificationRuntime(
        pool, {static: StaticProbe(), full_detail: FullDetailProbe()}, warm_target=1,
    )

    await runtime.ensure_warm(full_detail)

    assert pool.has_capability(route.id, static) is True
    assert pool.capability_is_in_cooldown(route.id, full_detail) is True
    await runtime.close()


@pytest.mark.asyncio
async def test_eluta_full_detail_probe_apply_gate_is_capability_scoped_and_target_gap_is_shared() -> None:
    from contextlib import asynccontextmanager

    import aiolimiter

    from jobili.browser.protocol import BrowserRedirectResponse, BrowserResponse
    from jobili.egress.qualification import (
        ElutaFullDetailProbe,
        ElutaProbeTarget,
        QualificationFailure,
        QualificationFailureKind,
    )
    from jobili.proxy import ProxyPool

    fixture_dir = Path(__file__).parents[1] / "fixtures" / "eluta"
    detail_html = (fixture_dir / "ajax_detail.html").read_text()
    target = ElutaProbeTarget(
        provider_job_id="6f2d0463-ef18-4a18-af6e-47b75c55c15a",
        detail_url="https://www.eluta.ca/spl/6f2d0463-ef18-4a18-af6e-47b75c55c15a?ajax=1",
        apply_url="https://www.eluta.ca/direct/i?i=6f2d0463-ef18-4a18-af6e-47b75c55c15a&imo=12",
    )

    class Supplier:
        available = True

        async def get(self) -> ElutaProbeTarget:
            if not self.available:
                raise RuntimeError("no qualified static route")
            return target

    class WarmSession:
        async def fetch_response(self, url: str, *, max_redirects: int = 10) -> BrowserResponse:
            del max_redirects
            return BrowserResponse(
                url=url, final_url=url, html=detail_html, text="", title="",
                verdict="", is_challenge=False, duration_ms=5, status=200, strategy="browser-http",
            )

        async def resolve_redirect(self, url: str, *, max_redirects: int = 10) -> BrowserRedirectResponse:
            del url, max_redirects
            return BrowserRedirectResponse(
                final_url="https://www.eluta.ca/sandbox?destination=x", status=200, duration_ms=4
            )

    class Browser:
        navigations = 0

        async def navigate_response(self, url: str, **kwargs: object) -> BrowserResponse:
            del kwargs
            Browser.navigations += 1
            return BrowserResponse(
                url=url, final_url=url, html=detail_html, text="ok", title="ok",
                verdict="pass", is_challenge=False, duration_ms=5,
            )

        @asynccontextmanager
        async def route_session(self, route: ProxyEndpoint):
            del route
            yield WarmSession()

    route = ProxyEndpoint(
        id="public-gated", url="socks5h://gated.example:1080", source="public",
        observed_exit_ip="198.51.100.222", rps=100,
    )
    supplier = Supplier()
    background = aiolimiter.AsyncLimiter(1, 60)
    probe = ElutaFullDetailProbe(
        Browser(), supplier, pool=ProxyPool((route,)), background_limiter=background,  # type: ignore[arg-type]
    )

    with pytest.raises(QualificationFailure) as gated:
        await probe.qualify(route)
    assert gated.value.kind is QualificationFailureKind.REPUTATION
    assert gated.value.capability_scoped is True

    supplier.available = False
    navigations = Browser.navigations
    with pytest.raises(QualificationFailure) as missing:
        await asyncio.wait_for(probe.qualify(route), timeout=1)
    assert missing.value.kind is QualificationFailureKind.INCONCLUSIVE
    assert missing.value.prerequisite_unavailable is True
    # The target gap is detected before the background budget (here exhausted) is spent.
    assert Browser.navigations == navigations
