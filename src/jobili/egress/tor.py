from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from packaging.version import Version
from yarl import URL

from jobili.proxy import ProxyEndpoint

from .process import ManagedHelperProcess, ensure_tcp_port_available, read_executable_version

TOR_BOOTSTRAP_READY_LOG = "Bootstrapped 100% (done): Done"


class _HelperProcess(Protocol):
    async def start(self) -> None: ...

    async def wait_tcp_ready(self, host: str, port: int, *, timeout_seconds: float) -> None: ...

    async def wait_output_contains(self, text: str, *, timeout_seconds: float) -> None: ...

    async def wait_exit(self) -> int: ...

    async def close(self) -> None: ...


HelperFactory = Callable[[str, tuple[str, ...]], _HelperProcess]
VersionReader = Callable[[str], Awaitable[Version]]


@dataclass(slots=True)
class _TorSlot:
    index: int
    generation: int
    isolation_password: str


async def _read_tor_version(binary: str) -> Version:
    return await read_executable_version(
        binary,
        args=("--version",),
        prefix="Tor version",
        minimum=Version("0.4.9.1"),
        maximum_exclusive=Version("0.5"),
    )


class TorEgressSource:
    source = "tor"
    deduplicate_exit_ips = True
    qualification_attempts = 2

    def __init__(
        self,
        *,
        binary: str,
        socks_port: int,
        route_count: int,
        state_dir: Path,
        helper_factory: HelperFactory = ManagedHelperProcess,
        version_reader: VersionReader = _read_tor_version,
        readiness_timeout_seconds: float = 60.0,
        refresh_interval_seconds: float = 300.0,
        serving_min_routes: int = 1,
    ) -> None:
        if not 1 <= serving_min_routes <= route_count:
            raise ValueError("Tor serving minimum must be between 1 and the route target")
        self._binary = binary
        self._socks_port = socks_port
        self._route_count = route_count
        self.active_route_target = route_count
        self.serving_route_floor = serving_min_routes
        self.refresh_interval_seconds = refresh_interval_seconds
        self.qualification_target_routes = route_count
        self.qualification_concurrency = min(route_count, 8)
        self._data_dir = state_dir / "tor"
        self._helper_factory = helper_factory
        self._version_reader = version_reader
        self._readiness_timeout_seconds = readiness_timeout_seconds
        self._slots = {index: self._new_slot(index, generation=1) for index in range(1, route_count + 1)}
        self._helper: _HelperProcess | None = None
        self._unexpected_exit = False
        self._closing = False
        self._closed = False
        self._provisioning_lock = asyncio.Lock()

    async def start(self) -> tuple[ProxyEndpoint, ...]:
        async with self._provisioning_lock:
            if self._closed:
                return ()
            if self._helper is None:
                await self._start_helper(check_version=True)
            return self._current_routes()

    async def refresh(self) -> tuple[ProxyEndpoint, ...]:
        async with self._provisioning_lock:
            if self._closed or self._closing:
                return ()
            if self._unexpected_exit or self._helper is None:
                await self._restart_helper()
            return self._current_routes()

    async def replace_routes(self, route_ids: tuple[str, ...]) -> tuple[ProxyEndpoint, ...]:
        if self._closed or not route_ids:
            return ()
        async with self._provisioning_lock:
            current_by_id = {self._route_id(slot): slot for slot in self._slots.values()}
            replacements: list[ProxyEndpoint] = []
            seen_slots: set[int] = set()
            for route_id in route_ids:
                slot = current_by_id.get(route_id)
                if slot is None or slot.index in seen_slots:
                    continue
                seen_slots.add(slot.index)
                replacement = self._new_slot(slot.index, generation=slot.generation + 1)
                self._slots[slot.index] = replacement
                replacements.append(self._build_route(replacement))
            return tuple(replacements)

    async def watch(self, refresh_callback: Callable[[], Awaitable[None]]) -> None:
        """Wait for the current daemon to exit unexpectedly, then request one refresh.

        The runtime re-invokes ``watch`` after it returns, so every later daemon generation is
        watched too. A daemon that is still down after a failed restart is retried here.
        """
        helper = self._helper
        if helper is None:
            if self._unexpected_exit and not (self._closing or self._closed):
                await refresh_callback()
            return
        await helper.wait_exit()
        if self._closing or self._closed:
            return
        async with self._provisioning_lock:
            if self._helper is helper:
                await helper.close()
                self._helper = None
                self._unexpected_exit = True
        await refresh_callback()

    async def close(self) -> None:
        self._closing = True
        async with self._provisioning_lock:
            if self._closed:
                return
            self._closed = True
            helper = self._helper
            self._helper = None
            if helper is not None:
                await helper.close()

    async def _restart_helper(self) -> None:
        helper = self._helper
        self._helper = None
        if helper is not None:
            await helper.close()
        self._rotate_all_slots()
        await self._start_helper(check_version=False)
        self._unexpected_exit = False

    async def _start_helper(self, *, check_version: bool) -> None:
        self._data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._data_dir.chmod(0o700)
        if check_version:
            await self._version_reader(self._binary)
        await ensure_tcp_port_available("127.0.0.1", self._socks_port, source=self.source)
        torrc = self._write_torrc()
        helper = self._helper_factory("tor", (self._binary, "-f", str(torrc)))
        try:
            await helper.start()
            await helper.wait_tcp_ready(
                "127.0.0.1",
                self._socks_port,
                timeout_seconds=self._readiness_timeout_seconds,
            )
            await helper.wait_output_contains(
                TOR_BOOTSTRAP_READY_LOG,
                timeout_seconds=self._readiness_timeout_seconds,
            )
        except BaseException:
            await helper.close()
            raise
        self._helper = helper

    def _rotate_all_slots(self) -> None:
        self._slots = {
            index: self._new_slot(index, generation=slot.generation + 1) for index, slot in self._slots.items()
        }

    @staticmethod
    def _new_slot(index: int, *, generation: int) -> _TorSlot:
        return _TorSlot(
            index=index,
            generation=generation,
            isolation_password=f"jobili-{secrets.token_urlsafe(12)}",
        )

    def _current_routes(self) -> tuple[ProxyEndpoint, ...]:
        return tuple(self._build_route(self._slots[index]) for index in sorted(self._slots))

    @staticmethod
    def _route_id(slot: _TorSlot) -> str:
        return f"tor-{slot.index:02d}-g{slot.generation:06d}"

    def _write_torrc(self) -> Path:
        torrc = self._data_dir / "torrc"
        data_directory = str(self._data_dir).replace("\\", "\\\\").replace('"', '\\"')
        content = (
            "ClientOnly 1\n"
            f'DataDirectory "{data_directory}"\n'
            f"__OwningControllerProcess {os.getpid()}\n"
            f"SocksPort 127.0.0.1:{self._socks_port} IsolateSOCKSAuth\n"
            "Log notice stdout\n"
        )
        torrc.write_text(content, encoding="utf-8")
        torrc.chmod(0o600)
        return torrc

    def _build_route(self, slot: _TorSlot) -> ProxyEndpoint:
        url = URL.build(
            scheme="socks5h",
            host="127.0.0.1",
            port=self._socks_port,
            user="<torS0X>0",
            password=slot.isolation_password,
        )
        return ProxyEndpoint(
            id=self._route_id(slot),
            url=str(url),
            source=self.source,
            supports_static=True,
            supports_browser=True,
            trust_class="trusted",
            replaceable=True,
        )
