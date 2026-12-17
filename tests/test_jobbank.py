from __future__ import annotations

import asyncio
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from jobili.job_facts import EmploymentType, WorkArrangement
from jobili.providers.jobbank.detail import parse_detail_page
from jobili.providers.jobbank.mapping import payload_to_detail, search_card_to_result
from jobili.providers.jobbank.models import JobBankSearchCard, JobBankSearchParams
from jobili.providers.jobbank.municipalities import parse_municipalities
from jobili.providers.jobbank.parsing import extract_posting_id, normalize_salary_display, parse_date
from jobili.providers.jobbank.provider import JobBankProvider as _JobBankProvider
from jobili.providers.jobbank.search import parse_search_page
from jobili.providers.jobbank.urls import build_search_url

SEARCH_HTML = """
<html><body><main>
  <p>2 results</p>
  <article>
    <a class="resultJobItem" href="/jobsearch/jobposting/49615014?source=searchresults">
      <span class="new">New</span>
      <span class="job-source"><span class="wb-inv">Talent.com</span></span>
      <span class="noctitle">Software Developer</span>
    </a>
    <span class="business">Acme Inc.</span>
    <span class="location"><span class="wb-inv">Location</span>Toronto, ON</span>
    <span class="salary"><span class="wb-inv">Salary</span>$80,000 yearly</span>
    <span class="date">June 08, 2026</span>
    <span class="source"><span class="job-source"><span class="wb-inv">Talent.com</span></span><span class="wb-inv">Job number:</span>123</span>
    <p class="summary">Build and maintain web applications.</p>
  </article>
  <article>
    <a class="resultJobItem" href="https://www.jobbank.gc.ca/jobsearch/jobposting/49615015?source=searchresults">
      <span class="noctitle">Senior Developer</span>
    </a>
    <span class="business">Beta Corp</span>
    <span class="location">Vancouver (BC)</span>
    <span class="date">June 07, 2026</span>
  </article>
</main></body></html>
"""

DETAIL_HTML = """
<html><body><main>
  <h1><span property="title">Software Developer</span></h1>
  <div property="hiringOrganization"><span property="name">Acme Inc.</span></div>
  <span property="datePosted" class="date">Posted on June 08, 2026</span>
  <ul class="job-posting-brief">
    <li><span class="wb-inv">Location</span>
      <span property="addressLocality">Toronto</span>
      <span property="addressRegion">ON</span>
    </li>
    <li><span class="wb-inv">Salary</span>
      <span property="baseSalary">
        <span property="minValue" content="80000"></span>
        <span property="maxValue" content="87000"></span>
        <span property="unitText" content="YEAR"></span>
      </span>
    </li>
    <li><span class="wb-inv">Terms of employment</span><span property="employmentType">Permanent employment Full time</span></li>
    <li><span class="wb-inv">Work location</span>On site</li>
  </ul>
  <h4>Education</h4>
  <p>Bachelor's degree</p>
  <h4>Experience</h4>
  <p>3 years to less than 5 years</p>
  <h2>Responsibilities</h2>
  <h3>Tasks</h3>
  <ul>
    <li>Build applications</li>
    <li>Maintain services</li>
  </ul>
  <h2>Benefits</h2>
  <h3>Health benefits</h3>
  <ul>
    <li>Dental plan</li>
    <li>Health care plan</li>
  </ul>
  <h2>Advertised until</h2>
  <p>2026-07-09</p>
  <h2>Job market information</h2>
  <a href="/marketreport/jobs/22548/39070?source=6">
    <span>Software developer</span>
    <span>NOC 21232</span>
  </a>
</main></body></html>
"""

BROWSE_HTML = """
<html><body><main>
  <a href="/jobsearch/jobsearch?fmid=22327">1,932 jobs found in Burnaby</a>
  <a href="/jobsearch/jobsearch?fmid=39070">2876 Vancouver</a>
</main></body></html>
"""


class _BrowserAdapter:
    def __init__(self, inner: object) -> None:
        self.inner = inner

    async def navigate_response(self, url: str, **kwargs: object):
        from jobili.browser.protocol import BrowserResponse

        if hasattr(self.inner, "navigate_response"):
            return await self.inner.navigate_response(url, **kwargs)  # type: ignore[attr-defined]
        html = await self.inner.fetch_text(  # type: ignore[attr-defined]
            url,
            session_key=str(kwargs.get("session_key", "jobbank")),
        )
        return BrowserResponse(
            url=url, final_url=url, html=html, text=html, title="", verdict="pass",
            is_challenge=False, duration_ms=1.0, status=200,
        )

    async def fetch_text(self, url: str, **kwargs: object) -> str:
        return await self.inner.fetch_text(url, **kwargs)  # type: ignore[attr-defined]

    async def close(self) -> None: return None
    async def reset_session(self) -> None: return None


def JobBankProvider(
    browser: object,
    municipalities: object | None = None,
    background_tasks: object | None = None,
) -> _JobBankProvider:
    from jobili.egress.qualification import JOBBANK_BROWSER
    from jobili.proxy import EgressRouter, ProxyEndpoint, ProxyPool, QualificationRecord

    endpoint = ProxyEndpoint(
        id="jobbank-test-route",
        url="socks5h://127.0.0.1:19992",
        source="manual",
        observed_exit_ip="198.51.100.251",
        rps=100,
    )
    pool = ProxyPool((endpoint,))
    pool._states[endpoint.id].qualifications[JOBBANK_BROWSER] = QualificationRecord(
        0, 10**12, 1.0
    )
    return _JobBankProvider(
        _BrowserAdapter(browser),  # type: ignore[arg-type]
        municipalities,  # type: ignore[arg-type]
        background_tasks,  # type: ignore[arg-type]
        router=EgressRouter(pool),
    )


class TestExtractPostingId:
    def test_extracts_from_url(self):
        url = "https://www.jobbank.gc.ca/jobsearch/jobposting/49615014"
        assert extract_posting_id(url) == "49615014"

    def test_with_query_params(self):
        url = "https://www.jobbank.gc.ca/jobsearch/jobposting/49615014?source=searchresults"
        assert extract_posting_id(url) == "49615014"

    def test_returns_none_for_no_match(self):
        assert extract_posting_id("/some/other") is None


class TestParseSearchPage:
    def test_parses_cards(self):
        page = parse_search_page(SEARCH_HTML)
        assert page.total_results == 2
        assert len(page.cards) == 2
        assert page.cards[0].title == "Software Developer"
        assert page.cards[0].posting_id == "49615014"
        assert page.cards[0].employer == "Acme Inc."
        assert page.cards[0].location == "Toronto, ON"
        assert page.cards[0].salary == "$80,000 yearly"
        assert page.cards[0].snippet == "Build and maintain web applications."
        assert page.cards[0].is_new is True
        assert page.cards[0].source_attribution == "Talent.com"
        assert page.cards[0].is_posted_on_jobbank is False
        assert page.cards[1].location == "Vancouver, BC"

    def test_email_apply_public_detail_fields(self):
        from jobili.presentation import detail_to_output

        html = DETAIL_HTML.replace('</ul>', '<li><span class="wb-inv">vacancies</span>2</li></ul>', 1)
        html = html.replace('</main>', '<div id="applynow">By email <a href="mailto:jobs@example.org">jobs@example.org</a></div></main>')
        payload = parse_detail_page(html, "49615014")
        assert payload is not None
        detail = payload_to_detail(payload)
        assert detail is not None
        output = detail_to_output("fixture", detail).model_dump(mode="json")
        assert output["applyMode"] == "email"
        assert output["howToApply"] == "By email jobs@example.org"
        assert output["closingDate"] == "2026-07-09"
        assert output["vacancies"] == 2
        assert output["postingUrl"] == "https://www.jobbank.gc.ca/jobsearch/jobposting/49615014"

    def test_handles_empty_html(self):
        assert parse_search_page("").cards == []
        assert parse_search_page("<html></html>").cards == []


class TestParseDetailPage:
    def test_parses_structured_detail(self):
        data = parse_detail_page(DETAIL_HTML, "49615014")
        assert data is not None
        assert data.title == "Software Developer"
        assert data.employer == "Acme Inc."
        assert data.location == "Toronto, ON"
        assert data.salary == "$80000 to $87000 yearly"
        assert data.employment_types == [EmploymentType.FULL_TIME]
        assert data.employment_term == "Permanent"
        assert data.work_arrangement is WorkArrangement.ONSITE
        assert data.education == "Bachelor's degree"
        assert data.experience == "3 years to less than 5 years"
        assert data.posting_date == date(2026, 6, 8)
        assert data.responsibilities == ["Build applications", "Maintain services"]
        assert data.benefits == ["Dental plan", "Health care plan"]
        assert data.noc_code == "21232"
        assert data.noc_title == "Software developer"
        assert data.advertised_until == date(2026, 7, 9)
        assert data.description is None

        detail = payload_to_detail(data)
        assert detail is not None
        assert detail.employment_types == [EmploymentType.FULL_TIME]
        assert detail.employment_term == "Permanent"
        assert detail.work_arrangement is WorkArrangement.ONSITE
        assert detail.description == (
            "Responsibilities: Build applications; Maintain services. "
            "Experience: 3 years to less than 5 years. Education: Bachelor's degree. Work arrangement: On-site"
        )
        sections = {section.heading: section.content for section in detail.sections}
        assert sections["Description"] == detail.description
        assert sections["NOC"] == "Software developer — 21232"
        assert sections["Advertised until"] == "2026-07-09"

    def test_prefers_standard_jobposting_metadata_when_present(self) -> None:
        html = """
        <html><head>
          <script type="application/ld+json">
          {
            "@context": "https://schema.org",
            "@type": "JobPosting",
            "title": "Registered Nurse",
            "employmentType": ["FULL_TIME", "PART_TIME"],
            "jobLocationType": "TELECOMMUTE",
            "baseSalary": {
              "@type": "MonetaryAmount",
              "currency": "CAD",
              "value": {
                "@type": "QuantitativeValue",
                "minValue": 30,
                "maxValue": 40,
                "unitText": "HOUR"
              }
            }
          }
          </script>
        </head><body><main><h1>Registered Nurse</h1></main></body></html>
        """

        data = parse_detail_page(html, "12345678")

        assert data is not None
        assert data.employment_types == [EmploymentType.FULL_TIME, EmploymentType.PART_TIME]
        assert data.work_arrangement is WorkArrangement.REMOTE
        assert data.salary == "CAD 30–40 per hour"

    def test_standard_structured_facts_outrank_visible_fallback_fields(self) -> None:
        html = """
        <html><head>
          <script type="application/ld+json">
          {
            "@context": "https://schema.org",
            "@type": "JobPosting",
            "title": "Registered Nurse",
            "employmentType": "FULL_TIME",
            "jobLocationType": "TELECOMMUTE",
            "baseSalary": {
              "@type": "MonetaryAmount",
              "currency": "CAD",
              "value": {"@type": "QuantitativeValue", "value": 40, "unitText": "HOUR"}
            }
          }
          </script>
        </head><body><main>
          <h1>Registered Nurse</h1>
          <ul class="job-posting-brief">
            <li><span class="wb-inv">Terms of employment</span><span property="employmentType">PART_TIME</span></li>
            <li><span class="wb-inv">Work location</span>On site</li>
            <li><span class="wb-inv">Salary</span>$50 hourly</li>
          </ul>
        </main></body></html>
        """

        data = parse_detail_page(html, "12345678")

        assert data is not None
        assert data.employment_types == [EmploymentType.FULL_TIME]
        assert data.work_arrangement is WorkArrangement.REMOTE
        assert data.salary == "CAD 40 per hour"

    def test_search_work_arrangement_is_not_promoted_to_employment_type(self) -> None:
        result = search_card_to_result(
            JobBankSearchCard(
                posting_id="49615014",
                title="Software Developer",
                detail_url="https://www.jobbank.gc.ca/jobsearch/jobposting/49615014",
                work_arrangement="Remote",
            )
        )

        assert result.employment_types == []
        assert result.work_arrangement is WorkArrangement.REMOTE

    def test_external_partner_apply_url_is_used(self):
        html = """
        <html><body><main>
          <h1><span property="title">Plumber</span></h1>
          <div property="hiringOrganization"><span property="name">Acme Trades</span></div>
          <div id="applynow"><a href="https://ca.indeed.com/viewjob?jk=abc123">View full posting</a></div>
        </main></body></html>
        """
        data = parse_detail_page(html, "49731752")
        assert data is not None
        assert data.how_to_apply == "https://ca.indeed.com/viewjob?jk=abc123"

    def test_jobbank_internal_apply_links_are_not_public_apply_urls(self):
        html = """
        <html><body><main>
          <h1><span property="title">Developer</span></h1>
          <p>Posted on June 08, 2026 by <strong>Fallback Employer</strong></p>
          <div id="applyresumesharing-block">
            <a href="https://www.guichetemplois.gc.ca/rechercheemplois/offredemploi/49615014">French mirror</a>
            <a href="/reg/instructions">Sign in</a>
          </div>
          <div id="applynow"><button>Show how to apply</button></div>
        </main></body></html>
        """
        data = parse_detail_page(html, "49615014")
        assert data is not None
        assert data.employer == "Fallback Employer"
        assert data.how_to_apply is None

    def test_handles_expired(self):
        data = parse_detail_page("<html>Job posting no longer advertised</html>", "1")
        assert data is not None
        assert data.expired is True

    def test_handles_empty(self):
        assert parse_detail_page("", "1") is None
        assert parse_detail_page("invalid", "1") is None


class TestParseMunicipalities:
    def test_parses_fmid_links(self):
        records = parse_municipalities(BROWSE_HTML, "BC")
        assert len(records) == 2
        assert records[0].municipality_id == 22327
        assert records[0].name == "Burnaby"
        assert records[0].job_count == 1932
        assert records[1].municipality_id == 39070
        assert records[1].normalized_name == "vancouver"


class TestBuildSearchUrl:
    def test_uses_province_filter(self):
        url = build_search_url(JobBankSearchParams(keywords="developer", province_code="BC"))
        assert "searchstring=developer" in url
        assert "fprov=BC" in url
        assert "sort=D" in url

    def test_uses_municipality_radius(self):
        url = build_search_url(JobBankSearchParams(keywords="developer", municipality_id=39070, radius_km=25))
        assert "mid=39070" in url
        assert "d=25" in url
        assert "fprov" not in url


class TestParseDate:
    def test_parses_days_ago(self):
        d = parse_date("Posted 3 days ago")
        assert d == date.today() - timedelta(days=3)

    def test_parses_full_date(self):
        d = parse_date("June 08, 2026")
        assert d == date(2026, 6, 8)

    def test_parses_posted_on_date(self):
        d = parse_date("Posted on June 08, 2026")
        assert d == date(2026, 6, 8)

    def test_parses_relative_labels(self):
        assert parse_date("Today") == date.today()
        assert parse_date("Just posted") == date.today()
        assert parse_date("Yesterday") == date.today() - timedelta(days=1)

    def test_returns_none_for_garbage(self):
        assert parse_date("not a date") is None


class TestSalaryDisplay:
    def test_preserves_isolated_provider_salary_text_without_semantic_reparsing(self):
        assert normalize_salary_display("Salary $50,000 annually / 35 hours per week") == (
            "Salary $50,000 annually / 35 hours per week"
        )
        assert normalize_salary_display("$30.40HOUR / 35 hours per week") == "$30.40HOUR / 35 hours per week"


class FakeMunicipalityRepository:
    def __init__(self, *, stale: bool = False, municipality_id: int = 39070) -> None:
        self.stale = stale
        self.municipality_id = municipality_id
        self.refresh_count = 0
        self.lookup_count = 0
        self.count_value = 1

    async def count(self) -> int:
        return self.count_value

    async def is_province_stale(self, province_code: str, ttl_seconds: int) -> bool:
        assert province_code == "BC"
        assert ttl_seconds == 21600
        return self.stale

    async def replace_province(self, province_code: str, municipalities: list[dict[str, object]]) -> int:
        self.refresh_count += 1
        self.stale = False
        assert province_code == "BC"
        assert {row["municipality_id"] for row in municipalities} == {22327, 39070}
        return len(municipalities)

    async def upsert_many(self, municipalities: list[dict[str, object]]) -> None:
        self.count_value = len(municipalities)

    async def get_by_name(self, name: str, province_code: str | None = None) -> SimpleNamespace | None:
        self.lookup_count += 1
        if name == "Vancouver" and province_code == "BC":
            return SimpleNamespace(municipality_id=self.municipality_id)
        return None


class FakeBrowser:
    def __init__(self) -> None:
        self.urls: list[str] = []

    async def fetch_text(self, url: str, *, session_key: str, provider_id: str | None = None) -> str:
        self.urls.append(url)
        assert session_key == "jobbank_municipality_discovery"
        return BROWSE_HTML


class RecordingBackgroundTasks:
    def __init__(self) -> None:
        self.tasks: list[asyncio.Task[None]] = []

    def create_task(self, coro, *, name: str) -> asyncio.Task[None]:
        task = asyncio.create_task(coro, name=name)
        self.tasks.append(task)
        return task


class TestJobBankMunicipalityRefresh:
    @pytest.mark.asyncio
    async def test_city_resolution_uses_cached_city_without_blocking_stale_refresh(self):
        repo = FakeMunicipalityRepository(stale=True)
        browser = FakeBrowser()
        provider = JobBankProvider(browser, repo)

        params = await provider._resolve_search_params("developer", "Vancouver, BC", 1)

        assert params.municipality_id == 39070
        assert params.radius_km == 25
        assert params.province_code is None
        assert repo.refresh_count == 0
        assert browser.urls == []

    @pytest.mark.asyncio
    async def test_city_resolution_skips_fresh_province_refresh(self):
        repo = FakeMunicipalityRepository(stale=False)
        browser = FakeBrowser()
        provider = JobBankProvider(browser, repo)

        params = await provider._resolve_search_params("developer", "Vancouver, BC", 1)

        assert params.municipality_id == 39070
        assert repo.refresh_count == 0
        assert browser.urls == []

    @pytest.mark.asyncio
    async def test_unknown_city_falls_back_to_province(self):
        repo = FakeMunicipalityRepository(stale=False)
        browser = FakeBrowser()
        provider = JobBankProvider(browser, repo)

        params = await provider._resolve_search_params("developer", "Unknown City, BC", 1)

        assert params.municipality_id is None
        assert params.province_code == "BC"

    @pytest.mark.asyncio
    async def test_unknown_city_stale_refresh_is_scheduled_once_in_background(self):
        repo = FakeMunicipalityRepository(stale=True)
        browser = FakeBrowser()
        scheduler = RecordingBackgroundTasks()
        provider = JobBankProvider(browser, repo, background_tasks=scheduler)

        first = await provider._resolve_search_params("developer", "Unknown City, BC", 1)
        second = await provider._resolve_search_params("developer", "Unknown City, BC", 1)

        assert first.province_code == "BC"
        assert second.province_code == "BC"
        assert len(scheduler.tasks) == 1
        await asyncio.gather(*scheduler.tasks)
        assert repo.refresh_count == 1


@pytest.mark.asyncio
async def test_jobbank_search_detail_and_support_refresh_require_concrete_route() -> None:
    from jobili.browser.protocol import BrowserResponse
    from jobili.egress.qualification import JOBBANK_BROWSER
    from jobili.proxy import EgressRouter, ProxyEndpoint, ProxyPool, QualificationRecord

    endpoint = ProxyEndpoint(
        id="public-jobbank-qualified",
        url="http://public.example:8080",
        source="public",
        observed_exit_ip="198.51.100.61",
        trust_class="untrusted_public",
        rps=100,
    )
    pool = ProxyPool((endpoint,))
    pool._states[endpoint.id].qualifications[JOBBANK_BROWSER] = QualificationRecord(0, 10**12, 5)
    routes: list[str] = []

    class RoutedBrowser:
        async def navigate_response(self, url: str, **kwargs: object) -> BrowserResponse:
            route = kwargs.get("route")
            assert route is not None
            routes.append(route.id)  # type: ignore[union-attr]
            if "jobposting" in url:
                html = DETAIL_HTML
            elif "/browsejobs/province/" in url:
                html = BROWSE_HTML
            else:
                html = SEARCH_HTML
            return BrowserResponse(
                url=url,
                final_url=url,
                html=html,
                text=html,
                title="",
                verdict="pass",
                is_challenge=False,
                duration_ms=8.0,
                status=200,
            )

        async def close(self) -> None: ...
        async def reset_session(self) -> None: ...
        async def fetch_text(self, url: str, **kwargs: object) -> str: return url

    provider = _JobBankProvider(
        RoutedBrowser(),  # type: ignore[arg-type]
        FakeMunicipalityRepository(),  # type: ignore[arg-type]
        router=EgressRouter(pool),
    )
    assert len(await provider.search("developer", None, 1)) == 1
    assert await provider.get_detail("49615014") is not None
    assert await provider._refresh_province_municipalities("BC") == 2
    assert routes == [endpoint.id, endpoint.id, endpoint.id]


@pytest.mark.asyncio
async def test_jobbank_challenge_invalidates_only_jobbank_capability() -> None:
    import stamina

    from jobili.browser.protocol import BrowserResponse
    from jobili.egress.qualification import ELUTA_FULL_DETAIL, GENERIC_STATIC, JOBBANK_BROWSER
    from jobili.providers.response import ProviderOperationError, ProviderResponseKind
    from jobili.proxy import EgressRouter, ProxyEndpoint, ProxyPool, QualificationRecord

    endpoint = ProxyEndpoint(
        id="public-jobbank-challenged",
        url="http://public.example:8080",
        source="public",
        observed_exit_ip="198.51.100.62",
        trust_class="untrusted_public",
        rps=100,
    )
    pool = ProxyPool((endpoint,))
    for capability in (JOBBANK_BROWSER, ELUTA_FULL_DETAIL, GENERIC_STATIC):
        pool._states[endpoint.id].qualifications[capability] = QualificationRecord(0, 10**12, 5)

    class ChallengeBrowser:
        async def navigate_response(self, url: str, **kwargs: object) -> BrowserResponse:
            assert kwargs.get("route") is endpoint
            return BrowserResponse(
                url=url,
                final_url=url,
                html="challenge",
                text="challenge",
                title="",
                verdict="challenge",
                is_challenge=True,
                duration_ms=7.0,
                status=403,
            )

        async def close(self) -> None: ...
        async def reset_session(self) -> None: ...
        async def fetch_text(self, url: str, **kwargs: object) -> str: return url

    provider = _JobBankProvider(ChallengeBrowser(), router=EgressRouter(pool))  # type: ignore[arg-type]
    stamina.set_testing(True, attempts=2, cap=True)
    try:
        with pytest.raises(ProviderOperationError) as exc_info:
            await provider.get_detail("49615014")
    finally:
        stamina.set_testing(False)

    assert exc_info.value.kind is ProviderResponseKind.CHALLENGE
    assert pool.has_capability(endpoint.id, JOBBANK_BROWSER) is False
    assert pool.has_capability(endpoint.id, ELUTA_FULL_DETAIL) is True
    assert pool.has_capability(endpoint.id, GENERIC_STATIC) is True
    assert pool.exit_is_available(endpoint.observed_exit_ip) is True
    assert pool._states[endpoint.id].reputation_failures == 0
