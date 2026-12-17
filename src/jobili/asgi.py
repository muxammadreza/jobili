from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import fastmcp
from fastmcp.utilities.lifespan import combine_lifespans
from starlette.applications import Starlette
from starlette.routing import Mount

from jobili.app import create_app
from jobili.health import create_health_routes
from jobili.lifecycle import RuntimeReference
from jobili.runtime import ServiceReadiness, jobili_runtime


def create_http_app(*, readiness: ServiceReadiness | None = None) -> Starlette:
    transport = fastmcp.settings.transport
    if transport == "stdio":
        raise ValueError("HTTP application cannot be created with the stdio transport")

    readiness_state = readiness or ServiceReadiness()
    runtime_reference = RuntimeReference()
    mcp = create_app(readiness=readiness_state, runtime_reference=runtime_reference)
    mcp_app = mcp.http_app(transport=transport, path="/")

    @asynccontextmanager
    async def host_lifespan(_app: Starlette) -> AsyncIterator[dict[str, object]]:
        async with jobili_runtime(readiness_state) as runtime:
            runtime_reference.runtime = runtime
            try:
                yield {"runtime": runtime}
            finally:
                runtime_reference.runtime = None

    return Starlette(
        routes=[*create_health_routes(readiness_state), Mount("/mcp", app=mcp_app)],
        lifespan=combine_lifespans(host_lifespan, mcp_app.lifespan),
    )
