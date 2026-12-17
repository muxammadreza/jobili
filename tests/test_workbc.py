from __future__ import annotations

import json
from typing import Any, Literal, cast

import pytest

from jobili.job_facts import EmploymentType, WorkArrangement
from jobili.models import JobDetail, JobDetailSection, JobSearchResult
from jobili.providers.snippets import detail_description_snippet
from jobili.providers.workbc.constants import DEFAULT_FILTERS, FILTER_KEYS
from jobili.providers.workbc.mapping import (
    detail_item_to_detail,
    is_description_like_search_result,
    search_item_to_result,
)
from jobili.providers.workbc.provider import WorkBCProvider, build_search_filters

SEARCH_ITEM = {
    "JobId": "49752584",
    "Title": "front-end Web developer",
    "DatePosted": "2026-06-19T12:08:00+00:00",
    "EmployerName": "QuoteMedia Ltd.",
    "City": "Vancouver",
    "HoursOfWork": {"Description": ["Full-time"]},
    "PeriodOfEmployment": {"Description": ["Permanent"]},
    "SalarySummary": "$80,000 annually",
    "WorkplaceType": {"Id": 0, "Description": "On-site only"},
}

DETAIL_ITEM = {
    **SEARCH_ITEM,
    "Province": "BC",
    "ExpireDate": "2026-07-10T12:08:00+00:00",
    "LastUpdated": "2026-06-19T12:08:00+00:00",
    "PositionsAvailable": 1,
    "ApplyEmailAddress": "cshworan@example.com",
    "ApplyPhoneNumber": "",
    "ApplyFaxNumber": "",
    "ApplyWebsite": "http://example.com/jobs/49752584/apply",
    "NocGroup": "Web developers and programmers (21234)",
    "Noc2021": "21234",
    "SalaryConditions": {"Description": ["Dental plan", "Health care plan"]},
    "SkillCategories": [
        {
            "Category": {"Id": 195, "Name": "Education"},
            "SkillCount": 1,
            "Skills": ["Bachelor's degree"],
        },
        {
            "Category": {"Id": 29, "Name": "Tasks"},
            "SkillCount": 2,
            "Skills": ["Design website code", "Test software code"],
        },
    ],
}


def test_workbc_requires_shared_route_pool() -> None:
    with pytest.raises(TypeError):
        WorkBCProvider()  # type: ignore[call-arg]


class FakeWorkBCProvider(WorkBCProvider):
    def __init__(
        self,
        search_payload: dict[str, object] | None = None,
        detail_payload: dict[str, object] | None = None,
    ) -> None:
        super().__init__(http_transport=cast(Any, object()))
        self.search_payload = search_payload or {"result": [SEARCH_ITEM], "count": 1, "pageSize": 1}
        self.detail_payload = detail_payload or {"result": [DETAIL_ITEM], "count": 1}
        self.search_bodies: list[dict[str, object]] = []
        self.requests: list[dict[str, object]] = []

    async def _call_text(
        self,
        url: str,
        *,
        method: Literal["GET", "POST"],
        headers: dict[str, str],
        session_key: str,
        body: str | None = None,
    ) -> str:
        self.requests.append(
            {"url": url, "method": method, "headers": headers, "body": body, "session_key": session_key}
        )
        if method == "POST":
            assert body is not None
            payload = json.loads(body)
            assert isinstance(payload, dict)
            self.search_bodies.append(payload)
            return json.dumps(self.search_payload)
        return json.dumps(self.detail_payload)


def test_build_search_filters_exactly_matches_workbc_schema() -> None:
    filters = build_search_filters(query="developer", location="Vancouver, BC", page=2, page_size=10)

    assert filters is not None
    assert set(filters) == FILTER_KEYS
    assert set(filters) == set(DEFAULT_FILTERS)
    assert filters["Page"] == 2
    assert filters["PageSize"] == 10
    assert filters["Keyword"] == "developer"
    assert filters["SearchLocations"] == [{"City": "Vancouver", "Region": "", "Postal": ""}]


def test_build_search_filters_skips_non_bc_locations() -> None:
    assert build_search_filters(query="developer", location="Toronto, ON", page=1, page_size=10) is None


def test_build_search_filters_uses_postal_code_location() -> None:
    filters = build_search_filters(query="developer", location="V5K 0A1", page=1, page_size=10)

    assert filters is not None
    assert filters["SearchLocations"] == [{"City": "", "Region": "", "Postal": "V5K0A1"}]


def test_search_mapping_does_not_append_bc_when_city_includes_region() -> None:
    result = search_item_to_result(
        {
            **SEARCH_ITEM,
            "City": "Virtual job based in Toronto, ON",
            "Province": "",
            "WorkplaceType": {"Id": 3, "Description": "Virtual job"},
        }
    )

    assert result is not None
    assert result.location == "Virtual job based in Toronto, ON"


def test_search_mapping_handles_live_api_shape() -> None:
    result = search_item_to_result(SEARCH_ITEM)

    assert result is not None
    assert result.provider_id == "workbc"
    assert result.provider_job_id == "49752584"
    assert result.title == "front-end Web developer"
    assert result.employer == "QuoteMedia Ltd."
    assert result.location == "Vancouver, BC"
    assert result.salary == "$80,000 annually"
    assert result.posting_date is not None
    assert result.posting_date.isoformat() == "2026-06-19"
    assert result.employment_types == [EmploymentType.FULL_TIME]
    assert result.employment_term == "Permanent"
    assert result.work_arrangement is WorkArrangement.ONSITE
    assert result.work_hours is None
    assert result.snippet is not None
    assert "Workplace: On-site only" in result.snippet
    assert "Hours: Full-time" in result.snippet
    assert "Salary: $80,000 annually" in result.snippet
    assert "job-details/49752584" in result.detail_url


def test_detail_mapping_builds_sections_and_apply_url() -> None:
    detail = detail_item_to_detail(DETAIL_ITEM)

    assert detail is not None
    assert detail.provider_id == "workbc"
    assert detail.apply_url == "http://example.com/jobs/49752584/apply"
    assert detail.external_apply_url == "http://example.com/jobs/49752584/apply"
    assert detail.employment_types == [EmploymentType.FULL_TIME]
    assert detail.employment_term == "Permanent"
    assert detail.work_arrangement is WorkArrangement.ONSITE
    sections = {section.heading: section.content for section in detail.sections}
    assert sections["Education"] == "Bachelor's degree"
    assert sections["Tasks"] == "Design website code; Test software code"
    assert sections["Benefits"] == "Dental plan; Health care plan"
    assert sections["NOC"] == "Web developers and programmers (21234)"
    assert "Online: http://example.com/jobs/49752584/apply" in sections["How to apply"]
    assert "Positions available: 1" in sections["Job metadata"]
    assert "Expires: 2026-07-10" in sections["Job metadata"]


def test_conflicting_structured_employment_terms_fail_closed() -> None:
    result = search_item_to_result(
        {
            **SEARCH_ITEM,
            "PeriodOfEmployment": {"Description": ["Permanent"]},
            "EmploymentTerms": {"Description": ["Temporary"]},
        }
    )

    assert result is not None
    assert result.employment_term is None


def test_detail_mapping_does_not_promote_bare_homepage_when_email_apply_exists() -> None:
    detail = detail_item_to_detail({**DETAIL_ITEM, "ApplyWebsite": "http://quotemedia.com/"})

    assert detail is not None
    assert detail.apply_url == "mailto:cshworan@example.com"
    assert detail.external_apply_url == "mailto:cshworan@example.com"
    sections = {section.heading: section.content for section in detail.sections}
    assert "Online: http://quotemedia.com/" in sections["How to apply"]


def test_detail_mapping_does_not_promote_workbc_internal_url_as_external_apply_url() -> None:
    detail = detail_item_to_detail(
        {
            **DETAIL_ITEM,
            "ApplyWebsite": "https://www.workbc.ca/search-and-prepare-job/find-jobs#/job/49752584",
            "ApplyEmailAddress": "",
        }
    )

    assert detail is not None
    assert detail.apply_url is None
    assert detail.external_apply_url is None


@pytest.mark.asyncio
async def test_provider_search_uses_direct_api_payload() -> None:
    provider = FakeWorkBCProvider()

    results = await provider.search("developer", "Vancouver, BC", max_results=1)

    assert len(results) == 1
    assert results[0].provider_id == "workbc"
    assert provider.search_bodies[0]["SearchLocations"] == [{"City": "Vancouver", "Region": "", "Postal": ""}]


@pytest.mark.asyncio
async def test_provider_detail_uses_detail_payload() -> None:
    provider = FakeWorkBCProvider()

    detail = await provider.get_detail("49752584")

    assert detail is not None
    assert detail.provider_id == "workbc"
    assert detail.provider_job_id == "49752584"


@pytest.mark.asyncio
async def test_provider_search_enriches_missing_snippet_from_detail_payload() -> None:
    provider = FakeWorkBCProvider()

    results = await provider.search("developer", "Vancouver, BC", max_results=1)

    assert len(results) == 1
    assert results[0].snippet is not None
    assert "Design website code" in results[0].snippet
    assert [item["method"] for item in provider.requests] == ["POST", "GET"]


def test_workbc_rejects_noc_only_search_snippet() -> None:
    result = JobSearchResult(
        provider_id="workbc",
        provider_job_id="external-1",
        title="Accountant",
        employer="Example Employer",
        snippet="Financial auditors and accountants (11100)",
        detail_url="https://example.com/jobs/external-1",
    )

    assert not is_description_like_search_result(result)


def test_workbc_rejects_metadata_only_search_snippet() -> None:
    result = JobSearchResult(
        provider_id="workbc",
        provider_job_id="external-2",
        title="Software Developer",
        employer="Example Employer",
        snippet="Hours: Full-time; Salary: $83,200 annually; Location: Vancouver, BC; Posted: 2026-06-24",
        detail_url="https://example.com/jobs/external-2",
    )

    assert not is_description_like_search_result(result)


def test_workbc_accepts_description_search_snippet() -> None:
    result = JobSearchResult(
        provider_id="workbc",
        provider_job_id="external-3",
        title="Software Developer",
        employer="Example Employer",
        snippet="Write, modify, integrate and test software code; Maintain existing computer programs by making modifications as required",
        detail_url="https://example.com/jobs/external-3",
    )

    assert is_description_like_search_result(result)


def test_detail_description_snippet_skips_administrative_sections() -> None:
    detail = JobDetail(
        provider_id="workbc",
        provider_job_id="external-1",
        title="Accountant",
        employer="Example Employer",
        sections=[
            JobDetailSection(heading="NOC", content="Financial auditors and accountants (11100)"),
            JobDetailSection(heading="How to apply", content="Online application instructions"),
            JobDetailSection(heading="Job metadata", content="Posted: 2026-06-24"),
        ],
    )

    assert detail_description_snippet(detail) is None


@pytest.mark.asyncio
async def test_workbc_search_and_detail_use_common_proxy_only_http_transport() -> None:
    import httpx

    from jobili.egress.qualification import WORKBC_STATIC
    from jobili.proxy import EgressRouter, ProxyEndpoint, ProxyPool, QualificationRecord
    from jobili.transport.http import HttpTransport

    endpoint = ProxyEndpoint(
        id="public-workbc-qualified",
        url="http://public.example:8080",
        source="public",
        observed_exit_ip="198.51.100.71",
        trust_class="untrusted_public",
        rps=100,
    )
    pool = ProxyPool((endpoint,))
    pool._states[endpoint.id].qualifications[WORKBC_STATIC] = QualificationRecord(0, 10**12, 10)
    requests: list[tuple[str, str, bytes]] = []
    created_for: list[str] = []

    def factory(proxy_url: str) -> httpx.AsyncClient:
        created_for.append(proxy_url)

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append((request.method, str(request.url), request.content))
            if request.method == "POST":
                return httpx.Response(
                    200,
                    json={"result": [SEARCH_ITEM], "count": 1, "pageSize": 1},
                    request=request,
                )
            return httpx.Response(
                200,
                json={"result": [DETAIL_ITEM], "count": 1},
                request=request,
            )

        return httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)

    transport = HttpTransport(router=EgressRouter(pool), client_factory=factory)
    provider = WorkBCProvider(transport)

    results = await provider.search("developer", "Vancouver, BC", max_results=1)
    detail = await provider.get_detail("49752584")

    assert len(results) == 1
    assert detail is not None
    assert created_for == [endpoint.url]
    assert [method for method, _, _ in requests] == ["POST", "GET", "GET"]
    search_payload = json.loads(requests[0][2])
    assert search_payload["Keyword"] == "developer"
    assert search_payload["SearchLocations"] == [{"City": "Vancouver", "Region": "", "Postal": ""}]
    assert pool.has_capability(endpoint.id, WORKBC_STATIC) is True
    await transport.close()


@pytest.mark.asyncio
async def test_workbc_transient_status_invalidates_only_workbc_capability() -> None:
    import httpx

    from jobili.egress.qualification import GENERIC_STATIC, WORKBC_STATIC
    from jobili.proxy import EgressRouter, ProxyEndpoint, ProxyPool, QualificationRecord
    from jobili.transport.http import HttpTransport

    endpoint = ProxyEndpoint(
        id="public-workbc-rate-limited",
        url="http://public.example:8080",
        source="public",
        observed_exit_ip="198.51.100.72",
        trust_class="untrusted_public",
        rps=100,
    )
    pool = ProxyPool((endpoint,))
    for capability in (WORKBC_STATIC, GENERIC_STATIC):
        pool._states[endpoint.id].qualifications[capability] = QualificationRecord(0, 10**12, 10)

    def factory(_proxy_url: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(429, content=b"busy", request=request)
            ),
            trust_env=False,
        )

    transport = HttpTransport(router=EgressRouter(pool), client_factory=factory)
    provider = WorkBCProvider(transport)
    with pytest.raises(RuntimeError, match="transient status 429"):
        await provider.get_detail("49752584")

    assert pool.has_capability(endpoint.id, WORKBC_STATIC) is False
    assert pool.has_capability(endpoint.id, GENERIC_STATIC) is True
    assert pool.exit_is_available(endpoint.observed_exit_ip) is True
    await transport.close()
