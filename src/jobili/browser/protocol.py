from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Protocol

from jobili.proxy import ProxyEndpoint


@dataclass(frozen=True, slots=True)
class BrowserRedirectResponse:
    final_url: str
    status: int
    duration_ms: float


class BrowserRouteSession(Protocol):
    async def fetch_response(self, url: str, *, max_redirects: int = 10) -> BrowserResponse: ...

    async def navigate_warm_response(self, url: str) -> BrowserResponse: ...

    async def resolve_redirect(
        self, url: str, *, max_redirects: int = 10
    ) -> BrowserRedirectResponse: ...


class BrowserClient(Protocol):
    async def close(self) -> None: ...

    def route_session(
        self, route: ProxyEndpoint
    ) -> AbstractAsyncContextManager[BrowserRouteSession]: ...

    async def retire_route_session(self, route_id: str) -> None: ...

    async def reset_session(self) -> None: ...

    async def navigate_response(
        self,
        url: str,
        *,
        session_key: str = "jobili_navigate",
        route: ProxyEndpoint,
        max_iterations: int | None = None,
        attempt_budget_seconds: float | None = None,
        selector: str | None = None,
    ) -> BrowserResponse: ...

    async def fetch_text(
        self,
        url: str,
        *,
        session_key: str = "jobili_fetch",
        route: ProxyEndpoint,
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class BrowserResponse:
    """Immutable snapshot returned across the native BrowserOxide thread boundary."""

    url: str
    final_url: str
    html: str
    text: str
    title: str
    verdict: str
    is_challenge: bool
    duration_ms: float
    status: int | None = None
    strategy: str = "browser"
    retry_after_seconds: float | None = None
    selected_text: str | None = None
