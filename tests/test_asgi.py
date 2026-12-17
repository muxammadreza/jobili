from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import Mock

import pytest
from starlette.applications import Starlette

import jobili.asgi as asgi_module


@pytest.mark.asyncio
async def test_http_host_enters_application_before_mcp_and_exits_in_reverse(monkeypatch) -> None:
    events: list[str] = []

    @asynccontextmanager
    async def fake_jobili_runtime(_readiness: object) -> AsyncIterator[object]:
        events.append("jobili-enter")
        try:
            yield object()
        finally:
            events.append("jobili-exit")

    @asynccontextmanager
    async def mcp_lifespan(_app: object) -> AsyncIterator[None]:
        events.append("mcp-enter")
        try:
            yield None
        finally:
            events.append("mcp-exit")

    class FakeHttpApp:
        lifespan = staticmethod(mcp_lifespan)

        def __init__(self) -> None:
            self._app = Starlette()

        async def __call__(self, scope, receive, send) -> None:  # type: ignore[no-untyped-def]
            await self._app(scope, receive, send)

    class FakeMcp:
        def http_app(self, **_kwargs: object) -> FakeHttpApp:
            return FakeHttpApp()

    def fake_create_app(**_kwargs: object) -> FakeMcp:
        return FakeMcp()

    monkeypatch.setattr(asgi_module, "jobili_runtime", fake_jobili_runtime)
    monkeypatch.setattr(asgi_module, "create_app", fake_create_app)

    app = asgi_module.create_http_app()
    async with app.router.lifespan_context(app):
        assert events == ["jobili-enter", "mcp-enter"]

    assert events == ["jobili-enter", "mcp-enter", "mcp-exit", "jobili-exit"]


def test_http_host_rejects_stdio_before_constructing_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    create_app = Mock()
    monkeypatch.setattr(asgi_module.fastmcp.settings, "transport", "stdio")
    monkeypatch.setattr(asgi_module, "create_app", create_app)

    with pytest.raises(ValueError, match="stdio"):
        asgi_module.create_http_app()

    create_app.assert_not_called()
