from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, time

import dateparser

from jobili.text import normalize_text


def parse_known_date_formats(value: str | None, formats: Sequence[str]) -> date | None:
    text = normalize_text(value)
    if not text:
        return None
    for fmt in formats:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def parse_relative_posted_date(value: str | None, *, today: date | None = None) -> date | None:
    text = normalize_text(value).casefold()
    if not text:
        return None
    current_date = today or date.today()
    if "30+" in text or "over 30" in text:
        return None
    if text == "just posted" or text.startswith("just posted "):
        return current_date
    if not (
        text in {"today", "posted today", "yesterday", "posted yesterday"}
        or " ago" in text
    ):
        return None
    return parse_human_date(_strip_posted_prefix(text), today=current_date)


def parse_human_date(value: str | None, *, today: date | None = None) -> date | None:
    text_value = normalize_text(value)
    if not text_value:
        return None
    relative_base = datetime.combine(today or date.today(), time.min)
    parsed = dateparser.parse(
        text_value,
        languages=["en"],
        settings={
            "RELATIVE_BASE": relative_base,
            "PREFER_DATES_FROM": "past",
            "NORMALIZE": True,
        },
    )
    return parsed.date() if parsed is not None else None


def _strip_posted_prefix(value: str) -> str:
    text = normalize_text(value)
    lowered = text.casefold()
    for prefix in ("posted on ", "date posted ", "posted "):
        if lowered.startswith(prefix):
            return text[len(prefix) :]
    return text


def parse_iso_date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    raw = normalize_text(value if isinstance(value, str) else None)
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(raw).date()
    except ValueError:
        pass
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None
