from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Literal

from pydantic import BaseModel, Field

from jobili.job_facts import EmploymentType, WorkArrangement


class JobBankMunicipalityRecord(BaseModel):
    municipality_id: int
    province_code: str
    name: str
    normalized_name: str
    job_count: int | None = None
    source_url: str | None = None


class JobBankSearchParams(BaseModel):
    keywords: str
    page: int = Field(default=1, ge=1)
    sort: Literal["D", "M", "P"] = "D"
    province_code: str | None = None
    municipality_id: int | None = None
    radius_km: int | None = None
    fage: int | None = None


@dataclass(frozen=True, slots=True)
class JobBankSearchCard:
    posting_id: str
    title: str
    detail_url: str
    employer: str | None = None
    location: str | None = None
    salary: str | None = None
    date_posted: date | None = None
    snippet: str | None = None
    work_arrangement: str | None = None
    has_direct_apply: bool = False
    is_posted_on_jobbank: bool = False
    is_new: bool = False
    source_attribution: str | None = None


@dataclass(frozen=True, slots=True)
class JobBankSearchPage:
    cards: list[JobBankSearchCard] = field(default_factory=list)
    total_results: int | None = None
    # The keywords Job Bank says it searched (its "Remove keyword" chips). Job Bank maps query words
    # to its own concepts and silently drops words and phrases it cannot map; an empty tuple on a
    # keyword search means it ignored the keywords and listed every posting.
    searched_keywords: tuple[str, ...] = ()
    page_title: str = ""


@dataclass(frozen=True, slots=True)
class JobBankDetailPayload:
    posting_id: str
    title: str
    employer: str | None = None
    internal_jobbank_id: str | None = None
    location: str | None = None
    salary: str | None = None
    posting_date: date | None = None
    employment_types: list[EmploymentType] = field(default_factory=list)
    employment_term: str | None = None
    work_arrangement: WorkArrangement | None = None
    work_hours: str | None = None
    schedule: list[str] = field(default_factory=list)
    start_date: str | None = None
    vacancies: str | None = None
    education: str | None = None
    experience: str | None = None
    languages: list[str] = field(default_factory=list)
    benefits: list[str] = field(default_factory=list)
    responsibilities: list[str] = field(default_factory=list)
    noc_code: str | None = None
    noc_title: str | None = None
    advertised_until: date | None = None
    how_to_apply: str | None = None
    application_text: str | None = None
    apply_mode: Literal["url", "email", "in_person", "job_bank", "mail", "fax", "unknown"] | None = None
    direct_apply: bool | None = None
    posted_on_jobbank: bool | None = None
    source_attribution: str | None = None
    description: str | None = None
    expired: bool = False
