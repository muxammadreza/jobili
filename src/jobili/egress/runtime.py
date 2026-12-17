from __future__ import annotations

import asyncio
import logging
import random
from collections import defaultdict
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from datetime import UTC, datetime
from typing import Any, Protocol, cast

import stamina

from jobili.config import Settings
from jobili.proxy import ProxyEndpoint, ProxyPool, RetiredRoute
from jobili.transport.http import HttpTransport

from .errors import EgressSourceError
from .manual import ManualProxySource
from .models import (
    EgressSource,
    EgressSourceSnapshot,
    RefreshableEgressSource,
    ReplaceableEgressSource,
)
from .nord import NordSocksEgressSource
from .nord_openvpn import NordOpenVpnEgressSource
from .probe import CompositeRouteQualifier, ExitProbe, RouteQualifier, deduplicate_qualified_routes, qualify_routes
from .public import PublicProxySource
from .tor import TorEgressSource
from .warp import WarpEgressSource

log = logging.getLogger(__name__)
_WATCH_RESTART_DELAY_SECONDS = 5.0
# Replacement waves for routes retired because a provider spent their exit (see
# ``_replace_retired_routes_locked``).
_EXIT_BUDGET_REPLACEMENT_WAVES = 4


class TaskSpawner(Protocol):
    def create_task(self, coro: Coroutine[Any, Any, None], *, name: str) -> object: ...


WatchCallback = Callable[[], Awaitable[None]]
WatchOperation = Callable[[WatchCallback], Awaitable[None]]
ReplaceRoutesOperation = Callable[[tuple[str, ...]], Awaitable[tuple[ProxyEndpoint, ...]]]
RouteRetirementObserver = Callable[[str], Awaitable[None]]


class EgressRuntime:
    def __init__(
        self,
        sources: Iterable[EgressSource],
        *,
        probe: RouteQualifier,
        browser_probe: RouteQualifier | None = None,
        strict_sources: bool,
        startup_qualification_target_routes: int | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self._sources = tuple(sources)
        self._source_by_name = {source.source: source for source in self._sources}
        if len(self._source_by_name) != len(self._sources):
            raise ValueError("egress source names must be unique")
        self._probe = probe
        self._browser_probe = browser_probe
        self._strict_sources = strict_sources
        self._startup_qualification_target_routes = (
            None if startup_qualification_target_routes is None else max(int(startup_qualification_target_routes), 1)
        )
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._pool: ProxyPool | None = None
        self._routes_updated_callback: Callable[[], None] | None = None
        self._route_retirement_observer: RouteRetirementObserver | None = None
        self._routes_by_source: dict[str, tuple[ProxyEndpoint, ...]] = {}
        self._snapshots: dict[str, EgressSourceSnapshot] = {}
        self._refresh_success_at: dict[str, str] = {}
        self._refresh_failure_at: dict[str, str] = {}
        self._route_retirement_count = 0
        self._route_replacement_count = 0
        self._route_replacement_deferred_count = 0
        self._route_replacement_failure_count = 0
        self._route_replacement_spent_exit_count = 0
        self._retirement_task_started = False
        self._refresh_tasks_started: set[str] = set()
        self._warm_tasks_started: set[str] = set()
        # One route-set mutation per source at a time: the refresh loop, the helper watcher and
        # retirement replacement all read the published set, ask the source for tunnels and
        # republish; interleaved, one writer's publish silently drops the other's routes while
        # their helpers keep running.
        self._source_mutation_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._pending_retirements: defaultdict[str, list[RetiredRoute]] = defaultdict(list)
        self._replacement_tasks: dict[str, asyncio.Task[None]] = {}
        self._capacity_task_spawner: TaskSpawner | None = None
        self._closed = False

    @classmethod
    def from_settings(
        cls,
        configured: Settings | None = None,
        *,
        browser_probe: RouteQualifier | None = None,
    ) -> EgressRuntime:
        if configured is None:
            from jobili.config import settings as configured_settings

            configured = configured_settings

        sources: list[EgressSource] = [ManualProxySource(configured.jobili_proxy_file)]
        if configured.jobili_nord_egress_enabled:
            access_token = configured.nord_access_token
            if access_token is None:
                raise ValueError("Nord egress requires an access token")
            nord_openvpn = NordOpenVpnEgressSource(
                access_token,
                binary=configured.jobili_nord_openvpn_binary,
                state_dir=configured.jobili_egress_state_dir,
                active_tunnels=configured.jobili_nord_openvpn_active_tunnels,
                initial_publish_tunnels=1,
                serving_min_tunnels=configured.jobili_nord_openvpn_serving_min_tunnels,
                candidate_limit=configured.jobili_nord_openvpn_candidate_limit,
                base_port=configured.jobili_nord_openvpn_base_port,
                protocol=configured.jobili_nord_openvpn_protocol,
                technology=configured.jobili_nord_vpn_technology,
                preferred_country_id=configured.jobili_nord_preferred_country_id,
                rotate_after_successes=(configured.jobili_nord_openvpn_rotate_after_successes),
                ready_timeout_seconds=configured.jobili_nord_openvpn_ready_timeout_seconds,
                refresh_interval_seconds=configured.jobili_nord_openvpn_refresh_seconds,
                server_failure_cooldown_seconds=(configured.jobili_nord_openvpn_server_failure_cooldown_seconds),
                profile_cache_seconds=configured.jobili_nord_openvpn_profile_cache_seconds,
                exit_budget_rotation_interval_seconds=(
                    configured.jobili_nord_openvpn_exit_budget_rotation_interval_seconds
                ),
            )
            sources.append(nord_openvpn)
            if configured.jobili_nord_socks_fallback_enabled:
                sources.append(
                    NordSocksEgressSource(
                        access_token,
                        max_routes=configured.jobili_nord_socks_max_routes,
                        catalog_limit=configured.jobili_nord_socks_catalog_limit,
                        qualification_concurrency=(configured.jobili_nord_socks_qualification_concurrency),
                        refresh_interval_seconds=configured.jobili_nord_socks_refresh_seconds,
                        source_max_concurrency=configured.jobili_nord_socks_source_concurrency,
                        # SOCKS sessions share the account's connection limit with the VPN
                        # tunnels, so the fallback stays idle while the tunnels serve.
                        standby=nord_openvpn.socks_standby,
                    )
                )
        if configured.jobili_tor_egress_enabled:
            sources.append(
                TorEgressSource(
                    binary=configured.jobili_tor_binary,
                    socks_port=configured.jobili_tor_socks_port,
                    route_count=configured.jobili_tor_egress_routes,
                    state_dir=configured.jobili_egress_state_dir,
                    serving_min_routes=configured.jobili_tor_serving_min_routes,
                    refresh_interval_seconds=configured.jobili_tor_refresh_seconds,
                )
            )
        if configured.jobili_warp_egress_enabled:
            sources.append(
                WarpEgressSource(
                    binary=configured.jobili_warp_binary,
                    route_count=configured.jobili_warp_egress_routes,
                    base_port=configured.jobili_warp_egress_base_port,
                    state_dir=configured.jobili_egress_state_dir,
                )
            )
        if configured.jobili_public_proxy_enabled:
            sources.append(
                PublicProxySource(
                    feed_url=configured.jobili_public_proxy_feed_url,
                    feed_format=configured.jobili_public_proxy_feed_format,
                    state_dir=configured.jobili_egress_state_dir,
                    refresh_interval_seconds=configured.jobili_public_proxy_refresh_seconds,
                    refresh_jitter_seconds=configured.jobili_public_proxy_refresh_jitter_seconds,
                    max_candidates_per_refresh=configured.jobili_public_proxy_max_candidates_per_refresh,
                    target_routes=configured.jobili_public_proxy_target_routes,
                    serving_min_routes=configured.jobili_public_proxy_serving_min_routes,
                    probe_concurrency=configured.jobili_public_proxy_probe_concurrency,
                    cache_max_age_seconds=configured.jobili_public_proxy_cache_max_age_seconds,
                    failure_cooldown_seconds=configured.jobili_public_proxy_failure_cooldown_seconds,
                )
            )
        return cls(
            sources,
            probe=ExitProbe(
                url=configured.jobili_egress_probe_url,
                timeout_seconds=configured.jobili_egress_probe_timeout_seconds,
                concurrency=configured.jobili_egress_probe_concurrency,
            ),
            browser_probe=browser_probe,
            strict_sources=configured.jobili_egress_strict_sources,
            startup_qualification_target_routes=(configured.jobili_egress_startup_ready_exit_count),
        )

    @property
    def snapshots(self) -> dict[str, EgressSourceSnapshot]:
        return dict(self._snapshots)

    @property
    def pool_source_max_concurrency(self) -> dict[str, int]:
        return {
            source.source: int(limit)
            for source in self._sources
            if (limit := getattr(source, "pool_max_concurrency", None)) is not None
        }

    @property
    def pool_source_healthy_retirement_floor(self) -> dict[str, int]:
        return {
            source.source: int(floor)
            for source in self._sources
            if (floor := getattr(source, "pool_healthy_retirement_floor", None)) is not None
        }

    @property
    def pool_source_exit_budget_rotation_interval(self) -> dict[str, float]:
        return {
            source.source: float(interval)
            for source in self._sources
            if (interval := getattr(source, "pool_exit_budget_rotation_interval_seconds", None)) is not None
        }

    def metrics(self) -> dict[str, object]:
        routes = tuple(route for snapshot in self._routes_by_source.values() for route in snapshot)
        observed_exits = {route.observed_exit_ip for route in routes if route.observed_exit_ip is not None}
        pool_metrics = self._pool.metrics() if self._pool is not None else {}
        return {
            "source_count": len(self._sources),
            "active_source_count": sum(1 for snapshot in self._snapshots.values() if snapshot.active_count > 0),
            "degraded_source_count": sum(1 for snapshot in self._snapshots.values() if snapshot.degraded),
            "active_route_count": len(routes),
            "routes_by_source": {
                source.source: len(self._routes_by_source.get(source.source, ())) for source in self._sources
            },
            "source_errors": {
                source: snapshot.error
                for source, snapshot in self._snapshots.items()
                if snapshot.error is not None
            },
            "unique_observed_exit_count": len(observed_exits),
            "refresh_success_at": dict(self._refresh_success_at),
            "refresh_failure_at": dict(self._refresh_failure_at),
            "route_transport_failure_events_total": pool_metrics.get(
                "route_transport_failure_events_total", 0
            ),
            "route_capability_failure_events_total": pool_metrics.get(
                "route_capability_failure_events_total", 0
            ),
            "route_reputation_failure_events_total": pool_metrics.get(
                "route_reputation_failure_events_total", 0
            ),
            "route_consecutive_failure_streak_sum": pool_metrics.get(
                "route_consecutive_failure_streak_sum", 0
            ),
            "route_reputation_failure_streak_sum": pool_metrics.get(
                "route_reputation_failure_streak_sum", 0
            ),
            "cooldown_count": pool_metrics.get("cooldown_count", 0),
            "route_retirement_count": self._route_retirement_count,
            "route_replacement_count": self._route_replacement_count,
            "route_replacement_deferred_count": self._route_replacement_deferred_count,
            "route_replacement_failure_count": self._route_replacement_failure_count,
            "route_replacement_spent_exit_count": self._route_replacement_spent_exit_count,
            "qualified_routes_by_capability": pool_metrics.get(
                "qualified_routes_by_capability", {}
            ),
            "qualified_exits_by_capability": pool_metrics.get(
                "qualified_exits_by_capability", {}
            ),
            "qualification_success_total": pool_metrics.get(
                "qualification_success_total", 0
            ),
            "qualification_failure_total": pool_metrics.get(
                "qualification_failure_total", 0
            ),
            "qualification_expired_count": pool_metrics.get(
                "qualification_expired_count", 0
            ),
            "capability_reputation_cooldown_count": pool_metrics.get(
                "capability_reputation_cooldown_count", 0
            ),
            "selected_source_counts_by_capability": pool_metrics.get(
                "selected_source_counts_by_capability", {}
            ),
            "generic_public_first_hit_count": pool_metrics.get(
                "generic_public_first_hit_count", 0
            ),
            "generic_public_first_fallback_count": pool_metrics.get(
                "generic_public_first_fallback_count", 0
            ),
            "direct_route_count": 0,
        }

    async def _publish_pool_routes(
        self, source_name: str, routes: tuple[ProxyEndpoint, ...]
    ) -> None:
        pool = self._pool
        if pool is None:
            return
        await pool.reconcile_source(source_name, routes)

    async def start(self) -> tuple[ProxyEndpoint, ...]:
        async def start_source(
            source: EgressSource,
        ) -> tuple[tuple[ProxyEndpoint, ...], tuple[ProxyEndpoint, ...], Exception | None]:
            try:
                candidates = await source.start()
                qualified: tuple[ProxyEndpoint, ...] = ()
                snapshot_attempts = max(int(getattr(source, "qualification_snapshot_attempts", 1)), 1)
                snapshot_wait = max(
                    float(getattr(source, "qualification_snapshot_wait_seconds", 0.0)),
                    0.0,
                )
                async for attempt in stamina.retry_context(
                    on=EgressSourceError,
                    attempts=snapshot_attempts,
                    timeout=None,
                    wait_initial=snapshot_wait,
                    wait_max=snapshot_wait,
                    wait_jitter=0.0,
                ):
                    with attempt:
                        qualified = await self._qualify_source_snapshot(source, candidates)
                        if candidates and not qualified and not isinstance(source, ReplaceableEgressSource):
                            raise EgressSourceError(source.source, "no routes qualified")
                self._routes_by_source[source.source] = qualified
                startup_degraded = bool(candidates and not qualified)
                self._snapshots[source.source] = EgressSourceSnapshot(
                    source=source.source,
                    configured_count=len(candidates),
                    active_count=len(qualified),
                    degraded=startup_degraded,
                    error=("no routes qualified" if startup_degraded else None),
                )
                if self._pool is not None:
                    await self._publish_pool_routes(source.source, qualified)
                if self._routes_updated_callback is not None:
                    self._routes_updated_callback()
                if self._capacity_task_spawner is not None:
                    self._start_source_capacity_warm(source, self._capacity_task_spawner)
                return candidates, qualified, None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                return (), (), exc

        try:
            priorities = sorted({int(getattr(source, "startup_priority", 0)) for source in self._sources})
            for priority in priorities:
                group = tuple(
                    source for source in self._sources if int(getattr(source, "startup_priority", 0)) == priority
                )
                group_results = await asyncio.gather(*(start_source(source) for source in group))
                first_strict_failure: tuple[str, Exception] | None = None
                for source, result in zip(group, group_results, strict=True):
                    _, _, error = result
                    if error is not None:
                        self._routes_by_source.setdefault(source.source, ())
                        self._snapshots[source.source] = EgressSourceSnapshot(
                            source=source.source,
                            configured_count=0,
                            active_count=len(self._routes_by_source[source.source]),
                            degraded=True,
                            error=self._safe_error(error),
                        )
                        if self._strict_sources and first_strict_failure is None:
                            first_strict_failure = (source.source, error)
                        if self._pool is not None:
                            await self._publish_pool_routes(
                                source.source, self._routes_by_source[source.source]
                            )

                if self._routes_updated_callback is not None:
                    self._routes_updated_callback()

                if first_strict_failure is not None:
                    source_name, error = first_strict_failure
                    raise self._as_source_error(source_name, error) from error

            return tuple(route for source in self._sources for route in self._routes_by_source.get(source.source, ()))
        except BaseException:
            await self.close()
            raise

    async def start_remote_sources(self, http_transport: HttpTransport) -> tuple[ProxyEndpoint, ...]:
        for source in self._sources:
            binder = getattr(source, "bind_http_transport", None)
            if callable(binder):
                binder(http_transport)

        remote_sources = tuple(
            source for source in self._sources if callable(getattr(source, "start_remote", None))
        )

        async def start_remote_source(source: EgressSource) -> Exception | None:
            start_remote = getattr(source, "start_remote", None)
            if not callable(start_remote):
                return None
            try:
                candidates = await start_remote()
                qualified = await self._qualify_source_snapshot(
                    source, candidates, startup=False
                )
                if candidates and not qualified:
                    raise EgressSourceError(source.source, "no routes qualified")
                self._routes_by_source[source.source] = qualified
                self._snapshots[source.source] = EgressSourceSnapshot(
                    source=source.source,
                    configured_count=len(candidates),
                    active_count=len(qualified),
                )
                await self._publish_pool_routes(source.source, qualified)
                if self._routes_updated_callback is not None:
                    self._routes_updated_callback()
                return None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                current = self._routes_by_source.get(source.source, ())
                self._snapshots[source.source] = EgressSourceSnapshot(
                    source=source.source,
                    configured_count=len(current),
                    active_count=len(current),
                    degraded=True,
                    error=self._safe_error(exc),
                )
                return exc

        results = await asyncio.gather(*(start_remote_source(source) for source in remote_sources))
        if self._strict_sources:
            for source, error in zip(remote_sources, results, strict=True):
                if error is not None:
                    raise self._as_source_error(source.source, error) from error
        return tuple(
            route
            for source in self._sources
            for route in self._routes_by_source.get(source.source, ())
        )

    def attach_pool(self, pool: ProxyPool) -> None:
        if self._pool is not None and self._pool is not pool:
            raise RuntimeError("egress runtime is already attached to a proxy pool")
        self._pool = pool

    def bind_routes_updated(self, callback: Callable[[], None]) -> None:
        self._routes_updated_callback = callback

    def bind_route_retirement_observer(
        self, callback: RouteRetirementObserver
    ) -> None:
        self._route_retirement_observer = callback

    async def refresh_source(self, source_name: str) -> bool:
        async with self._source_mutation_locks[source_name]:
            return await self._refresh_source_locked(source_name)

    async def _refresh_source_locked(self, source_name: str) -> bool:
        source = self._source_by_name[source_name]
        refresh = getattr(source, "refresh", None)
        if not callable(refresh):
            raise TypeError(f"egress source {source_name} is not refreshable")
        refresh_operation = cast(Callable[[], Awaitable[tuple[ProxyEndpoint, ...]]], refresh)
        previous = self._routes_by_source.get(source_name, ())
        try:
            candidates = await refresh_operation()
            if isinstance(source, ReplaceableEgressSource):
                candidate_ids = {route.id for route in candidates}
                existing = tuple(route for route in previous if route.id in candidate_ids)
                existing_ids = {route.id for route in existing}
                pending = tuple(route for route in candidates if route.id not in existing_ids)
                progress_callback: Callable[[tuple[ProxyEndpoint, ...]], Awaitable[None]] | None = None
                if bool(getattr(source, "publish_qualification_progress", False)):

                    async def publish_progress(routes: tuple[ProxyEndpoint, ...]) -> None:
                        if self._pool is not None:
                            await self._publish_pool_routes(source_name, routes)
                        self._routes_by_source[source_name] = routes
                        self._snapshots[source_name] = EgressSourceSnapshot(
                            source=source_name,
                            configured_count=len(candidates),
                            active_count=len(routes),
                        )
                        if self._routes_updated_callback is not None:
                            self._routes_updated_callback()

                    progress_callback = publish_progress
                qualified = await self._qualify_rotating_candidates(
                    source,
                    pending,
                    existing=existing,
                    replace_operation=source.replace_routes,
                    target_routes=int(getattr(source, "active_route_target", len(candidates))),
                    max_replacement_waves=2,
                    progress_callback=progress_callback,
                )
            else:
                on_qualified: Callable[[ProxyEndpoint], Awaitable[None]] | None = None
                if bool(getattr(source, "publish_qualification_progress", False)):
                    published = previous
                    publish_batch_size = max(
                        int(getattr(source, "qualification_publish_batch_size", 1)),
                        1,
                    )
                    last_published_count = len(published)

                    async def publish_qualified(route: ProxyEndpoint) -> None:
                        nonlocal published, last_published_count
                        updated = deduplicate_qualified_routes(
                            (*published, route),
                            deduplicate_exit_ips=bool(getattr(source, "deduplicate_exit_ips", True)),
                        )
                        if len(updated) - last_published_count < publish_batch_size:
                            published = updated
                            return
                        published = updated
                        last_published_count = len(updated)
                        if self._pool is not None:
                            await self._publish_pool_routes(source_name, updated)
                        self._routes_by_source[source_name] = updated
                        self._snapshots[source_name] = EgressSourceSnapshot(
                            source=source_name,
                            configured_count=len(candidates),
                            active_count=len(updated),
                        )
                        if self._routes_updated_callback is not None:
                            self._routes_updated_callback()

                    on_qualified = publish_qualified
                qualified = await self._qualify_snapshot(
                    source,
                    candidates,
                    on_qualified=on_qualified,
                )
            if candidates and not qualified:
                raise EgressSourceError(source_name, "no routes qualified")
            if self._pool is not None:
                await self._publish_pool_routes(source_name, qualified)
            self._routes_by_source[source_name] = qualified
            self._snapshots[source_name] = EgressSourceSnapshot(
                source=source_name,
                configured_count=len(candidates),
                active_count=len(qualified),
            )
            self._refresh_success_at[source_name] = datetime.now(UTC).isoformat()
            if self._routes_updated_callback is not None:
                self._routes_updated_callback()
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            current = self._routes_by_source.get(source_name, previous)
            old_snapshot = self._snapshots.get(source_name)
            self._snapshots[source_name] = EgressSourceSnapshot(
                source=source_name,
                configured_count=old_snapshot.configured_count if old_snapshot else len(previous),
                active_count=len(current),
                degraded=True,
                error=self._safe_error(exc),
            )
            self._refresh_failure_at[source_name] = datetime.now(UTC).isoformat()
            return False

    async def start_retirement_task(self, task_spawner: TaskSpawner) -> None:
        if self._retirement_task_started:
            return
        if self._pool is None or not any(isinstance(source, ReplaceableEgressSource) for source in self._sources):
            return
        task_spawner.create_task(
            self._run_retirement_loop(),
            name="egress-route-retirement",
        )
        self._retirement_task_started = True

    async def start_capacity_tasks(self, task_spawner: TaskSpawner) -> None:
        self._capacity_task_spawner = task_spawner
        await self.start_retirement_task(task_spawner)
        for source in self._sources:
            if not bool(getattr(source, "refresh_during_start", False)):
                continue
            self._start_refresh_task(source, task_spawner)

    def _start_source_capacity_warm(
        self,
        source: EgressSource,
        task_spawner: TaskSpawner,
    ) -> None:
        if not isinstance(source, RefreshableEgressSource):
            return
        current = len(self._routes_by_source.get(source.source, ()))
        configured_target = getattr(
            source,
            "active_route_target",
            getattr(source, "qualification_target_routes", current),
        )
        try:
            target = max(int(configured_target), 0)
        except (TypeError, ValueError):
            return
        if current >= target:
            return
        if bool(getattr(source, "refresh_during_start", False)):
            return
        watch = getattr(source, "watch", None)
        if not callable(watch):
            self._start_refresh_task(source, task_spawner)
            return
        if source.source in self._warm_tasks_started:
            return
        task_spawner.create_task(
            self._warm_source_once(source),
            name=f"egress-warm-{source.source}",
        )
        self._warm_tasks_started.add(source.source)

    async def _warm_source_once(self, source: RefreshableEgressSource) -> None:
        try:
            await self.refresh_source(source.source)
        finally:
            self._warm_tasks_started.discard(source.source)

    def _start_refresh_task(self, source: EgressSource, task_spawner: TaskSpawner) -> None:
        if source.source in self._refresh_tasks_started:
            return
        if not isinstance(source, RefreshableEgressSource):
            return
        task_name = f"egress-refresh-{source.source}"
        task_spawner.create_task(
            self._run_refresh_loop(source),
            name=task_name,
        )
        self._refresh_tasks_started.add(source.source)

    async def start_refresh_tasks(self, task_spawner: TaskSpawner) -> None:
        await self.start_retirement_task(task_spawner)
        for source in self._sources:
            watch = getattr(source, "watch", None)
            if callable(watch):
                task_name = f"egress-watch-{source.source}"
                task_spawner.create_task(
                    self._run_watcher(
                        source.source,
                        cast(WatchOperation, watch),
                    ),
                    name=task_name,
                )
                continue
            self._start_refresh_task(source, task_spawner)

    async def _run_retirement_loop(self) -> None:
        pool = self._pool
        if pool is None:
            return
        try:
            await self._retirement_loop(pool)
        finally:
            await self._cancel_replacement_tasks()

    async def _cancel_replacement_tasks(self) -> None:
        tasks = [task for task in self._replacement_tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._replacement_tasks.clear()

    async def _retirement_loop(self, pool: ProxyPool) -> None:
        while True:
            first = await pool.next_retired_route()
            # Let sibling completions in the same event-loop turn join one source batch.
            await asyncio.sleep(0)
            batch = (first, *pool.drain_retired_routes())
            self._route_retirement_count += len(batch)
            observer = self._route_retirement_observer
            if observer is not None:
                observer_results = await asyncio.gather(
                    *(observer(retired.route_id) for retired in batch),
                    return_exceptions=True,
                )
                for retired, result in zip(batch, observer_results, strict=True):
                    if isinstance(result, BaseException):
                        log.warning(
                            "egress route retirement observer failed",
                            extra={
                                "route_id": retired.route_id,
                                "source": retired.source,
                                "error_type": type(result).__name__,
                            },
                        )
            for retired in batch:
                self._pending_retirements[retired.source].append(retired)
            # One replacement task per source: a slow source (a public pool qualifying dead
            # proxies for minutes) must not hold back the retirements of the others, which kept
            # every spent Tor and Nord exit in the pool while a public replacement ran.
            for source_name in list(self._pending_retirements):
                running = self._replacement_tasks.get(source_name)
                if running is None or running.done():
                    task = asyncio.create_task(
                        self._drain_source_retirements(source_name),
                        name=f"egress-route-replacement-{source_name}",
                    )
                    self._replacement_tasks[source_name] = task

    async def _drain_source_retirements(self, source_name: str) -> None:
        while self._pending_retirements.get(source_name):
            retired_routes = tuple(self._pending_retirements.pop(source_name))
            try:
                await self._replace_retired_routes(retired_routes)
            except asyncio.CancelledError:
                raise
            except Exception as result:
                self._route_replacement_failure_count += len(retired_routes)
                previous = self._routes_by_source.get(source_name, ())
                old_snapshot = self._snapshots.get(source_name)
                self._snapshots[source_name] = EgressSourceSnapshot(
                    source=source_name,
                    configured_count=(old_snapshot.configured_count if old_snapshot is not None else len(previous)),
                    active_count=len(previous),
                    degraded=True,
                    error=self._safe_error(result),
                )
                log.warning(
                    "egress route replacement failed",
                    extra={
                        "source": source_name,
                        "route_ids": [retired.route_id for retired in retired_routes],
                        "retirement_reasons": [retired.reason for retired in retired_routes],
                    },
                    exc_info=True,
                )
                continue
            log.info(
                "egress_routes_replaced",
                extra={
                    "source": source_name,
                    "retired": len(retired_routes),
                    "retirement_reasons": sorted({retired.reason for retired in retired_routes}),
                    "active_routes": len(self._routes_by_source.get(source_name, ())),
                    "spent_exit_rejections_total": self._route_replacement_spent_exit_count,
                },
            )

    async def _replace_retired_route(self, retired: RetiredRoute) -> None:
        await self._replace_retired_routes((retired,))

    async def _replace_retired_routes(self, retired_routes: tuple[RetiredRoute, ...]) -> None:
        if not retired_routes:
            return
        async with self._source_mutation_locks[retired_routes[0].source]:
            await self._replace_retired_routes_locked(retired_routes)

    async def _replace_retired_routes_locked(self, retired_routes: tuple[RetiredRoute, ...]) -> None:
        if not retired_routes:
            return
        source_name = retired_routes[0].source
        if any(retired.source != source_name for retired in retired_routes):
            raise ValueError("retired route batch must belong to one source")
        source = self._source_by_name.get(source_name)
        if not isinstance(source, ReplaceableEgressSource):
            return
        replace_operation = source.replace_routes
        retired_ids = {retired.route_id for retired in retired_routes}
        existing = tuple(route for route in self._routes_by_source.get(source_name, ()) if route.id not in retired_ids)
        candidates = await replace_operation(tuple(sorted(retired_ids)))
        # A route retired because a provider spent its exit is only worth replacing with an exit
        # that provider has not spent; rotating sources (Tor in particular) often land on a
        # recently used exit, so such a batch gets more waves to find fresh ones.
        budget_retirement = any(retired.reason == "exit_budget" for retired in retired_routes)
        qualified = await self._qualify_rotating_candidates(
            source,
            candidates,
            existing=existing,
            replace_operation=replace_operation,
            max_replacement_waves=_EXIT_BUDGET_REPLACEMENT_WAVES if budget_retirement else 1,
            require_provider_budget=budget_retirement,
        )
        target = max(int(getattr(source, "active_route_target", len(qualified))), 0)
        serving_floor = max(
            min(int(getattr(source, "serving_route_floor", target)), target),
            0,
        )
        if len(qualified) < serving_floor:
            raise EgressSourceError(
                source_name,
                f"rotating source replacement produced {len(qualified)}/{serving_floor} serving routes",
            )
        pool = self._pool
        if pool is not None:
            await self._publish_pool_routes(source_name, qualified)
        self._routes_by_source[source_name] = qualified
        published_ids = {route.id for route in qualified}
        existing_ids = {route.id for route in existing}
        replacement_count = len(published_ids - existing_ids)
        completed_replacements = min(len(retired_routes), replacement_count)
        self._route_replacement_count += completed_replacements
        deferred_replacements = len(retired_routes) - completed_replacements
        self._route_replacement_deferred_count += deferred_replacements
        old_snapshot = self._snapshots.get(source_name)
        degraded = bool(target and len(qualified) < target)
        self._snapshots[source_name] = EgressSourceSnapshot(
            source=source_name,
            configured_count=(old_snapshot.configured_count if old_snapshot is not None else len(qualified)),
            active_count=len(qualified),
            degraded=degraded,
            error=("capacity recovering" if degraded else None),
        )
        if self._routes_updated_callback is not None:
            self._routes_updated_callback()

    async def _run_watcher(
        self,
        source_name: str,
        watch: WatchOperation,
    ) -> None:
        async def refresh_callback() -> None:
            await self.refresh_source(source_name)

        # A source's ``watch`` returns after handling one helper exit; keep watching later helper
        # generations for the lifetime of the runtime instead of going blind after the first crash.
        while not self._closed:
            try:
                await watch(refresh_callback)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning(
                    "egress background task failed",
                    extra={"task_name": f"egress-watch-{source_name}"},
                    exc_info=True,
                )
            await asyncio.sleep(_WATCH_RESTART_DELAY_SECONDS)

    async def _run_refresh_loop(self, source: RefreshableEgressSource) -> None:
        try:
            await self._refresh_loop(source)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning(
                "egress background task failed",
                extra={"task_name": f"egress-refresh-{source.source}"},
                exc_info=True,
            )

    async def _refresh_loop(self, source: RefreshableEgressSource) -> None:
        immediate = bool(getattr(source, "refresh_immediately", False))
        while True:
            if immediate:
                immediate = False
            else:
                jitter = max(float(getattr(source, "refresh_jitter_seconds", 0.0)), 0.0)
                delay = source.refresh_interval_seconds
                if jitter:
                    delay = max(delay + self._rng.uniform(-jitter, jitter), 0.0)
                await self._sleep(delay)
            await self.refresh_source(source.source)

    async def _qualify_source_snapshot(
        self,
        source: EgressSource,
        candidates: tuple[ProxyEndpoint, ...],
        *,
        startup: bool = True,
    ) -> tuple[ProxyEndpoint, ...]:
        target_routes = getattr(source, "qualification_target_routes", None)
        startup_target = self._startup_qualification_target_routes
        if isinstance(source, RefreshableEgressSource):
            if startup and startup_target is not None:
                target_routes = (
                    startup_target
                    if target_routes is None
                    else min(int(target_routes), startup_target)
                )
            elif not startup:
                steady_state_target = getattr(source, "active_route_target", None)
                if steady_state_target is not None:
                    target_routes = int(steady_state_target)

        published: tuple[ProxyEndpoint, ...] = self._routes_by_source.get(source.source, ())

        async def publish_qualified(route: ProxyEndpoint) -> None:
            nonlocal published
            if self._pool is None:
                return
            updated = deduplicate_qualified_routes(
                (*published, route),
                deduplicate_exit_ips=bool(getattr(source, "deduplicate_exit_ips", True)),
            )
            if updated == published:
                return
            published = updated
            self._routes_by_source[source.source] = updated
            self._snapshots[source.source] = EgressSourceSnapshot(
                source=source.source,
                configured_count=len(candidates),
                active_count=len(updated),
            )
            await self._publish_pool_routes(source.source, updated)
            if self._routes_updated_callback is not None:
                self._routes_updated_callback()

        return await self._qualify_snapshot(
            source,
            candidates,
            target_routes=target_routes,
            on_qualified=publish_qualified if self._pool is not None else None,
        )

    async def _qualify_rotating_candidates(
        self,
        source: EgressSource,
        candidates: tuple[ProxyEndpoint, ...],
        *,
        existing: tuple[ProxyEndpoint, ...],
        replace_operation: ReplaceRoutesOperation,
        target_routes: int | None = None,
        max_replacement_waves: int | None = None,
        progress_callback: Callable[[tuple[ProxyEndpoint, ...]], Awaitable[None]] | None = None,
        require_provider_budget: bool = False,
    ) -> tuple[ProxyEndpoint, ...]:
        """Qualify a rotating source's candidates up to its target, replacing rejected ones.

        ``require_provider_budget`` also rejects a candidate whose exit has spent a provider's
        exit budget: replacing a route retired for that reason with a route on another spent
        exit would publish an exit the provider is about to sandbox.
        """
        target = max(
            int(
                getattr(source, "active_route_target", len(existing) + len(candidates))
                if target_routes is None
                else target_routes
            ),
            0,
        )
        accepted = list(existing)
        accepted_route_ids = {route.id for route in accepted}
        seen_exit_ips = {route.observed_exit_ip for route in accepted if route.observed_exit_ip is not None}
        publish_batch_size = max(int(getattr(source, "qualification_publish_batch_size", 1)), 1)
        last_published_count = len(accepted)

        async def accept_route(route: ProxyEndpoint) -> bool:
            nonlocal last_published_count
            if route.id in accepted_route_ids:
                return True
            if len(accepted) >= target:
                return False
            exit_ip = route.observed_exit_ip
            if exit_ip is not None and exit_ip in seen_exit_ips:
                return False
            if self._pool is not None and not self._pool.exit_is_available(exit_ip):
                return False
            if require_provider_budget and self._pool is not None and not self._pool.exit_has_provider_budget(exit_ip):
                self._route_replacement_spent_exit_count += 1
                return False
            accepted.append(route)
            accepted_route_ids.add(route.id)
            if exit_ip is not None:
                seen_exit_ips.add(exit_ip)
            if progress_callback is not None and len(accepted) - last_published_count >= publish_batch_size:
                progress = deduplicate_qualified_routes(
                    accepted,
                    deduplicate_exit_ips=bool(getattr(source, "deduplicate_exit_ips", True)),
                )
                await progress_callback(progress)
                last_published_count = len(accepted)
            return True

        async def accept_progress(route: ProxyEndpoint) -> None:
            await accept_route(route)

        pending = candidates
        replacement_waves = 0
        while pending and len(accepted) < target:
            qualified = await self._qualify_snapshot(
                source,
                pending,
                target_routes=target - len(accepted),
                on_qualified=accept_progress if progress_callback is not None else None,
            )
            accepted_ids: set[str] = set()
            for route in qualified:
                if await accept_route(route):
                    accepted_ids.add(route.id)

            rejected_ids = tuple(route.id for route in pending if route.id not in accepted_ids)
            if len(accepted) >= target or not rejected_ids:
                break
            if max_replacement_waves is not None and replacement_waves >= max_replacement_waves:
                break
            replacement_waves += 1
            pending = await replace_operation(rejected_ids)

        # Candidates of the last wave that were not accepted (rejected by qualification, a
        # duplicate exit, or surplus once the target was met) are never published, but the
        # source started a helper for each; release them so they do not run unowned.
        leftover_ids = tuple(route.id for route in pending if route.id not in accepted_route_ids)
        discard = getattr(source, "discard_routes", None)
        if leftover_ids and callable(discard):
            try:
                await discard(leftover_ids)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("egress_unaccepted_route_discard_failed", extra={"source": source.source}, exc_info=True)

        deduplicate_exit_ips = bool(getattr(source, "deduplicate_exit_ips", True))
        return deduplicate_qualified_routes(
            accepted,
            deduplicate_exit_ips=deduplicate_exit_ips,
        )

    async def _qualify_snapshot(
        self,
        source: EgressSource,
        candidates: tuple[ProxyEndpoint, ...],
        *,
        target_routes: int | None = None,
        on_qualified: Callable[[ProxyEndpoint], Awaitable[None]] | None = None,
    ) -> tuple[ProxyEndpoint, ...]:
        source_name = source.source
        if any(route.source != source_name for route in candidates):
            raise EgressSourceError(source_name, "route source metadata does not match source")
        deduplicate_exit_ips = bool(getattr(source, "deduplicate_exit_ips", True))
        qualifier: RouteQualifier = self._probe
        if self._browser_probe is not None:
            qualifier = CompositeRouteQualifier(self._probe, self._browser_probe)
        requested_concurrency = max(int(getattr(source, "qualification_concurrency", 1)), 1)
        reservation = (
            await self._pool.reserve_source_capacity(source_name, requested_concurrency)
            if self._pool is not None
            else None
        )
        concurrency = reservation.count if reservation is not None else requested_concurrency
        if concurrency <= 0:
            raise EgressSourceError(source_name, "source capacity unavailable for qualification")
        try:
            qualified = await qualify_routes(
                candidates,
                qualifier,
                target_routes=(
                    getattr(source, "qualification_target_routes", None) if target_routes is None else target_routes
                ),
                concurrency=concurrency,
                deduplicate_exit_ips=deduplicate_exit_ips,
                attempts=int(getattr(source, "qualification_attempts", 1)),
                on_qualified=on_qualified,
            )
        finally:
            if reservation is not None:
                await reservation.release()
        return deduplicate_qualified_routes(
            qualified,
            deduplicate_exit_ips=deduplicate_exit_ips,
        )

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._cancel_replacement_tasks()
        errors: list[Exception] = []
        if self._pool is not None:
            reconcile_results = await asyncio.gather(
                *(self._publish_pool_routes(source.source, ()) for source in self._sources),
                return_exceptions=True,
            )
            for result in reconcile_results:
                if isinstance(result, Exception):
                    errors.append(result)
                elif isinstance(result, BaseException):
                    raise result
            for source in self._sources:
                self._routes_by_source[source.source] = ()
            if self._routes_updated_callback is not None:
                self._routes_updated_callback()

        results = await asyncio.gather(
            *(source.close() for source in reversed(self._sources)),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                errors.append(result)
            elif isinstance(result, BaseException):
                raise result
        close_probe = getattr(self._probe, "close", None)
        if callable(close_probe):
            close_probe_operation = cast(Callable[[], Awaitable[None]], close_probe)
            try:
                await close_probe_operation()
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise ExceptionGroup("failed to close egress sources", errors)

    @staticmethod
    def _safe_error(exc: Exception) -> str:
        if isinstance(exc, EgressSourceError):
            return exc.reason
        return type(exc).__name__

    @staticmethod
    def _as_source_error(source: str, exc: Exception) -> EgressSourceError:
        if isinstance(exc, EgressSourceError):
            return exc
        return EgressSourceError(source, type(exc).__name__)
