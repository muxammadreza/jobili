from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from typing import Any

from yarl import URL

from jobili.collections import dedupe_sections, dedupe_strings
from jobili.job_facts import (
    DETAIL_FACT_FIELDS,
    EmploymentType,
    FactAuthority,
    FactCandidate,
    WorkArrangement,
    normalize_employment_term,
    normalize_employment_types,
    normalize_work_arrangement,
    reconcile_candidates,
)
from jobili.models import JobDetail, JobDetailSection, JobSearchResult
from jobili.providers.dates import parse_iso_date
from jobili.providers.snippets import make_search_snippet
from jobili.text import normalize_text

from .urls import build_public_detail_url

JsonMapping = Mapping[str, Any]


def search_item_to_result(item: JsonMapping) -> JobSearchResult | None:
    job_id = _clean_str(item.get("JobId"))
    title = _clean_str(item.get("Title"))
    if not job_id or not title:
        return None

    return JobSearchResult(
        provider_id="workbc",
        provider_job_id=job_id,
        title=title,
        employer=_clean_str(item.get("EmployerName")) or "",
        location=_location(item),
        salary=_salary(item),
        posting_date=_parse_date(item.get("DatePosted")),
        closing_date=_parse_date(item.get("ExpireDate")),
        posting_url=build_public_detail_url(job_id),
        employment_types=_employment_types(item),
        employment_term=_employment_term(item),
        work_arrangement=_work_arrangement(item),
        work_hours=_work_hours(item),
        snippet=_search_description(item),
        apply_url=None,
        detail_url=build_public_detail_url(job_id),
        source_url=build_public_detail_url(job_id),
    )


def detail_item_to_detail(item: JsonMapping) -> JobDetail | None:
    job_id = _clean_str(item.get("JobId"))
    title = _clean_str(item.get("Title"))
    if not job_id or not title:
        return None

    apply_url = _apply_url(item)
    description = _detail_description(item)
    sections = _detail_sections(item, description)

    return JobDetail(
        provider_id="workbc",
        provider_job_id=job_id,
        title=title,
        employer=_clean_str(item.get("EmployerName")) or "",
        location=_location(item),
        salary=_salary(item),
        posting_date=_parse_date(item.get("DatePosted")),
        closing_date=_parse_date(item.get("ExpireDate")),
        posting_url=build_public_detail_url(job_id),
        employment_types=_employment_types(item),
        employment_term=_employment_term(item),
        work_arrangement=_work_arrangement(item),
        work_hours=_work_hours(item),
        observed_fact_fields=DETAIL_FACT_FIELDS,
        apply_mode="url" if apply_url else None,
        apply_url=apply_url,
        description=description,
        sections=sections,
        detail_url=build_public_detail_url(job_id),
        source_url=build_public_detail_url(job_id),
        provider_apply_url=apply_url,
        external_apply_url=apply_url,
    )


def _search_description(item: JsonMapping) -> str | None:
    if description := _description_from_known_fields(item):
        return make_search_snippet(description)
    return make_search_snippet(_search_metadata_summary(item))


def is_description_like_search_result(result: JobSearchResult) -> bool:
    snippet = normalize_text(result.snippet or "")
    return bool(snippet) and not _looks_like_noc_only_snippet(snippet) and not _looks_like_metadata_summary(snippet)


def _looks_like_noc_only_snippet(value: str) -> bool:
    prefix, separator, suffix = value.rpartition("(")
    code = suffix[:-1] if suffix.endswith(")") else ""
    return bool(prefix.strip()) and bool(separator) and code.isdigit() and len(code) == 5


def _looks_like_metadata_summary(value: str) -> bool:
        labels = (
            "Workplace:",
            "Hours:",
            "Period:",
            "Salary:",
            "Location:",
            "Source:",
            "Posted:",
            "Expires:",
        )
        return any(value.startswith(label) or f"; {label}" in value for label in labels)
    
    
def _search_metadata_summary(item: JsonMapping) -> str | None:
    parts: list[str] = []
    if workplace := _first_description_value(item.get("WorkplaceType")):
        parts.append(f"Workplace: {workplace}")
    if hours := _first_description_value(item.get("HoursOfWork")):
        parts.append(f"Hours: {hours}")
    if period := _first_description_value(item.get("PeriodOfEmployment")):
        parts.append(f"Period: {period}")
    if salary := _salary(item):
        parts.append(f"Salary: {salary}")
    if location := _location(item):
        parts.append(f"Location: {location}")
    if source := _source_summary(item):
        parts.append(source)
    if posted := _metadata_value(item.get("DatePosted")):
        parts.append(f"Posted: {posted}")
    if expires := _metadata_value(item.get("ExpireDate")):
        parts.append(f"Expires: {expires}")
    return "; ".join(parts) or None


def _source_summary(item: JsonMapping) -> str | None:
    if item.get("IsFederalJob") is True:
        return "Source: National Job Bank"
    external = item.get("ExternalSource")
    if not isinstance(external, Mapping):
        return None
    raw_sources = external.get("Source")
    if not isinstance(raw_sources, list):
        return None
    for raw_source in raw_sources:
        if not isinstance(raw_source, Mapping):
            continue
        if source := _clean_str(raw_source.get("Source")):
            return f"Source: {source}"
    return None


def _first_description_value(value: object) -> str | None:
    values = _description_values(value)
    return values[0] if values else None


def _detail_description(item: JsonMapping) -> str | None:
    if value := _description_from_known_fields(item):
        return value
    for section in _skill_categories(item):
        if section.heading in {"Tasks", "Skills", "Duties"}:
            return section.content
    return None


def _description_from_known_fields(item: JsonMapping) -> str | None:
    for key in ("ProgramDescription", "JobDescription", "Description", "ShortDescription", "Summary"):
        if value := _clean_str(item.get(key)):
            return value
    for key in ("JobDuties", "Duties", "Responsibilities"):
        values = _description_values(item.get(key))
        if values:
            return "; ".join(values)
    return None


def _detail_sections(item: JsonMapping, description: str | None) -> list[JobDetailSection]:
    sections: list[JobDetailSection] = []
    if description:
        sections.append(JobDetailSection(heading="Description", content=description))

    for section in _skill_categories(item):
        if section.heading != "Description":
            sections.append(section)

    benefits = _description_values(item.get("SalaryConditions"))
    if benefits:
        sections.append(JobDetailSection(heading="Benefits", content="; ".join(benefits)))

    if noc := _noc_content(item):
        sections.append(JobDetailSection(heading="NOC", content=noc))

    if apply_content := _apply_content(item):
        sections.append(JobDetailSection(heading="How to apply", content=apply_content))

    if metadata := _metadata_content(item):
        sections.append(JobDetailSection(heading="Job metadata", content=metadata))

    return _dedupe_sections(sections)


def _skill_categories(item: JsonMapping) -> list[JobDetailSection]:
    raw_categories = item.get("SkillCategories")
    if not isinstance(raw_categories, list):
        return []

    sections: list[JobDetailSection] = []
    for raw_category in raw_categories:
        if not isinstance(raw_category, Mapping):
            continue
        heading = "Skills"
        category = raw_category.get("Category")
        if isinstance(category, Mapping):
            heading = _clean_str(category.get("Name")) or heading

        raw_skills = raw_category.get("Skills")
        if not isinstance(raw_skills, list):
            continue
        skills = [_clean_str(value) for value in raw_skills]
        content = "; ".join(value for value in skills if value)
        if content:
            sections.append(JobDetailSection(heading=heading, content=content))
    return sections


def _metadata_content(item: JsonMapping) -> str | None:
    values: list[str] = []
    for label, key in (
        ("Positions available", "PositionsAvailable"),
        ("Start date", "StartDate"),
        ("Expires", "ExpireDate"),
        ("Last updated", "LastUpdated"),
    ):
        value = _metadata_value(item.get(key))
        if value:
            values.append(f"{label}: {value}")
    if item.get("IsFederalJob") is True:
        values.append("Source: National Job Bank")
    return "; ".join(values) or None


def _metadata_value(value: object) -> str | None:
    parsed_date = _parse_date(value)
    if parsed_date:
        return parsed_date.isoformat()
    return _clean_str(value)


def _apply_content(item: JsonMapping) -> str | None:
    values: list[str] = []
    if website := _clean_str(item.get("ApplyWebsite")):
        values.append(f"Online: {website}")
    if email := _clean_str(item.get("ApplyEmailAddress")):
        values.append(f"Email: {email}")
    if phone := _clean_str(item.get("ApplyPhoneNumber")):
        ext = _clean_str(item.get("ApplyPhoneNumberExt"))
        values.append(f"Phone: {phone}" + (f" ext. {ext}" if ext else ""))
    if fax := _clean_str(item.get("ApplyFaxNumber")):
        values.append(f"Fax: {fax}")

    mail = _address(
        item,
        prefix="ApplyMail",
        labels=("Street", "Room", "City", "Province", "PostalCode"),
    )
    if mail:
        values.append(f"By mail: {mail}")

    in_person = _address(
        item,
        prefix="ApplyPerson",
        labels=("Street", "Room", "City", "Province", "PostalCode"),
    )
    if in_person:
        values.append(f"In person: {in_person}")

    return "; ".join(values) or None


def _address(item: JsonMapping, *, prefix: str, labels: tuple[str, ...]) -> str | None:
    parts = [_clean_str(item.get(f"{prefix}{label}")) for label in labels]
    return ", ".join(part for part in parts if part) or None


def _apply_url(item: JsonMapping) -> str | None:
    website = _clean_str(item.get("ApplyWebsite"))
    if website and _is_specific_apply_url(website):
        return website
    email = _clean_str(item.get("ApplyEmailAddress"))
    if email and "@" in email:
        return f"mailto:{email}"
    return None


def _is_specific_apply_url(url: str) -> bool:
    try:
        parsed = URL(url)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.host:
        return False
    host = parsed.host.casefold()
    if host == "workbc.ca" or host.endswith(".workbc.ca"):
        return False
    path = parsed.path.rstrip("/")
    return bool(path or parsed.query_string or parsed.fragment)


def _noc_content(item: JsonMapping) -> str | None:
    group = _clean_str(item.get("NocGroup"))
    code = _clean_str(item.get("Noc2021"))
    if group and code and code not in group:
        return f"{group} — {code}"
    return group or code


def _salary(item: JsonMapping) -> str | None:
    return (
        _clean_str(item.get("SalarySummary"))
        or _clean_str(item.get("SalaryDescription"))
        or _salary_from_number(item.get("Salary"))
    )


def _salary_from_number(value: object) -> str | None:
    if isinstance(value, int):
        return f"${value:,}"
    if isinstance(value, float):
        if value.is_integer():
            return f"${int(value):,}"
        return f"${value:,.2f}"
    return None


def _location(item: JsonMapping) -> str | None:
    if item.get("IsVariousLocation") is True:
        various_province = _clean_str(item.get("Province")) or "BC"
        return f"Various locations, {various_province}"

    city = _clean_str(item.get("City"))
    province = _clean_str(item.get("Province"))
    if city and _city_already_has_region(city):
        return city
    if city and province:
        return f"{city}, {province}"
    if city:
        if _city_already_has_region(city):
            return city
        return f"{city}, BC"

    region = item.get("Region")
    if isinstance(region, list):
        regions: list[str] = []
        for value in region:
            if cleaned := _clean_str(value):
                regions.append(cleaned)
        return "; ".join(regions) or None
    return _clean_str(region)


def _city_already_has_region(city: str) -> bool:
    return bool(re.search(r",\s*(?:[A-Z]{2}|Texas)(?:\b|$)", city, re.IGNORECASE))


def _employment_types(item: JsonMapping) -> list[EmploymentType]:
    result: list[EmploymentType] = []
    for raw_value in _description_values(item.get("HoursOfWork")):
        for employment_type in normalize_employment_types(raw_value):
            if employment_type not in result:
                result.append(employment_type)
    return result


def _employment_term(item: JsonMapping) -> str | None:
    candidates: list[FactCandidate[str]] = []
    for key in ("PeriodOfEmployment", "EmploymentTerms"):
        for raw_value in _description_values(item.get(key)):
            value = normalize_employment_term(raw_value)
            if value is None and not normalize_employment_types(raw_value):
                value = normalize_text(raw_value) or None
            if value:
                candidates.append(
                    FactCandidate(
                        value=value,
                        authority=FactAuthority.PROVIDER_STRUCTURED,
                        source=f"workbc:{key}",
                    )
                )
    return reconcile_candidates(candidates).value


def _work_arrangement(item: JsonMapping) -> WorkArrangement | None:
    return normalize_work_arrangement(_first_description_value(item.get("WorkplaceType")))


def _work_hours(item: JsonMapping) -> str | None:
    values = [
        value
        for value in _description_values(item.get("HoursOfWork"))
        if not normalize_employment_types(value)
    ]
    return "; ".join(dedupe_strings(values, strip_chars="")) or None


def _description_values(value: object) -> list[str]:
    if isinstance(value, Mapping):
        return _description_values(value.get("Description"))
    if isinstance(value, list):
        values: list[str] = []
        for item in value:
            if cleaned := _clean_str(item):
                values.append(cleaned)
        return values
    cleaned = _clean_str(value)
    return [cleaned] if cleaned else []


def _parse_date(value: object) -> date | None:
    return parse_iso_date(value)


def _clean_str(value: object) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = normalize_text(str(value))
    return text or None


def _dedupe_sections(sections: list[JobDetailSection]) -> list[JobDetailSection]:
    return dedupe_sections(sections)
