from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol, cast

from curl_cffi.requests.exceptions import ConnectionError as CurlConnectionError
from curl_cffi.requests.exceptions import ProxyError, Timeout

from jobili.providers.response import ProviderResponseKind, parse_retry_after
from jobili.proxy import (
    BoundRoute,
    ProxyEndpoint,
    ProxyLease,
    ProxyPool,
    ProxyUnavailableError,
    RouteCapability,
    RouteTransportError,
)
from jobili.retrieval.errors import RouteFetchTransientError
from jobili.transport.curl import create_chrome_curl_session
from jobili.transport.route_session import HttpRouteSessionClient

from .classifier import SHARED_CACHE_BYPASS_HEADERS, classify_eluta_response, served_from_shared_cache

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ElutaHttpResponse:
    url: str
    final_url: str
    status: int
    html: str
    headers: dict[str, str]
    duration_ms: float
    verdict: str = ""
    is_challenge: bool = False
    retry_after_seconds: float | None = None
    cache_revalidated: bool = False


_NOTICE_KINDS = frozenset({ProviderResponseKind.CHALLENGE, ProviderResponseKind.RATE_LIMITED})


class _CurlResponse(Protocol):
    status_code: int
    url: str
    headers: Any
    text: str


class _CurlSession(Protocol):
    async def get(self, url: str, **kwargs: Any) -> _CurlResponse: ...
    async def close(self) -> None: ...


class ElutaHttpClient:
    """Browser-fingerprint HTTP transport for Eluta's OpenSearch feed and ``/search`` listing.

    Every request needs an already-bound route: there is no direct path. With ``route_sessions``
    (the HTTP-first runtime) each exit gets its own ``curl_cffi`` session, so Eluta's cookies and
    connections never follow a request onto another exit; without it, one shared session is used
    with the route's proxy passed on every request (the earlier behaviour).
    """

    def __init__(
        self,
        *,
        session: _CurlSession | None = None,
        proxy_pool: ProxyPool | None = None,
        route_sessions: HttpRouteSessionClient | None = None,
    ) -> None:
        self._route_sessions = route_sessions
        self._session = session or (
            None if route_sessions is not None else cast(_CurlSession, create_chrome_curl_session(max_clients=10))
        )
        self._proxy_pool = proxy_pool

    async def get(
        self,
        url: str,
        *,
        follow_redirects: bool = True,
        timeout_seconds: float = 20.0,
        route: BoundRoute | None = None,
        capability: RouteCapability | None = None,
        reputation_capabilities: tuple[RouteCapability, ...] = (),
        capability_ttl_seconds: float = 900.0,
        capability_cooldown_seconds: float = 300.0,
    ) -> ElutaHttpResponse:
        return await self._get(
            url,
            follow_redirects=follow_redirects,
            timeout_seconds=timeout_seconds,
            route=route,
            capability=capability,
            reputation_capabilities=reputation_capabilities,
            capability_ttl_seconds=capability_ttl_seconds,
            capability_cooldown_seconds=capability_cooldown_seconds,
        )

    async def _get(
        self,
        url: str,
        *,
        follow_redirects: bool,
        timeout_seconds: float,
        route: BoundRoute | None,
        capability: RouteCapability | None,
        reputation_capabilities: tuple[RouteCapability, ...],
        capability_ttl_seconds: float,
        capability_cooldown_seconds: float,
    ) -> ElutaHttpResponse:
        if route is None or route.endpoint is None:
            # Fail closed: an Eluta request without a qualified route would leave from this
            # machine's own address.
            raise ProxyUnavailableError("Eluta HTTP requests require a bound egress route")
        if self._proxy_pool is None:
            raise RuntimeError("Eluta HTTP route was provided without a proxy pool")
        lease: ProxyLease | None = await self._proxy_pool.lease_request(route, requirement=route.requirement)
        endpoint = route.endpoint
        started = time.monotonic()
        try:
            result = await self._fetch(
                url,
                follow_redirects=follow_redirects,
                timeout_seconds=timeout_seconds,
                endpoint=endpoint,
                started=started,
            )
            classification = classify_eluta_response(result)
            if classification.kind in _NOTICE_KINDS and served_from_shared_cache(result.headers):
                # Eluta's shared Squid cache replayed a notice that was issued to some other
                # client. Revalidate once at the origin through the same exit; only the fresh
                # verdict may say anything about this route.
                log.info(
                    "eluta_cached_notice_revalidated",
                    extra={
                        "response_kind": classification.kind.value,
                        "route_id": route.endpoint.id if route is not None and route.endpoint is not None else None,
                    },
                )
                result = await self._fetch(
                    url,
                    follow_redirects=follow_redirects,
                    timeout_seconds=timeout_seconds,
                    endpoint=endpoint,
                    started=started,
                    headers=SHARED_CACHE_BYPASS_HEADERS,
                    cache_revalidated=True,
                )
                classification = classify_eluta_response(result)
            # A request-scoped notice (Eluta's per-(exit, query) quota) leaves the exit healthy
            # for other queries, so it neither penalises nor refreshes the route.
            if lease is not None and not classification.request_scoped:
                if classification.kind in _NOTICE_KINDS:
                    if capability is not None:
                        await lease.mark_capabilities_failure(
                            reputation_capabilities or (capability,),
                            cooldown_seconds=(
                                classification.retry_after_seconds
                                if classification.retry_after_seconds is not None
                                else capability_cooldown_seconds
                            ),
                        )
                    else:
                        await lease.mark_reputation_failure(cooldown_seconds=classification.retry_after_seconds)
                elif capability is not None:
                    await lease.mark_capability_success(
                        capability,
                        ttl_seconds=capability_ttl_seconds,
                        latency_ms=result.duration_ms,
                    )
                else:
                    await lease.mark_success(latency_ms=result.duration_ms)
            return result
        except (CurlConnectionError, ProxyError, Timeout, RouteFetchTransientError) as exc:
            if lease is not None:
                await lease.mark_failure()
            raise RouteTransportError(endpoint.id, "get") from exc
        finally:
            if lease is not None:
                await lease.release()

    async def _fetch(
        self,
        url: str,
        *,
        follow_redirects: bool,
        timeout_seconds: float,
        endpoint: ProxyEndpoint,
        started: float,
        headers: Mapping[str, str] | None = None,
        cache_revalidated: bool = False,
    ) -> ElutaHttpResponse:
        if self._route_sessions is not None:
            async with self._route_sessions.route_session(endpoint) as route_session:
                routed = await route_session.get(
                    url,
                    headers=headers,
                    follow_redirects=follow_redirects,
                    timeout_seconds=timeout_seconds,
                )
            return ElutaHttpResponse(
                url=url,
                final_url=routed.final_url,
                status=routed.status,
                html=routed.html,
                headers=dict(routed.headers),
                duration_ms=(time.monotonic() - started) * 1000,
                retry_after_seconds=routed.retry_after_seconds,
                cache_revalidated=cache_revalidated,
            )
        assert self._session is not None
        response = await self._session.get(
            url,
            allow_redirects="safe" if follow_redirects else False,
            timeout=timeout_seconds,
            proxy=endpoint.url,
            headers=dict(headers) if headers else None,
        )
        response_headers = {str(key).casefold(): str(value) for key, value in response.headers.items()}
        return ElutaHttpResponse(
            url=url,
            final_url=str(response.url),
            status=int(response.status_code),
            html=str(response.text),
            headers=response_headers,
            duration_ms=(time.monotonic() - started) * 1000,
            retry_after_seconds=parse_retry_after(response_headers.get("retry-after")),
            cache_revalidated=cache_revalidated,
        )

    async def close(self) -> None:
        # Route sessions belong to the runtime (shared with detail serving); only an own session closes.
        if self._session is not None:
            await self._session.close()
