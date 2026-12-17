from __future__ import annotations

from dataclasses import dataclass

from jobili.config import settings


@dataclass(frozen=True, slots=True)
class ProviderPolicy:
    persist_aliases: bool
    persist_details: bool
    allow_browser: bool
    enrich_apply_url: bool
    # Whether a full detail is cacheable only with a resolved applicant URL. Eluta's redirect
    # contract always yields one, so a detail without it is incomplete; Job Bank and WorkBC
    # publish postings with no web application link, and those details are complete as they are.
    cache_requires_apply_url: bool = False


def provider_policy(provider_id: str) -> ProviderPolicy:
    if provider_id == "eluta":
        persist = settings.jobili_eluta_persist_data
        return ProviderPolicy(
            persist_aliases=persist,
            persist_details=persist,
            allow_browser=True,
            enrich_apply_url=True,
            cache_requires_apply_url=True,
        )
    return ProviderPolicy(
        persist_aliases=True,
        persist_details=True,
        allow_browser=True,
        enrich_apply_url=True,
    )
