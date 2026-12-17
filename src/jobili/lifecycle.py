from __future__ import annotations

import asyncio
import logging
import os
import signal
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, cast

from fastmcp import Context, FastMCP
from fastmcp.dependencies import CurrentContext
from fastmcp.server.lifespan import Lifespan, lifespan

from jobili.config import settings
from jobili.runtime import JobiliRuntime, ServiceReadiness, jobili_runtime

log = logging.getLogger(__name__)


class ToolCallActivity:
    def __init__(self) -> None:
        self.last_activity = time.monotonic()
        self.in_flight = 0

    def started(self) -> None:
        self.in_flight += 1
        self.last_activity = time.monotonic()

    def finished(self) -> None:
        self.in_flight = max(0, self.in_flight - 1)
        self.last_activity = time.monotonic()


tool_call_activity = ToolCallActivity()


async def _idle_shutdown_watchdog(runtime: JobiliRuntime) -> None:
    del runtime
    idle_seconds = settings.jobili_idle_shutdown_s
    if idle_seconds is None or idle_seconds <= 0:
        return
    while True:
        await asyncio.sleep(min(1.0, max(idle_seconds / 4, 0.05)))
        if tool_call_activity.in_flight == 0 and time.monotonic() - tool_call_activity.last_activity >= idle_seconds:
            log.info("idle shutdown triggered", extra={"idle_seconds": idle_seconds})
            os.kill(os.getpid(), signal.SIGTERM)
            return


@dataclass(slots=True)
class RuntimeReference:
    runtime: JobiliRuntime | None = None


def get_app_runtime(ctx: Context = CurrentContext()) -> JobiliRuntime:
    return cast(JobiliRuntime, ctx.lifespan_context["runtime"])


def create_app_lifespan(
    readiness: ServiceReadiness,
    runtime_reference: RuntimeReference | None = None,
) -> Lifespan:
    @lifespan
    async def app_lifespan(_server: FastMCP) -> AsyncIterator[dict[str, Any]]:
        if runtime_reference is not None:
            runtime = runtime_reference.runtime
            if runtime is None:
                raise RuntimeError("Jobili runtime is not initialized")
            if settings.jobili_idle_shutdown_s is not None and settings.jobili_idle_shutdown_s > 0:
                tool_call_activity.last_activity = time.monotonic()
                runtime.background_tasks.create_task(
                    _idle_shutdown_watchdog(runtime), name="idle-shutdown-watchdog"
                )
            yield {"runtime": runtime}
            return

        async with jobili_runtime(readiness) as runtime:
            if settings.jobili_idle_shutdown_s is not None and settings.jobili_idle_shutdown_s > 0:
                tool_call_activity.last_activity = time.monotonic()
                runtime.background_tasks.create_task(
                    _idle_shutdown_watchdog(runtime), name="idle-shutdown-watchdog"
                )
            yield {"runtime": runtime}

    return app_lifespan
