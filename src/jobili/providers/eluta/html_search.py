"""Eluta's server-rendered ``/search`` listing, parsed from HTTP HTML (no JavaScript, no RSS).

The listing is the second search source next to the OpenSearch RSS feed (see ``ElutaProvider``):
it carries salaries, which the feed does not, but no posting dates and no total-result count, so the
feed stays the default and this page is its fallback (or the primary, via
``JOBILI_ELUTA_SEARCH_SOURCE=html``). Query semantics are identical - the same ``q`` operators
(``title:"..."``, ``sort:post``, quoted phrases) and ``l`` location - because both build the query
through ``normalize_search_query``. Every listing and pagination URL is validated to stay on
``https://www.eluta.ca``; a card pointing anywhere else is dropped.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from parsel import Selector
from yarl import URL

from jobili.geo import normalize_canadian_location
from jobili.models import JobSearchResult
from jobili.providers.response import ProviderOperationError, ProviderResponseKind
from jobili.text import normalize_text

from .constants import ELUTA_BASE_URL
from .mapping import rss_item_to_result
from .models import ElutaSearchItem
from .urls import (
    job_id_from_detail_url,
    normalize_search_location,
    normalize_search_query,
    provider_apply_url,
)

SEARCH_PATH = "/search"
_RESULTS_CONTAINER = "#organic-jobs"
# Rendered instead of the organic list when a query has no match. ``div.noResults`` is what Eluta
# serves (verified live, 2026-10-19: no ``#organic-jobs`` container at all on a no-match page);
# class selectors are case-sensitive, so the spelling matters. The others are tolerated variants.
_NO_RESULTS_MARKERS = (".noResults", "#no-results", ".no-results", "#noresults", ".noresults", "#no-jobs")


def build_html_search_url(
    query: str,
    location: str | None,
    *,
    page: int = 1,
    sort: str = "relevance",
    title_only: bool = False,
) -> str:
    params = {"q": normalize_search_query(query, sort=sort, title_only=title_only), "pg": str(max(1, page))}
    if location_text := normalize_search_location(location):
        params["l"] = location_text
    return str(URL(f"{ELUTA_BASE_URL}{SEARCH_PATH}").with_query(params))


@dataclass(frozen=True, slots=True)
class HtmlSearchPage:
    items: tuple[JobSearchResult, ...]
    next_url: str | None
    has_results_container: bool
    is_empty_result: bool


def _text(element: Selector, css: str) -> str:
    return normalize_text(" ".join(element.css(css).xpath(".//text()").getall()))


def _eluta_url(href: str | None, *, path_prefix: str) -> str | None:
    if not href:
        return None
    absolute = urljoin(f"{ELUTA_BASE_URL}/", href.strip())
    parts = urlsplit(absolute)
    if parts.scheme != "https" or parts.hostname != "www.eluta.ca" or not parts.path.startswith(path_prefix):
        return None
    return absolute


def parse_html_search_page(raw_html: str) -> HtmlSearchPage:
    root = Selector(text=raw_html)
    container = root.css(_RESULTS_CONTAINER)
    results: list[JobSearchResult] = []
    for card in root.css(f"{_RESULTS_CONTAINER} .organic-job"):
        detail_url = _eluta_url(
            card.attrib.get("data-url") or card.css("a.lk-job-title::attr(data-url)").get(),
            path_prefix="/spl/",
        )
        title = _text(card, "a.lk-job-title")
        if detail_url is None or not title:
            continue
        job_id = job_id_from_detail_url(detail_url)
        if job_id is None:
            continue
        canonical_detail_url = detail_url
        item = ElutaSearchItem(
            title=title,
            link=canonical_detail_url,
            employer=_text(card, "a.employer"),
            rating=None,
            location=normalize_canadian_location(_text(card, "span.location")),
            description=_text(card, "span.description"),
            guid=job_id,
            provider_job_id=job_id,
            slug=URL(canonical_detail_url).path.rsplit("/", 1)[-1],
            source_url=canonical_detail_url,
            detail_url=canonical_detail_url,
            provider_apply_url=provider_apply_url(job_id),
            # The listing shows no authoritative posting date; none is invented.
            pub_date=None,
        )
        result = rss_item_to_result(item)
        if salary := _text(card, "span.position-salary"):
            result = result.model_copy(update={"salary": salary})
        results.append(result)
    next_url = _eluta_url(root.css("#pager-next::attr(href)").get(), path_prefix=SEARCH_PATH)
    if next_url is not None and urlsplit(next_url).path != SEARCH_PATH:
        next_url = None
    is_empty = not results and (bool(container) or any(root.css(marker) for marker in _NO_RESULTS_MARKERS))
    return HtmlSearchPage(
        items=tuple(results),
        next_url=next_url,
        has_results_container=bool(container),
        is_empty_result=is_empty,
    )


def parse_html_search_or_raise(raw_html: str) -> HtmlSearchPage:
    """The parsed page, or ``CONTRACT_DRIFT`` when neither results nor an empty-result page is found."""
    page = parse_html_search_page(raw_html)
    if not page.items and not page.is_empty_result:
        raise ProviderOperationError(
            provider_id="eluta",
            operation="search",
            kind=ProviderResponseKind.CONTRACT_DRIFT,
            reason="Eluta /search listing markup did not match the expected contract",
        )
    if (
        page.has_results_container
        and not page.items
        and Selector(text=raw_html).css(f"{_RESULTS_CONTAINER} .organic-job")
    ):
        # Cards are present but none parsed: the card markup drifted.
        raise ProviderOperationError(
            provider_id="eluta",
            operation="search",
            kind=ProviderResponseKind.CONTRACT_DRIFT,
            reason="Eluta /search cards did not match the expected contract",
        )
    return page
