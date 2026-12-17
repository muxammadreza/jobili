from __future__ import annotations

import contextlib
import json
import logging
import re
from typing import Any, Literal

from jobili.config import settings
from jobili.egress.qualification import WORKBC_STATIC
from jobili.geo import split_location
from jobili.models import JobDetail, JobSearchResult
from jobili.providers.rate_limits import make_limiter
from jobili.providers.search_enrichment import enrich_missing_search_snippets
from jobili.proxy import ProxyUnavailableError, RouteRequirement
from jobili.search_deadline import run_within_search_deadline
from jobili.search_query import SearchSort
from jobili.transport.http import HttpTransport
from jobili.transport.models import HttpRequest

from .constants import (
    DEFAULT_FILTERS,
    DEFAULT_HEADERS,
    FILTER_KEYS,
    ITEMS_PER_PAGE,
    JOB_SEARCH_URL,
    WORKBC_SORT_NEWEST,
    WORKBC_SORT_RELEVANCE,
)
from .mapping import detail_item_to_detail, search_item_to_result
from .urls import build_detail_api_url

log = logging.getLogger(__name__)

POSTAL_CODE_RE = re.compile(r"^[A-Z]\d[A-Z][ -]?\d[A-Z]\d$", re.IGNORECASE)
_TRANSIENT_STATUS_CODES = {408, 409, 425, 429}
HttpMethod = Literal["GET", "POST"]


class WorkBCProvider:
    def __init__(self, http_transport: HttpTransport) -> None:
        self._http = http_transport
        self._search_limiter = make_limiter(
            settings.jobili_workbc_search_rate_limit_calls,
            settings.jobili_workbc_search_rate_limit_period_seconds,
        )
        self._detail_limiter = make_limiter(
            settings.jobili_workbc_detail_rate_limit_calls,
            settings.jobili_workbc_detail_rate_limit_period_seconds,
        )

    async def search(
        self,
        query: str,
        location: str | None = None,
        max_results: int = 20,
        *,
        sort: SearchSort = "relevance",
        title_only: bool = False,
    ) -> list[JobSearchResult]:
        results: list[JobSearchResult] = []
        page = 1
        page_size = min(ITEMS_PER_PAGE, max_results)

        while len(results) < max_results:
            filters = build_search_filters(
                query=query,
                location=location,
                page=page,
                page_size=min(page_size, max_results - len(results)),
                sort=sort,
                title_only=title_only,
            )
            if filters is None:
                return results

            if page == 1:
                payload = await self._search_page(filters)
            else:
                later_page = await run_within_search_deadline(self._search_page(filters))
                if later_page is None:
                    log.info(
                        "workbc_search_partial",
                        extra={"pages": page - 1, "result_count": len(results), "reason": "search budget"},
                    )
                    break
                payload = later_page

            raw_items = _result_items(payload)
            if not raw_items:
                break

            for raw_item in raw_items:
                result = search_item_to_result(raw_item)
                if result is not None:
                    results.append(result)
                if len(results) >= max_results:
                    break

            response_page_size = _int_value(payload.get("pageSize") or payload.get("PageSize")) or len(raw_items)
            total_count = _int_value(payload.get("count") or payload.get("Count"))
            if len(raw_items) < response_page_size:
                break
            if total_count is not None and page * response_page_size >= total_count:
                break
            page += 1

        enriched = await enrich_missing_search_snippets(
            results,
            lambda result: self.get_detail(result.provider_job_id),
            provider_id="workbc",
        )
        # Enrichment is best-effort and budget-bound. A result whose snippet is still the metadata
        # summary (hours/salary/location) is a valid posting: dropping it made WorkBC searches come
        # back empty whenever proxied detail fetches were slower than the enrichment budget.
        return enriched

    async def get_detail(self, provider_job_id: str) -> JobDetail | None:
        async with self._detail_limiter:
            payload = await self._get_json(
                build_detail_api_url(provider_job_id, language="en", is_toggle=False),
            )

        raw_items = _result_items(payload)
        if not raw_items:
            return None
        return detail_item_to_detail(raw_items[0])

    async def _search_page(self, filters: dict[str, object]) -> dict[str, Any]:
        async with self._search_limiter:
            return await self._post_json(JOB_SEARCH_URL, filters)

    async def _post_json(self, url: str, body: dict[str, object]) -> dict[str, Any]:
        _validate_filter_keys(body)
        encoded = json.dumps(body, separators=(",", ":"))
        raw = await self._call_text(
            url,
            method="POST",
            headers=DEFAULT_HEADERS,
            body=encoded,
            session_key="workbc_search",
        )
        return _parse_json_object(raw, url)

    async def _get_json(self, url: str) -> dict[str, Any]:
        headers = {key: value for key, value in DEFAULT_HEADERS.items() if key.casefold() != "content-type"}
        raw = await self._call_text(
            url,
            method="GET",
            headers=headers,
            session_key="workbc_detail",
        )
        return _parse_json_object(raw, url)

    async def _call_text(
        self,
        url: str,
        *,
        method: HttpMethod,
        headers: dict[str, str],
        session_key: str,
        body: str | None = None,
    ) -> str:
        timeout_seconds = max(0.5, settings.jobili_proxy_request_timeout_seconds)
        response = await self._http.request(
            HttpRequest(
                method=method,
                url=url,
                headers=headers,
                body=body.encode("utf-8") if body is not None else None,
                follow_redirects=True,
                timeout_seconds=timeout_seconds,
            ),
            requirement=RouteRequirement(
                consumer_id=session_key,
                capability=WORKBC_STATIC,
            ),
            session_key=session_key,
        )
        if response.status_code in _TRANSIENT_STATUS_CODES or response.status_code >= 500:
            await self._http.pool.invalidate_capability(
                response.route_id,
                WORKBC_STATIC,
                cooldown_seconds=settings.jobili_route_qualification_reputation_cooldown_seconds,
                by_exit_ip=True,
            )
            raise RuntimeError(f"workbc upstream returned transient status {response.status_code}")
        # The route may have been retired or replaced while the request ran (an exit-budget
        # rotation, say); there is nothing left to re-qualify, and its response is still valid.
        with contextlib.suppress(ProxyUnavailableError):
            await self._http.pool.qualify(
                response.route_id,
                WORKBC_STATIC,
                ttl_seconds=settings.jobili_route_qualification_ttl_seconds,
                latency_ms=response.elapsed_seconds * 1000,
            )
        log.info(
            "workbc_static_fetch_done",
            extra={
                "session_key": session_key,
                "status": response.status_code,
                "elapsed_ms": round(response.elapsed_seconds * 1000, 2),
                "result_chars": len(response.body),
                "route_id": response.route_id,
                "routed": True,
            },
        )
        return response.text()


def build_search_filters(
    *,
    query: str,
    location: str | None,
    page: int,
    page_size: int,
    sort: SearchSort = "relevance",
    title_only: bool = False,
) -> dict[str, object] | None:
    search_locations = _search_locations(location)
    if search_locations is None:
        return None

    filters = DEFAULT_FILTERS.copy()
    filters.update(
        {
            "Page": max(page, 1),
            "PageSize": max(page_size, 1),
            "Keyword": query,
            "SearchLocations": search_locations,
            "SearchInField": "title" if title_only else "all",
            "SortOrder": WORKBC_SORT_NEWEST if sort == "newest" else WORKBC_SORT_RELEVANCE,
        }
    )
    _validate_filter_keys(filters)
    return filters


def _search_locations(location: str | None) -> list[dict[str, str]] | None:
    city, province = split_location(location)
    if province and province != "BC":
        return None
    if not city:
        return []

    compact = city.replace(" ", "").replace("-", "").upper()
    if POSTAL_CODE_RE.match(compact):
        return [{"City": "", "Region": "", "Postal": compact}]
    return [{"City": city, "Region": "", "Postal": ""}]


def _validate_filter_keys(filters: dict[str, object]) -> None:
    keys = set(filters)
    if keys != FILTER_KEYS:
        extra = sorted(keys - FILTER_KEYS)
        missing = sorted(FILTER_KEYS - keys)
        msg = f"WorkBC search filters must exactly match API schema; extra={extra}; missing={missing}"
        raise ValueError(msg)


def _parse_json_object(raw: str, url: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        log.warning("WorkBC API returned invalid JSON for %s", url, exc_info=True)
        raise
    if not isinstance(payload, dict):
        msg = "WorkBC API returned a non-object JSON payload"
        raise ValueError(msg)
    return payload


def _result_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    raw = payload.get("result", payload.get("Result", []))
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _int_value(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None
