from __future__ import annotations


class BrowserFetchError(RuntimeError):
    """Base exception for native browser-backed fetch failures."""


class BrowserTransientError(BrowserFetchError):
    """Retryable native BrowserOxide navigation failure."""


class BrowserBudgetExhaustedError(BrowserTransientError):
    """The attempt budget ran out before the navigation produced a page.

    Our own deadline, not a verdict about the route: a slow exit and a saturated local
    engine look the same from here.
    """


class BrowserAdmissionTimeoutError(BrowserBudgetExhaustedError):
    """The attempt budget ran out waiting for a local browser slot; the route was never used."""
