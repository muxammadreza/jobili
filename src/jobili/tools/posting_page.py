"""Read a posting's job text from the page its provider links to.

Job Bank partner listings and WorkBC externally sourced jobs carry only a summary (work
arrangement, NOC, how to apply); the description lives on the linked employer, ATS, or job-board
page. This reads that page through the provider-neutral public-page path (one generic route,
native fetch first, a render only when the fetch gives no job text) and extracts the posting body.

Per host:

* ATSs whose posting page is a JavaScript form but which publish the posting as public JSON
  (Greenhouse, Lever, BambooHR) are read from that JSON.
* Oracle Recruiting Cloud candidate pages are a JavaScript app over the public
  ``recruitingCEJobRequisitionDetails`` REST resource, which is read instead.
* talent.com ``/redirect`` links are a JavaScript hop; the ``/view`` page holds the posting.
* iCIMS posting pages frame the posting; ``in_iframe=1`` is the framed document itself.
* Hosts that put every posting behind a login or a verification wall (Indeed, ZipRecruiter,
  Glassdoor, LinkedIn) are not requested at all: there is no posting to read without bypassing
  verification, which jobili never does.

A JSON resource that refuses one exit (403/429) is asked again from another route, as browse_page
does for pages; nothing here solves a challenge.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from time import perf_counter
from typing import Any, Literal

from yarl import URL

from jobili.egress.qualification import GENERIC_STATIC
from jobili.extractors.posting_text import POSTING_TEXT_MIN_CHARS, extract_posting_text, posting_html_text
from jobili.proxy import ProxyUnavailableError, RouteRequirement
from jobili.runtime import JobiliRuntime
from jobili.tools.browse_page import is_challenge_response, public_page_session
from jobili.transport.errors import HttpTransportError
from jobili.transport.models import HttpRequest

log = logging.getLogger(__name__)

PostingPageOutcome = Literal[
    "text",
    "gated_host",
    "invalid_url",
    "no_route",
    "blocked",
    "not_found",
    "no_text",
    "timeout",
    "error",
]

# Login- or verification-walled for every anonymous reader: requesting them costs time and route
# reputation and can only return a challenge.
_GATED_HOSTS = (
    "indeed.com",
    "indeed.ca",
    "ziprecruiter.com",
    "ziprecruiter.ca",
    "glassdoor.com",
    "glassdoor.ca",
    "linkedin.com",
)
# A render costs a V8 isolate and several seconds; without this much time left it cannot finish.
_MIN_RENDER_SECONDS = 6.0
_API_TIMEOUT_SECONDS = 10.0
_API_ROUTE_ATTEMPTS = 3
_API_MAX_BYTES = 2_000_000
_MAX_TEXT_CHARS = 20_000
_GREENHOUSE_HOSTS = frozenset({"boards.greenhouse.io", "job-boards.greenhouse.io"})
_GREENHOUSE_PATH_RE = re.compile(r"^/(?P<board>[\w.-]+)/jobs/(?P<job>\d+)")
_LEVER_PATH_RE = re.compile(r"^/(?P<company>[\w.-]+)/(?P<posting>[0-9a-f-]{36})")
_BAMBOOHR_PATH_RE = re.compile(r"^/(?:careers|jobs)/(?P<job>\d+)")
_ORACLE_PATH_RE = re.compile(
    r"^/hcmUI/CandidateExperience/[\w-]+/sites/(?P<site>[\w-]+)/(?:job|requisitions/preview)/(?P<job>\d+)"
)
_ICIMS_PATH_RE = re.compile(r"^/jobs/\d+/")


@dataclass(frozen=True, slots=True)
class PostingPageRead:
    text: str | None
    outcome: PostingPageOutcome
    source: Literal["api", "fetch", "render"] | None = None


@dataclass(frozen=True, slots=True)
class _AtsApi:
    url: str
    parse: Any


async def read_posting_text(runtime: JobiliRuntime, url: str, *, deadline: float) -> PostingPageRead:
    """The job text on the posting page ``url`` points to, read by loop time ``deadline``."""
    started = perf_counter()
    target = _readable_url(url)
    host = _host(target)
    if target is None:
        result = PostingPageRead(None, "invalid_url")
    elif _domain_in(host, _GATED_HOSTS):
        result = PostingPageRead(None, "gated_host")
    else:
        try:
            async with asyncio.timeout_at(deadline):
                result = await _read(runtime, target, deadline)
        except TimeoutError:
            result = PostingPageRead(None, "timeout")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("posting_page_read_error", extra={"host": host}, exc_info=True)
            result = PostingPageRead(None, "error")
    log.info(
        "posting_page_read",
        extra={
            "host": host,
            "outcome": result.outcome,
            "source": result.source,
            "chars": len(result.text or ""),
            "elapsed_ms": int((perf_counter() - started) * 1000),
        },
    )
    return result


async def _read(runtime: JobiliRuntime, target: str, deadline: float) -> PostingPageRead:
    api = _ats_api(target)
    if api is not None:
        text = await _read_ats_api(runtime, api)
        if text:
            return PostingPageRead(text, "text", "api")
    async with public_page_session(runtime, target, consumer_id="posting-page") as page:
        if page is None:
            return PostingPageRead(None, "no_route")
        fetched = await page.fetch()
        if fetched.status in {404, 410}:
            return PostingPageRead(None, "not_found")
        challenged = is_challenge_response(fetched)
        if not challenged and (text := extract_posting_text(fetched.html, base_url=fetched.final_url or target)):
            return PostingPageRead(text, "text", "fetch")
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining < _MIN_RENDER_SECONDS:
            return PostingPageRead(None, "blocked" if challenged else "no_text")
        # A JavaScript posting (Workday, Ashby, UltiPro) publishes its body only once rendered, and
        # some CDNs answer a bare HTTP client with a 403 they do not show a browser.
        rendered = await page.render(budget_seconds=remaining - 1.0)
    if is_challenge_response(rendered):
        return PostingPageRead(None, "blocked")
    if text := extract_posting_text(rendered.html, base_url=rendered.final_url or target):
        return PostingPageRead(text, "text", "render")
    return PostingPageRead(None, "no_text")


def _readable_url(url: str) -> str | None:
    try:
        parsed = URL(url.strip())
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.host:
        return None
    host = _host(str(parsed))
    if _domain_in(host, ("talent.com",)) and parsed.path.rstrip("/") == "/redirect" and parsed.query.get("id"):
        # The redirect page is a script hop to the same posting's /view page.
        return str(parsed.with_path("/view").with_query({"id": parsed.query["id"]}))
    if host.endswith(".icims.com") and _ICIMS_PATH_RE.match(parsed.path) and "in_iframe" not in parsed.query:
        return str(parsed.update_query({"in_iframe": "1"}))
    return str(parsed)


def _ats_api(target: str) -> _AtsApi | None:
    parsed = URL(target)
    host = _host(target)
    if host in _GREENHOUSE_HOSTS:
        board, job = _greenhouse_ids(parsed)
        if board and job:
            return _AtsApi(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{job}", _greenhouse_text)
    if host in {"jobs.lever.co", "jobs.eu.lever.co"} and (match := _LEVER_PATH_RE.match(parsed.path)):
        api_host = "api.eu.lever.co" if host == "jobs.eu.lever.co" else "api.lever.co"
        return _AtsApi(f"https://{api_host}/v0/postings/{match['company']}/{match['posting']}", _lever_text)
    if host.endswith(".bamboohr.com"):
        job = parsed.query.get("id") if parsed.path == "/jobs/view.php" else None
        if job is None and (match := _BAMBOOHR_PATH_RE.match(parsed.path)):
            job = match["job"]
        if job and job.isdigit():
            return _AtsApi(f"https://{host}/careers/{job}/detail", _bamboohr_text)
    if host.endswith(".oraclecloud.com") and (match := _ORACLE_PATH_RE.match(parsed.path)):
        finder = f'ById;Id="{match["job"]}",siteNumber={match["site"]}'
        query = {"expand": "all", "onlyData": "true", "finder": finder}
        api = URL.build(
            scheme="https", host=host, path="/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
        )
        return _AtsApi(str(api.with_query(query)), _oracle_text)
    return None


def _greenhouse_ids(parsed: URL) -> tuple[str | None, str | None]:
    if parsed.path.startswith("/embed/"):
        return parsed.query.get("for"), parsed.query.get("token")
    match = _GREENHOUSE_PATH_RE.match(parsed.path)
    return (match["board"], match["job"]) if match else (None, None)


async def _read_ats_api(runtime: JobiliRuntime, api: _AtsApi) -> str | None:
    requirement = RouteRequirement(consumer_id="posting-page-api", capability=GENERIC_STATIC)
    refused: set[str] = set()
    status = 0
    for _ in range(_API_ROUTE_ATTEMPTS):
        try:
            response = await runtime.http_transport.request(
                HttpRequest(
                    method="GET",
                    url=api.url,
                    headers={"Accept": "application/json"},
                    timeout_seconds=_API_TIMEOUT_SECONDS,
                    max_response_bytes=_API_MAX_BYTES,
                ),
                requirement=requirement,
                exclude_route_ids=frozenset(refused),
            )
        except (HttpTransportError, ProxyUnavailableError):
            return None
        status = response.status_code
        if status not in {403, 429}:
            break
        refused.add(response.route_id)
    log.info("posting_page_api", extra={"host": _host(api.url), "status": status, "refused_routes": len(refused)})
    if status != 200:
        return None
    try:
        payload = json.loads(response.body)
    except ValueError:
        return None
    text = api.parse(payload) if isinstance(payload, dict) else ""
    return text[:_MAX_TEXT_CHARS] if len(text) >= POSTING_TEXT_MIN_CHARS else None


def _greenhouse_text(payload: dict[str, Any]) -> str:
    return posting_html_text(_string(payload.get("content")))


def _lever_text(payload: dict[str, Any]) -> str:
    parts = [_string(payload.get("descriptionPlain")) or posting_html_text(_string(payload.get("description")))]
    for item in payload.get("lists") or ():
        if isinstance(item, dict):
            heading = _string(item.get("text"))
            body = posting_html_text(_string(item.get("content")))
            if body:
                parts.append(f"{heading}: {body}" if heading else body)
    parts.append(_string(payload.get("additionalPlain")) or posting_html_text(_string(payload.get("additional"))))
    return " ".join(part.strip() for part in parts if part and part.strip())


def _bamboohr_text(payload: dict[str, Any]) -> str:
    result = payload.get("result")
    opening = result.get("jobOpening") if isinstance(result, dict) else None
    return posting_html_text(_string(opening.get("description"))) if isinstance(opening, dict) else ""


def _oracle_text(payload: dict[str, Any]) -> str:
    items = payload.get("items")
    item = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else None
    if item is None:
        return ""
    fields = (
        "ExternalDescriptionStr",
        "ExternalResponsibilitiesStr",
        "ExternalQualificationsStr",
        "OrganizationDescriptionStr",
        "CorporateDescriptionStr",
    )
    return " ".join(text for field in fields if (text := posting_html_text(_string(item.get(field)))))


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""


def _host(url: str | None) -> str:
    if not url:
        return ""
    try:
        return (URL(url).host or "").casefold().removeprefix("www.")
    except ValueError:
        return ""


def _domain_in(host: str, domains: tuple[str, ...]) -> bool:
    return any(host == domain or host.endswith(f".{domain}") for domain in domains)
