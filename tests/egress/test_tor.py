from __future__ import annotations

import os
import stat
from pathlib import Path

import anyio
import pytest
from packaging.version import Version
from yarl import URL

from jobili.egress.errors import EgressProcessError
from jobili.egress.tor import TorEgressSource


class _Helper:
    def __init__(self, name: str, argv: tuple[str, ...]) -> None:
        self.name = name
        self.argv = argv
        self.started = 0
        self.ready: list[tuple[str, int, float]] = []
        self.output_waits: list[tuple[str, float]] = []
        self.output_error: Exception | None = None
        self.closed = 0
        self.exit_code = 1

    async def start(self) -> None:
        self.started += 1

    async def wait_tcp_ready(self, host: str, port: int, *, timeout_seconds: float) -> None:
        self.ready.append((host, port, timeout_seconds))

    async def wait_output_contains(self, text: str, *, timeout_seconds: float) -> None:
        self.output_waits.append((text, timeout_seconds))
        if self.output_error is not None:
            raise self.output_error

    async def wait_exit(self) -> int:
        return self.exit_code

    async def close(self) -> None:
        self.closed += 1


@pytest.mark.asyncio
async def test_tor_source_rejects_preowned_listener_before_helper_start(
    tmp_path: Path,
    unused_tcp_port: int,
) -> None:
    helpers: list[_Helper] = []

    def helper_factory(name: str, argv: tuple[str, ...]) -> _Helper:
        helper = _Helper(name, argv)
        helpers.append(helper)
        return helper

    async def version_reader(_: str) -> Version:
        return Version("0.4.9.2")

    listener = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=unused_tcp_port)
    source = TorEgressSource(
        binary="tor",
        socks_port=unused_tcp_port,
        route_count=1,
        state_dir=tmp_path,
        helper_factory=helper_factory,  # type: ignore[arg-type]
        version_reader=version_reader,
    )
    try:
        with pytest.raises(EgressProcessError, match=str(unused_tcp_port)):
            await source.start()
        assert helpers == []
    finally:
        await source.close()
        await listener.aclose()


@pytest.mark.asyncio
async def test_tor_source_writes_private_config_verifies_version_and_builds_typed_isolation_routes(
    tmp_path: Path,
    unused_tcp_port: int,
) -> None:
    helpers: list[_Helper] = []
    version_calls: list[str] = []

    def helper_factory(name: str, argv: tuple[str, ...]) -> _Helper:
        helper = _Helper(name, argv)
        helpers.append(helper)
        return helper

    async def version_reader(binary: str) -> Version:
        version_calls.append(binary)
        return Version("0.4.9.2")

    source = TorEgressSource(
        binary="tor",
        socks_port=unused_tcp_port,
        route_count=4,
        state_dir=tmp_path,
        helper_factory=helper_factory,  # type: ignore[arg-type]
        version_reader=version_reader,
    )

    routes = await source.start()

    assert source.qualification_target_routes == 4
    assert source.qualification_concurrency == 4
    assert source.active_route_target == 4
    assert source.serving_route_floor == 1
    assert source.refresh_interval_seconds == 300.0
    assert source.deduplicate_exit_ips is True
    assert version_calls == ["tor"]
    assert len(helpers) == 1
    helper = helpers[0]
    assert helper.started == 1
    assert helper.ready == [("127.0.0.1", unused_tcp_port, 60.0)]
    assert helper.output_waits == [("Bootstrapped 100% (done): Done", 60.0)]
    assert helper.argv[:2] == ("tor", "-f")
    torrc = Path(helper.argv[2])
    assert torrc.parent == tmp_path / "tor"
    assert stat.S_IMODE(torrc.stat().st_mode) == 0o600
    config = torrc.read_text(encoding="utf-8")
    assert f"SocksPort 127.0.0.1:{unused_tcp_port} IsolateSOCKSAuth" in config
    assert f"__OwningControllerProcess {os.getpid()}" in config
    assert "Log notice stdout" in config
    assert "ControlPort" not in config
    assert "CookieAuthentication" not in config

    assert len(routes) == 4
    passwords: set[str] = set()
    for route in routes:
        parsed = URL(route.url)
        assert parsed.user == "<torS0X>0"
        assert parsed.password is not None and parsed.password.startswith("jobili-")
        passwords.add(parsed.password)
        assert parsed.host == "127.0.0.1"
        assert parsed.port == unused_tcp_port
        assert route.source == "tor"
        assert route.supports_browser and route.supports_static
        assert route.replaceable is True
        assert "-g000001" in route.id
    assert len(passwords) == 4

    await source.close()
    await source.close()
    assert helper.closed == 1


@pytest.mark.asyncio
async def test_tor_unexpected_exit_refresh_restarts_helper(
    tmp_path: Path,
    unused_tcp_port: int,
) -> None:
    helpers: list[_Helper] = []

    def helper_factory(name: str, argv: tuple[str, ...]) -> _Helper:
        helper = _Helper(name, argv)
        helpers.append(helper)
        return helper

    async def version_reader(_: str) -> Version:
        return Version("0.4.9.2")

    source = TorEgressSource(
        binary="tor",
        socks_port=unused_tcp_port,
        route_count=1,
        state_dir=tmp_path,
        helper_factory=helper_factory,  # type: ignore[arg-type]
        version_reader=version_reader,
    )
    assert len(await source.start()) == 1
    refreshed = 0

    async def callback() -> None:
        nonlocal refreshed
        refreshed += 1

    await source.watch(callback)

    assert refreshed == 1
    recovered_routes = await source.refresh()
    assert len(recovered_routes) == 1
    assert recovered_routes[0].id.endswith("g000002")
    assert len(helpers) == 2
    assert helpers[1].started == 1
    await source.close()


@pytest.mark.asyncio
async def test_tor_source_closes_helper_when_bootstrap_health_wait_fails(
    tmp_path: Path,
    unused_tcp_port: int,
) -> None:
    helpers: list[_Helper] = []

    def helper_factory(name: str, argv: tuple[str, ...]) -> _Helper:
        helper = _Helper(name, argv)
        helper.output_error = TimeoutError("Tor bootstrap did not become healthy")
        helpers.append(helper)
        return helper

    async def version_reader(_: str) -> Version:
        return Version("0.4.9.2")

    source = TorEgressSource(
        binary="tor",
        socks_port=unused_tcp_port,
        route_count=1,
        state_dir=tmp_path,
        helper_factory=helper_factory,  # type: ignore[arg-type]
        version_reader=version_reader,
    )

    with pytest.raises(TimeoutError, match="bootstrap"):
        await source.start()

    assert len(helpers) == 1
    assert helpers[0].closed == 1


@pytest.mark.asyncio
async def test_tor_replace_routes_rotates_only_requested_isolation_generation(
    tmp_path: Path,
    unused_tcp_port: int,
) -> None:
    helpers: list[_Helper] = []

    def helper_factory(name: str, argv: tuple[str, ...]) -> _Helper:
        helper = _Helper(name, argv)
        helpers.append(helper)
        return helper

    async def version_reader(_: str) -> Version:
        return Version("0.4.9.2")

    source = TorEgressSource(
        binary="tor",
        socks_port=unused_tcp_port,
        route_count=2,
        state_dir=tmp_path,
        helper_factory=helper_factory,  # type: ignore[arg-type]
        version_reader=version_reader,
    )
    routes = await source.start()
    first = routes[0]
    second = routes[1]
    first_password = URL(first.url).password

    replacements = await source.replace_routes((first.id,))

    assert len(replacements) == 1
    replacement = replacements[0]
    assert replacement.id == "tor-01-g000002"
    assert URL(replacement.url).password != first_password
    assert replacement.replaceable is True
    assert second.id == "tor-02-g000001"
    assert "jobili-" not in replacement.id
    await source.close()
