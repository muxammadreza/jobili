# BrowserOxide Python Runtime

Jobili uses BrowserOxide's native Python bindings built from the checked-in `third_party/browser_oxide` override. The override is based on the exact upstream revision recorded in `third_party/browser_oxide/JOBILI_UPSTREAM_REVISION`. There is no Jobili sidecar or IPC protocol. The local binding exposes a route-affine `RouteSession` host abstraction that owns both an isolated persistent `HttpClient` and BrowserOxide's native `PagePool`. Eluta Ajax detail serving uses the retained `HttpClient` directly; rendered warm navigation remains available through the same session when V8 is actually required.

## Source build

`uv sync --locked --reinstall-package browser-oxide` rebuilds `browser-oxide` from the local override using upstream's Maturin/PyO3 packaging. `make sync` uses that reinstall path so native source changes are never hidden by an already-installed local wheel:

```toml
[tool.uv.sources]
browser-oxide = { path = "third_party/browser_oxide" }
```

The upstream base commit is recorded separately in `third_party/browser_oxide/JOBILI_UPSTREAM_REVISION` so updating the override remains explicit and reviewable.

BrowserOxide's Python source build requires Rust and Maturin-compatible native build prerequisites. Jobili uses uv package-specific build variables so the build remains reproducible.

On macOS 27/Xcode 27, Cargo/Maturin debug-symbol stripping can produce a Mach-O `__LINKEDIT` layout rejected by dyld. Jobili disables release-profile stripping for this dependency with `CARGO_PROFILE_RELEASE_STRIP=none` and disables Maturin's extra strip step. These variables affect build tooling only; the separate local transport patch is documented below.

## Local ALPN/H1 transport optimization

The local BrowserOxide override preserves the upstream browser-authentic ALPN offer (`h2,http/1.1`) byte-for-byte. It does not force provider-specific ClientHello variants. When the first TLS handshake selects `http/1.1` or the server omits ALPN, BrowserOxide hands that already-negotiated TLS stream directly to its existing HTTP/1.1 request path instead of discarding it and repeating TCP+TLS. HTTP/2 negotiation and the existing H2 pool remain unchanged.

The override also gives H1 real persistent-connection reuse with `bb8`. Pools live inside one immutable `HttpClient`/profile/proxy context and are keyed by `(host, port)`. They use at most six connections per origin, create no proactive idle sockets, and expire unused sockets after 60 seconds. The first ALPN-negotiated H1 stream is injected into the pool; replacement streams use the exact same proxy, DNS, TCP TTL, BoringSSL connector, and browser profile. If a later replacement negotiates H2, BrowserOxide writes no H1 bytes to it, clears the H1 classification, and routes the request through its existing H2 path.

Reuse is fail-closed. BrowserOxide only returns a stream to the pool after strict response framing proves it is synchronized: exact `Content-Length`, complete chunk framing/trailers, correct informational/bodyless handling, and no `Connection: close`, close-delimited body, upgrade, truncation, or leftover bytes. A stale previously-used pooled GET may reconnect once; POST is never automatically replayed after a transport failure. The existing H1 request serializer is unchanged, including request header casing/order.

This is intentionally below the provider layer: Eluta and Job Bank can omit ALPN, while WorkBC selects `h2`. The transport follows the protocol actually negotiated by the origin without changing Jobili provider code, browser headers, cookies, profile identity, proxy routing, challenge behavior, or TLS fingerprint bytes. Deterministic tests prove six-socket capacity, proxy tunnel reuse/isolation, H1-to-H2 transitions, stale-GET recovery, and POST non-replay. `third_party/browser_oxide/JOBILI_PATCH.md` records the upstream base, complete verification counts, and live A/B benchmark evidence.

## Cold qualification and warm route sessions

Cold `Browser.navigate()` is retained for admission/qualification and for browser-backed providers that require rendering. Qualified Eluta serving uses a native `RouteSession` per physical route identity. The route-session engine thread owns one immutable profile/proxy identity, one isolated persistent `HttpClient`, and a native `PagePool` of size one by default. Eluta Ajax detail is fetched with the retained native HTTP client so final URL/body classification happens before V8; Python receives immutable HTTP/page/redirect snapshots only.

```python
from browser_oxide import Profile, RouteSession

profile = Profile.from_file("/path/to/materialized-profile.yaml")
with RouteSession(profile=profile, pool_size=1) as session:
    detail = session.fetch(detail_url)
    redirect = session.resolve_redirect(provider_apply_url)
```

Jobili keys retained sessions by route ID, proxy digest, observed physical exit IP, and profile digest. A rotated Nord slot or any other route whose physical exit identity changes therefore cannot inherit cookies, client hints, DNS/protocol memory, or connection pools from the previous exit. Idle sessions are LRU-evicted; route retirement drains in-flight native work and closes the corresponding session deterministically.

`RouteSession.fetch()` delegates to BrowserOxide's existing `HttpClient.get_follow()` and returns only final URL, status, and body across PyO3. `BrowserOxideClient` executes synchronous native calls with `anyio.to_thread.run_sync(...)`. Caller cancellation is recorded but native completion is drained before route-session capacity is released, so Python cannot reuse an exit while native BrowserOxide work is still running.

Configure the browser host with:

```env
JOBILI_BROWSER_OXIDE_CONCURRENCY=16
JOBILI_BROWSER_OXIDE_ROUTE_CONCURRENCY=32
JOBILI_BROWSER_OXIDE_WARM_ROUTE_LIMIT=32
JOBILI_BROWSER_OXIDE_ROUTE_CONNECT_TIMEOUT_SECONDS=2.0
JOBILI_BROWSER_OXIDE_ROUTE_REQUEST_TIMEOUT_SECONDS=25.0
JOBILI_BROWSER_OXIDE_MAX_ITERATIONS=5
JOBILI_BROWSER_ATTEMPT_BUDGET_SECONDS=4.0
JOBILI_BROWSER_HOT_PATH_RETRY_ATTEMPTS=1
```

`JOBILI_BROWSER_OXIDE_CONCURRENCY` bounds cold V8/native admission work. `JOBILI_BROWSER_OXIDE_ROUTE_CONCURRENCY` independently bounds route-affine native HTTP/session work, so background cold qualification cannot consume serving tokens. `JOBILI_BROWSER_OXIDE_WARM_ROUTE_LIMIT` bounds retained route-affine sessions; the default 32-session budget provides failure headroom above the 16-exit warm SLO floor without eagerly allocating V8 isolates because `PagePool` creates pages lazily. `JOBILI_BROWSER_OXIDE_ROUTE_CONNECT_TIMEOUT_SECONDS` is applied inside the route session's native `HttpClient`; cold BrowserOxide keeps the upstream/default 10-second connect behavior. `JOBILI_BROWSER_OXIDE_ROUTE_REQUEST_TIMEOUT_SECONDS` is a whole-request deadline for a route session's `fetch` and `resolve_redirect` (connect, TLS, every redirect hop, headers and body): on expiry the request is dropped, its pooled connections are discarded, and Python receives `TimeoutError`, so a proxy that stalls after connecting cannot pin the session or its lease. A qualification probe makes both calls, so the value must stay under 30 s to fit the 60 s probe deadline. `navigate_warm` has no whole-request deadline; only the per-connection cap applies to it.

## Process-wide BrowserOxide state

`configure_browseroxide_process_state()` runs during framework-neutral Jobili application startup before the runtime is exposed to MCP/HTTP requests. Jobili rejects a process-global `BROWSER_OXIDE_PROXY` because routing is applied explicitly per materialized profile, then sets:

```text
BROWSER_OXIDE_NO_SHARED_COOKIES=1
BROWSER_OXIDE_NO_SHARED_SESSION=1
BROWSER_OXIDE_NO_SHARED_ACCEPT_CH=1
```

`BROWSER_OXIDE_NAV_BUDGET_MS` is derived from `JOBILI_BROWSER_ATTEMPT_BUDGET_SECONDS`. Jobili removes `BROWSER_OXIDE_USE_SNAPSHOT` rather than relying on a shared snapshot mode.

## Profiles

Jobili's default base profile is the packaged `src/jobili/browser/profiles/chrome_148_macos.yaml`. `BrowserProfileMaterializer` reads that YAML unless `JOBILI_BROWSER_OXIDE_PROFILE_FILE` names a custom YAML/JSON file, overlays/removes the selected proxy URL, writes a mode-`0600` temporary profile, and loads it through BrowserOxide `Profile.from_file()`.

The temporary materialized profile is deleted after BrowserOxide accepts/rejects it. Invalid profile files fail explicitly; Jobili does not silently substitute another profile.

## Eluta full-detail transport

Eluta OpenSearch RSS remains on the routed `curl_cffi` static client. `eluta/full-detail` is different: one qualified physical exit and one route-affine BrowserOxide session own the entire correctness-critical operation. The session warm-navigates the Ajax detail, the provider applies the normal classifier/parser, and the same retained native `HttpClient` follows `/direct/i` to the final external applicant URL. There is no independent curl-cffi apply resolver and no second V8 navigation of the external ATS.

Qualification first cold-admits a candidate and then verifies the exact warm detail+redirect serving transaction before granting `eluta/full-detail`. Public, Nord, Nord SOCKS, Tor, WARP, and manual routes use the same probe. A warm challenge/sandbox result invalidates the capability and retries the whole transaction on another qualified physical exit; it never creates an unsafe cold fallback inside a worker that already owns pooled V8 isolates.

## `browse_page` tool

The `browse_page` MCP tool reads public HTTP/HTTPS hostnames through `EgressRouter` and a `ProxyPool` request lease. `render` uses cold `BrowserOxideClient.navigate_response()` with a 30-second default budget; `fetch` uses the same route's retained native `RouteSession.fetch_response()` without JavaScript. Challenge/block verdicts and route errors retry once on a different route. BrowserOxide verdict metadata is preserved, route URLs and credentials are never returned, and an optional CSS selector uses the native rendered page's `query_text()` method.

## Challenge behavior

Jobili preserves BrowserOxide's `verdict` and `is_challenge` metadata. Eluta's `/sandbox` final URL is also classified as a challenge. Jobili does not attempt CAPTCHA or verification bypasses.

When `JOBILI_BROWSER_OXIDE_RAISE_ON_CHALLENGE=true`, `fetch_text()` converts a challenge response into a `BrowserTransientError`. Provider code that consumes `navigate_response()` receives the raw verdict/challenge metadata and applies provider-specific retry/cooldown behavior.

## Lifecycle behavior

Constructing `BrowserOxideClient` is local and does not perform a navigation. `jobili_runtime()` therefore schedules egress bootstrap after local runtime construction and exposes `JobiliRuntime` without awaiting provider-page browser qualification; statically exit-qualified routes are reconciled into the stable `ProxyPool`, and BrowserOxide health is learned from real provider operations. FastMCP only receives the already-owned runtime through its dependency/lifespan adapter.

On shutdown, application-owned tasks are cancelled while Jobili closes the browser client and egress runtime in the runtime teardown sequence. If a native BrowserOxide worker is already running when its asyncio caller is cancelled, the client waits for that worker to close before propagating cancellation.

## Verification

```bash
uv sync --locked --reinstall-package browser-oxide
uv run python -c 'from browser_oxide import Browser, Profile; print(Browser, Profile.from_file)'
uv run pytest tests/test_browser.py tests/test_eluta.py tests/test_eluta_http.py tests/egress/test_probe.py -q
make quality
```

`browse_page` binds routes already qualified by the cheap static probe (`GENERIC_STATIC`), preferring Nord, WARP, manual and Tor over public proxies, and caps its own concurrent renders at `JOBILI_BROWSE_PAGE_CONCURRENCY` (default 4). It deliberately has no route-qualification probe of its own: a probe that renders a page in BrowserOxide runs one V8 isolate per route, in batches, re-run on a timer, and registering one drove an idle jobili past 10 GB in seconds. A blocked page also does not cool a route down, because a block on one site says nothing about the route for other consumers; the tool simply retries once on another route.
