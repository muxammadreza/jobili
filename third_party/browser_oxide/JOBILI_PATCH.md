# Jobili BrowserOxide Local Override

Upstream repository: `https://github.com/yfedoseev/browser_oxide`

The exact upstream base commit is stored in `JOBILI_UPSTREAM_REVISION` and is currently `9cd4af36b744bc8f9047bcceeb341610a6f32109`. The override is intentionally narrow: H1/no-ALPN transport reuse plus a native route-session binding that composes upstream `PagePool` and `HttpClient` primitives. Browser profiles, JavaScript/V8 behavior, browser headers, fingerprints, proxy selection, and provider logic are not replaced.

## ALPN and HTTP/1.1 transport patches

BrowserOxide continues to advertise the browser-authentic ALPN vector `h2,http/1.1` byte-for-byte. The override does not reorder ALPN or introduce provider-specific ClientHello variants.

Upstream `HttpClient::connect_h2()` established TCP+TLS, inspected the negotiated ALPN, and discarded the valid TLS stream whenever the origin selected HTTP/1.1 or omitted ALPN. The caller then opened a second TCP+TLS connection for the existing H1 fallback. Jobili's first transport patch instead classifies the negotiated protocol and hands the already-authenticated H1/no-ALPN stream directly to the existing H1 request path. `h2` still enters the existing HTTP/2 handshake and H2 pool.

The second patch adds persistent HTTP/1.1 reuse around that existing wire implementation using `bb8` 0.9.x. `bb8` was selected for mature Tokio-native ownership, bounded capacity, idle lifecycle, broken-connection recycling, and `Pool::add()`, which accepts the TLS stream that BrowserOxide has already negotiated.

Each `HttpClient` owns per-origin (`host`, `port`) H1 pools with:

- maximum 6 connections per origin;
- no proactive minimum-idle connections;
- 60-second idle timeout;
- no maximum lifetime;
- no synthetic checkout probe;
- the exact same profile, proxy, DNS cache, TCP TTL behavior, BoringSSL connector, and TLS fingerprint used by the owning `HttpClient`.

The first H1/no-ALPN TLS stream is inserted with `Pool::add()`. Replacement connections are created by `bb8` through the same BrowserOxide proxy/TCP/TLS path. If a replacement later negotiates `h2`, it is represented as a typed protocol transition: no H1 request bytes are written to that TLS stream, the H1-origin marker/pool is cleared, and the request re-enters the existing H2 path.

## HTTP/1.1 reuse safety

Pooling is allowed only when BrowserOxide can prove the response framing left the stream synchronized:

- `Content-Length` bodies must match exactly; truncated, conflicting, invalid, or extra-buffered bodies are errors.
- Chunked bodies validate each chunk terminator, consume the zero chunk, consume the complete trailer section, and consume the final CRLF before reuse.
- Informational `1xx` responses are consumed until the final response; `101 Switching Protocols` is never pooled.
- `204` and `304` are handled as bodyless responses.
- `Connection: close` is never pooled.
- Close-delimited bodies are read to EOF and are never pooled.

The existing H1 request serializer remains in place. Regression tests assert exact request bytes/header casing/order; Hyper or another serializer was not substituted.

A stale previously-used pooled connection may cause one transparent retry only for an idempotent GET. A fresh-connection failure is not blindly retried. POST is never automatically replayed after a transport failure, including when a previously reusable socket became stale while idle.

## Route-affine warm session binding

The local binding exposes a native `RouteSession` for Jobili's qualified Eluta serving path. A route-session engine thread owns one immutable `StealthProfile`, one isolated persistent `HttpClient`, and one native `PagePool`. `RouteSession.fetch()` delegates directly to that retained client's `HttpClient::get_follow()` and returns an immutable URL/status/body snapshot; `Page::navigate_warm_with_client()` / `PagePool::navigate_with_client()` remain available when rendered V8 navigation is required. Only immutable snapshots cross PyO3.

For Eluta Ajax detail, `RouteSession.fetch()` follows normal redirects completely through the route-scoped BrowserOxide HTTP client, allowing Jobili to reject `/sandbox` from the final URL/body before V8 execution. `RouteSession.resolve_redirect()` follows redirects only while they remain on the starting site and returns the first external target without fetching that external page. This is deliberately narrower than `HttpClient::get_follow()`: an applicant-site TLS/certificate failure must not invalidate a valid Eluta `/direct/i` redirect that already identified the external destination. RFC3986 location resolution and BrowserOxide request/cookie/proxy behavior remain delegated to the existing native HTTP client.

Route-session close is idempotent and joins the owning engine thread so pooled V8 isolates are destroyed within their native owner lifecycle. Python owns bounded route/exit/profile affinity, retirement, and cancellation-safe drain semantics. `HttpClient::new_with_connect_timeout(...)` and `RouteSession(..., connect_timeout_ms=...)` add a narrow route-session-only TCP/proxy CONNECT deadline; the existing `HttpClient::new()` and cold browser paths retain the upstream 10-second default. Jobili uses 2 seconds for already-admitted warm routes so dead proxies fail over without abandoning native work. `RouteSession(..., request_timeout_ms=...)` (default 30 s, `RouteSessionHandle::spawn_with_timeouts`) adds one whole-request deadline per `fetch()` / `resolve_redirect()` call covering connect, proxy handshake, TLS, every redirect hop, headers and body. Expiry drops the in-flight future (closing its sockets), discards the client's pooled H2/H1/QUIC connections via `HttpClient::discard_pooled_connections()`, and raises Python `TimeoutError`; the session stays usable. The same budget bounds each connection establishment (`HttpClient::new_with_timeouts`), because bb8 dials H1 connections on a detached task no request deadline can cancel. H1 leases are marked broken for the duration of an exchange so a cancelled request never returns a half-used connection to the pool.

## Stealth invariants

The patch does not change:

- ALPN advertisement bytes or TLS fingerprint vectors;
- cipher suites, TLS extensions, JA4 construction, or profile impersonation;
- H1 request header bytes/order/casing;
- HTTP/2 SETTINGS/frame ordering or H2 pooling;
- HTTP/3 behavior;
- browser profile identity, cookies, V8/JavaScript, canvas/WebGL/audio fingerprints;
- proxy identity/tunnel semantics;
- challenge classification and browser fingerprint behavior.

The dedicated Chrome compatibility suite and exact H2/TLS-vector tests are regression gates for these invariants.

## Files changed from upstream

Transport/dependency differences from the recorded upstream revision are intentionally limited to:

- `Cargo.toml` / `Cargo.lock` — add `bb8`.
- `crates/browser_oxide/src/net/error.rs` — typed H1-to-H2 protocol-transition error.
- `crates/browser_oxide/src/net/h1_client.rs` — strict RFC 9112 response framing and reuse verdict while retaining existing request serialization.
- `crates/browser_oxide/src/net/h1_pool.rs` — managed per-origin H1 pool.
- `crates/browser_oxide/src/net/mod.rs` — ALPN dispatch, pool ownership, stale-GET replay policy, protocol transition, transport integration, and route-session-selectable native CONNECT timeout.
- `crates/browser_oxide/src/net/tls.rs` — regression guard asserting the exact ALPN fingerprint bytes remain unchanged.
- `crates/browser_oxide/src/net/headers.rs` — exposes the existing same-site heuristic to the redirect boundary helper.
- `crates/browser_oxide/src/page.rs` / `pool.rs` — warm navigation with a caller-owned `HttpClient`; on the cold path the caller's navigation deadline (`budget_ms`) also cuts off the document fetch, subresource prefetch and reload fetches (`deadline_bounded`), which upstream left unbounded, so a stalled proxy cannot hold the engine thread past it.
- `crates/browser_oxide/src/host/mod.rs` — dedicated route-session host owning profile + `HttpClient` + `PagePool`; a budgeted cold navigation that fails after its deadline is reported as `HostError::Timeout` (Python `TimeoutError` from `Browser.navigate`).
- `crates/browser_oxide_py/src/lib.rs` and `python/browser_oxide/__init__.py` — native route-session Python binding and immutable snapshots.

`JOBILI_PATCH.md` and `JOBILI_UPSTREAM_REVISION` are Jobili override metadata rather than upstream source modifications.

## Verification

Final BrowserOxide gates on August 18, 2026:

- library suite: **619 passed, 17 ignored, 0 failed**;
- `chrome_compat`: **434 passed, 8 ignored, 0 failed**;
- `h2_frame_bytes`: **1 passed, 0 failed**;
- `proxy_roundtrip`: **3 passed, 1 environment-dependent live test ignored, 0 failed**;
- Clippy `-D warnings`: pass;
- `cargo fmt --check`: pass.

Deterministic H1 transport tests additionally prove:

- two sequential H1/no-ALPN GETs reuse one TLS connection;
- seven concurrent requests never exceed six H1 TLS connections and the seventh waits for capacity;
- an H1-pool replacement that negotiates H2 receives zero H1 request bytes and the request succeeds through H2;
- a stale reused GET reconnects once;
- POST is not replayed after either a fresh transport failure or a stale reused socket failure;
- two H1 requests through proxy A reuse one CONNECT tunnel, while a separate client using proxy B creates an independent B tunnel.

Final Jobili gates against the locally rebuilt Python extension:

- non-live Python suite: **610 passed, 13 live tests deselected**;
- Ruff: pass;
- mypy: pass across **108 source files**;
- `uv lock --check`: pass.

A qualified Nord OpenVPN live canary also passed end-to-end: two exits qualified, Eluta search+detail completed successfully through the selected SOCKS5 route, BrowserOxide reported the expected no-ALPN H1 fallback, no challenge verdict escaped the provider, and the final applicant apply-URL assertions passed. The focused canary completed in 9.42 seconds; its search+detail operation was 2.74 seconds.

### A/B benchmark

Baseline and patched release probes were built from the same dependency cache. The baseline checkout was the exact upstream SHA above; the patched binary was the current vendored source. Fresh-process runs alternated baseline/patched order. Direct proxy environment overrides were unset for the protocol controls.

Live protocol controls during the benchmark:

- `www.eluta.ca`: no ALPN negotiated; HTTP response status was 302/occasionally 200 depending on live site state.
- `www.workbc.ca`: negotiated `h2`; HTTP response status 200.

Ten fresh-process samples per variant:

| Control | Variant | n | p50 | p95 |
| --- | --- | ---: | ---: | ---: |
| Eluta / no-ALPN H1 | upstream | 10 | 520.715 ms | 559.946 ms |
| Eluta / no-ALPN H1 | patched | 10 | 306.086 ms | 308.961 ms |
| WorkBC / H2 | upstream | 10 | 68.193 ms | 407.681 ms* |
| WorkBC / H2 | patched | 10 | 66.129 ms | 290.163 ms* |

`*` Both H2 variants had isolated live-network outliers; their medians were effectively unchanged. The H2 frame-fidelity integration test is the deterministic no-regression gate.

The cold Eluta p50 improved by approximately **41.2%** and p95 by approximately **44.8%** versus exact upstream.

For repeated Eluta requests in the same `HttpClient`, excluding the first request and accepting successful 200/302 responses, 20 post-first samples per variant produced:

| Variant | n | p50 | p95 |
| --- | ---: | ---: | ---: |
| upstream | 20 | 298.312 ms | 312.958 ms |
| patched | 20 | 76.868 ms | 88.293 ms |

Persistent H1 reuse therefore reduced post-first p50 latency by approximately **74.2%** and p95 by approximately **71.8%** in this live sample.

## Reproducing verification

From the BrowserOxide override:

```bash
CARGO_PROFILE_DEV_DEBUG=0 cargo test -p browser_oxide --lib
CARGO_PROFILE_DEV_DEBUG=0 cargo test -p browser_oxide --test chrome_compat
CARGO_PROFILE_DEV_DEBUG=0 cargo test -p browser_oxide --test h2_frame_bytes
CARGO_PROFILE_DEV_DEBUG=0 cargo test -p browser_oxide --test proxy_roundtrip
CARGO_PROFILE_DEV_DEBUG=0 cargo clippy -p browser_oxide --lib -- -D warnings
cargo fmt --all --check
```

From the Jobili root:

```bash
uv sync
uv run pytest -m 'not live' -q
uv run ruff check src tests
uv run mypy src
uv lock --check
uv run pytest -m live tests/live/test_eluta_egress_live.py::test_live_eluta_search_detail_over_nord -q -s
```

`uv sync --locked` must resolve `browser-oxide` from `third_party/browser_oxide`; `tests/test_makefile_contract.py` enforces that dependency contract.
