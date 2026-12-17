from __future__ import annotations

import re
import secrets

from yarl import URL

from jobili.geo import COUNTRYWIDE_LOCATIONS
from jobili.text import normalize_text

from .constants import DETAIL_JOB_ID_RE, ELUTA_BASE_URL, JOB_ID_RE, OPENSEARCH_URL


def guid_to_job_id(guid: str) -> str | None:
    normalized = guid.strip().lower()
    return normalized if JOB_ID_RE.fullmatch(normalized) else None


def job_id_from_detail_url(url: str) -> str | None:
    match = DETAIL_JOB_ID_RE.search(URL(url).path)
    return match.group(1) if match else None


def slug_from_url(url: str) -> str | None:
    match = re.search(r"/spl/([^/]+)", URL(url).path)
    return match.group(1) if match else None


def absolute_eluta_url(url: str) -> str:
    return str(URL(ELUTA_BASE_URL).join(URL(url.strip())))


def to_ajax_detail_url(url: str) -> str:
    return str(URL(absolute_eluta_url(url)).update_query({"ajax": "1"}))


def shared_cache_miss_url(url: str) -> str:
    """Return ``url`` with a one-off query parameter, so Eluta's shared Squid cache cannot answer it.

    Eluta's detail and ``/direct/i`` responses are ``Cache-Control: public, max-age=14400`` and
    its Squid front answers a cached copy to every client, including an exit that the origin is
    sending to ``/sandbox``. A qualification probe must hear the origin's verdict on its exit; a
    cached answer "qualifies" a gated exit, whose first uncached serving request is then
    sandboxed. Eluta ignores the extra parameter.
    """
    return str(URL(url).update_query({"_jq": secrets.token_hex(8)}))


def provider_apply_url(provider_job_id: str) -> str:
    return str(URL(f"{ELUTA_BASE_URL}/direct/i").with_query({"i": provider_job_id, "imo": "12"}))


def external_applicant_url(url: str) -> str | None:
    """Return a validated applicant URL only after the request has left Eluta."""
    try:
        parsed = URL(url)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.host:
        return None
    host = parsed.host.casefold()
    if host == "eluta.ca" or host.endswith(".eluta.ca"):
        return None
    return str(parsed)


def normalize_search_query(query: str, *, sort: str = "relevance", title_only: bool = False) -> str:
    """Translate provider-neutral options into Eluta's native query operators.

    Eluta matches double-quoted phrases against the full posting text, restricts matching to
    the title with ``title:"..."`` (all words in the title), and orders newest-first with
    ``sort:post``.
    """
    text = normalize_text(query)
    if title_only:
        plain = normalize_text(text.replace('"', " "))
        text = f'title:"{plain}"' if plain else text
    if sort == "newest":
        text = f"{text} sort:post" if text else "sort:post"
    return text


def normalize_search_location(location: str | None) -> str | None:
    if not location:
        return None
    value = normalize_text(location).strip().strip(",")
    if not value or value.casefold() in COUNTRYWIDE_LOCATIONS:
        return None
    return value


def build_opensearch_url(
    query: str,
    location: str | None,
    page: int,
    *,
    sort: str = "relevance",
    title_only: bool = False,
) -> str:
    params = {"q": normalize_search_query(query, sort=sort, title_only=title_only), "pg": str(page), "imo": "4"}
    clean_location = normalize_search_location(location)
    if clean_location:
        params["l"] = clean_location
    return str(URL(OPENSEARCH_URL).with_query(params))


def detail_url_from_provider_job_id(provider_job_id: str) -> str | None:
    if "/spl/" in provider_job_id:
        return absolute_eluta_url(provider_job_id)
    if DETAIL_JOB_ID_RE.search(provider_job_id):
        return str(URL(f"{ELUTA_BASE_URL}/spl/{provider_job_id}"))
    return None
