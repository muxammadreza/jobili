# Jobili

Jobili is a provider-neutral Canadian job search MCP server built with Python 3.13, FastMCP 3.x, native BrowserOxide Python bindings, and a local JSON store backed by `async-tinydb`.

The public MCP surface stays provider-neutral. Provider-specific parsing, browser diagnostics, raw upstream URLs, proxy routing, and persisted cache metadata remain internal.

### Search cache policy

`search_jobs` uses an in-process `async-lru` cache only; search-response payloads are never used from the JSON store as a cache. `JOBILI_SEARCH_CACHE_TTL_SECONDS` defaults to 120 seconds and is bounded to 0-300 seconds. `JOBILI_SEARCH_CACHE_MAXSIZE` defaults to 256 entries. A TTL of `0` disables completed-result retention while retaining the upstream library's normal request-coalescing behavior. Persisted aliases/details remain domain state for opaque ID resolution and detail fallback, not a search-response cache.

### Job-detail throughput SLO

`JOBILI_DETAIL_SLO_RPS` defaults to `3`. Jobili validates configured detail fan-out, provider rate limits, Eluta detail/apply/browser capacity, managed-source concurrency, and the number of distinct exit identities required by the configured per-exit pacing interval. This is a capacity guard, not an upstream-availability guarantee; the live Streamable HTTP acceptance test is the service-level proof.

## Development

Install dependencies and build BrowserOxide's Python bindings from Jobili's checked-in, upstream-pinned local override:

```bash
make sync
```

Run Jobili directly from source:

```bash
make run
```

Run the Python quality gate:

```bash
make quality
```

Other useful targets are available with `make help`.

## MCP surface

Jobili exposes three read-only/open-world FastMCP tools:

- `search_jobs(query, location=None, max_results=20, sort=None, title_only=None)` — searches enabled providers and returns ordered results with opaque `jobId` values. A sole provider's native order is preserved; cross-provider ranking is applied only when multiple providers contribute results. `max_results` is constrained to 1–100.
  - Double-quoted segments are exact phrases (`"data analyst"`); Eluta and WorkBC match them natively.
  - `title_only=true` (or inline `title:"data analyst"`) restricts matching to job titles: Eluta uses `title:"…"`, WorkBC searches the title field, and every provider's results are then post-filtered so each returned title contains every quoted phrase contiguously and every other keyword.
  - `sort="newest"` (or inline `sort:post` / `sort:date`) orders by posting date, newest first, across all providers (Eluta `sort:post`, Job Bank date sort, WorkBC date sort). The default is `relevance`.
- `get_job_detail(job_ids)` — accepts a list of one to five opaque IDs returned by `search_jobs`. Successful details preserve requested order; the response explicitly reports `requestedCount`, `totalResults`, `failedCount`, and per-ID `failures` so partial batches are never silently truncated. Even a 0/N batch returns the same normal structured envelope (rather than converting per-ID failures into a whole-call MCP error), and the text response names each failed ID/message. Each result exposes `detailStatus` (`full`, `stale_full`, or `listing_fallback`) so degraded cache fallback is visible to clients.
- `browse_page(url, mode="render", format="text", max_chars=60000, selector=None)` — reads public HTTP/HTTPS pages through configured egress routes, with rendered BrowserOxide navigation or native HTTP fetch.

All tools are top-level standalone FastMCP `@tool` functions. Shared repositories, caches, providers, browser/HTTP clients, proxy routing, and readiness live in the framework-neutral `JobiliRuntime`; FastMCP receives that runtime through `Depends(get_app_runtime)` without exposing it as an MCP input field.

FastMCP owns its own runtime environment settings (`FASTMCP_TRANSPORT`, `FASTMCP_HOST`, `FASTMCP_PORT`, `FASTMCP_STATELESS_HTTP`, and `FASTMCP_STRICT_INPUT_VALIDATION`). Jobili does not mirror those values in its Pydantic `Settings`, and explicitly pins `mask_error_details=True` so internal exceptions are not exposed to MCP clients. Direct stdio remains supported: the FastMCP adapter enters the same `jobili_runtime()` application context and delegates protocol handling to `FastMCP.run()`. For HTTP-family transports, Uvicorn serves Jobili's outer Starlette host from `src/jobili/asgi.py`; that host owns `JobiliRuntime`, `/health/*`, mounts exactly one FastMCP HTTP app at `/mcp` (the Streamable HTTP endpoint is `/mcp/`), and combines the application and FastMCP session-manager lifespans with FastMCP's official `combine_lifespans`. Persistent HTTP is therefore the preferred McpMux topology because McpMux does not need to supervise BrowserOxide, Nord, Tor, or other Jobili helpers. The complete copyable configuration is `.env.example`.

## Local persistence

Jobili uses one process-local `async-tinydb` instance and one JSON file. The default configuration is:

```env
JOBILI_DATA_PATH=.data/jobili.json
JOBILI_JOB_RETENTION_DAYS=5
JOBILI_JOB_RETENTION_CLEANUP_INTERVAL_SECONDS=86400
```

One Jobili process must own a JSON file at a time. The framework-neutral `jobili_runtime()` opens the store during application startup, so invalid JSON and unusable paths fail startup instead of resetting data silently. Retention cleanup is scheduled as application-runtime background work after local runtime initialization and is scheduled again from search activity no more often than `JOBILI_JOB_RETENTION_CLEANUP_INTERVAL_SECONDS`.

Eluta persistence is disabled by default with `JOBILI_ELUTA_PERSIST_DATA=false`; Job Bank and WorkBC listings/details remain persistent. Opaque aliases and cached records are still provider-neutral at the public MCP boundary.

## Provider availability

Provider enablement is read when the process starts. A configuration change requires a process restart.

```env
JOBILI_ELUTA_ENABLED=true
JOBILI_JOBBANK_ENABLED=true
JOBILI_WORKBC_ENABLED=true
```

At least one provider must remain enabled. Disabled providers are not instantiated and are not included in search fan-out. Enabled provider objects are created lazily from the shared `JobiliRuntime` when their bindings are first requested.

## BrowserOxide

Jobili builds BrowserOxide's native Python bindings from the vendored source under `third_party/browser_oxide`. Cold `Browser.navigate()` remains the provider-admission primitive. Qualified Eluta serving uses route-affine native `RouteSession` workers that own one immutable proxy/profile identity, one isolated persistent BrowserOxide `HttpClient`, and a native `PagePool`; no native `Page` crosses into Python. Eluta Ajax detail uses the retained `HttpClient` directly so `/sandbox` and other provider responses are classified before any unnecessary V8 execution; `PagePool` remains available for rendered warm operations.

```env
JOBILI_BROWSER_OXIDE_CONCURRENCY=16
JOBILI_BROWSER_OXIDE_ROUTE_CONCURRENCY=32
JOBILI_BROWSER_OXIDE_WARM_ROUTE_LIMIT=32
JOBILI_BROWSER_OXIDE_ROUTE_CONNECT_TIMEOUT_SECONDS=2.0
JOBILI_BROWSER_OXIDE_MAX_ITERATIONS=5
JOBILI_BROWSE_PAGE_BUDGET_S=30
JOBILI_BROWSE_PAGE_CONCURRENCY=4
JOBILI_IDLE_SHUTDOWN_S=0
```

The default base profile is the packaged `src/jobili/browser/profiles/chrome_148_macos.yaml`. Jobili materializes that profile (or `JOBILI_BROWSER_OXIDE_PROFILE_FILE`) with the selected route. A warm session identity includes route ID, proxy identity, observed physical exit IP, and profile digest, so a rotated physical exit cannot inherit BrowserOxide state. Cold V8 admission and warm route-session HTTP use separate AnyIO capacity limiters: the 16-token cold lane bounds V8/native browser work, while the 32-token route lane lets qualified native HTTP serving scale independently. `JOBILI_BROWSER_OXIDE_ROUTE_CONNECT_TIMEOUT_SECONDS=2.0` is enforced inside BrowserOxide for admitted route sessions so a dead proxy fails over quickly without a non-cancellable Python timeout wrapper. `JOBILI_IDLE_SHUTDOWN_S` defaults to `0` (disabled); a positive value gracefully stops the server after that many seconds without MCP tool activity, with in-flight calls preventing shutdown.

Eluta OpenSearch RSS remains on lifecycle-owned `curl_cffi`. A successful Eluta full detail is one route-scoped BrowserOxide transaction: route-scoped native BrowserOxide HTTP fetch of the Ajax detail, normal classifier/parser validation, then native BrowserOxide `/direct/i` redirect following through the same persistent HTTP identity to the final external applicant URL. Eligibility is capability-based rather than source-based: `public`, `nord`, `nord_socks`, `tor`, `warp`, and `manual` are provenance labels, while measured capabilities such as `eluta/static`, `eluta/full-detail`, `jobbank/browser`, and `workbc/static` determine serving eligibility. Public routes are first-class full-detail candidates when they pass cold BrowserOxide admission plus the exact route-session native-HTTP detail+redirect serving probe.

See [BrowserOxide Python runtime](docs/BROWSER_OXIDE_ENGINE.md) for source-build and navigation details.

## Egress and startup

Jobili has one provider-neutral `ProxyPool`. Candidate routes can come from:

- `proxy.txt` manual proxy URLs;
- Nord managed userspace VPN tunnels (`sing-box` → localhost SOCKS, no root) when `JOBILI_NORD_EGRESS_ENABLED=true`, plus a separate dynamically discovered `nord_socks` fallback source that stays idle while the tunnels serve. `JOBILI_NORD_VPN_TECHNOLOGY=openvpn` (default) uses the sing-box OpenVPN client over TCP; `nordlynx` runs WireGuard with the account's `nordlynx_private_key` and per-server public keys from the Nord API, resolving DNS through the tunnel and treating the handshake response as readiness. Nord allows 10 simultaneous sessions per account, shared by the user's own devices, these tunnels, every in-flight Nord SOCKS connection and NordLynx sessions that linger for a while after their client stops (OpenVPN/TCP sessions end with the process), so on-demand restarts favour OpenVPN. Nord answers an exhausted limit with OpenVPN AUTH_FAILED (and NordLynx with silently dropped handshakes): Jobili keeps the tunnels that did open and pauses new ones for five minutes. Route ids are `nord:{technology}:{server_id}`;
- locally managed Tor SOCKS routes when `JOBILI_TOR_EGRESS_ENABLED=true`;
- provisioned `usque` WARP routes when `JOBILI_WARP_EGRESS_ENABLED=true`;
- the configured public-proxy feed when `JOBILI_PUBLIC_PROXY_ENABLED=true`.

Jobili uses a two-phase proxy-only bootstrap. Phase A may use only seed mechanisms that do not require Jobili to make an unproxied remote HTTP request: manual proxy configuration, local Tor, provisioned WARP, or a fresh cached public-proxy catalog. Those candidates must pass the physical exit probe and the real generic HTTPX-through-route capability probe. If no generic proxy seed qualifies, startup fails closed with `ProxyBootstrapUnavailable`; there is no one-time direct bootstrap exception. Phase B then performs public-feed refresh, Nord credential/catalog/profile discovery, and managed sing-box artifact download through the already-qualified proxy pool.

The service becomes functionally ready when the pool has at least `JOBILI_EGRESS_STARTUP_READY_EXIT_COUNT` distinct non-expired `generic/static` exits (default 5) plus at least one non-expired hot-path capability for every enabled provider: Eluta requires `eluta/static` and `eluta/full-detail`, Job Bank requires `jobbank/browser`, and WorkBC requires `workbc/static`. Provider waits are independent. `/health/ready` uses functional readiness; capacity diagnostics separately report whether the Eluta full-detail fleet meets its configured operating target while qualification continues in the background. Eluta static/full-detail warming uses the Eluta capacity target rather than the generic 64-route warm target. With the default 8-RPS operating target, the warm full-detail floor is 16 distinct physical exits; measured capacity and source diversity are additional SLO-readiness gates rather than substitutes for that headroom.

Managed egress sources reuse one retirement/replacement path. `ProxyEndpoint.replaceable` means a transport-unhealthy route may be replenished by its source; it is independent from `retire_after_successes`, which controls optional healthy rotation. Nord OpenVPN keeps its active server reserve and healthy success-budget rotation. Tor uses one managed daemon with generational SOCKS stream-isolation identities. Public proxies maintain an in-memory reserve catalog from the configured feed and are preferred for ordinary/control-plane HTTP whenever a qualified public route has capacity; otherwise the router falls back to any other route with the required generic capability. Sensitive provider traffic has no source allowlist or public ban: qualification by the real provider transport is the admission rule.

`JOBILI_NORD_OPENVPN_ACTIVE_TUNNELS` defaults to 6, leaving part of the account's 10-session budget for the user's own devices, while `JOBILI_NORD_OPENVPN_CANDIDATE_LIMIT` defaults to 5000 to maintain a much larger rotation reservoir. `JOBILI_PROXY_EXIT_MIN_INTERVAL_SECONDS` remains available for operations that need it, but `eluta/full-detail` does not inherit that universal two-second spacing; it uses provider aggregate limiting plus one full transaction in flight per physical exit by default. Background Eluta qualification is additionally capped at two transactions/second by default (`JOBILI_ELUTA_QUALIFICATION_RATE_LIMIT_*`) while still consuming the same provider limiter, leaving the 6-RPS hard acceptance floor available during warm-up and the full 8-RPS operating budget once qualification settles. An Eluta challenge/rate limit invalidates both Eluta capabilities for that physical exit, while unrelated provider capabilities remain eligible. Eluta serves its "Blocked" and "Too Many Requests" notices as HTTP-200 RSS feeds and its shared Squid cache stores them for up to 3 hours per URL + `User-Agent`/`Accept-Encoding` variant, so a cached notice (`X-Cache: HIT` / `Age`) says nothing about the exit that received it: Jobili revalidates it once at the origin (`Cache-Control: no-cache`) through the same exit before any route is penalised. Eluta's per-query OpenSearch quota ("each query at most 3 times per hour", per exit IP) is request-scoped: the search moves to another exit without invalidating the one that hit the quota. A full-detail transport failure immediately revokes `eluta/full-detail` for that physical exit and triggers refill even before the generic route transport-failure retirement threshold is reached. The hard full-detail regression floor is `JOBILI_DETAIL_SLO_RPS=3`; `JOBILI_ELUTA_DETAIL_OPERATING_TARGET_RPS=8` drives measured full-detail warm capacity. Healthy production-equivalent acceptance requires at least 6 sustained fresh complete details/sec, with final external apply URLs and `direct_route_count=0`.

## Health

The HTTP transport exposes:

- `/health/live` for process liveness.
- `/health/ready` for service readiness. It requires a usable local store/data directory, five distinct `generic/static` exits by default, and every enabled provider hot-path capability.

`/health/live` becomes available independently of slow external qualification. `/health/ready` returns `503` while required capabilities are absent or expired and can recover to `200` when background qualification restores them. Runtime egress metrics expose `qualified_routes_by_capability`, `qualified_exits_by_capability`, qualification success/failure/expiry counters, active qualification-refill capabilities, capability cooldowns, source selections by capability, generic public-first hit/fallback counters, and the invariant `direct_route_count=0`.

Run the service locally. Keep the MCP endpoint private; do not expose it directly to the internet or pass it account sessions. Use providers only where permitted and respect their rate limits, access controls and terms.

## Public source snapshot

This repository excludes local configuration, runtime state, internal operational notes, and live provider tests. It does not enable GitHub workflows. Use the local development commands above to check the source. Keep `.env` and any proxy credentials out of version control; `.env.example` is only a template. This is not a managed hosting service.

Third-party BrowserOxide and font license notices are preserved under `third_party/browser_oxide`. No new license is applied to Jobili by this snapshot.

## Source layout

- `src/jobili/browser/` — native Python BrowserOxide cold-navigation client, profile materialization, snapshot protocol, and retry policy.
- `src/jobili/egress/` / `src/jobili/proxy/` — egress discovery/qualification/refresh and provider-neutral route leasing.
- `src/jobili/providers/` — Eluta, Job Bank, and WorkBC adapters, parsers, mappings, and provider-specific behavior.
- `src/jobili/storage/` — JSON-store ownership, repositories, and retention maintenance.
- `src/jobili/tools/` — standalone provider-neutral FastMCP tool functions.
- `src/jobili/app.py` — thin FastMCP composition/transport adapter for tools and MCP middleware.
- `src/jobili/asgi.py` — HTTP Starlette host, application/FastMCP lifespan composition, health routes, and `/mcp` mount.
- `src/jobili/runtime.py` — framework-neutral `JobiliRuntime`, application resource ownership, readiness, background egress bootstrap, maintenance scheduling, lazy providers, and shutdown.
- `src/jobili/lifecycle.py` — FastMCP dependency/lifespan adapter that exposes the already-owned runtime to MCP tools.
