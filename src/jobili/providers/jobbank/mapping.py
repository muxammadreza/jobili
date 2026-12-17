from __future__ import annotations

from jobili.job_facts import (
    DETAIL_FACT_FIELDS,
    normalize_work_arrangement,
    work_arrangement_display,
)
from jobili.models import JobDetail, JobDetailSection, JobSearchResult
from jobili.providers.snippets import make_search_snippet

from .models import JobBankDetailPayload, JobBankSearchCard
from .urls import build_detail_url


def search_card_to_result(card: JobBankSearchCard) -> JobSearchResult:
    return JobSearchResult(
        provider_id="jobbank",
        provider_job_id=card.posting_id,
        title=card.title,
        employer=card.employer or "",
        location=card.location,
        salary=card.salary,
        posting_date=card.date_posted,
        employment_types=[],
        work_arrangement=normalize_work_arrangement(card.work_arrangement),
        snippet=card.snippet or _search_snippet_from_card(card),
        apply_url=None,
        # The canonical posting URL, as a fetched detail records it: the card's link carries a
        # ``?source=searchresults`` tag, which made every repeat search report a changed posting
        # URL and turned the cached detail into a miss.
        detail_url=build_detail_url(card.posting_id),
        posting_url=build_detail_url(card.posting_id),
        direct_apply=card.has_direct_apply,
        posted_on_jobbank=card.is_posted_on_jobbank,
    )


def _search_snippet_from_card(card: JobBankSearchCard) -> str | None:
    parts: list[str] = []
    if card.has_direct_apply:
        parts.append("Direct Apply")
    if card.work_arrangement:
        parts.append(f"Work location: {card.work_arrangement}")
    if card.is_posted_on_jobbank:
        parts.append("Posted directly on Job Bank")
    elif card.source_attribution:
        parts.append(f"Source: {card.source_attribution}")
    if card.employer:
        parts.append(f"Employer: {card.employer}")
    if card.location:
        parts.append(f"Location: {card.location}")
    if card.salary:
        parts.append(f"Salary: {card.salary}")
    if card.date_posted:
        parts.append(f"Posted: {card.date_posted.isoformat()}")
    return make_search_snippet("; ".join(parts))


def payload_to_detail(payload: JobBankDetailPayload) -> JobDetail | None:
    if payload.expired:
        return None
    description = payload.description or _description_from_payload(payload)
    sections: list[JobDetailSection] = []
    if description:
        sections.append(JobDetailSection(heading="Description", content=description))
    if payload.education:
        sections.append(JobDetailSection(heading="Education", content=payload.education))
    if payload.experience:
        sections.append(JobDetailSection(heading="Experience", content=payload.experience))
    if payload.languages:
        sections.append(JobDetailSection(heading="Languages", content="; ".join(payload.languages)))
    if payload.responsibilities:
        sections.append(JobDetailSection(heading="Responsibilities", content="; ".join(payload.responsibilities)))
    if payload.benefits:
        sections.append(JobDetailSection(heading="Benefits", content="; ".join(payload.benefits)))
    if payload.noc_code or payload.noc_title:
        noc_content = " — ".join(value for value in (payload.noc_title, payload.noc_code) if value)
        sections.append(JobDetailSection(heading="NOC", content=noc_content))
    if payload.advertised_until:
        sections.append(JobDetailSection(heading="Advertised until", content=payload.advertised_until.isoformat()))
    if payload.start_date or payload.vacancies or payload.work_arrangement:
        meta = "; ".join(value for value in (payload.start_date, payload.vacancies, payload.work_arrangement) if value)
        sections.append(JobDetailSection(heading="Job metadata", content=meta))

    apply_url = (
        payload.how_to_apply
        if payload.how_to_apply and payload.how_to_apply.startswith(("http://", "https://", "mailto:"))
        else None
    )
    return JobDetail(
        provider_id="jobbank",
        provider_job_id=payload.posting_id,
        title=payload.title,
        employer=payload.employer or "",
        location=payload.location,
        salary=payload.salary,
        employment_types=list(payload.employment_types),
        employment_term=payload.employment_term,
        work_arrangement=payload.work_arrangement,
        work_hours=payload.work_hours,
        observed_fact_fields=DETAIL_FACT_FIELDS,
        posting_date=payload.posting_date,
        posting_url=build_detail_url(payload.posting_id),
        closing_date=payload.advertised_until,
        vacancies=int(payload.vacancies) if payload.vacancies and payload.vacancies.isdigit() else None,
        how_to_apply=payload.application_text,
        apply_mode=payload.apply_mode or ("url" if apply_url and apply_url.startswith("http") else None),
        direct_apply=payload.direct_apply,
        posted_on_jobbank=payload.posted_on_jobbank,
        description=description,
        sections=sections,
        apply_url=apply_url,
        detail_url=build_detail_url(payload.posting_id),
        external_apply_url=apply_url,
    )


def _description_from_payload(payload: JobBankDetailPayload) -> str | None:
    values: list[str] = []
    if payload.responsibilities:
        values.append("Responsibilities: " + "; ".join(payload.responsibilities))
    if payload.experience:
        values.append(f"Experience: {payload.experience}")
    if payload.education:
        values.append(f"Education: {payload.education}")
    if payload.work_arrangement:
        values.append(f"Work arrangement: {work_arrangement_display(payload.work_arrangement)}")
    return ". ".join(values) or None
