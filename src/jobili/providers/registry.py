from __future__ import annotations

from collections.abc import Callable

from jobili.config import PROVIDER_IDS, settings
from jobili.providers.eluta.provider import ElutaProvider
from jobili.providers.jobbank.provider import JobBankProvider
from jobili.providers.workbc.provider import WorkBCProvider
from jobili.runtime import JobiliRuntime

from .base import ProviderBinding, ProviderBindingError, ProviderDetailRequest


def _eluta_binding(provider: ElutaProvider) -> ProviderBinding:
    return ProviderBinding(
        provider_id="eluta",
        search_provider=provider,
        detail_fetcher=lambda request: provider.get_detail(
            request.provider_job_id,
            detail_url=request.detail_url,
            provider_apply_url=request.provider_apply_url,
            external_apply_url=request.external_apply_url,
        ),
        detail_identity_resolver=lambda request: provider.resolve_detail_cache_identity(
            request.provider_job_id,
            detail_url=request.detail_url,
            provider_apply_url=request.provider_apply_url,
            external_apply_url=request.external_apply_url,
        ),
        employer_apply_url_resolver=lambda request: provider.resolve_employer_apply_url(
            request.provider_job_id,
            provider_apply_url=request.provider_apply_url,
        ),
    )


def _jobbank_binding(provider: JobBankProvider) -> ProviderBinding:
    return ProviderBinding(
        provider_id="jobbank",
        search_provider=provider,
        detail_fetcher=lambda request: provider.get_detail(request.provider_job_id),
    )


def _workbc_binding(provider: WorkBCProvider) -> ProviderBinding:
    return ProviderBinding(
        provider_id="workbc",
        search_provider=provider,
        detail_fetcher=lambda request: provider.get_detail(request.provider_job_id),
    )


def _provider_binding_factories(runtime: JobiliRuntime) -> tuple[tuple[str, Callable[[], ProviderBinding]], ...]:
    return (
        ("eluta", lambda: _eluta_binding(runtime.get_eluta_provider())),
        ("jobbank", lambda: _jobbank_binding(runtime.get_jobbank_provider())),
        ("workbc", lambda: _workbc_binding(runtime.get_workbc_provider())),
    )


def get_provider_bindings(runtime: JobiliRuntime) -> tuple[ProviderBinding, ...]:
    enabled_provider_ids = set(settings.enabled_provider_ids)
    return tuple(
        factory()
        for provider_id, factory in _provider_binding_factories(runtime)
        if provider_id in enabled_provider_ids
    )


def get_provider_binding(runtime: JobiliRuntime, provider_id: str) -> ProviderBinding:
    if provider_id in PROVIDER_IDS and provider_id not in settings.enabled_provider_ids:
        raise ProviderBindingError(
            f"Provider `{provider_id}` is disabled in this Jobili instance. "
            "Re-enable it and restart Jobili, or search for another listing."
        )
    for binding in get_provider_bindings(runtime):
        if binding.provider_id == provider_id:
            return binding
    raise ProviderBindingError("Job details are not available for this listing. Search again or choose another result.")


def detail_request_from_alias(
    *,
    provider_job_id: str,
    detail_url: str | None,
    provider_apply_url: str | None,
    external_apply_url: str | None,
) -> ProviderDetailRequest:
    return ProviderDetailRequest(
        provider_job_id=provider_job_id,
        detail_url=detail_url,
        provider_apply_url=provider_apply_url,
        external_apply_url=external_apply_url,
    )
