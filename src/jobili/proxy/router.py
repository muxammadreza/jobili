from __future__ import annotations

from .policy import RouteRequirement
from .pool import BoundRoute, ProxyPool


class EgressRouter:
    def __init__(self, pool: ProxyPool) -> None:
        self._pool = pool

    @property
    def pool(self) -> ProxyPool:
        return self._pool

    async def bind(
        self,
        requirement: RouteRequirement,
        operation_key: str | None,
        exclude_route_ids: frozenset[str] = frozenset(),
        exclude_exit_ips: frozenset[str] = frozenset(),
        wait_for_capacity: bool = True,
        wait_for_qualification: bool = False,
        exit_cost: int = 1,
    ) -> BoundRoute:
        return await self._pool.bind_capability_route(
            requirement=requirement,
            operation_key=operation_key,
            exclude_route_ids=exclude_route_ids,
            exclude_exit_ips=exclude_exit_ips,
            wait_for_capacity=wait_for_capacity,
            wait_for_qualification=wait_for_qualification,
            exit_cost=exit_cost,
        )
