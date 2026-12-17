from __future__ import annotations

import re
from collections.abc import Sequence

from yarl import URL

from jobili.apply_resolution import aggregator_for_url
from jobili.job_facts import EmploymentType, work_arrangement_display
from jobili.models import JobDetail, JobDetailOutput, JobDetailStatus, JobResultItem
from jobili.text import normalize_text, strip_job_page_chrome

EMAIL_RE = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
MAILTO_RE = re.compile(r"\bmailto:[^\s;]+", re.IGNORECASE)
PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?1[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?)\d{3}[\s.-]?\d{4}"
    r"(?:\s*(?:ext\.?|x)\s*\d+)?(?!\d)",
    re.IGNORECASE,
)
CONTACT_FIELD_RE = re.compile(r"\b(Email|Phone|Fax|By mail|In person):\s*[^;]+", re.IGNORECASE)
HTTP_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
INTERNAL_PROVIDER_HOSTS = frozenset(
    {
        "eluta.ca",
        "workbc.ca",
        "jobbank.gc.ca",
        "guichetemplois.gc.ca",
    }
)


def clean_public_job_text(value: str | None) -> str | None:
    text = strip_job_page_chrome(value)
    if not text:
        return None
    text = _redact_contact_text(text)
    text = HTTP_URL_RE.sub(_safe_url_for_text, text)
    return normalize_text(text) or None


def safe_public_url(value: str | None) -> str | None:
    """Return an http(s) URL safe for tool output, or None for contact/direct-token URLs."""
    url = normalize_text(value)
    if not url:
        return None
    if url.casefold().startswith(("mailto:", "tel:", "fax:")):
        return None
    try:
        parsed = URL(url)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.host:
        return None
    return str(parsed.with_query(None).with_fragment(None))


def safe_public_apply_url(value: str | None) -> str | None:
    """Validate a final applicant URL without altering its route-critical components."""
    url = normalize_text(value)
    if not url:
        return None
    try:
        parsed = URL(url)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.host:
        return None
    host = parsed.host.casefold()
    if any(host == provider_host or host.endswith(f".{provider_host}") for provider_host in INTERNAL_PROVIDER_HOSTS):
        return None
    return url


def _redact_contact_text(text: str) -> str:
    text = MAILTO_RE.sub("[redacted contact link]", text)
    text = EMAIL_RE.sub("[redacted email]", text)
    text = PHONE_RE.sub("[redacted phone]", text)
    return CONTACT_FIELD_RE.sub(lambda match: f"{match.group(1)}: [redacted contact]", text)


def _safe_url_for_text(match: re.Match[str]) -> str:
    raw = match.group(0).rstrip(".,;)")
    suffix = match.group(0)[len(raw):]
    return (safe_public_url(raw) or "[redacted URL]") + suffix


def format_search_text(items: list[JobResultItem], query: str, location: str | None) -> str:
    """Build a human-readable text summary of search results for LLM consumption."""
    if not items:
        return _empty_search_text(query, location)
    lines: list[str] = []
    for index, item in enumerate(items, 1):
        lines.extend(_search_item_lines(index, item))
    return "\n".join(lines).rstrip()


def detail_to_output(
    job_id: str,
    detail: JobDetail,
    *,
    status: JobDetailStatus = "full",
) -> JobDetailOutput:
    description = clean_public_job_text(detail.description)
    sections = [
        {
            "heading": section.heading,
            "content": clean_public_job_text(section.content) or "",
        }
        for section in detail.sections
    ]
    sections = [section for section in sections if section["content"]]

    apply_url = safe_public_apply_url(detail.external_apply_url)
    payload = detail.model_dump()
    payload.update(
        {
            "jobId": job_id,
            "detailStatus": status,
            "posting_date": detail.posting_date.isoformat() if detail.posting_date else None,
            "apply_url": apply_url,
            "apply_via": aggregator_for_url(apply_url),
            "description": description,
            "sections": sections,
        }
    )
    return JobDetailOutput.model_validate(payload)


def format_detail_text(output: JobDetailOutput) -> str:
    """Build a human-readable text summary of job details for LLM consumption."""
    lines = _detail_header_lines(output)
    if output.description:
        lines.extend(("## Description", output.description, ""))
    for section in output.sections:
        if section.heading and section.heading != "Description":
            lines.extend((f"## {section.heading}", section.content, ""))
    return "\n".join(lines).rstrip()


def format_details_text(outputs: list[JobDetailOutput]) -> str:
    if len(outputs) == 1:
        return format_detail_text(outputs[0])
    blocks = [f"Detail {index} of {len(outputs)}\n{format_detail_text(output)}" for index, output in enumerate(outputs, 1)]
    return "\n\n---\n\n".join(blocks).rstrip()


def _empty_search_text(query: str, location: str | None) -> str:
    text = f'No jobs found matching "{query}"'
    if location:
        text += f" in {location}"
    return f"{text}."


def _search_item_lines(index: int, item: JobResultItem) -> list[str]:
    lines = [_search_item_heading(index, item), f"   Job ID: {item.jobId}"]
    if brief := _search_item_brief(item):
        lines.append(f"   Brief: {brief}")
    lines.append("")
    return lines


def _search_item_heading(index: int, item: JobResultItem) -> str:
    entry = f"{index}. {item.title}"
    if item.employer:
        entry += f" — {item.employer}"
    if meta := _search_item_meta(item):
        entry += f" ({', '.join(meta)})"
    return entry


def _search_item_meta(item: JobResultItem) -> list[str]:
    meta: list[str] = []
    for value in (item.location, item.salary):
        if value:
            meta.append(value)
    if item.employmentTypes:
        meta.append(_format_employment_types(item.employmentTypes))
    if item.workArrangement:
        meta.append(work_arrangement_display(item.workArrangement))
    if item.postingDate:
        meta.append(f"Posted: {item.postingDate}")
    return meta


def _search_item_brief(item: JobResultItem) -> str | None:
    return item.snippet or None


def _detail_header_lines(output: JobDetailOutput) -> list[str]:
    lines: list[str] = [f"# {output.title}"]
    if output.detailStatus != "full":
        lines.append(f"**Detail status:** {output.detailStatus}")
    fields = [
        ("Employer", output.employer),
        ("Location", output.location),
        ("Salary", output.salary),
        ("Type", _format_employment_types(output.employmentTypes) if output.employmentTypes else None),
        ("Term", output.employmentTerm),
        (
            "Work arrangement",
            work_arrangement_display(output.workArrangement) if output.workArrangement else None,
        ),
        ("Work hours", output.workHours),
        ("Posted", output.postingDate),
        ("Apply", output.applyUrl),
        ("Apply via aggregator", output.applyVia),
    ]
    lines.extend(f"**{label}:** {value}" for label, value in fields if value)
    lines.append("")
    return lines


def _format_employment_types(values: Sequence[EmploymentType]) -> str:
    return ", ".join(value.value.replace("_", " ").capitalize() for value in values)
