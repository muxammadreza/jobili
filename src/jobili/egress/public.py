from __future__ import annotations

import hashlib
import ipaddress
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import httpx
from cachetools import TTLCache
from pydantic import BaseModel, ConfigDict, Field, IPvAnyAddress, TypeAdapter
from yarl import URL

from jobili.proxy import ProxyEndpoint
from jobili.transport.http import HttpTransport

from .bootstrap import RoutedHttpxClient
from .errors import EgressSourceError

_CAPABILITIES: dict[str, tuple[bool, bool]] = {
    "http": (True, True),
    "https": (True, False),
    "socks4": (True, False),
    "socks4a": (True, False),
    "socks5": (True, True),
    "socks5h": (True, True),
}

PublicProxyFeedFormat = Literal["url_list", "hproxy_json"]


class _HProxyFeedRow(BaseModel):
    model_config = ConfigDict(extra="ignore")

    ip: IPvAnyAddress
    port: int = Field(ge=1, le=65535)
    protocols: set[str]
    status: str


_HPROXY_FEED_ADAPTER = TypeAdapter(list[_HProxyFeedRow])


def _is_safe_public_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        address.is_global
        and not address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_unspecified
    )


def _make_public_endpoint(url: URL) -> ProxyEndpoint:
    scheme = url.scheme.lower()
    supports_static, supports_browser = _CAPABILITIES[scheme]
    canonical = str(url)
    route_id = f"public-{hashlib.sha256(canonical.encode()).hexdigest()[:12]}"
    return ProxyEndpoint(
        id=route_id,
        url=canonical,
        source="public",
        supports_static=supports_static,
        supports_browser=supports_browser,
        trust_class="untrusted_public",
        replaceable=True,
    )


def parse_public_proxy_feed(
    text: str,
    *,
    max_bytes: int = 2_000_000,
    max_lines: int = 50_000,
) -> tuple[ProxyEndpoint, ...]:
    if len(text.encode("utf-8")) > max_bytes:
        raise ValueError("public proxy feed exceeds size limit")
    lines = text.splitlines()
    if len(lines) > max_lines:
        raise ValueError("public proxy feed exceeds line limit")

    routes: dict[str, ProxyEndpoint] = {}
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            url = URL(line)
            scheme = url.scheme.lower()
            host = url.host
            if scheme not in _CAPABILITIES or host is None or url.port is None:
                continue
            if url.user is not None or url.password is not None:
                continue
            if url.path not in {"", "/"} or url.query_string or url.fragment:
                continue
            address = ipaddress.ip_address(host)
            if not _is_safe_public_address(address):
                continue
            if scheme == "socks5":
                scheme = "socks5h"
                url = url.with_scheme(scheme)
            canonical = str(url)
            routes.setdefault(canonical, _make_public_endpoint(url))
        except (ValueError, TypeError):
            continue
    return tuple(sorted(routes.values(), key=lambda route: route.id))


def parse_hproxy_public_proxy_feed(
    text: str,
    *,
    max_bytes: int = 2_000_000,
) -> tuple[ProxyEndpoint, ...]:
    if len(text.encode("utf-8")) > max_bytes:
        raise ValueError("public proxy feed exceeds size limit")

    rows = _HPROXY_FEED_ADAPTER.validate_json(text)
    routes: dict[str, ProxyEndpoint] = {}
    for row in rows:
        if row.status != "alive":
            continue
        address = row.ip
        if not _is_safe_public_address(address):
            continue
        if "http" in row.protocols:
            scheme = "http"
        elif "socks5" in row.protocols:
            scheme = "socks5h"
        elif "https" in row.protocols:
            scheme = "https"
        else:
            continue
        url = URL.build(scheme=scheme, host=str(address), port=row.port)
        canonical = str(url)
        routes.setdefault(canonical, _make_public_endpoint(url))
    scheme_priority = {"http": 0, "socks5h": 1, "https": 2}
    return tuple(sorted(routes.values(), key=lambda route: scheme_priority[route.scheme]))


class PublicProxySource:
    source = "public"
    startup_priority = 0
    publish_qualification_progress = True
    qualification_publish_batch_size = 4
    requires_routed_http = True

    def __init__(
        self,
        *,
        feed_url: str,
        feed_format: PublicProxyFeedFormat = "url_list",
        state_dir: Path,
        refresh_interval_seconds: float,
        refresh_jitter_seconds: float = 0.0,
        max_candidates_per_refresh: int,
        target_routes: int,
        probe_concurrency: int,
        cache_max_age_seconds: float,
        serving_min_routes: int | None = None,
        failure_cooldown_seconds: float = 900.0,
        client: httpx.AsyncClient | None = None,
        max_feed_bytes: int = 2_000_000,
        max_feed_lines: int = 50_000,
    ) -> None:
        if URL(feed_url).scheme.lower() != "https":
            raise ValueError("public proxy feed URL must use HTTPS")
        self.feed_url = feed_url
        self.feed_format = feed_format
        self.refresh_interval_seconds = refresh_interval_seconds
        self.refresh_jitter_seconds = max(refresh_jitter_seconds, 0.0)
        self.refresh_immediately = True
        initial_target = target_routes if serving_min_routes is None else serving_min_routes
        self.active_route_target = target_routes
        self.serving_route_floor = initial_target
        self.qualification_target_routes = initial_target
        self.qualification_concurrency = probe_concurrency
        self._max_candidates = max_candidates_per_refresh
        self._cache_max_age_seconds = cache_max_age_seconds
        self._max_feed_bytes = max_feed_bytes
        self._max_feed_lines = max_feed_lines
        self._client: httpx.AsyncClient | RoutedHttpxClient | None = client
        self._state_dir = state_dir / "public"
        self._feed_cache = self._state_dir / "last-good.txt"
        self._metadata_cache = self._state_dir / "metadata.json"
        self._etag: str | None = None
        self._last_modified: str | None = None
        self._cursor = 0
        self._catalog: tuple[ProxyEndpoint, ...] = ()
        self._issued_since_refresh: set[str] = set()
        self._last_snapshot: tuple[ProxyEndpoint, ...] = ()
        quarantine_size = max(max_candidates_per_refresh * 4, target_routes * 8, 128)
        self._failed_candidates: TTLCache[str, bool] = TTLCache(
            maxsize=quarantine_size,
            ttl=failure_cooldown_seconds,
        )
        self._closed = False

    async def start(self) -> tuple[ProxyEndpoint, ...]:
        cached = self._load_fresh_cache()
        if cached is None:
            return ()
        return self._publish_catalog(cached)

    def bind_http_transport(self, transport: HttpTransport) -> None:
        if self._client is None:
            self._client = RoutedHttpxClient(transport)

    async def start_remote(self) -> tuple[ProxyEndpoint, ...]:
        return await self.refresh()

    async def refresh(self) -> tuple[ProxyEndpoint, ...]:
        try:
            return await self._fetch_snapshot()
        except Exception as exc:
            if isinstance(exc, EgressSourceError):
                raise
            raise EgressSourceError("public", type(exc).__name__) from exc

    async def replace_routes(self, route_ids: tuple[str, ...]) -> tuple[ProxyEndpoint, ...]:
        if self._closed or not route_ids or not self._catalog:
            return ()
        retired_ids = set(route_ids)
        for route_id in retired_ids:
            self._failed_candidates[route_id] = True
            self._issued_since_refresh.add(route_id)
        replacements = self._select_candidates(
            self._catalog,
            count=len(retired_ids),
            exclude=self._issued_since_refresh,
            remember=True,
        )
        retained = [route for route in self._last_snapshot if route.id not in retired_ids]
        self._last_snapshot = tuple([*retained, *replacements][: self._max_candidates])
        return replacements

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True

    async def _fetch_snapshot(self) -> tuple[ProxyEndpoint, ...]:
        headers: dict[str, str] = {}
        if self._etag is not None:
            headers["If-None-Match"] = self._etag
        if self._last_modified is not None:
            headers["If-Modified-Since"] = self._last_modified
        if self._client is None:
            raise EgressSourceError("public", "routed HTTP is unavailable")
        response = await self._client.get(self.feed_url, headers=headers)
        if response.status_code == 304:
            self._last_snapshot = tuple(
                route for route in self._last_snapshot if route.id not in self._failed_candidates
            )
            return self._last_snapshot
        response.raise_for_status()
        if len(response.content) > self._max_feed_bytes:
            raise EgressSourceError("public", "feed exceeds size limit")
        routes = self._parse_feed(response.text)
        self._etag = response.headers.get("ETag")
        self._last_modified = response.headers.get("Last-Modified")
        self._persist_cache(response.text)
        return self._publish_catalog(routes)

    def _publish_catalog(self, routes: tuple[ProxyEndpoint, ...]) -> tuple[ProxyEndpoint, ...]:
        self._catalog = routes
        self._issued_since_refresh.clear()
        self._last_snapshot = self._select_candidates(
            routes,
            count=self._max_candidates,
            remember=True,
        )
        return self._last_snapshot

    def _select_candidates(
        self,
        routes: tuple[ProxyEndpoint, ...],
        *,
        count: int,
        exclude: set[str] | None = None,
        remember: bool = False,
    ) -> tuple[ProxyEndpoint, ...]:
        if not routes or count <= 0:
            return ()
        excluded = exclude or set()
        available = tuple(
            route for route in routes if route.id not in self._failed_candidates and route.id not in excluded
        )
        if not available:
            return ()
        selected_count = min(count, len(available))
        start = self._cursor % len(available)
        selected = tuple(available[(start + offset) % len(available)] for offset in range(selected_count))
        self._cursor = (start + selected_count) % len(available)
        if remember:
            self._issued_since_refresh.update(route.id for route in selected)
        return selected

    def _persist_cache(self, feed_text: str) -> None:
        self._state_dir.mkdir(parents=True, exist_ok=True)
        fetched_at = datetime.now(UTC)
        self._feed_cache.write_text(feed_text, encoding="utf-8")
        self._metadata_cache.write_text(
            json.dumps(
                {
                    "etag": self._etag,
                    "last_modified": self._last_modified,
                    "fetched_at": fetched_at.isoformat(),
                    "feed_format": self.feed_format,
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )

    def _load_fresh_cache(self) -> tuple[ProxyEndpoint, ...] | None:
        try:
            metadata = json.loads(self._metadata_cache.read_text(encoding="utf-8"))
            fetched_at = datetime.fromisoformat(str(metadata["fetched_at"]))
            age = (datetime.now(UTC) - fetched_at).total_seconds()
            if age < 0 or age > self._cache_max_age_seconds:
                return None
            if metadata.get("feed_format") != self.feed_format:
                return None
            text = self._feed_cache.read_text(encoding="utf-8")
            routes = self._parse_feed(text)
            self._etag = metadata.get("etag")
            self._last_modified = metadata.get("last_modified")
            return routes
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            return None

    def _parse_feed(self, text: str) -> tuple[ProxyEndpoint, ...]:
        if self.feed_format == "hproxy_json":
            return parse_hproxy_public_proxy_feed(
                text,
                max_bytes=self._max_feed_bytes,
            )
        return parse_public_proxy_feed(
            text,
            max_bytes=self._max_feed_bytes,
            max_lines=self._max_feed_lines,
        )
