from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from jobili.proxy import ProxyPool, RouteRequirement
from jobili.transport.http import HttpTransport
from jobili.transport.models import HttpRequest

from .qualification import GENERIC_STATIC

GENERIC_PUBLIC_FIRST = RouteRequirement(
    consumer_id="egress-control-plane",
    capability=GENERIC_STATIC,
    preferred_sources=("public",),
)


class ProxyBootstrapUnavailable(RuntimeError):
    """Raised when proxy-only startup has no local/cached seed route."""


def require_bootstrap_seed(pool: ProxyPool) -> None:
    if pool.available_capability_exit_count(GENERIC_STATIC) == 0:
        raise ProxyBootstrapUnavailable("no local or cached proxy seed qualified")


class RoutedHttpxClient:
    """Small HTTPX-compatible GET adapter backed by Jobili's proxy-only transport."""

    def __init__(
        self,
        transport: HttpTransport,
        *,
        requirement: RouteRequirement = GENERIC_PUBLIC_FIRST,
    ) -> None:
        self._transport = transport
        self._requirement = requirement

    async def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        auth: tuple[str, str] | None = None,
        timeout: float | None = None,
        follow_redirects: bool = True,
        max_response_bytes: int = 5_000_000,
    ) -> httpx.Response:
        request = httpx.Request("GET", url, headers=headers, params=params)
        if auth is not None:
            flow = httpx.BasicAuth(*auth).auth_flow(request)
            request = next(flow)
        routed = await self._transport.request(
            HttpRequest(
                method="GET",
                url=str(request.url),
                headers=dict(request.headers),
                timeout_seconds=timeout or 10.0,
                follow_redirects=follow_redirects,
                max_response_bytes=max_response_bytes,
            ),
            requirement=self._requirement,
            session_key=str(request.url),
        )
        response_headers = httpx.Headers(routed.headers)
        # HttpTransport consumes HTTPX's decoded byte stream. Re-emitting those
        # bytes with the origin's Content-Encoding/Length metadata would make a
        # reconstructed httpx.Response try to decode the representation again.
        response_headers.pop("content-encoding", None)
        response_headers.pop("content-length", None)
        return httpx.Response(
            routed.status_code,
            headers=response_headers,
            content=routed.body,
            request=request,
            extensions={"jobili_route_id": routed.route_id},
        )
