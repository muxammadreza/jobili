from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from jobili.job_facts import EmploymentType, JobFactField, WorkArrangement

ApplyMode = Literal["url", "email", "in_person", "job_bank", "mail", "fax", "unknown"]


class JobResultItem(BaseModel):
    jobId: str = Field(description="Opaque job identifier; include this value in get_job_detail job_ids")
    title: str = Field(description="Job title")
    employer: str = Field(description="Employer name")
    location: str | None = Field(None, description="Job location")
    salary: str | None = Field(None, description="Salary range if available")
    postingDate: str | None = Field(None, description="Date posted")
    employmentTypes: list[EmploymentType] = Field(default_factory=list, description="Canonical employment types")
    employmentTerm: str | None = Field(None, description="Employment term such as Permanent or Temporary")
    workArrangement: WorkArrangement | None = Field(None, description="On-site, hybrid, or remote work arrangement")
    workHours: str | None = Field(None, description="Explicit work-hours value when available")
    snippet: str | None = Field(
        None,
        description="Plain-text search result snippet from the provider.",
    )
    applyUrl: str | None = Field(None, description="External application URL")
    postingUrl: str | None = Field(None, description="Canonical public posting page")
    closingDate: str | None = Field(None, description="Application closing date in ISO format")


class ProviderFailure(BaseModel):
    provider: str = Field(description="Provider name")
    reason: Literal["timeout", "unavailable", "rate_limited", "error"] = Field(description="Public failure category")


class SearchJobsOutput(BaseModel):
    totalResults: int = Field(description="Number of results returned")
    results: list[JobResultItem] = Field(description="Matching job listings with opaque job IDs")
    providerFailures: list[ProviderFailure] = Field(default_factory=list, description="Provider search failures")
    capped: bool = Field(False, description="Whether any provider returned its requested maximum")


class JobDetailSection(BaseModel):
    heading: str | None = Field(None, description="Section heading if available")
    content: str = Field(description="Plain-text section content")


JobDetailStatus = Literal["full", "stale_full", "employer_page", "listing_fallback", "summary_only"]


class JobDetailOutput(BaseModel):
    model_config = ConfigDict(from_attributes=True, validate_by_alias=True, validate_by_name=True)

    jobId: str = Field(description="Opaque job identifier returned by search_jobs")
    detailStatus: JobDetailStatus = Field(
        default="full",
        description=(
            "Detail quality: full (the provider's job text), stale cached full detail, employer_page (job text "
            "read from the linked employer, ATS, or job-board posting page), search-listing fallback, or "
            "summary_only (the provider holds only a summary such as NOC, work arrangement, and how to apply, "
            "and the linked posting page could not be read; there are no duties or requirements)."
        ),
    )
    title: str = Field(description="Job title")
    employer: str = Field(description="Employer name")
    location: str | None = Field(None, description="Job location")
    salary: str | None = Field(None, description="Salary range if available")
    postingDate: str | None = Field(
        default=None,
        validation_alias=AliasChoices("postingDate", "posting_date"),
        description="Date posted if available",
    )
    employmentTypes: list[EmploymentType] = Field(
        default_factory=list,
        validation_alias=AliasChoices("employmentTypes", "employment_types"),
        description="Canonical employment types; may contain more than one value",
    )
    employmentTerm: str | None = Field(
        default=None,
        validation_alias=AliasChoices("employmentTerm", "employment_term"),
        description="Employment term such as Permanent or Temporary",
    )
    workArrangement: WorkArrangement | None = Field(
        default=None,
        validation_alias=AliasChoices("workArrangement", "work_arrangement"),
        description="On-site, hybrid, or remote work arrangement",
    )
    workHours: str | None = Field(
        default=None,
        validation_alias=AliasChoices("workHours", "work_hours"),
        description="Explicit work-hours value when available",
    )
    applyUrl: str | None = Field(
        default=None,
        validation_alias=AliasChoices("applyUrl", "apply_url"),
        description="External application URL if available",
    )
    applyVia: str | None = Field(
        default=None,
        validation_alias=AliasChoices("applyVia", "apply_via"),
        description=(
            "Job aggregator that applyUrl points to (for example ZipRecruiter) when the posting only links to an "
            "aggregator listing rather than the employer's own application page"
        ),
    )
    applyMode: ApplyMode | None = Field(
        None, validation_alias=AliasChoices("applyMode", "apply_mode"), description="Structured application method"
    )
    howToApply: str | None = Field(
        None,
        validation_alias=AliasChoices("howToApply", "how_to_apply"),
        description="Provider application instructions",
    )
    closingDate: date | None = Field(
        None, validation_alias=AliasChoices("closingDate", "closing_date"), description="Application closing date"
    )
    vacancies: int | None = Field(None, description="Number of vacancies")
    directApply: bool | None = Field(
        None,
        validation_alias=AliasChoices("directApply", "direct_apply"),
        description="Whether direct application is offered",
    )
    postedOnJobBank: bool | None = Field(
        None,
        validation_alias=AliasChoices("postedOnJobBank", "posted_on_jobbank"),
        description="Whether posted directly on Job Bank",
    )
    postingUrl: str | None = Field(
        None, validation_alias=AliasChoices("postingUrl", "posting_url"), description="Canonical public posting page"
    )
    description: str | None = Field(None, description="Plain-text job description if available")
    sections: list[JobDetailSection] = Field(default_factory=list, description="Structured plain-text detail sections")


class JobDetailFailure(BaseModel):
    jobId: str = Field(description="Opaque job identifier whose detail fetch failed")
    message: str = Field(description="Public-safe explanation of the detail fetch failure")


class JobDetailsOutput(BaseModel):
    requestedCount: int = Field(description="Number of job IDs requested")
    totalResults: int = Field(description="Number of job details returned successfully")
    failedCount: int = Field(description="Number of requested job details that failed")
    results: list[JobDetailOutput] = Field(description="Successful job details, in the same order as requested IDs")
    failures: list[JobDetailFailure] = Field(
        default_factory=list,
        description="Per-job failures, in the same order as requested IDs",
    )


class JobSearchResult(BaseModel):
    provider_id: str
    provider_job_id: str
    title: str
    employer: str
    location: str | None = None
    salary: str | None = None
    posting_date: date | None = None
    employment_types: list[EmploymentType] = Field(default_factory=list)
    employment_term: str | None = None
    work_arrangement: WorkArrangement | None = None
    work_hours: str | None = None
    snippet: str | None = None
    apply_url: str | None = None
    detail_url: str
    direct_apply: bool | None = None
    posted_on_jobbank: bool | None = None
    posting_url: str | None = None
    closing_date: date | None = None
    source_url: str | None = None
    provider_apply_url: str | None = None
    external_apply_url: str | None = None


class JobDetail(BaseModel):
    provider_id: str
    provider_job_id: str
    title: str
    employer: str
    location: str | None = None
    salary: str | None = None
    posting_date: date | None = None
    employment_types: list[EmploymentType] = Field(default_factory=list)
    employment_term: str | None = None
    work_arrangement: WorkArrangement | None = None
    work_hours: str | None = None
    apply_mode: ApplyMode | None = None
    how_to_apply: str | None = None
    closing_date: date | None = None
    vacancies: int | None = None
    direct_apply: bool | None = None
    posted_on_jobbank: bool | None = None
    posting_url: str | None = None
    observed_fact_fields: frozenset[JobFactField] = Field(default_factory=frozenset, exclude=True)
    apply_url: str | None = None
    description: str | None = None
    brief_description: str | None = None
    sections: list[JobDetailSection] = Field(default_factory=list)
    detail_url: str | None = None
    source_url: str | None = None
    provider_apply_url: str | None = None
    external_apply_url: str | None = None
