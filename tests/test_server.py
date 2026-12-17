from __future__ import annotations

import asyncio
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastmcp.client import Client
from fastmcp.exceptions import ToolError

from jobili.cache_identity import detail_cache_identity_from_urls
from jobili.config import settings
from jobili.job_facts import EmploymentType, WorkArrangement
from jobili.models import JobDetail, JobDetailOutput, JobDetailSection, JobResultItem, JobSearchResult, SearchJobsOutput
from jobili.presentation import detail_to_output, format_detail_text, format_search_text
from jobili.providers.response import ProviderOperationError, ProviderResponseKind
from jobili.ranking import merge_search_results
from jobili.runtime import CacheMaintenance, maybe_prune_stale_jobs, schedule_stale_job_prune
from jobili.storage.job_aliases import JobAlias


@pytest.fixture(autouse=True)
def _mock_tool_runtime_egress_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    async def ready(_self: object, *, timeout_seconds: float | None = None) -> None:
        del timeout_seconds
        return None

    monkeypatch.setattr("jobili.runtime.ServiceReadiness.wait_until_ready", ready)

    async def provider_routes_ready(_self: object, _provider_id: str, *, operation: str) -> None:
        del operation
        return None

    monkeypatch.setattr("jobili.runtime.JobiliRuntime.wait_for_provider_routes", provider_routes_ready)


class TestFormatSearchText:
    def test_empty_results(self):
        text = format_search_text([], "developer", None)
        assert 'No jobs found matching "developer"' in text

    def test_empty_results_with_location(self):
        text = format_search_text([], "developer", "Toronto")
        assert "in Toronto" in text

    def test_formats_basic_results(self):
        items = [
            JobResultItem(
                jobId="j_abc123456789012345678",
                title="Software Developer",
                employer="Acme Inc.",
                location="Toronto, ON",
                salary="$100K",
                snippet="Build cloud apps for a great team.",
            ),
            JobResultItem(
                jobId="j_def123456789012345678",
                title="Senior Dev",
                employer="Beta Corp",
            ),
        ]
        text = format_search_text(items, "developer", "Toronto")

        assert "1. Software Developer" in text
        assert "Acme Inc." in text
        assert "Toronto, ON" in text
        assert "$100K" in text
        assert "Build cloud apps" in text
        assert "j_abc123456789012345678" in text

        assert "2. Senior Dev" in text
        assert "Beta Corp" in text
        assert "j_def123456789012345678" in text

    def test_includes_job_ids_for_agent_use(self):
        items = [
            JobResultItem(
                jobId="j_test12345678901234567",
                title="Test Job",
                employer="Test Co",
            ),
        ]
        text = format_search_text(items, "test", None)
        assert "Job ID: j_test12345678901234567" in text


class TestFormatDetailText:
    def test_formats_full_detail(self):
        output = JobDetailOutput(
            jobId="j_abc123456789012345678",
            title="Software Developer",
            employer="Acme Inc.",
            location="Toronto, ON",
            salary="$100,000/year",
            employmentTypes=[EmploymentType.FULL_TIME, EmploymentType.PART_TIME],
            employmentTerm="Permanent",
            workArrangement=WorkArrangement.HYBRID,
            postingDate="2026-06-08",
            applyUrl="https://example.com/apply",
            description="We are looking for a talented developer.",
            sections=[
                JobDetailSection(heading="Experience", content="3+ years required"),
                JobDetailSection(heading="Education", content="BSc preferred"),
            ],
        )
        text = format_detail_text(output)

        assert "# Software Developer" in text
        assert "**Employer:** Acme Inc." in text
        assert "**Location:** Toronto, ON" in text
        assert "**Salary:** $100,000/year" in text
        assert "**Type:** Full time, Part time" in text
        assert "**Term:** Permanent" in text
        assert "**Work arrangement:** Hybrid" in text
        assert "**Posted:** 2026-06-08" in text
        assert "**Apply:** https://example.com/apply" in text
        assert "## Description" in text
        assert "talented developer" in text
        assert "## Experience" in text
        assert "3+ years required" in text
        assert "## Education" in text

    def test_formats_minimal_detail(self):
        output = JobDetailOutput(
            jobId="j_abc123456789012345678",
            title="Test Job",
            employer="Test Co",
        )
        text = format_detail_text(output)
        assert "# Test Job" in text
        assert "**Employer:** Test Co" in text
        assert "**Location:**" not in text
        assert "**Salary:**" not in text

    def test_description_section_not_duplicated(self):
        output = JobDetailOutput(
            jobId="j_abc123456789012345678",
            title="Test",
            employer="Co",
            description="The full description.",
            sections=[
                JobDetailSection(heading="Description", content="The full description."),
                JobDetailSection(heading="Requirements", content="Must have skills."),
            ],
        )
        text = format_detail_text(output)
        assert text.count("## Description") == 1
        assert "## Requirements" in text


class TestSearchOutputModel:
    def test_search_output_serializes_correctly(self):
        items = [
            JobResultItem(
                jobId="j_test12345678901234567",
                title="Dev",
                employer="Co",
                snippet="A great job opportunity.",
            ),
        ]
        output = SearchJobsOutput(totalResults=1, results=items)
        data = output.model_dump(mode="json", exclude_none=True)

        assert data["totalResults"] == 1
        assert len(data["results"]) == 1
        assert data["results"][0]["jobId"] == "j_test12345678901234567"
        assert data["results"][0]["snippet"] == "A great job opportunity."
        assert "briefDescription" not in data["results"][0]
        assert "location" not in data["results"][0]
        assert "text" not in data


class TestDetailOutputModel:
    def test_detail_output_no_error_field(self):
        output = JobDetailOutput(
            jobId="j_abc123456789012345678",
            title="Test",
            employer="Co",
        )
        data = output.model_dump()
        assert "error" not in data

    def test_detail_output_omits_content_text(self):
        output = JobDetailOutput(
            jobId="j_abc123456789012345678",
            title="Test Job",
            employer="Acme",
        )
        data = output.model_dump()
        assert "text" not in data


class TestSearchJobsTool:
    """In-memory integration tests for search_jobs tool using mocked providers."""

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.runtime.WorkBCProvider")
    @patch("jobili.runtime.ElutaProvider", autospec=True)
    async def test_returns_empty_results(self, mock_eluta_provider, mock_workbc_provider, mock_camofox):
        mock_browser = AsyncMock()
        mock_camofox.return_value = mock_browser

        mock_eluta = mock_eluta_provider.return_value
        mock_eluta.search = AsyncMock(return_value=[])
        mock_workbc = mock_workbc_provider.return_value
        mock_workbc.search = AsyncMock(return_value=[])

        from jobili.app import create_app

        app = create_app()
        async with Client(app) as client:
            result = await client.call_tool(
                "search_jobs",
                {"query": "developer", "location": "Toronto", "max_results": 20},
            )

        assert result.structured_content["totalResults"] == 0
        assert result.structured_content["results"] == []
        assert "text" not in result.structured_content
        assert "developer" in result.content[0].text

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.runtime.WorkBCProvider")
    @patch("jobili.runtime.ElutaProvider", autospec=True)
    @patch("jobili.runtime.JobAliasRepository")
    @patch("jobili.runtime.JobDetailRepository")
    async def test_returns_eluta_results(
        self, mock_detail_repo, mock_alias_repo, mock_eluta_provider, mock_workbc_provider, mock_camofox
    ):
        mock_browser = AsyncMock()
        mock_camofox.return_value = mock_browser

        mock_eluta = mock_eluta_provider.return_value
        mock_eluta.search = AsyncMock(
            return_value=[
                _make_search_result("eluta", "1", "Dev Eluta", "ElutaCo"),
            ]
        )
        mock_workbc = mock_workbc_provider.return_value
        mock_workbc.search = AsyncMock(return_value=[])

        mock_alias_repo.return_value.upsert_many_from_search = AsyncMock(
            side_effect=lambda aliases: ["j_abc123456789012345678" for _ in aliases]
        )
        mock_detail_repo.return_value.upsert_many_from_search = AsyncMock()

        from jobili.app import create_app

        app = create_app()
        async with Client(app) as client:
            result = await client.call_tool("search_jobs", {"query": "developer"})

        sc = result.structured_content
        assert sc["totalResults"] == 1
        assert len(sc["results"]) == 1
        assert sc["results"][0]["title"] == "Dev Eluta"
        assert "briefDescription" not in sc["results"][0]
        assert not sc["results"][0]["snippet"].startswith("Job ID:")
        assert "text" not in sc
        assert result.content[0].text.startswith("1.")
        assert not result.meta

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.runtime.JobAliasRepository")
    @patch("jobili.runtime.JobDetailRepository")
    async def test_search_cache_avoids_second_provider_fetch(
        self, mock_detail_repo, mock_alias_repo, mock_camofox, monkeypatch
    ):
        from jobili.tools import search_jobs as search_jobs_module

        mock_browser = AsyncMock()
        mock_camofox.return_value = mock_browser
        mock_alias_repo.return_value.upsert_many_from_search = AsyncMock(
            side_effect=lambda aliases: [alias.opaque_id for alias in aliases]
        )
        mock_detail_repo.return_value.upsert_many_from_search = AsyncMock()

        eluta = AsyncMock()
        eluta.search = AsyncMock(return_value=[_make_search_result("eluta", "1", "Dev Eluta", "ElutaCo")])
        jobbank = AsyncMock()
        jobbank.search = AsyncMock(return_value=[])
        workbc = AsyncMock()
        workbc.search = AsyncMock(return_value=[])
        monkeypatch.setattr(
            search_jobs_module,
            "get_provider_bindings",
            lambda ctx: (
                SimpleNamespace(provider_id="eluta", search=eluta.search),
                SimpleNamespace(provider_id="jobbank", search=jobbank.search),
                SimpleNamespace(provider_id="workbc", search=workbc.search),
            ),
        )

        from jobili.app import create_app

        app = create_app()
        async with Client(app) as client:
            first = await client.call_tool(
                "search_jobs", {"query": "developer", "location": "Vancouver, BC", "max_results": 5}
            )
            second = await client.call_tool(
                "search_jobs", {"query": "developer", "location": "Vancouver, BC", "max_results": 5}
            )

        assert first.structured_content == second.structured_content
        eluta.search.assert_awaited_once()
        jobbank.search.assert_awaited_once()
        workbc.search.assert_awaited_once()
        mock_detail_repo.return_value.upsert_many_from_search.assert_awaited_once()

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.runtime.JobAliasRepository")
    @patch("jobili.runtime.JobDetailRepository")
    async def test_adjacent_multiword_query_exercises_uncached_provider_path(
        self, mock_detail_repo, mock_alias_repo, mock_camofox, monkeypatch
    ):
        from jobili.tools import search_jobs as search_jobs_module

        mock_camofox.return_value = AsyncMock()
        mock_alias_repo.return_value.upsert_many_from_search = AsyncMock(
            side_effect=lambda aliases: [alias.opaque_id for alias in aliases]
        )
        mock_detail_repo.return_value.upsert_many_from_search = AsyncMock()

        eluta = AsyncMock()
        eluta.search = AsyncMock(return_value=[])
        monkeypatch.setattr(
            search_jobs_module,
            "get_provider_bindings",
            lambda _runtime: (SimpleNamespace(provider_id="eluta", search=eluta.search),),
        )

        from jobili.app import create_app

        app = create_app()
        async with Client(app) as client:
            await client.call_tool("search_jobs", {"query": "nurse", "location": "Vancouver", "max_results": 5})
            await client.call_tool(
                "search_jobs", {"query": "registered nurse", "location": "Vancouver", "max_results": 5}
            )

        assert eluta.search.await_count == 2
        assert [call.kwargs["query"] for call in eluta.search.await_args_list] == ["nurse", "registered nurse"]

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.runtime.JobAliasRepository")
    @patch("jobili.runtime.JobDetailRepository")
    async def test_concurrent_identical_searches_share_one_provider_fetch(
        self, mock_detail_repo, mock_alias_repo, mock_camofox, monkeypatch
    ):
        from jobili.tools import search_jobs as search_jobs_module

        mock_camofox.return_value = AsyncMock()
        mock_alias_repo.return_value.upsert_many_from_search = AsyncMock(
            side_effect=lambda aliases: [alias.opaque_id for alias in aliases]
        )
        mock_detail_repo.return_value.upsert_many_from_search = AsyncMock()

        started = asyncio.Event()
        release = asyncio.Event()

        async def delayed_search(**_kwargs):
            started.set()
            await release.wait()
            return [_make_search_result("eluta", "1", "Dev Eluta", "ElutaCo")]

        eluta = AsyncMock()
        eluta.search = AsyncMock(side_effect=delayed_search)
        monkeypatch.setattr(
            search_jobs_module,
            "get_provider_bindings",
            lambda ctx: (SimpleNamespace(provider_id="eluta", search=eluta.search),),
        )

        from jobili.app import create_app

        app = create_app()
        async with Client(app) as client:
            tasks = [
                asyncio.create_task(
                    client.call_tool(
                        "search_jobs",
                        {"query": "developer", "location": "Vancouver, BC", "max_results": 5},
                    )
                )
                for _ in range(8)
            ]
            await started.wait()
            await asyncio.sleep(0)
            release.set()
            results = await asyncio.gather(*tasks)

        assert all(result.structured_content == results[0].structured_content for result in results)
        eluta.search.assert_awaited_once()
        mock_detail_repo.return_value.upsert_many_from_search.assert_awaited_once()

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.runtime.ElutaProvider", autospec=True)
    async def test_output_schema_is_valid(self, mock_eluta_provider, mock_camofox):
        mock_browser = AsyncMock()
        mock_camofox.return_value = mock_browser

        mock_eluta = mock_eluta_provider.return_value
        mock_eluta.search = AsyncMock(return_value=[])

        from jobili.app import create_app

        app = create_app()
        tools = await app.list_tools()
        tool_map = {t.name: t for t in tools}

        search_tool = tool_map["search_jobs"]
        assert search_tool.output_schema is not None
        assert "properties" in search_tool.output_schema

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.runtime.WorkBCProvider")
    @patch("jobili.runtime.ElutaProvider", autospec=True)
    async def test_transient_search_failure_raises_generic_error(
        self, mock_eluta_provider, mock_workbc_provider, mock_camofox
    ):
        mock_browser = AsyncMock()
        mock_camofox.return_value = mock_browser

        mock_eluta = mock_eluta_provider.return_value
        transient = ProviderOperationError(
            provider_id="eluta",
            operation="search",
            kind=ProviderResponseKind.RATE_LIMITED,
            reason="rate limited",
        )
        mock_eluta.search = AsyncMock(side_effect=transient)
        mock_workbc = mock_workbc_provider.return_value
        mock_workbc.search = AsyncMock(side_effect=transient)

        from jobili.app import create_app

        app = create_app()
        async with Client(app) as client:
            with pytest.raises(ToolError) as exc_info:
                await client.call_tool("search_jobs", {"query": "developer"})

        message = str(exc_info.value)
        assert "temporarily unavailable" in message
        assert "Eluta" not in message
        assert "feed" not in message.lower()
        assert "provider" not in message.lower()

    @patch("jobili.runtime.BrowserOxideClient")
    async def test_internal_exception_group_does_not_leak_to_search_client(self, mock_camofox, monkeypatch):
        import fastmcp

        from jobili.tools import search_jobs as search_jobs_module

        mock_camofox.return_value = AsyncMock()
        monkeypatch.setattr(fastmcp.settings, "mask_error_details", False)

        def fail_binding_lookup(_runtime):
            raise ExceptionGroup(
                "provider task group failed",
                [RuntimeError("secret internal route failure")],
            )

        monkeypatch.setattr(search_jobs_module, "get_provider_bindings", fail_binding_lookup)

        from jobili.app import create_app

        app = create_app()
        async with Client(app) as client:
            with pytest.raises(ToolError) as exc_info:
                await client.call_tool("search_jobs", {"query": "exception-group-regression"})

        message = str(exc_info.value)
        assert "ExceptionGroup" not in message
        assert "provider task group failed" not in message
        assert "secret internal route failure" not in message

    async def test_provider_transient_failure_does_not_abort_other_provider_outcomes(self, monkeypatch):
        from jobili.tools import search_jobs as search_jobs_module

        class FakeContext:
            async def warning(self, message: str) -> None:
                return None

        class FakeRuntime:
            async def wait_for_provider_routes(self, _provider_id: str, *, operation: str) -> None:
                return None

        eluta = AsyncMock()
        eluta.search = AsyncMock(
            side_effect=ProviderOperationError(
                provider_id="eluta",
                operation="search",
                kind=ProviderResponseKind.CHALLENGE,
                reason="sandbox",
            )
        )
        jobbank = AsyncMock()
        jobbank.search = AsyncMock(return_value=[_make_search_result("jobbank", "1", "Dev", "BankCo")])
        workbc = AsyncMock()
        workbc.search = AsyncMock(return_value=[])
        monkeypatch.setattr(
            search_jobs_module,
            "get_provider_bindings",
            lambda runtime: (
                SimpleNamespace(provider_id="eluta", search=eluta.search),
                SimpleNamespace(provider_id="jobbank", search=jobbank.search),
                SimpleNamespace(provider_id="workbc", search=workbc.search),
            ),
        )
        outcomes = await search_jobs_module._search_providers(
            FakeRuntime(),
            FakeContext(),
            "developer",
            "Toronto",
            3,
        )

        by_provider = {outcome.provider_id: outcome for outcome in outcomes}
        assert by_provider["eluta"].status == "failed"
        assert by_provider["eluta"].failure_category == "challenge"
        assert by_provider["jobbank"].status == "live"
        assert len(by_provider["jobbank"].results) == 1

    async def test_equal_tool_and_provider_budgets_produce_timed_out_outcome(self, monkeypatch):
        from jobili.tools import search_jobs as search_jobs_module

        class FakeContext:
            async def warning(self, message: str) -> None:
                return None

        class FakeRuntime:
            async def wait_for_provider_routes(self, _provider_id: str, *, operation: str) -> None:
                return None

        provider = AsyncMock()

        async def hang(**kwargs):
            await asyncio.Event().wait()

        provider.search = AsyncMock(side_effect=hang)
        monkeypatch.setattr(
            search_jobs_module,
            "get_provider_bindings",
            lambda runtime: (SimpleNamespace(provider_id="eluta", search=provider.search),),
        )
        monkeypatch.setattr(settings, "jobili_search_tool_budget_seconds", 0.02)
        monkeypatch.setattr(settings, "jobili_search_provider_budget_seconds", 0.02)

        outcomes = await search_jobs_module._search_providers(
            FakeRuntime(),
            FakeContext(),
            "developer",
            "Toronto",
            3,
        )

        assert len(outcomes) == 1
        assert outcomes[0].status == "timed_out"
        assert outcomes[0].failure_category == "timeout"

    async def test_searches_providers_concurrently(self, monkeypatch):
        from jobili.tools import search_jobs as search_jobs_module

        started: list[str] = []
        release = asyncio.Event()

        class FakeContext:
            async def warning(self, message: str) -> None:
                raise AssertionError(f"unexpected warning: {message}")

        class FakeRuntime:
            async def wait_for_provider_routes(self, _provider_id: str, *, operation: str) -> None:
                return None

        class FakeProvider:
            def __init__(self, provider_id: str) -> None:
                self.provider_id = provider_id

            async def search(self, *, query: str, location: str | None, max_results: int) -> list[JobSearchResult]:
                assert query == "developer"
                assert location == "Toronto"
                assert max_results == 3
                started.append(self.provider_id)
                if len(started) == 3:
                    release.set()
                await asyncio.wait_for(release.wait(), timeout=0.2)
                return [_make_search_result(self.provider_id, "1", f"{self.provider_id} developer", "Acme")]

        providers = {
            "eluta": FakeProvider("eluta"),
            "jobbank": FakeProvider("jobbank"),
            "workbc": FakeProvider("workbc"),
        }
        monkeypatch.setattr(
            search_jobs_module,
            "get_provider_bindings",
            lambda runtime: tuple(providers.values()),
        )

        outcomes = await search_jobs_module._search_providers(
            FakeRuntime(),
            FakeContext(),
            "developer",
            "Toronto",
            3,
        )

        assert started == ["eluta", "jobbank", "workbc"]
        assert [outcome.provider_id for outcome in outcomes] == ["eluta", "jobbank", "workbc"]
        assert [outcome.status for outcome in outcomes] == ["live", "live", "live"]
        assert [outcome.results[0].provider_id for outcome in outcomes] == [
            "eluta",
            "jobbank",
            "workbc",
        ]

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.runtime.ElutaProvider", autospec=True)
    async def test_tool_descriptor_does_not_leak_provider_details(self, mock_eluta_provider, mock_camofox):
        mock_browser = AsyncMock()
        mock_camofox.return_value = mock_browser

        from jobili.app import create_app

        app = create_app()
        tools = await app.list_tools()
        descriptor_text = "\n".join(
            "\n".join(
                (
                    str(tool.name),
                    str(tool.description),
                    str(getattr(tool, "parameters", "")),
                    str(tool.output_schema),
                    str(tool.annotations),
                )
            )
            for tool in tools
        )

        for forbidden in ("Eluta", "RSS", "provider-provided", "Too Many Feeds"):
            assert forbidden not in descriptor_text


class TestGetJobDetailTool:
    """In-memory integration tests for get_job_detail tool using mocked providers."""

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.tools.get_job_detail.resolve_job_id")
    async def test_returns_structured_failure_for_invalid_job_id(self, mock_resolve, mock_camofox):
        mock_browser = AsyncMock()
        mock_camofox.return_value = mock_browser
        mock_resolve.return_value = None

        from jobili.app import create_app

        app = create_app()
        async with Client(app) as client:
            result = await client.call_tool(
                "get_job_detail",
                {"job_ids": ["j_invalid_id"]},
            )

        assert result.structured_content == {
            "requestedCount": 1,
            "totalResults": 0,
            "failedCount": 1,
            "results": [],
            "failures": [
                {
                    "jobId": "j_invalid_id",
                    "message": "Invalid or expired job ID. Use search_jobs to get fresh job IDs.",
                }
            ],
        }

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.tools.get_job_detail.resolve_job_id")
    @patch("jobili.runtime.JobAliasRepository")
    @patch("jobili.runtime.JobDetailRepository")
    @patch("jobili.runtime.ElutaProvider", autospec=True)
    async def test_returns_detail_for_eluta_job(
        self, mock_eluta_provider, mock_detail_repo, mock_alias_repo, mock_resolve, mock_camofox
    ):
        mock_browser = AsyncMock()
        mock_camofox.return_value = mock_browser
        mock_resolve.return_value = ("eluta", "12345")
        mock_alias_repo.return_value.get = AsyncMock(return_value=None)
        mock_alias_repo.return_value.upsert = AsyncMock(return_value="j_abc123456789012345678")
        mock_detail_repo.return_value.get_fresh_full_identity = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_fresh_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_listing = AsyncMock(return_value=None)
        mock_detail_repo.return_value.mark_fetch_error = AsyncMock()
        mock_detail_repo.return_value.upsert_full = AsyncMock()

        mock_eluta = mock_eluta_provider.return_value
        mock_eluta.get_detail = AsyncMock(return_value=_make_detail_result("eluta", "12345", "Engineer", "ElutaCo"))

        from jobili.app import create_app

        app = create_app()
        async with Client(app) as client:
            result = await client.call_tool(
                "get_job_detail",
                {"job_ids": ["j_abc123456789012345678"]},
            )

        sc = result.structured_content
        assert sc["totalResults"] == 1
        detail = sc["results"][0]
        assert detail["title"] == "Engineer"
        assert detail["employer"] == "ElutaCo"
        assert detail["detailStatus"] == "full"
        assert "text" not in sc
        assert result.content[0].text.startswith("# Engineer")
        assert not result.meta
        mock_detail_repo.return_value.upsert_full.assert_awaited_once()
        assert mock_detail_repo.return_value.upsert_full.await_args.kwargs["ttl_seconds"] == 1209600

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.tools.get_job_detail.resolve_job_id")
    @patch("jobili.runtime.JobAliasRepository")
    @patch("jobili.runtime.JobDetailRepository")
    @patch("jobili.runtime.ElutaProvider", autospec=True)
    async def test_eluta_detail_without_applicant_url_is_served_but_not_persisted(
        self, mock_eluta_provider, mock_detail_repo, mock_alias_repo, mock_resolve, mock_browser
    ):
        job_id = "j_abc123456789012345678"
        provider_apply_url = "https://www.eluta.ca/direct/i?i=12345&imo=12"
        mock_browser.return_value = AsyncMock()
        mock_resolve.return_value = ("eluta", "12345")
        mock_alias_repo.return_value.get = AsyncMock(return_value=None)
        mock_alias_repo.return_value.upsert = AsyncMock(return_value=job_id)
        mock_detail_repo.return_value.get_fresh_full_identity = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_fresh_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_listing = AsyncMock(return_value=None)
        mock_detail_repo.return_value.mark_fetch_error = AsyncMock()
        mock_detail_repo.return_value.upsert_full = AsyncMock()

        invalid_detail = _make_detail_result("eluta", "12345", "Engineer", "ElutaCo").model_copy(
            update={
                "apply_url": provider_apply_url,
                "provider_apply_url": provider_apply_url,
                "external_apply_url": None,
            }
        )
        mock_eluta_provider.return_value.get_detail = AsyncMock(return_value=invalid_detail)

        from jobili.app import create_app

        async with Client(create_app()) as client:
            result = await client.call_tool("get_job_detail", {"job_ids": [job_id]})

        assert result.structured_content["failedCount"] == 0
        assert result.structured_content["results"][0].get("applyUrl") is None
        mock_alias_repo.return_value.upsert.assert_not_awaited()
        mock_detail_repo.return_value.upsert_full.assert_not_awaited()

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.tools.get_job_detail.resolve_job_id")
    @patch("jobili.runtime.JobAliasRepository")
    @patch("jobili.runtime.JobDetailRepository")
    @patch("jobili.runtime.ElutaProvider", autospec=True)
    async def test_returns_cached_detail_only_when_current_identity_matches(
        self, mock_eluta_provider, mock_detail_repo, mock_alias_repo, mock_resolve, mock_camofox
    ):
        mock_browser = AsyncMock()
        mock_camofox.return_value = mock_browser
        job_id = "j_abc123456789012345678"
        detail_url = "https://www.eluta.ca/spl/engineer-12345?imo=4"
        provider_apply_url = "https://www.eluta.ca/direct/i?i=12345&imo=4"
        final_apply_url = "https://ats.example.test/apply/12345"
        mock_resolve.return_value = ("eluta", "12345")
        mock_alias_repo.return_value.get = AsyncMock(
            return_value=JobAlias(
                opaque_id=job_id,
                provider_id="eluta",
                provider_job_id="12345",
                detail_url=detail_url,
                provider_apply_url=provider_apply_url,
                external_apply_url=final_apply_url,
            )
        )
        identity = detail_cache_identity_from_urls(
            provider_id="eluta",
            provider_job_id="12345",
            posting_url=detail_url,
            final_apply_url=final_apply_url,
        )
        assert identity is not None
        mock_detail_repo.return_value.get_fresh_full_identity = AsyncMock(return_value=identity)
        mock_detail_repo.return_value.get_fresh_full = AsyncMock(
            return_value=_make_detail_result("eluta", "12345", "Cached Engineer", "ElutaCo")
        )
        mock_eluta = mock_eluta_provider.return_value
        mock_eluta.resolve_detail_cache_identity = AsyncMock(return_value=identity)
        mock_eluta.get_detail = AsyncMock()

        from jobili.app import create_app

        app = create_app()
        async with Client(app) as client:
            result = await client.call_tool(
                "get_job_detail",
                {"job_ids": [job_id]},
            )

        sc = result.structured_content
        assert sc["totalResults"] == 1
        assert sc["results"][0]["title"] == "Cached Engineer"
        assert not result.meta
        mock_eluta.resolve_detail_cache_identity.assert_awaited_once()
        mock_eluta.get_detail.assert_not_awaited()
        mock_detail_repo.return_value.get_fresh_full.assert_awaited_once_with(job_id, identity)

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.tools.get_job_detail.resolve_job_id")
    @patch("jobili.runtime.JobAliasRepository")
    @patch("jobili.runtime.JobDetailRepository")
    @patch("jobili.runtime.ElutaProvider", autospec=True)
    async def test_cold_detail_miss_skips_cache_identity_validation(
        self, mock_eluta_provider, mock_detail_repo, mock_alias_repo, mock_resolve, mock_browser
    ):
        mock_browser.return_value = AsyncMock()
        job_id = "j_abc123456789012345678"
        mock_resolve.return_value = ("eluta", "12345")
        mock_alias_repo.return_value.get = AsyncMock(
            return_value=JobAlias(
                opaque_id=job_id,
                provider_id="eluta",
                provider_job_id="12345",
                detail_url="https://www.eluta.ca/spl/engineer-12345?imo=4",
                provider_apply_url="https://www.eluta.ca/direct/i?i=12345&imo=4",
            )
        )
        mock_alias_repo.return_value.upsert = AsyncMock(return_value=job_id)
        mock_detail_repo.return_value.get_fresh_full_identity = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_fresh_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_listing = AsyncMock(return_value=None)
        mock_detail_repo.return_value.mark_fetch_error = AsyncMock()
        mock_detail_repo.return_value.upsert_full = AsyncMock()
        mock_eluta = mock_eluta_provider.return_value
        mock_eluta.resolve_detail_cache_identity = AsyncMock()
        mock_eluta.get_detail = AsyncMock(
            return_value=_make_detail_result("eluta", "12345", "Fresh Engineer", "ElutaCo")
        )

        from jobili.app import create_app

        app = create_app()
        async with Client(app) as client:
            result = await client.call_tool("get_job_detail", {"job_ids": [job_id]})

        assert result.structured_content["failedCount"] == 0
        mock_eluta.resolve_detail_cache_identity.assert_not_awaited()
        mock_eluta.get_detail.assert_awaited_once()

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.tools.get_job_detail.resolve_job_id")
    @patch("jobili.runtime.JobAliasRepository")
    @patch("jobili.runtime.JobDetailRepository")
    @patch("jobili.runtime.ElutaProvider", autospec=True)
    async def test_validator_unavailable_forces_full_detail_fetch(
        self, mock_eluta_provider, mock_detail_repo, mock_alias_repo, mock_resolve, mock_browser
    ):
        mock_browser.return_value = AsyncMock()
        job_id = "j_abc123456789012345678"
        mock_resolve.return_value = ("eluta", "12345")
        mock_alias_repo.return_value.get = AsyncMock(
            return_value=JobAlias(
                opaque_id=job_id,
                provider_id="eluta",
                provider_job_id="12345",
                detail_url="https://www.eluta.ca/spl/engineer-12345?imo=4",
                provider_apply_url="https://www.eluta.ca/direct/i?i=12345&imo=4",
            )
        )
        mock_alias_repo.return_value.upsert = AsyncMock(return_value=job_id)
        candidate_identity = detail_cache_identity_from_urls(
            provider_id="eluta",
            provider_job_id="12345",
            posting_url="https://www.eluta.ca/spl/engineer-12345?imo=4",
            final_apply_url="https://ats.example.test/previous",
        )
        assert candidate_identity is not None
        mock_detail_repo.return_value.get_fresh_full_identity = AsyncMock(return_value=candidate_identity)
        mock_detail_repo.return_value.get_fresh_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_listing = AsyncMock(return_value=None)
        mock_detail_repo.return_value.mark_fetch_error = AsyncMock()
        mock_detail_repo.return_value.upsert_full = AsyncMock()
        mock_eluta = mock_eluta_provider.return_value
        mock_eluta.resolve_detail_cache_identity = AsyncMock(return_value=None)
        mock_eluta.get_detail = AsyncMock(
            return_value=_make_detail_result("eluta", "12345", "Fresh Engineer", "ElutaCo")
        )

        from jobili.app import create_app

        app = create_app()
        async with Client(app) as client:
            result = await client.call_tool("get_job_detail", {"job_ids": [job_id]})

        assert result.structured_content["results"][0]["title"] == "Fresh Engineer"
        mock_eluta.resolve_detail_cache_identity.assert_awaited_once()
        mock_detail_repo.return_value.get_fresh_full.assert_not_awaited()
        mock_eluta.get_detail.assert_awaited_once()
        assert mock_eluta.get_detail.await_args.kwargs["external_apply_url"] is None

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.tools.get_job_detail.resolve_job_id")
    @patch("jobili.runtime.JobAliasRepository")
    @patch("jobili.runtime.JobDetailRepository")
    @patch("jobili.runtime.ElutaProvider", autospec=True)
    async def test_fresh_cache_validation_result_is_reused_by_cold_detail_fetch(
        self, mock_eluta_provider, mock_detail_repo, mock_alias_repo, mock_resolve, mock_browser
    ):
        mock_browser.return_value = AsyncMock()
        job_id = "j_abc123456789012345678"
        detail_url = "https://www.eluta.ca/spl/engineer-12345?imo=4"
        provider_apply_url = "https://www.eluta.ca/direct/i?i=12345&imo=4"
        stale_apply_url = "https://ats.example.test/stale"
        current_apply_url = "https://ats.example.test/current"
        mock_resolve.return_value = ("eluta", "12345")
        mock_alias_repo.return_value.get = AsyncMock(
            return_value=JobAlias(
                opaque_id=job_id,
                provider_id="eluta",
                provider_job_id="12345",
                detail_url=detail_url,
                provider_apply_url=provider_apply_url,
                external_apply_url=stale_apply_url,
            )
        )
        mock_alias_repo.return_value.upsert = AsyncMock(return_value=job_id)
        stale_identity = detail_cache_identity_from_urls(
            provider_id="eluta",
            provider_job_id="12345",
            posting_url=detail_url,
            final_apply_url=stale_apply_url,
        )
        assert stale_identity is not None
        mock_detail_repo.return_value.get_fresh_full_identity = AsyncMock(return_value=stale_identity)
        mock_detail_repo.return_value.get_fresh_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_listing = AsyncMock(return_value=None)
        mock_detail_repo.return_value.mark_fetch_error = AsyncMock()
        mock_detail_repo.return_value.upsert_full = AsyncMock()
        identity = detail_cache_identity_from_urls(
            provider_id="eluta",
            provider_job_id="12345",
            posting_url=detail_url,
            final_apply_url=current_apply_url,
        )
        assert identity is not None
        mock_eluta = mock_eluta_provider.return_value
        mock_eluta.resolve_detail_cache_identity = AsyncMock(return_value=identity)
        mock_eluta.get_detail = AsyncMock(
            return_value=_make_detail_result("eluta", "12345", "Fresh Engineer", "ElutaCo")
        )

        from jobili.app import create_app

        app = create_app()
        async with Client(app) as client:
            result = await client.call_tool("get_job_detail", {"job_ids": [job_id]})

        assert result.structured_content["failedCount"] == 0
        mock_eluta.get_detail.assert_awaited_once()
        assert mock_eluta.get_detail.await_args.kwargs["external_apply_url"] == current_apply_url

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.tools.get_job_detail.resolve_job_id")
    @patch("jobili.runtime.JobAliasRepository")
    @patch("jobili.runtime.JobDetailRepository")
    @patch("jobili.runtime.ElutaProvider", autospec=True)
    async def test_expected_provider_challenge_returns_cached_listing_fallback(
        self, mock_eluta_provider, mock_detail_repo, mock_alias_repo, mock_resolve, mock_browser
    ):
        mock_browser.return_value = AsyncMock()
        mock_resolve.return_value = ("eluta", "12345")
        mock_alias_repo.return_value.get = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_fresh_full_identity = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_fresh_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_listing = AsyncMock(
            return_value=_make_detail_result("eluta", "12345", "Listing Only", "ElutaCo")
        )
        mock_detail_repo.return_value.mark_fetch_error = AsyncMock()
        mock_eluta = mock_eluta_provider.return_value
        mock_eluta.resolve_detail_cache_identity = AsyncMock(return_value=_make_detail_identity("eluta", "12345"))
        mock_eluta.get_detail = AsyncMock(
            side_effect=ProviderOperationError(
                provider_id="eluta",
                operation="detail",
                kind=ProviderResponseKind.CHALLENGE,
                reason="sandbox",
            )
        )

        from jobili.app import create_app

        app = create_app()
        async with Client(app) as client:
            result = await client.call_tool("get_job_detail", {"job_ids": ["j_abc123456789012345678"]})

        sc = result.structured_content
        assert sc["totalResults"] == 1
        assert sc["results"][0]["title"] == "Listing Only"
        assert sc["results"][0]["detailStatus"] == "listing_fallback"
        assert "**Detail status:** listing_fallback" in result.content[0].text
        mock_detail_repo.return_value.get_any_listing.assert_awaited_once_with("j_abc123456789012345678")
        mock_detail_repo.return_value.mark_fetch_error.assert_awaited_once()

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.tools.get_job_detail.resolve_job_id")
    @patch("jobili.runtime.JobAliasRepository")
    @patch("jobili.runtime.JobDetailRepository")
    @patch("jobili.runtime.ElutaProvider", autospec=True)
    async def test_timeout_returns_cached_listing_fallback_even_when_dev_fail_loud(
        self, mock_eluta_provider, mock_detail_repo, mock_alias_repo, mock_resolve, mock_browser
    ):
        mock_browser.return_value = AsyncMock()
        mock_resolve.return_value = ("eluta", "12345")
        mock_alias_repo.return_value.get = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_fresh_full_identity = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_fresh_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_listing = AsyncMock(
            return_value=_make_detail_result("eluta", "12345", "Listing Timeout Fallback", "ElutaCo")
        )
        mock_detail_repo.return_value.mark_fetch_error = AsyncMock()
        mock_eluta = mock_eluta_provider.return_value
        mock_eluta.resolve_detail_cache_identity = AsyncMock(return_value=_make_detail_identity("eluta", "12345"))
        mock_eluta.get_detail = AsyncMock(side_effect=TimeoutError)

        original_dev_fail_loud = settings.jobili_dev_fail_loud
        settings.jobili_dev_fail_loud = True
        try:
            from jobili.app import create_app

            app = create_app()
            async with Client(app) as client:
                result = await client.call_tool("get_job_detail", {"job_ids": ["j_abc123456789012345678"]})
        finally:
            settings.jobili_dev_fail_loud = original_dev_fail_loud

        sc = result.structured_content
        assert sc["totalResults"] == 1
        assert sc["results"][0]["title"] == "Listing Timeout Fallback"
        mock_detail_repo.return_value.get_any_listing.assert_awaited_once_with("j_abc123456789012345678")
        mock_detail_repo.return_value.mark_fetch_error.assert_awaited_once()

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.tools.get_job_detail.resolve_job_id")
    @patch("jobili.runtime.JobAliasRepository")
    @patch("jobili.runtime.JobDetailRepository")
    @patch("jobili.runtime.ElutaProvider", autospec=True)
    async def test_unexpected_error_returns_cached_listing_fallback_even_when_dev_fail_loud(
        self, mock_eluta_provider, mock_detail_repo, mock_alias_repo, mock_resolve, mock_browser
    ):
        mock_browser.return_value = AsyncMock()
        mock_resolve.return_value = ("eluta", "12345")
        mock_alias_repo.return_value.get = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_fresh_full_identity = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_fresh_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_listing = AsyncMock(
            return_value=_make_detail_result("eluta", "12345", "Listing Error Fallback", "ElutaCo")
        )
        mock_detail_repo.return_value.mark_fetch_error = AsyncMock()
        mock_eluta = mock_eluta_provider.return_value
        mock_eluta.resolve_detail_cache_identity = AsyncMock(return_value=_make_detail_identity("eluta", "12345"))
        mock_eluta.get_detail = AsyncMock(side_effect=RuntimeError("boom"))

        original_dev_fail_loud = settings.jobili_dev_fail_loud
        settings.jobili_dev_fail_loud = True
        try:
            from jobili.app import create_app

            app = create_app()
            async with Client(app) as client:
                result = await client.call_tool("get_job_detail", {"job_ids": ["j_abc123456789012345678"]})
        finally:
            settings.jobili_dev_fail_loud = original_dev_fail_loud

        sc = result.structured_content
        assert sc["totalResults"] == 1
        assert sc["results"][0]["title"] == "Listing Error Fallback"
        mock_detail_repo.return_value.get_any_listing.assert_awaited_once_with("j_abc123456789012345678")
        mock_detail_repo.return_value.mark_fetch_error.assert_awaited_once()

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.tools.get_job_detail.resolve_job_id")
    @patch("jobili.runtime.JobAliasRepository")
    @patch("jobili.runtime.JobDetailRepository")
    @patch("jobili.runtime.ElutaProvider", autospec=True)
    async def test_returns_stale_cached_detail_when_provider_returns_none(
        self, mock_eluta_provider, mock_detail_repo, mock_alias_repo, mock_resolve, mock_camofox
    ):
        mock_browser = AsyncMock()
        mock_camofox.return_value = mock_browser
        mock_resolve.return_value = ("eluta", "12345")
        mock_alias_repo.return_value.get = AsyncMock(return_value=None)
        mock_alias_repo.return_value.upsert = AsyncMock(return_value="j_abc123456789012345678")
        mock_detail_repo.return_value.get_fresh_full_identity = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_fresh_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_full = AsyncMock(
            return_value=_make_detail_result("eluta", "12345", "Stale Engineer", "ElutaCo")
        )
        mock_detail_repo.return_value.mark_fetch_error = AsyncMock()
        mock_detail_repo.return_value.upsert_full = AsyncMock()

        mock_eluta = mock_eluta_provider.return_value
        mock_eluta.resolve_detail_cache_identity = AsyncMock(return_value=_make_detail_identity("eluta", "12345"))
        mock_eluta.get_detail = AsyncMock(return_value=None)

        from jobili.app import create_app

        app = create_app()
        async with Client(app) as client:
            result = await client.call_tool(
                "get_job_detail",
                {"job_ids": ["j_abc123456789012345678"]},
            )

        sc = result.structured_content
        assert sc["totalResults"] == 1
        assert sc["results"][0]["title"] == "Stale Engineer"
        assert sc["results"][0]["detailStatus"] == "stale_full"
        assert not result.meta
        mock_detail_repo.return_value.mark_fetch_error.assert_awaited_once()
        mock_detail_repo.return_value.upsert_full.assert_not_awaited()

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.tools.get_job_detail.resolve_job_id")
    @patch("jobili.runtime.JobAliasRepository")
    @patch("jobili.runtime.JobDetailRepository")
    @patch("jobili.runtime.ElutaProvider", autospec=True)
    async def test_fetches_batched_details_concurrently(
        self, mock_eluta_provider, mock_detail_repo, mock_alias_repo, mock_resolve, mock_camofox
    ):
        mock_browser = AsyncMock()
        mock_camofox.return_value = mock_browser
        ids = ["j_one", "j_two", "j_three"]
        provider_ids = {"j_one": "1", "j_two": "2", "j_three": "3"}

        async def resolve(job_id: str, **kwargs):
            return "eluta", provider_ids[job_id]

        mock_resolve.side_effect = resolve
        mock_alias_repo.return_value.get = AsyncMock(return_value=None)
        mock_alias_repo.return_value.upsert = AsyncMock(side_effect=lambda alias: alias.opaque_id)
        mock_detail_repo.return_value.get_fresh_full_identity = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_fresh_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_listing = AsyncMock(return_value=None)
        mock_detail_repo.return_value.mark_fetch_error = AsyncMock()
        mock_detail_repo.return_value.upsert_full = AsyncMock()

        started: list[str] = []
        release = asyncio.Event()

        async def get_detail(provider_job_id: str, **kwargs):
            started.append(provider_job_id)
            if len(started) == len(ids):
                release.set()
            await asyncio.wait_for(release.wait(), timeout=0.2)
            return _make_detail_result("eluta", provider_job_id, f"Engineer {provider_job_id}", "ElutaCo")

        mock_eluta = mock_eluta_provider.return_value
        mock_eluta.get_detail = AsyncMock(side_effect=get_detail)

        from jobili.app import create_app

        app = create_app()
        async with Client(app) as client:
            result = await client.call_tool("get_job_detail", {"job_ids": ids})

        sc = result.structured_content
        assert started == ["1", "2", "3"]
        assert sc["totalResults"] == 3
        assert [item["title"] for item in sc["results"]] == ["Engineer 1", "Engineer 2", "Engineer 3"]
        assert result.content[0].text.startswith("Detail 1 of 3")
        assert mock_eluta.get_detail.await_count == 3

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.tools.get_job_detail.resolve_job_id")
    @patch("jobili.runtime.JobAliasRepository")
    @patch("jobili.runtime.JobDetailRepository")
    @patch("jobili.runtime.ElutaProvider", autospec=True)
    async def test_concurrent_identical_detail_calls_share_one_provider_fetch(
        self, mock_eluta_provider, mock_detail_repo, mock_alias_repo, mock_resolve, mock_camofox
    ):
        mock_camofox.return_value = AsyncMock()
        job_id = "j_abc123456789012345678"
        mock_resolve.return_value = ("eluta", "12345")
        mock_alias_repo.return_value.get = AsyncMock(return_value=None)
        mock_alias_repo.return_value.upsert = AsyncMock(return_value=job_id)
        mock_detail_repo.return_value.get_fresh_full_identity = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_fresh_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_listing = AsyncMock(return_value=None)
        mock_detail_repo.return_value.mark_fetch_error = AsyncMock()
        mock_detail_repo.return_value.upsert_full = AsyncMock()

        started = asyncio.Event()
        release = asyncio.Event()

        async def get_detail(provider_job_id: str, **kwargs):
            started.set()
            await release.wait()
            return _make_detail_result("eluta", provider_job_id, "Shared Engineer", "ElutaCo")

        mock_eluta = mock_eluta_provider.return_value
        mock_eluta.get_detail = AsyncMock(side_effect=get_detail)

        from jobili.app import create_app

        app = create_app()
        async with Client(app) as client:
            first = asyncio.create_task(client.call_tool("get_job_detail", {"job_ids": [job_id]}))
            second = asyncio.create_task(client.call_tool("get_job_detail", {"job_ids": [job_id]}))
            await started.wait()
            await asyncio.sleep(0.05)
            release.set()
            first_result, second_result = await asyncio.gather(first, second)

        assert first_result.structured_content["results"][0]["title"] == "Shared Engineer"
        assert second_result.structured_content["results"][0]["title"] == "Shared Engineer"
        assert mock_eluta.get_detail.await_count == 1

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.tools.get_job_detail.resolve_job_id")
    @patch("jobili.runtime.JobAliasRepository")
    @patch("jobili.runtime.JobDetailRepository")
    @patch("jobili.runtime.ElutaProvider", autospec=True)
    async def test_fetches_batched_details_reports_partial_failures_without_aborting(
        self, mock_eluta_provider, mock_detail_repo, mock_alias_repo, mock_resolve, mock_camofox
    ):
        mock_browser = AsyncMock()
        mock_camofox.return_value = mock_browser
        ids = ["j_one", "j_two", "j_three"]
        provider_ids = {"j_one": "1", "j_two": "2", "j_three": "3"}

        async def resolve(job_id: str, **kwargs):
            return "eluta", provider_ids[job_id]

        mock_resolve.side_effect = resolve
        mock_alias_repo.return_value.get = AsyncMock(return_value=None)
        mock_alias_repo.return_value.upsert = AsyncMock(side_effect=lambda alias: alias.opaque_id)
        mock_detail_repo.return_value.get_fresh_full_identity = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_fresh_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_listing = AsyncMock(return_value=None)
        mock_detail_repo.return_value.mark_fetch_error = AsyncMock()
        mock_detail_repo.return_value.upsert_full = AsyncMock()

        async def get_detail(provider_job_id: str, **kwargs):
            if provider_job_id == "2":
                raise ToolError("Simulated provider error")
            return _make_detail_result("eluta", provider_job_id, f"Engineer {provider_job_id}", "ElutaCo")

        mock_eluta = mock_eluta_provider.return_value
        mock_eluta.get_detail = AsyncMock(side_effect=get_detail)

        from jobili.app import create_app

        app = create_app()
        async with Client(app) as client:
            result = await client.call_tool("get_job_detail", {"job_ids": ids})

        sc = result.structured_content
        assert sc["requestedCount"] == 3
        assert sc["totalResults"] == 2
        assert sc["failedCount"] == 1
        assert [item["title"] for item in sc["results"]] == ["Engineer 1", "Engineer 3"]
        assert sc["failures"] == [{"jobId": "j_two", "message": "Simulated provider error"}]
        assert "Returned 2 of 3 requested job details" in result.content[0].text
        assert "j_two: Simulated provider error" in result.content[0].text
        assert mock_eluta.get_detail.await_count == 3

    @patch("jobili.runtime.BrowserOxideClient")
    @patch("jobili.tools.get_job_detail.resolve_job_id")
    @patch("jobili.runtime.JobAliasRepository")
    @patch("jobili.runtime.JobDetailRepository")
    @patch("jobili.runtime.ElutaProvider", autospec=True)
    async def test_fetches_batched_details_returns_structured_failures_when_all_fail(
        self, mock_eluta_provider, mock_detail_repo, mock_alias_repo, mock_resolve, mock_camofox
    ):
        mock_browser = AsyncMock()
        mock_camofox.return_value = mock_browser
        ids = ["j_one", "j_two"]
        provider_ids = {"j_one": "1", "j_two": "2"}

        async def resolve(job_id: str, **kwargs):
            return "eluta", provider_ids[job_id]

        mock_resolve.side_effect = resolve
        mock_alias_repo.return_value.get = AsyncMock(return_value=None)
        mock_alias_repo.return_value.upsert = AsyncMock(side_effect=lambda alias: alias.opaque_id)
        mock_detail_repo.return_value.get_fresh_full_identity = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_fresh_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_full = AsyncMock(return_value=None)
        mock_detail_repo.return_value.get_any_listing = AsyncMock(return_value=None)
        mock_detail_repo.return_value.mark_fetch_error = AsyncMock()
        mock_detail_repo.return_value.upsert_full = AsyncMock()

        async def get_detail(provider_job_id: str, **kwargs):
            raise ToolError(f"Simulated error for {provider_job_id}")

        mock_eluta = mock_eluta_provider.return_value
        mock_eluta.get_detail = AsyncMock(side_effect=get_detail)

        from jobili.app import create_app

        app = create_app()
        async with Client(app) as client:
            result = await client.call_tool("get_job_detail", {"job_ids": ids})

        sc = result.structured_content
        assert sc["requestedCount"] == 2
        assert sc["totalResults"] == 0
        assert sc["failedCount"] == 2
        assert sc["results"] == []
        assert sc["failures"] == [
            {"jobId": "j_one", "message": "Simulated error for 1"},
            {"jobId": "j_two", "message": "Simulated error for 2"},
        ]
        assert "Returned 0 of 2 requested job details; 2 failed." in result.content[0].text
        assert "j_one: Simulated error for 1" in result.content[0].text
        assert "j_two: Simulated error for 2" in result.content[0].text


class TestMergeSearchResults:
    def test_round_robins_providers_and_defers_repeated_display_keys(self):
        eluta_results = [
            _make_search_result("eluta", "e1", "Systems Analyst", "PHSA"),
            _make_search_result("eluta", "e2", "Systems Analyst", "PHSA"),
            _make_search_result("eluta", "e3", "Integration Architect", "PHSA"),
        ]
        jobbank_results = [
            _make_search_result("jobbank", "j1", "Software Developer", "Optix"),
            _make_search_result("jobbank", "j2", "Software Developer", "Aequilibrium"),
        ]

        merged = merge_search_results([eluta_results, jobbank_results], 5)

        assert [(item.provider_id, item.provider_job_id) for item in merged] == [
            ("eluta", "e1"),
            ("jobbank", "j1"),
            ("eluta", "e3"),
            ("jobbank", "j2"),
            ("eluta", "e2"),
        ]

    def test_removes_exact_provider_job_duplicates_but_keeps_distinct_requisitions(self):
        first = _make_search_result("eluta", "e1", "Senior Developer", "PHSA")
        exact_duplicate = _make_search_result("eluta", "e1", "Senior Developer", "PHSA")
        distinct_same_display = _make_search_result("eluta", "e2", "Senior Developer", "PHSA")

        merged = merge_search_results([[first, exact_duplicate, distinct_same_display]], 10)

        assert [(item.provider_id, item.provider_job_id) for item in merged] == [("eluta", "e1"), ("eluta", "e2")]

    def test_preserves_provider_native_order_when_only_one_provider_contributes(self):
        first = _make_search_result("eluta", "e1", "Benefits Coordinator", "Bayshore")
        first.snippet = "Healthcare role near Toronto."
        second = _make_search_result("eluta", "e2", "registered nurse (R.N.)", "Clinic")

        merged = merge_search_results([[first, second]], 2, query="registered nurse")

        assert [(item.provider_id, item.provider_job_id) for item in merged] == [
            ("eluta", "e1"),
            ("eluta", "e2"),
        ]

    def test_prefers_title_relevant_results_when_query_is_available(self):
        weak_eluta_result = _make_search_result("eluta", "e1", "Benefits Coordinator", "Bayshore")
        weak_eluta_result.snippet = "Healthcare role near Toronto."
        strong_jobbank_result = _make_search_result("jobbank", "j1", "registered nurse (R.N.)", "Clinic")
        other_jobbank_result = _make_search_result("jobbank", "j2", "clinic nurse", "Clinic")

        merged = merge_search_results(
            [[weak_eluta_result], [strong_jobbank_result, other_jobbank_result]],
            3,
            query="registered nurse",
        )

        assert [(item.provider_id, item.provider_job_id) for item in merged] == [
            ("jobbank", "j1"),
            ("jobbank", "j2"),
            ("eluta", "e1"),
        ]


def _make_search_result(
    provider_id: str,
    provider_job_id: str,
    title: str,
    employer: str,
) -> JobSearchResult:
    return JobSearchResult(
        provider_id=provider_id,
        provider_job_id=provider_job_id,
        title=title,
        employer=employer,
        detail_url=f"https://example.com/{provider_id}/{provider_job_id}",
        location="Toronto, ON",
        salary="$100K",
        posting_date=date(2026, 6, 8),
        employment_types=[EmploymentType.FULL_TIME],
        snippet="A great job.",
    )


def _make_detail_result(
    provider_id: str,
    provider_job_id: str,
    title: str,
    employer: str,
) -> JobDetail:
    return JobDetail(
        provider_id=provider_id,
        provider_job_id=provider_job_id,
        title=title,
        employer=employer,
        location="Toronto, ON",
        salary="$100K",
        posting_date=date(2026, 6, 8),
        employment_types=[EmploymentType.FULL_TIME],
        apply_url="https://example.com/apply",
        external_apply_url="https://example.com/apply",
        # A real posting body: job text past the summary-only threshold.
        description=(
            "Detailed job description here. Design, build, and operate backend services; review code; "
            "mentor engineers; and work with product on the roadmap. Requires five years of Python, "
            "experience with distributed systems, and clear written communication."
        ),
        sections=[{"heading": "Requirements", "content": "None."}],
    )


def _make_detail_identity(provider_id: str, provider_job_id: str):
    identity = detail_cache_identity_from_urls(
        provider_id=provider_id,
        provider_job_id=provider_job_id,
        posting_url=f"https://example.com/{provider_id}/{provider_job_id}",
        final_apply_url="https://example.com/apply",
    )
    assert identity is not None
    return identity


class TestDetailOutputCleanup:
    def test_cleans_cached_detail_ui_chrome_at_output_boundary(self):
        detail = JobDetail(
            provider_id="internal",
            provider_job_id="abc",
            title="Role",
            employer="Employer",
            location="Toronto, ON",
            description="Real description. ▼ Show more Featured Article unrelated article",
            sections=[{"heading": "Description", "content": "Real section. ▼ Show more"}],
        )

        output = detail_to_output("j_test", detail)

        assert output.description == "Real description."
        assert output.sections[0].content == "Real section."
        text = format_detail_text(output)
        assert "Show more" not in text
        assert "Featured Article" not in text

    def test_redacts_contact_identifiers_at_output_boundary(self):
        detail = JobDetail(
            provider_id="internal",
            provider_job_id="abc",
            title="Role",
            employer="Employer",
            apply_url="mailto:hiring.person@example.com",
            description="Email hiring.person@example.com or call 604-555-1212.",
            sections=[
                {
                    "heading": "How to apply",
                    "content": "Email: hiring.person@example.com; Phone: 604-555-1212 ext. 9; Fax: 604.555.9999",
                }
            ],
        )

        output = detail_to_output("j_test", detail)
        dumped = output.model_dump(mode="json", exclude_none=True)
        text = format_detail_text(output)

        assert "applyUrl" not in dumped
        assert "hiring.person@example.com" not in text
        assert "604-555-1212" not in text
        assert "604.555.9999" not in text
        assert "[redacted email]" in text
        assert "[redacted contact]" in text

    def test_preserves_exact_final_apply_url_including_query_and_fragment(self):
        detail = JobDetail(
            provider_id="internal",
            provider_job_id="abc",
            title="Role",
            employer="Employer",
            apply_url="https://example.com/apply?jobId=539151&locale=en_CA#section",
            external_apply_url="https://example.com/apply?jobId=539151&locale=en_CA#section",
            sections=[{"heading": "How to apply", "content": "Online: https://example.com/apply?token=abc123#section"}],
        )

        output = detail_to_output("j_test", detail)

        assert output.applyUrl == "https://example.com/apply?jobId=539151&locale=en_CA#section"

    def test_does_not_expose_provider_redirect_as_apply_url(self):
        detail = JobDetail(
            provider_id="eluta",
            provider_job_id="abc",
            title="Role",
            employer="Employer",
            apply_url="https://www.eluta.ca/direct/i?i=abc&imo=4",
            provider_apply_url="https://www.eluta.ca/direct/i?i=abc&imo=4",
            external_apply_url=None,
        )

        output = detail_to_output("j_test", detail)

        assert output.applyUrl is None

    @pytest.mark.parametrize(
        "provider_id,provider_url",
        [
            ("workbc", "https://www.workbc.ca/search-and-prepare-job/find-jobs#/job/49752584"),
            ("jobbank", "https://www.jobbank.gc.ca/jobsearch/jobposting/12345678"),
        ],
    )
    def test_does_not_expose_known_provider_host_as_final_apply_url(
        self,
        provider_id: str,
        provider_url: str,
    ):
        detail = JobDetail(
            provider_id=provider_id,
            provider_job_id="abc",
            title="Role",
            employer="Employer",
            apply_url=provider_url,
            provider_apply_url=provider_url,
            external_apply_url=provider_url,
        )

        output = detail_to_output("j_test", detail)

        assert output.applyUrl is None


class FakeMaintenanceRuntime:
    def __init__(self) -> None:
        self.maintenance = CacheMaintenance()
        self.background_tasks = FakeBackgroundTaskManager()


class FakeBackgroundTaskManager:
    def __init__(self) -> None:
        self.tasks: list[asyncio.Task[None]] = []

    def create_task(self, coro, *, name: str) -> asyncio.Task[None]:
        task = asyncio.create_task(coro, name=name)
        self.tasks.append(task)
        return task


class FakeMaintenanceRepository:
    def __init__(self) -> None:
        self.calls = 0

    async def prune_stale_jobs(self, *, retention_days: int):
        self.calls += 1
        return type(
            "Result",
            (),
            {"deleted_details": 0, "deleted_aliases": 0, "cutoff": date(2026, 1, 1)},
        )()


class TestCacheMaintenance:
    @pytest.mark.asyncio
    async def test_job_retention_days_zero_disables_cleanup(self):
        settings.jobili_job_retention_days = 0
        repo = FakeMaintenanceRepository()

        await maybe_prune_stale_jobs(FakeMaintenanceRuntime(), repo)

        assert repo.calls == 0

    @pytest.mark.asyncio
    async def test_cleanup_interval_prevents_repeated_cleanup(self):
        settings.jobili_job_retention_days = 120
        settings.jobili_job_retention_cleanup_interval_seconds = 86400
        repo = FakeMaintenanceRepository()
        runtime = FakeMaintenanceRuntime()

        await maybe_prune_stale_jobs(runtime, repo)
        await maybe_prune_stale_jobs(runtime, repo)

        assert repo.calls == 1

    @pytest.mark.asyncio
    async def test_cleanup_can_be_scheduled_off_hot_path(self):
        settings.jobili_job_retention_days = 120
        settings.jobili_job_retention_cleanup_interval_seconds = 86400
        repo = FakeMaintenanceRepository()
        runtime = FakeMaintenanceRuntime()

        schedule_stale_job_prune(runtime, repo)

        assert repo.calls == 0
        assert len(runtime.background_tasks.tasks) == 1
        await asyncio.gather(*runtime.background_tasks.tasks)
        assert repo.calls == 1

    @pytest.mark.asyncio
    async def test_scheduled_cleanup_interval_prevents_duplicate_tasks(self):
        settings.jobili_job_retention_days = 120
        settings.jobili_job_retention_cleanup_interval_seconds = 86400
        repo = FakeMaintenanceRepository()
        runtime = FakeMaintenanceRuntime()

        schedule_stale_job_prune(runtime, repo)
        schedule_stale_job_prune(runtime, repo)

        assert len(runtime.background_tasks.tasks) == 1
        await asyncio.gather(*runtime.background_tasks.tasks)
        assert repo.calls == 1
