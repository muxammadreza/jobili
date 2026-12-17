from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

from yarl import URL

from jobili.providers.response import ProviderResponseClassification, ProviderResponseKind

from .opensearch import inspect_opensearch_payload


class ElutaResponseMetadata(Protocol):
    @property
    def url(self) -> str: ...

    @property
    def final_url(self) -> str: ...

    @property
    def status(self) -> int | None: ...

    @property
    def verdict(self) -> str: ...

    @property
    def is_challenge(self) -> bool: ...

    @property
    def retry_after_seconds(self) -> float | None: ...

    @property
    def html(self) -> str: ...


def classify_eluta_response(response: ElutaResponseMetadata) -> ProviderResponseClassification:
    final_url = response.final_url or response.url
    parsed = URL(final_url) if final_url else None
    host = ((parsed.host if parsed else None) or "").casefold()
    path = (parsed.path if parsed else "").rstrip("/")
    if (host == "eluta.ca" or host.endswith(".eluta.ca")) and path == "/sandbox":
        return ProviderResponseClassification(ProviderResponseKind.CHALLENGE, reason="eluta sandbox")
    if response.is_challenge:
        return ProviderResponseClassification(ProviderResponseKind.CHALLENGE, reason=response.verdict or "challenge")

    status = response.status
    if status == 404:
        return ProviderResponseClassification(ProviderResponseKind.NOT_FOUND)
    if status == 429:
        return ProviderResponseClassification(
            ProviderResponseKind.RATE_LIMITED,
            retry_after_seconds=getattr(response, "retry_after_seconds", None),
        )
    if status is not None and status >= 500:
        return ProviderResponseClassification(ProviderResponseKind.RETRYABLE_UPSTREAM)
    if status is not None and not 200 <= status < 400:
        return ProviderResponseClassification(ProviderResponseKind.FATAL)
    if path == "/opensearch" and response.html:
        inspection = inspect_opensearch_payload(response.html)
        if inspection.is_blocked:
            return ProviderResponseClassification(
                ProviderResponseKind.CHALLENGE,
                reason="eluta blocked opensearch feed",
            )
        if inspection.is_query_quota:
            return ProviderResponseClassification(
                ProviderResponseKind.RATE_LIMITED,
                reason="eluta per-query opensearch quota",
                request_scoped=True,
            )
    return ProviderResponseClassification(ProviderResponseKind.OK)


# Eluta fronts OpenSearch with a shared Squid cache (``Cache-Control: public,
# max-age=10800`` and ``Vary: User-Agent, Accept-Encoding``) that also stores the
# HTTP-200 "Blocked"/"Too Many Requests" notice feeds. A cached notice was issued to
# some *other* client for the same URL + header variant, so it says nothing about
# the exit that just received it and must be revalidated at the origin before any
# route is penalised.
SHARED_CACHE_BYPASS_HEADERS: Mapping[str, str] = {"Cache-Control": "no-cache", "Pragma": "no-cache"}


def served_from_shared_cache(headers: Mapping[str, str]) -> bool:
    normalized = {str(key).casefold(): str(value) for key, value in headers.items()}
    if normalized.get("x-cache", "").strip().upper().startswith("HIT"):
        return True
    age = normalized.get("age", "").strip()
    try:
        return float(age) > 0
    except ValueError:
        return False
