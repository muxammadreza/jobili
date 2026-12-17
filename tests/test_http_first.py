"""HTTP-first retrieval: route-affine HTTP sessions, provider selection and bounded browser fallback.

Every network test here runs against an in-process origin reached only through an in-process SOCKS5
proxy (``tests.netfixtures``): the providers ask for the real hostnames (``www.eluta.ca``,
``www.jobbank.gc.ca``), the proxy records each CONNECT (and so proves the hostname, not an address,
left this process), and the origin records each request it served (and so proves nothing reached
it without the proxy). The origin speaks plain HTTP, so the curl session factory below rewrites
``https://`` to ``http://`` on the wire; everything above it - target validation, redirects,
classification, parsing - sees the production URLs.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import stamina

from jobili.browser.client import _await_native_completion
from jobili.browser.errors import BrowserBudgetExhaustedError, BrowserTransientError
from jobili.browser.protocol import BrowserResponse
from jobili.config import Settings, settings
from jobili.egress.qualification import (
    ELUTA_FULL_DETAIL,
    ELUTA_FULL_DETAIL_HTTP,
    ELUTA_FULL_DETAIL_REQUESTS,
    ELUTA_STATIC,
    JOBBANK_BROWSER,
    JOBBANK_HTTP,
    ElutaFullDetailProbe,
    ElutaProbeTarget,
    JobBankHttpProbe,
    QualificationFailure,
    QualificationFailureKind,
)
from jobili.providers.eluta.html_search import (
    build_html_search_url,
    parse_html_search_or_raise,
    parse_html_search_page,
)
from jobili.providers.eluta.http import ElutaHttpClient
from jobili.providers.eluta.provider import ElutaProvider
from jobili.providers.eluta.routing import build_eluta_detail_requirement, build_eluta_search_requirement
from jobili.providers.jobbank.provider import JobBankProvider
from jobili.providers.response import ProviderOperationError, ProviderResponseKind
from jobili.proxy import (
    EgressRouter,
    ProxyEndpoint,
    ProxyPool,
    ProxyUnavailableError,
    QualificationRecord,
    RouteCapability,
)
from jobili.retrieval.errors import RenderUnavailableError, RouteFetchRefusedError, RouteFetchTransientError
from jobili.retrieval.plan import RetrievalPlan
from jobili.retrieval.strategy import BrowserFallbackGate, RetrievalMetrics, RetrievalStrategy
from jobili.transport.curl import create_route_curl_session
from jobili.transport.route_session import HttpRouteSessionClient, route_proxy_url, validate_public_target

from .netfixtures import (
    LocalHttpConnectProxy,
    LocalOrigin,
    LocalSocks5Proxy,
    OriginRequest,
    OriginResponse,
    unused_local_port,
)

FIXTURES = Path(__file__).parent / "fixtures"
GUID = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"
DETAIL_URL = f"https://www.eluta.ca/spl/software-developer-{GUID}"
AJAX_DETAIL_HTML = (FIXTURES / "eluta" / "ajax_detail.html").read_text()
ATS_URL = "https://ats.example.org/job/1"


# --------------------------------------------------------------------------- harness


class _PlainHttpOnTheWire:
    """Test-only: the in-process origin speaks HTTP, so the scheme is downgraded at the socket."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    async def request(self, method: str, url: str, **kwargs: Any) -> Any:
        return await self._inner.request(method, url.replace("https://", "http://", 1), **kwargs)

    async def close(self) -> None:
        await self._inner.close()


def _session_factory(*, proxy: str, max_clients: int, max_response_bytes: int) -> _PlainHttpOnTheWire:
    return _PlainHttpOnTheWire(
        create_route_curl_session(proxy=proxy, max_clients=max_clients, max_response_bytes=max_response_bytes)
    )


def _sessions(**kwargs: Any) -> HttpRouteSessionClient:
    options: dict[str, Any] = {"session_factory": _session_factory, "request_timeout_seconds": 5.0}
    options.update(kwargs)
    return HttpRouteSessionClient(**options)


class NoBrowser:
    """A BrowserOxide stand-in that fails the test if anything asks it for work."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def route_session(self, route: ProxyEndpoint) -> Any:
        self.calls.append(f"route_session:{route.id}")
        raise AssertionError("BrowserOxide route session used on the HTTP-first path")

    async def navigate_response(self, url: str, **_kwargs: Any) -> BrowserResponse:
        self.calls.append(f"navigate:{url}")
        raise AssertionError("BrowserOxide render used on the HTTP-first path")

    async def retire_route_session(self, route_id: str) -> None:
        del route_id

    async def close(self) -> None:
        return None


class RecordingBrowser(NoBrowser):
    """A BrowserOxide stand-in whose renders answer ``html`` (and record concurrency)."""

    def __init__(self, html: str, *, delay: float = 0.0, error: Exception | None = None) -> None:
        super().__init__()
        self._html = html
        self._delay = delay
        self._error = error
        self.active = 0
        self.max_active = 0

    async def navigate_response(self, url: str, **kwargs: Any) -> BrowserResponse:
        assert kwargs.get("route") is not None, "a render must name its route"
        self.calls.append(f"navigate:{url}")
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self._delay:
                await asyncio.sleep(self._delay)
            if self._error is not None:
                raise self._error
            return BrowserResponse(
                url=url,
                final_url=url,
                html=self._html,
                text="",
                title="",
                verdict="pass",
                is_challenge=False,
                duration_ms=1.0,
                status=200,
                strategy="browser",
            )
        finally:
            self.active -= 1


def _endpoint(proxy_url: str, *, route_id: str = "manual-a", exit_ip: str = "198.51.100.10") -> ProxyEndpoint:
    return ProxyEndpoint(id=route_id, url=proxy_url, source="manual", observed_exit_ip=exit_ip, rps=100)


def _pool(*endpoints: ProxyEndpoint, capabilities: tuple[RouteCapability, ...]) -> ProxyPool:
    pool = ProxyPool(endpoints)
    for endpoint in endpoints:
        for capability in capabilities:
            pool._states[endpoint.id].qualifications[capability] = QualificationRecord(0, 10**12, 1.0)
    return pool


@asynccontextmanager
async def _network() -> AsyncIterator[tuple[LocalOrigin, LocalSocks5Proxy]]:
    async with LocalOrigin() as origin, LocalSocks5Proxy(target_port=origin.port) as socks:
        socks.target_port = origin.port
        yield origin, socks


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    stamina.set_testing(True, attempts=4, cap=True)
    monkeypatch.setattr(settings, "jobili_eluta_detail_retry_timeout_seconds", 1.0)
    monkeypatch.setattr(settings, "jobili_jobbank_route_retry_timeout_seconds", 1.0)
    yield
    stamina.set_testing(False)


def _query(request: OriginRequest) -> dict[str, list[str]]:
    return parse_qs(urlsplit(request.target).query)


def _rss(page: int, ids: list[str], *, total: int, per_page: int = 2) -> str:
    items = "".join(
        f"<item><title>Developer {index}</title>"
        f"<link>https://www.eluta.ca/spl/developer-{job_id}?imo=4</link>"
        "<employer>Acme Inc.</employer><location>Toronto, ON</location>"
        "<description>Build services.</description>"
        f'<guid isPermaLink="false">{job_id}</guid>'
        "<pubDate>Mon, 08 Jun 2026 10:00:00 GMT</pubDate></item>"
        for index, job_id in enumerate(ids)
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<rss version="2.0" xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/"><channel>'
        "<title>Eluta.ca search results</title>"
        f"<opensearch:totalResults>{total}</opensearch:totalResults>"
        f"<opensearch:startIndex>{(page - 1) * per_page + 1}</opensearch:startIndex>"
        f"<opensearch:itemsPerPage>{per_page}</opensearch:itemsPerPage>"
        f"{items}</channel></rss>"
    )


def _listing(ids: list[str], *, next_page: int | None) -> str:
    cards = "".join(
        f'<div class="organic-job" data-url="/spl/developer-{job_id}?imo=1">'
        f'<a class="lk-job-title" data-url="/spl/developer-{job_id}?imo=1">Developer {job_id[:4]}</a>'
        '<a class="employer">Acme Inc.</a><span class="location">Toronto, ON</span>'
        '<span class="description">Build services.</span>'
        '<span class="position-salary">$90,000 - $110,000</span></div>'
        for job_id in ids
    )
    pager = f'<a id="pager-next" href="/search?q=developer&amp;pg={next_page}">Next</a>' if next_page else ""
    return f'<html><body><div id="organic-jobs">{cards}</div>{pager}</body></html>'


def _job_ids(count: int, *, offset: int = 0) -> list[str]:
    return [f"{index + offset:032x}" for index in range(count)]


def _eluta_provider(
    pool: ProxyPool,
    sessions: HttpRouteSessionClient,
    *,
    browser: Any | None = None,
    search_source: str = "opensearch",
    html_fallback: bool = True,
    metrics: RetrievalMetrics | None = None,
) -> ElutaProvider:
    return ElutaProvider(
        browser or NoBrowser(),
        router=EgressRouter(pool),
        search_requirement=build_eluta_search_requirement(detail_capability=ELUTA_FULL_DETAIL_HTTP),
        detail_requirement=build_eluta_detail_requirement(detail_capability=ELUTA_FULL_DETAIL_HTTP),
        http=ElutaHttpClient(proxy_pool=pool, route_sessions=sessions),
        detail_sessions=sessions,
        search_source=search_source,  # type: ignore[arg-type]
        search_html_fallback=html_fallback,
        retrieval_metrics=metrics,
    )


def _serve_eluta_detail(origin: LocalOrigin, *, detail: OriginResponse | None = None) -> None:
    origin.routes[f"/spl/software-developer-{GUID}"] = detail or OriginResponse(200, AJAX_DETAIL_HTML)
    origin.routes["/direct/i"] = OriginResponse(302, "", {"location": "/direct/step?x=1"})
    origin.routes["/direct/step"] = OriginResponse(302, "", {"location": ATS_URL})


ELUTA_CAPABILITIES = (ELUTA_STATIC, ELUTA_FULL_DETAIL_HTTP)


# ----------------------------------------------- 1. HTTP-only Eluta search and pagination


@pytest.mark.asyncio
async def test_http_eluta_opensearch_paginates_through_one_route_session() -> None:
    ids = _job_ids(5)
    async with _network() as (origin, socks):

        def feed(request: OriginRequest) -> OriginResponse:
            page = int(_query(request)["pg"][0])
            return OriginResponse(
                200, _rss(page, ids[(page - 1) * 2 : page * 2], total=5), {"content-type": "application/rss+xml"}
            )

        origin.routes["/opensearch"] = feed
        endpoint = _endpoint(socks.url)
        pool = _pool(endpoint, capabilities=ELUTA_CAPABILITIES)
        sessions = _sessions()
        metrics = RetrievalMetrics()
        provider = _eluta_provider(pool, sessions, metrics=metrics)

        results = await provider.search("developer", "Toronto, ON", max_results=5)

        assert [result.provider_job_id for result in results] == ids
        assert all(result.posting_date is not None for result in results)
        assert [_query(request)["pg"][0] for request in origin.requests] == ["1", "2", "3"]
        assert all(request.headers["host"] == "www.eluta.ca" for request in origin.requests)
        assert sessions.metrics()["http_sessions_created_total"] == 1
        assert metrics.count("eluta", "search", RetrievalStrategy.API, "ok") == 3
        await sessions.close()


@pytest.mark.asyncio
async def test_http_eluta_html_listing_paginates_with_salaries_and_keeps_query_operators() -> None:
    first, second = _job_ids(2), _job_ids(1, offset=10)
    async with _network() as (origin, socks):

        def listing(request: OriginRequest) -> OriginResponse:
            page = _query(request)["pg"][0]
            return OriginResponse(
                200, _listing(first, next_page=2) if page == "1" else _listing(second, next_page=None)
            )

        origin.routes["/search"] = listing
        pool = _pool(_endpoint(socks.url), capabilities=ELUTA_CAPABILITIES)
        sessions = _sessions()
        provider = _eluta_provider(pool, sessions, search_source="html")

        results = await provider.search('"platform engineer"', "Vancouver, BC", max_results=10, sort="newest")

        assert [result.provider_job_id for result in results] == [*first, *second]
        assert all(result.salary == "$90,000 - $110,000" for result in results)
        assert all(
            result.detail_url and result.detail_url.startswith("https://www.eluta.ca/spl/") for result in results
        )
        first_query = _query(origin.requests[0])
        assert first_query["q"] == ['"platform engineer" sort:post']
        assert first_query["l"] == ["Vancouver, BC"]
        assert len(origin.requests) == 2
        await sessions.close()


def test_html_listing_drops_cards_that_point_off_eluta_and_pagers_that_leave_search() -> None:
    raw = (
        '<div id="organic-jobs">'
        f'<div class="organic-job" data-url="https://evil.example/spl/x-{GUID}"><a class="lk-job-title">Bad</a></div>'
        f'<div class="organic-job" data-url="/spl/good-{GUID}"><a class="lk-job-title">Good</a></div>'
        '</div><a id="pager-next" href="https://www.eluta.ca/elsewhere?pg=2">Next</a>'
    )
    page = parse_html_search_page(raw)
    assert [item.title for item in page.items] == ["Good"]
    assert page.next_url is None
    title_query = parse_qs(urlsplit(build_html_search_url("data engineer", None, title_only=True)).query)
    assert title_query == {"q": ['title:"data engineer"'], "pg": ["1"]}


def test_html_listing_reads_elutas_no_results_page_as_empty_and_unknown_markup_as_drift() -> None:
    # The shape Eluta serves for a query with no match: no #organic-jobs, a div.noResults message.
    no_match = (
        '<div id="center"><div id="center-er"></div><table><tr><td>'
        '<div class="noResults">We don\'t currently have any results <span>for <span>x jobs</span>.</span></div>'
        "</td></tr></table></div>"
    )
    page = parse_html_search_or_raise(no_match)
    assert page.items == () and page.is_empty_result and not page.has_results_container
    with pytest.raises(ProviderOperationError) as drift:
        parse_html_search_or_raise('<div id="center"><p>Something else entirely</p></div>')
    assert drift.value.kind is ProviderResponseKind.CONTRACT_DRIFT


# ------------------------------------- 2./3. HTTP-only Eluta detail and apply URL resolution


@pytest.mark.asyncio
async def test_http_eluta_full_detail_is_one_route_affine_transaction_without_browseroxide() -> None:
    async with _network() as (origin, socks):
        _serve_eluta_detail(origin)
        pool = _pool(_endpoint(socks.url), capabilities=ELUTA_CAPABILITIES)
        sessions = _sessions()
        browser = NoBrowser()
        metrics = RetrievalMetrics()
        provider = _eluta_provider(pool, sessions, browser=browser, metrics=metrics)

        detail = await provider.get_detail(GUID, detail_url=DETAIL_URL)

        assert detail is not None
        assert detail.title == "Software Developer"
        assert detail.employer == "Acme Inc."
        assert detail.salary == "$100,000 - $120,000"
        assert detail.description and "reliable platform services" in detail.description
        assert detail.apply_url == ATS_URL
        assert detail.external_apply_url == ATS_URL
        assert detail.provider_apply_url == f"https://www.eluta.ca/direct/i?i={GUID}&imo=12"
        # The detail and both on-site redirect hops; the applicant site itself is never requested.
        assert [request.path.split("?")[0] for request in origin.requests] == [
            f"/spl/software-developer-{GUID}",
            "/direct/i",
            "/direct/step",
        ]
        assert {connect.host for connect in socks.connects} == {"www.eluta.ca"}
        assert browser.calls == []
        assert sessions.metrics()["http_sessions_created_total"] == 1
        assert provider.detail_strategy is RetrievalStrategy.HTTP
        assert metrics.count("eluta", "full_detail", RetrievalStrategy.HTTP, "ok") == 1
        await sessions.close()


@pytest.mark.asyncio
async def test_plain_http_target_through_an_http_proxy_is_tunnelled_never_forwarded() -> None:
    # A forwarding proxy sees the request itself and, when "transparent", adds X-Forwarded-For
    # with this machine's address: a plain-HTTP target must go through CONNECT like HTTPS does.
    async with LocalOrigin() as origin, LocalHttpConnectProxy(target_port=origin.port) as proxy:
        origin.routes["/job/1"] = OriginResponse(200, "<html><body>posting</body></html>")
        sessions = HttpRouteSessionClient(request_timeout_seconds=5.0)
        async with sessions.route_session(_endpoint(proxy.url)) as session:
            response = await session.fetch_response("http://jobs.example.org/job/1")
        assert response.status == 200
        assert "posting" in response.html
        assert proxy.forwarded == []
        assert [request.target for request in proxy.requests] == ["jobs.example.org:80"]
        assert all("x-forwarded-for" not in request.headers for request in origin.requests)
        await sessions.close()


@pytest.mark.asyncio
async def test_http_apply_redirect_to_a_non_public_target_is_never_followed() -> None:
    async with _network() as (origin, socks):
        origin.routes["/direct/i"] = OriginResponse(302, "", {"location": "http://127.0.0.1:9/admin"})
        sessions = _sessions()
        async with sessions.route_session(_endpoint(socks.url)) as session:
            redirect = await session.resolve_redirect(f"https://www.eluta.ca/direct/i?i={GUID}")
        assert redirect.final_url.startswith("https://www.eluta.ca/direct/i")
        assert redirect.status == 302
        assert [connect.host for connect in socks.connects] == ["www.eluta.ca"]
        assert sessions.metrics()["http_refused"] == 1
        await sessions.close()


@pytest.mark.asyncio
async def test_http_withheld_apply_link_is_served_without_url_after_three_exits() -> None:
    async with LocalOrigin() as origin:
        origin.routes[f"/spl/software-developer-{GUID}"] = OriginResponse(200, AJAX_DETAIL_HTML)
        origin.routes["/direct/i"] = OriginResponse(302, "", {"location": "/user-verification"})
        origin.routes["/user-verification"] = OriginResponse(200, "verify")
        proxies = [LocalSocks5Proxy(target_port=origin.port) for _ in range(3)]
        for proxy in proxies:
            await proxy.__aenter__()
        try:
            endpoints = [
                _endpoint(proxy.url, route_id=f"route-{index}", exit_ip=f"198.51.100.{20 + index}")
                for index, proxy in enumerate(proxies)
            ]
            pool = _pool(*endpoints, capabilities=ELUTA_CAPABILITIES)
            sessions = _sessions()
            provider = _eluta_provider(pool, sessions)

            detail = await provider.get_detail(GUID, detail_url=DETAIL_URL)

            assert detail is not None
            assert detail.apply_url is None
            assert detail.title == "Software Developer"
            detail_requests = [r for r in origin.requests if r.path.startswith("/spl/")]
            assert len(detail_requests) == 1  # parsed once, kept across the three exits
            assert sessions.metrics()["http_sessions_created_total"] == 3
            await sessions.close()
        finally:
            for proxy in proxies:
                await proxy.__aexit__(None, None, None)


# --------------------------------------------------------------- 4./6./7./13. Job Bank

JOBBANK_SEARCH_HTML = """
<html><body><main><div id="results-list-content">
  <p id="results-count">2 results</p>
  <article>
    <a class="resultJobItem" href="/jobsearch/jobposting/49615014?source=searchresults">
      <span class="noctitle">Software Developer</span>
    </a>
    <span class="business">Acme Inc.</span>
    <span class="location"><span class="wb-inv">Location</span>Toronto, ON</span>
    <span class="date">June 08, 2026</span>
  </article>
  <article>
    <a class="resultJobItem" href="/jobsearch/jobposting/49615015?source=searchresults">
      <span class="noctitle">Senior Developer</span>
    </a>
    <span class="business">Beta Corp</span>
    <span class="location">Vancouver (BC)</span>
    <span class="date">June 07, 2026</span>
  </article>
</div></main></body></html>
"""

JOBBANK_DETAIL_HTML = """
<html><body><main>
  <h1><span property="title">Software Developer</span></h1>
  <div property="hiringOrganization"><span property="name">Acme Inc.</span></div>
  <span property="datePosted" class="date">Posted on June 08, 2026</span>
  <ul class="job-posting-brief">
    <li><span class="wb-inv">Location</span>
      <span property="addressLocality">Toronto</span><span property="addressRegion">ON</span></li>
  </ul>
  <h2>Responsibilities</h2><h3>Tasks</h3><ul><li>Build applications</li></ul>
</main></body></html>
"""

JOBBANK_BROWSE_HTML = """
<html><body><main>
  <a href="/jobsearch/jobsearch?fmid=22327">1,932 jobs found in Burnaby</a>
  <a href="/jobsearch/jobsearch?fmid=39070">2876 Vancouver</a>
</main></body></html>
"""


def _jobbank(
    pool: ProxyPool,
    sessions: HttpRouteSessionClient,
    browser: Any,
    *,
    gate: BrowserFallbackGate | None = None,
    metrics: RetrievalMetrics | None = None,
    municipalities: Any | None = None,
) -> JobBankProvider:
    return JobBankProvider(
        browser,
        municipalities,
        router=EgressRouter(pool),
        http_sessions=sessions,
        capability=JOBBANK_HTTP,
        fallback_gate=gate or BrowserFallbackGate(concurrency=2, per_operation=1),
        retrieval_metrics=metrics,
    )


@pytest.mark.asyncio
async def test_http_jobbank_search_and_detail_never_touch_browseroxide() -> None:
    async with _network() as (origin, socks):
        origin.routes["/jobsearch/jobsearch"] = OriginResponse(200, JOBBANK_SEARCH_HTML)
        origin.routes["/jobsearch/jobposting/49615014"] = OriginResponse(200, JOBBANK_DETAIL_HTML)
        pool = _pool(_endpoint(socks.url), capabilities=(JOBBANK_HTTP,))
        sessions = _sessions()
        browser = NoBrowser()
        metrics = RetrievalMetrics()
        provider = _jobbank(pool, sessions, browser, metrics=metrics)

        results = await provider.search("developer", None, max_results=5)
        detail = await provider.get_detail("49615014")

        assert [result.title for result in results] == ["Software Developer", "Senior Developer"]
        assert detail is not None and detail.title == "Software Developer"
        assert browser.calls == []
        assert {connect.host for connect in socks.connects} == {"www.jobbank.gc.ca"}
        assert metrics.strategy_total(RetrievalStrategy.BROWSER) == 0
        assert metrics.count("jobbank", "search", RetrievalStrategy.HTTP, "ok") == 1
        assert metrics.count("jobbank", "detail", RetrievalStrategy.HTTP, "ok") == 1
        assert pool.has_capability("manual-a", JOBBANK_HTTP)
        await sessions.close()


@pytest.mark.asyncio
async def test_http_jobbank_renders_once_when_the_http_page_is_not_a_jobbank_page() -> None:
    async with _network() as (origin, socks):
        origin.routes["/jobsearch/jobposting/49615014"] = OriginResponse(200, "<html><div id='app'></div></html>")
        pool = _pool(_endpoint(socks.url), capabilities=(JOBBANK_HTTP,))
        sessions = _sessions()
        browser = RecordingBrowser(JOBBANK_DETAIL_HTML)
        gate = BrowserFallbackGate(concurrency=2, per_operation=1)
        metrics = RetrievalMetrics()
        provider = _jobbank(pool, sessions, browser, gate=gate, metrics=metrics)

        detail = await provider.get_detail("49615014")

        assert detail is not None and detail.title == "Software Developer"
        assert browser.calls == ["navigate:https://www.jobbank.gc.ca/jobsearch/jobposting/49615014"]
        assert gate.started == 1
        assert metrics.count("jobbank", "detail", RetrievalStrategy.BROWSER, "ok") == 1
        await sessions.close()


@pytest.mark.asyncio
async def test_http_jobbank_exhausted_fallback_budget_is_contract_drift_without_render_or_rotation() -> None:
    async with LocalOrigin() as origin:
        origin.routes["/jobsearch/jobposting/49615014"] = OriginResponse(200, "<html>maintenance</html>")
        async with (
            LocalSocks5Proxy(target_port=origin.port) as first,
            LocalSocks5Proxy(target_port=origin.port) as second,
        ):
            pool = _pool(
                _endpoint(first.url, route_id="a", exit_ip="198.51.100.30"),
                _endpoint(second.url, route_id="b", exit_ip="198.51.100.31"),
                capabilities=(JOBBANK_HTTP,),
            )
            sessions = _sessions()
            browser = RecordingBrowser(JOBBANK_DETAIL_HTML)
            gate = BrowserFallbackGate(concurrency=2, per_operation=0)
            provider = _jobbank(pool, sessions, browser, gate=gate)

            with pytest.raises(ProviderOperationError) as exc_info:
                await provider.get_detail("49615014")

            assert exc_info.value.kind is ProviderResponseKind.CONTRACT_DRIFT
            assert browser.calls == []
            assert len(origin.requests) == 1  # not retried on the second exit
            assert gate.refused == 1
            await sessions.close()


@pytest.mark.asyncio
async def test_http_jobbank_fallback_budget_is_per_operation_across_route_attempts() -> None:
    async with LocalOrigin() as origin:
        origin.routes["/jobsearch/jobposting/49615014"] = OriginResponse(200, "<html>shell</html>")
        async with (
            LocalSocks5Proxy(target_port=origin.port) as first,
            LocalSocks5Proxy(target_port=origin.port) as second,
        ):
            pool = _pool(
                _endpoint(first.url, route_id="a", exit_ip="198.51.100.32"),
                _endpoint(second.url, route_id="b", exit_ip="198.51.100.33"),
                capabilities=(JOBBANK_HTTP,),
            )
            sessions = _sessions()
            # The one allowed render fails on its budget: the route is not blamed, the operation
            # moves to the other exit, and there the spent budget refuses a second render.
            browser = RecordingBrowser("", error=BrowserBudgetExhaustedError("render budget"))
            gate = BrowserFallbackGate(concurrency=2, per_operation=1)
            provider = _jobbank(pool, sessions, browser, gate=gate)

            with pytest.raises(ProviderOperationError) as exc_info:
                await provider.get_detail("49615014")

            assert exc_info.value.kind is ProviderResponseKind.CONTRACT_DRIFT
            assert len(browser.calls) == 1
            assert len(origin.requests) == 2
            assert all(state.consecutive_failures == 0 for state in pool._states.values())
            await sessions.close()


@pytest.mark.asyncio
async def test_browser_fallback_gate_bounds_concurrent_renders_independently_of_http() -> None:
    async with _network() as (origin, socks):
        origin.routes["/jobsearch/jobposting/49615014"] = OriginResponse(200, "<html>shell</html>")
        pool = _pool(_endpoint(socks.url), capabilities=(JOBBANK_HTTP,))
        sessions = _sessions(concurrency=16)
        browser = RecordingBrowser(JOBBANK_DETAIL_HTML, delay=0.05)
        gate = BrowserFallbackGate(concurrency=1, per_operation=1)
        provider = _jobbank(pool, sessions, browser, gate=gate)

        details = await asyncio.gather(*(provider.get_detail("49615014") for _ in range(4)))

        assert all(detail is not None for detail in details)
        assert browser.max_active == 1
        assert gate.started == 4
        await sessions.close()


@pytest.mark.asyncio
async def test_http_jobbank_challenge_and_rate_limit_rotate_without_rendering() -> None:
    for status, kind in ((403, ProviderResponseKind.CHALLENGE), (429, ProviderResponseKind.RATE_LIMITED)):
        async with _network() as (origin, socks):
            origin.routes["/jobsearch/jobposting/49615014"] = OriginResponse(
                status, "blocked", {"retry-after": "120"} if status == 429 else {}
            )
            pool = _pool(_endpoint(socks.url), capabilities=(JOBBANK_HTTP,))
            sessions = _sessions()
            browser = RecordingBrowser(JOBBANK_DETAIL_HTML)
            provider = _jobbank(pool, sessions, browser)

            with pytest.raises(ProviderOperationError) as exc_info:
                await provider.get_detail("49615014")

            assert exc_info.value.kind is kind
            assert browser.calls == []
            assert pool.has_capability("manual-a", JOBBANK_HTTP) is False
            await sessions.close()


@asynccontextmanager
async def _slow_and_fast_jobbank_exits(
    slow_seconds: float,
) -> AsyncIterator[tuple[ProxyPool, LocalOrigin, LocalOrigin, LocalSocks5Proxy, LocalSocks5Proxy]]:
    """Two qualified exits: ``a`` (bound first) answers after ``slow_seconds``, ``b`` at once."""
    async with LocalOrigin() as slow_origin, LocalOrigin() as fast_origin:
        slow_origin.routes["/jobsearch/jobsearch"] = OriginResponse(
            200, JOBBANK_SEARCH_HTML, delay_seconds=slow_seconds
        )
        fast_origin.routes["/jobsearch/jobsearch"] = OriginResponse(200, JOBBANK_SEARCH_HTML)
        async with (
            LocalSocks5Proxy(target_port=slow_origin.port) as slow,
            LocalSocks5Proxy(target_port=fast_origin.port) as fast,
        ):
            pool = _pool(
                _endpoint(slow.url, route_id="a", exit_ip="198.51.100.40"),
                _endpoint(fast.url, route_id="b", exit_ip="198.51.100.41"),
                capabilities=(JOBBANK_HTTP,),
            )
            yield pool, slow_origin, fast_origin, slow, fast


@pytest.mark.asyncio
async def test_jobbank_search_without_hedging_spends_the_whole_budget_on_one_slow_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The live failure (2026-10-19): a search bound a qualified but slow exit (a Tor exit whose
    # Job Bank answer took >20 s, bound while the Nord exits were busy) and waited on it until
    # search_jobs' provider budget cancelled the provider. The faster exit was never tried.
    monkeypatch.setattr(settings, "jobili_jobbank_search_hedge_after_seconds", 0.0)
    async with _slow_and_fast_jobbank_exits(3.0) as (pool, slow_origin, fast_origin, _slow, _fast):
        sessions = _sessions()
        provider = _jobbank(pool, sessions, NoBrowser())

        with pytest.raises(TimeoutError):
            async with asyncio.timeout(1.0):
                await provider.search("developer", None, max_results=5)

        assert len(slow_origin.requests) == 1
        assert fast_origin.requests == []
        await sessions.close()


@pytest.mark.asyncio
async def test_jobbank_search_hedges_a_slow_exit_onto_another_exit_within_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "jobili_jobbank_search_hedge_after_seconds", 0.2)
    async with _slow_and_fast_jobbank_exits(3.0) as (pool, slow_origin, fast_origin, slow, fast):
        sessions = _sessions()
        browser = NoBrowser()
        metrics = RetrievalMetrics()
        provider = _jobbank(pool, sessions, browser, metrics=metrics)

        async with asyncio.timeout(1.0):
            results = await provider.search("developer", None, max_results=5)

        assert [result.title for result in results] == ["Software Developer", "Senior Developer"]
        assert len(slow_origin.requests) == 1
        assert len(fast_origin.requests) == 1
        # Plain HTTP on both exits: no render dodged the slow one, and nothing left a proxy.
        assert browser.calls == []
        assert {connect.host for connect in (*slow.connects, *fast.connects)} == {"www.jobbank.gc.ca"}
        assert metrics.count("jobbank", "search", RetrievalStrategy.HTTP, "ok") == 1
        assert metrics.count("jobbank", "search", RetrievalStrategy.HTTP, "abandoned") == 1
        # The abandoned exit was slow, not broken: it keeps its capability, and both are released
        # once the cancelled attempt has unwound (the winner did not wait for it).
        await asyncio.sleep(0.1)
        assert pool.has_capability("a", JOBBANK_HTTP)
        assert all(state.bound_operations == 0 and state.in_flight == 0 for state in pool._states.values())
        await sessions.close()


@pytest.mark.asyncio
async def test_jobbank_search_counts_an_exit_abandoned_after_the_slow_threshold_as_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Live (production mix, 2026-10-19): an exit that hung until the search budget cancelled it
    # had nothing recorded against it and was bound first again by the next search, which then
    # hung on it too and timed out.
    monkeypatch.setattr(settings, "jobili_jobbank_search_hedge_after_seconds", 0.4)
    monkeypatch.setattr(settings, "jobili_jobbank_search_slow_attempt_seconds", 0.3)
    async with _slow_and_fast_jobbank_exits(3.0) as (pool, slow_origin, fast_origin, _slow, _fast):
        sessions = _sessions()
        provider = _jobbank(pool, sessions, NoBrowser())

        async with asyncio.timeout(1.5):
            await provider.search("developer", None, max_results=5)
        await asyncio.sleep(0.1)
        # Slow, not broken: it keeps its capability, but the next search tries the other exit first.
        assert pool._states["a"].consecutive_failures == 1
        assert pool._states["b"].consecutive_failures == 0
        assert pool.has_capability("a", JOBBANK_HTTP)

        async with asyncio.timeout(0.3):
            await provider.search("developer", None, max_results=5)
        assert len(slow_origin.requests) == 1
        assert len(fast_origin.requests) == 2
        await sessions.close()


@pytest.mark.asyncio
async def test_jobbank_search_hedges_onto_a_third_exit_when_two_are_slow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "jobili_jobbank_search_hedge_after_seconds", 0.1)
    async with LocalOrigin() as slow_origin, LocalOrigin() as fast_origin:
        slow_origin.routes["/jobsearch/jobsearch"] = OriginResponse(200, JOBBANK_SEARCH_HTML, delay_seconds=3.0)
        fast_origin.routes["/jobsearch/jobsearch"] = OriginResponse(200, JOBBANK_SEARCH_HTML)
        async with (
            LocalSocks5Proxy(target_port=slow_origin.port) as slow_a,
            LocalSocks5Proxy(target_port=slow_origin.port) as slow_b,
            LocalSocks5Proxy(target_port=fast_origin.port) as fast,
        ):
            pool = _pool(
                _endpoint(slow_a.url, route_id="a", exit_ip="198.51.100.44"),
                _endpoint(slow_b.url, route_id="b", exit_ip="198.51.100.45"),
                _endpoint(fast.url, route_id="c", exit_ip="198.51.100.46"),
                capabilities=(JOBBANK_HTTP,),
            )
            sessions = _sessions()
            provider = _jobbank(pool, sessions, NoBrowser())

            async with asyncio.timeout(1.0):
                results = await provider.search("developer", None, max_results=5)

            assert len(results) == 2
            assert len(slow_origin.requests) == 2
            assert len(fast_origin.requests) == 1
            await sessions.close()


@pytest.mark.asyncio
async def test_jobbank_search_takes_a_trusted_exit_before_a_public_one() -> None:
    # Production mix (2026-10-19): qualified public proxies answered about a third of Job Bank
    # search attempts, trusted sources about two thirds, and the public routes outnumber them.
    async with LocalOrigin() as origin:
        origin.routes["/jobsearch/jobsearch"] = OriginResponse(200, JOBBANK_SEARCH_HTML)
        async with (
            LocalSocks5Proxy(target_port=origin.port) as public,
            LocalSocks5Proxy(target_port=origin.port) as tor,
        ):
            pool = _pool(
                ProxyEndpoint(
                    id="public-a",
                    url=public.url,
                    source="public",
                    observed_exit_ip="198.51.100.47",
                    rps=100,
                    trust_class="untrusted_public",
                ),
                ProxyEndpoint(id="tor-a", url=tor.url, source="tor", observed_exit_ip="198.51.100.48", rps=100),
                capabilities=(JOBBANK_HTTP,),
            )
            # The public route also looks better on every load-order key.
            pool._states["tor-a"].qualifications[JOBBANK_HTTP] = QualificationRecord(0, 10**12, 5000.0)
            sessions = _sessions()
            provider = _jobbank(pool, sessions, NoBrowser())
            for _ in range(3):
                await provider.search("developer", None, max_results=5)
            assert len(origin.requests) == 3
            assert public.connects == []
            assert tor.connects
            await sessions.close()


class _DrainingNativeBrowser(NoBrowser):
    """Browser-mode stand-in: route ``a``'s native fetch cannot be interrupted; like BrowserOxide's,
    a cancelled one drains to completion first (``_await_native_completion``)."""

    def __init__(self, drain_seconds: float) -> None:
        super().__init__()
        self._drain_seconds = drain_seconds
        self.drained: list[str] = []

    @asynccontextmanager
    async def _session(self, route: ProxyEndpoint) -> AsyncIterator[Any]:
        browser = self

        class Session:
            async def fetch_response(self, url: str, *, max_redirects: int = 10) -> BrowserResponse:
                browser.calls.append(f"native:{route.id}")
                if route.id == "a":
                    native = asyncio.create_task(asyncio.sleep(browser._drain_seconds))
                    native.add_done_callback(lambda _task: browser.drained.append(route.id))
                    await _await_native_completion(native)
                return BrowserResponse(
                    url=url,
                    final_url=url,
                    html=JOBBANK_SEARCH_HTML,
                    text="",
                    title="",
                    verdict="",
                    is_challenge=False,
                    duration_ms=1.0,
                    status=200,
                    strategy="browser-http",
                )

        yield Session()

    def route_session(self, route: ProxyEndpoint) -> Any:
        return self._session(route)


@pytest.mark.asyncio
async def test_browser_mode_jobbank_search_hedge_does_not_wait_for_the_draining_loser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # BrowserOxide's native fetch drains to completion when cancelled, so the winning answer
    # must not wait for the losing attempt to unwind.
    monkeypatch.setattr(settings, "jobili_jobbank_search_hedge_after_seconds", 0.1)
    pool = _pool(
        _endpoint("socks5://127.0.0.1:9", route_id="a", exit_ip="198.51.100.42"),
        _endpoint("socks5://127.0.0.1:9", route_id="b", exit_ip="198.51.100.43"),
        capabilities=(JOBBANK_BROWSER,),
    )
    browser = _DrainingNativeBrowser(drain_seconds=1.0)
    provider = JobBankProvider(browser, router=EgressRouter(pool))

    async with asyncio.timeout(0.6):
        results = await provider.search("developer", None, max_results=5)

    assert len(results) == 2
    assert browser.calls == ["native:a", "native:b"]
    assert browser.drained == []
    await asyncio.sleep(1.1)
    assert browser.drained == ["a"]
    assert all(state.bound_operations == 0 and state.in_flight == 0 for state in pool._states.values())


@pytest.mark.asyncio
async def test_jobbank_search_replaces_a_failed_attempt_without_waiting_for_the_hedge_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "jobili_jobbank_search_hedge_after_seconds", 30.0)
    async with _slow_and_fast_jobbank_exits(0.0) as (pool, slow_origin, fast_origin, slow, _fast):
        slow.refuse = True
        sessions = _sessions()
        provider = _jobbank(pool, sessions, NoBrowser())

        async with asyncio.timeout(2.0):
            results = await provider.search("developer", None, max_results=5)

        assert len(results) == 2
        assert slow_origin.requests == []
        assert len(fast_origin.requests) == 1
        await sessions.close()


@pytest.mark.asyncio
async def test_http_jobbank_municipality_discovery_uses_http(tmp_path: Path) -> None:
    from jobili.storage.jobbank_municipalities import JobBankMunicipalityRepository

    class Municipalities(JobBankMunicipalityRepository):
        def __init__(self) -> None:
            self.replaced: list[tuple[str, int]] = []

        async def replace_province(self, province_code: str, records: list[dict[str, Any]]) -> int:
            self.replaced.append((province_code, len(records)))
            return len(records)

    async with _network() as (origin, socks):
        origin.routes["/browsejobs/province/BC"] = OriginResponse(200, JOBBANK_BROWSE_HTML)
        pool = _pool(_endpoint(socks.url), capabilities=(JOBBANK_HTTP,))
        sessions = _sessions()
        browser = NoBrowser()
        repository = Municipalities()
        provider = _jobbank(pool, sessions, browser, municipalities=repository)

        assert await provider._refresh_province_municipalities("BC") == 2
        assert repository.replaced == [("BC", 2)]
        assert browser.calls == []
        await sessions.close()


# ------------------------------------------------------------------ 5. WorkBC (API, httpx)


@pytest.mark.asyncio
async def test_workbc_api_client_for_a_retired_route_is_closed() -> None:
    import httpx

    from jobili.egress.qualification import WORKBC_STATIC
    from jobili.providers.workbc.provider import WorkBCProvider
    from jobili.transport.http import HttpTransport

    endpoint = ProxyEndpoint(id="workbc-a", url="socks5h://proxy.example:1080", source="manual", rps=100)
    pool = _pool(endpoint, capabilities=(WORKBC_STATIC,))
    clients: list[httpx.AsyncClient] = []

    def factory(proxy_url: str) -> httpx.AsyncClient:
        assert proxy_url == endpoint.url

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"result": [], "count": 0, "pageSize": 0}, request=request)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
        clients.append(client)
        return client

    transport = HttpTransport(router=EgressRouter(pool), client_factory=factory)
    assert await WorkBCProvider(transport).search("developer", "Vancouver, BC", max_results=1) == []
    assert len(clients) == 1 and not clients[0].is_closed

    await transport.retire_route(endpoint.id)

    assert clients[0].is_closed
    await transport.close()


# ------------------------------------------ 8. Route selection and session affinity


@pytest.mark.asyncio
async def test_route_sessions_keep_cookies_on_their_own_exit() -> None:
    async with LocalOrigin() as origin:
        seen: list[tuple[str, str]] = []

        def page(request: OriginRequest) -> OriginResponse:
            exit_name = _query(request)["exit"][0]
            seen.append((exit_name, request.headers.get("cookie", "")))
            # Explicit, as Chrome sends it over HTTP/1.1: an HTTP/1.0-era front (Eluta's Squid)
            # closes the connection without it, and every request then reconnects through the exit.
            assert request.headers.get("connection") == "keep-alive"
            return OriginResponse(200, "ok", {"set-cookie": f"sid={exit_name}; Path=/"})

        origin.routes["/page"] = page
        async with LocalSocks5Proxy(target_port=origin.port) as a, LocalSocks5Proxy(target_port=origin.port) as b:
            sessions = _sessions()
            route_a = _endpoint(a.url, route_id="a", exit_ip="198.51.100.40")
            route_b = _endpoint(b.url, route_id="b", exit_ip="198.51.100.41")
            for route, name in ((route_a, "a"), (route_b, "b"), (route_a, "a"), (route_b, "b")):
                async with sessions.route_session(route) as session:
                    await session.fetch_response(f"https://www.eluta.ca/page?exit={name}")

            assert seen == [("a", ""), ("b", ""), ("a", "sid=a"), ("b", "sid=b")]
            assert len(a.connects) == 1 and len(b.connects) == 1  # keep-alive per exit
            assert sessions.metrics()["http_sessions_created_total"] == 2
            await sessions.close()


# --------------------------------------- 9. Zero direct requests when a proxy fails


@pytest.mark.asyncio
async def test_dead_proxy_fails_the_operation_without_any_direct_request() -> None:
    async with LocalOrigin() as origin:
        _serve_eluta_detail(origin)
        dead = f"socks5://127.0.0.1:{await unused_local_port()}"
        pool = _pool(_endpoint(dead), capabilities=ELUTA_CAPABILITIES)
        sessions = _sessions()
        provider = _eluta_provider(pool, sessions)

        with pytest.raises((BrowserTransientError, ProxyUnavailableError, ProviderOperationError)):
            await provider.get_detail(GUID, detail_url=DETAIL_URL)

        assert origin.requests == []
        assert sessions.metrics()["http_transport_failures"] >= 1
        await sessions.close()


@pytest.mark.asyncio
async def test_refused_socks_connect_sends_nothing_to_the_origin() -> None:
    async with _network() as (origin, socks):
        origin.routes["/opensearch"] = OriginResponse(200, _rss(1, _job_ids(1), total=1))
        socks.refuse = True
        pool = _pool(_endpoint(socks.url), capabilities=ELUTA_CAPABILITIES)
        sessions = _sessions()
        provider = _eluta_provider(pool, sessions)

        with pytest.raises(Exception):  # noqa: B017 - any failure, as long as nothing went direct
            await provider.search("developer", None, max_results=1)

        assert origin.requests == []
        assert [connect.host for connect in socks.connects] == ["www.eluta.ca"]
        await sessions.close()


@pytest.mark.parametrize(
    "proxy_url",
    ["", "direct://", "file:///etc/passwd", "http://", "socks5://user@"],
)
def test_route_without_a_usable_proxy_is_refused_before_any_client_exists(proxy_url: str) -> None:
    created: list[str] = []

    def factory(**kwargs: Any) -> Any:
        created.append(str(kwargs))
        raise AssertionError("no client may be created for an unusable proxy")

    sessions = HttpRouteSessionClient(session_factory=factory)
    with pytest.raises(RouteFetchRefusedError):
        sessions.route_session(ProxyEndpoint(id="broken", url=proxy_url, source="manual"))
    assert created == []


@pytest.mark.asyncio
async def test_eluta_search_client_refuses_to_run_without_a_route() -> None:
    sessions = HttpRouteSessionClient(session_factory=lambda **_: (_ for _ in ()).throw(AssertionError()))
    client = ElutaHttpClient(proxy_pool=ProxyPool(()), route_sessions=sessions)
    with pytest.raises(ProxyUnavailableError):
        await client.get("https://www.eluta.ca/opensearch?q=x", route=None)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://10.0.0.5/",
        "http://[::1]/",
        "http://localhost/",
        "http://printer.local/",
        "http://intranet/",
        "https://user:pw@www.eluta.ca/",
        "ftp://www.eluta.ca/",
    ],
)
def test_http_route_sessions_only_request_public_targets(url: str) -> None:
    with pytest.raises(RouteFetchRefusedError):
        validate_public_target(url)


# ------------------------------------------------------------- 10. SOCKS remote DNS


def test_socks_proxies_always_resolve_hostnames_at_the_proxy() -> None:
    assert route_proxy_url(_endpoint("socks5://127.0.0.1:1080")).startswith("socks5h://")
    assert route_proxy_url(_endpoint("socks5h://u:p@127.0.0.1:1080")) == "socks5h://u:p@127.0.0.1:1080"
    assert route_proxy_url(_endpoint("socks4://127.0.0.1:1080")).startswith("socks4a://")
    assert route_proxy_url(_endpoint("http://127.0.0.1:8080")) == "http://127.0.0.1:8080"


@pytest.mark.asyncio
async def test_http_route_session_sends_the_hostname_through_socks_never_an_address() -> None:
    async with _network() as (origin, socks):
        origin.routes["/opensearch"] = OriginResponse(200, _rss(1, _job_ids(1), total=1))
        sessions = _sessions()
        async with sessions.route_session(_endpoint(socks.url)) as session:
            response = await session.fetch_response("https://www.eluta.ca/opensearch?q=x")
        assert response.status == 200
        assert response.strategy == "http"
        assert [(connect.atyp, connect.host) for connect in socks.connects] == [(0x03, "www.eluta.ca")]
        await sessions.close()


# --------------------------------- 11. Rotation, retirement and session invalidation


@pytest.mark.asyncio
async def test_retired_and_rotated_routes_get_fresh_sessions() -> None:
    async with _network() as (origin, socks):
        cookies: list[str] = []

        def page(request: OriginRequest) -> OriginResponse:
            cookies.append(request.headers.get("cookie", ""))
            return OriginResponse(200, "ok", {"set-cookie": "sid=1; Path=/"})

        origin.routes["/page"] = page
        sessions = _sessions()
        route = _endpoint(socks.url, exit_ip="198.51.100.50")
        for _ in range(2):
            async with sessions.route_session(route) as session:
                await session.fetch_response("https://www.eluta.ca/page")

        await sessions.retire_route_session(route.id)
        async with sessions.route_session(route) as session:
            await session.fetch_response("https://www.eluta.ca/page")

        rotated = _endpoint(socks.url, exit_ip="198.51.100.51")  # same route id, new exit
        async with sessions.route_session(rotated) as session:
            await session.fetch_response("https://www.eluta.ca/page")

        assert cookies == ["", "sid=1", "", ""]
        assert sessions.metrics()["http_sessions_created_total"] == 3
        await sessions.close()


@pytest.mark.asyncio
async def test_runtime_retirement_observer_retires_every_engine_even_if_one_fails() -> None:
    from jobili.runtime import _route_retirement_observer

    retired: list[str] = []

    class Browser:
        async def retire_route_session(self, route_id: str) -> None:
            retired.append(f"browser:{route_id}")
            raise RuntimeError("browser retire failed")

    class Sessions:
        async def retire_route_session(self, route_id: str) -> None:
            retired.append(f"http:{route_id}")

    class Transport:
        async def retire_route(self, route_id: str) -> None:
            retired.append(f"httpx:{route_id}")

    observer = _route_retirement_observer(Browser(), Sessions(), Transport())  # type: ignore[arg-type]
    with pytest.raises(RuntimeError):
        await observer("nord-1")
    assert retired == ["browser:nord-1", "http:nord-1", "httpx:nord-1"]


@pytest.mark.asyncio
async def test_closed_session_client_refuses_new_sessions() -> None:
    sessions = _sessions()
    await sessions.close()
    with pytest.raises(RouteFetchTransientError):
        sessions.route_session(_endpoint("socks5h://127.0.0.1:1080"))


# ------------------------ 12. Challenges, rate limits, timeouts, invalid HTML, drift


@pytest.mark.asyncio
async def test_http_eluta_detail_rate_limit_is_classified_and_cools_the_capability() -> None:
    async with _network() as (origin, socks):
        _serve_eluta_detail(origin, detail=OriginResponse(429, "slow down", {"retry-after": "600"}))
        pool = _pool(_endpoint(socks.url), capabilities=ELUTA_CAPABILITIES)
        sessions = _sessions()
        provider = _eluta_provider(pool, sessions)

        with pytest.raises(ProviderOperationError) as exc_info:
            await provider.get_detail(GUID, detail_url=DETAIL_URL)

        assert exc_info.value.kind is ProviderResponseKind.RATE_LIMITED
        assert pool.has_capability("manual-a", ELUTA_FULL_DETAIL_HTTP) is False
        assert pool.has_capability("manual-a", ELUTA_STATIC) is False
        assert len([r for r in origin.requests if r.path.startswith("/spl/")]) == 1
        await sessions.close()


@pytest.mark.asyncio
async def test_http_eluta_sandbox_redirect_is_a_challenge() -> None:
    async with _network() as (origin, socks):
        _serve_eluta_detail(origin, detail=OriginResponse(302, "", {"location": "/sandbox"}))
        origin.routes["/sandbox"] = OriginResponse(200, "<form>verify</form>")
        pool = _pool(_endpoint(socks.url), capabilities=ELUTA_CAPABILITIES)
        sessions = _sessions()
        provider = _eluta_provider(pool, sessions)

        with pytest.raises(ProviderOperationError) as exc_info:
            await provider.get_detail(GUID, detail_url=DETAIL_URL)

        assert exc_info.value.kind is ProviderResponseKind.CHALLENGE
        await sessions.close()


@pytest.mark.asyncio
async def test_http_eluta_invalid_detail_html_is_contract_drift_and_not_retried() -> None:
    async with _network() as (origin, socks):
        _serve_eluta_detail(origin, detail=OriginResponse(200, "<html><body>nothing here</body></html>"))
        pool = _pool(_endpoint(socks.url), capabilities=ELUTA_CAPABILITIES)
        sessions = _sessions()
        provider = _eluta_provider(pool, sessions)

        with pytest.raises(ProviderOperationError) as exc_info:
            await provider.get_detail(GUID, detail_url=DETAIL_URL)

        assert exc_info.value.kind is ProviderResponseKind.CONTRACT_DRIFT
        assert len(origin.requests) == 1
        await sessions.close()


@pytest.mark.asyncio
async def test_http_route_session_timeout_and_oversized_answers_are_transient() -> None:
    async with _network() as (origin, socks):
        origin.routes["/slow"] = OriginResponse(200, "late", delay_seconds=2.0)
        origin.routes["/huge"] = OriginResponse(200, "x" * 4096)
        sessions = _sessions(request_timeout_seconds=0.5, max_response_bytes=1024)
        async with sessions.route_session(_endpoint(socks.url)) as session:
            with pytest.raises(RouteFetchTransientError) as slow:
                await session.fetch_response("https://www.eluta.ca/slow")
            with pytest.raises(RouteFetchTransientError):
                await session.fetch_response("https://www.eluta.ca/huge")
        assert socks.url not in str(slow.value)
        assert "www.eluta.ca" in str(slow.value)
        await sessions.close()


@pytest.mark.asyncio
async def test_eluta_feed_drift_falls_back_to_the_html_listing_but_a_challenge_does_not() -> None:
    async with _network() as (origin, socks):
        origin.routes["/opensearch"] = OriginResponse(200, "<html>not a feed</html>")
        origin.routes["/search"] = OriginResponse(200, _listing(_job_ids(2), next_page=None))
        pool = _pool(_endpoint(socks.url), capabilities=ELUTA_CAPABILITIES)
        sessions = _sessions()
        provider = _eluta_provider(pool, sessions)

        results = await provider.search("developer", None, max_results=5)

        assert len(results) == 2
        assert provider.metrics()["eluta_search_html_fallback_total"] == 1

        blocked = (FIXTURES / "eluta" / "opensearch_blocked.xml").read_text()
        origin.routes["/opensearch"] = OriginResponse(200, blocked)
        origin.requests.clear()
        challenged = _eluta_provider(
            _pool(_endpoint(socks.url, route_id="b", exit_ip="198.51.100.60"), capabilities=ELUTA_CAPABILITIES),
            sessions,
        )
        with pytest.raises(ProviderOperationError) as exc_info:
            await challenged.search("developer", None, max_results=5)
        assert exc_info.value.kind is ProviderResponseKind.CHALLENGE
        assert all(request.path.startswith("/opensearch") for request in origin.requests)
        await sessions.close()


@pytest.mark.asyncio
async def test_http_route_session_never_renders() -> None:
    sessions = _sessions()
    async with _network() as (_origin, socks), sessions.route_session(_endpoint(socks.url)) as session:
        with pytest.raises(RenderUnavailableError):
            await session.navigate_warm_response("https://www.eluta.ca/")
    await sessions.close()


# --------------------------------------------- qualification probes (HTTP variants)


@pytest.mark.asyncio
async def test_http_full_detail_probe_skips_cold_admission_and_spends_two_requests() -> None:
    async with _network() as (origin, socks):
        _serve_eluta_detail(origin)
        endpoint = _endpoint(socks.url)
        pool = _pool(endpoint, capabilities=ELUTA_CAPABILITIES)
        pool.register_requirement(build_eluta_detail_requirement(detail_capability=ELUTA_FULL_DETAIL_HTTP))
        sessions = _sessions()

        class Targets:
            async def get(self) -> ElutaProbeTarget:
                return ElutaProbeTarget(
                    provider_job_id=GUID,
                    detail_url=f"{DETAIL_URL}?ajax=1",
                    apply_url=f"https://www.eluta.ca/direct/i?i={GUID}&imo=12",
                )

        browser = NoBrowser()
        probe = ElutaFullDetailProbe(
            browser,  # type: ignore[arg-type]
            Targets(),
            pool=pool,
            sessions=sessions,
            capability=ELUTA_FULL_DETAIL_HTTP,
        )

        latency = await probe.qualify(endpoint)

        assert latency >= 0
        assert probe.exit_cost == ELUTA_FULL_DETAIL_REQUESTS == 2
        assert browser.calls == []
        # Both serving requests are cache-busted, so the origin (not Squid) judges the exit.
        assert [request.path.split("?")[0] for request in origin.requests] == [
            f"/spl/software-developer-{GUID}",
            "/direct/i",
            "/direct/step",
        ]
        assert all("_jq" in _query(request) for request in origin.requests[:2])
        await sessions.close()


@pytest.mark.asyncio
async def test_jobbank_http_probe_qualifies_without_rendering_and_rejects_non_jobbank_pages() -> None:
    async with _network() as (origin, socks):
        origin.routes["/"] = OriginResponse(200, "<html><title>Job Bank</title>jobbank</html>")
        sessions = _sessions()
        probe = JobBankHttpProbe(sessions)
        assert await probe.qualify(_endpoint(socks.url)) >= 0

        origin.routes["/"] = OriginResponse(200, "<html>captive portal</html>")
        with pytest.raises(QualificationFailure) as drift:
            await probe.qualify(_endpoint(socks.url))
        assert drift.value.kind is QualificationFailureKind.CONTRACT_DRIFT

        origin.routes["/"] = OriginResponse(403, "denied")
        with pytest.raises(QualificationFailure) as rejected:
            await probe.qualify(_endpoint(socks.url))
        assert rejected.value.kind is QualificationFailureKind.REPUTATION
        await sessions.close()


# ------------------------------------------------- 14. Unchanged public MCP contracts


@pytest.mark.asyncio
async def test_mcp_tool_contracts_match_the_pre_http_first_snapshot() -> None:
    from fastmcp import Client

    from jobili.app import create_app

    expected = json.loads((FIXTURES / "mcp_tool_contract.json").read_text())
    async with Client(create_app()) as client:
        tools = await client.list_tools()
    actual = {
        tool.name: {
            "input": tool.inputSchema,
            "output": tool.outputSchema,
            "annotations": tool.annotations.model_dump() if tool.annotations else None,
            "description": tool.description,
        }
        for tool in tools
    }
    assert json.loads(json.dumps(actual, sort_keys=True)) == expected


# ------------------------------------- 15. Rollout plan, startup, readiness, shutdown


def test_rollout_switches_resolve_per_area() -> None:
    def plan(**values: Any) -> RetrievalPlan:
        return RetrievalPlan.from_settings(Settings(_env_file=None, **values))

    default = plan()
    assert (default.eluta, default.jobbank, default.page_fetch) == ("http", "http", "http")
    assert default.eluta_full_detail_capability == ELUTA_FULL_DETAIL_HTTP
    assert default.jobbank_capability == JOBBANK_HTTP
    assert default.eluta_full_detail_capability.key == ELUTA_FULL_DETAIL.key  # exit budgets carry over

    legacy = plan(jobili_http_first=False)
    assert (legacy.eluta, legacy.jobbank, legacy.page_fetch) == ("browser", "browser", "browser")
    assert legacy.eluta_full_detail_capability == ELUTA_FULL_DETAIL
    assert legacy.jobbank_capability == JOBBANK_BROWSER
    assert legacy.needs_http_sessions is False

    mixed = plan(jobili_http_first=False, jobili_eluta_retrieval="http")
    assert (mixed.eluta, mixed.jobbank) == ("http", "browser")
    assert mixed.needs_http_sessions is True


def test_readiness_capabilities_follow_the_plan() -> None:
    from jobili.runtime import _provider_capabilities, _provider_operation_capabilities

    http = RetrievalPlan()
    browser = RetrievalPlan(eluta="browser", jobbank="browser", page_fetch="browser")
    assert _provider_capabilities("eluta", http) == (ELUTA_STATIC, ELUTA_FULL_DETAIL_HTTP)
    assert _provider_capabilities("eluta", browser) == (ELUTA_STATIC, ELUTA_FULL_DETAIL)
    assert _provider_capabilities("jobbank", http) == (JOBBANK_HTTP,)
    assert _provider_capabilities("jobbank", browser) == (JOBBANK_BROWSER,)
    assert _provider_operation_capabilities("eluta", "detail", http) == (ELUTA_FULL_DETAIL_HTTP,)
    assert _provider_operation_capabilities("eluta", "search", browser) == (ELUTA_STATIC,)


@pytest.mark.asyncio
@pytest.mark.parametrize("http_first", [True, False])
async def test_runtime_builds_and_closes_the_engines_the_plan_needs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, http_first: bool
) -> None:
    import jobili.runtime as runtime_module
    from jobili.runtime import ServiceReadiness, jobili_runtime

    events: list[str] = []

    class FakeEgress:
        pool_source_max_concurrency = None

        @classmethod
        def from_settings(cls, _configured: object, **_kwargs: object) -> FakeEgress:
            return cls()

        def attach_pool(self, _pool: object) -> None: ...
        def bind_routes_updated(self, _callback: object) -> None: ...

        def bind_route_retirement_observer(self, callback: object) -> None:
            events.append("retirement-observer")

        async def start_retirement_task(self, _tasks: object) -> None: ...
        async def start_capacity_tasks(self, _tasks: object) -> None: ...
        async def start(self) -> tuple[object, ...]:
            return ()

        async def start_remote_sources(self, _transport: object) -> tuple[object, ...]:
            return ()

        async def start_refresh_tasks(self, _tasks: object) -> None: ...
        def metrics(self) -> dict[str, object]:
            return {}

        async def close(self) -> None:
            events.append("egress-close")

    class FakeBrowser:
        async def retire_route_session(self, route_id: str) -> None:
            del route_id

        async def close(self) -> None:
            events.append("browser-close")

    class FakeSessions(HttpRouteSessionClient):
        async def close(self) -> None:
            events.append("http-sessions-close")
            await super().close()

    async def no_store() -> object:
        return object()

    async def nothing(*_args: object, **_kwargs: object) -> None:
        return None

    configured = Settings(
        _env_file=None,
        jobili_data_path=tmp_path / "store.json",
        jobili_eluta_enabled=True,
        jobili_jobbank_enabled=True,
        jobili_http_first=http_first,
        jobili_nord_egress_enabled=False,
        jobili_tor_egress_enabled=False,
        jobili_warp_egress_enabled=False,
        jobili_public_proxy_enabled=False,
    )
    monkeypatch.setattr(runtime_module, "settings", configured)
    monkeypatch.setattr("jobili.retrieval.plan.settings", configured)
    monkeypatch.setattr(runtime_module, "EgressRuntime", FakeEgress)
    monkeypatch.setattr(runtime_module, "BrowserOxideClient", FakeBrowser)
    monkeypatch.setattr(runtime_module, "HttpRouteSessionClient", FakeSessions)
    monkeypatch.setattr(runtime_module, "get_store", no_store)
    monkeypatch.setattr(runtime_module, "close_store", nothing)
    monkeypatch.setattr(runtime_module, "_run_stale_job_prune", nothing)
    monkeypatch.setattr(runtime_module, "_bootstrap_egress", nothing)
    monkeypatch.setattr(runtime_module, "_restore_exit_budgets", nothing)
    monkeypatch.setattr(runtime_module, "configure_browseroxide_process_state", lambda: None)

    async with jobili_runtime(ServiceReadiness()) as runtime:
        capabilities = set(runtime.qualification_runtime.capabilities)
        if http_first:
            assert isinstance(runtime.http_sessions, FakeSessions)
            assert {ELUTA_FULL_DETAIL_HTTP, JOBBANK_HTTP} <= capabilities
            assert not {ELUTA_FULL_DETAIL, JOBBANK_BROWSER} & capabilities
            assert runtime.get_eluta_provider().detail_strategy is RetrievalStrategy.HTTP
            assert runtime.get_jobbank_provider().capability == JOBBANK_HTTP
        else:
            assert runtime.http_sessions is None
            assert {ELUTA_FULL_DETAIL, JOBBANK_BROWSER} <= capabilities
            assert not {ELUTA_FULL_DETAIL_HTTP, JOBBANK_HTTP} & capabilities
            assert runtime.get_eluta_provider().detail_strategy is RetrievalStrategy.BROWSER
            assert runtime.get_jobbank_provider().capability == JOBBANK_BROWSER
        assert runtime.retrieval_snapshot()["plan"]["workbc"] == "api"  # type: ignore[index]

    assert "retirement-observer" in events
    assert ("http-sessions-close" in events) is http_first
    assert "browser-close" in events
