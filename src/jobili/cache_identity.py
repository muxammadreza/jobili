from __future__ import annotations

from pydantic import BaseModel, ConfigDict
from yarl import URL


class DetailCacheIdentity(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider_id: str
    provider_job_id: str
    posting_url: str
    # None for a posting with no web application link (apply by email, in person, or on the
    # provider's own form), which Job Bank and WorkBC publish legitimately. Requiring one made
    # those details uncacheable, so every repeat of them was fetched again.
    final_apply_url: str | None = None


def canonicalize_cache_identity_url(
    value: str | None,
    *,
    preserve_fragment: bool = False,
) -> str | None:
    if not value:
        return None
    try:
        parsed = URL(value)
    except ValueError:
        return None
    if not parsed.scheme:
        return None
    if preserve_fragment and parsed.scheme in {"http", "https"}:
        return str(parsed)
    return str(parsed.with_fragment(None))


def detail_cache_identity_from_urls(
    *,
    provider_id: str,
    provider_job_id: str,
    posting_url: str | None,
    final_apply_url: str | None,
) -> DetailCacheIdentity | None:
    posting = canonicalize_cache_identity_url(posting_url)
    final_apply = canonicalize_cache_identity_url(final_apply_url, preserve_fragment=True)
    if posting is None or (final_apply_url and final_apply is None):
        return None
    return DetailCacheIdentity(
        provider_id=provider_id,
        provider_job_id=provider_job_id,
        posting_url=posting,
        final_apply_url=final_apply,
    )
