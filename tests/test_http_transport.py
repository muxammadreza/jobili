from __future__ import annotations

import gc
from collections.abc import Callable

import httpx
import pytest
from fastmcp import FastMCP

import jobili.runtime as runtime_module
from jobili.config import Settings
from jobili.lifecycle import create_app_lifespan
from jobili.proxy import (
    EgressRouter,
    ProxyEndpoint,
    ProxyPool,
    ProxyUnavailableError,
    RouteCapability,
    RouteRequirement,
)
from jobili.runtime import ServiceReadiness
from jobili.transport.errors import HttpResponseTooLarge
from jobili.transport.http import HttpTransport
from jobili.transport.models import HttpRequest, HttpResponse, RedirectHop

GENERIC_STATIC = RouteCapability(provider_id=None, name="static", transport_mode="static")
GENERIC_REQUIREMENT = RouteRequirement(
    consumer_id="test-http",
    capability=GENERIC_STATIC,
    preferred_sources=("public",),
)


def test_http_response_exposes_case_insensitive_content_type_and_decodes_text() -> None:
    response = HttpResponse(
        request_url="https://example.test/start",
        final_url="https://example.test/final",
        status_code=200,
        headers={"CONTENT-TYPE": "text/plain; charset=iso-8859-1"},
        history=(RedirectHop(status_code=302, url="https://example.test/start", location="/final"),),
        body="café".encode("iso-8859-1"),
        elapsed_seconds=0.01,
        route_id="proxy-route",
    )
    assert response.content_type == "text/plain; charset=iso-8859-1"
    assert response.text() == "café"


async def _transport(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    endpoints: tuple[ProxyEndpoint, ...] | None = None,
    retry_attempts: int = 2,
) -> tuple[HttpTransport, ProxyPool, list[str]]:
    endpoints = endpoints or (
        ProxyEndpoint(
            id="public-http-1",
            url="http://proxy-public.test:8080",
            source="public",
            observed_exit_ip="198.51.100.101",
            trust_class="untrusted_public",
            rps=100,
        ),
    )
    pool = ProxyPool(endpoints)
    for endpoint in endpoints:
        await pool.qualify(endpoint.id, GENERIC_STATIC, ttl_seconds=900, latency_ms=10)
    created_for: list[str] = []

    def factory(proxy_url: str) -> httpx.AsyncClient:
        created_for.append(proxy_url)
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)

    return (
        HttpTransport(
            router=EgressRouter(pool),
            client_factory=factory,
            retry_attempts=retry_attempts,
            retry_initial_seconds=0,
        ),
        pool,
        created_for,
    )


@pytest.mark.asyncio
async def test_http_transport_preserves_redirect_history_and_final_url() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "/final"}, request=request)
        return httpx.Response(200, headers={"Content-Type": "text/plain"}, content=b"done", request=request)

    transport, _, _ = await _transport(handler)
    response = await transport.request(
        HttpRequest(method="GET", url="https://example.test/start"),
        requirement=GENERIC_REQUIREMENT,
    )
    assert response.final_url == "https://example.test/final"
    assert response.text() == "done"
    assert [(hop.status_code, hop.url, hop.location) for hop in response.history] == [
        (302, "https://example.test/start", "/final")
    ]
    await transport.close()


@pytest.mark.asyncio
async def test_http_transport_preserves_post_body_and_headers() -> None:
    seen: list[tuple[bytes, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.content, request.headers.get("X-Test")))
        return httpx.Response(200, content=b"ok", request=request)

    transport, _, _ = await _transport(handler)
    await transport.request(
        HttpRequest(method="POST", url="https://example.test/api", headers={"X-Test": "yes"}, body=b"payload"),
        requirement=GENERIC_REQUIREMENT,
    )
    assert seen == [(b"payload", "yes")]
    await transport.close()


@pytest.mark.asyncio
async def test_http_transport_caps_response_bytes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"0123456789", request=request)

    transport, _, _ = await _transport(handler)
    with pytest.raises(HttpResponseTooLarge):
        await transport.request(
            HttpRequest(method="GET", url="https://example.test/large", max_response_bytes=5),
            requirement=GENERIC_REQUIREMENT,
        )
    await transport.close()


@pytest.mark.asyncio
async def test_http_transport_reuses_proxy_client_and_closes_it() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, content=b"ok", request=request)

    transport, _, created_for = await _transport(handler)
    await transport.request(HttpRequest(method="GET", url="https://example.test/a"), requirement=GENERIC_REQUIREMENT)
    await transport.request(HttpRequest(method="GET", url="https://example.test/b"), requirement=GENERIC_REQUIREMENT)
    clients = tuple(transport._proxy_clients.values())
    await transport.close()
    assert calls == 2
    assert created_for == ["http://proxy-public.test:8080"]
    assert all(client.is_closed for client in clients)


@pytest.mark.asyncio
async def test_http_transport_retries_connect_failure_with_tenacity() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("temporary", request=request)
        return httpx.Response(200, content=b"ok", request=request)

    transport, _, _ = await _transport(handler, retry_attempts=2)
    response = await transport.request(
        HttpRequest(method="GET", url="https://example.test/"),
        requirement=GENERIC_REQUIREMENT,
    )
    assert response.text() == "ok"
    assert calls == 2
    await transport.close()


@pytest.mark.asyncio
async def test_http_transport_does_not_retry_http_status() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, content=b"busy", request=request)

    transport, _, _ = await _transport(handler, retry_attempts=3)
    response = await transport.request(
        HttpRequest(method="GET", url="https://example.test/"),
        requirement=GENERIC_REQUIREMENT,
    )
    assert response.status_code == 503
    assert calls == 1
    await transport.close()


@pytest.mark.asyncio
async def test_http_transport_never_constructs_direct_client_when_pool_empty() -> None:
    created_for: list[str] = []

    def factory(proxy_url: str) -> httpx.AsyncClient:
        created_for.append(proxy_url)
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, request=request)))

    transport = HttpTransport(router=EgressRouter(ProxyPool()), client_factory=factory)
    with pytest.raises(ProxyUnavailableError):
        await transport.request(
            HttpRequest(method="GET", url="https://example.test/"),
            requirement=GENERIC_REQUIREMENT,
        )
    assert created_for == []
    await transport.close()


@pytest.mark.asyncio
async def test_http_transport_prefers_qualified_public_route() -> None:
    endpoints = (
        ProxyEndpoint(
            id="public-http-pref",
            url="http://public-pref.test:8080",
            source="public",
            observed_exit_ip="198.51.100.111",
            trust_class="untrusted_public",
            rps=100,
        ),
        ProxyEndpoint(
            id="nord-http-pref",
            url="socks5h://nord-pref.test:1080",
            source="nord",
            observed_exit_ip="198.51.100.112",
            rps=100,
        ),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"proxied", request=request)

    transport, _, created_for = await _transport(handler, endpoints=endpoints)
    response = await transport.request(
        HttpRequest(method="GET", url="https://example.test/"),
        requirement=GENERIC_REQUIREMENT,
    )
    assert response.route_id == "public-http-pref"
    assert created_for == ["http://public-pref.test:8080"]
    await transport.close()


def test_http_transport_default_client_supports_http_https_and_socks_proxy_schemes() -> None:
    clients = [
        HttpTransport._default_client("http://127.0.0.1:19080"),
        HttpTransport._default_client("https://127.0.0.1:19443"),
        HttpTransport._default_client("socks5://127.0.0.1:19081"),
        HttpTransport._default_client("socks5h://127.0.0.1:19082"),
    ]
    assert len(clients) == 4
    for client in clients:
        assert client._trust_env is False


@pytest.mark.asyncio
async def test_application_lifespan_owns_and_closes_http_transport(
    monkeypatch: pytest.MonkeyPatch,
    recwarn: pytest.WarningsRecorder,
) -> None:
    monkeypatch.setattr(
        runtime_module,
        "settings",
        Settings(_env_file=None),
    )
    async with create_app_lifespan(ServiceReadiness())(FastMCP("transport-lifecycle-test")) as context:
        transport = context["runtime"].http_transport
        assert isinstance(transport, HttpTransport)

    assert all(client.is_closed for client in transport._proxy_clients.values())
    gc.collect()
    assert not [warning for warning in recwarn if issubclass(warning.category, RuntimeWarning)]
