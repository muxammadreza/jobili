from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from jobili.proxy import ProxyEndpoint


@runtime_checkable
class EgressSource(Protocol):
    source: str

    async def start(self) -> tuple[ProxyEndpoint, ...]: ...

    async def close(self) -> None: ...


@runtime_checkable
class RefreshableEgressSource(EgressSource, Protocol):
    refresh_interval_seconds: float

    async def refresh(self) -> tuple[ProxyEndpoint, ...]: ...


@runtime_checkable
class ReplaceableEgressSource(RefreshableEgressSource, Protocol):
    active_route_target: int
    serving_route_floor: int

    async def replace_routes(
        self,
        route_ids: tuple[str, ...],
    ) -> tuple[ProxyEndpoint, ...]: ...


@dataclass(frozen=True, slots=True)
class EgressSourceSnapshot:
    source: str
    configured_count: int
    active_count: int
    degraded: bool = False
    error: str | None = None
