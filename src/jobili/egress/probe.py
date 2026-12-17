from __future__ import annotations

import asyncio
import ipaddress
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import replace
from typing import Protocol

import stamina
from curl_cffi.requests import AsyncSession

from jobili.browser.protocol import BrowserClient
from jobili.proxy import ProxyEndpoint

from .errors import EgressQualificationError


class RouteQualifier(Protocol):
    async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint: ...


class CompositeRouteQualifier:
    def __init__(self, *qualifiers: RouteQualifier) -> None:
        self._qualifiers = qualifiers

    async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
        qualified = route
        for qualifier in self._qualifiers:
            qualified = await qualifier.qualify(qualified)
        return qualified


class BrowserExitProbe:
    def __init__(
        self,
        browser: BrowserClient,
        *,
        url: str,
        attempt_budget_seconds: float = 8.0,
    ) -> None:
        self._browser = browser
        self._url = url
        self._attempt_budget_seconds = attempt_budget_seconds

    async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
        if not route.supports_browser:
            return route
        try:
            response = await self._browser.navigate_response(
                self._url,
                route=route,
                max_iterations=1,
                attempt_budget_seconds=self._attempt_budget_seconds,
            )
            if response.is_challenge:
                raise EgressQualificationError(route.id)
        except Exception as exc:
            raise EgressQualificationError(route.id) from exc
        return route


class ExitProbe:
    def __init__(
        self,
        *,
        url: str,
        timeout_seconds: float,
        concurrency: int,
        session: AsyncSession | None = None,
    ) -> None:
        self._url = url
        self._timeout_seconds = timeout_seconds
        self._semaphore = asyncio.Semaphore(max(concurrency, 1))
        self._session = session or AsyncSession(trust_env=False)
        self._owns_session = session is None
        self._closed = False

    async def qualify(self, route: ProxyEndpoint) -> ProxyEndpoint:
        try:
            async with self._semaphore:
                response = await self._session.get(
                    self._url,
                    proxy=route.url,
                    timeout=self._timeout_seconds,
                    verify=True,
                )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or "ip" not in payload:
                raise ValueError("probe response does not contain an ip field")
            observed = ipaddress.ip_address(str(payload["ip"]))
        except Exception as exc:
            raise EgressQualificationError(route.id) from exc
        return replace(route, observed_exit_ip=str(observed))

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._owns_session:
            await self._session.close()


async def qualify_routes(
    routes: Iterable[ProxyEndpoint],
    probe: RouteQualifier,
    *,
    target_routes: int | None = None,
    concurrency: int | None = None,
    deduplicate_exit_ips: bool = True,
    attempts: int = 1,
    on_qualified: Callable[[ProxyEndpoint], Awaitable[None]] | None = None,
) -> tuple[ProxyEndpoint, ...]:
    async def _qualify(route: ProxyEndpoint) -> ProxyEndpoint | None:
        try:
            async for attempt in stamina.retry_context(
                on=EgressQualificationError,
                attempts=max(attempts, 1),
                timeout=None,
                wait_initial=0.1,
                wait_max=0.25,
                wait_jitter=0.0,
            ):
                with attempt:
                    return await probe.qualify(route)
        except EgressQualificationError:
            return None
        except Exception:
            return None
        return None

    route_list = tuple(routes)
    if target_routes is None:
        results = await asyncio.gather(*(_qualify(route) for route in route_list))
        if on_qualified is not None:
            for route in results:
                if route is not None:
                    await on_qualified(route)
        return tuple(route for route in results if route is not None)

    if target_routes <= 0:
        return ()
    window_size = max(concurrency or 1, 1)
    qualified: list[ProxyEndpoint] = []
    cursor = 0
    pending: set[asyncio.Task[ProxyEndpoint | None]] = set()

    def fill_window() -> None:
        nonlocal cursor
        while len(pending) < window_size and cursor < len(route_list):
            pending.add(asyncio.create_task(_qualify(route_list[cursor])))
            cursor += 1

    try:
        fill_window()
        while pending:
            done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            pending.difference_update(done)
            target_reached = False
            for task in done:
                result = task.result()
                if result is not None:
                    qualified.append(result)
                    if on_qualified is not None:
                        await on_qualified(result)
                    if (
                        len(
                            deduplicate_qualified_routes(
                                qualified,
                                deduplicate_exit_ips=deduplicate_exit_ips,
                            )
                        )
                        >= target_routes
                    ):
                        target_reached = True
                        break
            if target_reached:
                break
            fill_window()
    finally:
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    return deduplicate_qualified_routes(
        qualified,
        deduplicate_exit_ips=deduplicate_exit_ips,
    )[:target_routes]


def deduplicate_qualified_routes(
    routes: Iterable[ProxyEndpoint],
    *,
    deduplicate_exit_ips: bool = True,
) -> tuple[ProxyEndpoint, ...]:
    if not deduplicate_exit_ips:
        by_id = {route.id: route for route in sorted(routes, key=lambda endpoint: endpoint.id)}
        return tuple(by_id[route_id] for route_id in sorted(by_id))

    winners: dict[tuple[str, str, bool, bool, str | None], ProxyEndpoint] = {}
    for route in sorted(routes, key=lambda endpoint: endpoint.id):
        key = (
            route.source,
            route.trust_class,
            route.supports_static,
            route.supports_browser,
            route.observed_exit_ip,
        )
        winners.setdefault(key, route)
    return tuple(sorted(winners.values(), key=lambda endpoint: endpoint.id))
