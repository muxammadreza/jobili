from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import jobili.runtime as runtime_module
from jobili.cache_identity import detail_cache_identity_from_urls
from jobili.config import settings
from jobili.job_facts import EmploymentType, JobFactField
from jobili.models import JobDetail, JobDetailSection, JobSearchResult
from jobili.storage.job_aliases import JobAliasRepository, JobAliasUpsert
from jobili.storage.job_details import JobDetailRepository
from jobili.storage.jobbank_municipalities import JobBankMunicipalityRepository
from jobili.storage.maintenance import JobMaintenanceRepository
from jobili.storage.models import PersistedJobAlias, PersistedJobDetail
from jobili.storage.validation import dump_persisted, validate_persisted


@pytest.fixture(autouse=True)
async def isolated_json_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "jobili_data_path", tmp_path / "jobili.json")
    try:
        from jobili.storage.store import close_store
    except ModuleNotFoundError:
        yield
        return
    await close_store()
    yield
    await close_store()


@pytest.mark.asyncio
async def test_store_reopens_same_json_file() -> None:
    from jobili.storage.store import close_store, get_store

    store = await get_store()
    await store.table("probe").insert({"value": "persisted"})
    await close_store()

    reopened = await get_store()
    rows = await reopened.table("probe").all()

    assert rows == [{"value": "persisted"}]


def test_persisted_alias_round_trip_is_typed_and_versioned() -> None:
    now = datetime(2026, 8, 16, 12, tzinfo=UTC)
    value = PersistedJobAlias(
        opaque_id="job-1",
        provider_id="jobbank",
        provider_job_id="provider-1",
        created_at=now,
        updated_at=now,
    )

    round_trip = PersistedJobAlias.model_validate(dump_persisted(value))

    assert round_trip == value
    assert round_trip.schema_version == 1


def test_persisted_detail_round_trip_preserves_dates_and_sections() -> None:
    now = datetime(2026, 8, 16, 12, tzinfo=UTC)
    value = PersistedJobDetail(
        opaque_id="job-1",
        provider_id="jobbank",
        provider_job_id="provider-1",
        title="Developer",
        employer="Acme",
        posting_date=date(2026, 8, 15),
        sections=[JobDetailSection(heading="Requirements", content="Python")],
        last_seen_at=now,
        created_at=now,
        updated_at=now,
    )

    round_trip = PersistedJobDetail.model_validate(dump_persisted(value))

    assert round_trip.posting_date == date(2026, 8, 15)
    assert round_trip.sections[0].content == "Python"
    assert round_trip.updated_at == now
    assert round_trip.schema_version == 2


def test_schema_v1_persisted_detail_is_explicitly_invalidated() -> None:
    now = datetime(2026, 8, 16, 12, tzinfo=UTC)
    value = PersistedJobDetail(
        opaque_id="job-legacy",
        provider_id="jobbank",
        provider_job_id="provider-legacy",
        title="Developer",
        employer="Acme",
        last_seen_at=now,
        created_at=now,
        updated_at=now,
    )
    payload = dump_persisted(value)
    payload["schema_version"] = 1

    assert validate_persisted(PersistedJobDetail, payload, table="job_details") is None


def test_invalid_persisted_row_returns_typed_validation_failure() -> None:
    assert validate_persisted(
        PersistedJobAlias,
        {"schema_version": 99, "opaque_id": "x"},
        table="aliases",
    ) is None


@pytest.mark.asyncio
async def test_lifespan_opens_and_closes_json_store(monkeypatch: pytest.MonkeyPatch) -> None:

    events: list[str] = []

    async def fake_get_store() -> object:
        events.append("store-open")
        return object()

    async def fake_close_store() -> None:
        events.append("store-close")

    class FakeBrowser:
        async def close(self) -> None:
            events.append("browser-close")

        async def retire_route_session(self, _route_id: str) -> None:
            return None

    class FakeEgressRuntime:
        @classmethod
        def from_settings(
            cls,
            _configured: object,
            **_kwargs: object,
        ) -> FakeEgressRuntime:
            return cls()

        @property
        def pool_source_max_concurrency(self) -> dict[str, int]:
            return {}

        @property
        def pool_source_healthy_retirement_floor(self) -> dict[str, int]:
            return {}

        async def start(self) -> tuple[object, ...]:
            return ()

        async def start_retirement_task(self, _tasks: object) -> None:
            return None

        async def start_capacity_tasks(self, _tasks: object) -> None:
            return None

        def attach_pool(self, _pool: object) -> None:
            return None

        def bind_routes_updated(self, _callback) -> None:
            return None

        def bind_route_retirement_observer(self, _callback) -> None:
            return None

        async def start_refresh_tasks(self, _tasks: object) -> None:
            return None

        async def close(self) -> None:
            events.append("egress-close")

    class FakeMaintenanceRepository:
        async def prune_stale_jobs(self, *, retention_days: int) -> object:
            assert retention_days == 5
            events.append("store-prune")
            return SimpleNamespace(deleted_details=0, deleted_aliases=0, cutoff=datetime.now(UTC))

    monkeypatch.setattr(runtime_module.settings, "jobili_job_retention_days", 5)
    monkeypatch.setattr(runtime_module, "get_store", fake_get_store, raising=False)
    monkeypatch.setattr(runtime_module, "close_store", fake_close_store, raising=False)
    monkeypatch.setattr(runtime_module, "EgressRuntime", FakeEgressRuntime)
    monkeypatch.setattr(runtime_module, "BrowserOxideClient", lambda: FakeBrowser())
    monkeypatch.setattr(runtime_module, "JobMaintenanceRepository", FakeMaintenanceRepository)

    class FakeExitBudgetRepository:
        def __init__(self, _store: object) -> None:
            return None

        async def load(self) -> list[dict[str, object]]:
            return []

        async def replace(self, _rows: object) -> int:
            return 0

    monkeypatch.setattr(runtime_module, "ExitBudgetRepository", FakeExitBudgetRepository)

    async with runtime_module.jobili_runtime(runtime_module.ServiceReadiness()):
        await asyncio.sleep(0)
        assert events == ["store-open", "store-prune"]

    assert events == [
        "store-open",
        "store-prune",
        "egress-close",
        "browser-close",
        "store-close",
    ]


@pytest.mark.asyncio
async def test_alias_repository_round_trip_and_update() -> None:
    repo = JobAliasRepository()
    opaque_id = await repo.upsert(
        JobAliasUpsert(
            opaque_id="job-1",
            provider_id="eluta",
            provider_job_id="provider-1",
            source_url="https://source.example/job-1",
            detail_url="https://detail.example/job-1",
            provider_apply_url="https://provider.example/apply/1",
        )
    )

    await repo.update_external_apply_url(
        opaque_id,
        "https://external.example/apply/1",
    )
    alias = await repo.get(opaque_id)

    assert alias is not None
    assert alias.opaque_id == "job-1"
    assert alias.provider_id == "eluta"
    assert alias.provider_job_id == "provider-1"
    assert alias.external_apply_url == "https://external.example/apply/1"


@pytest.mark.asyncio
async def test_eluta_policy_keeps_alias_and_detail_out_of_json_store() -> None:
    from jobili.storage.store import ALIASES_TABLE, DETAILS_TABLE, get_store

    alias_repo = JobAliasRepository()
    detail_repo = JobDetailRepository()
    await alias_repo.upsert(
        JobAliasUpsert(opaque_id="eluta-job", provider_id="eluta", provider_job_id="provider-1")
    )
    await detail_repo.upsert_from_search(
        "eluta-job",
        JobSearchResult(
            provider_id="eluta",
            provider_job_id="provider-1",
            title="Developer",
            employer="Acme",
            detail_url="https://www.eluta.ca/spl/developer-provider-1",
        ),
    )

    assert await alias_repo.get("eluta-job") is not None
    assert await detail_repo.get_any_listing("eluta-job") is not None
    store = await get_store()
    assert await store.table(ALIASES_TABLE).all() == []
    assert await store.table(DETAILS_TABLE).all() == []


@pytest.mark.asyncio
async def test_detail_repository_search_and_full_detail_round_trip() -> None:
    repo = JobDetailRepository()
    search_result = JobSearchResult(
        provider_id="eluta",
        provider_job_id="provider-1",
        title="Software Engineer",
        employer="Example Corp",
        location="Vancouver, BC",
        posting_date=date(2026, 8, 15),
        snippet="Short listing description",
        detail_url="https://detail.example/job-1",
    )
    await repo.upsert_from_search("job-1", search_result)

    listing = await repo.get_any_listing("job-1")
    assert listing is not None
    assert listing.description == "Short listing description"

    detail = JobDetail(
        provider_id="eluta",
        provider_job_id="provider-1",
        title="Software Engineer",
        employer="Example Corp",
        location="Vancouver, BC",
        posting_date=date(2026, 8, 15),
        description="Full detail",
        sections=[JobDetailSection(heading="Requirements", content="Python")],
        detail_url="https://detail.example/job-1",
        apply_url="https://external.example/apply/1",
        external_apply_url="https://external.example/apply/1",
    )
    await repo.upsert_full("job-1", detail, ttl_seconds=60)
    identity = detail_cache_identity_from_urls(
        provider_id="eluta",
        provider_job_id="provider-1",
        posting_url="https://detail.example/job-1",
        final_apply_url="https://external.example/apply/1",
    )
    assert identity is not None

    assert await repo.get_fresh_full_identity("job-1") == identity
    fresh = await repo.get_fresh_full("job-1", identity)
    assert fresh is not None
    assert fresh.description == "Full detail"
    assert fresh.sections[0].content == "Python"

    changed_identity = detail_cache_identity_from_urls(
        provider_id="eluta",
        provider_job_id="provider-1",
        posting_url="https://detail.example/job-1",
        final_apply_url="https://external.example/apply/2",
    )
    assert changed_identity is not None
    assert await repo.get_fresh_full("job-1", changed_identity) is None

    changed_posting_identity = detail_cache_identity_from_urls(
        provider_id="eluta",
        provider_job_id="provider-1",
        posting_url="https://detail.example/job-2",
        final_apply_url="https://external.example/apply/1",
    )
    assert changed_posting_identity is not None
    assert await repo.get_fresh_full("job-1", changed_posting_identity) is None
    assert await repo.get_fresh_full("job-1", None) is None


@pytest.mark.asyncio
async def test_fresh_observed_detail_can_clear_stale_employment_types() -> None:
    repo = JobDetailRepository()
    await repo.upsert_from_search(
        "job-clear",
        JobSearchResult(
            provider_id="jobbank",
            provider_job_id="provider-clear",
            title="Developer",
            employer="Acme",
            employment_types=[EmploymentType.FULL_TIME],
            detail_url="https://www.jobbank.gc.ca/jobsearch/jobposting/provider-clear",
        ),
    )

    await repo.upsert_full(
        "job-clear",
        JobDetail(
            provider_id="jobbank",
            provider_job_id="provider-clear",
            title="Developer",
            employer="Acme",
            employment_types=[],
            observed_fact_fields=frozenset({JobFactField.EMPLOYMENT_TYPES}),
            description="Fresh detail",
            detail_url="https://www.jobbank.gc.ca/jobsearch/jobposting/provider-clear",
        ),
        ttl_seconds=60,
    )

    stored = await repo.get_any_full("job-clear")
    assert stored is not None
    assert stored.employment_types == []


@pytest.mark.asyncio
async def test_unobserved_detail_preserves_existing_employment_types() -> None:
    repo = JobDetailRepository()
    await repo.upsert_from_search(
        "job-preserve",
        JobSearchResult(
            provider_id="jobbank",
            provider_job_id="provider-preserve",
            title="Developer",
            employer="Acme",
            employment_types=[EmploymentType.FULL_TIME],
            detail_url="https://www.jobbank.gc.ca/jobsearch/jobposting/provider-preserve",
        ),
    )

    await repo.upsert_full(
        "job-preserve",
        JobDetail(
            provider_id="jobbank",
            provider_job_id="provider-preserve",
            title="Developer",
            employer="Acme",
            description="Fresh detail without employment metadata",
            detail_url="https://www.jobbank.gc.ca/jobsearch/jobposting/provider-preserve",
        ),
        ttl_seconds=60,
    )

    stored = await repo.get_any_full("job-preserve")
    assert stored is not None
    assert stored.employment_types == [EmploymentType.FULL_TIME]


@pytest.mark.asyncio
async def test_municipality_repository_replace_and_lookup() -> None:
    repo = JobBankMunicipalityRepository()
    inserted = await repo.replace_province(
        "BC",
        [
            {
                "municipality_id": 1,
                "province_code": "BC",
                "name": "Vancouver",
                "normalized_name": "vancouver",
                "job_count": 100,
                "source_url": "https://example.invalid/vancouver",
            },
            {
                "municipality_id": 2,
                "province_code": "BC",
                "name": "Victoria",
                "normalized_name": "victoria",
                "job_count": 50,
                "source_url": "https://example.invalid/victoria",
            },
        ],
    )

    match = await repo.get_by_name("Vancouver", "bc")

    assert inserted == 2
    assert await repo.count() == 2
    assert match is not None
    assert match.municipality_id == 1
    assert match.province_code == "BC"


@pytest.mark.asyncio
async def test_retention_cleanup_removes_records_older_than_five_days(monkeypatch: pytest.MonkeyPatch) -> None:
    from jobili.storage.store import ALIASES_TABLE, DETAILS_TABLE, get_store

    now = datetime(2026, 8, 15, 12, tzinfo=UTC)
    monkeypatch.setattr("jobili.storage.maintenance.now_utc", lambda: now)
    store = await get_store()
    aliases = store.table(ALIASES_TABLE)
    details = store.table(DETAILS_TABLE)
    stale = now - timedelta(days=6)
    fresh = now - timedelta(days=5)
    await aliases.insert(dump_persisted(PersistedJobAlias(opaque_id="stale", provider_id="jobbank", provider_job_id="1", created_at=stale, updated_at=stale)))
    await aliases.insert(dump_persisted(PersistedJobAlias(opaque_id="fresh", provider_id="jobbank", provider_job_id="2", created_at=fresh, updated_at=fresh)))
    await details.insert(dump_persisted(PersistedJobDetail(opaque_id="stale", provider_id="jobbank", provider_job_id="1", title="Stale", employer="Acme", last_seen_at=stale, created_at=stale, updated_at=stale)))
    await details.insert(dump_persisted(PersistedJobDetail(opaque_id="fresh", provider_id="jobbank", provider_job_id="2", title="Fresh", employer="Acme", last_seen_at=fresh, created_at=fresh, updated_at=fresh)))

    result = await JobMaintenanceRepository().prune_stale_jobs(retention_days=5)

    assert result.deleted_details == 1
    assert result.deleted_aliases == 1
    assert {row["opaque_id"] for row in await aliases.all()} == {"fresh"}
    assert {row["opaque_id"] for row in await details.all()} == {"fresh"}


@pytest.mark.asyncio
async def test_concurrent_alias_inserts_do_not_lose_records() -> None:
    import asyncio

    repo = JobAliasRepository()
    await asyncio.gather(
        *(
            repo.upsert(
                JobAliasUpsert(
                    opaque_id=f"job-{index}",
                    provider_id="jobbank",
                    provider_job_id=f"provider-{index}",
                )
            )
            for index in range(50)
        )
    )

    from jobili.storage.store import ALIASES_TABLE, get_store

    rows = await (await get_store()).table(ALIASES_TABLE).all()
    assert len(rows) == 50


@pytest.mark.asyncio
async def test_invalid_json_is_not_silently_reset() -> None:
    from jobili.storage.store import close_store, get_store

    await close_store()
    path = Path(settings.jobili_data_path)
    path.write_text("{not valid json", encoding="utf-8")

    with pytest.raises(ValueError):
        await get_store()

    assert path.read_text(encoding="utf-8") == "{not valid json"


@pytest.mark.asyncio
async def test_invalid_data_parent_path_fails_startup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jobili.storage.store import close_store, get_store

    await close_store()
    parent_file = tmp_path / "not-a-directory"
    parent_file.write_text("occupied", encoding="utf-8")
    monkeypatch.setattr(settings, "jobili_data_path", parent_file / "jobili.json")

    with pytest.raises(OSError):
        await get_store()


@pytest.mark.asyncio
async def test_retention_cleanup_prunes_stale_municipality_support_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jobili.storage.store import MUNICIPALITIES_TABLE, get_store

    now = datetime(2026, 8, 15, 12, tzinfo=UTC)
    monkeypatch.setattr("jobili.storage.maintenance.now_utc", lambda: now)
    table = (await get_store()).table(MUNICIPALITIES_TABLE)
    await table.insert(
        {
            "municipality_id": 1,
            "province_code": "BC",
            "name": "Old City",
            "normalized_name": "old city",
            "updated_at": (now - timedelta(days=6)).isoformat(),
        }
    )
    await table.insert(
        {
            "municipality_id": 2,
            "province_code": "BC",
            "name": "Fresh City",
            "normalized_name": "fresh city",
            "updated_at": (now - timedelta(days=5)).isoformat(),
        }
    )

    await JobMaintenanceRepository().prune_stale_jobs(retention_days=5)

    rows = await table.all()
    assert {row["municipality_id"] for row in rows} == {1, 2}


@pytest.mark.asyncio
async def test_retention_cleanup_removes_corrupt_job_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    from jobili.storage.store import ALIASES_TABLE, DETAILS_TABLE, get_store

    now = datetime(2026, 8, 15, 12, tzinfo=UTC)
    monkeypatch.setattr("jobili.storage.maintenance.now_utc", lambda: now)
    store = await get_store()
    aliases = store.table(ALIASES_TABLE)
    details = store.table(DETAILS_TABLE)
    await aliases.insert({"schema_version": 99, "opaque_id": "corrupt"})
    await details.insert({"schema_version": 1, "opaque_id": "corrupt", "updated_at": "not-a-date"})

    result = await JobMaintenanceRepository().prune_stale_jobs(retention_days=5)

    assert result.deleted_details == 1
    assert result.deleted_aliases == 1
    assert await aliases.all() == []
    assert await details.all() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_id", ["eluta", "jobbank"])
async def test_search_alias_upsert_replaces_stale_url_identity(provider_id: str) -> None:
    repo = JobAliasRepository()
    job_id = f"j_{provider_id}_replace"
    await repo.upsert(
        JobAliasUpsert(
            opaque_id=job_id,
            provider_id=provider_id,
            provider_job_id="provider-1",
            detail_url="https://old.example/posting",
            provider_apply_url="https://old.example/provider-apply",
            external_apply_url="https://old.example/final-apply",
        )
    )

    await repo.upsert_from_search(
        JobAliasUpsert(
            opaque_id=job_id,
            provider_id=provider_id,
            provider_job_id="provider-1",
            detail_url="https://new.example/posting",
            provider_apply_url="https://new.example/provider-apply",
            external_apply_url=None,
        )
    )

    alias = await repo.get(job_id)
    assert alias is not None
    assert alias.detail_url == "https://new.example/posting"
    assert alias.provider_apply_url == "https://new.example/provider-apply"
    assert alias.external_apply_url is None
