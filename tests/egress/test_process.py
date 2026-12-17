from __future__ import annotations

import asyncio

import anyio
import pytest
from packaging.version import Version

from jobili.egress.errors import EgressProcessError
from jobili.egress.process import ManagedHelperProcess, ensure_tcp_port_available, parse_executable_version


class _Process:
    def __init__(self, *, returncode: int | None = None) -> None:
        self.returncode = returncode
        self.terminated = 0
        self.killed = 0
        self.waited = 0
        self.stdout = None

    def terminate(self) -> None:
        self.terminated += 1
        self.returncode = 0

    def kill(self) -> None:
        self.killed += 1
        self.returncode = -9

    async def wait(self) -> int:
        self.waited += 1
        return self.returncode or 0


@pytest.mark.asyncio
async def test_ensure_tcp_port_available_rejects_existing_listener(unused_tcp_port: int) -> None:
    listener = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=unused_tcp_port)
    try:
        with pytest.raises(EgressProcessError, match=str(unused_tcp_port)):
            await ensure_tcp_port_available("127.0.0.1", unused_tcp_port, source="warp-01")
    finally:
        await listener.aclose()


@pytest.mark.asyncio
async def test_managed_helper_uses_argv_without_shell_and_waits_for_tcp(monkeypatch: pytest.MonkeyPatch) -> None:
    process = _Process()
    commands: list[tuple[str, ...]] = []
    attempts = 0

    async def fake_open_process(command: tuple[str, ...], **_: object) -> _Process:
        commands.append(command)
        return process

    class Stream:
        async def aclose(self) -> None:
            return None

    async def fake_connect_tcp(host: str, port: int) -> Stream:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("not ready")
        assert host == "127.0.0.1"
        assert port == 19050
        return Stream()

    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr("jobili.egress.process.anyio.open_process", fake_open_process)
    monkeypatch.setattr("jobili.egress.process.anyio.connect_tcp", fake_connect_tcp)
    monkeypatch.setattr("jobili.egress.process.anyio.sleep", fake_sleep)
    helper = ManagedHelperProcess("tor", ("tor", "--SocksPort", "127.0.0.1:19050"))

    await helper.start()
    await helper.wait_tcp_ready("127.0.0.1", 19050, timeout_seconds=1)

    assert commands == [("tor", "--SocksPort", "127.0.0.1:19050")]
    assert attempts == 2
    await helper.close()
    assert process.terminated == 1
    assert process.waited == 1


@pytest.mark.asyncio
async def test_managed_helper_detects_premature_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    process = _Process(returncode=2)

    async def fake_open_process(command: tuple[str, ...], **_: object) -> _Process:
        del command
        return process

    monkeypatch.setattr("jobili.egress.process.anyio.open_process", fake_open_process)
    helper = ManagedHelperProcess("tor", ("tor",))
    await helper.start()

    with pytest.raises(EgressProcessError, match="tor"):
        await helper.wait_tcp_ready("127.0.0.1", 19050, timeout_seconds=1)

    await helper.close()
    assert process.waited >= 1


@pytest.mark.asyncio
async def test_managed_helper_forces_stubborn_child_down_within_supervisor_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StubbornProcess(_Process):
        def __init__(self) -> None:
            super().__init__()
            self.exited = asyncio.Event()

        def terminate(self) -> None:
            self.terminated += 1

        def kill(self) -> None:
            super().kill()
            self.exited.set()

        async def wait(self) -> int:
            self.waited += 1
            if self.returncode is None:
                await self.exited.wait()
            return self.returncode or 0

    process = StubbornProcess()

    async def fake_open_process(command: tuple[str, ...], **_: object) -> StubbornProcess:
        del command
        return process

    monkeypatch.setattr("jobili.egress.process.anyio.open_process", fake_open_process)
    helper = ManagedHelperProcess("warp-0", ("usque", "socks"))
    await helper.start()

    with anyio.fail_after(1.0):
        await helper.close()

    assert process.terminated == 1
    assert process.killed == 1


@pytest.mark.asyncio
async def test_managed_helper_tolerates_exit_race_during_terminate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ExitRaceProcess(_Process):
        def terminate(self) -> None:
            self.terminated += 1
            self.returncode = 0
            raise ProcessLookupError

    process = ExitRaceProcess()

    async def fake_open_process(command: tuple[str, ...], **_: object) -> ExitRaceProcess:
        del command
        return process

    monkeypatch.setattr("jobili.egress.process.anyio.open_process", fake_open_process)
    helper = ManagedHelperProcess("warp-0", ("usque", "socks"))
    await helper.start()

    await helper.close()

    assert process.terminated == 1
    assert process.waited == 1


@pytest.mark.asyncio
async def test_managed_helper_tolerates_exit_race_during_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class KillRaceProcess(_Process):
        def __init__(self) -> None:
            super().__init__()
            self.exited = asyncio.Event()

        def terminate(self) -> None:
            self.terminated += 1

        def kill(self) -> None:
            self.killed += 1
            self.returncode = -9
            self.exited.set()
            raise ProcessLookupError

        async def wait(self) -> int:
            self.waited += 1
            if self.returncode is None:
                await self.exited.wait()
            return self.returncode or 0

    process = KillRaceProcess()

    async def fake_open_process(command: tuple[str, ...], **_: object) -> KillRaceProcess:
        del command
        return process

    monkeypatch.setattr("jobili.egress.process.anyio.open_process", fake_open_process)
    helper = ManagedHelperProcess(
        "warp-0",
        ("usque", "socks"),
        shutdown_grace_seconds=0.01,
    )
    await helper.start()

    await helper.close()

    assert process.terminated == 1
    assert process.killed == 1
    assert process.waited >= 2


@pytest.mark.asyncio
async def test_managed_helper_close_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    process = _Process()

    async def fake_open_process(command: tuple[str, ...], **_: object) -> _Process:
        del command
        return process

    monkeypatch.setattr("jobili.egress.process.anyio.open_process", fake_open_process)
    helper = ManagedHelperProcess("warp-0", ("usque", "socks"))
    await helper.start()

    await helper.close()
    await helper.close()

    assert process.terminated == 1


def test_parse_executable_version_uses_packaging_and_rejects_unknown_output() -> None:
    assert parse_executable_version("usque version: 4.2.1\nCommit: abc\n", prefix="usque version:") == Version("4.2.1")
    assert parse_executable_version("Tor version 0.4.9.2.", prefix="Tor version") == Version("0.4.9.2")
    with pytest.raises(EgressProcessError, match="version"):
        parse_executable_version("development build", prefix="usque version:")


@pytest.mark.asyncio
async def test_managed_helper_output_reader_can_be_closed_from_a_different_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    send, receive = anyio.create_memory_object_stream[bytes](1)
    process = _Process()
    process.stdout = receive  # type: ignore[assignment]

    async def fake_open_process(command: tuple[str, ...], **_: object) -> _Process:
        del command
        return process

    monkeypatch.setattr("jobili.egress.process.anyio.open_process", fake_open_process)
    helper = ManagedHelperProcess("warp-0", ("usque", "socks"))

    await asyncio.create_task(helper.start())
    await send.aclose()
    await asyncio.create_task(helper.close())

    assert process.terminated == 1
    assert process.waited == 1


@pytest.mark.asyncio
async def test_managed_helper_waits_for_matching_captured_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    send, receive = anyio.create_memory_object_stream[bytes](2)
    process = _Process()
    process.stdout = receive  # type: ignore[assignment]

    async def fake_open_process(command: tuple[str, ...], **_: object) -> _Process:
        del command
        return process

    monkeypatch.setattr("jobili.egress.process.anyio.open_process", fake_open_process)
    helper = ManagedHelperProcess("tor", ("tor",))
    await helper.start()
    await send.send(b"Bootstrapped 95% (circuit_create): Establishing a Tor circuit\n")

    async def wait_bootstrap() -> None:
        await helper.wait_output_contains(
            "Bootstrapped 100% (done): Done",
            timeout_seconds=1,
        )

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(wait_bootstrap)
        await anyio.sleep(0)
        await send.send(b"Bootstrapped 100% (done): Done\n")

    await send.aclose()
    await helper.close()
