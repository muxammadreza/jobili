from __future__ import annotations

import logging
import re
from datetime import date

from parsel import Selector
from yarl import URL

from jobili.collections import dedupe_strings
from jobili.extractors.html import first_visible_text, visible_text
from jobili.extractors.job_posting import compensation_to_display, job_posting_facts
from jobili.extractors.structured_data import extract_job_postings
from jobili.geo import clean_location
from jobili.job_facts import (
    CanonicalJobFacts,
    FactAuthority,
    FactCandidate,
    normalize_employment_term,
    normalize_employment_types,
    normalize_work_arrangement,
    reconcile_candidates,
)
from jobili.models import ApplyMode
from jobili.text import normalize_text

from .constants import JOB_BANK_NUMBER_RE, NOC_RE
from .models import JobBankDetailPayload
from .parsing import brief_salary, brief_value, field_value, normalize_salary_display, parse_date

_HEADING_LEVELS = {"h2": 2, "h3": 3, "h4": 4}
_JOBBANK_INTERNAL_APPLY_HOSTS = ("jobbank.gc.ca", "guichetemplois.gc.ca")
log = logging.getLogger(__name__)


def _brief_location(brief: Selector) -> str:
    locality = first_visible_text(brief, "[property='addressLocality']")
    region = first_visible_text(brief, "[property='addressRegion']")
    postal_code = first_visible_text(brief, "[property='postalCode']")
    parts = []
    if locality and region:
        parts.append(f"{locality}, {region}")
    elif value := brief_value(brief, "Location"):
        parts.append(clean_location(value))
    current = " ".join(parts)
    if postal_code and postal_code not in current:
        parts.append(postal_code)
    return normalize_text(" ".join(parts))


def _heading_level(node: Selector) -> int:
    tag = getattr(node.root, "tag", "")
    return _HEADING_LEVELS.get(str(tag).casefold(), 99)


def _following_section_siblings(heading: Selector) -> list[Selector]:
    heading_level = _heading_level(heading)
    siblings: list[Selector] = []
    for sibling in heading.xpath("following-sibling::*"):
        tag = str(getattr(sibling.root, "tag", "")).casefold()
        if tag in _HEADING_LEVELS and _heading_level(sibling) <= heading_level:
            break
        siblings.append(sibling)
    return siblings


def _matching_heading(selector: Selector, *headings: str) -> Selector | None:
    wanted = {heading.casefold() for heading in headings}
    for heading in selector.css("h2, h3, h4"):
        heading_text = visible_text(heading).casefold()
        if heading_text in wanted:
            return heading
    return None


def _section_after_heading(selector: Selector, *headings: str) -> str | None:
    heading = _matching_heading(selector, *headings)
    if heading is None:
        return None
    parts = [visible_text(sibling).strip() for sibling in _following_section_siblings(heading)]
    value = normalize_text(" ".join(part for part in parts if part))
    return value or None


def _dedupe(values: list[str]) -> list[str]:
    return dedupe_strings(values)


def _list_after_heading(selector: Selector, *headings: str) -> list[str]:
    heading = _matching_heading(selector, *headings)
    if heading is None:
        return []

    values: list[str] = []
    for sibling in _following_section_siblings(heading):
        if str(getattr(sibling.root, "tag", "")).casefold() in _HEADING_LEVELS:
            continue
        item_values = [visible_text(item) for item in sibling.css("li")]
        if item_values:
            values.extend(item_values)
            continue
        text = visible_text(sibling)
        if text:
            values.append(text)

    if values:
        return _dedupe(values)

    value = _section_after_heading(selector, *headings)
    if not value:
        return []
    return _dedupe([piece for piece in re.split(r"\s{2,}|;|•", value) if piece.strip(" ;,")]) or [value]


def _noc_info(selector: Selector) -> tuple[str | None, str | None]:
    for link in selector.css("a[href*='/marketreport/jobs/']"):
        text = visible_text(link)
        match = NOC_RE.search(text)
        if not match:
            continue
        title = normalize_text(NOC_RE.sub("", text)).strip(" -–—:;,.")
        return title or None, match.group(1)
    return None, None


def _advertised_until(selector: Selector) -> date | None:
    value = _section_after_heading(selector, "Advertised until")
    return parse_date(value or "")


def _usable_apply_href(href: str) -> str | None:
    href = normalize_text(href)
    if not href or href.startswith("#") or "foreign-candidates" in href.casefold():
        return None
    if href.startswith("mailto:"):
        address = href.removeprefix("mailto:").split("?", 1)[0]
        return href if "@" in address else None
    if href.startswith("//"):
        href = f"https:{href}"
    if not href.startswith(("http://", "https://")):
        return None
    parsed = URL(href)
    host = (parsed.host or "").casefold()
    if any(host == internal_host or host.endswith(f".{internal_host}") for internal_host in _JOBBANK_INTERNAL_APPLY_HOSTS):
        return None
    return href


def _how_to_apply(selector: Selector) -> str | None:
    for node in selector.css("#applynow, .how-to-apply, .job-posting-detail-apply, #howtoapply, .howtoapply"):
        for href in node.css('a[href^="http"]::attr(href), a[href^="//"]::attr(href), a[href^="mailto:"]::attr(href)').getall():
            if usable := _usable_apply_href(href):
                return usable
        text = visible_text(node)
        email = re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", text)
        if email:
            return f"mailto:{email.group(0)}"
    return None


def parse_detail_page(html: str, posting_id: str) -> JobBankDetailPayload | None:
    if not html:
        return None
    lowered = html.casefold()
    if "jobpostingexpired" in lowered or "job posting no longer advertised" in lowered:
        return JobBankDetailPayload(posting_id=posting_id, title="Expired", expired=True)

    selector = Selector(text=html)
    structured_postings = extract_job_postings(html)
    structured_facts = job_posting_facts(structured_postings[0]) if structured_postings else CanonicalJobFacts()
    main_text = visible_text(selector.css("main")[0]) if selector.css("main") else visible_text(selector)
    brief = selector.css(".job-posting-brief")
    brief_node = brief[0] if brief else None

    title = (
        first_visible_text(selector, "[property='title']")
        or first_visible_text(selector, "main h1")
        or first_visible_text(selector, "h1")
    )
    if not title:
        return None

    employer = (
        first_visible_text(selector, "[property='hiringOrganization'] [property='name']")
        or first_visible_text(selector, "[property='hiringOrganization']")
        or selector.xpath("normalize-space(//p[contains(., 'Posted on')]//strong[1])").get()
        or first_visible_text(selector, ".business")
        or None
    )

    internal_id_match = JOB_BANK_NUMBER_RE.search(main_text)
    noc_title, noc_code = _noc_info(selector)
    if noc_code is None:
        noc_match = NOC_RE.search(main_text)
        noc_code = noc_match.group(1) if noc_match else None

    employment_text = None
    location = None
    salary = None
    work_arrangement = None
    vacancies = None
    source = None
    start_date = None
    if brief_node is not None:
        location = _brief_location(brief_node) or None
        salary = brief_salary(brief_node) or None
        employment_text = first_visible_text(brief_node, "[property='employmentType']") or brief_value(
            brief_node, "Terms of employment"
        )
        work_arrangement = brief_value(brief_node, "Work location") or None
        vacancies = brief_value(brief_node, "vacancies") or None
        source = brief_value(brief_node, "Source") or None

    for item in selector.css("main li"):
        text = visible_text(item)
        lower = text.casefold()
        if lower.startswith("location") and not location:
            location = clean_location(field_value(text, "Location"))
        elif lower.startswith("salary") and not salary:
            salary = normalize_salary_display(field_value(text, "Salary"))
        elif lower.startswith("terms of employment") and not employment_text:
            employment_text = field_value(text, "Terms of employment")
        elif lower.startswith("starts as soon"):
            start_date = text

    education = _section_after_heading(selector, "Education")
    experience = _section_after_heading(selector, "Experience")
    languages = _list_after_heading(selector, "Languages")
    benefits = _list_after_heading(selector, "Benefits", "Health benefits", "Other benefits")
    responsibilities = _list_after_heading(selector, "Responsibilities", "Tasks")
    how_to_apply = _how_to_apply(selector)
    apply_nodes = selector.css("#applynow, .how-to-apply, .job-posting-detail-apply, #howtoapply, .howtoapply")
    application_text = " ".join(visible_text(node) for node in apply_nodes).strip() or None
    if application_text:
        application_text = " ".join(word for word in application_text.split() if not word.lower().startswith(("http://", "https://", "//"))) or None
    lowered_apply = (application_text or "").casefold()
    apply_mode: ApplyMode | None = None
    if how_to_apply and how_to_apply.startswith("mailto:") or "by email" in lowered_apply:
        apply_mode = "email"
    elif "in person" in lowered_apply:
        apply_mode = "in_person"
    elif "by mail" in lowered_apply:
        apply_mode = "mail"
    elif "by fax" in lowered_apply:
        apply_mode = "fax"
    elif "direct apply" in lowered_apply:
        apply_mode = "job_bank"
    elif how_to_apply:
        apply_mode = "url"
    elif application_text and lowered_apply != "show how to apply":
        apply_mode = "unknown"
    posting_date_text = (
        first_visible_text(selector, "[property='datePosted']")
        or first_visible_text(selector, ".date")
        or (brief_value(brief_node, "Date posted") if brief_node else "")
    )
    advertised_until = _advertised_until(selector)
    structured_salary = compensation_to_display(structured_facts.compensation)
    visible_employment_types = normalize_employment_types(employment_text)
    visible_work_arrangement = normalize_work_arrangement(work_arrangement)
    visible_salary = normalize_salary_display(salary or "") or None

    employment_resolution = reconcile_candidates(
        [
            *(
                [
                    FactCandidate(
                        value=structured_facts.employment_types,
                        authority=FactAuthority.PROVIDER_STRUCTURED,
                        source="jobbank:structured:employmentType",
                    )
                ]
                if structured_facts.employment_types
                else []
            ),
            *(
                [
                    FactCandidate(
                        value=visible_employment_types,
                        authority=FactAuthority.PROVIDER_HEADER,
                        source="jobbank:visible:employmentType",
                    )
                ]
                if visible_employment_types
                else []
            ),
        ]
    )
    work_arrangement_resolution = reconcile_candidates(
        [
            *(
                [
                    FactCandidate(
                        value=structured_facts.work_arrangement,
                        authority=FactAuthority.PROVIDER_STRUCTURED,
                        source="jobbank:structured:jobLocationType",
                    )
                ]
                if structured_facts.work_arrangement
                else []
            ),
            *(
                [
                    FactCandidate(
                        value=visible_work_arrangement,
                        authority=FactAuthority.PROVIDER_HEADER,
                        source="jobbank:visible:workLocation",
                    )
                ]
                if visible_work_arrangement
                else []
            ),
        ]
    )
    salary_resolution = reconcile_candidates(
        [
            *(
                [
                    FactCandidate(
                        value=structured_salary,
                        authority=FactAuthority.PROVIDER_STRUCTURED,
                        source="jobbank:structured:baseSalary",
                    )
                ]
                if structured_salary
                else []
            ),
            *(
                [
                    FactCandidate(
                        value=visible_salary,
                        authority=FactAuthority.PROVIDER_HEADER,
                        source="jobbank:visible:salary",
                    )
                ]
                if visible_salary
                else []
            ),
        ]
    )
    _log_fact_disagreement(
        "employment_types",
        structured_facts.employment_types,
        visible_employment_types,
    )
    _log_fact_disagreement(
        "work_arrangement",
        structured_facts.work_arrangement,
        visible_work_arrangement,
    )
    _log_fact_disagreement("salary", structured_salary, visible_salary)

    return JobBankDetailPayload(
        posting_id=posting_id,
        title=title,
        employer=employer,
        internal_jobbank_id=internal_id_match.group(1) if internal_id_match else None,
        location=clean_location(location or "") or None,
        salary=salary_resolution.value,
        posting_date=parse_date(posting_date_text),
        employment_types=employment_resolution.value or [],
        employment_term=normalize_employment_term(employment_text),
        work_arrangement=work_arrangement_resolution.value,
        start_date=start_date,
        vacancies=vacancies,
        education=education,
        experience=experience,
        languages=languages,
        benefits=benefits,
        responsibilities=responsibilities,
        noc_code=noc_code,
        noc_title=noc_title,
        advertised_until=advertised_until,
        how_to_apply=how_to_apply,
        application_text=application_text,
        apply_mode=apply_mode,
        direct_apply=True if "direct apply" in lowered_apply else None,
        source_attribution=source,
        description=None,
    )


def _log_fact_disagreement(field: str, structured: object, visible: object) -> None:
    if structured and visible and structured != visible:
        log.warning(
            "job_fact_source_disagreement",
            extra={"provider": "jobbank", "field": field, "sources": ("structured", "visible")},
        )
