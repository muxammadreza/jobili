from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import uuid4

from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_none, wait_random_exponential

from .errors import BrowserTransientError
from .protocol import BrowserResponse
from .urls import origin_url

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BrowserRetryPolicy:
    attempts: int
    initial_seconds: float
    max_seconds: float
    total_budget_seconds: float


@dataclass(frozen=True)
class BrowserOperation:
    name: str
    session_key: str
    url: str
    run: Callable[[str], Awaitable[BrowserResponse]]
    on_retryable_failure: Callable[[], Awaitable[None]] | None = None


@dataclass(frozen=True)
class BrowserAttemptLog:
    operation: BrowserOperation
    operation_id: str
    origin: str
    started_at: float
    attempt_started_at: float
    attempt_number: int


async def with_browser_retries(operation: BrowserOperation, policy: BrowserRetryPolicy) -> BrowserResponse:
    operation_id = uuid4().hex[:12]
    origin = origin_url(operation.url)
    started_at = time.monotonic()
    _log_operation_start(operation, operation_id, origin)

    wait = (
        wait_random_exponential(multiplier=policy.initial_seconds, max=policy.max_seconds)
        if policy.initial_seconds > 0 and policy.max_seconds > 0
        else wait_none()
    )
    retrying = AsyncRetrying(
        retry=retry_if_exception_type(BrowserTransientError),
        stop=stop_after_attempt(max(policy.attempts, 1)),
        wait=wait,
        reraise=True,
    )

    try:
        async with asyncio.timeout(policy.total_budget_seconds):
            async for attempt in retrying:
                attempt_number = attempt.retry_state.attempt_number
                attempt_log = BrowserAttemptLog(
                    operation,
                    operation_id,
                    origin,
                    started_at,
                    time.monotonic(),
                    attempt_number,
                )
                with attempt:
                    result = await operation.run(operation.url)
                    _log_operation_success(attempt_log, result)
                    return result

                outcome = attempt.retry_state.outcome
                if outcome is not None and outcome.failed:
                    exc = outcome.exception()
                    if isinstance(exc, BrowserTransientError):
                        _log_retryable_failure(attempt_log, exc)
                        if operation.on_retryable_failure is not None:
                            await operation.on_retryable_failure()
    except TimeoutError as exc:
        raise BrowserTransientError(f"BrowserOxide total operation budget exhausted for {origin}") from exc

    raise BrowserTransientError(f"BrowserOxide operation failed for {origin}")


def _log_operation_start(operation: BrowserOperation, operation_id: str, origin: str) -> None:
    log.info(
        "browser_operation_start",
        extra={
            "browser_engine": "browser_oxide",
            "operation_id": operation_id,
            "operation": operation.name,
            "session_key": operation.session_key,
            "origin_url": origin,
        },
    )


def _log_operation_success(attempt: BrowserAttemptLog, result: BrowserResponse) -> None:
    log.info(
        "browser_operation_success",
        extra={
            "browser_engine": "browser_oxide",
            "operation_id": attempt.operation_id,
            "operation": attempt.operation.name,
            "session_key": attempt.operation.session_key,
            "origin_url": attempt.origin,
            "attempt": attempt.attempt_number,
            "duration_ms": round((time.monotonic() - attempt.started_at) * 1000, 2),
            "attempt_duration_ms": round((time.monotonic() - attempt.attempt_started_at) * 1000, 2),
            "result_chars": len(result.html or result.final_url),
            "verdict": result.verdict,
        },
    )


def _log_retryable_failure(attempt: BrowserAttemptLog, exc: BrowserTransientError) -> None:
    log.warning(
        "browser_operation_retryable_failure",
        extra={
            "browser_engine": "browser_oxide",
            "operation_id": attempt.operation_id,
            "operation": attempt.operation.name,
            "session_key": attempt.operation.session_key,
            "origin_url": attempt.origin,
            "attempt": attempt.attempt_number,
            "attempt_duration_ms": round((time.monotonic() - attempt.attempt_started_at) * 1000, 2),
            "error": str(exc)[:500],
        },
    )
