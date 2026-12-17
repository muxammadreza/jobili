from __future__ import annotations

import re

from parsel import Selector

from jobili.extractors.html import absolute_url, first_visible_text, selector_text, text_list, visible_text
from jobili.geo import clean_location
from jobili.text import normalize_text

from .constants import BASE_URL
from .models import JobBankSearchCard, JobBankSearchPage
from .parsing import extract_posting_id, normalize_salary_display, parse_date


def _clean_search_snippet(snippet: str | None, title: str) -> str | None:
    if not snippet:
        return None
    cleaned = snippet.removesuffix(" - Save to favourites").removesuffix(" - Save to favorites").strip()
    lower = cleaned.casefold()
    if "save to favourites" in lower or "save to favorites" in lower:
        return None
    if "this job was posted directly by the employer on job bank" in lower:
        return None
    if lower == title.casefold():
        return None
    return cleaned or None


def _clean_search_title(value: str | None) -> str | None:
    text = (value or "").removesuffix(" - Save to favourites").removesuffix(" - Save to favorites")
    text = normalize_text(text)
    if not text:
        return None
    lowered = text.casefold()
    if "save to favourites" in lowered or "save to favorites" in lowered:
        text = normalize_text(re.split(r"\s+-\s+save to favou?rites", text, flags=re.IGNORECASE)[0])
    if not text:
        return None
    boilerplate = (
        "posted on job bank",
        "this job was posted directly by the employer on job bank",
        "direct apply",
        "on site",
        "new ",
    )
    if any(piece in lowered for piece in boilerplate) and len(text.split()) > 8:
        return None
    return text


def _search_card_title(article: Selector) -> str | None:
    for css in (
        "a.resultJobItem .noctitle::text",
        "a.resultJobItem [property='title']::text",
        ".noctitle::text",
    ):
        if title := _clean_search_title(selector_text(article, css)):
            return title
    for node in article.css(".description"):
        if title := _clean_search_title(visible_text(node)):
            return title
    return _clean_search_title(first_visible_text(article, "a.resultJobItem"))


def _infer_work_arrangement(text: str) -> str | None:
    lowered = text.casefold()
    if "various location" in lowered:
        return None
    if "hybrid" in lowered:
        return "Hybrid"
    if "remote" in lowered:
        return "Remote"
    if "on site" in lowered or "on-site" in lowered:
        return "On site"
    if "on the road" in lowered:
        return "On the road"
    return None


def _source_attribution_from_text(text: str) -> str | None:
    sources = (
        "Indeed.com",
        "Indeed",
        "ZipRecruiter",
        "SaskJobs",
        "CareerBeacon",
        "Talent.com",
        "Jobillico",
        "WorkBC",
        "VON Canada",
    )
    for source in sources:
        if source.casefold() in text.casefold():
            return source
    return None


def _hidden_source_attribution(article: Selector) -> str | None:
    for css in (
        ".source .job-source .wb-inv::text",
        ".title .job-source .wb-inv::text",
        ".job-source .wb-inv::text",
    ):
        for value in article.css(css).getall():
            normalized = value.strip()
            if normalized:
                return normalized
    return None


def _parse_total_results(selector: Selector) -> int | None:
    text = visible_text(selector.css("main")[0]) if selector.css("main") else visible_text(selector)
    match = re.search(r"([\d,]+)\s+results?", text, re.IGNORECASE)
    if not match:
        return None
    return int(match.group(1).replace(",", ""))


def _parse_search_card(article: Selector) -> JobBankSearchCard | None:
    href = article.css("a.resultJobItem::attr(href)").get() or article.css('a[href*="jobposting/"]::attr(href)').get()
    if not href:
        return None
    posting_id = extract_posting_id(href)
    title = _search_card_title(article)
    if not posting_id or not title:
        return None

    card_text = visible_text(article)
    snippet = (
        first_visible_text(article, ".summary")
        or first_visible_text(article, ".description")
        or first_visible_text(article, ".job-snippet")
    )
    source = _hidden_source_attribution(article) or _source_attribution_from_text(card_text)
    lowered_card_text = card_text.casefold()
    is_posted_on_jobbank = (
        "posted on job bank" in lowered_card_text
        or "posted directly by the employer on job bank" in lowered_card_text
        or (source or "").casefold() == "job bank"
    )

    return JobBankSearchCard(
        posting_id=posting_id,
        title=title,
        employer=first_visible_text(article, ".business") or None,
        location=clean_location(first_visible_text(article, ".location")) or None,
        salary=normalize_salary_display(first_visible_text(article, ".salary")) or None,
        date_posted=parse_date(first_visible_text(article, ".date")),
        snippet=_clean_search_snippet(snippet, title),
        work_arrangement=_infer_work_arrangement(card_text),
        has_direct_apply="direct apply" in card_text.casefold(),
        is_posted_on_jobbank=is_posted_on_jobbank,
        is_new="new" in {value.casefold() for value in text_list(article, ".badge, .label, .new")},
        source_attribution=source,
        detail_url=absolute_url(BASE_URL, href),
    )


def _parse_searched_keywords(selector: Selector) -> tuple[str, ...]:
    keywords: list[str] = []
    for chip in selector.css(".query-terms-group a.btn-keyword"):
        # The chip's accessible prefix ("Remove keyword") is a .wb-inv span; the keyword follows it.
        text = normalize_text(" ".join(chip.xpath("./text()").getall()))
        if text:
            keywords.append(text)
    return tuple(keywords)


def parse_search_page(html: str) -> JobBankSearchPage:
    if not html:
        return JobBankSearchPage(cards=[])
    selector = Selector(text=html)
    cards = [card for article in selector.css("article") if (card := _parse_search_card(article)) is not None]
    return JobBankSearchPage(
        cards=cards,
        total_results=_parse_total_results(selector),
        searched_keywords=_parse_searched_keywords(selector),
        page_title=normalize_text(selector.xpath("string(//title)").get()),
    )
