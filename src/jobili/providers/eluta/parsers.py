from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any, cast

from parsel import Selector

from jobili.extractors.html import (
    extract_description_text,
    extract_labeled_blocks,
    html_fragment_text,
    selector_text,
    text_list,
)
from jobili.extractors.job_posting import compensation_to_display, job_posting_facts
from jobili.extractors.structured_data import extract_job_postings
from jobili.geo import normalize_canadian_location
from jobili.job_facts import (
    EmploymentType,
    FactAuthority,
    FactCandidate,
    WorkArrangement,
    normalize_employment_types,
    normalize_work_arrangement,
    reconcile_candidates,
)
from jobili.providers.response import ProviderOperationError, ProviderResponseKind
from jobili.text import normalize_text, strip_job_page_chrome

from .models import ElutaAjaxDetail, ElutaSearchItem, ElutaSearchPage
from .opensearch import inspect_opensearch_payload
from .urls import absolute_eluta_url, guid_to_job_id, job_id_from_detail_url, provider_apply_url, slug_from_url

log = logging.getLogger(__name__)


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


def _parse_rating(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _entry_text(entry: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        value = entry.get(key)
        if isinstance(value, str):
            text = normalize_text(value)
            if text:
                return text
        if isinstance(value, Mapping):
            for nested_key in ("value", "href"):
                nested = value.get(nested_key)
                if isinstance(nested, str):
                    text = normalize_text(nested)
                    if text:
                        return text
    return ""


def parse_opensearch(xml_text: str) -> ElutaSearchPage:
    inspection = inspect_opensearch_payload(xml_text)
    feed = inspection.feed
    if not inspection.is_valid_rss:
        raise ProviderOperationError(
            provider_id="eluta",
            operation="search",
            kind=ProviderResponseKind.CONTRACT_DRIFT,
            reason="OpenSearch payload is not valid RSS",
        )
    if inspection.is_blocked:
        raise ProviderOperationError(
            provider_id="eluta",
            operation="search",
            kind=ProviderResponseKind.CHALLENGE,
            reason="Eluta blocked the OpenSearch request",
        )
    if inspection.is_query_quota:
        raise ProviderOperationError(
            provider_id="eluta",
            operation="search",
            kind=ProviderResponseKind.RATE_LIMITED,
            reason="Eluta per-query OpenSearch quota was exhausted",
        )

    feed_meta = cast(Mapping[str, Any], feed.feed)
    try:
        total_results = int(_entry_text(feed_meta, "opensearch_totalresults"))
        start_index = int(_entry_text(feed_meta, "opensearch_startindex"))
        items_per_page = int(_entry_text(feed_meta, "opensearch_itemsperpage"))
    except (TypeError, ValueError) as exc:
        raise ProviderOperationError(
            provider_id="eluta",
            operation="search",
            kind=ProviderResponseKind.CONTRACT_DRIFT,
            reason="OpenSearch metadata is missing or invalid",
        ) from exc
    if total_results < 0 or start_index < 0 or items_per_page <= 0:
        raise ProviderOperationError(
            provider_id="eluta",
            operation="search",
            kind=ProviderResponseKind.CONTRACT_DRIFT,
            reason="OpenSearch pagination metadata is out of range",
        )

    items: list[ElutaSearchItem] = []
    for raw_entry in feed.entries:
        entry = cast(Mapping[str, Any], raw_entry)
        title = _entry_text(entry, "title")
        link = _entry_text(entry, "link")
        guid = _entry_text(entry, "id", "guid")
        provider_job_id = guid_to_job_id(guid) or job_id_from_detail_url(link)
        if not title or not link or not provider_job_id:
            continue

        authoritative_url = absolute_eluta_url(link)
        items.append(
            ElutaSearchItem(
                title=title,
                link=authoritative_url,
                employer=_entry_text(entry, "employer"),
                rating=_parse_rating(_entry_text(entry, "rating")),
                location=normalize_canadian_location(_entry_text(entry, "location")),
                description=html_fragment_text(_entry_text(entry, "summary", "description")),
                guid=guid,
                provider_job_id=provider_job_id,
                slug=slug_from_url(authoritative_url) or "",
                source_url=authoritative_url,
                detail_url=authoritative_url,
                provider_apply_url=provider_apply_url(provider_job_id),
                pub_date=_parse_date(_entry_text(entry, "published", "pubdate")),
            )
        )

    return ElutaSearchPage(
        total_results=total_results,
        start_index=start_index,
        items_per_page=items_per_page,
        items=items,
    )


def parse_ajax_detail_html(raw_html: str, *, fallback_provider_job_id: str) -> ElutaAjaxDetail | None:
    selector = Selector(text=raw_html)
    close_job_id = selector.css("#close-job-details::attr(data-positionrid)").get()
    provider_job_id = guid_to_job_id(close_job_id or "") or guid_to_job_id(fallback_provider_job_id)

    title = (
        selector_text(selector, "#expanded-job-header .expanded-job-title span::text")
        or selector_text(selector, "h1::text")
        or selector_text(selector, "h2::text")
    )
    description_root = selector.css(".ajax-description-content")
    description_html = description_root.get() if description_root else None
    description = strip_job_page_chrome(extract_description_text(description_html))
    if not provider_job_id or (not title and not description):
        return None

    employer = selector_text(selector, "#expanded-job-header .expanded-employer-link span::text") or selector_text(
        selector, ".employer-name span::text"
    )
    location = selector_text(selector, "#expanded-job-header .expanded-location::text") or selector_text(
        selector, ".summary .city span::text"
    )

    tag_texts = text_list(selector, ".expanded-job-tag")
    employment_candidates: list[FactCandidate[list[EmploymentType]]] = []
    work_arrangement_candidates: list[FactCandidate[WorkArrangement]] = []
    salary_candidates: list[FactCandidate[str]] = []

    for posting in extract_job_postings(raw_html):
        structured_facts = job_posting_facts(posting)
        if structured_facts.employment_types:
            employment_candidates.append(
                FactCandidate(
                    value=structured_facts.employment_types,
                    authority=FactAuthority.PROVIDER_STRUCTURED,
                    source="eluta:structured:employmentType",
                )
            )
        if structured_facts.work_arrangement:
            work_arrangement_candidates.append(
                FactCandidate(
                    value=structured_facts.work_arrangement,
                    authority=FactAuthority.PROVIDER_STRUCTURED,
                    source="eluta:structured:jobLocationType",
                )
            )
        if structured_salary := compensation_to_display(structured_facts.compensation):
            salary_candidates.append(
                FactCandidate(
                    value=structured_salary,
                    authority=FactAuthority.PROVIDER_STRUCTURED,
                    source="eluta:structured:baseSalary",
                )
            )

    for tag in tag_texts:
        if types := normalize_employment_types(tag):
            employment_candidates.append(
                FactCandidate(value=types, authority=FactAuthority.PROVIDER_HEADER, source="eluta:header-tag")
            )
            continue
        if arrangement := normalize_work_arrangement(tag):
            work_arrangement_candidates.append(
                FactCandidate(value=arrangement, authority=FactAuthority.PROVIDER_HEADER, source="eluta:header-tag")
            )
            continue
        if ("$" in tag or "CAD" in tag.upper()) and (normalized_salary := normalize_text(tag)):
            salary_candidates.append(
                FactCandidate(
                    value=normalized_salary,
                    authority=FactAuthority.PROVIDER_HEADER,
                    source="eluta:header-tag",
                )
            )

    employment_term: str | None = None
    work_hours: str | None = None
    for block in extract_labeled_blocks(description_html):
        label = block.label.casefold()
        if label in {"job type", "employment type", "job class", "position type"}:
            if types := normalize_employment_types(block.value):
                employment_candidates.append(
                    FactCandidate(
                        value=types,
                        authority=FactAuthority.EMPLOYER_LABELED_CONTENT,
                        source=f"eluta:description:{label}",
                    )
                )
        elif label in {"work arrangement", "workplace type", "work location"}:
            if arrangement := normalize_work_arrangement(block.value):
                work_arrangement_candidates.append(
                    FactCandidate(
                        value=arrangement,
                        authority=FactAuthority.EMPLOYER_LABELED_CONTENT,
                        source=f"eluta:description:{label}",
                    )
                )
        elif label in {"employment term", "term", "period of employment"}:
            employment_term = block.value
        elif label in {"work hours", "hours of work", "hours"}:
            work_hours = block.value
        elif label in {"salary", "compensation", "pay range", "wage"}:
            salary_candidates.append(
                FactCandidate(
                    value=block.value,
                    authority=FactAuthority.EMPLOYER_LABELED_CONTENT,
                    source=f"eluta:description:{label}",
                )
            )

    employment_resolution = reconcile_candidates(employment_candidates)
    work_arrangement_resolution = reconcile_candidates(work_arrangement_candidates)
    salary_resolution = reconcile_candidates(salary_candidates)
    _log_conflict("employment_types", employment_resolution.conflict, employment_resolution.sources)
    _log_conflict("work_arrangement", work_arrangement_resolution.conflict, work_arrangement_resolution.sources)
    _log_conflict("salary", salary_resolution.conflict, salary_resolution.sources)

    return ElutaAjaxDetail(
        provider_job_id=provider_job_id,
        title=title,
        employer=employer,
        location=normalize_canadian_location(location) or None,
        salary=salary_resolution.value,
        employment_types=employment_resolution.value or [],
        employment_term=employment_term,
        work_arrangement=work_arrangement_resolution.value,
        work_hours=work_hours,
        description=description,
        sections=[],
        provider_apply_url=provider_apply_url(provider_job_id),
    )


def _log_conflict(field: str, conflict: bool, sources: tuple[str, ...]) -> None:
    if conflict:
        log.warning(
            "job_fact_conflict",
            extra={"provider": "eluta", "field": field, "sources": sources},
        )
