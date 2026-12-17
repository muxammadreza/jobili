from __future__ import annotations

from datetime import date

from parsel import Selector

from jobili.collections import dedupe_sections, dedupe_strings
from jobili.extractors.html import selector_text, selector_text_list, selector_text_or_none
from jobili.models import JobDetailSection
from jobili.providers.dates import parse_iso_date, parse_known_date_formats, parse_relative_posted_date


def test_selector_text_helpers_normalize_css_text() -> None:
    selector = Selector(text="""
        <main>
          <h1>  Software\n Developer </h1>
          <ul><li> Python </li><li>  AI systems </li></ul>
        </main>
    """)

    assert selector_text(selector, "h1 ::text, h1::text") == "Software Developer"
    assert selector_text_or_none(selector, "missing") is None
    assert selector_text_list(selector, "li::text") == ["Python", "AI systems"]


def test_dedupe_helpers_preserve_first_normalized_values() -> None:
    assert dedupe_strings([" Python ", "python", "AI,", "ai", ""]) == ["Python", "AI"]

    sections = [
        JobDetailSection(heading="Skills", content="Python"),
        JobDetailSection(heading="Skills", content="python"),
        JobDetailSection(heading="Benefits", content="Dental"),
    ]

    assert dedupe_sections(sections) == [sections[0], sections[2]]


def test_provider_date_helpers_are_deterministic() -> None:
    today = date(2026, 6, 23)

    assert parse_relative_posted_date("Today", today=today) == today
    assert parse_relative_posted_date("Posted 3 days ago", today=today) == date(2026, 6, 20)
    assert parse_relative_posted_date("30+ days ago", today=today) is None
    assert parse_known_date_formats("June 08, 2026", ("%B %d, %Y",)) == date(2026, 6, 8)
    assert parse_iso_date("2026-06-08T12:34:56Z") == date(2026, 6, 8)
    assert parse_iso_date(True) is None
