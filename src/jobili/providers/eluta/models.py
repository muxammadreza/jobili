from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from jobili.job_facts import EmploymentType, WorkArrangement
from jobili.models import JobDetailSection


class _ElutaContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ElutaSearchItem(_ElutaContractModel):
    title: str = Field(min_length=1)
    link: str = Field(min_length=1)
    employer: str = ""
    rating: int | None
    location: str = ""
    description: str = ""
    guid: str = Field(pattern=r"^[a-f0-9]{32}$")
    provider_job_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    slug: str
    source_url: str = Field(min_length=1)
    detail_url: str = Field(min_length=1)
    provider_apply_url: str | None
    pub_date: datetime | None


class ElutaSearchPage(_ElutaContractModel):
    total_results: int = Field(ge=0)
    start_index: int = Field(ge=0)
    items_per_page: int = Field(gt=0)
    items: list[ElutaSearchItem] = Field(default_factory=list)


class ElutaAjaxDetail(_ElutaContractModel):
    provider_job_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    title: str
    employer: str = ""
    location: str | None
    salary: str | None
    employment_types: list[EmploymentType] = Field(default_factory=list)
    employment_term: str | None = None
    work_arrangement: WorkArrangement | None = None
    work_hours: str | None = None
    description: str
    sections: list[JobDetailSection] = Field(default_factory=list)
    provider_apply_url: str | None
