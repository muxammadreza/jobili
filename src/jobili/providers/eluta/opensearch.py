from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import feedparser  # type: ignore[import-untyped]
from yarl import URL

from jobili.text import normalize_text


class OpenSearchNotice(StrEnum):
    """Eluta policy notices that are delivered as HTTP 200 RSS feeds.

    ``BLOCKED`` ("unusual volume or pattern of requests") is a verdict about the
    requesting client. ``QUERY_QUOTA`` ("Too Many Requests": a single query may be
    checked at most a few times per hour) is scoped to one (exit IP, query) pair,
    so it says nothing about the exit's suitability for other queries.
    """

    BLOCKED = "blocked"
    QUERY_QUOTA = "query_quota"


_NOTICE_TITLES = {
    "blocked": OpenSearchNotice.BLOCKED,
    "too many requests": OpenSearchNotice.QUERY_QUOTA,
}


@dataclass(frozen=True, slots=True)
class OpenSearchInspection:
    feed: Any
    version: str
    is_valid_rss: bool
    notice: OpenSearchNotice | None

    @property
    def is_blocked(self) -> bool:
        return self.notice is OpenSearchNotice.BLOCKED

    @property
    def is_query_quota(self) -> bool:
        return self.notice is OpenSearchNotice.QUERY_QUOTA


def inspect_opensearch_payload(xml_text: str) -> OpenSearchInspection:
    feed = feedparser.parse(xml_text)
    version = str(getattr(feed, "version", "") or "")
    is_valid_rss = not bool(getattr(feed, "bozo", False)) and version.startswith("rss")
    return OpenSearchInspection(
        feed=feed,
        version=version,
        is_valid_rss=is_valid_rss,
        notice=_notice_feed_kind(feed) if is_valid_rss else None,
    )


def _notice_feed_kind(feed: Any) -> OpenSearchNotice | None:
    channel_title = _text(feed.feed, "title").casefold()
    if channel_title.startswith("eluta:"):
        notice = _NOTICE_TITLES.get(channel_title.removeprefix("eluta:").strip())
        if notice is not None:
            return notice

    for entry in feed.entries:
        notice = _NOTICE_TITLES.get(_text(entry, "title").casefold())
        if notice is None:
            continue
        if _is_eluta_contact_url(_text(entry, "link")) or _is_eluta_contact_url(
            _text(entry, "id", "guid")
        ):
            return notice
    return None


def _text(source: Any, *keys: str) -> str:
    for key in keys:
        value = source.get(key) if hasattr(source, "get") else None
        if isinstance(value, str):
            text = normalize_text(value)
            if text:
                return text
        if isinstance(value, Mapping):
            for nested_key in ("value", "href"):
                nested = value.get(nested_key)
                if isinstance(nested, str):
                    text = normalize_text(nested)
                    if text:
                        return text
    return ""


def _is_eluta_contact_url(value: str) -> bool:
    if not value:
        return False
    try:
        parsed = URL(value)
    except ValueError:
        return False
    host = (parsed.host or "").casefold()
    return (host == "eluta.ca" or host.endswith(".eluta.ca")) and parsed.path.rstrip("/") == "/contact"
