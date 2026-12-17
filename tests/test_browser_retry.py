from __future__ import annotations

import asyncio

import pytest

from jobili.browser.errors import BrowserFetchError, BrowserTransientError
from jobili.browser.protocol import BrowserResponse
from jobili.browser.retry import BrowserOperation, BrowserRetryPolicy, with_browser_retries


def _response() -> BrowserResponse:
    return BrowserResponse(
        url="https://example.com/",
        final_url="https://example.com/",
        html="ok",
        text="ok",
        title="Example",
        verdict="pass",
        is_challenge=False,
        duration_ms=1.0,
    )


def _policy(*, attempts: int = 3, total_budget: float = 1.0) -> BrowserRetryPolicy:
    return BrowserRetryPolicy(attempts=attempts, initial_seconds=0, max_seconds=0, total_budget_seconds=total_budget)


@pytest.mark.asyncio
async def test_browser_retry_retries_transient_then_succeeds() -> None:
    calls = 0

    async def run(url: str) -> BrowserResponse:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise BrowserTransientError("temporary")
        return _response()

    result = await with_browser_retries(
        BrowserOperation(name="fetch", session_key="unit", url="https://example.com/", run=run),
        _policy(),
    )
    assert result.html == "ok"
    assert calls == 3


@pytest.mark.asyncio
async def test_browser_retry_does_not_retry_non_transient_failure() -> None:
    calls = 0

    async def run(url: str) -> BrowserResponse:
        nonlocal calls
        calls += 1
        raise BrowserFetchError("contract failure")

    with pytest.raises(BrowserFetchError, match="contract failure"):
        await with_browser_retries(
            BrowserOperation(name="fetch", session_key="unit", url="https://example.com/", run=run),
            _policy(),
        )
    assert calls == 1


@pytest.mark.asyncio
async def test_browser_retry_total_budget_covers_queue_or_operation_wait() -> None:
    async def run(url: str) -> BrowserResponse:
        await asyncio.sleep(1)
        return _response()

    with pytest.raises(BrowserTransientError, match="budget exhausted"):
        await with_browser_retries(
            BrowserOperation(name="fetch", session_key="unit", url="https://example.com/", run=run),
            _policy(attempts=1, total_budget=0.01),
        )


@pytest.mark.asyncio
async def test_browser_retry_runs_retry_callback_once_per_retryable_failure() -> None:
    callbacks = 0
    calls = 0

    async def run(url: str) -> BrowserResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise BrowserTransientError("temporary")
        return _response()

    async def on_failure() -> None:
        nonlocal callbacks
        callbacks += 1

    await with_browser_retries(
        BrowserOperation(
            name="fetch",
            session_key="unit",
            url="https://example.com/",
            run=run,
            on_retryable_failure=on_failure,
        ),
        _policy(),
    )
    assert calls == 2
    assert callbacks == 1
