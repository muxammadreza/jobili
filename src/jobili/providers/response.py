from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum

from jobili.transport.models import HttpResponse


class ProviderResponseKind(StrEnum):
    OK = "ok"
    EMPTY = "empty"
    NOT_FOUND = "not_found"
    RATE_LIMITED = "rate_limited"
    CHALLENGE = "challenge"
    RETRYABLE_UPSTREAM = "retryable_upstream"
    CONTRACT_DRIFT = "contract_drift"
    FATAL = "fatal"


@dataclass(frozen=True, slots=True)
class ProviderResponseClassification:
    kind: ProviderResponseKind
    retry_after_seconds: float | None = None
    reason: str | None = None
    # True when the verdict is about this particular request (for example a
    # per-query quota) rather than the reputation of the egress exit that sent it.
    # Callers must not invalidate exit capabilities for request-scoped verdicts.
    request_scoped: bool = False


class ProviderOperationError(RuntimeError):
    def __init__(
        self,
        *,
        provider_id: str,
        operation: str,
        kind: ProviderResponseKind,
        reason: str,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(f"{provider_id} {operation} {kind.value}: {reason}")
        self.provider_id = provider_id
        self.operation = operation
        self.kind = kind
        self.reason = reason
        self.retry_after_seconds = retry_after_seconds


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    if value is None:
        return None
    normalized = value.strip()
    if not normalized:
        return None
    try:
        seconds = float(normalized)
    except ValueError:
        try:
            target = parsedate_to_datetime(normalized)
        except (TypeError, ValueError, OverflowError):
            return None
        if target.tzinfo is None:
            target = target.replace(tzinfo=UTC)
        current = now or datetime.now(UTC)
        return max((target - current).total_seconds(), 0.0)
    return max(seconds, 0.0)


def classify_http_response(response: HttpResponse) -> ProviderResponseClassification:
    status = response.status_code
    if status == 404:
        return ProviderResponseClassification(ProviderResponseKind.NOT_FOUND)
    if status == 429:
        return ProviderResponseClassification(
            ProviderResponseKind.RATE_LIMITED,
            retry_after_seconds=parse_retry_after(response.headers.get("retry-after") or response.headers.get("Retry-After")),
        )
    if status >= 500:
        return ProviderResponseClassification(ProviderResponseKind.RETRYABLE_UPSTREAM)
    if 200 <= status < 400:
        return ProviderResponseClassification(ProviderResponseKind.OK)
    if 400 <= status < 500:
        return ProviderResponseClassification(ProviderResponseKind.FATAL)
    return ProviderResponseClassification(ProviderResponseKind.CONTRACT_DRIFT)
