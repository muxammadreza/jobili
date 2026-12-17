from __future__ import annotations

from jobili.browser.errors import BrowserTransientError


class RouteFetchTransientError(BrowserTransientError):
    """A route-session request failed in transport (connect, proxy, TLS, timeout, reset).

    It subclasses ``BrowserTransientError`` so every existing route-failure path - provider retry
    classification, ``mark_capability_transport_failure``, qualification transport verdicts - treats
    an HTTP-first session failure exactly like a BrowserOxide session failure. The message never
    carries the proxy URL or credentials, only the target origin.
    """


class RouteFetchRefusedError(ValueError):
    """The request was refused locally before any network I/O (no qualified proxy, unsafe URL)."""


class RenderUnavailableError(RuntimeError):
    """The HTTP transport was asked to execute JavaScript; it never does."""
