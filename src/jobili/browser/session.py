"""Compatibility names for the route-affine session registry, now in ``jobili.retrieval.sessions``.

The registry is transport-neutral: BrowserOxide warm sessions and HTTP-first ``curl_cffi`` route
sessions share the same identity, retirement and bounded-lifetime rules.
"""

from __future__ import annotations

from jobili.retrieval.sessions import (
    IdentityFactory,
    ManagedRouteSession,
    RouteSessionIdentity,
    RouteSessionRegistry,
    SessionFactory,
)

ManagedBrowserRouteSession = ManagedRouteSession
BrowserRouteSessionRegistry = RouteSessionRegistry

__all__ = [
    "BrowserRouteSessionRegistry",
    "IdentityFactory",
    "ManagedBrowserRouteSession",
    "RouteSessionIdentity",
    "SessionFactory",
]
