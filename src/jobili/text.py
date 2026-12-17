from __future__ import annotations

import re

WHITESPACE_RE = re.compile(r"\s+")


def normalize_text(value: str | None) -> str:
    if not value:
        return ""
    return WHITESPACE_RE.sub(" ", value).strip()


def strip_job_page_chrome(value: str | None) -> str:
    text = normalize_text(value)
    if not text:
        return ""
    marker = "Featured Article"
    idx = text.lower().find(marker.lower())
    if idx >= 0:
        text = text[:idx]
    for token in ("Read the Full Story", "Go to article", "Show more", "▼", "‹", "›"):
        text = text.replace(token, " ")
    return normalize_text(text)
