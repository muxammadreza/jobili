from __future__ import annotations

import time
from collections.abc import Callable

import httpx
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_none, wait_random_exponential

from jobili.proxy import EgressRouter, ProxyLease, ProxyPool, ProxyUnavailableError, RouteRequirement

from .errors import HttpConnectError, HttpResponseTooLarge, HttpTimeoutError, HttpTransportError
from .models import HttpRequest, HttpResponse, RedirectHop


def create_proxy_httpx_client(proxy_url: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        proxy=proxy_url,
        trust_env=False,
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
    )


class HttpTransport:
    """Lifecycle-owned proxy-only HTTPX transport for non-browser traffic."""

    def __init__(
        self,
        *,
        router: EgressRouter,
        client_factory: Callable[[str], httpx.AsyncClient] | None = None,
        retry_attempts: int = 2,
        retry_initial_seconds: float = 0.1,
        retry_max_seconds: float = 1.0,
        connect_timeout_seconds: float | None = None,
    ) -> None:
        self._router = router
        self._client_factory = client_factory or self._default_client
        self._proxy_clients: dict[str, httpx.AsyncClient] = {}
        # Which route used which pooled client, so a retired route's connections are closed too.
        self._route_proxy_urls: dict[str, str] = {}
        self._retry_attempts = max(retry_attempts, 1)
        self._retry_initial_seconds = max(retry_initial_seconds, 0.0)
        self._retry_max_seconds = max(retry_max_seconds, 0.0)
        self._connect_timeout_seconds = connect_timeout_seconds

    _default_client = staticmethod(create_proxy_httpx_client)

    @property
    def pool(self) -> ProxyPool:
        return self._router.pool

    def _client(self, proxy_url: str) -> httpx.AsyncClient:
        client = self._proxy_clients.get(proxy_url)
        if client is None:
            client = self._client_factory(proxy_url)
            self._proxy_clients[proxy_url] = client
        return client

    async def request(
        self,
        request: HttpRequest,
        *,
        requirement: RouteRequirement,
        session_key: str | None = None,
        exclude_route_ids: frozenset[str] = frozenset(),
    ) -> HttpResponse:
        wait = (
            wait_random_exponential(multiplier=self._retry_initial_seconds, max=self._retry_max_seconds)
            if self._retry_initial_seconds > 0 and self._retry_max_seconds > 0
            else wait_none()
        )
        retrying = AsyncRetrying(
            retry=retry_if_exception_type((HttpConnectError, HttpTimeoutError)),
            stop=stop_after_attempt(self._retry_attempts),
            wait=wait,
            reraise=True,
        )
        # Routes the caller already saw refuse this request (a 403 from one exit) are skipped too.
        attempted_route_ids: set[str] = set(exclude_route_ids)
        async for attempt in retrying:
            with attempt:
                return await self._request_once(
                    request,
                    requirement=requirement,
                    session_key=session_key,
                    attempted_route_ids=attempted_route_ids,
                )
        raise HttpTransportError("HTTP transport exhausted without a response")

    async def _request_once(
        self,
        request: HttpRequest,
        *,
        requirement: RouteRequirement,
        session_key: str | None,
        attempted_route_ids: set[str] | None = None,
    ) -> HttpResponse:
        # Retries move to a route that has not failed this request yet; fall back to any route
        # only when every eligible one was already tried.
        try:
            route = await self._router.bind(
                requirement,
                session_key,
                exclude_route_ids=frozenset(attempted_route_ids or ()),
                wait_for_capacity=False,
            )
        except ProxyUnavailableError:
            if not attempted_route_ids:
                raise
            route = await self._router.bind(requirement, session_key, wait_for_capacity=False)
        if attempted_route_ids is not None and route.endpoint is not None:
            attempted_route_ids.add(route.endpoint.id)
        lease: ProxyLease | None = None
        try:
            lease = await self._router.pool.lease_request(route, requirement=requirement)
            endpoint = lease.endpoint
            if endpoint is None:
                raise AssertionError("proxy-only route unexpectedly had no endpoint")
            started = time.monotonic()
            response = await self._perform(
                request,
                proxy_url=endpoint.url,
                route_id=endpoint.id,
                started=started,
            )
            await lease.mark_success(latency_ms=response.elapsed_seconds * 1000)
            return response
        except (HttpConnectError, HttpTimeoutError):
            if lease is not None:
                await lease.mark_failure()
            raise
        finally:
            if lease is not None:
                await lease.release()
            await route.release()

    async def _perform(
        self,
        request: HttpRequest,
        *,
        proxy_url: str,
        route_id: str,
        started: float,
    ) -> HttpResponse:
        self._route_proxy_urls[route_id] = proxy_url
        client = self._client(proxy_url)
        connect = request.timeout_seconds
        if self._connect_timeout_seconds is not None:
            connect = min(connect, self._connect_timeout_seconds)
        timeout = httpx.Timeout(request.timeout_seconds, connect=connect)
        try:
            async with client.stream(
                request.method,
                request.url,
                headers=request.headers,
                content=request.body,
                follow_redirects=request.follow_redirects,
                timeout=timeout,
            ) as response:
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > request.max_response_bytes:
                        raise HttpResponseTooLarge(f"response exceeded {request.max_response_bytes} bytes")
                    body.extend(chunk)
                history = tuple(
                    RedirectHop(
                        status_code=hop.status_code,
                        url=str(hop.url),
                        location=hop.headers.get("location"),
                    )
                    for hop in response.history
                )
                return HttpResponse(
                    request_url=request.url,
                    final_url=str(response.url),
                    status_code=response.status_code,
                    headers=dict(response.headers),
                    history=history,
                    body=bytes(body),
                    elapsed_seconds=time.monotonic() - started,
                    route_id=route_id,
                )
        except HttpResponseTooLarge:
            raise
        except httpx.TimeoutException as exc:
            raise HttpTimeoutError(str(exc)) from exc
        except (httpx.ConnectError, httpx.ProxyError, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
            # Proxy CONNECT refusals (e.g. "502 Bad Gateway" from a public proxy), dropped
            # connections and protocol garbage are failures of the egress route, not of the
            # upstream: report them as connect errors so the route is penalised and the request
            # retried elsewhere instead of failing the whole operation.
            raise HttpConnectError(str(exc)) from exc
        except httpx.HTTPError as exc:
            raise HttpTransportError(str(exc)) from exc

    async def retire_route(self, route_id: str) -> None:
        """Close the pooled client a retired route used, unless another live route shares its proxy."""
        proxy_url = self._route_proxy_urls.pop(route_id, None)
        if proxy_url is None or proxy_url in self._route_proxy_urls.values():
            return
        client = self._proxy_clients.pop(proxy_url, None)
        if client is not None and not client.is_closed:
            await client.aclose()

    async def close(self) -> None:
        self._route_proxy_urls.clear()
        for client in self._proxy_clients.values():
            if not client.is_closed:
                await client.aclose()
        self._proxy_clients.clear()
