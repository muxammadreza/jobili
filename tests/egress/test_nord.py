from __future__ import annotations

import pytest
from pydantic import SecretStr

from jobili.egress.errors import EgressSourceError
from jobili.egress.nord import NordServiceCredentials, NordSocksEgressSource


class _Response:
    def __init__(self, status_code: int, payload: object) -> None:
        self.status_code = status_code
        self._payload = payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> object:
        return self._payload


class _Client:
    def __init__(self, responses: dict[str, list[_Response]]) -> None:
        self.responses = {url: list(items) for url, items in responses.items()}
        self.calls: list[dict[str, object]] = []
        self.closed = False

    async def get(self, url: str, **kwargs: object) -> _Response:
        self.calls.append({"url": url, **kwargs})
        queue = self.responses[url]
        if len(queue) > 1:
            return queue.pop(0)
        return queue[0]

    async def aclose(self) -> None:
        self.closed = True


def _credentials() -> _Response:
    return _Response(
        200,
        {
            "username": "service-user",
            "password": "p@ss:/word",
            "nordlynx_private_key": "private-key",
        },
    )


def _server(
    server_id: int,
    hostname: str,
    station: str,
    *,
    load: int,
    socks_online: bool = True,
    country: str = "US",
) -> dict[str, object]:
    return {
        "id": server_id,
        "hostname": hostname,
        "station": station,
        "status": "online",
        "load": load,
        "locations": [{"country": {"code": country}}],
        "technologies": [
            {
                "identifier": "socks",
                "pivot": {"status": "online" if socks_online else "offline"},
                "metadata": [],
            }
        ],
    }


def test_nord_credentials_model_keeps_all_secret_material_redacted() -> None:
    credentials = NordServiceCredentials.model_validate(
        {
            "username": "service-user",
            "password": "service-password",
            "nordlynx_private_key": "private-key",
        }
    )

    rendered = repr(credentials)
    assert "service-user" not in rendered
    assert "service-password" not in rendered
    assert "private-key" not in rendered
    assert credentials.username.get_secret_value() == "service-user"


@pytest.mark.asyncio
async def test_nord_source_discovers_server_specific_socks_routes_from_api() -> None:
    credentials_url = "https://api.nordvpn.com/v1/users/services/credentials"
    servers_url = "https://api.nordvpn.com/v1/servers"
    server_payload = [
        _server(3, "socks-us3.nordvpn.com", "203.0.113.3", load=9),
        _server(1, "socks-ca1.nordvpn.com", "203.0.113.1", load=2, country="CA"),
        _server(2, "socks-se2.nordvpn.com", "203.0.113.2", load=1, socks_online=False, country="SE"),
        {
            "id": 4,
            "hostname": "ca4.nordvpn.com",
            "station": "203.0.113.4",
            "status": "online",
            "load": 0,
            "locations": [{"country": {"code": "CA"}}],
            "technologies": [{"identifier": "wireguard_udp", "pivot": {"status": "online"}}],
        },
    ]
    client = _Client(
        {
            credentials_url: [_credentials()],
            servers_url: [_Response(200, server_payload)],
        }
    )
    source = NordSocksEgressSource(
        SecretStr("nord-access-token"),
        max_routes=2,
        catalog_limit=200,
        qualification_concurrency=8,
        refresh_interval_seconds=300,
        client=client,  # type: ignore[arg-type]
    )

    routes = await source.start()

    assert source.startup_priority == -10
    assert source.qualification_target_routes == 2
    assert source.qualification_concurrency == 8
    assert source.qualification_attempts == 1
    assert source.deduplicate_exit_ips is True
    assert source.refresh_interval_seconds == 300
    assert [route.id for route in routes] == ["nord_socks:1", "nord_socks:3"]
    assert [route.country for route in routes] == ["CA", "US"]
    assert all(route.max_concurrency == 1 for route in routes)
    assert all(route.source == "nord_socks" for route in routes)
    assert all(route.scheme == "socks5h" for route in routes)
    assert all(route.supports_browser and route.supports_static for route in routes)
    assert all("service-user" not in route.id and "word" not in route.id for route in routes)
    assert all("p%40ss%3A%2Fword" in route.url for route in routes)

    credentials_call = next(call for call in client.calls if call["url"] == credentials_url)
    assert credentials_call["auth"] == ("token", "nord-access-token")
    assert credentials_call["timeout"] == 10.0
    servers_call = next(call for call in client.calls if call["url"] == servers_url)
    assert servers_call["params"] == {
        "limit": 200,
        "filters[servers_technologies][identifier]": "socks",
    }
    await source.close()


@pytest.mark.asyncio
async def test_nord_source_refresh_reloads_catalog_and_replaces_candidates() -> None:
    credentials_url = "https://api.nordvpn.com/v1/users/services/credentials"
    servers_url = "https://api.nordvpn.com/v1/servers"
    client = _Client(
        {
            credentials_url: [_credentials(), _credentials()],
            servers_url: [
                _Response(200, [_server(1, "socks-us1.nordvpn.com", "203.0.113.1", load=1)]),
                _Response(200, [_server(2, "socks-us2.nordvpn.com", "203.0.113.2", load=1)]),
            ],
        }
    )
    source = NordSocksEgressSource(
        SecretStr("nord-access-token"),
        max_routes=8,
        catalog_limit=200,
        qualification_concurrency=8,
        refresh_interval_seconds=60,
        client=client,  # type: ignore[arg-type]
    )

    first = await source.start()
    second = await source.refresh()

    assert [route.id for route in first] == ["nord_socks:1"]
    assert [route.id for route in second] == ["nord_socks:2"]
    await source.close()


@pytest.mark.asyncio
async def test_nord_source_sanitizes_unauthorized_or_malformed_response() -> None:
    credentials_url = "https://api.nordvpn.com/v1/users/services/credentials"
    servers_url = "https://api.nordvpn.com/v1/servers"
    token_value = "nord-access-token-secret"
    for responses in (
        {credentials_url: [_Response(401, {"error": token_value})], servers_url: [_Response(200, [])]},
        {
            credentials_url: [_Response(200, {"username": "only-one-field", "password": token_value})],
            servers_url: [_Response(200, [])],
        },
        {credentials_url: [_credentials()], servers_url: [_Response(200, {"bad": token_value})]},
    ):
        source = NordSocksEgressSource(
            SecretStr(token_value),
            max_routes=2,
            catalog_limit=20,
            qualification_concurrency=2,
            refresh_interval_seconds=60,
            client=_Client(responses),  # type: ignore[arg-type]
        )
        with pytest.raises(EgressSourceError) as exc_info:
            await source.start()
        assert token_value not in str(exc_info.value)
        assert "only-one-field" not in str(exc_info.value)
        await source.close()


@pytest.mark.asyncio
async def test_nord_remote_discovery_uses_qualified_proxy_transport() -> None:
    import httpx

    from jobili.egress.bootstrap import GENERIC_STATIC
    from jobili.proxy import EgressRouter, ProxyEndpoint, ProxyPool
    from jobili.transport.http import HttpTransport

    seed = ProxyEndpoint(
        id="manual-seed-nord-api",
        url="http://seed-proxy.test:8080",
        source="manual",
        observed_exit_ip="198.51.100.202",
        rps=100,
    )
    pool = ProxyPool((seed,))
    await pool.qualify(seed.id, GENERIC_STATIC, ttl_seconds=900, latency_ms=10)
    created_for: list[str] = []

    def factory(proxy_url: str) -> httpx.AsyncClient:
        created_for.append(proxy_url)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/credentials"):
                return httpx.Response(
                    200,
                    json={
                        "username": "service-user",
                        "password": "service-password",
                        "nordlynx_private_key": "private-key",
                    },
                    request=request,
                )
            return httpx.Response(
                200,
                json=[_server(1, "socks-ca1.nordvpn.com", "203.0.113.1", load=1, country="CA")],
                request=request,
            )

        return httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)

    transport = HttpTransport(router=EgressRouter(pool), client_factory=factory)
    source = NordSocksEgressSource(
        SecretStr("nord-access-token"),
        max_routes=2,
        catalog_limit=200,
        qualification_concurrency=8,
        refresh_interval_seconds=300,
    )
    source.bind_http_transport(transport)

    routes = await source.start_remote()

    assert [route.id for route in routes] == ["nord_socks:1"]
    assert created_for == [seed.url]
    await source.close()
    await transport.close()
