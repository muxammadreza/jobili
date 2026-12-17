from __future__ import annotations

from collections.abc import Iterable

from jobili.config import settings
from jobili.job_facts import EmploymentType, WorkArrangement, work_arrangement_display
from jobili.models import JobDetail, JobSearchResult
from jobili.presentation import clean_public_job_text
from jobili.text import normalize_text


def make_search_snippet(value: str | None, *, max_chars: int | None = None) -> str | None:
    """Return a short, public-safe search snippet from provider/detail description text."""

    cleaned = clean_public_job_text(value)
    if not cleaned:
        return None
    limit = max_chars or settings.jobili_search_snippet_max_chars
    return _truncate(cleaned, limit)


_NON_DESCRIPTION_SECTION_HEADINGS = {
    "NOC",
    "How to apply",
    "Job metadata",
}


def detail_description_snippet(detail: JobDetail | None) -> str | None:
    if detail is None:
        return None
    if snippet := make_search_snippet(detail.description):
        return snippet
    for section in detail.sections:
        if section.heading in _NON_DESCRIPTION_SECTION_HEADINGS:
            continue
        if snippet := make_search_snippet(section.content):
            return snippet
    return None


def synthesized_search_snippet(result: JobSearchResult, *, max_chars: int | None = None) -> str | None:
    return synthesized_snippet(
        title=result.title,
        employer=result.employer,
        location=result.location,
        salary=result.salary,
        employment_types=result.employment_types,
        employment_term=result.employment_term,
        work_arrangement=result.work_arrangement,
        work_hours=result.work_hours,
        max_chars=max_chars,
    )


def synthesized_snippet(
    *,
    title: str | None,
    employer: str | None,
    location: str | None = None,
    salary: str | None = None,
    employment_types: Iterable[EmploymentType] = (),
    employment_term: str | None = None,
    work_arrangement: WorkArrangement | None = None,
    work_hours: str | None = None,
    extra: Iterable[str | None] = (),
    max_chars: int | None = None,
) -> str | None:
    parts: list[str] = []
    title_text = normalize_text(title)
    employer_text = normalize_text(employer)
    if title_text and employer_text:
        parts.append(f"{employer_text} is hiring for {title_text}.")
    elif title_text:
        parts.append(f"Hiring for {title_text}.")
    elif employer_text:
        parts.append(f"Job listing from {employer_text}.")

    facts: list[str] = []
    for label, value in (
        ("Location", location),
        ("Salary", salary),
        ("Term", employment_term),
        ("Work hours", work_hours),
    ):
        text = normalize_text(value)
        if text:
            facts.append(f"{label}: {text}")
    types = list(employment_types)
    if types:
        facts.append("Type: " + ", ".join(item.value.replace("_", " ").title() for item in types))
    if work_arrangement:
        facts.append(f"Work arrangement: {work_arrangement_display(work_arrangement)}")
    for value in extra:
        text = normalize_text(value)
        if text:
            facts.append(text)
    if facts:
        parts.append(" ".join(facts) + ".")

    return make_search_snippet(" ".join(parts), max_chars=max_chars)


def _truncate(value: str, max_chars: int) -> str:
    text = normalize_text(value)
    if len(text) <= max_chars:
        return text
    cutoff = max(0, max_chars - 1)
    trimmed = text[:cutoff].rsplit(" ", 1)[0] or text[:cutoff]
    return trimmed.rstrip(" .,;:") + "…"
