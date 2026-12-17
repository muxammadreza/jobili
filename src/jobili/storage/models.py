from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from jobili.cache_identity import DetailCacheIdentity, detail_cache_identity_from_urls
from jobili.job_facts import EmploymentType, JobFactField, WorkArrangement
from jobili.models import ApplyMode, JobDetail, JobDetailSection, JobSearchResult
from jobili.providers.policy import provider_policy


class _PersistedModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _ensure_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("persisted datetimes must be timezone-aware")
    return value


class PersistedJobAlias(_PersistedModel):
    schema_version: Literal[1] = 1
    opaque_id: str
    provider_id: str
    provider_job_id: str
    source_url: str | None = None
    detail_url: str | None = None
    provider_apply_url: str | None = None
    external_apply_url: str | None = None
    created_at: datetime
    updated_at: datetime

    _created_aware = field_validator("created_at")(_ensure_aware)
    _updated_aware = field_validator("updated_at")(_ensure_aware)


class PersistedJobDetail(_PersistedModel):
    schema_version: Literal[2] = 2
    opaque_id: str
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
    brief_description: str | None = None
    apply_url: str | None = None
    source_url: str | None = None
    detail_url: str | None = None
    provider_apply_url: str | None = None
    external_apply_url: str | None = None
    description: str | None = None
    sections: list[JobDetailSection] = Field(default_factory=list)
    is_full_detail: bool = False
    detail_fetched_at: datetime | None = None
    detail_expires_at: datetime | None = None
    detail_cache_identity: DetailCacheIdentity | None = None
    last_seen_at: datetime
    last_accessed_at: datetime | None = None
    access_count: int = 0
    fetch_error: str | None = None
    created_at: datetime
    updated_at: datetime

    @field_validator(
        "detail_fetched_at",
        "detail_expires_at",
        "last_seen_at",
        "last_accessed_at",
        "created_at",
        "updated_at",
    )
    @classmethod
    def validate_datetimes(cls, value: datetime | None) -> datetime | None:
        return _ensure_aware(value) if value is not None else None

    @classmethod
    def from_search(cls, opaque_id: str, result: JobSearchResult, *, now: datetime) -> PersistedJobDetail:
        return cls(
            opaque_id=opaque_id,
            provider_id=result.provider_id,
            provider_job_id=result.provider_job_id,
            title=result.title,
            employer=result.employer,
            location=result.location,
            salary=result.salary,
            posting_date=result.posting_date,
            employment_types=list(result.employment_types),
            employment_term=result.employment_term,
            work_arrangement=result.work_arrangement,
            work_hours=result.work_hours,
            direct_apply=result.direct_apply,
            posted_on_jobbank=result.posted_on_jobbank,
            posting_url=result.posting_url,
            closing_date=result.closing_date,
            brief_description=result.snippet,
            apply_url=result.apply_url,
            source_url=result.source_url,
            detail_url=result.detail_url,
            provider_apply_url=result.provider_apply_url,
            external_apply_url=result.external_apply_url,
            last_seen_at=now,
            created_at=now,
            updated_at=now,
        )

    def merge_search(self, result: JobSearchResult, *, now: datetime) -> PersistedJobDetail:
        return self.model_copy(
            update={
                "title": result.title,
                "employer": result.employer,
                "location": result.location if result.location is not None else self.location,
                "salary": result.salary if result.salary is not None else self.salary,
                "posting_date": result.posting_date if result.posting_date is not None else self.posting_date,
                "employment_types": list(result.employment_types) if result.employment_types else self.employment_types,
                "employment_term": result.employment_term if result.employment_term is not None else self.employment_term,
                "work_arrangement": (
                    result.work_arrangement if result.work_arrangement is not None else self.work_arrangement
                ),
                "work_hours": result.work_hours if result.work_hours is not None else self.work_hours,
                "direct_apply": result.direct_apply if result.direct_apply is not None else self.direct_apply,
                "posted_on_jobbank": result.posted_on_jobbank if result.posted_on_jobbank is not None else self.posted_on_jobbank,
                "posting_url": result.posting_url or self.posting_url,
                "closing_date": result.closing_date or self.closing_date,
                "brief_description": result.snippet,
                "apply_url": result.apply_url or self.apply_url,
                "source_url": result.source_url or self.source_url,
                "detail_url": result.detail_url or self.detail_url,
                "provider_apply_url": result.provider_apply_url or self.provider_apply_url,
                "external_apply_url": result.external_apply_url or self.external_apply_url,
                "last_seen_at": now,
                "updated_at": now,
            }
        )

    def merge_full(self, detail: JobDetail, *, now: datetime, ttl_seconds: int) -> PersistedJobDetail:
        return self.model_copy(
            update={
                "title": detail.title,
                "employer": detail.employer,
                "location": detail.location if detail.location is not None else self.location,
                "salary": detail.salary if JobFactField.SALARY in detail.observed_fact_fields else self.salary,
                "posting_date": detail.posting_date if detail.posting_date is not None else self.posting_date,
                "employment_types": (
                    list(detail.employment_types)
                    if JobFactField.EMPLOYMENT_TYPES in detail.observed_fact_fields
                    else self.employment_types
                ),
                "employment_term": (
                    detail.employment_term
                    if JobFactField.EMPLOYMENT_TERM in detail.observed_fact_fields
                    else self.employment_term
                ),
                "work_arrangement": (
                    detail.work_arrangement
                    if JobFactField.WORK_ARRANGEMENT in detail.observed_fact_fields
                    else self.work_arrangement
                ),
                "work_hours": (
                    detail.work_hours if JobFactField.WORK_HOURS in detail.observed_fact_fields else self.work_hours
                ),
                "apply_mode": detail.apply_mode if detail.apply_mode is not None else self.apply_mode,
                "how_to_apply": detail.how_to_apply if detail.how_to_apply is not None else self.how_to_apply,
                "closing_date": detail.closing_date if detail.closing_date is not None else self.closing_date,
                "vacancies": detail.vacancies if detail.vacancies is not None else self.vacancies,
                "direct_apply": detail.direct_apply if detail.direct_apply is not None else self.direct_apply,
                "posted_on_jobbank": detail.posted_on_jobbank if detail.posted_on_jobbank is not None else self.posted_on_jobbank,
                "posting_url": detail.posting_url if detail.posting_url is not None else self.posting_url,
                "brief_description": detail.brief_description or self.brief_description,
                "apply_url": detail.apply_url or self.apply_url,
                "source_url": detail.source_url or self.source_url,
                "detail_url": detail.detail_url or self.detail_url,
                "provider_apply_url": detail.provider_apply_url or self.provider_apply_url,
                "external_apply_url": detail.external_apply_url or self.external_apply_url,
                "description": detail.description,
                "sections": list(detail.sections or []),
                "is_full_detail": True,
                "detail_fetched_at": now,
                "detail_expires_at": now + timedelta(seconds=ttl_seconds),
                "detail_cache_identity": (
                    None
                    if not detail.external_apply_url
                    and provider_policy(detail.provider_id).cache_requires_apply_url
                    else detail_cache_identity_from_urls(
                        provider_id=detail.provider_id,
                        provider_job_id=detail.provider_job_id,
                        posting_url=detail.detail_url,
                        final_apply_url=detail.external_apply_url,
                    )
                ),
                "last_accessed_at": now,
                "access_count": self.access_count + 1,
                "fetch_error": None,
                "updated_at": now,
            }
        )

    def to_detail(self, *, listing_fallback: bool = False) -> JobDetail:
        description = self.description
        sections = list(self.sections)
        if listing_fallback and not description and not sections and self.brief_description:
            description = self.brief_description
            sections = [JobDetailSection(heading="Description", content=self.brief_description)]
        return JobDetail(
            provider_id=self.provider_id,
            provider_job_id=self.provider_job_id,
            title=self.title,
            employer=self.employer,
            location=self.location,
            salary=self.salary,
            posting_date=self.posting_date,
            employment_types=list(self.employment_types),
            employment_term=self.employment_term,
            work_arrangement=self.work_arrangement,
            work_hours=self.work_hours,
            apply_mode=self.apply_mode,
            how_to_apply=self.how_to_apply,
            closing_date=self.closing_date,
            vacancies=self.vacancies,
            direct_apply=self.direct_apply,
            posted_on_jobbank=self.posted_on_jobbank,
            posting_url=self.posting_url,
            apply_url=self.apply_url or self.external_apply_url,
            description=description,
            brief_description=self.brief_description,
            sections=sections,
            detail_url=self.detail_url,
            source_url=self.source_url,
            provider_apply_url=self.provider_apply_url,
            external_apply_url=self.external_apply_url,
        )
