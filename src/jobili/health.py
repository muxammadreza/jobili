from __future__ import annotations

import asyncio
import logging
import os
from typing import Final

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from jobili.runtime import ServiceReadiness
from jobili.storage.store import configured_store_path, get_store

log = logging.getLogger(__name__)

READINESS_TIMEOUT_SECONDS: Final = 2


def create_health_routes(readiness_state: ServiceReadiness) -> tuple[Route, Route]:
    """Create sanitized process liveness and application readiness routes."""

    async def liveness(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def readiness(_request: Request) -> JSONResponse:
        try:
            if not readiness_state.ready:
                return JSONResponse({"status": "unavailable"}, status_code=503)
            async with asyncio.timeout(READINESS_TIMEOUT_SECONDS):
                await get_store()

            data_directory = configured_store_path().parent
            if not data_directory.is_dir() or not os.access(data_directory, os.W_OK):
                log.warning("readiness check unavailable")
                return JSONResponse({"status": "unavailable"}, status_code=503)
        except Exception:
            log.warning("readiness check unavailable")
            return JSONResponse({"status": "unavailable"}, status_code=503)

        return JSONResponse(
            {"status": "ready", "provider_capacity": readiness_state.diagnostics()}
        )

    return (
        Route("/health/live", liveness, methods=["GET"], include_in_schema=False),
        Route("/health/ready", readiness, methods=["GET"], include_in_schema=False),
    )
