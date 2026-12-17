"""Transport-neutral route-session protocols.

A provider that needs "one exit identity for a whole transaction" (Eluta's Ajax detail plus its
``/direct/i`` apply redirect, Job Bank's page fetch) depends on these protocols rather than on a
concrete engine. Two implementations exist:

* ``jobili.transport.route_session.HttpRouteSessionClient`` - HTTP transport over ``curl_cffi``;
  no JavaScript execution, no native browser state. Responses carry ``strategy="http"``.
* ``jobili.browser.client.BrowserOxideClient`` - BrowserOxide's route-affine native sessions,
  which additionally support rendered navigation (``navigate_warm_response``). Native fetches
  carry ``strategy="browser-http"``.

Both bind one session to one physical exit (``RouteSessionIdentity``) and never reuse it after the
observed exit changes. Both answer with the shared ``BrowserResponse`` / ``BrowserRedirectResponse``
snapshots, so classifiers and parsers do not care which engine fetched a page.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from typing import Protocol

from jobili.browser.protocol import BrowserRedirectResponse, BrowserResponse
from jobili.proxy import ProxyEndpoint


class RouteFetchSession(Protocol):
    """One exit's session: plain fetches and provider redirect resolution, no rendering."""

    async def fetch_response(self, url: str, *, max_redirects: int = 10) -> BrowserResponse: ...

    async def resolve_redirect(self, url: str, *, max_redirects: int = 10) -> BrowserRedirectResponse: ...


class RouteSessionSource(Protocol):
    """Hands out route-affine sessions; ``retire_route_session`` drops every session of a route."""

    def route_session(self, route: ProxyEndpoint) -> AbstractAsyncContextManager[RouteFetchSession]: ...

    async def retire_route_session(self, route_id: str) -> None: ...
