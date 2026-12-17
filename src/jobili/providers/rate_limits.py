from __future__ import annotations

import aiolimiter


def make_limiter(calls: int, period_seconds: float) -> aiolimiter.AsyncLimiter:
    return aiolimiter.AsyncLimiter(calls, period_seconds)

