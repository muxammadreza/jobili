from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

from jobili.providers.response import ProviderResponseKind, classify_http_response, parse_retry_after
from jobili.transport.models import HttpResponse


def _response(status_code: int, *, headers: dict[str, str] | None = None) -> HttpResponse:
    return HttpResponse(
        request_url="https://example.test/start",
        final_url="https://example.test/final",
        status_code=status_code,
        headers=headers or {},
        history=(),
        body=b"",
        elapsed_seconds=0.1,
        route_id="direct",
    )


def test_generic_http_classifier_maps_status_without_body_heuristics() -> None:
    assert classify_http_response(_response(404)).kind is ProviderResponseKind.NOT_FOUND
    assert classify_http_response(_response(429)).kind is ProviderResponseKind.RATE_LIMITED
    assert classify_http_response(_response(503)).kind is ProviderResponseKind.RETRYABLE_UPSTREAM
    assert classify_http_response(_response(200)).kind is ProviderResponseKind.OK


def test_retry_after_supports_delta_seconds() -> None:
    assert parse_retry_after("17") == 17.0


def test_retry_after_supports_http_date() -> None:
    now = datetime(2026, 8, 16, 12, 0, tzinfo=UTC)
    value = format_datetime(now + timedelta(seconds=30), usegmt=True)

    assert parse_retry_after(value, now=now) == 30.0
