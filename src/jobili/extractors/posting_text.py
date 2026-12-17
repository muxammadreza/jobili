"""The job text of a posting page: what the role is and what it asks for, without page chrome.

Used when a provider holds only a summary of a posting (a Job Bank partner listing, a WorkBC
externally sourced job) and the description lives on the linked employer, ATS, or job-board
page. A valid Schema.org JobPosting ``description`` is preferred, since employers, ATSs, and job
boards publish it as the canonical body; otherwise the page's main text is extracted. Block,
verification, error, and expired-posting pages are not job text, however long their chrome.
"""

from __future__ import annotations

import html as html_lib
import re
from typing import Any

from trafilatura import extract as extract_main_text

from jobili.extractors.html import extract_description_text, html_fragment_text
from jobili.extractors.structured_data import extract_job_postings
from jobili.text import normalize_text

# Below this a "description" is a heading, a teaser, or a cookie banner rather than a job body.
POSTING_TEXT_MIN_CHARS = 400
# A page this short that says one of these is the message, not a posting that mentions it.
_NOTICE_PAGE_MAX_CHARS = 2_000
_NOTICE_RE = re.compile(
    r"request (?:was )?blocked|access denied|security service|additional verification|verify (?:that )?you are"
    r"|are you a robot|redirecting to login|requires? cookies|enable (?:javascript|cookies)"
    r"|an error occur+ed|page (?:was )?not found|no longer (?:available|accepting|active)"
    r"|(?:posting|job|position) (?:has )?(?:expired|closed)|job is closed",
    re.IGNORECASE,
)
_TABLE_PIPES_RE = re.compile(r"(?:\|\s*){2,}")


def extract_posting_text(html: str, *, base_url: str | None = None, max_chars: int = 20_000) -> str | None:
    """The posting's job text, or None when the page has no substantive body."""
    if not html or "%PDF-" in html[:2_000]:
        # A linked PDF (the native fetch body, or the viewer a render wraps it in) is a binary.
        return None
    for candidate in (_structured_description(html, base_url), _main_text(html)):
        if candidate and len(candidate) >= POSTING_TEXT_MIN_CHARS and not _is_unreadable(candidate):
            return candidate[:max_chars]
    return None


def posting_html_text(fragment: str | None) -> str:
    """Plain text of a posting body published as an HTML fragment (possibly entity-escaped)."""
    if not fragment:
        return ""
    for _ in range(3):
        # Feeds and ATS APIs often escape twice or three times: the markup arrives as entities.
        if "&lt;" not in fragment and "&amp;lt;" not in fragment:
            break
        fragment = html_lib.unescape(fragment)
    if "<" not in fragment:
        return _clean(fragment)
    # Trafilatura drops short list items and headings in some fragments; the longer reading wins.
    return _clean(max(extract_description_text(fragment), html_fragment_text(fragment), key=len))


def _is_unreadable(text: str) -> bool:
    if text.startswith("%PDF-"):
        return True
    return len(text) < _NOTICE_PAGE_MAX_CHARS and _NOTICE_RE.search(text) is not None


def _structured_description(html: str, base_url: str | None) -> str | None:
    try:
        postings = extract_job_postings(html, base_url=base_url)
    except Exception:  # malformed embedded data is common; fall back to main text
        return None
    best = ""
    for posting in postings:
        text = _description_value(posting)
        if len(text) > len(best):
            best = text
    return best or None


def _description_value(posting: dict[str, Any]) -> str:
    raw = posting.get("description")
    if isinstance(raw, list):
        raw = " ".join(item for item in raw if isinstance(item, str))
    if not isinstance(raw, str):
        return ""
    return posting_html_text(raw)


def _main_text(html: str) -> str | None:
    extracted = extract_main_text(
        html,
        output_format="txt",
        include_comments=False,
        include_tables=True,
        favor_precision=True,
    )
    return _clean(extracted) if extracted else None


def _clean(text: str) -> str:
    # Layout tables come out as runs of empty cells ("| | |"); keep one separator.
    if "&" in text:
        # Plain text extracted from an escaped body can still carry entities ("M&amp;P").
        text = html_lib.unescape(text)
    return normalize_text(_TABLE_PIPES_RE.sub("| ", normalize_text(text))).strip("| ")
