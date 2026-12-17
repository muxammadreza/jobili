from __future__ import annotations

import asyncio

import pytest

import jobili.tools.get_job_detail as detail_module
import jobili.tools.search_jobs as search_module
from jobili.detail_fetch import DetailFetchCoalescer
from jobili.providers.base import ProviderBinding, ProviderDetailRequest


class FakeContext:
    async def warning(self, _message: str) -> None:
        return None


class FakeRuntime:
    def __init__(self) -> None:
        self.search_gate = asyncio.Event()
        self.detail_gate = asyncio.Event()
        self.waited_for: list[tuple[str, str]] = []
        self.detail_fetch_coalescer = DetailFetchCoalescer()

    async def wait_for_provider_routes(self, provider_id: str, *, operation: str) -> None:
        self.waited_for.append((provider_id, operation))
        gate = self.search_gate if operation == "search" else self.detail_gate
        await gate.wait()


@pytest.mark.asyncio
async def test_search_uses_provider_operation_route_without_provider_wide_preflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = FakeRuntime()
    provider_called = asyncio.Event()

    class SearchProvider:
        async def search(self, query: str, location: str | None = None, max_results: int = 20):
            provider_called.set()
            return []

    async def detail_fetcher(_request: ProviderDetailRequest):
        return None

    binding = ProviderBinding("eluta", SearchProvider(), detail_fetcher)
    monkeypatch.setattr(search_module, "get_provider_bindings", lambda _runtime: (binding,))

    task = asyncio.create_task(
        search_module._search_providers(runtime, FakeContext(), "registered nurse", "Vancouver", 5)  # type: ignore[arg-type]
    )
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert runtime.waited_for == [("eluta", "search")]
    assert provider_called.is_set() is False
    assert runtime.detail_gate.is_set() is False

    runtime.search_gate.set()
    outcomes = await asyncio.wait_for(task, timeout=0.1)
    assert provider_called.is_set() is True
    assert outcomes[0].status == "empty"


@pytest.mark.asyncio
async def test_detail_waits_for_eluta_egress_before_fetching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = FakeRuntime()
    detail_called = asyncio.Event()

    class SearchProvider:
        async def search(self, query: str, location: str | None = None, max_results: int = 20):
            return []

    async def detail_fetcher(_request: ProviderDetailRequest):
        detail_called.set()
        return None

    binding = ProviderBinding("eluta", SearchProvider(), detail_fetcher)
    monkeypatch.setattr(detail_module, "get_provider_binding", lambda _runtime, _provider_id: binding)

    task = asyncio.create_task(
        detail_module._fetch_provider_detail(runtime, "eluta", ProviderDetailRequest(provider_job_id="123"))  # type: ignore[arg-type]
    )
    await asyncio.sleep(0)

    assert runtime.waited_for == [("eluta", "detail")]
    assert detail_called.is_set() is False

    runtime.detail_gate.set()
    assert await task is None
