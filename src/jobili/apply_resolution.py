"""Provider-neutral resolution of tracking/redirect apply URLs.

Providers hand back whatever the posting names as its application link. Some of those are
tracking hops (URL shorteners, ad-network click trackers) that only exist to issue an HTTP
redirect to the real employer/ATS page. This module follows *those* contracts, and nothing
else:

* a destination embedded in the query string of a known redirector is decoded locally (no
  network request);
* a known HTTP-redirect tracker is followed hop by hop with ``follow_redirects=False`` through
  the proxy pool (``generic/static``), stopping as soon as a hop leaves the tracker set, so the
  employer site itself is never fetched;
* a known *verification-gated* aggregator click page (ZipRecruiter ``/kn/``, Talent.com
  ``/redirect``, Indeed ``/rc/clk`` ...) only reveals its destination after client-side bot
  inference or a CAPTCHA. jobili does not attempt verification bypasses
  (``browser/AGENTS.md``), so these are never fetched; the URL is kept and labelled with the
  aggregator it belongs to.

Resolution never fails a job detail: any error, timeout, or ambiguous outcome keeps the
original URL. Scraping "the first external anchor" of a page is deliberately not done.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal, Protocol
from urllib.parse import unquote

from cachetools import TTLCache
from yarl import URL

from jobili.egress.qualification import GENERIC_STATIC
from jobili.proxy import ProxyUnavailableError, RouteRequirement
from jobili.transport.errors import HttpTransportError
from jobili.transport.models import HttpRequest, HttpResponse

log = logging.getLogger(__name__)

ApplyResolutionOutcome = Literal["direct", "embedded", "resolved", "gated", "unresolved", "failed"]

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_EMBEDDED_DESTINATION_PARAMS = (
    "url",
    "u",
    "dest",
    "destination",
    "dest_url",
    "target",
    "targeturl",
    "redirect",
    "redirect_url",
    "redirect_uri",
    "redirecturl",
    "to",
    "goto",
    "link",
    "out",
)
_META_REFRESH_RE = re.compile(
    r"""<meta[^>]+http-equiv\s*=\s*["']?refresh["']?[^>]*content\s*=\s*["']\s*(\d+)\s*;\s*url\s*=\s*([^"'>]+)""",
    re.IGNORECASE,
)

# Hosts whose only job is an HTTP redirect (shorteners, ad-network click trackers). A hop is
# followed only while the request stays inside this set.
_HTTP_REDIRECT_HOSTS = frozenset(
    {
        "bit.ly",
        "bitly.com",
        "buff.ly",
        "click.appcast.io",
        "clickcast.io",
        "cutt.ly",
        "grnh.se",
        "is.gd",
        "j.mp",
        "lnkd.in",
        "ow.ly",
        "rb.gy",
        "rebrand.ly",
        "shorturl.at",
        "smrtr.io",
        "t.co",
        "t.ly",
        "tinyurl.com",
        "trib.al",
    }
)
_HTTP_REDIRECT_HOST_SUFFIXES = (".appcast.io", ".joveo.com", ".jobg8.com")
_HTTP_REDIRECT_PATH_RE = re.compile(r"^/(?:r|redirect|redir|click|clk|track|out|away|go|link)(?:/|$)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class _Aggregator:
    name: str
    domains: tuple[str, ...]
    gated_path: re.Pattern[str] | None = None


# Job aggregators whose click pages gate the destination behind client-side bot inference,
# a CAPTCHA, or a JS-only redirect. They are labelled, never fetched.
_AGGREGATORS = (
    _Aggregator("ZipRecruiter", ("ziprecruiter.com", "ziprecruiter.ca"), re.compile(r"^/(?:kn|c|k|clk|ekm)/", re.I)),
    _Aggregator(
        "Talent.com", ("talent.com", "neuvoo.com", "neuvoo.ca"), re.compile(r"^/(?:[a-z]{2}/)?redirect\b", re.I)
    ),
    _Aggregator(
        "Indeed", ("indeed.com", "indeed.ca"), re.compile(r"^/(?:rc/clk|pagead/clk|applystart|viewjob)\b", re.I)
    ),
    _Aggregator("Jooble", ("jooble.org", "jooble.com"), re.compile(r"^/(?:desc|away)/", re.I)),
    _Aggregator("Adzuna", ("adzuna.ca", "adzuna.com"), re.compile(r"^/(?:land|details)/", re.I)),
    _Aggregator("Careerjet", ("careerjet.ca", "careerjet.com"), re.compile(r"^/jobad/", re.I)),
    _Aggregator("SimplyHired", ("simplyhired.ca", "simplyhired.com"), re.compile(r"^/(?:job|redirect)/", re.I)),
    _Aggregator("Glassdoor", ("glassdoor.ca", "glassdoor.com"), re.compile(r"^/partner/", re.I)),
    _Aggregator("LinkedIn", ("linkedin.com",)),
    _Aggregator("Monster", ("monster.ca", "monster.com")),
    _Aggregator("Workopolis", ("workopolis.com",)),
    _Aggregator("Jobillico", ("jobillico.com",)),
    _Aggregator("CivicJobs", ("civicjobs.ca",)),
)


class _Transport(Protocol):
    async def request(
        self,
        request: HttpRequest,
        *,
        requirement: RouteRequirement,
        session_key: str | None = None,
    ) -> HttpResponse: ...


@dataclass(frozen=True, slots=True)
class ApplyUrlResolution:
    original_url: str
    url: str
    outcome: ApplyResolutionOutcome
    hops: int = 0
    aggregator: str | None = None

    @property
    def changed(self) -> bool:
        return self.url != self.original_url


def _host(url: URL) -> str:
    return (url.host or "").casefold().removeprefix("www.")


def _domain_matches(host: str, domains: Iterable[str]) -> bool:
    return any(host == domain or host.endswith(f".{domain}") for domain in domains)


def aggregator_for_url(value: str | None) -> str | None:
    """Return the aggregator display name an apply URL belongs to, if it is a known one."""
    parsed = _parse_http_url(value)
    if parsed is None:
        return None
    host = _host(parsed)
    for aggregator in _AGGREGATORS:
        if _domain_matches(host, aggregator.domains):
            return aggregator.name
    return None


def _gated_aggregator(url: URL) -> str | None:
    host = _host(url)
    for aggregator in _AGGREGATORS:
        if (
            aggregator.gated_path is not None
            and _domain_matches(host, aggregator.domains)
            and aggregator.gated_path.search(url.path)
        ):
            return aggregator.name
    return None


def _is_http_redirect_hop(url: URL) -> bool:
    host = _host(url)
    return host in _HTTP_REDIRECT_HOSTS or host.endswith(_HTTP_REDIRECT_HOST_SUFFIXES)


def _parse_http_url(value: str | None) -> URL | None:
    if not value:
        return None
    try:
        parsed = URL(value.strip())
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.host:
        return None
    return parsed


def _embedded_destination(url: URL) -> URL | None:
    """Decode ``?url=https://employer/...`` style destinations without any request."""
    if not (_is_http_redirect_hop(url) or _HTTP_REDIRECT_PATH_RE.search(url.path) or _gated_aggregator(url)):
        return None
    lowered = {key.casefold(): value for key, value in url.query.items()}
    for name in _EMBEDDED_DESTINATION_PARAMS:
        raw = lowered.get(name)
        if not raw:
            continue
        for candidate in (raw, unquote(raw)):
            destination = _parse_http_url(candidate)
            if destination is not None and _host(destination) != _host(url):
                return destination
    return None


class ApplyUrlResolver:
    """Resolve tracking hops to the final applicant URL; keep the original on any doubt."""

    def __init__(
        self,
        transport: _Transport | None,
        *,
        max_hops: int = 5,
        hop_timeout_seconds: float = 4.0,
        total_budget_seconds: float = 8.0,
        cache_ttl_seconds: float = 6 * 3600.0,
        cache_maxsize: int = 4096,
        excluded_hosts: Iterable[str] = (),
    ) -> None:
        self._transport = transport
        self._max_hops = max(max_hops, 1)
        self._hop_timeout_seconds = hop_timeout_seconds
        self._total_budget_seconds = total_budget_seconds
        self._excluded_hosts = frozenset(host.casefold() for host in excluded_hosts)
        self._cache: TTLCache[str, ApplyUrlResolution] = TTLCache(maxsize=cache_maxsize, ttl=cache_ttl_seconds)
        self._inflight: dict[str, asyncio.Future[ApplyUrlResolution]] = {}
        self._requirement = RouteRequirement(consumer_id="apply-url-resolution", capability=GENERIC_STATIC)
        self.counts: dict[str, int] = {}

    async def resolve(self, url: str | None) -> ApplyUrlResolution | None:
        parsed = _parse_http_url(url)
        if url is None or parsed is None:
            return None
        cached = self._cache.get(url)
        if cached is not None:
            return cached
        pending = self._inflight.get(url)
        if pending is not None:
            return await asyncio.shield(pending)
        future: asyncio.Future[ApplyUrlResolution] = asyncio.get_running_loop().create_future()
        self._inflight[url] = future
        try:
            result = await self._resolve_uncached(url, parsed)
        except asyncio.CancelledError:
            future.cancel()
            raise
        except Exception:
            log.warning("apply_url_resolution_error", extra={"host": _host(parsed)}, exc_info=True)
            result = ApplyUrlResolution(url, url, "failed", aggregator=aggregator_for_url(url))
        finally:
            self._inflight.pop(url, None)
        if not future.done():
            future.set_result(result)
        if result.outcome != "failed":
            self._cache[url] = result
        self.counts[result.outcome] = self.counts.get(result.outcome, 0) + 1
        log.log(
            logging.DEBUG if result.outcome == "direct" else logging.INFO,
            "apply_url_resolution",
            extra={
                "outcome": result.outcome,
                "hops": result.hops,
                "from_host": _host(parsed),
                "to_host": _host(URL(result.url)),
                "aggregator": result.aggregator,
            },
        )
        return result

    async def _resolve_uncached(self, url: str, parsed: URL) -> ApplyUrlResolution:
        embedded = _embedded_destination(parsed)
        if embedded is not None and self._acceptable_final(embedded):
            return ApplyUrlResolution(url, str(embedded), "embedded", aggregator=aggregator_for_url(str(embedded)))
        if gated := _gated_aggregator(parsed):
            return ApplyUrlResolution(url, url, "gated", aggregator=gated)
        if not _is_http_redirect_hop(parsed) or self._transport is None:
            return ApplyUrlResolution(url, url, "direct", aggregator=aggregator_for_url(url))
        try:
            async with asyncio.timeout(self._total_budget_seconds):
                return await self._follow(url, parsed)
        except TimeoutError:
            return ApplyUrlResolution(url, url, "failed", aggregator=aggregator_for_url(url))

    async def _follow(self, url: str, parsed: URL) -> ApplyUrlResolution:
        current = parsed
        hops = 0
        while hops < self._max_hops:
            assert self._transport is not None
            try:
                response = await self._transport.request(
                    HttpRequest(
                        method="GET",
                        url=str(current),
                        headers={"Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"},
                        follow_redirects=False,
                        timeout_seconds=self._hop_timeout_seconds,
                        max_response_bytes=256_000,
                    ),
                    requirement=self._requirement,
                )
            except (HttpTransportError, ProxyUnavailableError):
                return ApplyUrlResolution(url, url, "failed", hops=hops, aggregator=aggregator_for_url(url))
            hops += 1
            next_url = self._next_hop(current, response)
            if next_url is None:
                break
            embedded = _embedded_destination(next_url)
            if embedded is not None:
                next_url = embedded
            current = next_url
            if gated := _gated_aggregator(current):
                # The chain ends on a verification-gated aggregator click page: the aggregator
                # URL is the most specific honest answer.
                return ApplyUrlResolution(url, str(current), "gated", hops=hops, aggregator=gated)
            if not _is_http_redirect_hop(current):
                if not self._acceptable_final(current):
                    return ApplyUrlResolution(url, url, "unresolved", hops=hops, aggregator=aggregator_for_url(url))
                return ApplyUrlResolution(
                    url, str(current), "resolved", hops=hops, aggregator=aggregator_for_url(str(current))
                )
        return ApplyUrlResolution(url, url, "unresolved", hops=hops, aggregator=aggregator_for_url(url))

    @staticmethod
    def _next_hop(current: URL, response: HttpResponse) -> URL | None:
        location: str | None = None
        if response.status_code in _REDIRECT_STATUSES:
            location = {key.casefold(): value for key, value in response.headers.items()}.get("location")
        elif response.status_code == 200 and "html" in (response.content_type or "").casefold():
            match = _META_REFRESH_RE.search(response.text()[:65_536])
            if match is not None and int(match.group(1)) <= 1:
                location = match.group(2).strip()
        if not location:
            return None
        try:
            target = current.join(URL(location.strip()))
        except ValueError:
            return None
        return target if target.scheme in {"http", "https"} and target.host else None

    def _acceptable_final(self, url: URL) -> bool:
        host = _host(url)
        return bool(host) and not _domain_matches(host, self._excluded_hosts)

    def metrics(self) -> dict[str, int]:
        return {f"apply_resolution_{key}": value for key, value in sorted(self.counts.items())}
