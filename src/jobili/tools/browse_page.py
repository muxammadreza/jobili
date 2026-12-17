from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Literal, cast
from urllib.parse import urlsplit

import anyio
from fastmcp import Context
from fastmcp.dependencies import CurrentContext, Depends
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult, tool
from parsel import Selector
from pydantic import Field

from jobili.browser.protocol import BrowserResponse
from jobili.config import settings
from jobili.egress.qualification import GENERIC_STATIC
from jobili.lifecycle import get_app_runtime
from jobili.proxy import BoundRoute, ProxyLease, ProxyUnavailableError, RouteCapability, RouteRequirement
from jobili.retrieval.protocol import RouteSessionSource
from jobili.runtime import JobiliRuntime
from jobili.tool_descriptors import READ_ONLY_OPEN_WORLD_ANNOTATIONS

_MAX_CHARS = 400_000
# Pages are rendered one V8 isolate each; several agents may browse at once, so cap the
# renders this tool runs concurrently instead of letting them fill the shared cold limiter.
_RENDER_SLOTS = anyio.CapacityLimiter(settings.jobili_browse_page_concurrency)
_PREFERRED_SOURCES = ("nord", "nord_socks", "warp", "manual", "tor", "public")
_CHALLENGE_VERDICTS = frozenset({"challenge", "challenge-incomplete", "edge-block", "sensor-fail"})
# The engine's render verdict rule, applied to fetched HTML: fewer characters of
# visible text outside site chrome than this is a shell (an app that renders with
# JavaScript, or only menus and a footer), not a readable page. Matches BrowserOxide's
# CONTENT_TEXT_MIN_CHARS.
_CONTENT_TEXT_MIN_CHARS = 500
_CONTENT_TEXT_XPATH = (
    "//body//text()[not(ancestor::script or ancestor::style or ancestor::noscript or ancestor::template"
    " or ancestor::nav or ancestor::aside or ancestor::*[@hidden or @aria-hidden='true']"
    " or ancestor::*[@role='navigation' or @role='banner' or @role='contentinfo' or @role='complementary'"
    " or @role='menu' or @role='menubar' or @role='search']"
    " or ancestor::header[not(ancestor::main or ancestor::article)]"
    " or ancestor::footer[not(ancestor::main or ancestor::article)])]"
)


@tool(
    name="browse_page",
    title="Browse a web page",
    description=(
        "Read a public HTTP or HTTPS page through a configured egress route. Render mode runs BrowserOxide; "
        "fetch mode uses its route-affine native HTTP client without JavaScript."
    ),
    annotations=READ_ONLY_OPEN_WORLD_ANNOTATIONS,
)
async def browse_page(
    url: Annotated[str, Field(min_length=1, description="Public http or https URL to read.")],
    mode: Literal["render", "fetch"] = "render",
    format: Literal["text", "html", "both"] = "text",
    max_chars: Annotated[int, Field(ge=1, le=_MAX_CHARS)] = 60_000,
    selector: Annotated[str | None, Field(description="CSS selector whose text is returned in selected_text.")] = None,
    ctx: Context = CurrentContext(),
    runtime: JobiliRuntime = Depends(get_app_runtime),
) -> ToolResult:
    safe_url = await _validate_public_url(url)
    if selector and mode != "render":
        raise ToolError("selector is supported only in render mode.")
    started = time.perf_counter()
    attempted_route_ids: set[str] = set()
    attempted_exit_ips: set[str] = set()
    last_response: BrowserResponse | None = None
    last_route_kind = "unknown"
    last_error: Exception | None = None
    attempts = 0

    # Like provider calls (JobiliRuntime.wait_for_provider_routes): ask the qualification
    # runtime to probe routes for this capability and wait until one qualifies. On a fresh
    # start nothing has qualified for generic browsing yet, and bind() fails fast then.
    capability = _available_browser_capability(runtime)
    runtime.qualification_runtime.notify_capability_changed(capability)
    try:
        await asyncio.wait_for(
            runtime.proxy_pool.wait_for_capability(capability),
            timeout=settings.jobili_browse_page_budget_s,
        )
    except TimeoutError as exc:
        raise ToolError("No qualified browser egress route became available in time.") from exc

    for attempt_number in range(2):
        requirement = RouteRequirement(
            consumer_id="browse-page",
            capability=capability,
            # A full page render pulls every subresource through the route; free public
            # proxies make that take minutes, so they are only the last resort.
            preferred_sources=_PREFERRED_SOURCES,
            apply_exit_spacing=False,
        )
        try:
            route = await runtime.egress_router.bind(
                requirement,
                f"browse:{attempt_number}:{safe_url}",
                exclude_route_ids=frozenset(attempted_route_ids),
                exclude_exit_ips=frozenset(attempted_exit_ips),
                wait_for_capacity=True,
            )
        except ProxyUnavailableError as exc:
            if attempts == 0:
                raise ToolError("No qualified browser egress route is available.") from exc
            break

        endpoint = route.endpoint
        attempted_route_ids.add(endpoint.id)
        if endpoint.observed_exit_ip:
            attempted_exit_ips.add(endpoint.observed_exit_ip)
        attempts += 1
        lease = None
        try:
            lease = await runtime.proxy_pool.lease_request(route, requirement=requirement)
            if mode == "render":
                async with _RENDER_SLOTS:
                    response = await runtime.browser.navigate_response(
                        safe_url,
                        session_key="browse_page",
                        route=endpoint,
                        max_iterations=settings.jobili_browser_oxide_max_iterations,
                        attempt_budget_seconds=settings.jobili_browse_page_budget_s,
                        selector=selector,
                    )
            else:
                async with page_fetch_sessions(runtime).route_session(endpoint) as session:
                    response = await session.fetch_response(safe_url)
                response = _response_with_http_classification(response)

            last_response = response
            last_route_kind = endpoint.source
            # A block on one site says nothing about the route for other consumers, so the
            # shared static capability is not cooled down. A challenge page is site-wide
            # (another exit gets the same one), so only an HTTP-level refusal is retried.
            if _should_retry_response(response) and attempt_number == 0:
                continue
            break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            last_error = exc
            if lease is not None:
                await lease.mark_failure()
            if attempt_number == 1:
                break
        finally:
            if lease is not None:
                await lease.release()
            await route.release()

    if last_response is None:
        if last_error is not None:
            raise RuntimeError("Page retrieval failed after retrying on another route.") from last_error
        raise ToolError("No qualified browser egress route is available.")

    output, truncated = _format_output(
        safe_url,
        last_response,
        mode=mode,
        format=format,
        max_chars=max_chars,
        route_kind=last_route_kind,
        attempts=attempts,
        elapsed_ms=round((time.perf_counter() - started) * 1000),
        selector=selector,
    )
    output["truncated"] = truncated
    await ctx.info(
        f"browse_page.done verdict={last_response.verdict or 'unknown'} attempts={attempts}",
        extra={"request_id": ctx.request_id, "attempts": attempts, "is_challenge": output["is_challenge"]},
    )
    summary = f"Read page ({output['verdict'] or 'no verdict'}); {attempts} route attempt(s)."
    return ToolResult(content=summary, structured_content=output)


def _available_browser_capability(runtime: JobiliRuntime) -> RouteCapability:
    # Egress for arbitrary pages only needs a working route, which the boot-time static probe
    # already establishes. Qualifying routes with a full browser render (one V8 isolate per
    # route, in batches, re-run on a timer) is what drove jobili to tens of GB of memory.
    del runtime
    return GENERIC_STATIC


async def _validate_public_url(url: str) -> str:
    try:
        parsed = urlsplit(url.strip())
        host = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ToolError("Pass a valid public http or https URL.") from exc
    if parsed.scheme.lower() not in {"http", "https"} or not host or parsed.username or parsed.password:
        raise ToolError("Only public http and https URLs are supported.")
    hostname = host.rstrip(".").lower()
    if hostname == "localhost" or hostname.endswith((".localhost", ".local", ".internal")):
        raise ToolError("Private and local hostnames are not allowed.")
    try:
        literal = ipaddress.ip_address(hostname)
    except ValueError:
        literal = None
    if literal is not None:
        if _is_forbidden_ip(literal):
            raise ToolError("Private and reserved IP addresses are not allowed.")
        raise ToolError("IP literal hosts are not allowed; use a public hostname.")
    try:
        records = await asyncio.to_thread(
            socket.getaddrinfo,
            hostname,
            port if port is not None else (443 if parsed.scheme.lower() == "https" else 80),
            0,
            socket.SOCK_STREAM,
        )
    except OSError as exc:
        raise ToolError("The URL hostname could not be resolved.") from exc
    addresses = {record[4][0] for record in records}
    if not addresses or any(_is_forbidden_ip(ipaddress.ip_address(address)) for address in addresses):
        raise ToolError("Private, local, or reserved network destinations are not allowed.")
    return parsed.geturl()


def _is_forbidden_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


def _response_with_http_classification(response: BrowserResponse) -> BrowserResponse:
    challenge = response.status in {403, 429}
    verdict = ""
    if challenge:
        verdict = "challenge"
    elif response.status in {404, 410}:
        verdict = "not-found"
    elif response.status and response.status < 400:
        if not response.html.lstrip().startswith("<"):
            # JSON or text is the content itself; the HTML content rule does not apply.
            verdict = "pass" if response.html.strip() else "render-incomplete"
        else:
            verdict = "pass" if _content_text_len(response.html) >= _CONTENT_TEXT_MIN_CHARS else "thin-shell"
    return BrowserResponse(
        url=response.url,
        final_url=response.final_url,
        html=response.html,
        text=_html_text(response.html),
        title=_html_title(response.html),
        verdict=verdict,
        is_challenge=challenge,
        duration_ms=response.duration_ms,
        status=response.status,
        strategy=response.strategy,
    )


def _html_text(html: str) -> str:
    value = Selector(text=html).xpath("string(//body)").get() or Selector(text=html).xpath("string(.)").get() or ""
    return " ".join(value.split())


def _content_text_len(html: str) -> int:
    texts = Selector(text=html).xpath(_CONTENT_TEXT_XPATH).getall() if html else []
    return sum(len(word) + 1 for text in texts for word in text.split())


def _html_title(html: str) -> str:
    return " ".join((Selector(text=html).xpath("string(//title)").get() or "").split())


def _should_retry_response(response: BrowserResponse) -> bool:
    return not response.is_challenge and response.status in {403, 429}


def _is_challenge(response: BrowserResponse) -> bool:
    verdict = response.verdict.lower().replace("_", "-")
    return response.is_challenge or response.status in {403, 429} or verdict in _CHALLENGE_VERDICTS


def _format_output(
    url: str,
    response: BrowserResponse,
    *,
    mode: Literal["render", "fetch"],
    format: Literal["text", "html", "both"],
    max_chars: int,
    route_kind: str,
    attempts: int,
    elapsed_ms: int,
    selector: str | None,
) -> tuple[dict[str, object], bool]:
    text_value = response.text or (_html_text(response.html) if mode == "fetch" else "")
    values: dict[str, object] = {
        "final_url": response.final_url or url,
        "status": response.status,
        "title": response.title or (_html_title(response.html) if mode == "fetch" else ""),
        "verdict": response.verdict,
        "is_challenge": _is_challenge(response),
        "route_kind": route_kind,
        "attempts": attempts,
        "elapsed_ms": elapsed_ms,
    }
    truncated = False
    if format in {"text", "both"}:
        values["text"], did_truncate = _truncate(text_value, max_chars)
        truncated |= did_truncate
    if format in {"html", "both"}:
        values["html"], did_truncate = _truncate(response.html, max_chars)
        truncated |= did_truncate
    if mode == "render" and selector is not None:
        values["selected_text"], did_truncate = _truncate(response.selected_text or "", max_chars)
        truncated |= did_truncate
    return values, truncated


def _truncate(value: str, max_chars: int) -> tuple[str, bool]:
    return value[:max_chars], len(value) > max_chars


def page_fetch_sessions(runtime: object) -> RouteSessionSource:
    """Who serves fetch mode (and the posting-page fetch): HTTP route sessions or BrowserOxide's.

    Rendering always stays BrowserOxide. ``JOBILI_PAGE_FETCH_RETRIEVAL=browser`` (or a runtime
    without HTTP sessions) keeps the BrowserOxide native fetch.
    """
    plan = getattr(runtime, "retrieval_plan", None)
    sessions = getattr(runtime, "http_sessions", None)
    if sessions is not None and getattr(plan, "page_fetch", "browser") == "http":
        return cast(RouteSessionSource, sessions)
    return cast(RouteSessionSource, runtime.browser)  # type: ignore[attr-defined]


class PublicPageSession:
    """One bound generic route for reading a public page: the native fetch, then a render if needed."""

    def __init__(self, runtime: JobiliRuntime, url: str, route: BoundRoute) -> None:
        self._runtime = runtime
        self.url = url
        self._route = route

    async def fetch(self) -> BrowserResponse:
        """The page through the route's native HTTP client, classified like ``browse_page`` fetch mode."""
        async with page_fetch_sessions(self._runtime).route_session(self._route.endpoint) as session:
            return _response_with_http_classification(await session.fetch_response(self.url))

    async def render(self, *, budget_seconds: float) -> BrowserResponse:
        """The page rendered by BrowserOxide, under the shared browse_page render slots."""
        async with _RENDER_SLOTS:
            return await self._runtime.browser.navigate_response(
                self.url,
                session_key="employer_page",
                route=self._route.endpoint,
                max_iterations=settings.jobili_browser_oxide_max_iterations,
                attempt_budget_seconds=max(min(budget_seconds, settings.jobili_browse_page_budget_s), 1.0),
            )


@asynccontextmanager
async def public_page_session(
    runtime: JobiliRuntime,
    url: str,
    *,
    consumer_id: str = "employer-page",
) -> AsyncIterator[PublicPageSession | None]:
    """Bind a generic route for a public page; yields None when the URL or every route is unusable.

    The same provider-neutral path as ``browse_page``: validated public URL, a generic route from the
    one egress router, a request lease, and render slots shared with the tool. A failure inside the
    block marks the lease failed. Nothing here bypasses verification; the caller bounds the time.
    """
    try:
        safe_url = await _validate_public_url(url)
    except ToolError:
        yield None
        return
    requirement = RouteRequirement(
        consumer_id=consumer_id,
        capability=_available_browser_capability(runtime),
        preferred_sources=_PREFERRED_SOURCES,
        apply_exit_spacing=False,
    )
    try:
        route = await runtime.egress_router.bind(requirement, f"{consumer_id}:{safe_url}", wait_for_capacity=True)
    except ProxyUnavailableError:
        yield None
        return
    lease: ProxyLease | None = None
    try:
        lease = await runtime.proxy_pool.lease_request(route, requirement=requirement)
        yield PublicPageSession(runtime, safe_url, route)
    except asyncio.CancelledError:
        raise
    except Exception:
        if lease is not None:
            await lease.mark_failure()
        raise
    finally:
        if lease is not None:
            await lease.release()
        await route.release()


def is_challenge_response(response: BrowserResponse) -> bool:
    """A verification challenge, edge block, or 403/429: the page withheld, not missing."""
    return _is_challenge(response)
