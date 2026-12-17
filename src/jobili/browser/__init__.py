"""Browser protocol exports; the native BrowserOxide engine is imported only when the client is used.

HTTP-first paths (``jobili.transport.route_session``) share ``BrowserResponse`` and
``BrowserRedirectResponse`` snapshots with BrowserOxide sessions, so importing them must not load
the native engine.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .protocol import BrowserClient, BrowserRedirectResponse, BrowserResponse, BrowserRouteSession

if TYPE_CHECKING:
    from .client import BrowserOxideClient

__all__ = [
    "BrowserClient",
    "BrowserOxideClient",
    "BrowserRedirectResponse",
    "BrowserResponse",
    "BrowserRouteSession",
]


def __getattr__(name: str) -> Any:
    if name == "BrowserOxideClient":
        from .client import BrowserOxideClient

        return BrowserOxideClient
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
