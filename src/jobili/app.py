from __future__ import annotations

import contextlib
import logging
import os
import sys
import threading
import time
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version

import fastmcp
import uvicorn
from fastmcp import FastMCP
from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.server.middleware.error_handling import ErrorHandlingMiddleware
from fastmcp.server.middleware.logging import LoggingMiddleware
from fastmcp.server.middleware.timing import TimingMiddleware

from jobili.config import settings
from jobili.lifecycle import RuntimeReference, create_app_lifespan, tool_call_activity
from jobili.runtime import ServiceReadiness
from jobili.tool_descriptors import (
    APP_NAME,
    APP_VERSION_FALLBACK,
    MCP_SERVER_NAME,
    SERVER_INSTRUCTIONS,
)
from jobili.tools.browse_page import browse_page
from jobili.tools.get_job_detail import get_job_detail
from jobili.tools.search_jobs import search_jobs

log = logging.getLogger(__name__)


class ToolActivityMiddleware(Middleware):
    async def on_call_tool(self, context: MiddlewareContext, call_next):  # type: ignore[no-untyped-def]
        tool_call_activity.started()
        try:
            return await call_next(context)
        finally:
            tool_call_activity.finished()


def app_version() -> str:
    try:
        return str(package_version(APP_NAME))
    except PackageNotFoundError:
        return APP_VERSION_FALLBACK


def create_app(
    *,
    readiness: ServiceReadiness | None = None,
    runtime_reference: RuntimeReference | None = None,
) -> FastMCP:
    readiness = readiness or ServiceReadiness()
    app = FastMCP(
        MCP_SERVER_NAME,
        version=app_version(),
        instructions=SERVER_INSTRUCTIONS,
        lifespan=create_app_lifespan(readiness, runtime_reference),
        tools=[search_jobs, get_job_detail, browse_page],
        mask_error_details=True,
        middleware=[
            ErrorHandlingMiddleware(include_traceback=settings.jobili_log_tracebacks),
            TimingMiddleware(logger=log),
            LoggingMiddleware(
                logger=log,
                include_payloads=settings.jobili_fastmcp_log_payloads,
                include_payload_length=True,
                max_payload_length=2000,
            ),
            ToolActivityMiddleware(),
        ],
    )

    return app


def run() -> None:
    transport = fastmcp.settings.transport
    if transport == "stdio":
        create_app().run()
        return

    from jobili.asgi import create_http_app

    http_app = create_http_app()
    try:
        uvicorn.run(
            http_app,
            host=fastmcp.settings.host,
            port=fastmcp.settings.port,
            log_level=fastmcp.settings.log_level,
            lifespan="on",
        )
    except KeyboardInterrupt:
        _exit_if_native_work_is_stuck(130)
        raise
    _exit_if_native_work_is_stuck(0)


_NATIVE_WORKER_THREAD_PREFIX = "AnyIO worker thread"


def _exit_if_native_work_is_stuck(exit_code: int, *, grace_seconds: float = 3.0) -> None:
    """Do not let a wedged native BrowserOxide call keep the process alive after shutdown.

    Native browser work runs on non-daemon AnyIO worker threads with ``abandon_on_cancel=False``.
    The runtime has already retired egress, closed the browser and the store; if a native call is
    still parked after a short grace period, interpreter exit would join that thread forever.
    """
    deadline = time.monotonic() + max(grace_seconds, 0.0)
    for thread in _native_worker_threads():
        thread.join(max(deadline - time.monotonic(), 0.0))
    stuck = [thread.name for thread in _native_worker_threads() if thread.is_alive()]
    if not stuck:
        return
    log.warning(
        "jobili exiting with native browser work still running",
        extra={"stuck_thread_count": len(stuck)},
    )
    logging.shutdown()
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.flush()
    os._exit(exit_code)


def _native_worker_threads() -> list[threading.Thread]:
    current = threading.current_thread()
    return [
        thread
        for thread in threading.enumerate()
        if thread is not current
        and not thread.daemon
        and thread.is_alive()
        and thread.name.startswith(_NATIVE_WORKER_THREAD_PREFIX)
    ]
