"""Whether a provider detail carries the posting's job text or only a summary of it.

Job Bank partner listings ("View the full job posting on ...") hold a work arrangement, a NOC,
and an advertised-until date; WorkBC externally sourced jobs hold a NOC and how to apply. Both
are complete provider answers with no duties or requirements in them. Counting only the
sections that describe the job (not occupation codes, dates, apply instructions, benefits, or
hiring-support programs) tells those apart from a posting with a real body.
"""

from __future__ import annotations

import re

from jobili.models import JobDetail, JobDetailSection

# Section added when the job text was read from the linked posting page; it marks the provenance.
LINKED_DESCRIPTION_HEADING = "Description (linked posting page)"

_METADATA_HEADINGS = frozenset(
    {
        "noc",
        "how to apply",
        "job metadata",
        "advertised until",
        "benefits",
        "employment terms options",
        "government programs",
        "green job",
    }
)
_METADATA_HEADING_PREFIXES = ("support for ", "supports for ")
_WORK_ARRANGEMENT_RE = re.compile(r"^\s*work arrangement:\s*[\w -]{1,30}?\s*(?:[;.]|$)", re.IGNORECASE)


def job_text_chars(detail: JobDetail) -> int:
    """Characters of job text: the description or the descriptive sections, whichever is longer."""
    description = _without_metadata(detail.description)
    described = 0
    for section in detail.sections:
        heading = (section.heading or "").strip().casefold()
        if _is_metadata_heading(heading):
            continue
        if heading == "description":
            # Job Bank and WorkBC repeat the other sections inside "Description".
            description = max(description, _without_metadata(section.content), key=len)
            continue
        described += len(section.content.strip())
    return max(len(description), described)


def is_summary_only(detail: JobDetail, *, min_chars: int) -> bool:
    return job_text_chars(detail) < min_chars


def has_linked_description(detail: JobDetail) -> bool:
    return any(section.heading == LINKED_DESCRIPTION_HEADING for section in detail.sections)


def with_linked_description(detail: JobDetail, text: str) -> JobDetail:
    """The provider detail with the linked page's job text as its description."""
    sections = [JobDetailSection(heading=LINKED_DESCRIPTION_HEADING, content=text)]
    sections.extend(
        section
        for section in detail.sections
        if (section.heading or "").strip().casefold() != "description" and section.heading != LINKED_DESCRIPTION_HEADING
    )
    return detail.model_copy(update={"description": text, "sections": sections})


def _is_metadata_heading(heading: str) -> bool:
    return heading in _METADATA_HEADINGS or heading.startswith(_METADATA_HEADING_PREFIXES)


def _without_metadata(value: str | None) -> str:
    return _WORK_ARRANGEMENT_RE.sub("", value or "").strip()
