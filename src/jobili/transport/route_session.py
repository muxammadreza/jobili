"""HTTP-first route-affine sessions: plain HTTP through one qualified exit, no browser engine.

``HttpRouteSessionClient`` is the HTTP counterpart of BrowserOxide's route sessions. It implements
the same ``RouteSessionSource`` protocol (``route_session`` / ``retire_route_session``), so a provider
transaction that must stay on one exit identity (Eluta's Ajax detail + ``/direct/i`` redirect, a Job
Bank page) runs unchanged on either engine.

Egress invariants, enforced here rather than trusted to callers:

* Every request goes through the route's proxy. The proxy is fixed when the session is created and
  passed again on each request; there is no code path that sends a request without it, and a
  failed proxy raises ``RouteFetchTransientError`` instead of retrying elsewhere or directly.
* A route without a valid proxy URL is refused before any client is constructed.
* SOCKS hostnames resolve at the exit (``socks5`` -> ``socks5h``, ``socks4`` -> ``socks4a``), so no
  provider hostname is ever looked up on this machine's resolver.
* ``trust_env=False``: ``HTTP(S)_PROXY``/``NO_PROXY`` cannot reroute or bypass the proxy.
* Redirects are followed by hand, one validated hop at a time (public HTTP(S) targets only, no
  credentials, no loopback/link-local/private literals or local names), each hop on the same proxy.
* One session (cookie jar, connection pool, TLS state) per ``RouteSessionIdentity``; a rotated exit
  behind the same route id gets a fresh session and the old one is closed once idle.
* Errors never carry the proxy URL or its credentials, only the target origin.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import time
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Any, NoReturn, Protocol, cast
from urllib.parse import urldefrag, urljoin, urlsplit

from curl_cffi.requests.exceptions import RequestException

from jobili.browser.protocol import BrowserRedirectResponse, BrowserResponse
from jobili.providers.response import parse_retry_after
from jobili.proxy import ProxyEndpoint
from jobili.retrieval.errors import RenderUnavailableError, RouteFetchRefusedError, RouteFetchTransientError
from jobili.retrieval.sessions import RouteSessionIdentity, RouteSessionRegistry

from .curl import create_route_curl_session

log = logging.getLogger(__name__)

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_PROXY_SCHEMES = frozenset({"http", "https", "socks4", "socks4a", "socks5", "socks5h"})
_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa")
# Identity of the HTTP fingerprint, folded into the session identity like a browser profile digest.
_HTTP_PROFILE_DIGEST = "curl_cffi:chrome"
HTTP_STRATEGY = "http"


class _CurlResponse(Protocol):
    status_code: int
    url: str
    text: str
    content: bytes
    headers: Any


class _CurlSession(Protocol):
    async def request(self, method: str, url: str, **kwargs: Any) -> _CurlResponse: ...

    async def close(self) -> None: ...


SessionFactory = Callable[..., Any]
TargetPolicy = Callable[[str], str]


def route_proxy_url(route: ProxyEndpoint) -> str:
    """The route's proxy URL with remote DNS forced; refuses a route without a usable proxy."""
    raw = route.url or ""
    try:
        parts = urlsplit(raw)
        host = parts.hostname
        _ = parts.port
    except ValueError:
        raise RouteFetchRefusedError(f"route {route.id} has an invalid proxy URL") from None
    scheme = parts.scheme.casefold()
    if scheme not in _PROXY_SCHEMES or not host:
        raise RouteFetchRefusedError(f"route {route.id} has no usable proxy")
    if scheme == "socks5":
        return "socks5h" + raw[len(parts.scheme) :]
    if scheme == "socks4":
        return "socks4a" + raw[len(parts.scheme) :]
    return raw


def validate_public_target(url: str) -> str:
    """Accept only a public HTTP(S) URL without credentials; returns it without its fragment."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        _ = parts.port
    except ValueError:
        raise RouteFetchRefusedError("invalid request URL") from None
    if parts.scheme not in {"http", "https"} or not host or parts.username or parts.password:
        raise RouteFetchRefusedError("request URL must be public HTTP(S) without credentials")
    normalized = host.casefold().rstrip(".")
    try:
        address: ipaddress.IPv4Address | ipaddress.IPv6Address | None = ipaddress.ip_address(normalized)
    except ValueError:
        address = None
    if address is not None:
        if not address.is_global:
            raise RouteFetchRefusedError("request URL points to a non-public address")
    elif normalized == "localhost" or normalized.endswith(_LOCAL_SUFFIXES) or "." not in normalized:
        raise RouteFetchRefusedError("request URL points to a local host name")
    return urldefrag(url).url


def same_site(a: str, b: str) -> bool:
    """BrowserOxide's ``headers::same_site`` rule: equal last two host labels.

    ``RouteSession.resolve_redirect`` uses this to decide when a redirect has left the starting
    site; matching it exactly keeps the HTTP and browser engines' applicant URLs identical.
    """

    def tail2(url: str) -> str:
        host = (urlsplit(url).hostname or "").casefold().rstrip(".")
        labels = host.split(".")
        return ".".join(labels[-2:]) if len(labels) >= 2 else host

    return tail2(a) == tail2(b)


def _origin(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid>"
    return f"{parts.scheme}://{parts.hostname or ''}"


@dataclass(frozen=True, slots=True)
class RoutedHttpResponse:
    """One HTTP answer through a route session; satisfies Eluta's response metadata protocol."""

    url: str
    final_url: str
    status: int
    html: str
    headers: Mapping[str, str]
    duration_ms: float
    retry_after_seconds: float | None = None
    redirects: tuple[str, ...] = ()
    verdict: str = ""
    is_challenge: bool = False
    strategy: str = HTTP_STRATEGY
    cache_revalidated: bool = False

    def as_browser_response(self) -> BrowserResponse:
        return BrowserResponse(
            url=self.url,
            final_url=self.final_url,
            html=self.html,
            text="",
            title="",
            verdict=self.verdict,
            is_challenge=self.is_challenge,
            duration_ms=self.duration_ms,
            status=self.status,
            strategy=self.strategy,
            retry_after_seconds=self.retry_after_seconds,
        )


@dataclass(slots=True)
class _Stats:
    requests: int = 0
    redirect_hops: int = 0
    transport_failures: int = 0
    refused: int = 0
    bytes_received: int = 0
    sessions_created: int = 0
    by_status: dict[int, int] = field(default_factory=dict)
    # Transport failures by libcurl error code ("curl_28" timeout, "curl_97" proxy handshake, ...):
    # the code is the only part of a curl error that is safe to export (messages can name the proxy).
    failures_by_kind: dict[str, int] = field(default_factory=dict)

    def transport_failure(self, kind: str) -> None:
        self.transport_failures += 1
        self.failures_by_kind[kind] = self.failures_by_kind.get(kind, 0) + 1


def _curl_failure_kind(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    try:
        return f"curl_{int(code)}" if code is not None else type(exc).__name__
    except (TypeError, ValueError):
        return type(exc).__name__


class HttpRouteSession:
    """One exit's HTTP session. Never renders; ``navigate_warm_response`` refuses."""

    def __init__(
        self,
        session: _CurlSession,
        *,
        proxy: str,
        route_id: str,
        limiter: asyncio.Semaphore,
        connect_timeout_seconds: float,
        request_timeout_seconds: float,
        max_response_bytes: int,
        target_policy: TargetPolicy,
        stats: _Stats,
    ) -> None:
        self._session = session
        self._proxy = proxy
        self.route_id = route_id
        self._limiter = limiter
        self._connect_timeout = connect_timeout_seconds
        self._request_timeout = request_timeout_seconds
        self._max_bytes = max_response_bytes
        self._target_policy = target_policy
        self._stats = stats
        self._closed = False

    async def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        follow_redirects: bool = True,
        max_redirects: int = 10,
        timeout_seconds: float | None = None,
    ) -> RoutedHttpResponse:
        """GET ``url``, following validated redirects on the same proxy within one deadline."""
        return await self._get(
            url,
            headers=headers,
            follow_redirects=follow_redirects,
            max_redirects=max_redirects,
            timeout_seconds=timeout_seconds,
            stop_when_leaving_site=False,
        )

    async def fetch_response(self, url: str, *, max_redirects: int = 10) -> BrowserResponse:
        response = await self.get(url, max_redirects=max_redirects)
        return response.as_browser_response()

    async def resolve_redirect(self, url: str, *, max_redirects: int = 10) -> BrowserRedirectResponse:
        """Follow redirects while they stay on the starting site; return the first off-site target.

        The off-site target is not requested: an applicant site's TLS or availability must not
        decide whether the provider's redirect identified it (the BrowserOxide contract).
        """
        response = await self._get(
            url,
            headers=None,
            follow_redirects=True,
            max_redirects=max_redirects,
            timeout_seconds=None,
            stop_when_leaving_site=True,
        )
        return BrowserRedirectResponse(
            final_url=response.final_url,
            status=response.status,
            duration_ms=response.duration_ms,
        )

    async def navigate_warm_response(self, url: str) -> NoReturn:
        raise RenderUnavailableError(f"HTTP route sessions do not execute JavaScript ({_origin(url)})")

    async def _get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None,
        follow_redirects: bool,
        max_redirects: int,
        timeout_seconds: float | None,
        stop_when_leaving_site: bool,
    ) -> RoutedHttpResponse:
        if self._closed:
            raise RouteFetchTransientError("HTTP route session is closed")
        if not 0 <= max_redirects <= 20:
            raise ValueError("redirect limit must be between 0 and 20")
        try:
            current = self._target_policy(url)
        except RouteFetchRefusedError:
            self._stats.refused += 1
            raise
        start_url = current
        budget = self._request_timeout if timeout_seconds is None else min(timeout_seconds, self._request_timeout)
        started = time.monotonic()
        deadline = started + max(budget, 0.1)
        hops: list[str] = []
        async with self._limiter:
            for hop in range(max_redirects + 1):
                response = await self._exchange(current, headers=headers, deadline=deadline)
                status = int(response.status_code)
                location = response.headers.get("location") if status in _REDIRECT_STATUSES else None
                if not follow_redirects or location is None or hop == max_redirects:
                    return self._snapshot(url, current, response, started, hops)
                try:
                    next_url = self._target_policy(urljoin(current, str(location)))
                except RouteFetchRefusedError:
                    # A redirect to a target we will not request: the answer stays the redirect
                    # itself, for the provider to classify, rather than a guessed destination.
                    self._stats.refused += 1
                    return self._snapshot(url, current, response, started, hops)
                self._stats.redirect_hops += 1
                hops.append(next_url)
                if stop_when_leaving_site and not same_site(start_url, next_url):
                    return self._snapshot(url, next_url, response, started, hops)
                current = next_url
        raise AssertionError("unreachable redirect loop exit")

    async def _exchange(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None,
        deadline: float,
    ) -> _CurlResponse:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            self._stats.transport_failure("deadline")
            raise RouteFetchTransientError(f"HTTP route request timed out for {_origin(url)}")
        connect = min(self._connect_timeout, remaining)
        read = max(remaining - connect, 0.1)
        self._stats.requests += 1
        try:
            # libcurl owns the deadline (connect + total); the asyncio guard is only a backstop
            # for a stalled event-loop handoff and cancels the transfer cleanly.
            async with asyncio.timeout(remaining + 1.0):
                response = await self._session.request(
                    "GET",
                    url,
                    proxy=self._proxy,
                    headers=dict(headers) if headers else None,
                    allow_redirects=False,
                    timeout=(connect, read),
                )
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            self._stats.transport_failure("timeout")
            raise RouteFetchTransientError(f"HTTP route request timed out for {_origin(url)}") from None
        except RequestException as exc:
            kind = _curl_failure_kind(exc)
            self._stats.transport_failure(kind)
            raise RouteFetchTransientError(f"HTTP route request failed for {_origin(url)} ({kind})") from None
        size = len(response.content or b"")
        if size > self._max_bytes:
            self._stats.transport_failure("too_large")
            raise RouteFetchTransientError(f"HTTP route response too large for {_origin(url)}")
        self._stats.bytes_received += size
        status = int(response.status_code)
        self._stats.by_status[status] = self._stats.by_status.get(status, 0) + 1
        return response

    def _snapshot(
        self,
        url: str,
        final_url: str,
        response: _CurlResponse,
        started: float,
        hops: list[str],
    ) -> RoutedHttpResponse:
        headers = {str(key).casefold(): str(value) for key, value in response.headers.items()}
        return RoutedHttpResponse(
            url=url,
            final_url=final_url,
            status=int(response.status_code),
            html=str(response.text or ""),
            headers=headers,
            duration_ms=(time.monotonic() - started) * 1000,
            retry_after_seconds=parse_retry_after(headers.get("retry-after")),
            redirects=tuple(hops),
        )

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._session.close()


class HttpRouteSessionClient:
    """Route-affine HTTP sessions for every qualified exit (the HTTP-first ``RouteSessionSource``)."""

    def __init__(
        self,
        *,
        session_factory: SessionFactory | None = None,
        limit: int = 128,
        concurrency: int = 64,
        connect_timeout_seconds: float = 5.0,
        request_timeout_seconds: float = 25.0,
        max_response_bytes: int = 5_000_000,
        max_clients_per_route: int = 4,
        target_policy: TargetPolicy = validate_public_target,
    ) -> None:
        if concurrency < 1:
            raise ValueError("HTTP route concurrency must be positive")
        self._session_factory: SessionFactory = session_factory or create_route_curl_session
        self._limiter = asyncio.Semaphore(concurrency)
        self._concurrency = concurrency
        self._connect_timeout = connect_timeout_seconds
        self._request_timeout = request_timeout_seconds
        self._max_bytes = max_response_bytes
        self._max_clients = max(max_clients_per_route, 1)
        self._target_policy = target_policy
        self._stats = _Stats()
        self._closed = False
        self._sessions: RouteSessionRegistry[HttpRouteSession] = RouteSessionRegistry(
            limit=limit,
            create_session=self._create_session,
            identity_for=self._identity,
            name="HTTP route session",
        )

    @staticmethod
    def _identity(route: ProxyEndpoint) -> RouteSessionIdentity:
        return RouteSessionIdentity.from_route(route, profile_digest=_HTTP_PROFILE_DIGEST)

    async def _create_session(self, route: ProxyEndpoint) -> HttpRouteSession:
        proxy = route_proxy_url(route)  # refuses before any client exists
        native = cast(
            _CurlSession,
            self._session_factory(proxy=proxy, max_clients=self._max_clients, max_response_bytes=self._max_bytes),
        )
        self._stats.sessions_created += 1
        return HttpRouteSession(
            native,
            proxy=proxy,
            route_id=route.id,
            limiter=self._limiter,
            connect_timeout_seconds=self._connect_timeout,
            request_timeout_seconds=self._request_timeout,
            max_response_bytes=self._max_bytes,
            target_policy=self._target_policy,
            stats=self._stats,
        )

    def route_session(self, route: ProxyEndpoint) -> AbstractAsyncContextManager[HttpRouteSession]:
        if self._closed:
            raise RouteFetchTransientError("HTTP route session client is closed")
        route_proxy_url(route)  # fail closed at the call site, not inside the registry task
        return self._sessions.acquire(route)

    async def retire_route_session(self, route_id: str) -> None:
        await self._sessions.retire_route(route_id)

    async def close(self) -> None:
        self._closed = True
        await self._sessions.close()

    def metrics(self) -> dict[str, object]:
        return {
            "http_requests": self._stats.requests,
            "http_redirect_hops": self._stats.redirect_hops,
            "http_transport_failures": self._stats.transport_failures,
            "http_refused": self._stats.refused,
            "http_bytes_received": self._stats.bytes_received,
            "http_sessions_created_total": self._stats.sessions_created,
            "http_status_counts": dict(sorted(self._stats.by_status.items())),
            "http_transport_failures_by_kind": dict(sorted(self._stats.failures_by_kind.items())),
            "http_concurrency": self._concurrency,
            **{f"http_{key}": value for key, value in self._sessions.metrics().items()},
        }
