from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import jobili.providers.registry as registry
import jobili.tools.search_jobs as search_jobs
from jobili.providers.base import ProviderBindingError


def _configure_enabled(monkeypatch: pytest.MonkeyPatch, *provider_ids: str) -> None:
    monkeypatch.setattr(
        registry,
        "settings",
        SimpleNamespace(enabled_provider_ids=provider_ids),
        raising=False,
    )


def test_provider_bindings_keep_stable_order_when_all_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_enabled(monkeypatch, "eluta", "jobbank", "workbc")
    runtime = SimpleNamespace(
        get_eluta_provider=lambda: object(),
        get_jobbank_provider=lambda: object(),
        get_workbc_provider=lambda: object(),
    )

    bindings = registry.get_provider_bindings(runtime)

    assert tuple(binding.provider_id for binding in bindings) == ("eluta", "jobbank", "workbc")


def test_provider_bindings_do_not_invoke_disabled_provider_getter(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_enabled(monkeypatch, "eluta", "workbc")

    def disabled_getter() -> object:
        raise AssertionError("disabled provider getter must not be called")

    runtime = SimpleNamespace(
        get_eluta_provider=lambda: object(),
        get_jobbank_provider=disabled_getter,
        get_workbc_provider=lambda: object(),
    )

    bindings = registry.get_provider_bindings(runtime)

    assert tuple(binding.provider_id for binding in bindings) == ("eluta", "workbc")


def test_get_provider_binding_reports_known_disabled_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_enabled(monkeypatch, "eluta", "workbc")

    def disabled_getter() -> object:
        raise AssertionError("disabled provider getter must not be called")

    runtime = SimpleNamespace(
        get_eluta_provider=lambda: object(),
        get_jobbank_provider=disabled_getter,
        get_workbc_provider=lambda: object(),
    )

    with pytest.raises(ProviderBindingError, match=r"Provider `jobbank` is disabled"):
        registry.get_provider_binding(runtime, "jobbank")


@pytest.mark.asyncio
async def test_search_fanout_uses_registry_bindings(monkeypatch: pytest.MonkeyPatch) -> None:
    enabled_binding = SimpleNamespace(provider_id="eluta")
    monkeypatch.setattr(search_jobs, "get_provider_bindings", lambda runtime: (enabled_binding,), raising=False)

    def legacy_getter(ctx: object) -> object:
        raise AssertionError("search fan-out must not instantiate providers outside the registry")

    monkeypatch.setattr(search_jobs, "get_eluta_provider", legacy_getter, raising=False)
    monkeypatch.setattr(search_jobs, "get_jobbank_provider", legacy_getter, raising=False)
    monkeypatch.setattr(search_jobs, "get_workbc_provider", legacy_getter, raising=False)

    async def fake_search_one_provider(
        runtime: object,
        ctx: object,
        provider: SimpleNamespace,
        query: str,
        location: str | None,
        max_results: int,
    ) -> search_jobs.ProviderSearchOutcome:
        return search_jobs.ProviderSearchOutcome(
            provider_id=provider.provider_id,
            status="empty",
            results=[],
            elapsed_ms=0,
        )

    monkeypatch.setattr(search_jobs, "_search_one_provider", fake_search_one_provider)

    outcomes = await search_jobs._search_providers(object(), object(), "developer", "Vancouver", 10)

    assert [outcome.provider_id for outcome in outcomes] == ["eluta"]


def test_provider_registry_is_fastmcp_agnostic() -> None:
    source = Path(registry.__file__).read_text(encoding="utf-8")
    assert "fastmcp" not in source.lower()
