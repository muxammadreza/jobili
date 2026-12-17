from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, suppress
from typing import Any, Protocol, cast

import anyio
from browser_oxide import Browser, Profile, RouteSession

from jobili.config import settings
from jobili.proxy import ProxyEndpoint
from jobili.retrieval.sessions import RouteSessionIdentity, RouteSessionRegistry

from .constants import BROWSER_OXIDE_INCOMPLETE_VERDICTS
from .errors import (
    BrowserAdmissionTimeoutError,
    BrowserBudgetExhaustedError,
    BrowserFetchError,
    BrowserTransientError,
)
from .profile import BrowserProfileMaterializer
from .protocol import BrowserRedirectResponse, BrowserResponse, BrowserRouteSession
from .retry import BrowserOperation, BrowserRetryPolicy, with_browser_retries
from .urls import origin_url

log = logging.getLogger(__name__)

# Engine-side headroom under an attempt budget for the page snapshot and thread handoff.
_ENGINE_BUDGET_MARGIN_MS = 2500


def _consume_current_task_cancellation() -> bool:
    """Clear cancellation state while native cleanup is intentionally shielded."""

    current = asyncio.current_task()
    if current is None:
        return False
    pending = current.cancelling()
    if pending <= 0:
        return False
    for _ in range(pending):
        current.uncancel()
    return True


async def _await_native_completion[T](task: asyncio.Task[T]) -> T:
    """Drain native work before surfacing caller cancellation."""

    cancellation_requested = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            if task.done() or not _consume_current_task_cancellation():
                raise
            cancellation_requested = True
        except Exception:
            if cancellation_requested:
                raise asyncio.CancelledError from None
            raise
    if cancellation_requested:
        raise asyncio.CancelledError
    return result


class _StartGate:
    """Lets a caller that gave up withdraw native work still queued for a worker slot.

    Work already running is never interrupted: the native task is drained to completion. Work that
    has not started is withdrawn and its task cancelled, which leaves anyio's slot queue at once;
    without that, an attempt queued behind busy cold slots outlived its budget by the whole wait.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started = False
        self._withdrawn = False

    def start(self) -> None:
        """Called by the worker thread before any native work."""
        with self._lock:
            if self._withdrawn:
                raise BrowserAdmissionTimeoutError("BrowserOxide attempt withdrawn before a cold slot freed")
            self._started = True

    def withdraw(self) -> bool:
        with self._lock:
            if self._started:
                return False
            self._withdrawn = True
            return True


async def _await_native_completion_with_timeout[T](
    task: asyncio.Task[T],
    timeout_seconds: float,
    gate: _StartGate | None = None,
) -> T:
    """Record timeout/cancellation but do not return before native completion.

    With a ``gate``, work that has not started when the budget ends or the caller cancels is
    withdrawn instead of waited for.
    """

    deadline = asyncio.get_running_loop().time() + max(timeout_seconds, 0.0)
    cancellation_requested = False
    timed_out = False
    while not task.done():
        wait_timeout = None if timed_out else max(deadline - asyncio.get_running_loop().time(), 0.0)
        if wait_timeout == 0.0:
            timed_out = True
            _withdraw_unstarted(task, gate)
            continue
        try:
            done, _ = await asyncio.wait({task}, timeout=wait_timeout)
        except asyncio.CancelledError:
            if task.done() or not _consume_current_task_cancellation():
                raise
            cancellation_requested = True
            _withdraw_unstarted(task, gate)
            continue
        if task not in done:
            timed_out = True
            _withdraw_unstarted(task, gate)

    if cancellation_requested:
        with suppress(BaseException):
            task.result()
        raise asyncio.CancelledError
    if timed_out:
        with suppress(BaseException):
            task.result()
        raise TimeoutError
    return task.result()


def _withdraw_unstarted(task: asyncio.Task[Any], gate: _StartGate | None) -> None:
    # Cancelling is safe only before the worker started: a cancelled anyio task abandons a running
    # thread and frees its slot while the engine still runs.
    if gate is not None and gate.withdraw():
        task.cancel()


def _engine_budget_ms(budget_seconds: float) -> int:
    # The engine returns the page it has at its deadline; ending it before this attempt's
    # budget leaves time to build the snapshot, so a slow or challenged page comes back
    # with its verdict instead of as an exhausted attempt.
    return max(int(budget_seconds * 1000) - _ENGINE_BUDGET_MARGIN_MS, 1000)


class _NativePage(Protocol):
    url: str
    title: str
    html: str
    text: str
    verdict: str
    is_challenge: bool
    def query_text(self, selector: str) -> str | None: ...


class _NativeBrowser(Protocol):
    def __enter__(self) -> _NativeBrowser: ...
    def __exit__(self, exc_type: object, exc: object, tb: object) -> object: ...
    def navigate(self, url: str, max_iterations: int = 5, budget_ms: int | None = None) -> _NativePage: ...


class _NativeProfileType(Protocol):
    @staticmethod
    def from_file(path: str) -> object: ...


class _NativeRedirect(Protocol):
    url: str
    status: int


class _NativeHttpSnapshot(Protocol):
    url: str
    status: int
    html: str


class _NativeRouteSession(Protocol):
    def fetch(self, url: str, max_redirects: int = 10) -> _NativeHttpSnapshot: ...

    def navigate_warm(self, url: str) -> _NativePage: ...

    def resolve_redirect(self, url: str, max_redirects: int = 10) -> _NativeRedirect: ...

    def close(self) -> None: ...


BrowserFactory = Callable[..., _NativeBrowser]
RouteSessionFactory = Callable[..., _NativeRouteSession]


class _BrowserOxideRouteSession:
    def __init__(
        self,
        native: _NativeRouteSession,
        *,
        limiter: anyio.CapacityLimiter,
    ) -> None:
        self._native = native
        self._limiter = limiter
        self._closed = False
        self._close_task: asyncio.Task[None] | None = None

    async def fetch_response(self, url: str, *, max_redirects: int = 10) -> BrowserResponse:
        started = time.monotonic()
        try:
            native_task = asyncio.create_task(
                anyio.to_thread.run_sync(
                    self._fetch_sync,
                    url,
                    max_redirects,
                    abandon_on_cancel=False,
                    limiter=self._limiter,
                )
            )
            result = await _await_native_completion(native_task)
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            raise BrowserTransientError(f"BrowserOxide native HTTP fetch timed out for {origin_url(url)}") from None
        except Exception:
            raise BrowserTransientError(f"BrowserOxide native HTTP fetch failed for {origin_url(url)}") from None
        return BrowserResponse(
            url=url,
            final_url=str(result.url or url),
            html=str(result.html or ""),
            text="",
            title="",
            verdict="",
            is_challenge=False,
            duration_ms=(time.monotonic() - started) * 1000,
            status=int(result.status),
            strategy="browser-http",
        )

    def _fetch_sync(self, url: str, max_redirects: int) -> _NativeHttpSnapshot:
        return self._native.fetch(url, max_redirects)

    async def navigate_warm_response(self, url: str) -> BrowserResponse:
        started = time.monotonic()
        try:
            native_task = asyncio.create_task(
                anyio.to_thread.run_sync(
                    self._native.navigate_warm,
                    url,
                    abandon_on_cancel=False,
                    limiter=self._limiter,
                )
            )
            page = await _await_native_completion(native_task)
        except asyncio.CancelledError:
            raise
        except Exception:
            raise BrowserTransientError(f"BrowserOxide warm navigation failed for {origin_url(url)}") from None
        return BrowserResponse(
            url=url,
            final_url=str(page.url or url),
            html=str(page.html or ""),
            text=str(page.text or ""),
            title=str(page.title or ""),
            verdict=str(page.verdict or ""),
            is_challenge=bool(page.is_challenge),
            duration_ms=(time.monotonic() - started) * 1000,
        )

    async def resolve_redirect(self, url: str, *, max_redirects: int = 10) -> BrowserRedirectResponse:
        started = time.monotonic()
        try:
            native_task = asyncio.create_task(
                anyio.to_thread.run_sync(
                    self._resolve_redirect_sync,
                    url,
                    max_redirects,
                    abandon_on_cancel=False,
                    limiter=self._limiter,
                )
            )
            result = await _await_native_completion(native_task)
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            raise BrowserTransientError(f"BrowserOxide redirect resolution timed out for {origin_url(url)}") from None
        except Exception:
            raise BrowserTransientError(f"BrowserOxide redirect resolution failed for {origin_url(url)}") from None
        return BrowserRedirectResponse(
            final_url=str(result.url),
            status=int(result.status),
            duration_ms=(time.monotonic() - started) * 1000,
        )

    def _resolve_redirect_sync(self, url: str, max_redirects: int) -> _NativeRedirect:
        return self._native.resolve_redirect(url, max_redirects)

    async def close(self) -> None:
        if self._close_task is None:
            self._closed = True
            self._close_task = asyncio.create_task(
                anyio.to_thread.run_sync(
                    self._native.close,
                    abandon_on_cancel=False,
                    limiter=self._limiter,
                )
            )
        await _await_native_completion(self._close_task)


class BrowserOxideClient:
    """BrowserOxide boundary for cold admission and route-affine warm serving."""

    def __init__(
        self,
        *,
        browser_factory: BrowserFactory | None = None,
        route_session_factory: RouteSessionFactory | None = None,
        profile_type: _NativeProfileType | None = None,
        profile_materializer: BrowserProfileMaterializer | None = None,
    ) -> None:
        self._browser_factory = browser_factory or cast(BrowserFactory, Browser)
        self._route_session_factory = route_session_factory or cast(RouteSessionFactory, RouteSession)
        self._profile_type = profile_type or cast(_NativeProfileType, Profile)
        self._profile_materializer = profile_materializer or BrowserProfileMaterializer()
        self._cold_concurrency = max(settings.jobili_browser_oxide_concurrency, 1)
        self._route_concurrency = max(settings.jobili_browser_oxide_route_concurrency, 1)
        self._cold_worker_limiter = anyio.CapacityLimiter(self._cold_concurrency)
        self._route_worker_limiter = anyio.CapacityLimiter(self._route_concurrency)
        self._route_sessions: RouteSessionRegistry[_BrowserOxideRouteSession] = RouteSessionRegistry(
            limit=settings.jobili_browser_oxide_warm_route_limit,
            create_session=self._create_route_session,
            identity_for=self._route_session_identity,
            name="BrowserOxide route session",
        )
        self._closed = False
        self._close_task: asyncio.Task[None] | None = None
        self._native_tasks: set[asyncio.Task[BrowserResponse]] = set()
        self._completed = 0
        self._failed = 0

    async def close(self) -> None:
        if self._close_task is None:
            self._closed = True
            self._close_task = asyncio.create_task(self._close_impl())
        await _await_native_completion(self._close_task)

    async def _close_impl(self) -> None:
        pending_native = tuple(self._native_tasks)
        if pending_native:
            await asyncio.gather(*pending_native, return_exceptions=True)
        await self._route_sessions.close()

    def route_session(self, route: ProxyEndpoint) -> AbstractAsyncContextManager[BrowserRouteSession]:
        if self._closed:
            raise BrowserTransientError("BrowserOxide client is closed")
        return self._route_sessions.acquire(route)

    async def retire_route_session(self, route_id: str) -> None:
        await self._route_sessions.retire_route(route_id)

    async def reset_session(self) -> None:
        # BrowserOxide process-shared state is disabled once during startup;
        # there is no per-client native session object to reset here.
        return None

    def metrics(self) -> dict[str, int]:
        cold = self._cold_worker_limiter.statistics()
        route = self._route_worker_limiter.statistics()
        return {
            "active": cold.borrowed_tokens + route.borrowed_tokens,
            "waiting": cold.tasks_waiting + route.tasks_waiting,
            "completed": self._completed,
            "failed": self._failed,
            "concurrency": self._cold_concurrency + self._route_concurrency,
            "cold_active": cold.borrowed_tokens,
            "cold_waiting": cold.tasks_waiting,
            "cold_concurrency": self._cold_concurrency,
            "route_active": route.borrowed_tokens,
            "route_waiting": route.tasks_waiting,
            "route_concurrency": self._route_concurrency,
            **self._route_sessions.metrics(),
        }

    def _route_session_identity(self, route: ProxyEndpoint) -> RouteSessionIdentity:
        return RouteSessionIdentity.from_route(route, profile_digest=self._profile_materializer.profile_identity())

    async def _create_route_session(self, route: ProxyEndpoint) -> _BrowserOxideRouteSession:
        profile = self._profile_materializer.load_native_profile(self._profile_type, route.url)
        native = await anyio.to_thread.run_sync(
            self._create_native_route_session_sync,
            profile,
            abandon_on_cancel=False,
            limiter=self._route_worker_limiter,
        )
        return _BrowserOxideRouteSession(native, limiter=self._route_worker_limiter)

    def _create_native_route_session_sync(self, profile: object) -> _NativeRouteSession:
        return self._route_session_factory(
            profile=profile,
            pool_size=1,
            connect_timeout_ms=max(
                1,
                round(settings.jobili_browser_oxide_route_connect_timeout_seconds * 1000),
            ),
            request_timeout_ms=max(
                1,
                round(settings.jobili_browser_oxide_route_request_timeout_seconds * 1000),
            ),
        )

    async def navigate_response(
        self,
        url: str,
        *,
        session_key: str = "jobili_navigate",
        route: ProxyEndpoint,
        max_iterations: int | None = None,
        attempt_budget_seconds: float | None = None,
        selector: str | None = None,
    ) -> BrowserResponse:
        del session_key
        return await self._navigate_once(url, route, max_iterations, attempt_budget_seconds, selector)

    async def fetch_text(
        self,
        url: str,
        *,
        session_key: str = "jobili_fetch",
        route: ProxyEndpoint,
    ) -> str:
        response = await self.navigate_response(url, session_key=session_key, route=route)
        response = _validated_response(response)
        if response.html:
            return response.html
        raise BrowserFetchError(f"BrowserOxide navigation did not return page html for {origin_url(url)}")

    async def navigate_diagnostic_direct(
        self,
        url: str,
        *,
        session_key: str = "jobili_diagnostic",
        max_iterations: int | None = None,
        attempt_budget_seconds: float | None = None,
    ) -> BrowserResponse:
        return await self._with_retries(
            "navigate_diagnostic_direct",
            session_key,
            lambda request_url: self._navigate_diagnostic_direct_once(
                request_url, max_iterations, attempt_budget_seconds
            ),
            url,
        )

    async def fetch_text_diagnostic_direct(self, url: str, *, session_key: str = "jobili_diagnostic_fetch") -> str:
        response = _validated_response(await self.navigate_diagnostic_direct(url, session_key=session_key))
        if response.html:
            return response.html
        raise BrowserFetchError(f"BrowserOxide navigation did not return page html for {origin_url(url)}")

    async def _navigate_diagnostic_direct_once(
        self,
        url: str,
        max_iterations: int | None,
        attempt_budget_seconds: float | None,
    ) -> BrowserResponse:
        if self._closed:
            raise BrowserTransientError("BrowserOxide client is closed")
        native_task = asyncio.create_task(
            anyio.to_thread.run_sync(
                self._navigate_diagnostic_direct_sync,
                url,
                max_iterations,
                limiter=self._cold_worker_limiter,
            )
        )
        self._track_native_task(native_task)
        try:
            response = await _await_native_completion_with_timeout(
                native_task,
                settings.jobili_browser_attempt_budget_seconds
                if attempt_budget_seconds is None
                else attempt_budget_seconds,
            )
        except TimeoutError as exc:
            self._failed += 1
            raise BrowserTransientError(f"BrowserOxide diagnostic budget exhausted for {origin_url(url)}") from exc
        self._completed += 1
        return response

    async def _navigate_once(
        self,
        url: str,
        route: ProxyEndpoint,
        max_iterations: int | None,
        attempt_budget_seconds: float | None = None,
        selector: str | None = None,
    ) -> BrowserResponse:
        if self._closed:
            raise BrowserTransientError("BrowserOxide client is closed")
        budget_seconds = (
            settings.jobili_browser_attempt_budget_seconds if attempt_budget_seconds is None else attempt_budget_seconds
        )
        # The budget covers the wait for a cold slot too: the engine gets what is left of it
        # when the worker starts, so a queued attempt cannot overrun the caller's budget.
        deadline = time.monotonic() + budget_seconds
        gate = _StartGate()
        native_task = asyncio.create_task(
            anyio.to_thread.run_sync(
                self._navigate_cold_sync,
                url,
                route,
                max_iterations,
                selector,
                deadline,
                gate,
                limiter=self._cold_worker_limiter,
            )
        )
        self._track_native_task(native_task)
        try:
            response = await _await_native_completion_with_timeout(native_task, budget_seconds, gate)
        except asyncio.CancelledError:
            raise
        except TimeoutError as exc:
            self._failed += 1
            if native_task.cancelled() or isinstance(native_task.exception(), BrowserAdmissionTimeoutError):
                raise BrowserAdmissionTimeoutError(
                    f"BrowserOxide cold slot not available within the attempt budget for {origin_url(url)}"
                ) from None
            raise BrowserBudgetExhaustedError(f"BrowserOxide attempt budget exhausted for {origin_url(url)}") from exc
        except BrowserTransientError:
            self._failed += 1
            raise
        except Exception as exc:
            self._failed += 1
            raise BrowserTransientError(f"BrowserOxide native navigation failed for {origin_url(url)}: {exc}") from exc
        self._completed += 1
        return response

    def _track_native_task(self, task: asyncio.Task[BrowserResponse]) -> None:
        self._native_tasks.add(task)

        def finished(completed: asyncio.Task[BrowserResponse]) -> None:
            self._native_tasks.discard(completed)
            if completed.cancelled():
                return
            try:
                completed.exception()
            except BaseException:
                # The owning request already received cancellation/timeout. This callback
                # only prevents a late native error from becoming an unobserved task.
                return

        task.add_done_callback(finished)

    def _navigate_cold_sync(
        self,
        url: str,
        route: ProxyEndpoint,
        max_iterations: int | None = None,
        selector: str | None = None,
        deadline: float | None = None,
        gate: _StartGate | None = None,
    ) -> BrowserResponse:
        if gate is not None:
            gate.start()
        budget_ms: int | None = None
        if deadline is not None:
            remaining_ms = (deadline - time.monotonic()) * 1000
            if remaining_ms <= 0:
                # The whole budget went on waiting for this slot; starting now could only overrun it.
                raise BrowserAdmissionTimeoutError(
                    f"BrowserOxide cold slot not available within the attempt budget for {origin_url(url)}"
                )
            budget_ms = _engine_budget_ms(remaining_ms / 1000)
        profile = self._profile_materializer.load_native_profile(
            self._profile_type,
            route.url,
        )
        started = time.monotonic()
        with self._browser_factory(profile=profile) as browser:
            page = browser.navigate(
                url,
                max_iterations=(
                    settings.jobili_browser_oxide_max_iterations if max_iterations is None else max_iterations
                ),
                budget_ms=budget_ms,
            )
            return BrowserResponse(
                url=url,
                final_url=str(page.url or url),
                html=str(page.html or ""),
                text=str(page.text or ""),
                title=str(page.title or ""),
                verdict=str(page.verdict or ""),
                is_challenge=bool(page.is_challenge),
                duration_ms=(time.monotonic() - started) * 1000,
                selected_text=page.query_text(selector) if selector else None,
            )

    def _navigate_diagnostic_direct_sync(self, url: str, max_iterations: int | None = None) -> BrowserResponse:
        profile = self._profile_materializer.load_native_profile(self._profile_type, None)
        started = time.monotonic()
        with self._browser_factory(profile=profile) as browser:
            page = browser.navigate(
                url,
                max_iterations=(
                    settings.jobili_browser_oxide_max_iterations if max_iterations is None else max_iterations
                ),
            )
            return BrowserResponse(
                url=url,
                final_url=str(page.url or url),
                html=str(page.html or ""),
                text=str(page.text or ""),
                title=str(page.title or ""),
                verdict=str(page.verdict or ""),
                is_challenge=bool(page.is_challenge),
                duration_ms=(time.monotonic() - started) * 1000,
            )

    async def _with_retries(
        self,
        operation_name: str,
        session_key: str,
        operation: Callable[[str], Any],
        url: str,
    ) -> BrowserResponse:
        return await with_browser_retries(
            BrowserOperation(
                name=operation_name,
                session_key=session_key,
                url=url,
                run=operation,
            ),
            BrowserRetryPolicy(
                attempts=settings.jobili_browser_hot_path_retry_attempts,
                initial_seconds=settings.jobili_browser_oxide_retry_initial_seconds,
                max_seconds=settings.jobili_browser_oxide_retry_max_seconds,
                total_budget_seconds=settings.jobili_browser_attempt_budget_seconds
                * max(settings.jobili_browser_hot_path_retry_attempts, 1),
            ),
        )


def _validated_response(response: BrowserResponse) -> BrowserResponse:
    if settings.jobili_browser_oxide_raise_on_challenge and response.is_challenge:
        raise BrowserTransientError(
            f"BrowserOxide challenge verdict for {origin_url(response.url)}: {response.verdict}"
        )
    if settings.jobili_browser_oxide_retry_on_incomplete and response.verdict in BROWSER_OXIDE_INCOMPLETE_VERDICTS:
        raise BrowserTransientError(
            f"BrowserOxide incomplete verdict for {origin_url(response.url)}: {response.verdict}"
        )
    return response
