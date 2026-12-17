from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import httpx
import pytest

import jobili.health as health
from jobili.config import settings
from jobili.runtime import ServiceReadiness
from jobili.storage.store import close_store


@pytest.fixture(autouse=True)
async def reset_store() -> None:
    await close_store()
    yield
    await close_store()


async def request(method: str, path: str, *, readiness: ServiceReadiness | None = None) -> httpx.Response:
    from jobili.asgi import create_http_app

    app = create_http_app(readiness=readiness)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        return await client.request(method, path)


@pytest.mark.asyncio
async def test_liveness_returns_exact_sanitized_success() -> None:
    response = await request("GET", "/health/live")

    assert response.status_code == 200
    assert response.content == b'{"status":"ok"}'


@pytest.mark.asyncio
async def test_readiness_checks_json_store_and_writable_data_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(settings, "jobili_data_path", tmp_path / "data" / "jobili.json")

    readiness = ServiceReadiness()
    readiness.mark_ready()
    response = await request("GET", "/health/ready", readiness=readiness)

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "provider_capacity": {}}
    assert (tmp_path / "data").is_dir()


@pytest.mark.asyncio
async def test_readiness_sanitizes_store_failures(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def fail_store() -> object:
        raise RuntimeError("corrupt local persistence")

    monkeypatch.setattr(health, "get_store", fail_store, raising=False)

    with caplog.at_level(logging.WARNING, logger="jobili.health"):
        readiness = ServiceReadiness()
        readiness.mark_ready()
        response = await request("GET", "/health/ready", readiness=readiness)

    assert response.status_code == 503
    assert response.content == b'{"status":"unavailable"}'
    assert b"corrupt" not in response.content
    assert [record.getMessage() for record in caplog.records] == ["readiness check unavailable"]
    assert all(record.exc_info is None for record in caplog.records)


@pytest.mark.asyncio
async def test_readiness_times_out_a_hung_store(monkeypatch: pytest.MonkeyPatch) -> None:
    async def hung_store() -> object:
        await asyncio.sleep(3)
        return object()

    monkeypatch.setattr(health, "get_store", hung_store, raising=False)

    started = asyncio.get_running_loop().time()
    readiness = ServiceReadiness()
    readiness.mark_ready()
    response = await request("GET", "/health/ready", readiness=readiness)
    elapsed = asyncio.get_running_loop().time() - started

    assert response.status_code == 503
    assert response.content == b'{"status":"unavailable"}'
    assert 1.8 <= elapsed < 2.5


@pytest.mark.asyncio
async def test_readiness_is_unavailable_while_egress_is_initializing() -> None:
    readiness = ServiceReadiness()

    response = await request("GET", "/health/ready", readiness=readiness)

    assert response.status_code == 503
    assert response.content == b'{"status":"unavailable"}'


@pytest.mark.asyncio
async def test_health_routes_do_not_start_browser_or_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_if_called() -> None:
        pytest.fail("health route started a browser or provider")

    monkeypatch.setattr("jobili.runtime.BrowserOxideClient", fail_if_called)
    monkeypatch.setattr("jobili.runtime.ElutaProvider", fail_if_called)
    monkeypatch.setattr("jobili.runtime.JobBankProvider", fail_if_called)
    monkeypatch.setattr("jobili.runtime.WorkBCProvider", fail_if_called)

    response = await request("GET", "/health/live")

    assert response.status_code == 200


def test_health_routes_are_excluded_from_schema() -> None:
    from jobili.asgi import create_http_app

    routes = create_http_app().routes

    health_routes = [route for route in routes if getattr(route, "path", "").startswith("/health/")]
    assert {route.path for route in health_routes} == {"/health/live", "/health/ready"}
    assert all(route.include_in_schema is False for route in health_routes)


@pytest.mark.asyncio
async def test_health_routes_reject_non_get_methods() -> None:
    response = await request("POST", "/health/live")

    assert response.status_code == 405


@pytest.mark.asyncio
async def test_liveness_ignores_hostile_query_without_reflection() -> None:
    hostile = "%3Cscript%3Ealert(1)%3C/script%3E"

    response = await request("GET", f"/health/live?probe={hostile}")

    assert response.status_code == 200
    assert response.content == b'{"status":"ok"}'
    assert b"script" not in response.content
