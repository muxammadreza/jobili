from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path

import pytest
from pydantic import SecretStr

from jobili.egress.errors import EgressProcessError, EgressSourceError
from jobili.egress.nord import NordServiceCredentials
from jobili.egress.nord_openvpn import (
    NordOpenVpnEgressSource,
    build_sing_box_openvpn_config,
    parse_nord_openvpn_profile,
)
from jobili.egress.sing_box import SING_BOX_ARTIFACT_MAX_BYTES

OVPN = """client
dev tun
proto udp
remote 203.0.113.10 1231
remote 203.0.113.10 1232
remote-random
nobind
tun-mtu 1500
tun-mtu-extra 32
mssfix 1450
persist-key
persist-tun
ping 15
ping-restart 0
ping-timer-rem
reneg-sec 0
comp-lzo no
verify-x509-name CN=ca2202.nordvpn.com
remote-cert-tls server
auth-user-pass
pull
fast-io
cipher AES-256-CBC
auth SHA512
<ca>
-----BEGIN CERTIFICATE-----
TEST-CA
-----END CERTIFICATE-----
</ca>
key-direction 1
<tls-auth>
-----BEGIN OpenVPN Static key V1-----
TEST-TLS-AUTH
-----END OpenVPN Static key V1-----
</tls-auth>
"""


class _Response:
    def __init__(self, status_code: int, payload: object = None, *, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> object:
        return self._payload


class _Client:
    def __init__(self, responses: dict[str, _Response]) -> None:
        self.responses = responses
        self.calls: list[dict[str, object]] = []
        self.closed = False

    async def get(self, url: str, **kwargs: object) -> _Response:
        self.calls.append({"url": url, **kwargs})
        return self.responses[url]

    async def aclose(self) -> None:
        self.closed = True


class _Helper:
    def __init__(self, name: str, argv: tuple[str, ...], *, fail_ready: bool = False) -> None:
        self.name = name
        self.argv = argv
        self.fail_ready = fail_ready
        self.started = False
        self.closed = False
        self.tcp_ready: list[tuple[str, int, float]] = []
        self.output_ready: list[tuple[str, float]] = []

    async def start(self) -> None:
        self.started = True

    async def wait_tcp_ready(self, host: str, port: int, *, timeout_seconds: float) -> None:
        self.tcp_ready.append((host, port, timeout_seconds))

    async def wait_output_contains(
        self, text: str, *, timeout_seconds: float, failure_markers: tuple[str, ...] = ()
    ) -> None:
        self.output_ready.append((text, timeout_seconds))
        if self.fail_ready:
            raise EgressProcessError(self.name, "helper output readiness timed out")

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_nord_managed_sing_box_download_uses_artifact_response_budget(tmp_path: Path) -> None:
    client = _Client({"https://example.test/sing-box.tar.gz": _Response(200)})
    client.responses["https://example.test/sing-box.tar.gz"].content = b"artifact"  # type: ignore[attr-defined]
    source = NordOpenVpnEgressSource(
        SecretStr("access-token"),
        binary="sing-box",
        state_dir=tmp_path,
        active_tunnels=1,
        candidate_limit=1,
        base_port=19130,
        protocol="tcp",
        rotate_after_successes=5,
        ready_timeout_seconds=1,
        client=client,  # type: ignore[arg-type]
    )

    payload = await source._download_sing_box("https://example.test/sing-box.tar.gz")

    assert payload == b"artifact"
    assert client.calls == [
        {
            "url": "https://example.test/sing-box.tar.gz",
            "timeout": 60.0,
            "follow_redirects": True,
            "max_response_bytes": SING_BOX_ARTIFACT_MAX_BYTES,
        }
    ]
    await source.close()


def _server(server_id: int, hostname: str, *, load: int) -> dict[str, object]:
    return {
        "id": server_id,
        "hostname": hostname,
        "station": f"203.0.113.{server_id}",
        "status": "online",
        "load": load,
        "locations": [{"country": {"code": "CA"}}],
        "technologies": [{"identifier": "openvpn_udp", "pivot": {"status": "online"}}],
    }


def test_parse_nord_ovpn_profile_and_translate_to_userspace_sing_box() -> None:
    profile = parse_nord_openvpn_profile(OVPN)
    credentials = NordServiceCredentials.model_validate(
        {
            "username": "service-user",
            "password": "service-password",
            "nordlynx_private_key": "unused-private-key",
        }
    )

    config = build_sing_box_openvpn_config(
        profile,
        credentials=credentials,
        socks_port=19140,
    )

    endpoint = config["endpoints"][0]
    assert endpoint["type"] == "openvpn-client"
    assert endpoint["system"] is False
    assert endpoint["servers"] == [
        {"server": "203.0.113.10", "server_port": 1231, "network": "udp"},
        {"server": "203.0.113.10", "server_port": 1232, "network": "udp"},
    ]
    assert endpoint["username"] == "service-user"
    assert endpoint["password"] == "service-password"
    assert endpoint["tls"]["server_name"] == "ca2202.nordvpn.com"
    assert endpoint["tls"]["certificate"].startswith("-----BEGIN CERTIFICATE-----")
    assert endpoint["tls"]["control_wrap"]["type"] == "tls_auth"
    assert endpoint["tls"]["control_wrap"]["direction"] == "client"
    assert endpoint["data_ciphers_fallback"] == "AES-256-CBC"
    assert endpoint["auth"] == "SHA512"
    assert config["inbounds"] == [
        {"type": "socks", "tag": "socks-in", "listen": "127.0.0.1", "listen_port": 19140}
    ]
    assert config["route"] == {"final": "nord-openvpn"}


@pytest.mark.parametrize(
    "mutation",
    [
        lambda text: text.replace("proto udp\n", ""),
        lambda text: text.replace("<ca>\n", "<unknown>\n").replace("</ca>", "</unknown>"),
        lambda text: text.replace("<tls-auth>\n", "").replace("</tls-auth>\n", ""),
        lambda text: text.replace("verify-x509-name CN=ca2202.nordvpn.com\n", ""),
        lambda text: text.replace("cipher AES-256-CBC\n", "cipher BF-CBC\n"),
    ],
)
def test_nord_ovpn_profile_parser_fails_closed_on_missing_or_unsupported_security_contract(
    mutation,
) -> None:
    with pytest.raises(ValueError):
        parse_nord_openvpn_profile(mutation(OVPN))


@pytest.mark.asyncio
async def test_nord_openvpn_source_backfills_failed_helper_without_exceeding_active_target(
    tmp_path: Path,
) -> None:
    credentials_url = "https://api.nordvpn.com/v1/users/services/credentials"
    recommendations_url = "https://api.nordvpn.com/v1/servers/recommendations"
    servers = [
        _server(1, "ca1.nordvpn.com", load=1),
        _server(2, "ca2.nordvpn.com", load=2),
        _server(3, "ca3.nordvpn.com", load=3),
    ]
    responses = {
        credentials_url: _Response(
            200,
            {
                "username": "service-user",
                "password": "service-password",
                "nordlynx_private_key": "private-key",
            },
        ),
        recommendations_url: _Response(200, servers),
    }
    for server in servers:
        hostname = str(server["hostname"])
        responses[
            f"https://downloads.nordcdn.com/configs/files/ovpn_udp/servers/{hostname}.udp.ovpn"
        ] = _Response(200, text=OVPN.replace("ca2202.nordvpn.com", hostname))
    client = _Client(responses)
    helpers: list[_Helper] = []
    live_helpers: set[str] = set()
    peak_live = 0

    def helper_factory(name: str, argv: tuple[str, ...]) -> _Helper:
        nonlocal peak_live
        helper = _Helper(name, argv, fail_ready=name.endswith(":1"))
        original_start = helper.start
        original_close = helper.close

        async def start() -> None:
            nonlocal peak_live
            await original_start()
            live_helpers.add(name)
            peak_live = max(peak_live, len(live_helpers))

        async def close() -> None:
            await original_close()
            live_helpers.discard(name)

        helper.start = start  # type: ignore[method-assign]
        helper.close = close  # type: ignore[method-assign]
        helpers.append(helper)
        return helper

    checked: list[Path] = []

    async def config_checker(path: Path) -> None:
        checked.append(path)
        payload = json.loads(path.read_text())
        assert payload["endpoints"][0]["system"] is False
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    source = NordOpenVpnEgressSource(
        SecretStr("access-token"),
        binary="sing-box",
        state_dir=tmp_path,
        active_tunnels=2,
        initial_publish_tunnels=2,
        candidate_limit=3,
        base_port=19140,
        protocol="udp",
        rotate_after_successes=4,
        ready_timeout_seconds=12,
        client=client,  # type: ignore[arg-type]
        helper_factory=helper_factory,  # type: ignore[arg-type]
        config_checker=config_checker,
    )

    startup_routes = await source.start()
    routes = await source.refresh()

    assert [route.id for route in startup_routes] == ["nord:openvpn:3", "nord:openvpn:2"]
    assert peak_live <= 2
    assert [route.id for route in routes] == ["nord:openvpn:3", "nord:openvpn:2"]
    assert [route.url for route in routes] == [
        "socks5h://127.0.0.1:19140",
        "socks5h://127.0.0.1:19141",
    ]
    assert all(route.source == "nord" for route in routes)
    assert all(route.max_concurrency == 1 for route in routes)
    assert all(route.supports_browser and route.supports_static for route in routes)
    assert all(route.retire_after_successes == 4 for route in routes)
    assert all(route.replaceable for route in routes)
    failed_helper = next(helper for helper in helpers if helper.name == "nord:openvpn:1")
    assert failed_helper.closed is True
    assert len(checked) == 3
    assert all("service-password" not in repr(helper.argv) for helper in helpers)
    assert all(helper.output_ready == [("tunnel established", 12)] for helper in helpers)

    await source.close()
    assert not live_helpers
    assert all(helper.closed for helper in helpers)
    assert all(not path.exists() for path in checked)


@pytest.mark.asyncio
async def test_nord_openvpn_source_replaces_drained_route_in_same_slot_from_reserve(tmp_path: Path) -> None:
    credentials_url = "https://api.nordvpn.com/v1/users/services/credentials"
    recommendations_url = "https://api.nordvpn.com/v1/servers/recommendations"
    servers = [_server(1, "ca1.nordvpn.com", load=1), _server(2, "ca2.nordvpn.com", load=2)]
    responses = {
        credentials_url: _Response(
            200,
            {
                "username": "service-user",
                "password": "service-password",
                "nordlynx_private_key": "private-key",
            },
        ),
        recommendations_url: _Response(200, servers),
    }
    for server in servers:
        hostname = str(server["hostname"])
        responses[
            f"https://downloads.nordcdn.com/configs/files/ovpn_udp/servers/{hostname}.udp.ovpn"
        ] = _Response(200, text=OVPN.replace("ca2202.nordvpn.com", hostname))
    helpers: list[_Helper] = []

    def helper_factory(name: str, argv: tuple[str, ...]) -> _Helper:
        helper = _Helper(name, argv)
        helpers.append(helper)
        return helper

    async def config_checker(path: Path) -> None:
        assert path.exists()

    source = NordOpenVpnEgressSource(
        SecretStr("access-token"),
        binary="sing-box",
        state_dir=tmp_path,
        active_tunnels=1,
        candidate_limit=2,
        base_port=19150,
        protocol="udp",
        rotate_after_successes=4,
        ready_timeout_seconds=12,
        client=_Client(responses),  # type: ignore[arg-type]
        helper_factory=helper_factory,  # type: ignore[arg-type]
        config_checker=config_checker,
    )

    first = (await source.start())[0]
    replacement = await source.replace_routes((first.id,))

    assert helpers[0].closed is True
    assert len(replacement) == 1
    assert replacement[0].id == "nord:openvpn:2"
    assert replacement[0].url == first.url
    assert len([helper for helper in helpers if not helper.closed]) == 1
    await source.close()


@pytest.mark.asyncio
async def test_nord_openvpn_close_waits_for_active_provisioning_transaction(tmp_path: Path) -> None:
    source = NordOpenVpnEgressSource(
        SecretStr("access-token"),
        binary="sing-box",
        state_dir=tmp_path,
        active_tunnels=1,
        candidate_limit=1,
        base_port=19155,
        protocol="udp",
        rotate_after_successes=5,
        ready_timeout_seconds=1,
        client=_Client({}),  # type: ignore[arg-type]
        config_checker=lambda _path: _async_none(),
    )

    await source._provisioning_lock.acquire()
    close_task = asyncio.create_task(source.close())
    await asyncio.sleep(0)
    assert close_task.done() is False

    source._provisioning_lock.release()
    await close_task



@pytest.mark.asyncio
async def test_nord_openvpn_source_sanitizes_profile_or_helper_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    credentials_url = "https://api.nordvpn.com/v1/users/services/credentials"
    recommendations_url = "https://api.nordvpn.com/v1/servers/recommendations"
    servers_url = "https://api.nordvpn.com/v1/servers"
    secret = "service-password-secret"
    server = _server(1, "ca1.nordvpn.com", load=1)
    client = _Client(
        {
            credentials_url: _Response(
                200,
                {
                    "username": "service-user",
                    "password": secret,
                    "nordlynx_private_key": "private-key",
                },
            ),
            recommendations_url: _Response(200, [server]),
            servers_url: _Response(200, []),
            "https://downloads.nordcdn.com/configs/files/ovpn_udp/servers/ca1.nordvpn.com.udp.ovpn": _Response(
                500, text=secret
            ),
        }
    )
    source = NordOpenVpnEgressSource(
        SecretStr("access-token"),
        binary="sing-box",
        state_dir=tmp_path,
        active_tunnels=1,
        candidate_limit=1,
        base_port=19160,
        protocol="udp",
        rotate_after_successes=4,
        ready_timeout_seconds=1,
        client=client,  # type: ignore[arg-type]
    )

    with pytest.raises(EgressSourceError) as exc_info:
        await source.start()

    assert secret not in str(exc_info.value)
    assert secret not in caplog.text
    await source.close()


@pytest.mark.asyncio
async def test_nord_openvpn_source_uses_managed_binary_resolver_when_no_override(tmp_path: Path) -> None:
    credentials_url = "https://api.nordvpn.com/v1/users/services/credentials"
    recommendations_url = "https://api.nordvpn.com/v1/servers/recommendations"
    server = _server(1, "ca1.nordvpn.com", load=1)
    client = _Client(
        {
            credentials_url: _Response(
                200,
                {
                    "username": "service-user",
                    "password": "service-password",
                    "nordlynx_private_key": "private-key",
                },
            ),
            recommendations_url: _Response(200, [server]),
            "https://downloads.nordcdn.com/configs/files/ovpn_udp/servers/ca1.nordvpn.com.udp.ovpn": _Response(
                200,
                text=OVPN.replace("ca2202.nordvpn.com", "ca1.nordvpn.com"),
            ),
        }
    )
    resolved_binary = tmp_path / "managed" / "sing-box"
    resolver_calls = 0

    async def binary_resolver() -> Path:
        nonlocal resolver_calls
        resolver_calls += 1
        return resolved_binary

    helpers: list[_Helper] = []

    def helper_factory(name: str, argv: tuple[str, ...]) -> _Helper:
        helper = _Helper(name, argv)
        helpers.append(helper)
        return helper

    source = NordOpenVpnEgressSource(
        SecretStr("access-token"),
        binary=None,
        binary_resolver=binary_resolver,
        state_dir=tmp_path,
        active_tunnels=1,
        candidate_limit=1,
        base_port=19170,
        protocol="udp",
        rotate_after_successes=4,
        ready_timeout_seconds=1,
        client=client,  # type: ignore[arg-type]
        helper_factory=helper_factory,  # type: ignore[arg-type]
        config_checker=lambda _path: _async_none(),
    )

    await source.start()

    assert resolver_calls == 1
    assert helpers[0].argv[0] == str(resolved_binary)
    await source.close()


async def _async_none() -> None:
    return None


@pytest.mark.asyncio
async def test_nord_openvpn_source_replenishes_server_reserve_after_rotation_exhausts_initial_catalog(
    tmp_path: Path,
) -> None:
    credentials_url = "https://api.nordvpn.com/v1/users/services/credentials"
    recommendations_url = "https://api.nordvpn.com/v1/servers/recommendations"
    first_server = _server(1, "ca1.nordvpn.com", load=1)
    second_server = _server(2, "ca2.nordvpn.com", load=2)

    class SequencedClient(_Client):
        def __init__(self) -> None:
            super().__init__(
                {
                    credentials_url: _Response(
                        200,
                        {
                            "username": "service-user",
                            "password": "service-password",
                            "nordlynx_private_key": "private-key",
                        },
                    ),
                    "https://downloads.nordcdn.com/configs/files/ovpn_udp/servers/ca1.nordvpn.com.udp.ovpn": _Response(
                        200, text=OVPN.replace("ca2202.nordvpn.com", "ca1.nordvpn.com")
                    ),
                    "https://downloads.nordcdn.com/configs/files/ovpn_udp/servers/ca2.nordvpn.com.udp.ovpn": _Response(
                        200, text=OVPN.replace("ca2202.nordvpn.com", "ca2.nordvpn.com")
                    ),
                }
            )
        async def get(self, url: str, **kwargs: object) -> _Response:
            self.calls.append({"url": url, **kwargs})
            if url == recommendations_url:
                return _Response(200, [first_server])
            if url == "https://api.nordvpn.com/v1/servers":
                return _Response(200, [second_server])
            return self.responses[url]

    helpers: list[_Helper] = []

    def helper_factory(name: str, argv: tuple[str, ...]) -> _Helper:
        helper = _Helper(name, argv)
        helpers.append(helper)
        return helper

    source = NordOpenVpnEgressSource(
        SecretStr("access-token"),
        binary="sing-box",
        state_dir=tmp_path,
        active_tunnels=1,
        candidate_limit=1,
        base_port=19180,
        protocol="udp",
        rotate_after_successes=4,
        ready_timeout_seconds=1,
        client=SequencedClient(),  # type: ignore[arg-type]
        helper_factory=helper_factory,  # type: ignore[arg-type]
        config_checker=lambda _path: _async_none(),
    )

    first = (await source.start())[0]
    replacement = await source.replace_routes((first.id,))

    assert replacement[0].id == "nord:openvpn:2"
    assert len(helpers) == 2
    await source.close()


@pytest.mark.asyncio
async def test_nord_openvpn_start_can_publish_serving_floor_before_all_slots_fill(tmp_path: Path) -> None:
    credentials_url = "https://api.nordvpn.com/v1/users/services/credentials"
    recommendations_url = "https://api.nordvpn.com/v1/servers/recommendations"
    servers = [_server(1, "ca1.nordvpn.com", load=1), _server(2, "ca2.nordvpn.com", load=2)]
    client = _Client(
        {
            credentials_url: _Response(
                200,
                {"username": "service-user", "password": "service-password", "nordlynx_private_key": "private-key"},
            ),
            recommendations_url: _Response(200, servers),
            "https://downloads.nordcdn.com/configs/files/ovpn_udp/servers/ca1.nordvpn.com.udp.ovpn": _Response(
                200, text=OVPN.replace("ca2202.nordvpn.com", "ca1.nordvpn.com")
            ),
            "https://downloads.nordcdn.com/configs/files/ovpn_udp/servers/ca2.nordvpn.com.udp.ovpn": _Response(
                200, text=OVPN.replace("ca2202.nordvpn.com", "ca2.nordvpn.com")
            ),
        }
    )
    helpers: list[_Helper] = []

    def helper_factory(name: str, argv: tuple[str, ...]) -> _Helper:
        helper = _Helper(name, argv, fail_ready=name.endswith(":1"))
        helpers.append(helper)
        return helper

    source = NordOpenVpnEgressSource(
        SecretStr("access-token"),
        binary="sing-box",
        state_dir=tmp_path,
        active_tunnels=2,
        initial_publish_tunnels=1,
        candidate_limit=2,
        base_port=19190,
        protocol="udp",
        rotate_after_successes=5,
        ready_timeout_seconds=1,
        client=client,  # type: ignore[arg-type]
        helper_factory=helper_factory,  # type: ignore[arg-type]
        config_checker=lambda _path: _async_none(),
    )

    routes = await source.start()

    assert len(routes) == 1
    assert source.active_route_target == 2
    assert source.qualification_target_routes == 1
    await source.close()


@pytest.mark.asyncio
async def test_nord_openvpn_failed_server_cooldown_skips_same_server_on_catalog_replenishment(
    tmp_path: Path,
) -> None:
    credentials_url = "https://api.nordvpn.com/v1/users/services/credentials"
    servers_url = "https://api.nordvpn.com/v1/servers"
    first = _server(1, "ca1.nordvpn.com", load=1)
    second = _server(2, "us2.nordvpn.com", load=2)
    second["locations"] = [{"country": {"code": "US"}}]

    class SequencedClient(_Client):
        def __init__(self) -> None:
            super().__init__(
                {
                    credentials_url: _Response(
                        200,
                        {"username": "service-user", "password": "service-password", "nordlynx_private_key": "private-key"},
                    ),
                    "https://downloads.nordcdn.com/configs/files/ovpn_udp/servers/ca1.nordvpn.com.udp.ovpn": _Response(
                        200, text=OVPN.replace("ca2202.nordvpn.com", "ca1.nordvpn.com")
                    ),
                    "https://downloads.nordcdn.com/configs/files/ovpn_udp/servers/us2.nordvpn.com.udp.ovpn": _Response(
                        200, text=OVPN.replace("ca2202.nordvpn.com", "us2.nordvpn.com")
                    ),
                }
            )
        async def get(self, url: str, **kwargs: object) -> _Response:
            self.calls.append({"url": url, **kwargs})
            if url == "https://api.nordvpn.com/v1/servers/recommendations":
                return _Response(200, [first])
            if url == servers_url:
                return _Response(200, [first, second])
            return self.responses[url]

    attempts: dict[str, int] = {}

    def helper_factory(name: str, argv: tuple[str, ...]) -> _Helper:
        attempts[name] = attempts.get(name, 0) + 1
        return _Helper(name, argv, fail_ready=name == "nord:openvpn:1")

    source = NordOpenVpnEgressSource(
        SecretStr("access-token"),
        binary="sing-box",
        state_dir=tmp_path,
        active_tunnels=1,
        candidate_limit=1,
        base_port=19210,
        protocol="udp",
        rotate_after_successes=5,
        ready_timeout_seconds=1,
        server_failure_cooldown_seconds=900,
        client=SequencedClient(),  # type: ignore[arg-type]
        helper_factory=helper_factory,  # type: ignore[arg-type]
        config_checker=lambda _path: _async_none(),
    )

    startup_routes = await source.start()
    routes = await source.refresh()

    assert startup_routes[0].id == "nord:openvpn:2"
    assert routes[0].id == "nord:openvpn:2"
    assert attempts == {"nord:openvpn:1": 1, "nord:openvpn:2": 1}
    await source.close()


@pytest.mark.asyncio
async def test_nord_openvpn_server_failure_cooldown_expires_and_allows_retry(tmp_path: Path) -> None:
    credentials_url = "https://api.nordvpn.com/v1/users/services/credentials"
    servers_url = "https://api.nordvpn.com/v1/servers"
    first = _server(1, "ca1.nordvpn.com", load=1)
    second = _server(2, "us2.nordvpn.com", load=2)
    second["locations"] = [{"country": {"code": "US"}}]
    now = 100.0

    def clock() -> float:
        return now

    class SequencedClient(_Client):
        def __init__(self) -> None:
            super().__init__(
                {
                    credentials_url: _Response(
                        200,
                        {"username": "service-user", "password": "service-password", "nordlynx_private_key": "private-key"},
                    ),
                    "https://downloads.nordcdn.com/configs/files/ovpn_udp/servers/ca1.nordvpn.com.udp.ovpn": _Response(
                        200, text=OVPN.replace("ca2202.nordvpn.com", "ca1.nordvpn.com")
                    ),
                    "https://downloads.nordcdn.com/configs/files/ovpn_udp/servers/us2.nordvpn.com.udp.ovpn": _Response(
                        200, text=OVPN.replace("ca2202.nordvpn.com", "us2.nordvpn.com")
                    ),
                }
            )
        async def get(self, url: str, **kwargs: object) -> _Response:
            self.calls.append({"url": url, **kwargs})
            if url == "https://api.nordvpn.com/v1/servers/recommendations":
                return _Response(200, [first, second])
            if url == servers_url:
                return _Response(200, [first])
            return self.responses[url]

    attempts: dict[str, int] = {}

    def helper_factory(name: str, argv: tuple[str, ...]) -> _Helper:
        attempts[name] = attempts.get(name, 0) + 1
        return _Helper(name, argv, fail_ready=name == "nord:openvpn:1" and attempts[name] == 1)

    source = NordOpenVpnEgressSource(
        SecretStr("access-token"),
        binary="sing-box",
        state_dir=tmp_path,
        active_tunnels=1,
        candidate_limit=2,
        base_port=19220,
        protocol="udp",
        rotate_after_successes=5,
        ready_timeout_seconds=1,
        server_failure_cooldown_seconds=900,
        clock=clock,
        client=SequencedClient(),  # type: ignore[arg-type]
        helper_factory=helper_factory,  # type: ignore[arg-type]
        config_checker=lambda _path: _async_none(),
    )

    active = (await source.start())[0]
    assert active.id == "nord:openvpn:2"
    now = 1001.0
    replacement = await source.replace_routes((active.id,))

    assert replacement[0].id == "nord:openvpn:1"
    assert attempts["nord:openvpn:1"] == 2
    await source.close()


@pytest.mark.asyncio
async def test_nord_openvpn_global_catalog_round_robins_countries(tmp_path: Path) -> None:
    credentials_url = "https://api.nordvpn.com/v1/users/services/credentials"
    servers_url = "https://api.nordvpn.com/v1/servers"
    ca1 = _server(1, "ca1.nordvpn.com", load=1)
    ca2 = _server(2, "ca2.nordvpn.com", load=2)
    ca3 = _server(3, "ca3.nordvpn.com", load=3)
    us4 = _server(4, "us4.nordvpn.com", load=4)
    us4["locations"] = [{"country": {"code": "US"}}]
    gb5 = _server(5, "uk5.nordvpn.com", load=5)
    gb5["locations"] = [{"country": {"code": "GB"}}]
    responses: dict[str, _Response] = {
        credentials_url: _Response(
            200,
            {"username": "service-user", "password": "service-password", "nordlynx_private_key": "private-key"},
        ),
        servers_url: _Response(200, [ca1, ca2, ca3, us4, gb5]),
    }
    for server in (ca1, ca2, ca3, us4, gb5):
        hostname = str(server["hostname"])
        responses[f"https://downloads.nordcdn.com/configs/files/ovpn_udp/servers/{hostname}.udp.ovpn"] = _Response(
            200, text=OVPN.replace("ca2202.nordvpn.com", hostname)
        )
    helpers: list[_Helper] = []

    def helper_factory(name: str, argv: tuple[str, ...]) -> _Helper:
        helper = _Helper(name, argv)
        helpers.append(helper)
        return helper

    source = NordOpenVpnEgressSource(
        SecretStr("access-token"),
        binary="sing-box",
        state_dir=tmp_path,
        active_tunnels=3,
        candidate_limit=5,
        base_port=19230,
        protocol="udp",
        rotate_after_successes=5,
        ready_timeout_seconds=1,
        client=_Client(responses),  # type: ignore[arg-type]
        helper_factory=helper_factory,  # type: ignore[arg-type]
        config_checker=lambda _path: _async_none(),
    )

    servers = await source._fetch_global_servers()

    assert [server.id for server in servers[:3]] == [1, 4, 5]
    assert {server.country_code for server in servers[:3]} == {"CA", "US", "GB"}
    await source.close()


@pytest.mark.asyncio
async def test_nord_openvpn_start_retries_candidate_waves_until_initial_floor(tmp_path: Path) -> None:
    credentials_url = "https://api.nordvpn.com/v1/users/services/credentials"
    recommendations_url = "https://api.nordvpn.com/v1/servers/recommendations"
    servers = [
        _server(1, "ca1.nordvpn.com", load=1),
        _server(2, "ca2.nordvpn.com", load=2),
        _server(3, "ca3.nordvpn.com", load=3),
    ]
    responses = {
        credentials_url: _Response(
            200,
            {"username": "service-user", "password": "service-password", "nordlynx_private_key": "private-key"},
        ),
        recommendations_url: _Response(200, servers),
    }
    for server in servers:
        hostname = str(server["hostname"])
        responses[f"https://downloads.nordcdn.com/configs/files/ovpn_udp/servers/{hostname}.udp.ovpn"] = _Response(
            200, text=OVPN.replace("ca2202.nordvpn.com", hostname)
        )

    def helper_factory(name: str, argv: tuple[str, ...]) -> _Helper:
        return _Helper(name, argv, fail_ready=name in {"nord:openvpn:1", "nord:openvpn:2"})

    source = NordOpenVpnEgressSource(
        SecretStr("access-token"),
        binary="sing-box",
        state_dir=tmp_path,
        active_tunnels=2,
        initial_publish_tunnels=1,
        candidate_limit=3,
        base_port=19240,
        protocol="udp",
        rotate_after_successes=5,
        ready_timeout_seconds=1,
        client=_Client(responses),  # type: ignore[arg-type]
        helper_factory=helper_factory,  # type: ignore[arg-type]
        config_checker=lambda _path: _async_none(),
    )

    routes = await source.start()

    assert [route.id for route in routes] == ["nord:openvpn:3"]
    await source.close()


@pytest.mark.asyncio
async def test_nord_openvpn_start_degrades_when_initial_floor_cannot_be_reached(tmp_path: Path) -> None:
    credentials_url = "https://api.nordvpn.com/v1/users/services/credentials"
    recommendations_url = "https://api.nordvpn.com/v1/servers/recommendations"
    servers_url = "https://api.nordvpn.com/v1/servers"
    servers = [_server(1, "ca1.nordvpn.com", load=1), _server(2, "ca2.nordvpn.com", load=2)]
    responses = {
        credentials_url: _Response(
            200,
            {"username": "service-user", "password": "service-password", "nordlynx_private_key": "private-key"},
        ),
        recommendations_url: _Response(200, servers),
        servers_url: _Response(200, []),
    }
    for server in servers:
        hostname = str(server["hostname"])
        responses[f"https://downloads.nordcdn.com/configs/files/ovpn_udp/servers/{hostname}.udp.ovpn"] = _Response(
            200, text=OVPN.replace("ca2202.nordvpn.com", hostname)
        )

    source = NordOpenVpnEgressSource(
        SecretStr("access-token"),
        binary="sing-box",
        state_dir=tmp_path,
        active_tunnels=1,
        initial_publish_tunnels=1,
        candidate_limit=2,
        base_port=19241,
        protocol="udp",
        rotate_after_successes=5,
        ready_timeout_seconds=1,
        client=_Client(responses),  # type: ignore[arg-type]
        helper_factory=lambda name, argv: _Helper(name, argv, fail_ready=True),
        config_checker=lambda _path: _async_none(),
    )

    with pytest.raises(EgressSourceError, match="initial serving floor"):
        await source.start()

    await source.close()


@pytest.mark.asyncio
async def test_nord_openvpn_refresh_tries_multiple_candidate_waves_for_missing_slot(tmp_path: Path) -> None:
    credentials_url = "https://api.nordvpn.com/v1/users/services/credentials"
    recommendations_url = "https://api.nordvpn.com/v1/servers/recommendations"
    servers = [
        _server(1, "ca1.nordvpn.com", load=1),
        _server(2, "ca2.nordvpn.com", load=2),
        _server(3, "ca3.nordvpn.com", load=3),
    ]
    responses = {
        credentials_url: _Response(
            200,
            {"username": "service-user", "password": "service-password", "nordlynx_private_key": "private-key"},
        ),
        recommendations_url: _Response(200, servers),
    }
    for server in servers:
        hostname = str(server["hostname"])
        responses[f"https://downloads.nordcdn.com/configs/files/ovpn_udp/servers/{hostname}.udp.ovpn"] = _Response(
            200, text=OVPN.replace("ca2202.nordvpn.com", hostname)
        )

    def helper_factory(name: str, argv: tuple[str, ...]) -> _Helper:
        return _Helper(name, argv, fail_ready=name in {"nord:openvpn:1", "nord:openvpn:2"})

    source = NordOpenVpnEgressSource(
        SecretStr("access-token"),
        binary="sing-box",
        state_dir=tmp_path,
        active_tunnels=1,
        candidate_limit=3,
        base_port=19245,
        protocol="udp",
        rotate_after_successes=5,
        ready_timeout_seconds=1,
        client=_Client(responses),  # type: ignore[arg-type]
        helper_factory=helper_factory,  # type: ignore[arg-type]
        config_checker=lambda _path: _async_none(),
    )

    startup = await source.start()
    refreshed = await source.refresh()

    assert [route.id for route in startup] == ["nord:openvpn:3"]
    assert [route.id for route in refreshed] == ["nord:openvpn:3"]
    await source.close()


@pytest.mark.asyncio
async def test_nord_global_reserve_prioritizes_recommended_countries_before_distant_fallbacks(
    tmp_path: Path,
) -> None:
    recommendations_url = "https://api.nordvpn.com/v1/servers/recommendations"
    servers_url = "https://api.nordvpn.com/v1/servers"
    ca1 = _server(1, "ca1.nordvpn.com", load=1)
    us2 = _server(2, "us2.nordvpn.com", load=2)
    us2["locations"] = [{"country": {"code": "US"}}]
    gb3 = _server(3, "uk3.nordvpn.com", load=0)
    gb3["locations"] = [{"country": {"code": "GB"}}]
    ca4 = _server(4, "ca4.nordvpn.com", load=4)
    us5 = _server(5, "us5.nordvpn.com", load=5)
    us5["locations"] = [{"country": {"code": "US"}}]
    client = _Client(
        {
            recommendations_url: _Response(200, [ca1, us2]),
            servers_url: _Response(200, [gb3, ca4, us5]),
        }
    )
    source = NordOpenVpnEgressSource(
        SecretStr("access-token"),
        binary="sing-box",
        state_dir=tmp_path,
        active_tunnels=1,
        candidate_limit=3,
        base_port=19250,
        protocol="udp",
        rotate_after_successes=5,
        ready_timeout_seconds=1,
        client=client,  # type: ignore[arg-type]
        config_checker=lambda _path: _async_none(),
    )

    await source._fetch_recommended_servers()
    reserve = await source._fetch_global_servers()

    assert [server.country_code for server in reserve] == ["CA", "US", "GB"]
    await source.close()
