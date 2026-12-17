from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Protocol, cast

from jobili.proxy import ProxyEndpoint

from .protocol import RouteFetchSession


@dataclass(frozen=True, slots=True, repr=False)
class RouteSessionIdentity:
    route_id: str
    proxy_digest: str
    observed_exit_ip: str | None
    profile_digest: str

    @classmethod
    def from_route(cls, route: ProxyEndpoint, *, profile_digest: str) -> RouteSessionIdentity:
        return cls(
            route_id=route.id,
            proxy_digest=hashlib.sha256(route.url.encode("utf-8")).hexdigest(),
            observed_exit_ip=route.observed_exit_ip,
            profile_digest=profile_digest,
        )

    def __repr__(self) -> str:
        return f"RouteSessionIdentity(route_id={self.route_id!r})"


class ManagedRouteSession(RouteFetchSession, Protocol):
    async def close(self) -> None:
        raise NotImplementedError


SessionFactory = Callable[[ProxyEndpoint], Awaitable[ManagedRouteSession]]
IdentityFactory = Callable[[ProxyEndpoint], RouteSessionIdentity]


@dataclass(slots=True)
class _RegistryEntry:
    identity: RouteSessionIdentity
    session: Any
    in_use: int = 0
    retiring: bool = False
    last_used: int = 0


class RouteSessionRegistry[SessionT: ManagedRouteSession]:
    """Bounded route-affine lifecycle manager for per-exit sessions.

    One session per route identity (route id, proxy URL digest, observed exit IP, profile). A route
    whose identity changes (a rotated exit behind the same route id) gets a fresh session and the
    old one is retired once idle, so cookies, connections and TLS state never cross exits. Used by
    both the BrowserOxide warm sessions and the HTTP-first ``curl_cffi`` route sessions.
    """

    def __init__(
        self,
        *,
        limit: int,
        create_session: Callable[[ProxyEndpoint], Awaitable[SessionT]],
        identity_for: IdentityFactory,
        name: str = "route session",
    ) -> None:
        if limit < 1:
            raise ValueError("route session limit must be positive")
        self._name = name
        self._limit = limit
        self._create_session = create_session
        self._identity_for = identity_for
        self._condition = asyncio.Condition()
        self._entries: dict[RouteSessionIdentity, _RegistryEntry] = {}
        self._pending: dict[RouteSessionIdentity, asyncio.Task[None]] = {}
        self._stale_identities: set[RouteSessionIdentity] = set()
        self._clock = 0
        self._closed = False
        self._created = 0
        self._reused = 0
        self._evicted = 0
        self._retired = 0
        self._closed_count = 0

    @asynccontextmanager
    async def acquire(self, route: ProxyEndpoint) -> AsyncIterator[SessionT]:
        identity = self._identity_for(route)
        entry = await self._acquire_entry(route, identity)
        try:
            yield cast(SessionT, entry.session)
        finally:
            await self._release_entry(entry)

    async def _acquire_entry(
        self,
        route: ProxyEndpoint,
        identity: RouteSessionIdentity,
    ) -> _RegistryEntry:
        while True:
            close_before_create: ManagedRouteSession | None = None
            close_replaced: list[ManagedRouteSession] = []
            pending: asyncio.Task[None] | None = None
            async with self._condition:
                if self._closed:
                    raise RuntimeError(f"{self._name} registry is closed")

                close_replaced = self._mark_replaced_route_identities_locked(identity)
                if close_replaced:
                    self._condition.notify_all()
                entry = self._entries.get(identity)
                if entry is not None and not entry.retiring:
                    if entry.in_use == 0:
                        entry.in_use = 1
                        entry.last_used = self._tick_locked()
                        self._reused += 1
                        return entry
                    await self._condition.wait()
                    continue

                pending = self._pending.get(identity)
                if pending is None:
                    if len(self._entries) + len(self._pending) >= self._limit:
                        evictable = [entry for entry in self._entries.values() if entry.in_use == 0]
                        if not evictable:
                            await self._condition.wait()
                            continue
                        victim = min(evictable, key=lambda candidate: candidate.last_used)
                        self._entries.pop(victim.identity, None)
                        victim.retiring = True
                        self._evicted += 1
                        close_before_create = victim.session
                        self._condition.notify_all()
                    else:
                        pending = asyncio.create_task(
                            self._create_entry(route, identity),
                            name=f"route-session-create:{route.id}",
                        )
                        self._pending[identity] = pending

            if close_replaced:
                await asyncio.gather(*(self._close_session(session) for session in close_replaced))
                continue
            if close_before_create is not None:
                await self._close_session(close_before_create)
                continue
            if pending is not None:
                await asyncio.shield(pending)
                continue

    async def _create_entry(
        self,
        route: ProxyEndpoint,
        identity: RouteSessionIdentity,
    ) -> None:
        session: ManagedRouteSession | None = None
        try:
            session = await self._create_session(route)
            close_immediately = False
            async with self._condition:
                self._pending.pop(identity, None)
                if self._closed or identity in self._stale_identities:
                    close_immediately = True
                    self._stale_identities.discard(identity)
                else:
                    self._entries[identity] = _RegistryEntry(
                        identity=identity,
                        session=session,
                        last_used=self._tick_locked(),
                    )
                    self._created += 1
                self._condition.notify_all()
            if close_immediately:
                await self._close_session(session)
        except BaseException:
            async with self._condition:
                self._pending.pop(identity, None)
                self._condition.notify_all()
            if session is not None and identity not in self._entries:
                await self._close_session(session)
            raise

    def _mark_replaced_route_identities_locked(self, current: RouteSessionIdentity) -> list[ManagedRouteSession]:
        close_now: list[ManagedRouteSession] = []
        for identity, entry in tuple(self._entries.items()):
            if identity.route_id != current.route_id or identity == current:
                continue
            entry.retiring = True
            if entry.in_use == 0:
                self._entries.pop(identity, None)
                self._retired += 1
                close_now.append(entry.session)
        for identity in self._pending:
            if identity.route_id == current.route_id and identity != current:
                self._stale_identities.add(identity)
        return close_now

    async def _release_entry(self, entry: _RegistryEntry) -> None:
        # Booked before the first await: this runs in the ``finally`` of a route-session user
        # that is often being cancelled by a deadline, and a second cancellation while waiting
        # for the condition lock used to leave ``in_use`` set, so every later acquire of that
        # route waited forever. The event loop is single-threaded, so no locked section can
        # observe a half-applied update.
        close_after_drain: ManagedRouteSession | None = None
        current = self._entries.get(entry.identity)
        if current is not None:
            current.in_use = max(current.in_use - 1, 0)
            current.last_used = self._tick_locked()
            if current.in_use == 0 and current.retiring:
                self._entries.pop(current.identity, None)
                close_after_drain = current.session
                self._retired += 1
        try:
            async with self._condition:
                self._condition.notify_all()
        finally:
            if close_after_drain is not None:
                await self._close_session(close_after_drain)

    async def retire_route(self, route_id: str) -> None:
        close_now: list[ManagedRouteSession] = []
        async with self._condition:
            for identity in self._pending:
                if identity.route_id == route_id:
                    self._stale_identities.add(identity)
            for identity, entry in tuple(self._entries.items()):
                if identity.route_id != route_id:
                    continue
                entry.retiring = True
                if entry.in_use == 0:
                    self._entries.pop(identity, None)
                    close_now.append(entry.session)
                    self._retired += 1
            self._condition.notify_all()
        if close_now:
            await asyncio.gather(*(self._close_session(session) for session in close_now))

    async def close(self) -> None:
        async with self._condition:
            if self._closed and not self._entries and not self._pending:
                return
            self._closed = True
            self._stale_identities.update(self._pending)
            pending = tuple(self._pending.values())
            self._condition.notify_all()

        if pending:
            await asyncio.gather(*(asyncio.shield(task) for task in pending), return_exceptions=True)

        async with self._condition:
            while any(entry.in_use for entry in self._entries.values()):
                await self._condition.wait()
            sessions = [entry.session for entry in self._entries.values()]
            self._entries.clear()
            self._condition.notify_all()

        if sessions:
            await asyncio.gather(*(self._close_session(session) for session in sessions))

    async def _close_session(self, session: ManagedRouteSession) -> None:
        await session.close()
        self._closed_count += 1

    def metrics(self) -> dict[str, int]:
        return {
            "warm_sessions": len(self._entries),
            "warm_sessions_in_use": sum(entry.in_use for entry in self._entries.values()),
            "warm_sessions_pending": len(self._pending),
            "warm_sessions_created": self._created,
            "warm_sessions_reused": self._reused,
            "warm_sessions_evicted": self._evicted,
            "warm_sessions_retired": self._retired,
            "warm_sessions_closed": self._closed_count,
            "warm_route_limit": self._limit,
        }

    def _tick_locked(self) -> int:
        self._clock += 1
        return self._clock
