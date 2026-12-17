from __future__ import annotations

from jobili.job_facts import DETAIL_FACT_FIELDS, EmploymentType, normalize_employment_types
from jobili.models import JobDetail, JobDetailSection, JobSearchResult
from jobili.text import normalize_text

from .models import ElutaAjaxDetail, ElutaSearchItem


def rss_item_to_result(item: ElutaSearchItem) -> JobSearchResult:
    return JobSearchResult(
        provider_id="eluta",
        provider_job_id=item.provider_job_id,
        title=item.title,
        employer=item.employer,
        location=item.location or None,
        salary=None,
        posting_date=item.pub_date.date() if item.pub_date else None,
        employment_types=_employment_types_from_search_snippet(item.description),
        snippet=item.description or None,
        apply_url=None,
        detail_url=item.detail_url,
        source_url=item.source_url,
        provider_apply_url=item.provider_apply_url,
    )


_SEARCH_EMPLOYMENT_TYPE_LABELS = (
    "employment type:",
    "job type:",
    "position type:",
    "position status:",
    "schedule:",
)


def _employment_types_from_search_snippet(snippet: str | None) -> list[EmploymentType]:
    """Extract only explicitly labelled employment types from an Eluta search snippet."""
    text = normalize_text(snippet or "")
    if not text:
        return []

    folded = text.casefold()
    for label in _SEARCH_EMPLOYMENT_TYPE_LABELS:
        _, separator, value = folded.partition(label)
        if not separator:
            continue
        value = value.split(".", 1)[0]
        if employment_types := normalize_employment_types(value):
            return employment_types
    return []


def ajax_detail_to_job_detail(
    parsed: ElutaAjaxDetail,
    *,
    provider_job_id: str,
    detail_url: str,
    direct_apply_url: str | None,
    resolved_apply_url: str | None,
) -> JobDetail:
    description = parsed.description or None
    sections = parsed.sections or []
    if description and not sections:
        sections = [JobDetailSection(heading="Description", content=description)]

    return JobDetail(
        provider_id="eluta",
        provider_job_id=parsed.provider_job_id or provider_job_id,
        title=parsed.title or "Unknown",
        employer=parsed.employer,
        location=parsed.location,
        salary=parsed.salary,
        employment_types=parsed.employment_types,
        employment_term=parsed.employment_term,
        work_arrangement=parsed.work_arrangement,
        work_hours=parsed.work_hours,
        observed_fact_fields=DETAIL_FACT_FIELDS,
        posting_date=None,
        description=description,
        sections=sections,
        apply_url=resolved_apply_url,
        detail_url=detail_url,
        apply_mode="url" if resolved_apply_url else None,
        provider_apply_url=direct_apply_url,
        external_apply_url=resolved_apply_url,
    )
