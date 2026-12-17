from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from hypothesis import given
from hypothesis import strategies as st

from jobili.models import JobDetail, JobDetailSection, JobSearchResult
from jobili.storage.models import PersistedJobAlias, PersistedJobDetail
from jobili.storage.validation import dump_persisted, validate_persisted

UTC_DATETIMES = st.datetimes(
    min_value=datetime(2020, 1, 1),
    max_value=datetime(2030, 1, 1),
    timezones=st.just(UTC),
)
TEXT = st.text(min_size=1, max_size=40).filter(lambda value: value.strip() != "")
OPTIONAL_TEXT = st.one_of(st.none(), TEXT)


@given(TEXT, TEXT, TEXT, OPTIONAL_TEXT, UTC_DATETIMES)
def test_persisted_alias_json_round_trip(
    opaque_id: str,
    provider_id: str,
    provider_job_id: str,
    detail_url: str | None,
    now: datetime,
) -> None:
    value = PersistedJobAlias(
        opaque_id=opaque_id,
        provider_id=provider_id,
        provider_job_id=provider_job_id,
        detail_url=detail_url,
        created_at=now,
        updated_at=now,
    )

    assert PersistedJobAlias.model_validate(dump_persisted(value)) == value


@given(
    TEXT,
    TEXT,
    OPTIONAL_TEXT,
    OPTIONAL_TEXT,
    st.dates(min_value=date(2020, 1, 1), max_value=date(2030, 1, 1)),
    UTC_DATETIMES,
)
def test_listing_refresh_never_erases_full_detail(
    title: str,
    employer: str,
    salary: str | None,
    snippet: str | None,
    posting_date: date,
    now: datetime,
) -> None:
    base = PersistedJobDetail(
        opaque_id="opaque",
        provider_id="jobbank",
        provider_job_id="provider",
        title=title,
        employer=employer,
        posting_date=posting_date,
        description="full detail",
        sections=[JobDetailSection(heading="Requirements", content="Python")],
        is_full_detail=True,
        detail_fetched_at=now,
        detail_expires_at=now + timedelta(hours=1),
        last_seen_at=now,
        access_count=7,
        created_at=now,
        updated_at=now,
    )
    listing = JobSearchResult(
        provider_id="jobbank",
        provider_job_id="provider",
        title=title,
        employer=employer,
        salary=salary,
        posting_date=posting_date,
        snippet=snippet,
        detail_url="https://example.test/detail",
    )

    merged = base.merge_search(listing, now=now + timedelta(minutes=1))

    assert merged.opaque_id == base.opaque_id
    assert merged.provider_id == base.provider_id
    assert merged.provider_job_id == base.provider_job_id
    assert merged.description == "full detail"
    assert merged.sections == base.sections
    assert merged.is_full_detail is True
    assert merged.access_count == 7


@given(st.integers(min_value=0, max_value=100), UTC_DATETIMES)
def test_full_detail_merge_never_decreases_access_count(access_count: int, now: datetime) -> None:
    base = PersistedJobDetail(
        opaque_id="opaque",
        provider_id="jobbank",
        provider_job_id="provider",
        title="Developer",
        employer="Acme",
        last_seen_at=now,
        access_count=access_count,
        created_at=now,
        updated_at=now,
    )
    detail = JobDetail(
        provider_id="jobbank",
        provider_job_id="provider",
        title="Developer",
        employer="Acme",
        description="Full detail",
        detail_url="https://example.test/detail",
    )

    merged = base.merge_full(detail, now=now, ttl_seconds=60)

    assert merged.access_count == access_count + 1
    assert merged.description == "Full detail"


@given(st.dictionaries(TEXT, st.one_of(st.none(), st.integers(), TEXT), max_size=8))
def test_malformed_alias_rows_fail_validation_without_arbitrary_key_errors(row: dict[str, object]) -> None:
    row["schema_version"] = 99
    assert validate_persisted(PersistedJobAlias, row, table="aliases") is None


def test_search_merge_never_rewrites_full_detail_cache_identity() -> None:
    now = datetime(2026, 8, 17, tzinfo=UTC)
    base = PersistedJobDetail(
        opaque_id="opaque",
        provider_id="jobbank",
        provider_job_id="provider",
        title="Developer",
        employer="Acme",
        last_seen_at=now,
        created_at=now,
        updated_at=now,
    )
    detail = JobDetail(
        provider_id="jobbank",
        provider_job_id="provider",
        title="Developer",
        employer="Acme",
        description="Full detail",
        detail_url="https://example.test/detail?posting=1#fragment",
        apply_url="https://ats.example.test/apply?job=1#fragment",
        external_apply_url="https://ats.example.test/apply?job=1#fragment",
    )
    merged_full = base.merge_full(detail, now=now, ttl_seconds=60)
    identity_before = merged_full.detail_cache_identity
    assert identity_before is not None

    changed_listing = JobSearchResult(
        provider_id="jobbank",
        provider_job_id="provider",
        title="Developer",
        employer="Acme",
        detail_url="https://example.test/detail?posting=2",
        external_apply_url="https://ats.example.test/apply?job=2",
    )
    refreshed = merged_full.merge_search(changed_listing, now=now + timedelta(minutes=1))

    assert refreshed.detail_cache_identity == identity_before


def test_full_detail_without_external_apply_target_is_not_cacheable() -> None:
    now = datetime(2026, 8, 17, tzinfo=UTC)
    base = PersistedJobDetail(
        opaque_id="opaque-unresolved",
        provider_id="eluta",
        provider_job_id="provider-unresolved",
        title="Developer",
        employer="Acme",
        last_seen_at=now,
        created_at=now,
        updated_at=now,
    )
    detail = JobDetail(
        provider_id="eluta",
        provider_job_id="provider-unresolved",
        title="Developer",
        employer="Acme",
        description="Full detail",
        detail_url="https://www.eluta.ca/spl/developer-provider-unresolved?imo=4",
        apply_url="https://www.eluta.ca/direct/i?i=provider-unresolved&imo=4",
        provider_apply_url="https://www.eluta.ca/direct/i?i=provider-unresolved&imo=4",
        external_apply_url=None,
    )

    merged = base.merge_full(detail, now=now, ttl_seconds=60)

    assert merged.detail_cache_identity is None
