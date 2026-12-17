from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol

import anyio
from packaging.version import Version

from jobili.proxy import ProxyEndpoint

from .errors import EgressProcessError, EgressSourceError
from .process import ManagedHelperProcess, ensure_tcp_port_available, read_executable_version

_MIN_USQUE_VERSION = Version("4.2.0")
_MAX_USQUE_VERSION = Version("5.0.0")


class _HelperProcess(Protocol):
    async def start(self) -> None: ...

    async def wait_tcp_ready(self, host: str, port: int, *, timeout_seconds: float) -> None: ...

    async def wait_exit(self) -> int: ...

    async def close(self) -> None: ...


HelperFactory = Callable[[str, tuple[str, ...]], _HelperProcess]
VersionReader = Callable[[str], Awaitable[Version]]


async def _read_usque_version(binary: str) -> Version:
    return await read_executable_version(
        binary,
        args=("version",),
        prefix="usque version:",
        minimum=_MIN_USQUE_VERSION,
        maximum_exclusive=_MAX_USQUE_VERSION,
    )


class WarpEgressSource:
    source = "warp"
    deduplicate_exit_ips = True
    qualification_attempts = 2

    def __init__(
        self,
        *,
        binary: str,
        route_count: int,
        base_port: int,
        state_dir: Path,
        helper_factory: HelperFactory = ManagedHelperProcess,
        version_reader: VersionReader = _read_usque_version,
        readiness_timeout_seconds: float = 30.0,
    ) -> None:
        self._binary = binary
        self._route_count = route_count
        self._base_port = base_port
        self._warp_dir = state_dir / "warp"
        self._helper_factory = helper_factory
        self._version_reader = version_reader
        self._readiness_timeout_seconds = readiness_timeout_seconds
        self._helpers: dict[str, _HelperProcess] = {}
        self._routes: dict[str, ProxyEndpoint] = {}
        self._failed_route_ids: set[str] = set()
        self._closing = False
        self._closed = False

    async def start(self) -> tuple[ProxyEndpoint, ...]:
        config_paths = self._provisioned_configs()
        if len(config_paths) < self._route_count:
            raise EgressSourceError(
                "warp",
                f"requires {self._route_count} provisioned config(s) under the WARP state directory",
            )

        version = await self._version_reader(self._binary)
        if version < _MIN_USQUE_VERSION or version >= _MAX_USQUE_VERSION:
            raise EgressSourceError("warp", "unsupported usque version")

        selected = config_paths[: self._route_count]
        for index, config_path in enumerate(selected, start=1):
            route_id = f"warp-{index:02d}"
            port = self._base_port + index - 1
            try:
                await ensure_tcp_port_available("127.0.0.1", port, source=route_id)
            except EgressProcessError:
                continue
            argv = (
                self._binary,
                "--config",
                str(config_path),
                "l4-socks",
                "--bind",
                "127.0.0.1",
                "--port",
                str(port),
            )
            helper = self._helper_factory(route_id, argv)
            try:
                await helper.start()
                await helper.wait_tcp_ready(
                    "127.0.0.1",
                    port,
                    timeout_seconds=self._readiness_timeout_seconds,
                )
            except asyncio.CancelledError:
                await helper.close()
                raise
            except Exception:
                await helper.close()
                continue
            self._helpers[route_id] = helper
            self._routes[route_id] = ProxyEndpoint(
                id=route_id,
                url=f"socks5h://127.0.0.1:{port}",
                source="warp",
                max_concurrency=1,
                supports_static=True,
                supports_browser=True,
                trust_class="trusted",
            )

        if not self._routes:
            raise EgressSourceError("warp", "no provisioned WARP identity became ready")
        return self._current_routes()

    async def refresh(self) -> tuple[ProxyEndpoint, ...]:
        return self._current_routes()

    async def watch(self, refresh_callback: Callable[[], Awaitable[None]]) -> None:
        while not self._closing:
            active = {
                route_id: helper
                for route_id, helper in self._helpers.items()
                if route_id not in self._failed_route_ids
            }
            if not active:
                return
            send, receive = anyio.create_memory_object_stream[str](len(active))
            async with send, receive, anyio.create_task_group() as task_group:
                for route_id, helper in active.items():
                    task_group.start_soon(self._wait_for_exit, route_id, helper, send.clone())
                route_id = await receive.receive()
                self._failed_route_ids.add(route_id)
                task_group.cancel_scope.cancel()
            if not self._closing:
                await refresh_callback()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._closing = True
        helpers = tuple(reversed(tuple(self._helpers.values())))
        try:
            results = await asyncio.gather(
                *(helper.close() for helper in helpers),
                return_exceptions=True,
            )
        finally:
            self._helpers.clear()
        errors = [result for result in results if isinstance(result, Exception)]
        if errors:
            raise ExceptionGroup("failed to close WARP helpers", errors)

    def _provisioned_configs(self) -> tuple[Path, ...]:
        if not self._warp_dir.exists():
            return ()
        self._warp_dir.chmod(0o700)
        configs = tuple(sorted(path for path in self._warp_dir.glob("warp-*.json") if path.is_file()))
        for path in configs:
            path.chmod(0o600)
        return configs

    def _current_routes(self) -> tuple[ProxyEndpoint, ...]:
        return tuple(
            self._routes[route_id]
            for route_id in sorted(self._routes)
            if route_id not in self._failed_route_ids
        )

    @staticmethod
    async def _wait_for_exit(
        route_id: str,
        helper: _HelperProcess,
        send: anyio.abc.ObjectSendStream[str],
    ) -> None:
        await helper.wait_exit()
        await send.send(route_id)
        await send.aclose()
