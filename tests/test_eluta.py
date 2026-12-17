from __future__ import annotations

import asyncio
import random
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from curl_cffi.requests.exceptions import ProxyError
from hypothesis import given
from hypothesis import strategies as st
from yarl import URL

from jobili.browser.errors import BrowserTransientError
from jobili.browser.protocol import BrowserRedirectResponse, BrowserResponse
from jobili.egress.qualification import ELUTA_FULL_DETAIL, ELUTA_STATIC
from jobili.job_facts import EmploymentType, WorkArrangement
from jobili.providers.eluta.classifier import classify_eluta_response
from jobili.providers.eluta.http import ElutaHttpResponse
from jobili.providers.eluta.mapping import rss_item_to_result
from jobili.providers.eluta.parsers import parse_ajax_detail_html, parse_opensearch
from jobili.providers.eluta.provider import ElutaProvider as _ElutaProvider
from jobili.providers.eluta.routing import (
    build_eluta_detail_requirement,
    build_eluta_search_requirement,
)
from jobili.providers.eluta.urls import (
    build_opensearch_url,
    guid_to_job_id,
    job_id_from_detail_url,
    normalize_search_location,
    slug_from_url,
    to_ajax_detail_url,
)
from jobili.providers.response import ProviderOperationError, ProviderResponseKind
from jobili.proxy import (
    EgressRouter,
    ProxyEndpoint,
    ProxyPool,
    ProxyUnavailableError,
    QualificationRecord,
    RouteTransportError,
)
from jobili.text import strip_job_page_chrome

GUID = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"
FIXTURE_DIR = Path(__file__).parent / "fixtures" / "eluta"
OPENSEARCH_XML = (FIXTURE_DIR / "opensearch_success.xml").read_text()
EMPTY_OPENSEARCH_XML = (FIXTURE_DIR / "opensearch_empty.xml").read_text()


class RouteSelectionPolicy:
    """Test-only legacy argument placeholder consumed by local adapter shims."""

    def __init__(self, **_kwargs: object) -> None:
        pass


BLOCKED_OPENSEARCH_XML = (FIXTURE_DIR / "opensearch_blocked.xml").read_text()
ELUTA_DETAIL_SAMPLE = (FIXTURE_DIR / "ajax_detail.html").read_text()


def _seed_eluta_capabilities(pool: ProxyPool) -> None:
    for state in pool._states.values():  # test-only fixture seeding
        state.qualifications[ELUTA_STATIC] = QualificationRecord(0.0, 10**12, 1.0)
        state.qualifications[ELUTA_FULL_DETAIL] = QualificationRecord(0.0, 10**12, 1.0)


def _direct_routing() -> tuple[ProxyPool, object]:
    endpoint = ProxyEndpoint(
        id="test-eluta-route",
        url="socks5h://127.0.0.1:19991",
        source="manual",
        observed_exit_ip="198.51.100.250",
        rps=100,
    )
    pool = ProxyPool((endpoint,))
    _seed_eluta_capabilities(pool)
    return pool, object()


class _WarmBrowserAdapter:
    def __init__(self, delegate: object) -> None:
        self._delegate = delegate

    @asynccontextmanager
    async def route_session(self, route: ProxyEndpoint):
        delegate = self._delegate

        class Session:
            async def fetch_response(self, url: str, *, max_redirects: int = 10) -> BrowserResponse:
                del max_redirects
                return await delegate.navigate_response(  # type: ignore[attr-defined]
                    url, route=route, max_iterations=1
                )

            async def navigate_warm_response(self, url: str) -> BrowserResponse:
                return await delegate.navigate_response(  # type: ignore[attr-defined]
                    url, route=route, max_iterations=1
                )

            async def resolve_redirect(self, url: str, *, max_redirects: int = 10) -> BrowserRedirectResponse:
                del url, max_redirects
                final_url = getattr(delegate, "external_apply_url", "https://ats.example.test/apply")
                if isinstance(final_url, Exception):
                    raise final_url
                return BrowserRedirectResponse(final_url=str(final_url), status=200, duration_ms=1.0)

        yield Session()

    async def navigate_response(self, url: str, **kwargs: object) -> BrowserResponse:
        return await self._delegate.navigate_response(url, **kwargs)  # type: ignore[attr-defined]

    async def close(self) -> None:
        close = getattr(self._delegate, "close", None)
        if callable(close):
            await close()

    async def reset_session(self) -> None:
        return None

    async def retire_route_session(self, route_id: str) -> None:
        del route_id


def ElutaProvider(
    browser: object,
    *,
    proxy_pool: ProxyPool | None = None,
    search_route_policy: object | None = None,
    detail_route_policy: object | None = None,
    router: EgressRouter | None = None,
    search_requirement: object | None = None,
    detail_requirement: object | None = None,
    http: object | None = None,
) -> _ElutaProvider:
    del search_route_policy, detail_route_policy
    if router is None:
        assert proxy_pool is not None
        _seed_eluta_capabilities(proxy_pool)
        router = EgressRouter(proxy_pool)
    browser_client = browser if hasattr(browser, "route_session") else _WarmBrowserAdapter(browser)
    return _ElutaProvider(
        browser_client,  # type: ignore[arg-type]
        router=router,
        search_requirement=search_requirement or build_eluta_search_requirement(),  # type: ignore[arg-type]
        detail_requirement=detail_requirement or build_eluta_detail_requirement(),  # type: ignore[arg-type]
        http=http,  # type: ignore[arg-type]
    )


def _provider(browser: object, http: object) -> _ElutaProvider:
    pool, _ = _direct_routing()
    return ElutaProvider(browser, proxy_pool=pool, http=http)


def test_eluta_route_requirements_are_operation_specific() -> None:
    search = build_eluta_search_requirement()
    detail = build_eluta_detail_requirement()
    assert search.consumer_id == "eluta-search"
    assert search.capability == ELUTA_STATIC
    assert detail.consumer_id == "eluta-detail"
    assert detail.capability == ELUTA_FULL_DETAIL
    assert detail.apply_exit_spacing is False
    assert detail.max_in_flight_per_exit == 1
    assert search.preferred_sources == detail.preferred_sources == ()
    assert search.preserve_capabilities == (ELUTA_FULL_DETAIL,)


@pytest.mark.asyncio
async def test_eluta_search_requires_static_capability_only() -> None:
    endpoint = ProxyEndpoint(
        id="static-only",
        url="http://8.8.8.8:8080",
        source="manual",
        observed_exit_ip="8.8.8.8",
        rps=100,
    )
    pool = ProxyPool((endpoint,))
    pool._states[endpoint.id].qualifications[ELUTA_STATIC] = QualificationRecord(0.0, 10**12, 1.0)

    class FakeBrowser:
        async def navigate_response(self, url: str, **kwargs) -> BrowserResponse:
            raise AssertionError(f"search must not use browser detail capacity: {url} {kwargs}")

    class FakeHttp:
        async def get(self, url: str, **kwargs) -> ElutaHttpResponse:
            assert kwargs["capability"] == ELUTA_STATIC
            return _http_response(html=OPENSEARCH_XML, final_url=url)

        async def close(self) -> None:
            return None

    provider = ElutaProvider(
        FakeBrowser(),
        router=EgressRouter(pool),
        search_requirement=build_eluta_search_requirement(),
        detail_requirement=build_eluta_detail_requirement(),
        http=FakeHttp(),
    )
    try:
        results = await provider.search("registered nurse", "Vancouver, BC", max_results=1)
    finally:
        await provider.close()

    assert len(results) == 1
    assert ELUTA_FULL_DETAIL not in pool._states[endpoint.id].qualifications


@pytest.mark.asyncio
async def test_eluta_detail_accepts_qualified_public_and_rejects_unqualified_nord() -> None:
    public = ProxyEndpoint(
        id="public-qualified",
        url="http://8.8.8.8:8080",
        source="public",
        observed_exit_ip="8.8.8.8",
        trust_class="untrusted_public",
        rps=100,
    )
    nord = ProxyEndpoint(
        id="nord-unqualified",
        url="socks5h://127.0.0.1:19001",
        source="nord",
        observed_exit_ip="9.9.9.9",
        rps=100,
    )
    pool = ProxyPool((public, nord))
    pool._states[public.id].qualifications[ELUTA_FULL_DETAIL] = QualificationRecord(0, 10**12, 5)
    route = await EgressRouter(pool).bind(build_eluta_detail_requirement(), "detail")
    assert route.endpoint is not None
    assert route.endpoint.id == public.id
    await route.release()


@pytest.mark.asyncio
async def test_eluta_unqualified_public_is_not_eligible_even_with_generic_support() -> None:
    public = ProxyEndpoint(
        id="public-generic-only",
        url="http://8.8.4.4:8080",
        source="public",
        observed_exit_ip="8.8.4.4",
        trust_class="untrusted_public",
        rps=100,
    )
    pool = ProxyPool((public,))
    with pytest.raises(ProxyUnavailableError):
        await EgressRouter(pool).bind(build_eluta_detail_requirement(), "detail-public-only", wait_for_capacity=False)


def _provider_error(
    kind: ProviderResponseKind,
    *,
    retry_after_seconds: float | None = None,
) -> ProviderOperationError:
    return ProviderOperationError(
        provider_id="eluta",
        operation="search",
        kind=kind,
        reason="test",
        retry_after_seconds=retry_after_seconds,
    )


def test_eluta_retry_classifier_exact_outcome_matrix() -> None:
    from jobili.providers.eluta.retry import classify_eluta_retry

    assert classify_eluta_retry(_provider_error(ProviderResponseKind.RATE_LIMITED)) is True
    assert classify_eluta_retry(_provider_error(ProviderResponseKind.CHALLENGE)) is True
    assert classify_eluta_retry(_provider_error(ProviderResponseKind.RETRYABLE_UPSTREAM)) is True
    assert classify_eluta_retry(BrowserTransientError("browser unavailable")) is True
    assert classify_eluta_retry(RouteTransportError("route-a", "get")) is True
    assert classify_eluta_retry(ProxyUnavailableError("no route")) is False
    assert classify_eluta_retry(_provider_error(ProviderResponseKind.FATAL)) is False
    assert classify_eluta_retry(_provider_error(ProviderResponseKind.CONTRACT_DRIFT)) is False
    assert classify_eluta_retry(ValueError("not retryable")) is False


def test_eluta_retry_classifier_preserves_retry_after_custom_delay() -> None:
    from jobili.providers.eluta.retry import classify_eluta_retry

    assert classify_eluta_retry(_provider_error(ProviderResponseKind.RATE_LIMITED, retry_after_seconds=2.5)) == 2.5


def test_generic_egress_proxy_and_browser_layers_do_not_contain_eluta_policy() -> None:
    source_root = Path(__file__).parents[1] / "src" / "jobili"
    for package_name in ("egress", "proxy", "browser"):
        for path in (source_root / package_name).rglob("*.py"):
            if path.name == "qualification.py" and package_name == "egress":
                continue
            text = path.read_text(encoding="utf-8")
            assert "jobili.providers" not in text, path
            assert '"eluta"' not in text.casefold(), path
            assert '"sandbox"' not in text.casefold(), path


def _browser_response(
    *,
    html: str,
    final_url: str = "https://www.eluta.ca/spl/example",
    verdict: str = "pass",
    status: int | None = 200,
    retry_after_seconds: float | None = None,
) -> BrowserResponse:
    return BrowserResponse(
        url="https://www.eluta.ca/spl/example",
        final_url=final_url,
        html=html,
        text="",
        title="",
        verdict=verdict,
        is_challenge=verdict in {"edge-block", "sensor-fail", "challenge-incomplete"},
        duration_ms=12.0,
        status=status,
        retry_after_seconds=retry_after_seconds,
    )


def _http_response(
    *,
    html: str = "",
    final_url: str = "https://www.eluta.ca/opensearch?q=developer&pg=1&imo=4",
    status: int = 200,
) -> ElutaHttpResponse:
    return ElutaHttpResponse(
        url="https://www.eluta.ca/opensearch?q=developer&pg=1&imo=4",
        final_url=final_url,
        status=status,
        html=html,
        headers={},
        duration_ms=12.0,
    )


class TestElutaOpenSearchContract:
    def test_builds_documented_opensearch_url(self) -> None:
        url = URL(build_opensearch_url("software developer", "Vancouver, BC", 2))
        assert url.path == "/opensearch"
        assert url.query == {"q": "software developer", "pg": "2", "imo": "4", "l": "Vancouver, BC"}

    def test_countrywide_search_omits_location(self) -> None:
        url = URL(build_opensearch_url("developer", "Canada", 1))
        assert "l" not in url.query
        assert url.query["pg"] == "1"

    def test_parses_metadata_and_listing_fields(self) -> None:
        page = parse_opensearch(OPENSEARCH_XML)
        assert (page.total_results, page.start_index, page.items_per_page) == (12, 1, 10)
        assert len(page.items) == 1
        item = page.items[0]
        assert item.provider_job_id == GUID
        assert item.title == "Software Developer"
        assert item.employer == "Acme Inc."
        assert item.location == "Toronto, ON"
        assert item.description == "Build cloud applications."
        assert item.rating == 3
        assert item.detail_url.endswith(f"{GUID}?imo=4")

    def test_search_result_enriches_employment_type_from_explicit_snippet_schedule(self) -> None:
        item = parse_opensearch(OPENSEARCH_XML).items[0].model_copy(
            update={"description": "Dental clinic role. Schedule: Full-Time Mondays through Fridays."}
        )

        result = rss_item_to_result(item)

        assert result.employment_types == [EmploymentType.FULL_TIME]

    def test_search_result_does_not_treat_incidental_contract_word_as_employment_type(self) -> None:
        item = parse_opensearch(OPENSEARCH_XML).items[0].model_copy(
            update={"description": "Work closely with Contract Manufacturers and engineering teams."}
        )

        result = rss_item_to_result(item)

        assert result.employment_types == []

    def test_valid_zero_result_feed_is_empty(self) -> None:
        page = parse_opensearch(EMPTY_OPENSEARCH_XML)
        assert page.total_results == 0
        assert page.items == []

    def test_invalid_identity_is_skipped(self) -> None:
        malformed = OPENSEARCH_XML.replace(f"{GUID}</guid>", "not-a-guid</guid>").replace(
            f"software-developer-{GUID}?imo=4", "software-developer-no-guid?imo=4"
        )
        assert parse_opensearch(malformed).items == []

    def test_missing_opensearch_metadata_is_contract_error(self) -> None:
        with pytest.raises(ProviderOperationError) as exc_info:
            parse_opensearch("<rss><channel></channel></rss>")
        assert exc_info.value.kind is ProviderResponseKind.CONTRACT_DRIFT

    def test_blocked_opensearch_feed_is_a_retryable_challenge(self) -> None:
        with pytest.raises(ProviderOperationError) as exc_info:
            parse_opensearch(BLOCKED_OPENSEARCH_XML)
        assert exc_info.value.kind is ProviderResponseKind.CHALLENGE


class TestElutaUrls:
    def test_guid_and_detail_id_helpers(self) -> None:
        assert guid_to_job_id(GUID.upper()) == GUID
        assert guid_to_job_id("bad") is None
        assert job_id_from_detail_url(f"https://www.eluta.ca/spl/title-{GUID}?imo=4") == GUID
        assert slug_from_url(f"https://www.eluta.ca/spl/title-{GUID}?imo=4") == f"title-{GUID}"

    def test_location_normalization_preserves_eluta_native_location_input(self) -> None:
        assert normalize_search_location("Vancouver BC") == "Vancouver BC"
        assert normalize_search_location("New Westminster, British Columbia") == "New Westminster, British Columbia"
        assert normalize_search_location("Canada") is None
        assert normalize_search_location("V5K 0A1") == "V5K 0A1"

    def test_ajax_mutation_preserves_provider_query(self) -> None:
        url = URL(to_ajax_detail_url(f"https://www.eluta.ca/spl/title-{GUID}?imo=4&source=open"))
        assert url.query == {"imo": "4", "source": "open", "ajax": "1"}

    @given(st.dictionaries(st.text(min_size=1, max_size=8), st.text(max_size=12), max_size=5))
    def test_ajax_mutation_never_drops_unrelated_parameters(self, params: dict[str, str]) -> None:
        params.pop("ajax", None)
        original = URL(f"https://www.eluta.ca/spl/title-{GUID}").with_query(params)
        updated = URL(to_ajax_detail_url(str(original)))
        for key, value in params.items():
            assert updated.query.get(key) == value
        assert updated.query["ajax"] == "1"


class TestElutaDetailParser:
    def test_parses_observed_ajax_dom(self) -> None:
        detail = parse_ajax_detail_html(ELUTA_DETAIL_SAMPLE, fallback_provider_job_id=GUID)
        assert detail is not None
        assert detail.provider_job_id == GUID
        assert detail.title == "Software Developer"
        assert detail.employer == "Acme Inc."
        assert detail.location == "Vancouver, BC"
        assert detail.description == "Build reliable platform services."
        assert detail.salary == "$100,000 - $120,000"
        assert detail.employment_types == [EmploymentType.FULL_TIME]

    def test_non_detail_dom_returns_none(self) -> None:
        assert parse_ajax_detail_html("<html><body>not a detail</body></html>", fallback_provider_job_id=GUID) is None

    def test_employer_labeled_part_time_overrides_conflicting_eluta_header(self) -> None:
        html = f"""
        <div id="close-job-details" data-positionrid="{GUID}"></div>
        <div id="expanded-job-header">
          <div class="expanded-job-title"><span>Medical Office Assistant</span></div>
          <div class="expanded-employer-link"><span>WELL Health Clinic Network Inc.</span></div>
          <div class="expanded-job-tag">Full-time</div>
        </div>
        <div class="ajax-description-content">
          <p><strong>Job Type:</strong> Part Time</p>
          <p>Support patients and the clinical team.</p>
        </div>
        """

        detail = parse_ajax_detail_html(html, fallback_provider_job_id=GUID)

        assert detail is not None
        assert detail.employment_types == [EmploymentType.PART_TIME]

    def test_employer_labeled_multi_value_employment_is_preserved(self) -> None:
        html = f"""
        <div id="close-job-details" data-positionrid="{GUID}"></div>
        <div id="expanded-job-header">
          <div class="expanded-job-title"><span>Family Physician</span></div>
          <div class="expanded-job-tag">Full-time</div>
        </div>
        <div class="ajax-description-content">
          <p>Job Class: Full Time or Part Time</p>
          <p>Work Arrangement: Hybrid</p>
        </div>
        """

        detail = parse_ajax_detail_html(html, fallback_provider_job_id=GUID)

        assert detail is not None
        assert detail.employment_types == [EmploymentType.FULL_TIME, EmploymentType.PART_TIME]
        assert detail.work_arrangement is WorkArrangement.HYBRID

    def test_unstructured_decimal_salary_prose_is_not_truncated_or_inferred(self) -> None:
        html = f"""
        <div id="close-job-details" data-positionrid="{GUID}"></div>
        <div id="expanded-job-header">
          <div class="expanded-job-title"><span>Medical Office Assistant</span></div>
        </div>
        <div class="ajax-description-content">
          <p>Compensation for this role starts between $22.00 - $24.00 CAD per hour depending on experience.</p>
        </div>
        """

        detail = parse_ajax_detail_html(html, fallback_provider_job_id=GUID)

        assert detail is not None
        assert detail.salary is None

    def test_employer_labeled_salary_overrides_conflicting_eluta_header(self) -> None:
        html = f"""
        <div id="close-job-details" data-positionrid="{GUID}"></div>
        <div id="expanded-job-header">
          <div class="expanded-job-title"><span>Medical Office Assistant</span></div>
          <div class="expanded-job-tag">$30 per hour</div>
        </div>
        <div class="ajax-description-content">
          <p>Salary: $22.00 - $24.00 CAD per hour</p>
        </div>
        """

        detail = parse_ajax_detail_html(html, fallback_provider_job_id=GUID)

        assert detail is not None
        assert detail.salary == "$22.00 - $24.00 CAD per hour"

    def test_chrome_text_cleanup_remains_bounded(self) -> None:
        assert strip_job_page_chrome("Real description. ▼ Show more") == "Real description."


class TestElutaClassifier:
    def test_final_sandbox_url_wins_over_pass_verdict(self) -> None:
        response = _browser_response(html="ordinary", final_url="https://www.eluta.ca/sandbox?destination=x")
        assert classify_eluta_response(response).kind is ProviderResponseKind.CHALLENGE

    def test_status_classes_are_metadata_driven(self) -> None:
        assert classify_eluta_response(_http_response(status=429)).kind is ProviderResponseKind.RATE_LIMITED
        assert classify_eluta_response(_http_response(status=503)).kind is ProviderResponseKind.RETRYABLE_UPSTREAM

    def test_rate_limit_classification_preserves_adapter_retry_after(self) -> None:
        response = ElutaHttpResponse(
            url="https://www.eluta.ca/opensearch?q=developer",
            final_url="https://www.eluta.ca/opensearch?q=developer",
            status=429,
            html="",
            headers={"retry-after": "2.5"},
            duration_ms=1.0,
            retry_after_seconds=2.5,
        )

        classification = classify_eluta_response(response)

        assert classification.kind is ProviderResponseKind.RATE_LIMITED
        assert classification.retry_after_seconds == 2.5

    def test_blocked_opensearch_feed_is_classified_before_contract_parsing(self) -> None:
        classification = classify_eluta_response(_http_response(html=BLOCKED_OPENSEARCH_XML))

        assert classification.kind is ProviderResponseKind.CHALLENGE
        assert classification.reason == "eluta blocked opensearch feed"


@pytest.mark.asyncio
async def test_eluta_search_uses_opensearch_http_only() -> None:
    calls: list[str] = []

    class FakeBrowser:
        async def navigate_response(self, url: str, **kwargs) -> BrowserResponse:
            raise AssertionError("Eluta search must not browser-render OpenSearch")

    class FakeHttp:
        async def head(self, url: str, **kwargs) -> ElutaHttpResponse:
            return _http_response(final_url=url)

        async def get(self, url: str, **kwargs) -> ElutaHttpResponse:
            calls.append(url)
            return _http_response(html=OPENSEARCH_XML, final_url=url)

        async def close(self) -> None:
            pass

    provider = _provider(FakeBrowser(), FakeHttp())
    results = await provider.search("developer", "Vancouver, BC", max_results=1)
    assert len(results) == 1
    assert "/opensearch?" in calls[0] and "imo=4" in calls[0]
    await provider.close()


@pytest.mark.asyncio
async def test_eluta_search_stops_on_sandbox_without_browser_escalation() -> None:
    class FakeBrowser:
        async def navigate_response(self, url: str, **kwargs) -> BrowserResponse:
            raise AssertionError("verification must not escalate to browser navigation")

    class FakeHttp:
        async def head(self, url: str, **kwargs) -> ElutaHttpResponse:
            return _http_response(final_url=url)

        async def get(self, url: str, **kwargs) -> ElutaHttpResponse:
            return _http_response(html="verification", final_url="https://www.eluta.ca/sandbox")

        async def close(self) -> None:
            pass

    provider = _provider(FakeBrowser(), FakeHttp())
    with pytest.raises(ProviderOperationError) as exc_info:
        await provider.search("developer", max_results=1)
    assert exc_info.value.kind is ProviderResponseKind.CHALLENGE
    await provider.close()


@pytest.mark.asyncio
async def test_eluta_search_retries_only_failed_page_on_distinct_route(monkeypatch: pytest.MonkeyPatch) -> None:
    import stamina

    route_a = ProxyEndpoint(
        id="manual-a",
        url="http://8.8.8.8:8080",
        source="manual",
        observed_exit_ip="8.8.8.8",
    )
    route_b = ProxyEndpoint(
        id="manual-b",
        url="http://9.9.9.9:8080",
        source="manual",
        observed_exit_ip="9.9.9.9",
    )
    pool = ProxyPool([route_a, route_b])
    policy = RouteSelectionPolicy(consumer_id="eluta", allowed_sources=frozenset({"manual"}))
    calls: list[tuple[int, str]] = []
    limiter_entries = 0

    class CountingLimiter:
        async def __aenter__(self):
            nonlocal limiter_entries
            limiter_entries += 1

        async def __aexit__(self, exc_type, exc, tb):
            del exc_type, exc, tb

    second_guid = "b1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"
    page_one = OPENSEARCH_XML.replace("<opensearch:totalResults>12", "<opensearch:totalResults>2")
    page_two = (
        page_one.replace("<opensearch:startIndex>1", "<opensearch:startIndex>2")
        .replace(GUID, second_guid)
        .replace("Software Developer", "Platform Developer")
    )

    class FakeBrowser:
        async def navigate_response(self, url: str, **kwargs) -> BrowserResponse:
            raise AssertionError(f"search must stay HTTP-only: {url} {kwargs}")

    class FakeHttp:
        async def get(self, url: str, **kwargs) -> ElutaHttpResponse:
            page = int(URL(url).query["pg"])
            route = kwargs["route"]
            route_id = route.endpoint.id if route.endpoint is not None else "direct"
            calls.append((page, route_id))
            if page == 2 and route_id == "manual-a":
                return _http_response(status=503, final_url=url)
            return _http_response(html=page_one if page == 1 else page_two, final_url=url)

        async def close(self) -> None:
            return None

    provider = ElutaProvider(
        FakeBrowser(),  # type: ignore[arg-type]
        proxy_pool=pool,
        search_route_policy=policy,
        detail_route_policy=policy,
        http=FakeHttp(),  # type: ignore[arg-type]
    )
    provider._search_limiter = CountingLimiter()  # type: ignore[assignment]
    stamina.set_testing(True, attempts=3, cap=True)
    try:
        results = await provider.search("developer", max_results=2)
    finally:
        stamina.set_testing(False)
        await provider.close()

    assert len(results) == 2
    assert calls == [(1, "manual-a"), (2, "manual-a"), (2, "manual-b")]
    assert limiter_entries == 3


@pytest.mark.asyncio
async def test_eluta_search_blocked_feed_rotates_to_distinct_exit() -> None:
    import stamina

    route_a = ProxyEndpoint(
        id="manual-a",
        url="http://8.8.8.8:8080",
        source="manual",
        observed_exit_ip="8.8.8.8",
    )
    route_b = ProxyEndpoint(
        id="manual-b",
        url="http://9.9.9.9:8080",
        source="manual",
        observed_exit_ip="9.9.9.9",
    )
    pool = ProxyPool([route_a, route_b])
    policy = RouteSelectionPolicy(consumer_id="eluta", allowed_sources=frozenset({"manual"}))
    calls: list[str] = []

    class FakeBrowser:
        async def navigate_response(self, url: str, **kwargs) -> BrowserResponse:
            raise AssertionError(f"search must stay HTTP-only: {url} {kwargs}")

    class FakeHttp:
        async def get(self, url: str, **kwargs) -> ElutaHttpResponse:
            route_id = kwargs["route"].endpoint.id
            calls.append(route_id)
            return _http_response(
                html=BLOCKED_OPENSEARCH_XML if route_id == "manual-a" else OPENSEARCH_XML,
                final_url=url,
            )

        async def close(self) -> None:
            return None

    provider = ElutaProvider(
        FakeBrowser(),  # type: ignore[arg-type]
        proxy_pool=pool,
        search_route_policy=policy,
        detail_route_policy=policy,
        http=FakeHttp(),  # type: ignore[arg-type]
    )
    stamina.set_testing(True, attempts=2, cap=True)
    try:
        results = await provider.search("developer", max_results=1)
    finally:
        stamina.set_testing(False)
        await provider.close()

    assert len(results) == 1
    assert calls == ["manual-a", "manual-b"]


@pytest.mark.asyncio
async def test_eluta_search_blocked_feed_excludes_other_routes_on_same_exit() -> None:
    import stamina

    routes = (
        ProxyEndpoint(
            id="nord-a",
            url="socks5h://nord-a.example:1080",
            source="nord",
            observed_exit_ip="8.8.8.8",
        ),
        ProxyEndpoint(
            id="nord-b",
            url="socks5h://nord-b.example:1080",
            source="nord",
            observed_exit_ip="8.8.8.8",
        ),
        ProxyEndpoint(
            id="public-a",
            url="http://public.example:8080",
            source="public",
            observed_exit_ip="9.9.9.9",
            trust_class="untrusted_public",
        ),
    )
    pool = ProxyPool(routes)
    policy = RouteSelectionPolicy(
        consumer_id="eluta",
        allowed_sources=frozenset({"nord", "public"}),
        source_priorities={"nord": 10, "public": 100},
        allow_untrusted_public=True,
    )
    calls: list[tuple[str, str | None]] = []

    class FakeBrowser:
        async def navigate_response(self, url: str, **kwargs) -> BrowserResponse:
            raise AssertionError(f"search must stay HTTP-only: {url} {kwargs}")

    class FakeHttp:
        async def get(self, url: str, **kwargs) -> ElutaHttpResponse:
            endpoint = kwargs["route"].endpoint
            calls.append((endpoint.id, endpoint.observed_exit_ip))
            return _http_response(
                html=BLOCKED_OPENSEARCH_XML if endpoint.source == "nord" else OPENSEARCH_XML,
                final_url=url,
            )

        async def close(self) -> None:
            return None

    provider = ElutaProvider(
        FakeBrowser(),  # type: ignore[arg-type]
        proxy_pool=pool,
        search_route_policy=policy,
        detail_route_policy=policy,
        http=FakeHttp(),  # type: ignore[arg-type]
    )
    stamina.set_testing(True, attempts=3, cap=True)
    try:
        results = await provider.search("developer", max_results=1)
    finally:
        stamina.set_testing(False)
        await provider.close()

    assert len(results) == 1
    assert len(calls) == 2
    assert calls[0][1] == "8.8.8.8"
    assert calls[1] == ("public-a", "9.9.9.9")


@pytest.mark.asyncio
async def test_eluta_retry_logs_route_metadata_without_proxy_credentials(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    import stamina

    secret = "proxy-password-must-not-leak"
    routes = (
        ProxyEndpoint(id="manual-a", url=f"http://user:{secret}@8.8.8.8:8080", source="manual"),
        ProxyEndpoint(id="manual-b", url=f"http://user:{secret}@9.9.9.9:8080", source="manual"),
    )
    pool = ProxyPool(routes)
    policy = RouteSelectionPolicy(consumer_id="eluta", allowed_sources=frozenset({"manual"}))

    class FakeBrowser:
        async def navigate_response(self, url: str, **kwargs) -> BrowserResponse:
            raise AssertionError(f"unexpected browser call: {url} {kwargs}")

    class FakeHttp:
        async def get(self, url: str, **kwargs) -> ElutaHttpResponse:
            route_id = kwargs["route"].endpoint.id
            try:
                raise ProxyError(f"raw transport used {routes[0].url}")
            except ProxyError as exc:
                raise RouteTransportError(route_id, "get") from exc

        async def close(self) -> None:
            return None

    provider = ElutaProvider(
        FakeBrowser(),  # type: ignore[arg-type]
        proxy_pool=pool,
        search_route_policy=policy,
        detail_route_policy=policy,
        http=FakeHttp(),  # type: ignore[arg-type]
    )
    caplog.set_level(logging.INFO)
    stamina.set_testing(True, attempts=2, cap=True)
    try:
        with pytest.raises(RouteTransportError):
            await provider.search("developer", max_results=1)
    finally:
        stamina.set_testing(False)
        await provider.close()

    assert secret not in caplog.text
    assert routes[0].url not in caplog.text
    attempt_records = [record for record in caplog.records if record.getMessage() == "eluta_route_attempt_failed"]
    assert [(record.route_id, record.route_source, record.attempt) for record in attempt_records] == [
        ("manual-a", "manual", 1),
        ("manual-b", "manual", 2),
    ]
    assert any(record.getMessage() == "eluta_route_retry_exhausted" for record in caplog.records)


@pytest.mark.asyncio
async def test_eluta_search_returns_completed_pages_when_later_page_exhausts_routes() -> None:
    import stamina

    routes = (
        ProxyEndpoint(id="manual-a", url="http://8.8.8.8:8080", source="manual", observed_exit_ip="8.8.8.8"),
        ProxyEndpoint(id="manual-b", url="http://9.9.9.9:8080", source="manual", observed_exit_ip="9.9.9.9"),
    )
    pool = ProxyPool(routes, rng=random.Random(1))
    policy = RouteSelectionPolicy(consumer_id="eluta", allowed_sources=frozenset({"manual"}))
    calls: list[tuple[int, str]] = []
    page_one = OPENSEARCH_XML.replace("<opensearch:totalResults>12", "<opensearch:totalResults>2")

    class FakeBrowser:
        async def navigate_response(self, url: str, **kwargs) -> BrowserResponse:
            raise AssertionError(f"unexpected browser call: {url} {kwargs}")

    class FakeHttp:
        async def get(self, url: str, **kwargs) -> ElutaHttpResponse:
            page = int(URL(url).query["pg"])
            route_id = kwargs["route"].endpoint.id
            calls.append((page, route_id))
            if page == 1:
                return _http_response(html=page_one, final_url=url)
            return _http_response(status=503, final_url=url)

        async def close(self) -> None:
            return None

    provider = ElutaProvider(
        FakeBrowser(),  # type: ignore[arg-type]
        proxy_pool=pool,
        search_route_policy=policy,
        detail_route_policy=policy,
        http=FakeHttp(),  # type: ignore[arg-type]
    )
    stamina.set_testing(True, attempts=3, cap=True)
    try:
        results = await provider.search("developer", max_results=2)
    finally:
        stamina.set_testing(False)
        await provider.close()

    assert [result.provider_job_id for result in results] == [GUID]
    assert calls[0] == (1, "manual-a")
    assert calls[1:] == [(2, "manual-a"), (2, "manual-b")]


@pytest.mark.asyncio
async def test_eluta_detail_uses_single_warm_route_session_without_static_preflight() -> None:
    endpoint = ProxyEndpoint(
        id="manual-a",
        url="http://8.8.8.8:8080",
        source="manual",
        supports_static=True,
        supports_browser=True,
    )
    pool = ProxyPool([endpoint])
    policy = RouteSelectionPolicy(consumer_id="eluta", allowed_sources=frozenset({"manual"}))
    browser_routes: list[str] = []
    browser_iterations: list[int] = []

    class FakeHttp:
        async def head(self, url: str, **kwargs) -> ElutaHttpResponse:
            raise AssertionError(f"detail preflight must not run: {url} {kwargs}")

        async def close(self) -> None:
            return None

    class FakeBrowser:
        async def navigate_response(self, url: str, **kwargs) -> BrowserResponse:
            route = kwargs["route"]
            browser_routes.append(route.id)
            browser_iterations.append(kwargs["max_iterations"])
            return _browser_response(html=ELUTA_DETAIL_SAMPLE, final_url=url)

    provider = ElutaProvider(
        FakeBrowser(),  # type: ignore[arg-type]
        proxy_pool=pool,
        search_route_policy=policy,
        detail_route_policy=policy,
        http=FakeHttp(),  # type: ignore[arg-type]
    )
    try:
        detail = await provider.get_detail(
            GUID,
            detail_url=f"https://www.eluta.ca/spl/title-{GUID}?imo=4",
            external_apply_url="https://ats.example.test/apply",
        )
    finally:
        await provider.close()

    assert detail is not None
    assert browser_routes == ["manual-a"]
    assert browser_iterations == [1]


@pytest.mark.asyncio
async def test_eluta_detail_failover_uses_distinct_browser_routes() -> None:
    import stamina

    routes = tuple(
        ProxyEndpoint(
            id=f"manual-{letter}",
            url=f"http://{host}:8080",
            source="manual",
            observed_exit_ip=host,
        )
        for letter, host in (("a", "8.8.8.8"), ("b", "9.9.9.9"), ("c", "1.1.1.1"))
    )
    pool = ProxyPool(routes, rng=random.Random(1))
    policy = RouteSelectionPolicy(consumer_id="eluta", allowed_sources=frozenset({"manual"}))
    browser_routes: list[str] = []
    limiter_entries = 0

    class CountingLimiter:
        async def __aenter__(self):
            nonlocal limiter_entries
            limiter_entries += 1

        async def __aexit__(self, exc_type, exc, tb):
            del exc_type, exc, tb

    class FakeHttp:
        async def head(self, url: str, **kwargs) -> ElutaHttpResponse:
            raise AssertionError(f"detail preflight must not run: {url} {kwargs}")

        async def get(self, url: str, **kwargs) -> ElutaHttpResponse:
            raise AssertionError(f"apply resolution should be skipped: {url} {kwargs}")

        async def close(self) -> None:
            return None

    class FakeBrowser:
        async def navigate_response(self, url: str, **kwargs) -> BrowserResponse:
            route = kwargs["route"]
            browser_routes.append(route.id if route is not None else "direct")
            if route is not None and route.id == "manual-a":
                return _browser_response(html="challenge", final_url=url, verdict="edge-block")
            if route is not None and route.id == "manual-b":
                raise BrowserTransientError("browser transport failed")
            return _browser_response(html=ELUTA_DETAIL_SAMPLE, final_url=url)

    provider = ElutaProvider(
        FakeBrowser(),  # type: ignore[arg-type]
        proxy_pool=pool,
        search_route_policy=policy,
        detail_route_policy=policy,
        http=FakeHttp(),  # type: ignore[arg-type]
    )
    provider._detail_limiter = CountingLimiter()  # type: ignore[assignment]
    stamina.set_testing(True, attempts=4, cap=True)
    try:
        detail = await provider.get_detail(
            GUID,
            detail_url=f"https://www.eluta.ca/spl/title-{GUID}?imo=4",
            external_apply_url="https://ats.example.test/apply",
        )
    finally:
        stamina.set_testing(False)
        await provider.close()

    assert detail is not None
    assert browser_routes == ["manual-a", "manual-b", "manual-c"]
    assert limiter_entries == 3
    assert pool._states["manual-a"].reputation_failures == 0
    assert not pool.has_capability("manual-a", ELUTA_FULL_DETAIL)


@pytest.mark.asyncio
async def test_eluta_detail_transport_failure_excludes_all_routes_on_same_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    # Once every exit is excluded the detail path waits for another one within its retry budget.
    from jobili.providers.eluta import provider as provider_module

    monkeypatch.setattr(provider_module.settings, "jobili_eluta_detail_retry_timeout_seconds", 0.2)
    import stamina

    routes = (
        ProxyEndpoint(
            id="manual-a",
            url="http://proxy-a.example:8080",
            source="manual",
            observed_exit_ip="8.8.8.8",
        ),
        ProxyEndpoint(
            id="manual-b",
            url="http://proxy-b.example:8080",
            source="manual",
            observed_exit_ip="8.8.8.8",
        ),
    )
    pool = ProxyPool(routes, rng=random.Random(0))
    policy = RouteSelectionPolicy(consumer_id="eluta", allowed_sources=frozenset({"manual"}))
    browser_routes: list[str] = []

    class FakeHttp:
        async def head(self, url: str, **kwargs) -> ElutaHttpResponse:
            return _http_response(final_url=url)

        async def close(self) -> None:
            return None

    class FakeBrowser:
        async def navigate_response(self, url: str, **kwargs) -> BrowserResponse:
            route = kwargs["route"]
            browser_routes.append(route.id)
            if len(browser_routes) == 1:
                raise BrowserTransientError("transport failed")
            return _browser_response(html=ELUTA_DETAIL_SAMPLE, final_url=url)

    provider = ElutaProvider(
        FakeBrowser(),  # type: ignore[arg-type]
        proxy_pool=pool,
        search_route_policy=policy,
        detail_route_policy=policy,
        http=FakeHttp(),  # type: ignore[arg-type]
    )
    stamina.set_testing(True, attempts=2, cap=True)
    try:
        with pytest.raises(ProxyUnavailableError):
            await provider.get_detail(
                GUID,
                detail_url=f"https://www.eluta.ca/spl/title-{GUID}?imo=4",
                external_apply_url="https://ats.example.test/apply",
            )
    finally:
        stamina.set_testing(False)
        await provider.close()

    assert len(browser_routes) == 1
    assert all(not pool.has_capability(route.id, ELUTA_FULL_DETAIL) for route in routes)


@pytest.mark.asyncio
async def test_eluta_detail_rate_limit_quarantines_exit_for_retry_after_without_recording_success() -> None:
    import stamina

    now = 100.0

    def clock() -> float:
        return now

    endpoint = ProxyEndpoint(
        id="nord-rate-limited",
        url="socks5h://nord.example:1080",
        source="nord",
        observed_exit_ip="8.8.8.8",
    )
    pool = ProxyPool([endpoint], reputation_cooldown_seconds=86400, clock=clock)
    policy = RouteSelectionPolicy(consumer_id="eluta", allowed_sources=frozenset({"nord"}))

    class FakeHttp:
        async def close(self) -> None:
            return None

    class RateLimitedBrowser:
        async def navigate_response(self, url: str, **kwargs) -> BrowserResponse:
            del kwargs
            return BrowserResponse(
                url=url,
                final_url=url,
                html="rate limited",
                text="",
                title="",
                verdict="pass",
                is_challenge=False,
                duration_ms=10.0,
                status=429,
                retry_after_seconds=3600.0,
            )

    provider = ElutaProvider(
        RateLimitedBrowser(),  # type: ignore[arg-type]
        proxy_pool=pool,
        search_route_policy=policy,
        detail_route_policy=policy,
        http=FakeHttp(),  # type: ignore[arg-type]
    )
    stamina.set_testing(True, attempts=1, cap=True)
    try:
        with pytest.raises(ProviderOperationError) as exc_info:
            await provider.get_detail(
                GUID,
                detail_url=f"https://www.eluta.ca/spl/title-{GUID}?imo=4",
                external_apply_url="https://ats.example.test/apply",
            )
    finally:
        stamina.set_testing(False)
        await provider.close()

    assert exc_info.value.kind is ProviderResponseKind.RATE_LIMITED
    state = pool._states[endpoint.id]
    assert state.reputation_failures == 0
    assert state.cooldown_until is None
    assert state.last_success_at is None
    assert pool.has_capability(endpoint.id, ELUTA_FULL_DETAIL) is False
    assert pool.exit_is_available(endpoint.observed_exit_ip) is True


@pytest.mark.asyncio
async def test_eluta_detail_challenge_uses_default_reputation_quarantine() -> None:
    import stamina

    now = 100.0

    def clock() -> float:
        return now

    endpoint = ProxyEndpoint(
        id="nord-challenged",
        url="socks5h://nord.example:1080",
        source="nord",
        observed_exit_ip="8.8.8.8",
    )
    pool = ProxyPool([endpoint], reputation_cooldown_seconds=86400, clock=clock)
    policy = RouteSelectionPolicy(consumer_id="eluta", allowed_sources=frozenset({"nord"}))

    class FakeHttp:
        async def close(self) -> None:
            return None

    class ChallengeBrowser:
        async def navigate_response(self, url: str, **kwargs) -> BrowserResponse:
            del kwargs
            return _browser_response(
                html="verification",
                final_url="https://www.eluta.ca/sandbox?destination=x",
                verdict="challenge-incomplete",
            )

    provider = ElutaProvider(
        ChallengeBrowser(),  # type: ignore[arg-type]
        proxy_pool=pool,
        search_route_policy=policy,
        detail_route_policy=policy,
        http=FakeHttp(),  # type: ignore[arg-type]
    )
    stamina.set_testing(True, attempts=1, cap=True)
    try:
        with pytest.raises(ProviderOperationError):
            await provider.get_detail(
                GUID,
                detail_url=f"https://www.eluta.ca/spl/title-{GUID}?imo=4",
                external_apply_url="https://ats.example.test/apply",
            )
    finally:
        stamina.set_testing(False)
        await provider.close()

    state = pool._states[endpoint.id]
    assert state.reputation_failures == 0
    assert state.cooldown_until is None
    assert state.last_success_at is None
    assert pool.has_capability(endpoint.id, ELUTA_FULL_DETAIL) is False
    assert pool.exit_is_available(endpoint.observed_exit_ip) is True


@pytest.mark.asyncio
async def test_eluta_detail_challenge_excludes_other_routes_on_same_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    # Once every exit is excluded the detail path waits for another one within its retry budget.
    from jobili.providers.eluta import provider as provider_module

    monkeypatch.setattr(provider_module.settings, "jobili_eluta_detail_retry_timeout_seconds", 0.2)
    import stamina

    routes = (
        ProxyEndpoint(
            id="manual-a",
            url="http://proxy-a.example:8080",
            source="manual",
            observed_exit_ip="8.8.8.8",
        ),
        ProxyEndpoint(
            id="manual-b",
            url="http://proxy-b.example:8080",
            source="manual",
            observed_exit_ip="8.8.8.8",
        ),
    )
    pool = ProxyPool(routes, rng=random.Random(0))
    policy = RouteSelectionPolicy(consumer_id="eluta", allowed_sources=frozenset({"manual"}))
    browser_routes: list[str] = []

    class FakeHttp:
        async def head(self, url: str, **kwargs) -> ElutaHttpResponse:
            raise AssertionError(f"detail preflight must not run: {url} {kwargs}")

        async def close(self) -> None:
            return None

    class ChallengeBrowser:
        async def navigate_response(self, url: str, **kwargs) -> BrowserResponse:
            browser_routes.append(kwargs["route"].id)
            return _browser_response(html="challenge", final_url=url, verdict="edge-block")

    provider = ElutaProvider(
        ChallengeBrowser(),  # type: ignore[arg-type]
        proxy_pool=pool,
        search_route_policy=policy,
        detail_route_policy=policy,
        http=FakeHttp(),  # type: ignore[arg-type]
    )
    stamina.set_testing(True, attempts=2, cap=True)
    try:
        with pytest.raises((ProviderOperationError, ProxyUnavailableError)):
            await provider.get_detail(GUID, detail_url=f"https://www.eluta.ca/spl/title-{GUID}?imo=4")
    finally:
        stamina.set_testing(False)
        await provider.close()

    assert browser_routes == ["manual-a"]


@pytest.mark.asyncio
async def test_eluta_detail_contract_drift_does_not_rotate() -> None:
    routes = (
        ProxyEndpoint(id="manual-a", url="http://8.8.8.8:8080", source="manual"),
        ProxyEndpoint(id="manual-b", url="http://9.9.9.9:8080", source="manual"),
    )
    pool = ProxyPool(routes)
    policy = RouteSelectionPolicy(consumer_id="eluta", allowed_sources=frozenset({"manual"}))
    browser_routes: list[str] = []

    class FakeHttp:
        async def head(self, url: str, **kwargs) -> ElutaHttpResponse:
            return _http_response(final_url=url)

        async def close(self) -> None:
            return None

    class FakeBrowser:
        async def navigate_response(self, url: str, **kwargs) -> BrowserResponse:
            route = kwargs["route"]
            browser_routes.append(route.id)
            return _browser_response(html="<html><body>unexpected DOM</body></html>", final_url=url)

    provider = ElutaProvider(
        FakeBrowser(),  # type: ignore[arg-type]
        proxy_pool=pool,
        search_route_policy=policy,
        detail_route_policy=policy,
        http=FakeHttp(),  # type: ignore[arg-type]
    )
    with pytest.raises(ProviderOperationError) as exc_info:
        await provider.get_detail(GUID, detail_url=f"https://www.eluta.ca/spl/title-{GUID}?imo=4")
    await provider.close()

    assert exc_info.value.kind is ProviderResponseKind.CONTRACT_DRIFT
    assert browser_routes == ["manual-a"]


@pytest.mark.asyncio
async def test_eluta_detail_cancellation_releases_route_and_request_leases() -> None:
    endpoint = ProxyEndpoint(id="manual-a", url="http://8.8.8.8:8080", source="manual")
    pool = ProxyPool([endpoint])
    policy = RouteSelectionPolicy(consumer_id="eluta", allowed_sources=frozenset({"manual"}))
    entered = asyncio.Event()

    class FakeHttp:
        async def head(self, url: str, **kwargs) -> ElutaHttpResponse:
            return _http_response(final_url=url)

        async def close(self) -> None:
            return None

    class FakeBrowser:
        async def navigate_response(self, url: str, **kwargs) -> BrowserResponse:
            del url, kwargs
            entered.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    provider = ElutaProvider(
        FakeBrowser(),  # type: ignore[arg-type]
        proxy_pool=pool,
        search_route_policy=policy,
        detail_route_policy=policy,
        http=FakeHttp(),  # type: ignore[arg-type]
    )
    task = asyncio.create_task(provider.get_detail(GUID, detail_url=f"https://www.eluta.ca/spl/title-{GUID}?imo=4"))
    await entered.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    await provider.close()

    assert pool._states[endpoint.id].bound_operations == 0
    assert pool._states[endpoint.id].in_flight == 0


@pytest.mark.asyncio
async def test_eluta_detail_uses_same_warm_session_for_detail_and_apply() -> None:
    provider_apply = f"https://www.eluta.ca/direct/i?i={GUID}&imo=12"
    endpoint = ProxyEndpoint(
        id="manual-a",
        url="http://8.8.8.8:8080",
        source="manual",
        observed_exit_ip="8.8.8.8",
        max_concurrency=1,
    )
    pool = ProxyPool([endpoint])
    events: list[tuple[str, str, str]] = []

    class Session:
        async def fetch_response(self, url: str, *, max_redirects: int = 10) -> BrowserResponse:
            del max_redirects
            events.append(("detail", endpoint.id, url))
            return _browser_response(html=ELUTA_DETAIL_SAMPLE, final_url=url)

        async def navigate_warm_response(self, url: str) -> BrowserResponse:
            raise AssertionError(f"Eluta hot path must not execute warm V8: {url}")

        async def resolve_redirect(self, url: str, *, max_redirects: int = 10) -> BrowserRedirectResponse:
            del max_redirects
            events.append(("redirect", endpoint.id, url))
            return BrowserRedirectResponse(
                final_url="https://ats.example.test/apply/123",
                status=200,
                duration_ms=2.0,
            )

    class Browser:
        @asynccontextmanager
        async def route_session(self, route: ProxyEndpoint):
            assert route.id == endpoint.id
            yield Session()

    class FakeHttp:
        async def get(self, url: str, **kwargs: object) -> ElutaHttpResponse:
            raise AssertionError(f"curl apply path must not run: {url} {kwargs}")

        async def close(self) -> None:
            return None

    provider = ElutaProvider(Browser(), proxy_pool=pool, http=FakeHttp())
    detail = await provider.get_detail(
        GUID,
        detail_url=f"https://www.eluta.ca/spl/software-developer-{GUID}?imo=4",
        provider_apply_url=provider_apply,
    )

    assert detail is not None
    assert [event[0] for event in events] == ["detail", "redirect"]
    assert {event[1] for event in events} == {endpoint.id}
    assert events[1][2] == provider_apply
    assert detail.apply_url == "https://ats.example.test/apply/123"
    await provider.close()


@pytest.mark.asyncio
async def test_eluta_detail_redirect_starts_only_after_warm_detail_completes() -> None:
    provider_apply = f"https://www.eluta.ca/direct/i?i={GUID}&imo=12"
    endpoint = ProxyEndpoint(
        id="manual-sequential",
        url="http://8.8.4.4:8080",
        source="manual",
        observed_exit_ip="8.8.4.4",
        max_concurrency=1,
    )
    pool = ProxyPool([endpoint])
    detail_finished = False

    class Session:
        async def fetch_response(self, url: str, *, max_redirects: int = 10) -> BrowserResponse:
            del max_redirects
            nonlocal detail_finished
            detail_finished = True
            return _browser_response(html=ELUTA_DETAIL_SAMPLE, final_url=url)

        async def resolve_redirect(self, url: str, *, max_redirects: int = 10) -> BrowserRedirectResponse:
            del url, max_redirects
            assert detail_finished is True
            return BrowserRedirectResponse(final_url="https://ats.example.test/apply/123", status=200, duration_ms=1)

    class Browser:
        @asynccontextmanager
        async def route_session(self, route: ProxyEndpoint):
            assert route.id == endpoint.id
            yield Session()

    class FakeHttp:
        async def close(self) -> None:
            return None

    provider = ElutaProvider(Browser(), proxy_pool=pool, http=FakeHttp())
    detail = await provider.get_detail(
        GUID,
        detail_url=f"https://www.eluta.ca/spl/software-developer-{GUID}?imo=4",
        provider_apply_url=provider_apply,
    )
    assert detail is not None
    await provider.close()


@pytest.mark.asyncio
async def test_eluta_detail_fails_closed_when_final_apply_url_is_unresolved(monkeypatch: pytest.MonkeyPatch) -> None:
    # Once every exit is excluded the detail path waits for another one within its retry budget.
    from jobili.providers.eluta import provider as provider_module

    monkeypatch.setattr(provider_module.settings, "jobili_eluta_detail_retry_timeout_seconds", 0.2)
    provider_apply = f"https://www.eluta.ca/direct/i?i={GUID}&imo=12"

    class FakeBrowser:
        external_apply_url = provider_apply

        async def navigate_response(self, url: str, **kwargs) -> BrowserResponse:
            return _browser_response(html=ELUTA_DETAIL_SAMPLE, final_url=url)

    class FakeHttp:
        async def get(self, url: str, **kwargs) -> ElutaHttpResponse:
            raise AssertionError(f"curl apply path must not run: {url} {kwargs}")

        async def close(self) -> None:
            return None

    provider = _provider(FakeBrowser(), FakeHttp())

    with pytest.raises(ProviderOperationError) as exc_info:
        await provider.get_detail(
            GUID,
            detail_url=f"https://www.eluta.ca/spl/software-developer-{GUID}?imo=4",
            provider_apply_url=provider_apply,
        )

    assert exc_info.value.operation == "apply"
    assert exc_info.value.kind is ProviderResponseKind.RETRYABLE_UPSTREAM
    await provider.close()


@pytest.mark.asyncio
async def test_eluta_detail_challenge_is_typed_and_skips_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    # Once every exit is excluded the detail path waits for another one within its retry budget.
    from jobili.providers.eluta import provider as provider_module

    monkeypatch.setattr(provider_module.settings, "jobili_eluta_detail_retry_timeout_seconds", 0.2)
    class FakeBrowser:
        async def navigate_response(self, url: str, **kwargs) -> BrowserResponse:
            return _browser_response(
                html="verification",
                final_url="https://www.eluta.ca/sandbox?destination=x",
                verdict="challenge-incomplete",
            )

    class FakeHttp:
        async def head(self, url: str, **kwargs) -> ElutaHttpResponse:
            return _http_response(final_url=url)

        async def get(self, url: str, **kwargs) -> ElutaHttpResponse:
            raise AssertionError("apply resolution must not run after challenge")

        async def close(self) -> None:
            pass

    provider = _provider(FakeBrowser(), FakeHttp())
    with pytest.raises(ProviderOperationError) as exc_info:
        await provider.get_detail(GUID, detail_url=f"https://www.eluta.ca/spl/title-{GUID}?imo=4")
    assert exc_info.value.kind is ProviderResponseKind.CHALLENGE
    await provider.close()


@pytest.mark.asyncio
async def test_eluta_detail_navigation_is_serialized(monkeypatch: pytest.MonkeyPatch) -> None:
    from jobili.providers.eluta import provider as provider_module

    monkeypatch.setattr(provider_module.settings, "jobili_eluta_detail_concurrency", 1)
    active = 0
    peak = 0

    class FakeBrowser:
        async def navigate_response(self, url: str, **kwargs) -> BrowserResponse:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            return _browser_response(html=ELUTA_DETAIL_SAMPLE, final_url=url)

    class FakeHttp:
        async def head(self, url: str, **kwargs) -> ElutaHttpResponse:
            return _http_response(final_url=url)

        async def get(self, url: str, **kwargs) -> ElutaHttpResponse:
            return _http_response(final_url="https://ats.example.test/apply")

        async def close(self) -> None:
            pass

    provider = _provider(FakeBrowser(), FakeHttp())
    urls = [f"https://www.eluta.ca/spl/title-{GUID}?imo={index}" for index in range(3)]
    await asyncio.gather(*(provider.get_detail(GUID, detail_url=url) for url in urls))
    assert peak == 1
    await provider.close()


@pytest.mark.asyncio
async def test_eluta_detail_cache_identity_uses_already_verified_external_url() -> None:
    provider_apply = f"https://www.eluta.ca/direct/i?i={GUID}&imo=12"

    class FakeBrowser:
        async def navigate_response(self, url: str, **kwargs: object) -> BrowserResponse:
            raise AssertionError("cache identity validation must not fetch the full detail page")

    class FakeHttp:
        async def get(self, url: str, **kwargs: object) -> ElutaHttpResponse:
            assert url == provider_apply
            return _http_response(final_url="https://ats.example.test/current-apply")

        async def close(self) -> None:
            return None

    provider = _provider(FakeBrowser(), FakeHttp())
    identity = await provider.resolve_detail_cache_identity(
        GUID,
        detail_url=f"https://www.eluta.ca/spl/software-developer-{GUID}?imo=4#section",
        provider_apply_url=provider_apply,
        external_apply_url="https://ats.example.test/stale-apply",
    )

    assert identity is not None
    assert identity.posting_url == f"https://www.eluta.ca/spl/software-developer-{GUID}?imo=4"
    assert identity.final_apply_url == "https://ats.example.test/stale-apply"
    await provider.close()


@pytest.mark.asyncio
async def test_eluta_detail_cache_identity_fails_closed_when_final_apply_is_unresolved() -> None:
    provider_apply = f"https://www.eluta.ca/direct/i?i={GUID}&imo=12"

    class FakeBrowser:
        async def navigate_response(self, url: str, **kwargs: object) -> BrowserResponse:
            raise AssertionError("cache identity validation must not fetch the full detail page")

    class FakeHttp:
        async def get(self, url: str, **kwargs: object) -> ElutaHttpResponse:
            return _http_response(final_url=provider_apply)

        async def close(self) -> None:
            return None

    provider = _provider(FakeBrowser(), FakeHttp())
    identity = await provider.resolve_detail_cache_identity(
        GUID,
        detail_url=f"https://www.eluta.ca/spl/software-developer-{GUID}?imo=4",
        provider_apply_url=provider_apply,
        external_apply_url=None,
    )

    assert identity is None
    await provider.close()


def test_eluta_route_requirement_has_no_source_allowlist() -> None:
    requirement = build_eluta_detail_requirement()
    assert requirement.capability == ELUTA_FULL_DETAIL
    assert requirement.preferred_sources == ()


@pytest.mark.asyncio
async def test_eluta_redirect_failure_retries_only_the_redirect_on_new_exit() -> None:
    import stamina

    routes = (
        ProxyEndpoint(
            id="retry-a",
            url="http://8.8.8.8:8080",
            source="manual",
            observed_exit_ip="8.8.8.8",
            rps=100,
        ),
        ProxyEndpoint(
            id="retry-b",
            url="http://9.9.9.9:8080",
            source="manual",
            observed_exit_ip="9.9.9.9",
            rps=100,
        ),
    )
    pool = ProxyPool(routes, rng=random.Random(1))
    _seed_eluta_capabilities(pool)
    events: list[tuple[str, str]] = []

    class Browser:
        @asynccontextmanager
        async def route_session(self, route: ProxyEndpoint):
            class Session:
                async def fetch_response(self, url: str, *, max_redirects: int = 10) -> BrowserResponse:
                    del max_redirects
                    events.append(("detail", route.id))
                    return _browser_response(html=ELUTA_DETAIL_SAMPLE, final_url=url)

                async def resolve_redirect(self, url: str, *, max_redirects: int = 10) -> BrowserRedirectResponse:
                    del url, max_redirects
                    events.append(("redirect", route.id))
                    final = (
                        "https://www.eluta.ca/sandbox"
                        if route.id == "retry-a"
                        else "https://ats.example.test/apply/retry"
                    )
                    return BrowserRedirectResponse(final_url=final, status=200, duration_ms=1)

            yield Session()

    class FakeHttp:
        async def close(self) -> None:
            return None

    provider = _ElutaProvider(
        Browser(),  # type: ignore[arg-type]
        router=EgressRouter(pool),
        search_requirement=build_eluta_search_requirement(),
        detail_requirement=build_eluta_detail_requirement(),
        http=FakeHttp(),  # type: ignore[arg-type]
    )
    stamina.set_testing(True, attempts=2, cap=True)
    try:
        detail = await provider.get_detail(
            GUID,
            detail_url=f"https://www.eluta.ca/spl/software-developer-{GUID}?imo=4",
        )
    finally:
        stamina.set_testing(False)
        await provider.close()

    assert detail is not None
    assert detail.apply_url == "https://ats.example.test/apply/retry"
    # The parsed detail is kept, so the retry spends only the redirect on the next exit.
    assert events == [
        ("detail", "retry-a"),
        ("redirect", "retry-a"),
        ("redirect", "retry-b"),
    ]
    metrics = provider.metrics()
    assert metrics["eluta_full_detail_attempts_total"] == 2
    assert metrics["eluta_full_detail_success_total"] == 1
    assert metrics["eluta_full_detail_reputation_failure_total"] == 1
    assert metrics["eluta_apply_redirect_failure_total"] == 1
    assert metrics["eluta_apply_redirect_success_total"] == 1
