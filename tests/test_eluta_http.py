from __future__ import annotations

from pathlib import Path

import pytest
from curl_cffi.requests.exceptions import ProxyError

import jobili.proxy as proxy_api
from jobili.egress.qualification import ELUTA_STATIC
from jobili.providers.eluta.http import ElutaHttpClient, ElutaHttpResponse
from jobili.providers.eluta.routing import build_eluta_search_requirement
from jobili.proxy import EgressRouter, ProxyEndpoint, ProxyPool, QualificationRecord

BLOCKED_OPENSEARCH_XML = (Path(__file__).parent / "fixtures" / "eluta" / "opensearch_blocked.xml").read_text()


class FakeResponse:
    status_code = 200
    url = "https://www.eluta.ca/opensearch?q=developer"
    headers = {"content-type": "application/rss+xml"}
    text = "<rss></rss>"


class FakeSession:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.closed = False

    async def get(self, url: str, **kwargs):
        self.calls.append({"url": url, **kwargs})
        return FakeResponse()

    async def close(self) -> None:
        self.closed = True


def _qualified_route(pool: ProxyPool, endpoint: ProxyEndpoint):
    pool._states[endpoint.id].qualifications[ELUTA_STATIC] = QualificationRecord(0, 10**12, 1.0)
    return EgressRouter(pool).bind(build_eluta_search_requirement(), "test")


async def _client_with_route(session: FakeSession):
    endpoint = ProxyEndpoint(id="manual-test", url="socks5h://proxy.example:1080", source="manual")
    pool = ProxyPool([endpoint])
    route = await _qualified_route(pool, endpoint)
    return ElutaHttpClient(session=session, proxy_pool=pool), route


@pytest.mark.asyncio
async def test_eluta_http_uses_browser_impersonating_session_for_feed() -> None:
    session = FakeSession()
    client, route = await _client_with_route(session)

    response = await client.get("https://www.eluta.ca/opensearch?q=developer", route=route)

    assert isinstance(response, ElutaHttpResponse)
    assert response.status == 200
    assert response.final_url == "https://www.eluta.ca/opensearch?q=developer"
    assert response.html == "<rss></rss>"
    assert session.calls[0]["allow_redirects"] == "safe"
    await client.close()
    assert session.closed is True


@pytest.mark.asyncio
async def test_eluta_http_can_disable_redirects_for_apply_probe() -> None:
    session = FakeSession()
    client, route = await _client_with_route(session)

    await client.get("https://www.eluta.ca/direct/i?i=x", follow_redirects=False, route=route)

    assert session.calls[0]["allow_redirects"] is False


@pytest.mark.asyncio
async def test_eluta_http_uses_exact_already_bound_route_without_selecting() -> None:
    endpoint = ProxyEndpoint(
        id="manual-a",
        url="socks5h://user:secret@proxy.example:1080",
        source="manual",
    )
    pool = ProxyPool([endpoint])
    route = await _qualified_route(pool, endpoint)
    session = FakeSession()
    client = ElutaHttpClient(session=session, proxy_pool=pool)

    response = await client.get("https://www.eluta.ca/opensearch?q=developer", route=route)

    assert response.status == 200
    assert session.calls[0]["proxy"] == endpoint.url
    assert pool._states[endpoint.id].bound_operations == 1
    assert pool._states[endpoint.id].in_flight == 0
    await route.release()
    await client.close()


@pytest.mark.asyncio
async def test_eluta_http_refuses_a_request_without_a_bound_route() -> None:
    """No direct egress: without a route nothing is sent and the pool is never asked to select."""

    class Pool:
        async def lease(self, **kwargs: object) -> object:
            raise AssertionError(f"transport must not select routes: {kwargs}")

        async def lease_request(self, *args: object, **kwargs: object) -> object:
            raise AssertionError(f"direct request must not lease a route: {args} {kwargs}")

    session = FakeSession()
    client = ElutaHttpClient(session=session, proxy_pool=Pool())  # type: ignore[arg-type]

    with pytest.raises(proxy_api.ProxyUnavailableError):
        await client.get("https://www.eluta.ca/opensearch?q=developer", route=None)

    assert session.calls == []
    await client.close()


@pytest.mark.asyncio
async def test_eluta_http_parses_retry_after_once_at_adapter_boundary() -> None:
    class RateLimitedResponse(FakeResponse):
        status_code = 429
        headers = {"Retry-After": "2.5"}

    class RateLimitedSession(FakeSession):
        async def get(self, url: str, **kwargs: object) -> RateLimitedResponse:
            self.calls.append({"url": url, **kwargs})
            return RateLimitedResponse()

    client, route = await _client_with_route(RateLimitedSession())

    response = await client.get("https://www.eluta.ca/opensearch?q=developer", route=route)

    assert response.retry_after_seconds == 2.5
    await client.close()


@pytest.mark.asyncio
async def test_eluta_http_sanitizes_route_transport_failure() -> None:
    secret = "proxy-secret-must-not-leak"
    endpoint = ProxyEndpoint(
        id="nord-a",
        url=f"socks5h://user:{secret}@proxy.example:1080",
        source="nord",
    )
    pool = ProxyPool([endpoint], failure_threshold=1)
    route = await _qualified_route(pool, endpoint)

    class FailingSession(FakeSession):
        async def get(self, url: str, **kwargs: object):
            del url, kwargs
            raise ProxyError(f"proxy failure through {endpoint.url}")

    client = ElutaHttpClient(session=FailingSession(), proxy_pool=pool)
    with pytest.raises(proxy_api.RouteTransportError) as exc_info:
        await client.get("https://www.eluta.ca/opensearch?q=developer", route=route)

    assert exc_info.value.route_id == endpoint.id
    assert exc_info.value.operation == "get"
    assert secret not in str(exc_info.value)
    assert endpoint.url not in str(exc_info.value)
    assert pool._states[endpoint.id].consecutive_failures == 1
    await route.release()
    await client.close()


@pytest.mark.asyncio
async def test_eluta_http_rate_limit_quarantines_bound_exit_without_recording_success() -> None:
    now = 100.0

    def clock() -> float:
        return now

    endpoint = ProxyEndpoint(
        id="nord-rate-limited",
        url="socks5h://proxy.example:1080",
        source="nord",
        observed_exit_ip="8.8.8.8",
        retire_after_successes=4,
    )
    pool = ProxyPool([endpoint], reputation_cooldown_seconds=86400, clock=clock)
    route = await _qualified_route(pool, endpoint)

    class RateLimitedResponse(FakeResponse):
        status_code = 429
        headers = {"Retry-After": "3600"}

    class RateLimitedSession(FakeSession):
        async def get(self, url: str, **kwargs: object) -> RateLimitedResponse:
            self.calls.append({"url": url, **kwargs})
            return RateLimitedResponse()

    client = ElutaHttpClient(session=RateLimitedSession(), proxy_pool=pool)
    response = await client.get("https://www.eluta.ca/opensearch?q=developer", route=route)

    assert response.status == 429
    state = pool._states[endpoint.id]
    assert state.reputation_failures == 1
    assert state.cooldown_until == 3700.0
    assert state.last_success_at is None
    await route.release()
    await client.close()


@pytest.mark.asyncio
async def test_eluta_http_blocked_feed_quarantines_exit_without_recording_success() -> None:
    now = 100.0

    def clock() -> float:
        return now

    endpoint = ProxyEndpoint(
        id="nord-blocked",
        url="socks5h://proxy.example:1080",
        source="nord",
        observed_exit_ip="8.8.8.8",
        retire_after_successes=4,
    )
    pool = ProxyPool([endpoint], reputation_cooldown_seconds=86400, clock=clock)
    route = await _qualified_route(pool, endpoint)

    class BlockedResponse(FakeResponse):
        text = BLOCKED_OPENSEARCH_XML

    class BlockedSession(FakeSession):
        async def get(self, url: str, **kwargs: object) -> BlockedResponse:
            self.calls.append({"url": url, **kwargs})
            return BlockedResponse()

    client = ElutaHttpClient(session=BlockedSession(), proxy_pool=pool)
    response = await client.get("https://www.eluta.ca/opensearch?q=developer", route=route)

    assert response.status == 200
    state = pool._states[endpoint.id]
    assert state.reputation_failures == 1
    assert state.cooldown_until == 86500.0
    assert state.last_success_at is None
    await route.release()
    await client.close()


@pytest.mark.asyncio
async def test_eluta_http_success_refreshes_static_capability_record() -> None:
    from jobili.egress.qualification import ELUTA_STATIC
    from jobili.providers.eluta.routing import build_eluta_search_requirement
    from jobili.proxy import EgressRouter, QualificationRecord

    now = 100.0
    endpoint = ProxyEndpoint(
        id="public-eluta-static-success",
        url="http://proxy.example:8080",
        source="public",
        observed_exit_ip="198.51.100.240",
        trust_class="untrusted_public",
        rps=100,
    )
    pool = ProxyPool([endpoint], clock=lambda: now)
    pool._states[endpoint.id].qualifications[ELUTA_STATIC] = QualificationRecord(
        qualified_at=90.0,
        expires_at=150.0,
        ewma_latency_ms=100.0,
    )
    route = await EgressRouter(pool).bind(build_eluta_search_requirement(), "search")
    client = ElutaHttpClient(session=FakeSession(), proxy_pool=pool)

    response = await client.get(
        "https://www.eluta.ca/opensearch?q=developer",
        route=route,
        capability=ELUTA_STATIC,
        capability_ttl_seconds=900,
        capability_cooldown_seconds=300,
    )

    assert response.status == 200
    record = pool.capability_record(endpoint.id, ELUTA_STATIC)
    assert record is not None
    assert record.expires_at == 1000.0
    assert record.successes == 2
    assert record.ewma_latency_ms is not None
    assert record.ewma_latency_ms < 100.0
    await route.release()
    await client.close()


@pytest.mark.asyncio
async def test_eluta_http_rate_limit_invalidates_all_eluta_capabilities_only() -> None:
    from jobili.egress.qualification import ELUTA_FULL_DETAIL, ELUTA_STATIC, JOBBANK_BROWSER
    from jobili.providers.eluta.routing import build_eluta_search_requirement
    from jobili.proxy import EgressRouter, QualificationRecord

    endpoint = ProxyEndpoint(
        id="public-eluta-static-rate-limit",
        url="http://proxy.example:8080",
        source="public",
        observed_exit_ip="198.51.100.241",
        trust_class="untrusted_public",
        rps=100,
    )
    pool = ProxyPool([endpoint], clock=lambda: 100.0)
    pool._states[endpoint.id].qualifications[ELUTA_STATIC] = QualificationRecord(0, 1000, 10)
    pool._states[endpoint.id].qualifications[ELUTA_FULL_DETAIL] = QualificationRecord(0, 1000, 10)
    pool._states[endpoint.id].qualifications[JOBBANK_BROWSER] = QualificationRecord(0, 1000, 10)
    route = await EgressRouter(pool).bind(build_eluta_search_requirement(), "search")

    class RateLimitedResponse(FakeResponse):
        status_code = 429
        headers = {"Retry-After": "3600"}

    class RateLimitedSession(FakeSession):
        async def get(self, url: str, **kwargs: object) -> RateLimitedResponse:
            self.calls.append({"url": url, **kwargs})
            return RateLimitedResponse()

    client = ElutaHttpClient(session=RateLimitedSession(), proxy_pool=pool)
    response = await client.get(
        "https://www.eluta.ca/opensearch?q=developer",
        route=route,
        capability=ELUTA_STATIC,
        reputation_capabilities=(ELUTA_STATIC, ELUTA_FULL_DETAIL),
        capability_ttl_seconds=900,
        capability_cooldown_seconds=300,
    )

    assert response.status == 429
    assert pool.has_capability(endpoint.id, ELUTA_STATIC) is False
    assert pool.has_capability(endpoint.id, ELUTA_FULL_DETAIL) is False
    assert pool.has_capability(endpoint.id, JOBBANK_BROWSER) is True
    assert pool.exit_is_available(endpoint.observed_exit_ip) is True
    assert pool._states[endpoint.id].reputation_failures == 0
    await route.release()
    await client.close()
