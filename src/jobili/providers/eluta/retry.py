from __future__ import annotations

from typing import TypedDict

from jobili.browser.errors import BrowserTransientError
from jobili.providers.response import ProviderOperationError, ProviderResponseKind
from jobili.proxy import ProxyUnavailableError, RouteTransportError

_RETRYABLE_PROVIDER_KINDS = frozenset(
    {
        ProviderResponseKind.RATE_LIMITED,
        ProviderResponseKind.CHALLENGE,
        ProviderResponseKind.RETRYABLE_UPSTREAM,
    }
)


class RetryMetadata(TypedDict, total=False):
    error_type: str
    operation: str
    response_kind: str
    route_id: str


def classify_eluta_retry(exc: Exception) -> bool | float:
    if isinstance(exc, ProviderOperationError):
        if exc.kind not in _RETRYABLE_PROVIDER_KINDS:
            return False
        if exc.retry_after_seconds is not None:
            return exc.retry_after_seconds
        return True
    if isinstance(exc, (BrowserTransientError, RouteTransportError)):
        return True
    if isinstance(exc, ProxyUnavailableError):
        return False
    return False


def sanitize_eluta_retry(exc: Exception) -> RetryMetadata:
    metadata: RetryMetadata = {"error_type": type(exc).__name__}
    if isinstance(exc, ProviderOperationError):
        metadata["operation"] = exc.operation
        metadata["response_kind"] = exc.kind.value
    elif isinstance(exc, RouteTransportError):
        metadata["operation"] = exc.operation
        metadata["route_id"] = exc.route_id
    return metadata
