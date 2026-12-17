"""Retrieval strategies, browser-fallback budgets and per-strategy metrics.

Order of preference for every provider operation:

1. ``api``     - a structured JSON/RSS endpoint (WorkBC's API, Eluta's OpenSearch feed).
2. ``http``    - server-rendered HTML over plain HTTP, parsed in Python (Eluta's Ajax detail and
                 ``/search``, Job Bank pages, the ``/direct/i`` redirect).
3. ``browser`` - BrowserOxide rendering, only when the HTTP answer is not a usable page and
                 running the page's JavaScript can plausibly produce one.

A challenge, rate limit or transport failure is a classified provider/route outcome, never a reason
to change engine: rendering a challenged page solves nothing (jobili never solves challenges), so
those outcomes move the operation to another exit instead. Browser fallback is bounded per
operation (``BrowserFallbackBudget``) and by an engine-wide concurrency gate that is independent of
HTTP concurrency, so a burst of unusable HTTP answers can neither loop through renders nor starve
the cold BrowserOxide slots that other work needs.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from enum import StrEnum
from statistics import quantiles


class RetrievalStrategy(StrEnum):
    API = "api"
    HTTP = "http"
    BROWSER = "browser"


class BrowserFallbackBudget:
    """How many renders one provider operation may still make (across all its route attempts)."""

    def __init__(self, allowed: int) -> None:
        self._remaining = max(int(allowed), 0)
        self.used = 0

    @property
    def remaining(self) -> int:
        return self._remaining

    def try_spend(self) -> bool:
        if self._remaining <= 0:
            return False
        self._remaining -= 1
        self.used += 1
        return True


class BrowserFallbackGate:
    """Engine-wide ceiling on concurrent browser fallbacks plus the per-operation budget factory."""

    def __init__(self, *, concurrency: int, per_operation: int, enabled: bool = True) -> None:
        if concurrency < 1:
            raise ValueError("browser fallback concurrency must be positive")
        self._semaphore = asyncio.Semaphore(concurrency)
        self._per_operation = max(int(per_operation), 0)
        self.enabled = enabled
        self._concurrency = concurrency
        self.started = 0
        self.refused = 0

    def budget(self) -> BrowserFallbackBudget:
        return BrowserFallbackBudget(self._per_operation if self.enabled else 0)

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        async with self._semaphore:
            self.started += 1
            yield

    def metrics(self) -> dict[str, int | bool]:
        return {
            "browser_fallback_enabled": self.enabled,
            "browser_fallback_concurrency": self._concurrency,
            "browser_fallback_per_operation": self._per_operation,
            "browser_fallback_started": self.started,
            "browser_fallback_refused": self.refused,
        }


_LATENCY_WINDOW = 512


class RetrievalMetrics:
    """Counts and latency percentiles per (provider, operation, strategy, outcome).

    Process-local and bounded: latencies keep the last ``_LATENCY_WINDOW`` samples per
    (provider, operation, strategy). The ``strategy`` label is the transport that actually served
    the request, so a dashboard shows how much traffic still needs a browser.
    """

    def __init__(self) -> None:
        self._counts: dict[tuple[str, str, str, str], int] = {}
        self._latencies: dict[tuple[str, str, str], deque[float]] = {}

    def record(
        self,
        provider: str,
        operation: str,
        strategy: RetrievalStrategy | str,
        outcome: str,
        *,
        latency_ms: float | None = None,
    ) -> None:
        strategy_value = str(strategy)
        key = (provider, operation, strategy_value, outcome)
        self._counts[key] = self._counts.get(key, 0) + 1
        if latency_ms is not None and outcome == "ok":
            window = self._latencies.setdefault((provider, operation, strategy_value), deque(maxlen=_LATENCY_WINDOW))
            window.append(float(latency_ms))

    def count(self, provider: str, operation: str, strategy: RetrievalStrategy | str, outcome: str) -> int:
        return self._counts.get((provider, operation, str(strategy), outcome), 0)

    def strategy_total(self, strategy: RetrievalStrategy | str, *, provider: str | None = None) -> int:
        wanted = str(strategy)
        return sum(
            count
            for (count_provider, _operation, count_strategy, _outcome), count in self._counts.items()
            if count_strategy == wanted and (provider is None or count_provider == provider)
        )

    def snapshot(self) -> dict[str, object]:
        counts: dict[str, int] = {
            f"{provider}/{operation}/{strategy}/{outcome}": count
            for (provider, operation, strategy, outcome), count in sorted(self._counts.items())
        }
        latency: dict[str, dict[str, float | int]] = {}
        for (provider, operation, strategy), window in sorted(self._latencies.items()):
            samples = list(window)
            if not samples:
                continue
            p50, p95 = _percentiles(samples)
            latency[f"{provider}/{operation}/{strategy}"] = {
                "samples": len(samples),
                "mean_ms": round(sum(samples) / len(samples), 1),
                "p50_ms": round(p50, 1),
                "p95_ms": round(p95, 1),
            }
        return {"counts": counts, "latency": latency}


def _percentiles(samples: list[float]) -> tuple[float, float]:
    if len(samples) == 1:
        return samples[0], samples[0]
    cuts = quantiles(samples, n=100, method="inclusive")
    return cuts[49], cuts[94]
