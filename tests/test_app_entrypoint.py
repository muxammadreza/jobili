from __future__ import annotations

from unittest.mock import Mock

import fastmcp
import uvicorn
from fastmcp import FastMCP

import jobili.asgi as asgi_module
from jobili.app import run


def test_http_entrypoint_runs_fastmcp_asgi_app_under_uvicorn(monkeypatch) -> None:
    monkeypatch.setattr(fastmcp.settings, "transport", "http")
    fastmcp_run = Mock()
    uvicorn_run = Mock()
    direct_mcp_factory = Mock(wraps=asgi_module.create_app)
    monkeypatch.setattr(FastMCP, "run", fastmcp_run)
    monkeypatch.setattr(uvicorn, "run", uvicorn_run)
    monkeypatch.setattr(asgi_module, "create_app", direct_mcp_factory)

    run()

    fastmcp_run.assert_not_called()
    assert direct_mcp_factory.call_count == 1
    uvicorn_run.assert_called_once()
    asgi_app = uvicorn_run.call_args.args[0]
    kwargs = uvicorn_run.call_args.kwargs
    assert {getattr(route, "path", None) for route in asgi_app.routes} >= {
        "/health/live",
        "/health/ready",
        "/mcp",
    }
    assert kwargs["host"] == fastmcp.settings.host
    assert kwargs["port"] == fastmcp.settings.port
    assert kwargs["log_level"] == fastmcp.settings.log_level
    assert kwargs["lifespan"] == "on"


def test_stdio_entrypoint_remains_owned_by_fastmcp(monkeypatch) -> None:
    monkeypatch.setattr(fastmcp.settings, "transport", "stdio")
    fastmcp_run = Mock()
    uvicorn_run = Mock()
    monkeypatch.setattr(FastMCP, "run", fastmcp_run)
    monkeypatch.setattr(uvicorn, "run", uvicorn_run)

    run()

    fastmcp_run.assert_called_once_with()
    uvicorn_run.assert_not_called()
