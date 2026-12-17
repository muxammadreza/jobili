from __future__ import annotations

import unicodedata
from decimal import Decimal
from enum import IntEnum, StrEnum

from pydantic import BaseModel, ConfigDict, Field

from jobili.text import normalize_text


class EmploymentType(StrEnum):
    FULL_TIME = "FULL_TIME"
    PART_TIME = "PART_TIME"
    CONTRACTOR = "CONTRACTOR"
    TEMPORARY = "TEMPORARY"
    INTERN = "INTERN"
    VOLUNTEER = "VOLUNTEER"
    PER_DIEM = "PER_DIEM"
    OTHER = "OTHER"


class WorkArrangement(StrEnum):
    ONSITE = "ONSITE"
    HYBRID = "HYBRID"
    REMOTE = "REMOTE"


class JobFactField(StrEnum):
    SALARY = "salary"
    EMPLOYMENT_TYPES = "employment_types"
    EMPLOYMENT_TERM = "employment_term"
    WORK_ARRANGEMENT = "work_arrangement"
    WORK_HOURS = "work_hours"


DETAIL_FACT_FIELDS: frozenset[JobFactField] = frozenset(JobFactField)


class FactAuthority(IntEnum):
    CACHE = 10
    LISTING_METADATA = 20
    PROVIDER_HEADER = 30
    PROVIDER_STRUCTURED = 40
    EMPLOYER_LABELED_CONTENT = 50
    EMPLOYER_STRUCTURED = 60


class FactCandidate[T](BaseModel):
    model_config = ConfigDict(frozen=True)

    value: T
    authority: FactAuthority
    source: str = Field(min_length=1)


class FactResolution[T](BaseModel):
    model_config = ConfigDict(frozen=True)

    value: T | None = None
    authority: FactAuthority | None = None
    conflict: bool = False
    sources: tuple[str, ...] = ()


class Compensation(BaseModel):
    model_config = ConfigDict(frozen=True)

    min_amount: Decimal | None = None
    max_amount: Decimal | None = None
    currency: str | None = None
    unit: str | None = None
    raw_text: str | None = None


class CanonicalJobFacts(BaseModel):
    model_config = ConfigDict(frozen=True)

    employment_types: list[EmploymentType] = Field(default_factory=list)
    employment_term: str | None = None
    work_arrangement: WorkArrangement | None = None
    work_hours: str | None = None
    compensation: Compensation | None = None
    conflicted_fields: frozenset[str] = frozenset()


_EMPLOYMENT_ALIASES: tuple[tuple[EmploymentType, tuple[str, ...]], ...] = (
    (EmploymentType.FULL_TIME, ("full time", "fulltime")),
    (EmploymentType.PART_TIME, ("part time", "parttime")),
    (EmploymentType.CONTRACTOR, ("contractor", "contract")),
    (EmploymentType.TEMPORARY, ("temporary", "term position")),
    (EmploymentType.INTERN, ("internship", "intern")),
    (EmploymentType.VOLUNTEER, ("volunteer",)),
    (EmploymentType.PER_DIEM, ("per diem",)),
    (EmploymentType.OTHER, ("casual",)),
)

_WORK_ARRANGEMENT_ALIASES: tuple[tuple[WorkArrangement, tuple[str, ...]], ...] = (
    (WorkArrangement.HYBRID, ("hybrid", "hybrid work", "hybrid workplace")),
    (
        WorkArrangement.REMOTE,
        ("remote", "remote work", "virtual", "virtual job", "work from home", "telecommute"),
    ),
    (WorkArrangement.ONSITE, ("on site", "onsite", "on site only", "in person")),
)

_EMPLOYMENT_TERM_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Permanent", ("permanent employment", "permanent")),
    ("Temporary", ("temporary employment", "temporary")),
    ("Seasonal", ("seasonal employment", "seasonal")),
    ("Fixed term", ("fixed term", "term employment")),
)


def normalize_employment_types(value: str | None) -> list[EmploymentType]:
    normalized = _normalize_fact_text(value)
    if not normalized:
        return []

    padded = f" {normalized} "
    result: list[EmploymentType] = []
    for employment_type, aliases in _EMPLOYMENT_ALIASES:
        if any(_contains_phrase(padded, alias) for alias in aliases):
            result.append(employment_type)
    return result


def normalize_employment_term(value: str | None) -> str | None:
    normalized = _normalize_fact_text(value)
    if not normalized:
        return None

    padded = f" {normalized} "
    for canonical, aliases in _EMPLOYMENT_TERM_ALIASES:
        if any(_contains_phrase(padded, alias) for alias in aliases):
            return canonical
    return None


def normalize_work_arrangement(value: str | None) -> WorkArrangement | None:
    normalized = _normalize_fact_text(value)
    if not normalized:
        return None

    padded = f" {normalized} "
    for arrangement, aliases in _WORK_ARRANGEMENT_ALIASES:
        if any(_contains_phrase(padded, alias) for alias in aliases):
            return arrangement
    return None


def work_arrangement_display(value: WorkArrangement) -> str:
    return {
        WorkArrangement.ONSITE: "On-site",
        WorkArrangement.HYBRID: "Hybrid",
        WorkArrangement.REMOTE: "Remote",
    }[value]


def reconcile_candidates[T](candidates: list[FactCandidate[T]]) -> FactResolution[T]:
    if not candidates:
        return FactResolution()

    authority = max(candidate.authority for candidate in candidates)
    authoritative = [candidate for candidate in candidates if candidate.authority is authority]
    first_value = authoritative[0].value
    conflict = any(candidate.value != first_value for candidate in authoritative[1:])
    sources = tuple(dict.fromkeys(candidate.source for candidate in authoritative))
    if conflict:
        return FactResolution(authority=authority, conflict=True, sources=sources)
    return FactResolution(value=first_value, authority=authority, sources=sources)


def _normalize_fact_text(value: str | None) -> str:
    if not value:
        return ""
    text = unicodedata.normalize("NFKC", normalize_text(value)).casefold()
    for separator in ("-", "_", "/", ";", ",", ":", "(", ")"):
        text = text.replace(separator, " ")
    return " ".join(text.split())


def _contains_phrase(padded_text: str, phrase: str) -> bool:
    return f" {phrase} " in padded_text
