from __future__ import annotations

from pathlib import Path

import pytest

from jobili.egress.public import (
    PublicProxySource,
    parse_hproxy_public_proxy_feed,
    parse_public_proxy_feed,
)


def test_public_source_bootstraps_with_auxiliary_managed_sources() -> None:
    assert PublicProxySource.startup_priority == 0


def test_public_parser_maps_capabilities_and_normalizes_socks5() -> None:
    routes = parse_public_proxy_feed(
        "http://8.8.8.8:8080\n"
        "https://9.9.9.9:8443\n"
        "socks4://8.8.4.4:1080\n"
        "socks4a://1.0.0.1:1080\n"
        "socks5://1.1.1.1:1080\n",
    )

    assert {route.scheme for route in routes} == {"http", "https", "socks4", "socks4a", "socks5h"}
    assert all(route.supports_static for route in routes)
    assert {route.scheme for route in routes if route.supports_browser} == {"http", "socks5h"}
    assert all(route.source == "public" for route in routes)
    assert all(route.trust_class == "untrusted_public" for route in routes)
    assert all(route.replaceable for route in routes)


@pytest.mark.parametrize(
    "line",
    [
        "ftp://8.8.8.8:21",
        "http://user:password@8.8.8.8:8080",
        "http://proxy.example:8080",
        "http://127.0.0.1:8080",
        "http://10.0.0.1:8080",
        "http://169.254.1.1:8080",
        "http://224.0.0.1:8080",
        "http://0.0.0.0:8080",
    ],
)
def test_public_parser_rejects_unsafe_candidates(line: str) -> None:
    assert parse_public_proxy_feed(line + "\n") == ()


def test_public_parser_enforces_body_and_line_bounds() -> None:
    with pytest.raises(ValueError, match="size"):
        parse_public_proxy_feed("http://8.8.8.8:8080\n", max_bytes=5)
    with pytest.raises(ValueError, match="line"):
        parse_public_proxy_feed(
            "http://8.8.8.8:8080\nhttp://9.9.9.9:8080\n",
            max_lines=1,
        )


def test_hproxy_json_parser_validates_and_maps_alive_http_proxies() -> None:
    routes = parse_hproxy_public_proxy_feed(
        """[
          {
            "ip": "9.9.9.9",
            "port": 8443,
            "protocols": ["https"],
            "status": "alive"
          },
          {
            "ip": "8.8.8.8",
            "port": 8080,
            "protocols": ["http", "https"],
            "status": "alive",
            "latency_ms": 123,
            "uptime_pct": 99.5
          },
          {
            "ip": "8.8.4.4",
            "port": 1080,
            "protocols": ["socks5"],
            "status": "alive"
          },
          {
            "ip": "1.1.1.1",
            "port": 3128,
            "protocols": ["http"],
            "status": "recently_alive"
          }
        ]"""
    )

    assert [route.url for route in routes] == [
        "http://8.8.8.8:8080",
        "socks5h://8.8.4.4:1080",
        "https://9.9.9.9:8443",
    ]
    assert all(route.source == "public" for route in routes)
    assert all(route.trust_class == "untrusted_public" for route in routes)
    assert all(route.supports_static for route in routes)
    assert routes[0].supports_browser is True
    assert routes[1].supports_browser is True
    assert routes[2].supports_browser is False


def test_hproxy_json_parser_rejects_invalid_schema() -> None:
    with pytest.raises(ValueError):
        parse_hproxy_public_proxy_feed('[{"ip":"8.8.8.8","port":70000,"protocols":["http"],"status":"alive"}]')


class _Response:
    def __init__(self, status_code: int, text: str = "", headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self.text = text
        self.content = text.encode()
        self.headers = headers or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _Client:
    def __init__(self, responses: list[_Response]) -> None:
        self.responses = responses
        self.calls: list[dict[str, object]] = []
        self.closed = False

    async def get(self, url: str, **kwargs: object) -> _Response:
        self.calls.append({"url": url, **kwargs})
        return self.responses.pop(0)

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_public_source_uses_conditional_headers_and_304_keeps_snapshot(tmp_path: Path) -> None:
    client = _Client(
        [
            _Response(
                200,
                "http://8.8.8.8:8080\nhttp://9.9.9.9:8080\n",
                {"ETag": '"abc"', "Last-Modified": "Sun, 16 Aug 2026 00:00:00 GMT"},
            ),
            _Response(304),
        ]
    )
    source = PublicProxySource(
        feed_url="https://example.test/proxies.txt",
        state_dir=tmp_path,
        refresh_interval_seconds=1800,
        max_candidates_per_refresh=1,
        target_routes=1,
        probe_concurrency=2,
        cache_max_age_seconds=7200,
        client=client,  # type: ignore[arg-type]
    )

    first = await source.start_remote()
    second = await source.refresh()

    assert len(first) == 1
    assert second == first
    assert client.calls[1]["headers"] == {
        "If-None-Match": '"abc"',
        "If-Modified-Since": "Sun, 16 Aug 2026 00:00:00 GMT",
    }
    await source.close()


@pytest.mark.asyncio
async def test_public_source_uses_typed_hproxy_json_feed(tmp_path: Path) -> None:
    client = _Client(
        [
            _Response(
                200,
                '[{"ip":"8.8.8.8","port":8080,"protocols":["http"],"status":"alive"}]',
            )
        ]
    )
    source = PublicProxySource(
        feed_url="https://example.test/proxies.json",
        feed_format="hproxy_json",
        state_dir=tmp_path,
        refresh_interval_seconds=300,
        max_candidates_per_refresh=10,
        target_routes=1,
        probe_concurrency=2,
        cache_max_age_seconds=1800,
        client=client,  # type: ignore[arg-type]
    )

    routes = await source.start_remote()

    assert len(routes) == 1
    assert routes[0].url == "http://8.8.8.8:8080"
    await source.close()


@pytest.mark.asyncio
async def test_public_source_rotates_within_candidate_budget(tmp_path: Path) -> None:
    body = "\n".join(
        [
            "http://8.8.8.8:8080",
            "http://9.9.9.9:8080",
            "http://1.1.1.1:8080",
        ]
    )
    client = _Client([_Response(200, body), _Response(200, body), _Response(200, body)])
    source = PublicProxySource(
        feed_url="https://example.test/proxies.txt",
        state_dir=tmp_path,
        refresh_interval_seconds=1800,
        max_candidates_per_refresh=1,
        target_routes=1,
        probe_concurrency=2,
        cache_max_age_seconds=7200,
        client=client,  # type: ignore[arg-type]
    )

    snapshots = [await source.start_remote(), await source.refresh(), await source.refresh()]

    assert all(len(snapshot) == 1 for snapshot in snapshots)
    assert len({snapshot[0].id for snapshot in snapshots}) == 3
    await source.close()


def test_public_source_rejects_non_https_feed_url(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        PublicProxySource(
            feed_url="http://example.test/proxies.txt",
            state_dir=tmp_path,
            refresh_interval_seconds=1800,
            max_candidates_per_refresh=20,
            target_routes=5,
            probe_concurrency=2,
            cache_max_age_seconds=7200,
        )


@pytest.mark.asyncio
async def test_public_source_replaces_from_reserve_without_refetching(tmp_path: Path) -> None:
    body = "\n".join(
        [
            "http://8.8.8.8:8080",
            "http://9.9.9.9:8080",
            "http://1.1.1.1:8080",
            "http://8.8.4.4:8080",
        ]
    )
    client = _Client([_Response(200, body)])
    source = PublicProxySource(
        feed_url="https://example.test/proxies.txt",
        state_dir=tmp_path,
        refresh_interval_seconds=1800,
        max_candidates_per_refresh=2,
        target_routes=1,
        serving_min_routes=1,
        probe_concurrency=2,
        cache_max_age_seconds=7200,
        failure_cooldown_seconds=900,
        client=client,  # type: ignore[arg-type]
    )

    initial = await source.start_remote()
    replacement = await source.replace_routes((initial[0].id,))

    assert source.active_route_target == 1
    assert source.serving_route_floor == 1
    assert len(initial) == 2
    assert len(replacement) == 1
    assert replacement[0].id not in {route.id for route in initial}
    assert replacement[0].replaceable is True
    assert replacement[0].trust_class == "untrusted_public"
    assert len(client.calls) == 1
    await source.close()


def test_public_source_supports_large_active_pool_with_small_serving_floor(tmp_path: Path) -> None:
    source = PublicProxySource(
        feed_url="https://example.test/proxies.txt",
        state_dir=tmp_path,
        refresh_interval_seconds=1800,
        max_candidates_per_refresh=3000,
        target_routes=120,
        serving_min_routes=12,
        probe_concurrency=32,
        cache_max_age_seconds=7200,
    )

    assert source.active_route_target == 120
    assert source.serving_route_floor == 12
    assert source.qualification_target_routes == 12
    assert source.qualification_concurrency == 32
    assert source.refresh_immediately is True


@pytest.mark.asyncio
async def test_public_304_refresh_does_not_reintroduce_quarantined_candidate(tmp_path: Path) -> None:
    body = "\n".join(
        [
            "http://8.8.8.8:8080",
            "http://9.9.9.9:8080",
            "http://1.1.1.1:8080",
        ]
    )
    client = _Client([_Response(200, body, {"ETag": '"abc"'}), _Response(304)])
    source = PublicProxySource(
        feed_url="https://example.test/proxies.txt",
        state_dir=tmp_path,
        refresh_interval_seconds=1800,
        max_candidates_per_refresh=1,
        target_routes=1,
        probe_concurrency=2,
        cache_max_age_seconds=7200,
        failure_cooldown_seconds=900,
        client=client,  # type: ignore[arg-type]
    )

    initial = await source.start_remote()
    retired_id = initial[0].id
    replacement = await source.replace_routes((retired_id,))
    refreshed = await source.refresh()

    assert replacement
    assert all(route.id != retired_id for route in refreshed)
    assert len(client.calls) == 2
    await source.close()


@pytest.mark.asyncio
async def test_public_remote_refresh_uses_qualified_proxy_transport(tmp_path: Path) -> None:
    import httpx

    from jobili.egress.bootstrap import GENERIC_STATIC
    from jobili.proxy import EgressRouter, ProxyEndpoint, ProxyPool
    from jobili.transport.http import HttpTransport

    seed = ProxyEndpoint(
        id="manual-seed-public-feed",
        url="http://seed-proxy.test:8080",
        source="manual",
        observed_exit_ip="198.51.100.201",
        rps=100,
    )
    pool = ProxyPool((seed,))
    await pool.qualify(seed.id, GENERIC_STATIC, ttl_seconds=900, latency_ms=10)
    created_for: list[str] = []

    def factory(proxy_url: str) -> httpx.AsyncClient:
        created_for.append(proxy_url)

        def handler(request: httpx.Request) -> httpx.Response:
            assert str(request.url) == "https://example.test/proxies.txt"
            return httpx.Response(200, content=b"http://8.8.8.8:8080\n", request=request)

        return httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)

    transport = HttpTransport(router=EgressRouter(pool), client_factory=factory)
    source = PublicProxySource(
        feed_url="https://example.test/proxies.txt",
        state_dir=tmp_path,
        refresh_interval_seconds=300,
        max_candidates_per_refresh=10,
        target_routes=1,
        probe_concurrency=2,
        cache_max_age_seconds=1800,
    )
    source.bind_http_transport(transport)

    routes = await source.start_remote()

    assert len(routes) == 1
    assert created_for == [seed.url]
    await source.close()
    await transport.close()
