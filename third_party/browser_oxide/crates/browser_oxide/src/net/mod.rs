//! Stealth HTTP client with Chrome TLS/HTTP2 fingerprint impersonation.
//!
//! Built directly on tokio TCP + boring2 (BoringSSL) + http2 crate, replacing wreq.
//! Uses quinn+h3 for HTTP/3 (QUIC) with automatic Alt-Svc discovery and fallback.

pub mod alt_svc;
pub mod blocker;
pub mod compression;
pub mod cookies;
pub mod csp;
pub mod error;
pub mod h1_client;
pub mod h1_pool;
pub mod h2_client;
pub mod h3_request;
pub mod headers;
// JA4H is patent-pending under FoxIO License 1.1 (non-commercial). The
// computer is test-gated so it never reaches a release binary, fitting the
// "internal testing/evaluation" carve-out. See ja4h.rs and LICENSE-NOTE.md.
#[cfg(test)]
pub(crate) mod ja4h;
pub mod pool;
pub mod proxy;
pub mod quic;
pub mod tcp;
pub mod tls;

use crate::stealth::StealthProfile;
use alt_svc::AltSvcCache;
use boring2::ssl::SslConnector;
use bytes::Bytes;
use cookies::CookieJar;
use error::NetError;
use http2::client::SendRequest;
use pool::ConnectionPool;
use std::collections::{HashMap, HashSet};
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::Mutex;
use url::Url;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum NegotiatedHttpProtocol {
    Http1,
    Http2,
}

#[derive(Clone, Copy)]
enum H1RequestKind<'a> {
    Get,
    Post(&'a [u8]),
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum ReplayPolicy {
    RetryOnceIfIdempotent,
    Never,
}

fn classify_negotiated_alpn(alpn: Option<&[u8]>) -> Result<NegotiatedHttpProtocol, NetError> {
    match alpn {
        Some(b"h2") => Ok(NegotiatedHttpProtocol::Http2),
        Some(b"http/1.1") | None => Ok(NegotiatedHttpProtocol::Http1),
        Some(other) => Err(NetError::Http(format!(
            "unsupported ALPN protocol: {}",
            String::from_utf8_lossy(other)
        ))),
    }
}

#[derive(Debug, Clone)]
pub enum Method {
    Get,
    Post(Vec<u8>),
}

/// HTTP response.
#[derive(Debug, Clone, Default)]
pub struct TimingStats {
    pub dns_start_ms: f64,
    pub dns_end_ms: f64,
    pub connect_start_ms: f64,
    pub connect_end_ms: f64,
    pub tls_start_ms: f64,
    pub tls_end_ms: f64,
    pub request_start_ms: f64,
    pub response_start_ms: f64,
    pub response_end_ms: f64,
}

pub struct Response {
    pub status: u16,
    pub status_text: String,
    pub headers: HashMap<String, String>,
    /// All Set-Cookie header values, preserved separately because HTTP responses
    /// can contain multiple Set-Cookie headers and a HashMap would collapse them.
    pub set_cookies: Vec<String>,
    pub body: Vec<u8>,
    pub url: String,
    /// Whether this response taught the client Accept-CH for the first time.
    /// Drives reloads in the navigation loop (Wildberries parity).
    pub accept_ch_upgrade: bool,
    pub timings: TimingStats,
}

impl Response {
    pub fn text(&self) -> String {
        String::from_utf8_lossy(&self.body).to_string()
    }

    pub fn ok(&self) -> bool {
        self.status >= 200 && self.status < 300
    }
}

/// Stealth HTTP client configured with a browser fingerprint profile.
/// Supports HTTP/1.1, HTTP/2 (via boring2/http2) and HTTP/3 (via quinn/rustls).
/// Pool for QUIC connections, keyed by (host, port).
struct QuicPool {
    inner: Arc<Mutex<HashMap<(String, u16), quinn::Connection>>>,
}

impl Clone for QuicPool {
    fn clone(&self) -> Self {
        Self {
            inner: self.inner.clone(),
        }
    }
}

impl Default for QuicPool {
    fn default() -> Self {
        Self {
            inner: Arc::new(Mutex::new(HashMap::new())),
        }
    }
}

impl QuicPool {
    async fn get(&self, host: &str, port: u16) -> Option<quinn::Connection> {
        let pool = self.inner.lock().await;
        let key = (host.to_string(), port);
        pool.get(&key).cloned()
    }

    async fn put(&self, host: &str, port: u16, conn: quinn::Connection) {
        let mut pool = self.inner.lock().await;
        pool.insert((host.to_string(), port), conn);
    }

    async fn clear(&self) {
        self.inner.lock().await.clear();
    }
}

/// Process-wide shared browser-session state. One cookie jar, one DNS
/// cache, one Alt-Svc cache, one Accept-CH origin set — shared across
/// every [`HttpClient`] built via [`HttpClient::shared`]. This mimics
/// a real user with one persistent browser profile across all tabs.
///
/// Without shared state, sites that fingerprint on "browsing history"
/// (amazon, yandex, homedepot, leboncoin, quora, adidas, …) flag a
/// fresh cold-jar client as a bot on first visit and serve a stub or
/// challenge page. Measured 2026-05-23 same-IP A/B: 8 sites flip
/// pass↔fail depending on whether the cookie jar carries history
/// from prior navigations.
#[derive(Clone)]
pub struct SharedSession {
    pub cookies: Arc<Mutex<CookieJar>>,
    pub accept_ch: Arc<Mutex<HashSet<String>>>,
    pub dns: tcp::DnsCache,
    pub alt_svc: AltSvcCache,
}

static SHARED_SESSION: std::sync::OnceLock<SharedSession> = std::sync::OnceLock::new();

/// Get (lazily initialize) the process-wide shared session. The cookie
/// jar can be seeded from disk via `BROWSER_OXIDE_COOKIE_JAR=<path>` (same env
/// var the legacy per-client `HttpClient::new` honors). Otherwise the
/// jar starts empty and grows as navigations execute.
pub fn shared_session() -> SharedSession {
    SHARED_SESSION
        .get_or_init(|| {
            let initial_jar = if let Ok(path) = std::env::var("BROWSER_OXIDE_COOKIE_JAR") {
                match CookieJar::load_from_file(&std::path::PathBuf::from(&path)) {
                    Ok(j) => {
                        eprintln!(
                            "[cookies] shared session loaded persisted jar from {}",
                            path
                        );
                        j
                    }
                    Err(e) => {
                        eprintln!(
                            "[cookies] shared session: failed to load {}: {} (starting fresh)",
                            path, e
                        );
                        CookieJar::new()
                    }
                }
            } else {
                CookieJar::new()
            };
            SharedSession {
                cookies: Arc::new(Mutex::new(initial_jar)),
                accept_ch: Arc::new(Mutex::new(HashSet::new())),
                dns: tcp::DnsCache::new(),
                alt_svc: AltSvcCache::new(),
            }
        })
        .clone()
}

/// Synchronously write a `document.cookie`-style raw cookie string into the
/// process-wide shared-session jar.
///
/// The nav loop's reload/refetch reads cookies from a `shared()` client (the
/// global session jar), but a `document.cookie` write from JS lands in the
/// per-thread `FETCH_CLIENT`, which can diverge from the global jar — so the
/// token a challenge deposits via `document.cookie` (e.g. AWS-WAF
/// `aws-waf-token`) never reached the reload. Writing here too guarantees the
/// session jar (and thus the reload GET) sees it. Honors deletions via
/// [`CookieJar::set_cookies`]. No-op under `BROWSER_OXIDE_NO_SHARED_SESSION`.
/// Uses `try_lock` (the jar is never held across an await during synchronous
/// JS execution); returns `false` only under genuine contention.
pub fn set_shared_cookie_sync(url: &Url, raw: &str) -> bool {
    if std::env::var("BROWSER_OXIDE_NO_SHARED_SESSION").is_ok() {
        return false;
    }
    let cookies = shared_session().cookies;
    let wrote = match cookies.try_lock() {
        Ok(mut jar) => {
            jar.set_cookies(url, &[raw.to_string()]);
            true
        }
        Err(_) => false,
    };
    wrote
}

#[derive(Clone)]
struct H1ConnectContext {
    tls_connector: Arc<SslConnector>,
    profile: StealthProfile,
    dns_cache: tcp::DnsCache,
    proxy: Option<proxy::ProxyConfig>,
    connect_timeout: Duration,
    /// Upper bound on one whole connection establishment (TCP + proxy + TLS).
    /// bb8 dials replacement H1 connections on a detached task that no request
    /// deadline can cancel, so a proxy that accepts and then stalls the TLS
    /// handshake would otherwise hold that socket and a pool slot forever.
    /// `None` keeps the upstream unbounded TLS handshake.
    establish_timeout: Option<Duration>,
}

async fn connect_tcp_with_context(
    profile: &StealthProfile,
    dns_cache: &tcp::DnsCache,
    proxy: Option<&proxy::ProxyConfig>,
    host: &str,
    port: u16,
    connect_timeout: Duration,
) -> Result<tokio::net::TcpStream, NetError> {
    let tcp_stream =
        tcp::connect_via_proxy(host, port, connect_timeout, Some(dns_cache), proxy).await?;

    let ttl = match profile.os_name.as_str() {
        "Windows" => 128,
        _ => 64,
    };
    let _ = tcp_stream.set_ttl(ttl);
    Ok(tcp_stream)
}

#[async_trait::async_trait]
impl h1_pool::H1Connector for H1ConnectContext {
    async fn connect(
        &self,
        origin: &h1_pool::H1Origin,
    ) -> Result<h1_pool::H1ConnectOutcome, NetError> {
        let establish = async {
            let tcp_stream = connect_tcp_with_context(
                &self.profile,
                &self.dns_cache,
                self.proxy.as_ref(),
                &origin.host,
                origin.port,
                self.connect_timeout,
            )
            .await?;
            let tls_stream =
                tls::connect_tls(&self.tls_connector, &self.profile, &origin.host, tcp_stream)
                    .await?;
            match classify_negotiated_alpn(tls::negotiated_alpn(&tls_stream))? {
                NegotiatedHttpProtocol::Http1 => Ok(h1_pool::H1ConnectOutcome::Http1(tls_stream)),
                NegotiatedHttpProtocol::Http2 => Ok(h1_pool::H1ConnectOutcome::ProtocolChangedToH2),
            }
        };
        match self.establish_timeout {
            None => establish.await,
            Some(limit) => tokio::time::timeout(limit, establish)
                .await
                .unwrap_or_else(|_| {
                    Err(NetError::Timeout(format!(
                        "connection to {}:{} not established within {} ms",
                        origin.host,
                        origin.port,
                        limit.as_millis()
                    )))
                }),
        }
    }
}

#[derive(Clone)]
pub struct HttpClient {
    tls_connector: Arc<SslConnector>,
    profile: StealthProfile,
    cookies: Arc<Mutex<CookieJar>>,
    pool: ConnectionPool,
    quic_pool: QuicPool,
    dns_cache: tcp::DnsCache,
    quic_client: Option<quic::QuicClient>,
    alt_svc_cache: AltSvcCache,
    /// Origins that have sent `Accept-CH` in a response. When an origin is
    /// present, subsequent requests to it use `chrome_headers_with_accept_ch()`
    /// which adds the full set of high-entropy Client Hints. Mirrors Chrome's
    /// behaviour: baseline 13 headers on first visit, full hints after opt-in.
    accept_ch_origins: Arc<Mutex<HashSet<String>>>,
    /// Origins whose TLS handshake selected HTTP/1.1 or omitted ALPN.
    /// Port is part of the identity so protocol memory cannot bleed between
    /// distinct HTTPS services on the same host.
    h1_only_origins: Arc<Mutex<HashSet<h1_pool::H1Origin>>>,
    /// Managed per-origin HTTP/1.1 pools. Negotiated first connections are
    /// injected directly; replacements use the exact same proxy/TCP/TLS path.
    h1_pools: h1_pool::H1PoolRegistry,
    /// Resolved proxy config. `BROWSER_OXIDE_PROXY` env var overrides
    /// `profile.proxy`. None = direct connect (the existing path). T1C.
    proxy: Option<proxy::ProxyConfig>,
    connect_timeout: Duration,
    establish_timeout: Option<Duration>,
}

impl HttpClient {
    /// Borrow this client's stealth profile (read-only). Useful for
    /// callers that need to spawn auxiliary clients with the same UA /
    /// locale / TLS profile (e.g., the sync-fetch op which builds a
    /// fresh client to avoid a connection-pool deadlock with the main
    /// runtime).
    pub fn profile(&self) -> &StealthProfile {
        &self.profile
    }

    pub fn cookies(&self) -> Arc<Mutex<CookieJar>> {
        self.cookies.clone()
    }

    pub fn accept_ch_origins(&self) -> Arc<Mutex<HashSet<String>>> {
        self.accept_ch_origins.clone()
    }

    pub fn dns_cache(&self) -> tcp::DnsCache {
        self.dns_cache.clone()
    }

    pub fn alt_svc_cache(&self) -> AltSvcCache {
        self.alt_svc_cache.clone()
    }

    /// Connect TCP and apply profile-specific TCP fingerprinting (TTL).
    pub(crate) async fn connect_tcp(
        &self,
        host: &str,
        port: u16,
    ) -> Result<tokio::net::TcpStream, NetError> {
        connect_tcp_with_context(
            &self.profile,
            &self.dns_cache,
            self.proxy.as_ref(),
            host,
            port,
            self.connect_timeout,
        )
        .await
    }

    /// Create a new client with the given stealth profile.
    pub fn new(profile: &StealthProfile) -> Result<Self, NetError> {
        Self::new_with_connect_timeout(profile, default_connect_timeout())
    }

    /// Create an isolated client with an explicit TCP/proxy CONNECT timeout.
    /// This preserves the default 10-second cold-navigation behavior while
    /// allowing admitted warm route sessions to fail over dead proxies faster.
    pub fn new_with_connect_timeout(
        profile: &StealthProfile,
        connect_timeout: Duration,
    ) -> Result<Self, NetError> {
        Self::new_with_timeouts(profile, connect_timeout, None)
    }

    /// Like [`Self::new_with_connect_timeout`], additionally bounding every
    /// connection establishment (TCP + proxy + TLS) by `establish_timeout`.
    /// Route sessions pass their whole-request budget here so a connection
    /// dialed on a pool's detached task cannot outlive the request that
    /// wanted it.
    pub fn new_with_timeouts(
        profile: &StealthProfile,
        connect_timeout: Duration,
        establish_timeout: Option<Duration>,
    ) -> Result<Self, NetError> {
        if connect_timeout.is_zero() {
            return Err(NetError::Tcp("connect timeout must be positive".into()));
        }
        if establish_timeout.is_some_and(|limit| limit.is_zero()) {
            return Err(NetError::Tcp("establish timeout must be positive".into()));
        }
        let connector = tls::chrome_connector(profile)?;
        let quic_client = quic::QuicClient::new().ok();

        let initial_jar = if let Ok(path) = std::env::var("BROWSER_OXIDE_COOKIE_JAR") {
            let p = std::path::PathBuf::from(&path);
            match CookieJar::load_from_file(&p) {
                Ok(jar) => {
                    eprintln!("[cookies] loaded persisted jar from {}", path);
                    jar
                }
                Err(e) => {
                    eprintln!("[cookies] failed to load {}: {} (starting fresh)", path, e);
                    CookieJar::new()
                }
            }
        } else {
            CookieJar::new()
        };

        let tls_connector = Arc::new(connector);
        let dns_cache = tcp::DnsCache::new();
        let proxy = match proxy::ProxyConfig::resolve(profile.proxy.as_deref()) {
            Ok(p) => {
                if let Some(ref pc) = p {
                    eprintln!(
                        "[proxy] active: scheme={}",
                        match pc {
                            proxy::ProxyConfig::Http { tls: true, .. } => "https",
                            proxy::ProxyConfig::Http { tls: false, .. } => "http",
                            proxy::ProxyConfig::Socks5 { .. } => "socks5",
                        }
                    );
                }
                p
            }
            Err(e) => {
                eprintln!("[proxy] WARN: failed to parse proxy URL: {e} (running direct)");
                None
            }
        };
        let h1_pools = h1_pool::H1PoolRegistry::new(Arc::new(H1ConnectContext {
            tls_connector: tls_connector.clone(),
            profile: profile.clone(),
            dns_cache: dns_cache.clone(),
            proxy: proxy.clone(),
            connect_timeout,
            establish_timeout,
        }));

        Ok(Self {
            tls_connector,
            profile: profile.clone(),
            cookies: Arc::new(Mutex::new(initial_jar)),
            pool: ConnectionPool::new(),
            quic_pool: QuicPool::default(),
            dns_cache,
            quic_client,
            alt_svc_cache: AltSvcCache::new(),
            accept_ch_origins: Arc::new(Mutex::new(HashSet::new())),
            h1_only_origins: Arc::new(Mutex::new(HashSet::new())),
            h1_pools,
            proxy,
            connect_timeout,
            establish_timeout,
        })
    }

    /// Build a client that participates in the process-wide
    /// [`SharedSession`] — cookies, DNS cache, Accept-CH origins, and
    /// Alt-Svc cache all persist across navigations.
    ///
    /// This is the production / benchmarking model: one user, one
    /// cookie jar, accumulating browsing history across page loads.
    /// Real browsers do this; without it, sites like amazon / yandex /
    /// homedepot / leboncoin / quora / adidas flag a fresh no-cookie
    /// client as a bot and serve a stub or a challenge page.
    ///
    /// The shared session is lazily initialized on first call. A
    /// `BROWSER_OXIDE_COOKIE_JAR=<path>` env var seeds the cookie jar from a
    /// previously-persisted file (preserved from the legacy `new()`
    /// path).
    pub fn shared(profile: &StealthProfile) -> Result<Self, NetError> {
        // A/B toggles for the SharedSession-bleed hypothesis on x-com
        // (THIN-BODY 69 mid-sweep, L3-RENDERED 274KB in isolation):
        //   BROWSER_OXIDE_NO_SHARED_SESSION=1     — fully isolated client
        //   BROWSER_OXIDE_NO_SHARED_COOKIES=1     — isolated cookies, shared accept_ch
        //   BROWSER_OXIDE_NO_SHARED_ACCEPT_CH=1   — shared cookies, isolated accept_ch
        if std::env::var("BROWSER_OXIDE_NO_SHARED_SESSION").is_ok() {
            return Self::new(profile);
        }
        let s = shared_session();
        let cookies = if std::env::var("BROWSER_OXIDE_NO_SHARED_COOKIES").is_ok() {
            Arc::new(Mutex::new(CookieJar::new()))
        } else {
            s.cookies
        };
        let accept_ch = if std::env::var("BROWSER_OXIDE_NO_SHARED_ACCEPT_CH").is_ok() {
            Arc::new(Mutex::new(HashSet::new()))
        } else {
            s.accept_ch
        };
        // Share the cookie jar and the Accept-CH origin set, but keep
        // DNS cache and Alt-Svc cache per-client. Real browsers share
        // cookies and Client-Hints opt-ins across tabs but DNS / Alt-Svc
        // are connection-level state that can leak per-IP routing across
        // unrelated origins (a challenge vendor flagged leboncoin when a shared
        // Alt-Svc cache routed us to a previously-throttled CDN node).
        Self::new_with_shared_state(
            profile,
            cookies,
            accept_ch,
            tcp::DnsCache::new(),
            AltSvcCache::new(),
        )
    }

    /// Create a new client that shares session state (cookies, DNS/H3
    /// caches, Accept-CH origins) with an existing one, but has its own
    /// connection pool to avoid deadlocks in synchronous contexts.
    pub fn new_with_shared_state(
        profile: &StealthProfile,
        cookies: Arc<Mutex<CookieJar>>,
        accept_ch: Arc<Mutex<HashSet<String>>>,
        dns: tcp::DnsCache,
        alt_svc: AltSvcCache,
    ) -> Result<Self, NetError> {
        let connector = tls::chrome_connector(profile)?;
        let quic_client = quic::QuicClient::new().ok();
        let tls_connector = Arc::new(connector);
        let proxy = proxy::ProxyConfig::resolve(profile.proxy.as_deref()).unwrap_or_default();
        let h1_pools = h1_pool::H1PoolRegistry::new(Arc::new(H1ConnectContext {
            tls_connector: tls_connector.clone(),
            profile: profile.clone(),
            dns_cache: dns.clone(),
            proxy: proxy.clone(),
            connect_timeout: default_connect_timeout(),
            establish_timeout: None,
        }));

        Ok(Self {
            tls_connector,
            profile: profile.clone(),
            cookies,
            pool: ConnectionPool::new(),
            quic_pool: QuicPool::default(),
            dns_cache: dns,
            quic_client,
            alt_svc_cache: alt_svc,
            accept_ch_origins: accept_ch,
            h1_only_origins: Arc::new(Mutex::new(HashSet::new())),
            h1_pools,
            proxy,
            connect_timeout: default_connect_timeout(),
            establish_timeout: None,
        })
    }

    /// Record that `host` has advertised `Accept-CH` so subsequent requests
    /// include the full high-entropy Client Hints set. Returns `true`
    /// if this is a new origin for which we just learned Accept-CH.
    async fn learn_accept_ch(&self, host: &str, headers: &HashMap<String, String>) -> bool {
        if headers.keys().any(|k| {
            let k = k.to_ascii_lowercase();
            k == "accept-ch" || k == "critical-ch"
        }) {
            let mut origins = self.accept_ch_origins.lock().await;
            if !origins.contains(host) {
                origins.insert(host.to_string());
                return true;
            }
        }
        false
    }

    /// Per W3 Client Hints Reliability spec
    /// (https://wicg.github.io/client-hints-infrastructure/#critical-ch),
    /// when a server sends `Critical-CH`, the browser MUST retry the
    /// request with the listed hints BEFORE rendering the response.
    /// Without this retry, the server treats the client as non-conformant
    /// (one challenge vendor serves the captcha; another
    /// returns 403; a third downgrades the response).
    fn needs_critical_ch_retry(headers: &HashMap<String, String>) -> bool {
        headers
            .keys()
            .any(|k| k.eq_ignore_ascii_case("critical-ch"))
    }

    /// Return `true` if `host` has previously sent `Accept-CH`.
    pub async fn has_accept_ch(&self, host: &str) -> bool {
        self.accept_ch_origins.lock().await.contains(host)
    }

    /// Fetch the challenge vendor's `/mfc` endpoint for `host` if we have a
    /// session with a known tenant prefix and don't yet have an fc token.
    /// On success, stores `x-kpsdk-fc` from the response in the session.
    /// Previously raced the page's ips.js by fetching /mfc from Rust with a
    /// hardcoded `x-kpsdk-dt` literal. That token is per-session and derived
    /// inside the ips.js VM; hardcoding it caused the vendor to refuse to issue
    /// `x-kpsdk-fc` (and exposed an obvious bot signature: every session
    /// presented the same dt value).
    ///
    /// The page's own ips.js fetches /mfc with the correct session-derived
    /// headers via window.fetch(), and our `learn_from_headers` already
    /// extracts `x-kpsdk-fc` from any response that carries it. So the right
    /// behaviour is to do nothing here — let the page run.
    /// Try HTTP/3 for an HTTPS URL. Returns Ok if successful, Err to fall back.
    async fn try_h3_request(
        &self,
        url: &str,
        method: Method,
        extra_headers: &[(String, String)],
    ) -> Result<Response, NetError> {
        // Belt-and-suspenders: even if something populates the cache, never
        // emit a QUIC handshake when allow_http3=false. See learn_alt_svc()
        // for the full rationale.
        if !self.profile.allow_http3 {
            return Err(NetError::Quic("h3 disabled by profile".into()));
        }
        let parsed = Url::parse(url).map_err(|e| NetError::Quic(e.to_string()))?;
        if parsed.scheme() != "https" {
            return Err(NetError::Quic("not HTTPS".into()));
        }

        let host = parsed
            .host_str()
            .ok_or_else(|| NetError::Quic("no host".into()))?;
        let cached_port = self.alt_svc_cache.lookup(host).await;
        let port = cached_port.ok_or_else(|| NetError::Quic("not in alt-svc cache".into()))?;

        let quic = self
            .quic_client
            .as_ref()
            .ok_or_else(|| NetError::Quic("no quic client".into()))?;

        // Try pooled connection first, then create new
        let conn = if let Some(conn) = self.quic_pool.get(host, port).await {
            conn
        } else {
            let conn =
                tokio::time::timeout(std::time::Duration::from_secs(3), quic.connect(host, port))
                    .await
                    .map_err(|_| NetError::Quic("connect timeout".into()))?
                    .map_err(|e| NetError::Quic(e.to_string()))?;
            self.quic_pool.put(host, port, conn.clone()).await;
            conn
        };

        let (resp, alt_svc) =
            h3_request::h3_request(conn, &parsed, method, &self.profile, extra_headers).await?;

        // Update cache from response
        if let Some(alt_svc_header) = &alt_svc {
            if let Some((port, max_age)) = alt_svc::parse_alt_svc(alt_svc_header) {
                self.alt_svc_cache.insert(host, port, max_age).await;
            }
        }

        Ok(resp)
    }

    /// Learn h3 support from a response's Alt-Svc header.
    ///
    /// When `profile.allow_http3 = false` (the default)
    /// we DO NOT cache the h3 alternative. Reason: vanilla `quinn-proto 0.11`
    /// emits transport_parameters in a *random* order with a *random* GREASE
    /// TP per handshake. Real Chrome uses a deterministic fixed order — so
    /// upgrading to QUIC with our current stack would emit a uniquely-
    /// distinguishable browser_oxide signature. Until we vendor-fork
    /// quinn-proto with a Chrome-fixed-order patch, advertising h3 is worse
    /// than not speaking it at all.
    async fn learn_alt_svc(&self, url: &str, resp_headers: &HashMap<String, String>) {
        if !self.profile.allow_http3 {
            return;
        }
        if let Some(alt_svc_header) = resp_headers.get("alt-svc") {
            if let Some((port, max_age)) = alt_svc::parse_alt_svc(alt_svc_header) {
                if let Ok(parsed) = Url::parse(url) {
                    if let Some(host) = parsed.host_str() {
                        self.alt_svc_cache.insert(host, port, max_age).await;
                    }
                }
            }
        }
    }

    /// Inject cookies from external sources (e.g., JS document.cookie).
    pub async fn inject_cookies(&self, url: &Url, cookies: &[String]) {
        let mut jar = self.cookies.lock().await;
        jar.set_cookies(url, cookies);
    }

    /// Connect TCP+TLS and perform HTTP/2 handshake, returning a sender.
    /// Also spawns the connection driver task. If ALPN selects HTTP/1.1 (or
    /// the server omits ALPN), preserve that already-negotiated TLS stream for
    /// the existing H1 fallback path instead of throwing it away and repeating
    /// TCP+TLS. The advertised ALPN vector is unchanged, preserving the browser
    /// TLS fingerprint.
    async fn connect_h2(&self, host: &str, port: u16) -> Result<SendRequest<Bytes>, NetError> {
        match self.establish_timeout {
            None => self.connect_h2_unbounded(host, port).await,
            Some(limit) => tokio::time::timeout(limit, self.connect_h2_unbounded(host, port))
                .await
                .unwrap_or_else(|_| {
                    Err(NetError::Timeout(format!(
                        "connection to {host}:{port} not established within {} ms",
                        limit.as_millis()
                    )))
                }),
        }
    }

    async fn connect_h2_unbounded(
        &self,
        host: &str,
        port: u16,
    ) -> Result<SendRequest<Bytes>, NetError> {
        let tcp_stream = self.connect_tcp(host, port).await?;
        let tls_stream =
            tls::connect_tls(&self.tls_connector, &self.profile, host, tcp_stream).await?;

        let alpn = tls::negotiated_alpn(&tls_stream).map(<[u8]>::to_vec);
        match classify_negotiated_alpn(alpn.as_deref())? {
            NegotiatedHttpProtocol::Http2 => {}
            NegotiatedHttpProtocol::Http1 => {
                let origin = h1_pool::H1Origin::new(host, port);
                self.h1_only_origins.lock().await.insert(origin.clone());
                self.h1_pools.add_negotiated(&origin, tls_stream).await?;
                let selected = alpn
                    .as_deref()
                    .map(String::from_utf8_lossy)
                    .map(|value| value.into_owned())
                    .unwrap_or_else(|| "none (HTTP/1.1 fallback)".to_string());
                return Err(NetError::Http(format!(
                    "ALPN selected {selected}; HTTP/1.1 fallback is ready"
                )));
            }
        }

        let (sender, conn) = h2_client::handshake(tls_stream, &self.profile).await?;

        tokio::spawn(async move {
            if let Err(e) = conn.await {
                eprintln!("HTTP/2 connection error: {e}");
            }
        });

        self.pool.put(host, port, sender.clone()).await;

        Ok(sender)
    }

    async fn checkout_h1(
        &self,
        origin: &h1_pool::H1Origin,
    ) -> Result<bb8::PooledConnection<'static, h1_pool::H1ConnectionManager>, NetError> {
        let mut connection = self.h1_pools.checkout(origin).await?;
        if connection.protocol_changed_to_h2 {
            connection.broken = true;
            drop(connection);
            self.h1_only_origins.lock().await.remove(origin);
            self.h1_pools.remove(origin)?;
            return Err(NetError::ProtocolChangedToH2 {
                host: origin.host.clone(),
                port: origin.port,
            });
        }
        if let Some(error) = connection.connect_error.take() {
            connection.broken = true;
            return Err(error);
        }
        if connection.stream.is_none() {
            connection.broken = true;
            return Err(NetError::Http(
                "h1 pool returned a connection without a transport stream".into(),
            ));
        }
        Ok(connection)
    }

    async fn send_h1_request(
        &self,
        origin: &h1_pool::H1Origin,
        path: &str,
        headers: &[(String, String)],
        request: H1RequestKind<'_>,
        replay_policy: ReplayPolicy,
    ) -> Result<h1_client::RawResponse, NetError> {
        for attempt in 0..2 {
            let mut connection = self.checkout_h1(origin).await?;
            let reused = connection.requests_served > 0;
            connection.requests_served += 1;
            // Cancellation safety: if this future is dropped mid-request (a caller
            // deadline), the lease returns to bb8 on drop. Mark it broken for the
            // duration of the exchange so a half-written request or unread response
            // is discarded instead of handed to the next request as idle.
            connection.broken = true;

            let result = {
                let stream = connection.stream_mut()?;
                match request {
                    H1RequestKind::Get => {
                        h1_client::send_get(stream, &origin.host, path, headers).await
                    }
                    H1RequestKind::Post(body) => {
                        h1_client::send_post(stream, &origin.host, path, headers, body).await
                    }
                }
            };

            match result {
                Ok(raw) => {
                    connection.broken = !raw.connection_reusable;
                    return Ok(raw);
                }
                Err(error) => {
                    connection.broken = true;
                    drop(connection);
                    let may_retry = replay_policy == ReplayPolicy::RetryOnceIfIdempotent
                        && reused
                        && attempt == 0;
                    if may_retry {
                        continue;
                    }
                    return Err(error);
                }
            }
        }
        unreachable!("H1 replay loop is bounded to at most two attempts")
    }

    async fn h1_get_or_retry_h2(
        &self,
        origin: &h1_pool::H1Origin,
        parsed: &Url,
        path: &str,
        headers: &[(String, String)],
        url: &str,
    ) -> Result<Response, NetError> {
        match self
            .send_h1_request(
                origin,
                path,
                headers,
                H1RequestKind::Get,
                ReplayPolicy::RetryOnceIfIdempotent,
            )
            .await
        {
            Ok(raw) => self.build_response_from_raw(raw, url).await,
            Err(NetError::ProtocolChangedToH2 { .. }) => {
                let mut sender = self.get_sender(&origin.host, origin.port).await?;
                let (parts, body) =
                    h2_client::send_get(&mut sender, parsed.as_str(), &origin.host, headers)
                        .await?;
                self.build_response(parts, body, url).await
            }
            Err(error) => Err(error),
        }
    }

    async fn h1_post_or_retry_h2(
        &self,
        origin: &h1_pool::H1Origin,
        parsed: &Url,
        path: &str,
        headers: &[(String, String)],
        body: &[u8],
        url: &str,
    ) -> Result<Response, NetError> {
        match self
            .send_h1_request(
                origin,
                path,
                headers,
                H1RequestKind::Post(body),
                ReplayPolicy::Never,
            )
            .await
        {
            Ok(raw) => self.build_response_from_raw(raw, url).await,
            Err(NetError::ProtocolChangedToH2 { .. }) => {
                let mut sender = self.get_sender(&origin.host, origin.port).await?;
                let (parts, response_body) =
                    h2_client::send_post(&mut sender, parsed.as_str(), &origin.host, headers, body)
                        .await?;
                self.build_response(parts, response_body, url).await
            }
            Err(error) => Err(error),
        }
    }

    /// Drop every pooled transport connection (HTTP/2 senders, HTTP/1.1
    /// pools, QUIC connections) while keeping cookies, DNS, Alt-Svc and
    /// protocol knowledge. Used after a caller deadline cancelled an
    /// in-flight request: a connection that stalled once is not reused, and
    /// dropping the last handle closes its socket.
    pub async fn discard_pooled_connections(&self) {
        self.pool.clear().await;
        self.quic_pool.clear().await;
        self.h1_pools.clear();
    }

    /// Pre-establish a TCP+TLS+HTTP/2 connection to a host.
    /// The connection is stored in the pool for future requests.
    pub async fn preconnect(&self, host: &str, port: u16) -> Result<(), NetError> {
        if self.pool.get(host, port).await.is_some() {
            return Ok(());
        }
        self.connect_h2(host, port).await?;
        Ok(())
    }

    /// Get or create an HTTP/2 sender for the given host.
    async fn get_sender(&self, host: &str, port: u16) -> Result<SendRequest<Bytes>, NetError> {
        // Check pool first
        if let Some(sender) = self.pool.get(host, port).await {
            self.pool.touch(host, port).await;
            return Ok(sender);
        }
        // An origin whose TCP/proxy connect just failed is not retried for a short while:
        // pages pull the same dead analytics host many times, and each retry would wait out
        // the full connect timeout again while the page's scripts block on it.
        if let Some(err) = unreachable_origin_error(self.proxy_key(), host, port) {
            return Err(err);
        }
        // Known h1-only host: skip the doomed h2 connect (which would do a full
        // TLS handshake only to fail the ALPN check). Fail fast so the caller
        // goes straight to its h1 fallback path.
        let origin = h1_pool::H1Origin::new(host, port);
        if self.h1_only_origins.lock().await.contains(&origin) {
            return Err(NetError::Http("origin is http/1.1 only (cached)".into()));
        }
        let result = self.connect_h2(host, port).await;
        if let Err(NetError::Tcp(msg)) = &result {
            record_unreachable_origin(self.proxy_key(), host, port, msg);
        }
        result
    }

    fn proxy_key(&self) -> String {
        self.profile.proxy.clone().unwrap_or_default()
    }

    /// Perform a GET request. Tries HTTP/3 if available, falls back to HTTP/2.
    pub async fn get(&self, url: &str) -> Result<Response, NetError> {
        self.get_with_headers(url, &[]).await
    }

    /// Fetch-API-style GET: uses `chrome_headers_fetch` (accept: */*, no
    /// upgrade-insecure-requests, sec-fetch-dest: empty, etc.) as the base
    /// header set, with caller's extras merged in. `origin` is the page's
    /// origin string (e.g. `"https://www.example.com"`); if `None`, the
    /// request looks like it came from a `no-origin` context (first navigation).
    pub async fn fetch_get(
        &self,
        url: &str,
        extra_headers: &[(String, String)],
        origin: Option<&str>,
    ) -> Result<Response, NetError> {
        let mut hdrs = headers::nav_headers_fetch(&self.profile, url, origin);
        merge_headers(&mut hdrs, extra_headers);
        self.get_with_exact_headers(url, &hdrs).await
    }

    /// Fetch-API-style POST with raw bytes.
    pub async fn fetch_post_bytes(
        &self,
        url: &str,
        body: &[u8],
        extra_headers: &[(String, String)],
        origin: Option<&str>,
    ) -> Result<Response, NetError> {
        let mut hdrs = headers::nav_headers_fetch(&self.profile, url, origin);
        merge_headers(&mut hdrs, extra_headers);
        self.post_bytes_with_exact_headers(url, body, &hdrs).await
    }

    /// GET with the caller's exact header set — NO chrome_headers overlay.
    /// Used for "reload" flavors where sec-fetch-user must be omitted
    /// (chrome_headers always adds it). The caller is responsible for
    /// providing user-agent, accept, etc. Cookies are still auto-injected
    /// from the jar unless the caller already included a Cookie header.
    pub async fn get_with_exact_headers(
        &self,
        url: &str,
        headers: &[(String, String)],
    ) -> Result<Response, NetError> {
        let parsed = Url::parse(url)?;
        let host = parsed
            .host_str()
            .ok_or_else(|| NetError::Http(format!("no host in URL: {url}")))?;
        let port = parsed.port().unwrap_or(443);

        let mut hdrs: Vec<(String, String)> = headers
            .iter()
            .filter(|(k, _)| {
                let lower = k.to_ascii_lowercase();
                !lower.starts_with(':') && lower != "host" && lower != "connection"
            })
            .map(|(k, v)| (k.to_ascii_lowercase(), v.clone()))
            .collect();

        if !has_header(&hdrs, "cookie") {
            let jar = self.cookies.lock().await;
            if let Some(cookie_str) = jar.cookies_for(&parsed) {
                insert_before_priority(&mut hdrs, "cookie".to_string(), cookie_str);
            }
        }

        let response = 'h2: {
            for attempt in 0..2 {
                let sender_res = self.get_sender(host, port).await;
                let mut sender = match sender_res {
                    Ok(s) => s,
                    Err(e) => {
                        // A TCP/proxy connect failure is not a protocol mismatch; the H1 path
                        // would dial the same unreachable origin and wait out the timeout again.
                        if matches!(e, NetError::Tcp(_)) {
                            return Err(e);
                        }
                        eprintln!(
                            "[net] H2 unavailable for {}; falling back to H1: {}",
                            host, e
                        );
                        break 'h2 None;
                    }
                };
                let uri = parsed.as_str();
                if uri.contains("/mfc")
                    || uri.contains("/akam/13")
                    || uri.contains("/tl")
                    || uri.contains("/r")
                {
                    eprintln!("[net] sending request to {} with headers: {:?}", uri, hdrs);
                }
                match h2_client::send_get(&mut sender, uri, host, &hdrs).await {
                    Ok((parts, body)) => {
                        let resp = self.build_response(parts, body, url).await?;
                        break 'h2 Some(resp);
                    }
                    Err(e) if attempt == 0 && is_stale_conn_error(&e) => {
                        self.pool.evict(host, port).await;
                        continue;
                    }
                    Err(e) => return Err(e),
                }
            }
            None
        };
        let response = match response {
            Some(r) => r,
            None => {
                let origin = h1_pool::H1Origin::new(host, port);
                let path = if parsed.query().is_some() {
                    format!("{}?{}", parsed.path(), parsed.query().unwrap())
                } else {
                    parsed.path().to_string()
                };
                if url.contains("/mfc")
                    || url.contains("/akam/13")
                    || url.contains("/tl")
                    || url.contains("/r")
                {
                    eprintln!(
                        "[net] sending H1 request to {} with headers: {:?}",
                        url, hdrs
                    );
                }
                self.h1_get_or_retry_h2(&origin, &parsed, &path, &hdrs, url)
                    .await?
            }
        };
        self.learn_alt_svc(url, &response.headers).await;
        let upgrade = self.learn_accept_ch(host, &response.headers).await;
        self.store_set_cookies(&parsed, &response.set_cookies).await;

        let mut final_response = response;
        final_response.accept_ch_upgrade = upgrade;
        Ok(final_response)
    }

    /// GET follow for exact-header requests.
    pub async fn get_follow_exact_headers(
        &self,
        url: &str,
        headers: &[(String, String)],
        max_redirects: u8,
    ) -> Result<Response, NetError> {
        let mut current_url = url.to_string();
        for _ in 0..max_redirects {
            let resp = self.get_with_exact_headers(&current_url, headers).await?;
            if matches!(resp.status, 301 | 302 | 303 | 307 | 308) {
                if let Some(loc) = resp.headers.get("location") {
                    current_url = resolve_redirect(&current_url, loc)?;
                    continue;
                }
            }
            return Ok(resp);
        }
        self.get_with_exact_headers(&current_url, headers).await
    }

    /// GET with caller-provided extra headers (e.g., from JS fetch init.headers).
    /// Extra headers override any matching profile headers (case-insensitive match).
    pub async fn get_with_headers(
        &self,
        url: &str,
        extra_headers: &[(String, String)],
    ) -> Result<Response, NetError> {
        // Try HTTP/3 first
        if let Ok(resp) = self.try_h3_request(url, Method::Get, extra_headers).await {
            return Ok(resp);
        }

        let parsed = Url::parse(url)?;
        let host = parsed
            .host_str()
            .ok_or_else(|| NetError::Http(format!("no host in URL: {url}")))?;
        let port = parsed.port().unwrap_or(443);

        // Browser-aware nav headers. For Chrome, may upgrade to high-entropy
        // Client Hints if this origin has sent Accept-CH. Firefox profiles
        // skip the upgrade (Firefox has no Client Hints).
        // `nav_headers_for_url` swaps in a regional `accept-language` when
        // the host's TLD has a documented expectation (amazon-fr → fr-FR…).
        let accept_ch_upgraded = self.has_accept_ch(host).await;
        let mut hdrs = headers::nav_headers_for_url(&self.profile, url, accept_ch_upgraded);
        merge_headers(&mut hdrs, extra_headers);

        // Add cookies (unless caller already supplied one)
        if !has_header(&hdrs, "cookie") {
            let jar = self.cookies.lock().await;
            if let Some(cookie_str) = jar.cookies_for(&parsed) {
                insert_before_priority(&mut hdrs, "cookie".to_string(), cookie_str);
            }
        }

        // Try HTTP/2 with automatic stale-connection recovery. If the pooled
        // connection has been closed by the server (GOAWAY), retry once with
        // a fresh connection.
        let response = 'h2: {
            for attempt in 0..2 {
                let sender_res = self.get_sender(host, port).await;
                let mut sender = match sender_res {
                    Ok(s) => s,
                    Err(e) => {
                        // A TCP/proxy connect failure is not a protocol mismatch; the H1 path
                        // would dial the same unreachable origin and wait out the timeout again.
                        if matches!(e, NetError::Tcp(_)) {
                            return Err(e);
                        }
                        eprintln!(
                            "[net] H2 unavailable for {}; falling back to H1: {}",
                            host, e
                        );
                        break 'h2 None;
                    }
                };
                let uri = parsed.as_str();
                if uri.contains("/mfc")
                    || uri.contains("/akam/13")
                    || uri.contains("/tl")
                    || uri.contains("/r")
                {
                    eprintln!("[net] sending request to {} with headers: {:?}", uri, hdrs);
                }
                match h2_client::send_get(&mut sender, uri, host, &hdrs).await {
                    Ok((parts, body)) => {
                        let resp = self.build_response(parts, body, url).await?;
                        break 'h2 Some(resp);
                    }
                    Err(e) if attempt == 0 && is_stale_conn_error(&e) => {
                        // Evict the dead connection from the pool and try once more.
                        self.pool.evict(host, port).await;
                        continue;
                    }
                    Err(e) => return Err(e),
                }
            }
            None
        };

        let response = match response {
            Some(r) => r,
            None => {
                // HTTP/1.1 fallback
                let origin = h1_pool::H1Origin::new(host, port);
                let path = if parsed.query().is_some() {
                    format!("{}?{}", parsed.path(), parsed.query().unwrap())
                } else {
                    parsed.path().to_string()
                };
                if url.contains("/mfc")
                    || url.contains("/akam/13")
                    || url.contains("/tl")
                    || url.contains("/r")
                {
                    eprintln!(
                        "[net] sending H1 request to {} with headers: {:?}",
                        url, hdrs
                    );
                }
                self.h1_get_or_retry_h2(&origin, &parsed, &path, &hdrs, url)
                    .await?
            }
        };

        // Learn Alt-Svc from response
        self.learn_alt_svc(url, &response.headers).await;

        // Learn the challenge vendor's session from the response (look for x-kpsdk-cr + x-kpsdk-st).
        let upgrade = self.learn_accept_ch(host, &response.headers).await;

        // Store Set-Cookie from response into jar
        self.store_set_cookies(&parsed, &response.set_cookies).await;

        // Critical-CH per W3 spec: when the server demands immediate-retry
        // hints AND we weren't already sending full CH, retry the same
        // URL once with the high-entropy hints. Some challenge vendors
        // (e.g. on udemy.com, yelp/leboncoin/etsy/wsj)
        // both send Critical-CH; without an immediate retry they treat
        // us as non-Chrome and serve the captcha. One-shot to avoid loops.
        if !accept_ch_upgraded && Self::needs_critical_ch_retry(&response.headers) {
            return Box::pin(self.get_with_headers(url, extra_headers)).await;
        }

        let mut final_response = response;
        final_response.accept_ch_upgrade = upgrade;
        Ok(final_response)
    }

    /// Store all Set-Cookie headers from a response into the cookie jar.
    async fn store_set_cookies(&self, url: &Url, set_cookies: &[String]) {
        if set_cookies.is_empty() {
            return;
        }
        let mut jar = self.cookies.lock().await;
        jar.set_cookies(url, set_cookies);
        // Persist if BROWSER_OXIDE_COOKIE_JAR is set. Atomic write (tempfile +
        // rename) so concurrent runs don't tear the file.
        if let Ok(path) = std::env::var("BROWSER_OXIDE_COOKIE_JAR") {
            let p = std::path::PathBuf::from(&path);
            if let Err(e) = jar.save_to_file(&p) {
                eprintln!("[cookies] save_to_file({}) failed: {}", path, e);
            }
        }
    }

    /// GET with explicit redirect following.
    /// Perform a GET request, following redirects up to `max_redirects`.
    /// Set `BROWSER_OXIDE_DEBUG_REDIRECTS=1` for hop-by-hop tracing.
    pub async fn get_follow(&self, url: &str, max_redirects: u8) -> Result<Response, NetError> {
        let debug = std::env::var("BROWSER_OXIDE_DEBUG_REDIRECTS").is_ok();
        let mut current_url = url.to_string();
        for hop in 0..max_redirects {
            if debug {
                eprintln!("[redirect] hop={} GET {}", hop, current_url);
            }
            let resp = self.get(&current_url).await?;
            if debug {
                let body_len = resp.body.len();
                let cookies: Vec<&str> = resp
                    .set_cookies
                    .iter()
                    .map(|s| s.split(';').next().unwrap_or("").trim())
                    .collect();
                eprintln!(
                    "[redirect]   <- status={} body_len={} location={:?} set-cookies={:?}",
                    resp.status,
                    body_len,
                    resp.headers.get("location"),
                    cookies
                );
            }

            if matches!(resp.status, 301 | 302 | 303 | 307 | 308) {
                if let Some(loc) = resp.headers.get("location") {
                    let next_url = resolve_redirect(&current_url, loc)?;
                    // For 301, 302, 303 redirects from a GET, we just continue with another GET.
                    // For 307, 308, we MUST preserve the method (GET), which self.get() does.
                    current_url = next_url;
                    continue;
                }
            }
            return Ok(resp);
        }
        if debug {
            eprintln!(
                "[redirect] hit max_redirects={}, final GET {}",
                max_redirects, current_url
            );
        }
        self.get(&current_url).await
    }

    /// Follow redirects within the starting site and return the first target
    /// that leaves that site without fetching the external destination.
    pub async fn get_follow_until_site_change(
        &self,
        url: &str,
        max_redirects: u8,
    ) -> Result<Response, NetError> {
        let start_url = Url::parse(url)?;
        let mut current_url = url.to_string();
        for _ in 0..max_redirects {
            let mut resp = self.get(&current_url).await?;
            if matches!(resp.status, 301 | 302 | 303 | 307 | 308) {
                if let Some(loc) = resp.headers.get("location") {
                    let next_url = resolve_redirect(&current_url, loc)?;
                    let next = Url::parse(&next_url)?;
                    if !headers::same_site(&start_url, &next) {
                        resp.url = next_url;
                        return Ok(resp);
                    }
                    current_url = next_url;
                    continue;
                }
            }
            return Ok(resp);
        }
        self.get(&current_url).await
    }

    /// Perform a GET request, following redirects, with extra headers.
    pub async fn get_follow_with_headers(
        &self,
        url: &str,
        extra_headers: &[(String, String)],
        max_redirects: u8,
    ) -> Result<Response, NetError> {
        let mut current_url = url.to_string();
        for _ in 0..max_redirects {
            // Re-apply headers to each hop
            let resp = self.get_with_headers(&current_url, extra_headers).await?;

            if matches!(resp.status, 301 | 302 | 303 | 307 | 308) {
                if let Some(loc) = resp.headers.get("location") {
                    current_url = resolve_redirect(&current_url, loc)?;
                    continue;
                }
            }
            return Ok(resp);
        }
        self.get_with_headers(&current_url, extra_headers).await
    }

    /// Perform a POST request, following redirects.
    /// DDoS-Guard (ozon.ru) returns 307 on POST /abt/result, which requires
    /// re-POSTing the body to the new location.
    pub async fn post_follow(
        &self,
        url: &str,
        body: &str,
        max_redirects: u8,
    ) -> Result<Response, NetError> {
        self.post_bytes_follow(url, body.as_bytes(), &[], max_redirects)
            .await
    }

    /// POST with raw bytes and redirects.
    pub async fn post_bytes_follow(
        &self,
        url: &str,
        body: &[u8],
        extra_headers: &[(String, String)],
        max_redirects: u8,
    ) -> Result<Response, NetError> {
        let mut current_url = url.to_string();
        for _ in 0..max_redirects {
            let resp = self
                .post_bytes_with_headers(&current_url, body, extra_headers)
                .await?;

            if matches!(resp.status, 301 | 302 | 303 | 307 | 308) {
                if let Some(loc) = resp.headers.get("location") {
                    let next_url = resolve_redirect(&current_url, loc)?;
                    if matches!(resp.status, 307 | 308) {
                        // 307/308: MUST re-POST the same body to the new location.
                        current_url = next_url;
                        continue;
                    } else {
                        // 301/302/303: Standard behavior is to switch to GET.
                        return self.get_follow(&next_url, max_redirects - 1).await;
                    }
                }
            }
            return Ok(resp);
        }
        self.post_bytes_with_headers(&current_url, body, extra_headers)
            .await
    }

    /// Perform a POST request.
    pub async fn post(&self, url: &str, body: &str) -> Result<Response, NetError> {
        self.post_with_headers(url, body, &[]).await
    }

    /// POST with caller-provided extra headers (e.g., Content-Type from JS fetch).
    pub async fn post_with_headers(
        &self,
        url: &str,
        body: &str,
        extra_headers: &[(String, String)],
    ) -> Result<Response, NetError> {
        self.post_bytes_with_headers(url, body.as_bytes(), extra_headers)
            .await
    }

    pub async fn post_bytes_with_exact_headers_direct(
        &self,
        url: &str,
        body: &[u8],
        headers: &[(String, String)],
    ) -> Result<Response, NetError> {
        let parsed = Url::parse(url)?;
        let host = parsed
            .host_str()
            .ok_or_else(|| NetError::Http(format!("no host in URL: {url}")))?;
        let port = parsed.port().unwrap_or(443);
        let path = if let Some(q) = parsed.query() {
            format!("{}?{}", parsed.path(), q)
        } else {
            parsed.path().to_string()
        };

        let mut hdrs: Vec<(String, String)> = headers
            .iter()
            .filter(|(k, _)| {
                let lower = k.to_ascii_lowercase();
                !lower.starts_with(':') && lower != "host" && lower != "connection"
            })
            .map(|(k, v)| (k.to_ascii_lowercase(), v.clone()))
            .collect();

        // Add cookies
        let jar = self.cookies.lock().await;
        if let Some(cookie_str) = jar.cookies_for(&parsed) {
            if !has_header(&hdrs, "cookie") {
                hdrs.push(("cookie".to_string(), cookie_str));
            }
        }
        drop(jar);

        let tcp_stream = self.connect_tcp(host, port).await?;
        let connector = tls::chrome_connector(&self.profile)?;
        let mut tls_stream = tls::connect_tls(&connector, &self.profile, host, tcp_stream).await?;

        let raw = h1_client::send_post(&mut tls_stream, host, &path, &hdrs, body).await?;
        self.build_response_from_raw(raw, url).await
    }

    /// POST with a raw byte body and ONLY the caller-provided headers plus cookies.
    pub async fn post_bytes_with_exact_headers(
        &self,
        url: &str,
        body: &[u8],
        headers: &[(String, String)],
    ) -> Result<Response, NetError> {
        let parsed = Url::parse(url)?;
        let host = parsed
            .host_str()
            .ok_or_else(|| NetError::Http(format!("no host in URL: {url}")))?;
        let port = parsed.port().unwrap_or(443);

        let mut hdrs: Vec<(String, String)> = headers
            .iter()
            .filter(|(k, _)| {
                let lower = k.to_ascii_lowercase();
                !lower.starts_with(':') && lower != "host" && lower != "connection"
            })
            .map(|(k, v)| (k.to_ascii_lowercase(), v.clone()))
            .collect();

        // Add cookies (unless already supplied)
        if !has_header(&hdrs, "cookie") {
            let jar = self.cookies.lock().await;
            if let Some(cookie_str) = jar.cookies_for(&parsed) {
                hdrs.push(("cookie".to_string(), cookie_str));
            }
        }

        // Env-gated POST body dump
        if let Ok(dir) = std::env::var("BROWSER_OXIDE_DUMP_POST_DIR") {
            use std::io::Write;
            let _ = std::fs::create_dir_all(&dir);
            let counter_path = format!("{}/.counter", dir);
            let next: usize = std::fs::read_to_string(&counter_path)
                .ok()
                .and_then(|s| s.trim().parse().ok())
                .unwrap_or(0)
                + 1;
            let _ = std::fs::write(&counter_path, next.to_string());
            let stem = format!("{}/{:03}", dir, next);
            if let Ok(mut f) = std::fs::File::create(format!("{stem}.body")) {
                let _ = f.write_all(body);
            }
            let mut meta = String::new();
            meta.push_str("{\n");
            meta.push_str(&format!(
                "  \"url\": {},\n",
                serde_json::to_string(url).unwrap_or_else(|_| "\"\"".into())
            ));
            meta.push_str(&format!("  \"body_len\": {},\n", body.len()));
            meta.push_str("  \"headers\": {\n");
            for (i, (k, v)) in hdrs.iter().enumerate() {
                let trailing = if i + 1 == hdrs.len() { "" } else { "," };
                meta.push_str(&format!(
                    "    {}: {}{}\n",
                    serde_json::to_string(k).unwrap_or_else(|_| "\"\"".into()),
                    serde_json::to_string(v).unwrap_or_else(|_| "\"\"".into()),
                    trailing
                ));
            }
            meta.push_str("  }\n}\n");
            let _ = std::fs::write(format!("{stem}.meta.json"), meta);
        }

        let response = 'h2: {
            for attempt in 0..2 {
                let sender_res = self.get_sender(host, port).await;
                let mut sender = match sender_res {
                    Ok(s) => s,
                    Err(e) => {
                        // A TCP/proxy connect failure is not a protocol mismatch; the H1 path
                        // would dial the same unreachable origin and wait out the timeout again.
                        if matches!(e, NetError::Tcp(_)) {
                            return Err(e);
                        }
                        eprintln!(
                            "[net] H2 unavailable for {}; falling back to H1: {}",
                            host, e
                        );
                        break 'h2 None;
                    }
                };
                let uri = parsed.as_str();
                if uri.contains("/mfc")
                    || uri.contains("/akam/13")
                    || uri.contains("/tl")
                    || uri.contains("/r")
                {
                    eprintln!(
                        "[net] sending H2 request to {} with headers: {:?}",
                        uri, hdrs
                    );
                }
                match h2_client::send_post(&mut sender, uri, host, &hdrs, body).await {
                    Ok((parts, resp_body)) => {
                        let resp = self.build_response(parts, resp_body, url).await?;
                        break 'h2 Some(resp);
                    }
                    Err(e) if attempt == 0 && is_stale_conn_error(&e) => {
                        self.pool.evict(host, port).await;
                        continue;
                    }
                    Err(e) => {
                        eprintln!("[net] H2 POST failed for {}: {}", uri, e);
                    }
                }
            }
            None
        };

        let response = match response {
            Some(r) => r,
            None => {
                let origin = h1_pool::H1Origin::new(host, port);
                let path = if parsed.query().is_some() {
                    format!("{}?{}", parsed.path(), parsed.query().unwrap())
                } else {
                    parsed.path().to_string()
                };
                if url.contains("/mfc")
                    || url.contains("/akam/13")
                    || url.contains("/tl")
                    || url.contains("/r")
                {
                    eprintln!(
                        "[net] sending H1 request to {} with headers: {:?}",
                        url, hdrs
                    );
                }
                self.h1_post_or_retry_h2(&origin, &parsed, &path, &hdrs, body, url)
                    .await?
            }
        };

        let upgrade = self.learn_accept_ch(host, &response.headers).await;
        self.store_set_cookies(&parsed, &response.set_cookies).await;

        let mut final_response = response;
        final_response.accept_ch_upgrade = upgrade;

        Ok(final_response)
    }

    /// POST with a raw byte body and caller-provided headers. The binary-
    /// safe variant of `post_with_headers` — preserves the byte payload
    /// exactly instead of treating it as UTF-8.
    pub async fn post_bytes_with_headers(
        &self,
        url: &str,
        body: &[u8],
        extra_headers: &[(String, String)],
    ) -> Result<Response, NetError> {
        // Try HTTP/3 first
        if let Ok(resp) = self
            .try_h3_request(url, Method::Post(body.to_vec()), extra_headers)
            .await
        {
            return Ok(resp);
        }

        let parsed = Url::parse(url)?;
        let host = parsed
            .host_str()
            .ok_or_else(|| NetError::Http(format!("no host in URL: {url}")))?;
        let port = parsed.port().unwrap_or(443);

        // Browser-aware nav headers (Chrome may upgrade with high-entropy
        // Client Hints if origin sent Accept-CH; Firefox profiles skip).
        // Regional accept-language override per target TLD.
        let accept_ch_upgraded = self.has_accept_ch(host).await;
        let mut hdrs = headers::nav_headers_for_url(&self.profile, url, accept_ch_upgraded);
        merge_headers(&mut hdrs, extra_headers);

        // Env-gated POST body dump (for sensor-payload diffing). Writes one
        // file per POST into BROWSER_OXIDE_DUMP_POST_DIR with a numeric index, plus
        // a sidecar .meta.json holding the URL and request headers.
        if let Ok(dir) = std::env::var("BROWSER_OXIDE_DUMP_POST_DIR") {
            use std::io::Write;
            let _ = std::fs::create_dir_all(&dir);
            let counter_path = format!("{}/.counter", dir);
            let next: usize = std::fs::read_to_string(&counter_path)
                .ok()
                .and_then(|s| s.trim().parse().ok())
                .unwrap_or(0)
                + 1;
            let _ = std::fs::write(&counter_path, next.to_string());
            let stem = format!("{}/{:03}", dir, next);
            if let Ok(mut f) = std::fs::File::create(format!("{stem}.body")) {
                let _ = f.write_all(body);
            }
            let mut meta = String::new();
            meta.push_str("{\n");
            meta.push_str(&format!(
                "  \"url\": {},\n",
                serde_json::to_string(url).unwrap_or_else(|_| "\"\"".into())
            ));
            meta.push_str(&format!("  \"body_len\": {},\n", body.len()));
            meta.push_str("  \"headers\": {\n");
            for (i, (k, v)) in hdrs.iter().enumerate() {
                let trailing = if i + 1 == hdrs.len() { "" } else { "," };
                meta.push_str(&format!(
                    "    {}: {}{}\n",
                    serde_json::to_string(k).unwrap_or_else(|_| "\"\"".into()),
                    serde_json::to_string(v).unwrap_or_else(|_| "\"\"".into()),
                    trailing
                ));
            }
            meta.push_str("  }\n}\n");
            let _ = std::fs::write(format!("{stem}.meta.json"), meta);
        }

        if !has_header(&hdrs, "cookie") {
            let jar = self.cookies.lock().await;
            if let Some(cookie_str) = jar.cookies_for(&parsed) {
                insert_before_priority(&mut hdrs, "cookie".to_string(), cookie_str);
            }
        }

        // Same stale-connection recovery as GET.
        let response = 'h2: {
            for attempt in 0..2 {
                let sender_res = self.get_sender(host, port).await;
                let mut sender = match sender_res {
                    Ok(s) => s,
                    Err(e) => {
                        // A TCP/proxy connect failure is not a protocol mismatch; the H1 path
                        // would dial the same unreachable origin and wait out the timeout again.
                        if matches!(e, NetError::Tcp(_)) {
                            return Err(e);
                        }
                        eprintln!(
                            "[net] H2 unavailable for {}; falling back to H1: {}",
                            host, e
                        );
                        break 'h2 None;
                    }
                };
                let uri = parsed.as_str();
                match h2_client::send_post(&mut sender, uri, host, &hdrs, body).await {
                    Ok((parts, resp_body)) => {
                        let resp = self.build_response(parts, resp_body, url).await?;
                        break 'h2 Some(resp);
                    }
                    Err(e) if attempt == 0 && is_stale_conn_error(&e) => {
                        self.pool.evict(host, port).await;
                        continue;
                    }
                    Err(e) => return Err(e),
                }
            }
            None
        };

        let response = match response {
            Some(r) => r,
            None => {
                let origin = h1_pool::H1Origin::new(host, port);
                let path = match parsed.query() {
                    Some(q) => format!("{}?{}", parsed.path(), q),
                    None => parsed.path().to_string(),
                };
                self.h1_post_or_retry_h2(&origin, &parsed, &path, &hdrs, body, url)
                    .await?
            }
        };

        // Store Set-Cookie from POST response — some challenge vendors set a
        // session token here (e.g. KP_UIDz / akm_bmfp_b2 session cookies).
        // Also learn the vendor session: the /tl POST returns x-kpsdk-cr/st here.
        let upgrade = self.learn_accept_ch(host, &response.headers).await;
        self.store_set_cookies(&parsed, &response.set_cookies).await;

        let mut final_response = response;
        final_response.accept_ch_upgrade = upgrade;
        Ok(final_response)
    }

    /// Snapshot all cookies for a URL as a "name=value; name2=value2" string.
    /// Used by document.cookie getter to unify JS-visible cookies with the network jar.
    pub async fn cookies_for_url(&self, url: &Url) -> Option<String> {
        let jar = self.cookies.lock().await;
        jar.cookies_for(url)
    }

    /// Evict any pooled HTTP/2 connection to the given host. The next request
    /// will create a fresh TCP+TLS+H2 handshake. Used by challenge retries
    /// where the solver POSTs may have used an H2 session the server is now
    /// done with, or where the session has accumulated GOAWAY.
    pub async fn evict_connection(&self, host: &str, port: u16) {
        self.pool.evict(host, port).await;
    }

    /// Set cookies for a URL from a raw Set-Cookie-style string.
    /// Used by document.cookie setter.
    pub async fn set_cookie_str(&self, url: &Url, raw: &str) {
        let mut jar = self.cookies.lock().await;
        jar.set_cookies(url, &[raw.to_string()]);
    }

    /// Synchronous cookie write. The
    /// `document.cookie` setter must persist into the jar SYNCHRONOUSLY:
    /// challenge.js deposits the `aws-waf-token` via `document.cookie` in the
    /// last microtasks before `location.reload()`, and the previous
    /// fire-and-forget async `op_cookie_set` future was torn down before it
    /// ran — so the reload re-fetched without the token (verified on imdb:
    /// document.cookie had the token but the shared jar was empty → 202 stub).
    ///
    /// The jar mutex is never held across an await during synchronous JS
    /// execution, so `try_lock` succeeds in the common case. Returns `false`
    /// only under genuine contention, where the caller falls back to the
    /// async op. No new blocking in the async runtime.
    pub fn set_cookie_str_sync(&self, url: &Url, raw: &str) -> bool {
        match self.cookies.try_lock() {
            Ok(mut jar) => {
                jar.set_cookies(url, &[raw.to_string()]);
                true
            }
            Err(_) => false,
        }
    }

    /// Drop every cookie whose stored-domain is a host-suffix match of
    /// `target_domain`. Returns the number of (domain → cookie-map)
    /// buckets evicted. Used for the x.com / twitter.com rebrand-
    /// collision band-aid where a fresh nav to one
    /// identity must NOT inherit cookies from the sister identity.
    pub async fn clear_cookies_for_domain(&self, target_domain: &str) -> usize {
        let mut jar = self.cookies.lock().await;
        jar.clear_for_domain(target_domain)
    }

    /// Build a Response from HTTP/2 response parts and body.
    async fn build_response(
        &self,
        parts: http::response::Parts,
        body: Vec<u8>,
        url: &str,
    ) -> Result<Response, NetError> {
        let status = parts.status.as_u16();
        let status_text = parts.status.canonical_reason().unwrap_or("").to_string();

        // Split Set-Cookie out of the regular header map so multi-value
        // Set-Cookie headers aren't collapsed (HashMap would overwrite).
        let mut resp_headers = HashMap::new();
        let mut set_cookies = Vec::new();
        for (key, value) in &parts.headers {
            if let Ok(v) = value.to_str() {
                if key.as_str().eq_ignore_ascii_case("set-cookie") {
                    set_cookies.push(v.to_string());
                } else {
                    resp_headers.insert(key.to_string(), v.to_string());
                }
            }
        }

        // Decompress body
        let encoding = resp_headers
            .get("content-encoding")
            .map(|s| s.as_str())
            .unwrap_or("");
        let decompressed = compression::decompress(&body, encoding)?;

        Ok(Response {
            status,
            status_text,
            headers: resp_headers,
            set_cookies,
            body: decompressed,
            url: url.to_string(),
            accept_ch_upgrade: false,
            timings: TimingStats::default(),
        })
    }

    /// Build a Response from an HTTP/1.1 raw response.
    async fn build_response_from_raw(
        &self,
        raw: h1_client::RawResponse,
        url: &str,
    ) -> Result<Response, NetError> {
        let mut resp_headers = HashMap::new();
        let mut set_cookies = Vec::new();
        for (name, value) in &raw.headers {
            if name.eq_ignore_ascii_case("set-cookie") {
                set_cookies.push(value.clone());
            } else {
                resp_headers.insert(name.clone(), value.clone());
            }
        }

        let encoding = resp_headers
            .get("content-encoding")
            .map(|s| s.as_str())
            .unwrap_or("");
        let decompressed = compression::decompress(&raw.body, encoding)?;

        Ok(Response {
            status: raw.status,
            status_text: raw.status_text,
            headers: resp_headers,
            set_cookies,
            body: decompressed,
            url: url.to_string(),
            accept_ch_upgrade: false,
            timings: TimingStats::default(),
        })
    }
}

/// Detect whether an error indicates a stale/closed pooled connection that can
/// be safely retried by evicting from the pool and reconnecting. This catches
/// HTTP/2 GOAWAY ("not a result of an error"), broken pipe, and ResetStream.
fn is_stale_conn_error(e: &NetError) -> bool {
    let msg = e.to_string();
    msg.contains("not a result of an error")       // h2 GOAWAY / NO_ERROR
        || msg.contains("broken pipe")
        || msg.contains("connection closed")
        || msg.contains("ResetStream")
        || msg.contains("stream was reset")
        || msg.contains("HTTP/2 not ready")
}

/// Check if a header name is already present (case-insensitive).
fn has_header(hdrs: &[(String, String)], name: &str) -> bool {
    hdrs.iter().any(|(k, _)| k.eq_ignore_ascii_case(name))
}

fn insert_before_priority(hdrs: &mut Vec<(String, String)>, name: String, value: String) {
    if let Some(pos) = hdrs
        .iter()
        .position(|(k, _)| k.eq_ignore_ascii_case("priority"))
    {
        hdrs.insert(pos, (name, value));
    } else {
        hdrs.push((name, value));
    }
}

/// Merge extra headers into the base list. Existing headers with the same name
/// (case-insensitive) are replaced in place so order is preserved.
fn merge_headers(base: &mut Vec<(String, String)>, extra: &[(String, String)]) {
    for (k, v) in extra {
        // Skip pseudo-headers and forbidden fetch headers that would corrupt H2.
        let lower = k.to_ascii_lowercase();
        if lower.starts_with(':') || lower == "host" || lower == "connection" {
            continue;
        }
        if let Some(slot) = base.iter_mut().find(|(bk, _)| bk.eq_ignore_ascii_case(k)) {
            slot.1 = v.clone();
        } else {
            base.push((lower, v.clone()));
        }
    }
}

/// Resolve a redirect Location header to an absolute URL.
fn resolve_redirect(current_url: &str, location: &str) -> Result<String, NetError> {
    // RFC 3986 §5.2 — resolve `location` against `current_url` as base.
    // Url::join correctly handles all three cases:
    //   - absolute URL ("https://b.com/x")
    //   - root-relative ("/x")
    //   - relative ("x.html", "../y")
    // The previous impl returned `location` verbatim for the third case,
    // which then failed downstream "no host in URL" — caught on iphey.com
    // (holistic sweep 2026-05-10).
    let base = Url::parse(current_url).map_err(|e| NetError::Request(e.to_string()))?;
    let resolved = base.join(location).map_err(|e| {
        NetError::Request(format!(
            "redirect resolve: {e} (base={current_url}, loc={location})"
        ))
    })?;
    Ok(resolved.to_string())
}


/// TCP/proxy CONNECT timeout for clients built without an explicit one. Defaults to 10 s;
/// `BROWSER_OXIDE_CONNECT_TIMEOUT_MS` lowers it for runs behind proxies, where a host the
/// exit cannot reach (often a blocked analytics domain) would otherwise stall a page.
fn default_connect_timeout() -> Duration {
    std::env::var("BROWSER_OXIDE_CONNECT_TIMEOUT_MS")
        .ok()
        .and_then(|s| s.parse::<u64>().ok())
        .filter(|ms| *ms > 0)
        .map(Duration::from_millis)
        .unwrap_or(Duration::from_secs(10))
}

const UNREACHABLE_ORIGIN_TTL: Duration = Duration::from_secs(60);

type UnreachableKey = (String, String, u16);

fn unreachable_origins() -> &'static std::sync::Mutex<std::collections::HashMap<UnreachableKey, (std::time::Instant, String)>> {
    static CACHE: std::sync::OnceLock<
        std::sync::Mutex<std::collections::HashMap<UnreachableKey, (std::time::Instant, String)>>,
    > = std::sync::OnceLock::new();
    CACHE.get_or_init(|| std::sync::Mutex::new(std::collections::HashMap::new()))
}

/// Process-wide, keyed by proxy as well as origin: whether a host is reachable depends on
/// the exit, and clients are rebuilt per navigation, so a per-client set would forget it.
fn unreachable_origin_error(proxy: String, host: &str, port: u16) -> Option<NetError> {
    let mut cache = unreachable_origins().lock().ok()?;
    let key = (proxy, host.to_ascii_lowercase(), port);
    match cache.get(&key) {
        Some((at, msg)) if at.elapsed() < UNREACHABLE_ORIGIN_TTL => {
            Some(NetError::Tcp(format!("{msg} (cached unreachable)")))
        }
        Some(_) => {
            cache.remove(&key);
            None
        }
        None => None,
    }
}

fn record_unreachable_origin(proxy: String, host: &str, port: u16, msg: &str) {
    if let Ok(mut cache) = unreachable_origins().lock() {
        if cache.len() > 4096 {
            cache.retain(|_, (at, _)| at.elapsed() < UNREACHABLE_ORIGIN_TTL);
        }
        cache.insert(
            (proxy, host.to_ascii_lowercase(), port),
            (std::time::Instant::now(), msg.to_string()),
        );
    }
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

    use boring2::asn1::Asn1Time;
    use boring2::hash::MessageDigest;
    use boring2::nid::Nid;
    use boring2::pkey::PKey;
    use boring2::rsa::Rsa;
    use boring2::ssl::{SslAcceptor, SslConnector, SslMethod, SslVerifyMode};
    use boring2::x509::{X509Name, X509};
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;
    use tokio::sync::Notify;

    use super::*;

    fn test_no_alpn_acceptor() -> SslAcceptor {
        let rsa = Rsa::generate(2048).unwrap();
        let pkey = PKey::from_rsa(rsa).unwrap();

        let mut name = X509Name::builder().unwrap();
        name.append_entry_by_nid(Nid::COMMONNAME, "localhost")
            .unwrap();
        let name = name.build();

        let mut cert = X509::builder().unwrap();
        cert.set_version(2).unwrap();
        cert.set_not_before(&Asn1Time::days_from_now(0).unwrap())
            .unwrap();
        cert.set_not_after(&Asn1Time::days_from_now(1).unwrap())
            .unwrap();
        cert.set_subject_name(&name).unwrap();
        cert.set_issuer_name(&name).unwrap();
        cert.set_pubkey(&pkey).unwrap();
        cert.sign(&pkey, MessageDigest::sha256()).unwrap();
        let cert = cert.build();

        let mut acceptor = SslAcceptor::mozilla_intermediate(SslMethod::tls()).unwrap();
        acceptor.set_private_key(&pkey).unwrap();
        acceptor.set_certificate(&cert).unwrap();
        acceptor.check_private_key().unwrap();
        // Intentionally do not install an ALPN selection callback. This
        // models Eluta/Job Bank: the client offers h2,http/1.1, but the server
        // completes TLS without selecting ALPN.
        acceptor.build()
    }

    fn test_insecure_client_connector() -> SslConnector {
        let mut connector = SslConnector::builder(SslMethod::tls()).unwrap();
        connector.set_verify(SslVerifyMode::NONE);
        connector.set_alpn_protos(b"\x02h2\x08http/1.1").unwrap();
        connector.build()
    }

    fn test_h2_acceptor() -> SslAcceptor {
        let rsa = Rsa::generate(2048).unwrap();
        let pkey = PKey::from_rsa(rsa).unwrap();
        let mut name = X509Name::builder().unwrap();
        name.append_entry_by_nid(Nid::COMMONNAME, "localhost")
            .unwrap();
        let name = name.build();

        let mut cert = X509::builder().unwrap();
        cert.set_version(2).unwrap();
        cert.set_not_before(&Asn1Time::days_from_now(0).unwrap())
            .unwrap();
        cert.set_not_after(&Asn1Time::days_from_now(1).unwrap())
            .unwrap();
        cert.set_subject_name(&name).unwrap();
        cert.set_issuer_name(&name).unwrap();
        cert.set_pubkey(&pkey).unwrap();
        cert.sign(&pkey, MessageDigest::sha256()).unwrap();
        let cert = cert.build();

        let mut acceptor = SslAcceptor::mozilla_intermediate(SslMethod::tls()).unwrap();
        acceptor.set_private_key(&pkey).unwrap();
        acceptor.set_certificate(&cert).unwrap();
        acceptor.check_private_key().unwrap();
        acceptor.set_alpn_select_callback(|_, client| {
            boring2::ssl::select_next_proto(b"\x02h2", client).ok_or(boring2::ssl::AlpnError::NOACK)
        });
        acceptor.build()
    }

    fn install_test_connector(client: &mut HttpClient) {
        client.tls_connector = Arc::new(test_insecure_client_connector());
        client.h1_pools = h1_pool::H1PoolRegistry::new(Arc::new(H1ConnectContext {
            tls_connector: client.tls_connector.clone(),
            profile: client.profile.clone(),
            dns_cache: client.dns_cache.clone(),
            proxy: client.proxy.clone(),
            connect_timeout: client.connect_timeout,
            establish_timeout: client.establish_timeout,
        }));
    }

    async fn read_complete_h1_request<S>(stream: &mut S) -> Vec<u8>
    where
        S: AsyncReadExt + Unpin,
    {
        let mut buffered = Vec::new();
        loop {
            let complete_len = {
                let mut headers = [httparse::EMPTY_HEADER; 128];
                let mut request = httparse::Request::new(&mut headers);
                match request.parse(&buffered).unwrap() {
                    httparse::Status::Partial => None,
                    httparse::Status::Complete(header_len) => {
                        let content_length = request
                            .headers
                            .iter()
                            .find(|header| header.name.eq_ignore_ascii_case("content-length"))
                            .map(|header| {
                                std::str::from_utf8(header.value)
                                    .unwrap()
                                    .trim()
                                    .parse::<usize>()
                                    .unwrap()
                            })
                            .unwrap_or(0);
                        Some(header_len + content_length)
                    }
                }
            };
            if let Some(total) = complete_len {
                if buffered.len() >= total {
                    buffered.truncate(total);
                    return buffered;
                }
            }

            let mut tmp = [0u8; 4096];
            let n = stream.read(&mut tmp).await.unwrap();
            assert!(n > 0, "client closed before complete HTTP/1.1 request");
            buffered.extend_from_slice(&tmp[..n]);
        }
    }

    async fn start_stale_h1_get_server() -> (
        std::net::SocketAddr,
        Arc<AtomicUsize>,
        Arc<AtomicUsize>,
        tokio::task::JoinHandle<()>,
    ) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let accepts = Arc::new(AtomicUsize::new(0));
        let requests = Arc::new(AtomicUsize::new(0));
        let accept_count = accepts.clone();
        let request_count = requests.clone();
        let task = tokio::spawn(async move {
            for _ in 0..2 {
                let (tcp, _) = listener.accept().await.unwrap();
                accept_count.fetch_add(1, Ordering::SeqCst);
                let acceptor = test_no_alpn_acceptor();
                let mut tls = tokio_boring2::accept(&acceptor, tcp).await.unwrap();
                let _ = read_complete_h1_request(&mut tls).await;
                request_count.fetch_add(1, Ordering::SeqCst);
                tls.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                    .await
                    .unwrap();
                tls.flush().await.unwrap();
                // First response intentionally looks reusable but the server
                // closes immediately while idle. The second request must open
                // a replacement connection.
                drop(tls);
            }
        });
        (addr, accepts, requests, task)
    }

    async fn start_post_drop_server() -> (
        std::net::SocketAddr,
        Arc<AtomicUsize>,
        Arc<AtomicUsize>,
        tokio::task::JoinHandle<()>,
    ) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let accepts = Arc::new(AtomicUsize::new(0));
        let requests = Arc::new(AtomicUsize::new(0));
        let accept_count = accepts.clone();
        let request_count = requests.clone();
        let task = tokio::spawn(async move {
            let (tcp, _) = listener.accept().await.unwrap();
            accept_count.fetch_add(1, Ordering::SeqCst);
            let acceptor = test_no_alpn_acceptor();
            let mut tls = tokio_boring2::accept(&acceptor, tcp).await.unwrap();
            let request = read_complete_h1_request(&mut tls).await;
            assert!(request.starts_with(b"POST "));
            request_count.fetch_add(1, Ordering::SeqCst);
            // Drop after the complete POST arrived but before sending any
            // response. Automatic replay would be unsafe.
            drop(tls);
        });
        (addr, accepts, requests, task)
    }

    async fn start_stale_reused_post_server() -> (
        std::net::SocketAddr,
        Arc<AtomicUsize>,
        Arc<AtomicUsize>,
        tokio::task::JoinHandle<()>,
    ) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let accepts = Arc::new(AtomicUsize::new(0));
        let requests = Arc::new(AtomicUsize::new(0));
        let accept_count = accepts.clone();
        let request_count = requests.clone();
        let task = tokio::spawn(async move {
            let (tcp, _) = listener.accept().await.unwrap();
            accept_count.fetch_add(1, Ordering::SeqCst);
            let acceptor = test_no_alpn_acceptor();
            let mut tls = tokio_boring2::accept(&acceptor, tcp).await.unwrap();
            let request = read_complete_h1_request(&mut tls).await;
            assert!(request.starts_with(b"POST "));
            request_count.fetch_add(1, Ordering::SeqCst);
            tls.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                .await
                .unwrap();
            tls.flush().await.unwrap();
            drop(tls);

            // A replay bug would open a replacement TLS connection and send
            // the second POST. Observe for one second and count it if present.
            if let Ok(Ok((tcp, _))) =
                tokio::time::timeout(std::time::Duration::from_secs(1), listener.accept()).await
            {
                accept_count.fetch_add(1, Ordering::SeqCst);
                let acceptor = test_no_alpn_acceptor();
                let mut tls = tokio_boring2::accept(&acceptor, tcp).await.unwrap();
                let request = read_complete_h1_request(&mut tls).await;
                if request.starts_with(b"POST ") {
                    request_count.fetch_add(1, Ordering::SeqCst);
                }
            }
        });
        (addr, accepts, requests, task)
    }

    async fn start_blocking_h1_concurrency_server() -> (
        std::net::SocketAddr,
        Arc<AtomicUsize>,
        Arc<AtomicUsize>,
        Arc<Notify>,
        Arc<AtomicBool>,
        Arc<Notify>,
        tokio::task::JoinHandle<()>,
    ) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let accepts = Arc::new(AtomicUsize::new(0));
        let concurrent_seen = Arc::new(AtomicUsize::new(0));
        let six_ready = Arc::new(Notify::new());
        let released = Arc::new(AtomicBool::new(false));
        let release = Arc::new(Notify::new());
        let total_requests = Arc::new(AtomicUsize::new(0));
        let (done_tx, mut done_rx) = tokio::sync::mpsc::unbounded_channel::<()>();

        let accept_count = accepts.clone();
        let concurrent_count = concurrent_seen.clone();
        let ready = six_ready.clone();
        let release_flag = released.clone();
        let release_notify = release.clone();
        let total = total_requests.clone();
        let task = tokio::spawn(async move {
            let acceptor = Arc::new(test_no_alpn_acceptor());
            loop {
                tokio::select! {
                    _ = done_rx.recv() => break,
                    accepted = listener.accept() => {
                        let (tcp, _) = accepted.unwrap();
                        accept_count.fetch_add(1, Ordering::SeqCst);
                        let acceptor = acceptor.clone();
                        let concurrent_count = concurrent_count.clone();
                        let ready = ready.clone();
                        let release_flag = release_flag.clone();
                        let release_notify = release_notify.clone();
                        let total = total.clone();
                        let done_tx = done_tx.clone();
                        tokio::spawn(async move {
                            let Ok(mut tls) = tokio_boring2::accept(&acceptor, tcp).await else {
                                return;
                            };
                            loop {
                                let request = match tokio::time::timeout(
                                    std::time::Duration::from_secs(5),
                                    read_complete_h1_request(&mut tls),
                                )
                                .await
                                {
                                    Ok(request) => request,
                                    Err(_) => return,
                                };
                                assert!(request.starts_with(b"GET "));
                                let request_number = total.fetch_add(1, Ordering::SeqCst) + 1;
                                if request_number == 1 {
                                    tls.write_all(
                                        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok",
                                    )
                                    .await
                                    .unwrap();
                                    tls.flush().await.unwrap();
                                    continue;
                                }

                                let seen = concurrent_count.fetch_add(1, Ordering::SeqCst) + 1;
                                if seen == 6 {
                                    ready.notify_one();
                                }
                                if !release_flag.load(Ordering::SeqCst) {
                                    release_notify.notified().await;
                                }
                                tls.write_all(
                                    b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok",
                                )
                                .await
                                .unwrap();
                                tls.flush().await.unwrap();
                                if request_number >= 8 {
                                    let _ = done_tx.send(());
                                    return;
                                }
                            }
                        });
                    }
                }
            }
        });

        (
            addr,
            accepts,
            concurrent_seen,
            six_ready,
            released,
            release,
            task,
        )
    }

    async fn start_persistent_h1_origin() -> (
        std::net::SocketAddr,
        Arc<AtomicUsize>,
        tokio::task::JoinHandle<()>,
    ) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let accepts = Arc::new(AtomicUsize::new(0));
        let accept_count = accepts.clone();
        let task = tokio::spawn(async move {
            let acceptor = Arc::new(test_no_alpn_acceptor());
            loop {
                let (tcp, _) = listener.accept().await.unwrap();
                accept_count.fetch_add(1, Ordering::SeqCst);
                let acceptor = acceptor.clone();
                tokio::spawn(async move {
                    let Ok(mut tls) = tokio_boring2::accept(&acceptor, tcp).await else {
                        return;
                    };
                    loop {
                        let request = match tokio::time::timeout(
                            std::time::Duration::from_secs(2),
                            read_complete_h1_request(&mut tls),
                        )
                        .await
                        {
                            Ok(request) => request,
                            Err(_) => return,
                        };
                        assert!(request.starts_with(b"GET "));
                        if tls
                            .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                            .await
                            .is_err()
                        {
                            return;
                        }
                        let _ = tls.flush().await;
                    }
                });
            }
        });
        (addr, accepts, task)
    }

    async fn start_counting_connect_proxy() -> (u16, Arc<AtomicUsize>, tokio::task::JoinHandle<()>)
    {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let tunnels = Arc::new(AtomicUsize::new(0));
        let tunnel_count = tunnels.clone();
        let task = tokio::spawn(async move {
            loop {
                let (mut client, _) = listener.accept().await.unwrap();
                tunnel_count.fetch_add(1, Ordering::SeqCst);
                tokio::spawn(async move {
                    let mut buffered = Vec::new();
                    let (target, header_end) = loop {
                        let mut headers = [httparse::EMPTY_HEADER; 64];
                        let mut request = httparse::Request::new(&mut headers);
                        if let httparse::Status::Complete(end) = request.parse(&buffered).unwrap() {
                            assert_eq!(request.method, Some("CONNECT"));
                            break (request.path.unwrap().to_string(), end);
                        }
                        let mut tmp = [0u8; 1024];
                        let n = client.read(&mut tmp).await.unwrap();
                        if n == 0 {
                            return;
                        }
                        buffered.extend_from_slice(&tmp[..n]);
                    };
                    assert_eq!(buffered.len(), header_end);
                    let upstream = tokio::net::TcpStream::connect(&target).await.unwrap();
                    client.write_all(b"HTTP/1.1 200 OK\r\n\r\n").await.unwrap();
                    let (mut client_read, mut client_write) = client.into_split();
                    let (mut upstream_read, mut upstream_write) = upstream.into_split();
                    let to_upstream = tokio::spawn(async move {
                        let _ = tokio::io::copy(&mut client_read, &mut upstream_write).await;
                        let _ = upstream_write.shutdown().await;
                    });
                    let to_client = tokio::spawn(async move {
                        let _ = tokio::io::copy(&mut upstream_read, &mut client_write).await;
                        let _ = client_write.shutdown().await;
                    });
                    let _ = tokio::join!(to_upstream, to_client);
                });
            }
        });
        (port, tunnels, task)
    }

    async fn start_h1_tls_server() -> (
        std::net::SocketAddr,
        Arc<AtomicUsize>,
        Arc<AtomicUsize>,
        tokio::task::JoinHandle<()>,
    ) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let acceptor = Arc::new(test_no_alpn_acceptor());
        let tls_accepts = Arc::new(AtomicUsize::new(0));
        let requests = Arc::new(AtomicUsize::new(0));
        let (done_tx, mut done_rx) = tokio::sync::mpsc::unbounded_channel::<()>();

        let accept_count = tls_accepts.clone();
        let request_count = requests.clone();
        let task = tokio::spawn(async move {
            loop {
                tokio::select! {
                    _ = done_rx.recv() => break,
                    accepted = listener.accept() => {
                        let (tcp, _) = accepted.unwrap();
                        accept_count.fetch_add(1, Ordering::SeqCst);
                        let acceptor = acceptor.clone();
                        let request_count = request_count.clone();
                        let done_tx = done_tx.clone();
                        tokio::spawn(async move {
                            let Ok(mut tls_stream) = tokio_boring2::accept(&acceptor, tcp).await else {
                                return;
                            };
                            let mut buffered = Vec::new();
                            loop {
                                while !buffered.windows(4).any(|w| w == b"\r\n\r\n") {
                                    let mut tmp = [0u8; 4096];
                                    let Ok(n) = tls_stream.read(&mut tmp).await else {
                                        return;
                                    };
                                    if n == 0 {
                                        return;
                                    }
                                    buffered.extend_from_slice(&tmp[..n]);
                                }
                                let end = buffered
                                    .windows(4)
                                    .position(|w| w == b"\r\n\r\n")
                                    .unwrap()
                                    + 4;
                                buffered.drain(..end);
                                let count = request_count.fetch_add(1, Ordering::SeqCst) + 1;
                                if tls_stream
                                    .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                                    .await
                                    .is_err()
                                {
                                    return;
                                }
                                let _ = tls_stream.flush().await;
                                if count >= 2 {
                                    let _ = done_tx.send(());
                                    return;
                                }
                            }
                        });
                    }
                }
            }
        });

        (addr, tls_accepts, requests, task)
    }

    async fn start_h1_then_h2_tls_server() -> (
        std::net::SocketAddr,
        Arc<AtomicUsize>,
        Arc<Mutex<Vec<u8>>>,
        tokio::task::JoinHandle<()>,
    ) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let tls_accepts = Arc::new(AtomicUsize::new(0));
        let transition_bytes = Arc::new(Mutex::new(Vec::new()));

        let accept_count = tls_accepts.clone();
        let observed_transition = transition_bytes.clone();
        let task = tokio::spawn(async move {
            // First connection: no ALPN, one HTTP/1.1 response, then close.
            let (tcp, _) = listener.accept().await.unwrap();
            accept_count.fetch_add(1, Ordering::SeqCst);
            let no_alpn = test_no_alpn_acceptor();
            let mut h1 = tokio_boring2::accept(&no_alpn, tcp).await.unwrap();
            let mut buffered = Vec::new();
            while !buffered.windows(4).any(|w| w == b"\r\n\r\n") {
                let mut tmp = [0u8; 4096];
                let n = h1.read(&mut tmp).await.unwrap();
                if n == 0 {
                    panic!("client closed before first H1 request");
                }
                buffered.extend_from_slice(&tmp[..n]);
            }
            h1.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
                .await
                .unwrap();
            h1.flush().await.unwrap();
            drop(h1);

            // Second connection: the H1 pool replacement negotiates h2. The
            // connector must classify and drop it without writing H1 bytes.
            let (tcp, _) = listener.accept().await.unwrap();
            accept_count.fetch_add(1, Ordering::SeqCst);
            let h2_acceptor = test_h2_acceptor();
            let mut transitioned = tokio_boring2::accept(&h2_acceptor, tcp).await.unwrap();
            let mut probe = [0u8; 64];
            match tokio::time::timeout(
                std::time::Duration::from_secs(1),
                transitioned.read(&mut probe),
            )
            .await
            {
                Ok(Ok(n)) if n > 0 => observed_transition
                    .lock()
                    .await
                    .extend_from_slice(&probe[..n]),
                Ok(Ok(_)) | Err(_) => {}
                Ok(Err(error)) => panic!("transition stream read failed: {error}"),
            }
            drop(transitioned);

            // Third connection: the request retries through BrowserOxide's
            // normal HTTP/2 path and must complete successfully.
            let (tcp, _) = listener.accept().await.unwrap();
            accept_count.fetch_add(1, Ordering::SeqCst);
            let h2_acceptor = test_h2_acceptor();
            let h2_tls = tokio_boring2::accept(&h2_acceptor, tcp).await.unwrap();
            let mut h2 = http2::server::handshake(h2_tls).await.unwrap();
            let (_request, mut respond) = h2.accept().await.unwrap().unwrap();
            let response = http::Response::builder().status(200).body(()).unwrap();
            respond.send_response(response, true).unwrap();
            let _ = tokio::time::timeout(std::time::Duration::from_millis(100), h2.accept()).await;
        });

        (addr, tls_accepts, transition_bytes, task)
    }

    #[test]
    fn negotiated_alpn_dispatches_without_forcing_a_second_tls_handshake() {
        assert_eq!(
            classify_negotiated_alpn(Some(b"h2")).unwrap(),
            NegotiatedHttpProtocol::Http2
        );
        assert_eq!(
            classify_negotiated_alpn(Some(b"http/1.1")).unwrap(),
            NegotiatedHttpProtocol::Http1
        );
        assert_eq!(
            classify_negotiated_alpn(None).unwrap(),
            NegotiatedHttpProtocol::Http1
        );
        assert!(classify_negotiated_alpn(Some(b"spdy/3")).is_err());
    }

    #[tokio::test]
    async fn sequential_h1_gets_reuse_negotiated_tls() {
        let (addr, tls_accepts, requests, server) = start_h1_tls_server().await;
        let profile = crate::stealth::chrome_148_linux();
        let mut client = HttpClient::new(&profile).unwrap();
        install_test_connector(&mut client);

        let url = format!("https://localhost:{}/", addr.port());
        let first = client.get(&url).await.unwrap();
        let second = client.get(&url).await.unwrap();
        tokio::time::timeout(std::time::Duration::from_secs(2), server)
            .await
            .unwrap()
            .unwrap();

        assert_eq!(first.status, 200);
        assert_eq!(second.status, 200);
        assert_eq!(requests.load(Ordering::SeqCst), 2);
        assert_eq!(tls_accepts.load(Ordering::SeqCst), 1);
    }

    #[tokio::test]
    async fn h1_pool_protocol_transition_retries_as_h2_without_h1_bytes() {
        let (addr, tls_accepts, transition_bytes, server) = start_h1_then_h2_tls_server().await;
        let profile = crate::stealth::chrome_148_linux();
        let mut client = HttpClient::new(&profile).unwrap();
        install_test_connector(&mut client);

        let url = format!("https://localhost:{}/", addr.port());
        let first = client.get(&url).await.unwrap();
        let second = client.get(&url).await.unwrap();
        tokio::time::timeout(std::time::Duration::from_secs(3), server)
            .await
            .unwrap()
            .unwrap();

        assert_eq!(first.status, 200);
        assert_eq!(second.status, 200);
        assert_eq!(tls_accepts.load(Ordering::SeqCst), 3);
        assert!(transition_bytes.lock().await.is_empty());
        let origin = h1_pool::H1Origin::new("localhost", addr.port());
        assert!(!client.h1_only_origins.lock().await.contains(&origin));
    }

    #[tokio::test]
    async fn h1_pool_caps_real_concurrency_at_six_sockets() {
        let (addr, accepts, concurrent_seen, six_ready, released, release, server) =
            start_blocking_h1_concurrency_server().await;
        let profile = crate::stealth::chrome_148_linux();
        let mut client = HttpClient::new(&profile).unwrap();
        install_test_connector(&mut client);
        let url = format!("https://localhost:{}/", addr.port());

        assert_eq!(client.get(&url).await.unwrap().status, 200);
        let mut tasks = Vec::new();
        for _ in 0..7 {
            let client = client.clone();
            let url = url.clone();
            tasks.push(tokio::spawn(async move { client.get(&url).await }));
        }

        tokio::time::timeout(std::time::Duration::from_secs(3), six_ready.notified())
            .await
            .unwrap();
        assert_eq!(accepts.load(Ordering::SeqCst), 6);
        assert_eq!(concurrent_seen.load(Ordering::SeqCst), 6);
        tokio::time::sleep(std::time::Duration::from_millis(100)).await;
        assert_eq!(accepts.load(Ordering::SeqCst), 6);
        assert_eq!(concurrent_seen.load(Ordering::SeqCst), 6);

        released.store(true, Ordering::SeqCst);
        release.notify_waiters();
        for task in tasks {
            assert_eq!(task.await.unwrap().unwrap().status, 200);
        }
        tokio::time::timeout(std::time::Duration::from_secs(2), server)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(accepts.load(Ordering::SeqCst), 6);
        assert_eq!(concurrent_seen.load(Ordering::SeqCst), 7);
    }

    #[tokio::test]
    async fn h1_pool_reuses_one_proxy_tunnel_and_isolates_other_proxy_clients() {
        let (origin, origin_accepts, origin_task) = start_persistent_h1_origin().await;
        let (proxy_a_port, proxy_a_tunnels, proxy_a_task) = start_counting_connect_proxy().await;
        let (proxy_b_port, proxy_b_tunnels, proxy_b_task) = start_counting_connect_proxy().await;

        let mut profile_a = crate::stealth::chrome_148_linux();
        profile_a.proxy = Some(format!("http://127.0.0.1:{proxy_a_port}"));
        let mut client_a = HttpClient::new(&profile_a).unwrap();
        install_test_connector(&mut client_a);
        let url = format!("https://localhost:{}/", origin.port());
        assert_eq!(client_a.get(&url).await.unwrap().status, 200);
        assert_eq!(client_a.get(&url).await.unwrap().status, 200);
        assert_eq!(proxy_a_tunnels.load(Ordering::SeqCst), 1);
        assert_eq!(origin_accepts.load(Ordering::SeqCst), 1);

        let mut profile_b = crate::stealth::chrome_148_linux();
        profile_b.proxy = Some(format!("http://127.0.0.1:{proxy_b_port}"));
        let mut client_b = HttpClient::new(&profile_b).unwrap();
        install_test_connector(&mut client_b);
        assert_eq!(client_b.get(&url).await.unwrap().status, 200);
        assert_eq!(proxy_a_tunnels.load(Ordering::SeqCst), 1);
        assert_eq!(proxy_b_tunnels.load(Ordering::SeqCst), 1);
        assert_eq!(origin_accepts.load(Ordering::SeqCst), 2);

        origin_task.abort();
        proxy_a_task.abort();
        proxy_b_task.abort();
    }

    #[tokio::test]
    async fn stale_pooled_get_retries_once() {
        let (addr, accepts, requests, server) = start_stale_h1_get_server().await;
        let profile = crate::stealth::chrome_148_linux();
        let mut client = HttpClient::new(&profile).unwrap();
        install_test_connector(&mut client);
        let url = format!("https://localhost:{}/", addr.port());

        let first = client.get(&url).await.unwrap();
        let second = client.get(&url).await;
        if second.is_err() {
            server.abort();
        }
        let second = second.unwrap();
        tokio::time::timeout(std::time::Duration::from_secs(2), server)
            .await
            .unwrap()
            .unwrap();

        assert_eq!(first.status, 200);
        assert_eq!(second.status, 200);
        assert_eq!(requests.load(Ordering::SeqCst), 2);
        assert_eq!(accepts.load(Ordering::SeqCst), 2);
    }

    #[tokio::test]
    async fn stale_post_is_not_replayed() {
        let (addr, accepts, requests, server) = start_post_drop_server().await;
        let profile = crate::stealth::chrome_148_linux();
        let mut client = HttpClient::new(&profile).unwrap();
        install_test_connector(&mut client);
        let url = format!("https://localhost:{}/submit", addr.port());

        let result = client.post(&url, "payload").await;
        tokio::time::timeout(std::time::Duration::from_secs(2), server)
            .await
            .unwrap()
            .unwrap();

        assert!(result.is_err());
        assert_eq!(requests.load(Ordering::SeqCst), 1);
        assert_eq!(accepts.load(Ordering::SeqCst), 1);
    }

    #[tokio::test]
    async fn stale_reused_post_is_not_replayed() {
        let (addr, accepts, requests, server) = start_stale_reused_post_server().await;
        let profile = crate::stealth::chrome_148_linux();
        let mut client = HttpClient::new(&profile).unwrap();
        install_test_connector(&mut client);
        let url = format!("https://localhost:{}/submit", addr.port());

        let first = client.post(&url, "first").await.unwrap();
        let second = client.post(&url, "second").await;
        tokio::time::timeout(std::time::Duration::from_secs(2), server)
            .await
            .unwrap()
            .unwrap();

        assert_eq!(first.status, 200);
        assert!(second.is_err());
        assert_eq!(requests.load(Ordering::SeqCst), 1);
        assert_eq!(accepts.load(Ordering::SeqCst), 1);
    }

    #[test]
    fn client_creates_successfully() {
        let profile = crate::stealth::chrome_148_linux();
        let client = HttpClient::new(&profile);
        assert!(client.is_ok());
    }

    #[test]
    fn redirect_site_boundary_keeps_subdomains_and_detects_external_target() {
        let www_eluta = Url::parse("https://www.eluta.ca/direct/i?i=123").unwrap();
        let root_eluta = Url::parse("https://eluta.ca/redirect/123").unwrap();
        let jobs_eluta = Url::parse("https://jobs.eluta.ca/redirect/123").unwrap();
        let ats = Url::parse("https://jobs.example.org/apply/123").unwrap();

        assert!(headers::same_site(&www_eluta, &root_eluta));
        assert!(headers::same_site(&www_eluta, &jobs_eluta));
        assert!(!headers::same_site(&www_eluta, &ats));
    }

    #[test]
    fn redirect_resolve_handles_all_three_rfc3986_cases() {
        // Absolute — pass through.
        assert_eq!(
            resolve_redirect("https://a.com/x", "https://b.com/y").unwrap(),
            "https://b.com/y"
        );
        // Root-relative — replaces path on same origin.
        assert_eq!(
            resolve_redirect("https://a.com/x/y", "/z").unwrap(),
            "https://a.com/z"
        );
        // Relative-no-leading-slash — resolves against current path's
        // directory. THIS WAS THE IPHEY BUG (returned "z.html" verbatim
        // → "no host in URL" downstream).
        assert_eq!(
            resolve_redirect("https://a.com/x/y", "z.html").unwrap(),
            "https://a.com/x/z.html"
        );
        // Dot segments per RFC 3986 §5.2.4.
        assert_eq!(
            resolve_redirect("https://a.com/x/y/", "../z.html").unwrap(),
            "https://a.com/x/z.html"
        );
        // Scheme-relative.
        assert_eq!(
            resolve_redirect("https://a.com/x", "//b.com/y").unwrap(),
            "https://b.com/y"
        );
        // Query-only — preserves path.
        assert_eq!(
            resolve_redirect("https://a.com/x?old=1", "?new=2").unwrap(),
            "https://a.com/x?new=2"
        );
    }

    #[test]
    fn response_text() {
        let resp = Response {
            status: 200,
            status_text: "OK".into(),
            headers: HashMap::new(),
            set_cookies: Vec::new(),
            body: b"Hello world".to_vec(),
            url: "https://example.com".into(),
            accept_ch_upgrade: false,
            timings: TimingStats::default(),
        };
        assert_eq!(resp.text(), "Hello world");
        assert!(resp.ok());
    }

    #[test]
    fn response_not_ok() {
        let resp = Response {
            status: 404,
            status_text: "Not Found".into(),
            headers: HashMap::new(),
            set_cookies: Vec::new(),
            body: vec![],
            url: "https://example.com/missing".into(),
            accept_ch_upgrade: false,
            timings: TimingStats::default(),
        };
        assert!(!resp.ok());
    }

    #[tokio::test]
    #[ignore]
    async fn get_request() {
        let profile = crate::stealth::chrome_148_linux();
        let client = HttpClient::new(&profile).unwrap();
        let resp = client.get("https://httpbin.org/get").await.unwrap();
        assert_eq!(resp.status, 200);
        assert!(resp.text().contains("httpbin"));
    }

    #[tokio::test]
    #[ignore]
    async fn get_ipv6_example_com() {
        let profile = crate::stealth::chrome_148_linux();
        let client = HttpClient::new(&profile).unwrap();
        let resp = client.get("https://example.com").await.unwrap();
        assert_eq!(resp.status, 200);
        assert!(resp.text().contains("Example Domain"));
    }

    #[tokio::test]
    #[ignore]
    async fn get_hacker_news() {
        let profile = crate::stealth::chrome_148_linux();
        let client = HttpClient::new(&profile).unwrap();
        let resp = client.get("https://news.ycombinator.com").await.unwrap();
        assert_eq!(resp.status, 200);
        assert!(resp.text().contains("Hacker News"));
    }

    #[tokio::test]
    #[ignore]
    async fn headers_include_ua() {
        let profile = crate::stealth::chrome_148_windows();
        let client = HttpClient::new(&profile).unwrap();
        let resp = client.get("https://httpbin.org/headers").await.unwrap();
        let body = resp.text();
        assert!(
            body.contains("Chrome/130"),
            "Response should show our UA: {}",
            body
        );
    }

    #[tokio::test]
    async fn accept_ch_starts_false_then_true_after_learn() {
        let profile = crate::stealth::chrome_148_windows();
        let client = HttpClient::new(&profile).unwrap();

        // No response seen yet → no Accept-CH for this origin.
        assert!(!client.has_accept_ch("example.com").await);

        // Simulate a response that includes Accept-CH.
        let mut headers = HashMap::new();
        headers.insert(
            "accept-ch".to_string(),
            "Sec-CH-UA-Full-Version-List, Sec-CH-UA-Platform-Version".to_string(),
        );
        client.learn_accept_ch("example.com", &headers).await;

        assert!(client.has_accept_ch("example.com").await);
        // Other origins are not affected.
        assert!(!client.has_accept_ch("other.com").await);
    }

    #[tokio::test]
    async fn accept_ch_header_name_is_case_insensitive() {
        let profile = crate::stealth::chrome_148_linux();
        let client = HttpClient::new(&profile).unwrap();

        // Mixed-case header name (e.g. from an HTTP/1.1 server that sends
        // it with canonical capitalisation).
        let mut headers = HashMap::new();
        headers.insert("Accept-CH".to_string(), "Sec-CH-UA-Arch".to_string());
        client.learn_accept_ch("site.example", &headers).await;

        assert!(client.has_accept_ch("site.example").await);
    }

    #[tokio::test]
    async fn response_without_accept_ch_does_not_upgrade_origin() {
        let profile = crate::stealth::chrome_148_linux();
        let client = HttpClient::new(&profile).unwrap();

        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/html".to_string());
        client.learn_accept_ch("boring.example", &headers).await;

        assert!(!client.has_accept_ch("boring.example").await);
    }
}
