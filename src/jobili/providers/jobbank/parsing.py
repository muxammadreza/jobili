from __future__ import annotations

from datetime import date

from parsel import Selector

from jobili.extractors.html import first_visible_text, visible_text
from jobili.providers.dates import parse_human_date, parse_relative_posted_date
from jobili.text import normalize_text

from .constants import POSTING_ID_RE


def extract_posting_id(url: str) -> str | None:
    match = POSTING_ID_RE.search(url)
    if match:
        return match.group(1)
    return None


def normalize_salary_display(text: str) -> str:
    return normalize_text(text)


def salary_unit(value: str) -> str:
    normalized = value.strip().upper()
    return {"HOUR": "hourly", "YEAR": "yearly", "MONTH": "monthly", "WEEK": "weekly"}.get(
        normalized, normalized.lower()
    )


def parse_date(text: str, *, today: date | None = None) -> date | None:
    raw = normalize_text(text)
    if not raw:
        return None
    if parsed := parse_relative_posted_date(raw, today=today):
        return parsed
    return parse_human_date(_strip_known_date_label(raw), today=today)


def _strip_known_date_label(value: str) -> str:
    lowered = value.casefold()
    for prefix in ("date posted ", "posted on "):
        if lowered.startswith(prefix):
            return value[len(prefix) :]
    return value


def field_value(text: str, label: str) -> str:
    value = normalize_text(text)
    if value.casefold().startswith(label.casefold()):
        value = value[len(label) :].lstrip(" :")
    return normalize_text(value)


def brief_value(brief: Selector | None, label: str) -> str:
    if brief is None:
        return ""
    label = label.lower()
    for item in brief.css("li"):
        item_label = normalize_text(" ".join(item.css(".wb-inv::text").getall())).lower()
        if item_label == label:
            return visible_text(item)
    return ""


def brief_salary(brief: Selector) -> str:
    salary = brief.css("[property='baseSalary']")
    if not salary:
        return normalize_salary_display(brief_value(brief, "Salary"))
    node = salary[0]
    min_value = node.css("[property='minValue']::attr(content)").get() or first_visible_text(
        node, "[property='minValue']"
    )
    max_value = node.css("[property='maxValue']::attr(content)").get() or first_visible_text(
        node, "[property='maxValue']"
    )
    value = node.css("[property='value']::attr(content)").get() or first_visible_text(node, "[property='value']")
    unit = node.css("[property='unitText']::attr(content)").get() or node.css("[property='unitText']::text").get() or ""
    unit_text = salary_unit(unit) if unit else ""
    if min_value and max_value:
        return normalize_text("$" + min_value + " to $" + max_value + (" " + unit_text if unit_text else ""))
    if value:
        cleaned_value = normalize_salary_display(value)
        if not cleaned_value.startswith("$"):
            cleaned_value = "$" + cleaned_value
        if unit_text and unit_text.casefold() not in cleaned_value.casefold():
            cleaned_value = f"{cleaned_value} {unit_text}"
        return normalize_text(cleaned_value)
    return normalize_salary_display(visible_text(node))
