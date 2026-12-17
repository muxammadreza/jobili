from __future__ import annotations

import asyncio
import stat
from pathlib import Path

import anyio
import pytest
from packaging.version import Version

from jobili.config import Settings
from jobili.egress.cli import main
from jobili.egress.errors import EgressProcessError, EgressSourceError
from jobili.egress.warp import WarpEgressSource


class _Helper:
    def __init__(self, name: str, argv: tuple[str, ...], *, fail_ready: bool = False) -> None:
        self.name = name
        self.argv = argv
        self.fail_ready = fail_ready
        self.started = 0
        self.ready: list[tuple[str, int, float]] = []
        self.closed = 0

    async def start(self) -> None:
        self.started += 1

    async def wait_tcp_ready(self, host: str, port: int, *, timeout_seconds: float) -> None:
        self.ready.append((host, port, timeout_seconds))
        if self.fail_ready:
            raise EgressProcessError(self.name, "not ready")

    async def wait_exit(self) -> int:
        return 1

    async def close(self) -> None:
        self.closed += 1


def _write_configs(directory: Path, count: int) -> tuple[Path, ...]:
    directory.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for index in range(1, count + 1):
        path = directory / f"warp-{index:02d}.json"
        path.write_text('{"private_key":"secret-material"}', encoding="utf-8")
        paths.append(path)
    return tuple(paths)


def test_warp_routes_are_deduplicated_by_observed_exit_ip() -> None:
    assert WarpEgressSource.deduplicate_exit_ips is True


@pytest.mark.asyncio
async def test_warp_source_rejects_preowned_listener_before_helper_start(
    tmp_path: Path,
    unused_tcp_port: int,
) -> None:
    _write_configs(tmp_path / "warp", 1)
    helpers: list[_Helper] = []

    def helper_factory(name: str, argv: tuple[str, ...]) -> _Helper:
        helper = _Helper(name, argv)
        helpers.append(helper)
        return helper

    async def version_reader(_: str) -> Version:
        return Version("4.2.1")

    listener = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=unused_tcp_port)
    source = WarpEgressSource(
        binary="usque",
        route_count=1,
        base_port=unused_tcp_port,
        state_dir=tmp_path,
        helper_factory=helper_factory,  # type: ignore[arg-type]
        version_reader=version_reader,
    )
    try:
        with pytest.raises(EgressSourceError, match="no provisioned WARP identity became ready"):
            await source.start()
        assert helpers == []
    finally:
        await source.close()
        await listener.aclose()


@pytest.mark.asyncio
async def test_warp_source_discovers_exact_requested_configs_and_binds_loopback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_paths = _write_configs(tmp_path / "warp", 3)
    helpers: list[_Helper] = []

    def helper_factory(name: str, argv: tuple[str, ...]) -> _Helper:
        helper = _Helper(name, argv)
        helpers.append(helper)
        return helper

    async def version_reader(_: str) -> Version:
        return Version("4.2.1")

    async def port_available(_: str, __: int, *, source: str) -> None:
        del source

    monkeypatch.setattr("jobili.egress.warp.ensure_tcp_port_available", port_available)

    source = WarpEgressSource(
        binary="usque",
        route_count=2,
        base_port=19100,
        state_dir=tmp_path,
        helper_factory=helper_factory,  # type: ignore[arg-type]
        version_reader=version_reader,
    )

    routes = await source.start()

    assert len(routes) == 2
    assert len(helpers) == 2
    assert stat.S_IMODE((tmp_path / "warp").stat().st_mode) == 0o700
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in config_paths)
    for index, (helper, config_path, route) in enumerate(zip(helpers, config_paths, routes, strict=False)):
        port = 19100 + index
        assert helper.argv == (
            "usque",
            "--config",
            str(config_path),
            "l4-socks",
            "--bind",
            "127.0.0.1",
            "--port",
            str(port),
        )
        assert helper.ready == [("127.0.0.1", port, 30.0)]
        assert "secret-material" not in repr(helper.argv)
        assert route.id == f"warp-{index + 1:02d}"
        assert route.source == "warp"
        assert route.scheme == "socks5h"
        assert route.max_concurrency == 1
        assert route.supports_static and route.supports_browser
        assert "secret-material" not in repr(route)
    await source.close()
    assert all(helper.closed == 1 for helper in helpers)


@pytest.mark.asyncio
async def test_warp_source_closes_helpers_concurrently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_configs(tmp_path / "warp", 2)
    started = 0
    both_started = asyncio.Event()
    helpers: list[_Helper] = []

    class BlockingCloseHelper(_Helper):
        async def close(self) -> None:
            nonlocal started
            started += 1
            if started == 2:
                both_started.set()
            await both_started.wait()
            await super().close()

    def helper_factory(name: str, argv: tuple[str, ...]) -> BlockingCloseHelper:
        helper = BlockingCloseHelper(name, argv)
        helpers.append(helper)
        return helper

    async def version_reader(_: str) -> Version:
        return Version("4.2.1")

    async def port_available(_: str, __: int, *, source: str) -> None:
        del source

    monkeypatch.setattr("jobili.egress.warp.ensure_tcp_port_available", port_available)

    source = WarpEgressSource(
        binary="usque",
        route_count=2,
        base_port=19100,
        state_dir=tmp_path,
        helper_factory=helper_factory,
        version_reader=version_reader,
    )
    await source.start()

    with anyio.fail_after(0.5):
        await source.close()

    assert [helper.closed for helper in helpers] == [1, 1]


@pytest.mark.asyncio
async def test_warp_missing_provisioned_configs_is_actionable_and_never_registers(tmp_path: Path) -> None:
    helpers: list[_Helper] = []

    def helper_factory(name: str, argv: tuple[str, ...]) -> _Helper:
        helper = _Helper(name, argv)
        helpers.append(helper)
        return helper

    async def version_reader(_: str) -> Version:
        return Version("4.2.1")

    source = WarpEgressSource(
        binary="usque",
        route_count=2,
        base_port=19100,
        state_dir=tmp_path,
        helper_factory=helper_factory,  # type: ignore[arg-type]
        version_reader=version_reader,
    )

    with pytest.raises(EgressSourceError, match="provisioned"):
        await source.start()
    assert helpers == []


@pytest.mark.asyncio
async def test_warp_omits_failed_identity_and_keeps_healthy_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_configs(tmp_path / "warp", 2)
    helpers: list[_Helper] = []

    def helper_factory(name: str, argv: tuple[str, ...]) -> _Helper:
        helper = _Helper(name, argv, fail_ready=name == "warp-02")
        helpers.append(helper)
        return helper

    async def version_reader(_: str) -> Version:
        return Version("4.2.1")

    async def port_available(_: str, __: int, *, source: str) -> None:
        del source

    monkeypatch.setattr("jobili.egress.warp.ensure_tcp_port_available", port_available)

    source = WarpEgressSource(
        binary="usque",
        route_count=2,
        base_port=19100,
        state_dir=tmp_path,
        helper_factory=helper_factory,  # type: ignore[arg-type]
        version_reader=version_reader,
    )

    routes = await source.start()

    assert tuple(route.id for route in routes) == ("warp-01",)
    assert helpers[1].closed == 1
    await source.close()
    assert helpers[0].closed == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [Version("4.1.9"), Version("5.0.0")])
async def test_warp_rejects_unsupported_version(tmp_path: Path, version: Version) -> None:
    _write_configs(tmp_path / "warp", 1)

    async def version_reader(_: str) -> Version:
        return version

    source = WarpEgressSource(
        binary="usque",
        route_count=1,
        base_port=19100,
        state_dir=tmp_path,
        version_reader=version_reader,
    )

    with pytest.raises(EgressSourceError, match="version"):
        await source.start()


def test_warp_register_cli_requires_explicit_tos_acceptance(tmp_path: Path) -> None:
    configured = Settings(_env_file=None, jobili_egress_state_dir=tmp_path)

    with pytest.raises(SystemExit):
        main(["warp", "register"], configuration=configured, runner=lambda _: 0)


def test_warp_register_cli_invokes_usque_accept_tos_and_named_config(tmp_path: Path) -> None:
    configured = Settings(
        _env_file=None,
        jobili_egress_state_dir=tmp_path,
        jobili_warp_binary="custom-usque",
    )
    commands: list[tuple[str, ...]] = []

    def runner(argv: tuple[str, ...]) -> int:
        commands.append(argv)
        config_path = Path(argv[argv.index("--config") + 1])
        config_path.write_text('{"provisioned":true}', encoding="utf-8")
        return 0

    exit_code = main(
        ["warp", "register", "--accept-cloudflare-tos"],
        configuration=configured,
        runner=runner,
    )

    expected = tmp_path / "warp" / "warp-01.json"
    assert exit_code == 0
    assert commands == [
        (
            "custom-usque",
            "--config",
            str(expected),
            "register",
            "--accept-tos",
        )
    ]
    assert expected.exists()


def test_warp_provision_cli_creates_requested_identity_count_and_is_idempotent(tmp_path: Path) -> None:
    configured = Settings(
        _env_file=None,
        jobili_egress_state_dir=tmp_path,
        jobili_warp_binary="custom-usque",
    )
    commands: list[tuple[str, ...]] = []
    sleeps: list[float] = []

    def runner(argv: tuple[str, ...]) -> int:
        commands.append(argv)
        config_path = Path(argv[argv.index("--config") + 1])
        config_path.write_text('{"provisioned":true}', encoding="utf-8")
        return 0

    exit_code = main(
        [
            "warp",
            "provision",
            "--count",
            "3",
            "--interval-seconds",
            "7",
            "--accept-cloudflare-tos",
        ],
        configuration=configured,
        runner=runner,
        sleeper=sleeps.append,
    )

    assert exit_code == 0
    warp_dir = tmp_path / "warp"
    assert tuple(path.name for path in sorted(warp_dir.glob("warp-*.json"))) == (
        "warp-01.json",
        "warp-02.json",
        "warp-03.json",
    )
    assert [Path(command[command.index("--config") + 1]).name for command in commands] == [
        "warp-01.json",
        "warp-02.json",
        "warp-03.json",
    ]
    assert all(command[-2:] == ("register", "--accept-tos") for command in commands)
    assert sleeps == [7.0, 7.0]

    commands.clear()
    sleeps.clear()
    assert (
        main(
            ["warp", "provision", "--count", "3", "--accept-cloudflare-tos"],
            configuration=configured,
            runner=runner,
            sleeper=sleeps.append,
        )
        == 0
    )
    assert commands == []
    assert sleeps == []


def test_warp_provision_cli_requires_explicit_tos_acceptance(tmp_path: Path) -> None:
    configured = Settings(_env_file=None, jobili_egress_state_dir=tmp_path)

    with pytest.raises(SystemExit):
        main(
            ["warp", "provision", "--count", "2"],
            configuration=configured,
            runner=lambda _: 0,
        )


def test_warp_provision_cli_repairs_missing_requested_slot(tmp_path: Path) -> None:
    warp_dir = tmp_path / "warp"
    _write_configs(warp_dir, 3)
    (warp_dir / "warp-02.json").unlink()
    (warp_dir / "warp-04.json").write_text('{"provisioned":true}', encoding="utf-8")
    configured = Settings(
        _env_file=None,
        jobili_egress_state_dir=tmp_path,
        jobili_warp_binary="custom-usque",
    )
    commands: list[tuple[str, ...]] = []

    def runner(argv: tuple[str, ...]) -> int:
        commands.append(argv)
        Path(argv[argv.index("--config") + 1]).write_text('{"provisioned":true}', encoding="utf-8")
        return 0

    assert (
        main(
            ["warp", "provision", "--count", "3", "--accept-cloudflare-tos"],
            configuration=configured,
            runner=runner,
            sleeper=lambda _: None,
        )
        == 0
    )
    assert len(commands) == 1
    assert Path(commands[0][commands[0].index("--config") + 1]).name == "warp-02.json"
