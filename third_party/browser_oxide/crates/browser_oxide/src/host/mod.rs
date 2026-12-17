//! `browser_oxide_host` — a `Send + Sync` handle over the `!Send` engine.
//!
//! `crate::Page` and the V8 isolate it owns are per-thread (`!Send`), so they
//! can never cross a thread boundary. Language bindings (Python, MCP, any FFI)
//! still need a *movable, shareable* handle they can call from an arbitrary
//! caller thread. This crate is that bridge: it owns one dedicated OS thread
//! running a current-thread tokio runtime + `LocalSet`, keeps the live `Page`
//! there, and marshals requests/results across channels. The `Page` never
//! moves; only `Send` snapshots cross back.
//!
//! ```no_run
//! let engine = browser_oxide::host::EngineHandle::spawn();
//! let snap = engine.navigate("https://example.com",
//!                            browser_oxide::stealth::presets::chrome_148_macos(), 5).unwrap();
//! println!("{} ({} bytes, {})", snap.title, snap.html.len(), snap.verdict);
//! let ua = engine.evaluate("navigator.userAgent").unwrap();
//! ```

use std::sync::mpsc::{channel, Receiver, Sender};
use std::sync::Mutex;
use std::thread::JoinHandle;
use std::time::Duration;

pub use crate::stealth::{self, StealthProfile};

/// A `Send` snapshot of a rendered page (the `Page` itself stays on the engine
/// thread).
#[derive(Debug, Clone)]
pub struct PageSnapshot {
    pub url: String,
    pub title: String,
    pub html: String,
    pub text: String,
    /// Honest outcome tag: `pass`, `thin-shell`, `render-incomplete`,
    /// `edge-block`, `sensor-fail`, `challenge-incomplete`.
    pub verdict: String,
    /// Whether `verdict` is one of the challenge classes.
    pub is_challenge: bool,
}

/// A `Send` result from BrowserOxide's native redirect-following client.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RedirectSnapshot {
    pub url: String,
    pub status: u16,
}

/// A `Send` result from BrowserOxide's route-scoped native HTTP client.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HttpSnapshot {
    pub url: String,
    pub status: u16,
    pub html: String,
}

/// Errors surfaced across the channel boundary (all `Send`).
#[derive(Debug, thiserror::Error)]
pub enum HostError {
    #[error("engine thread is no longer running")]
    Disconnected,
    #[error("no current page — call navigate() first")]
    NoPage,
    #[error("engine error: {0}")]
    Engine(String),
    /// A route-session request exceeded its whole-request deadline (pooled
    /// connections were discarded; the session stays usable), or a cold
    /// navigation failed after its caller's budget ran out.
    #[error("{operation} timed out after {} ms", .timeout.as_millis())]
    Timeout {
        operation: &'static str,
        timeout: Duration,
    },
}

enum Cmd {
    Navigate {
        url: String,
        profile: Box<StealthProfile>,
        max_iter: u8,
        budget: Option<Duration>,
        reply: Sender<Result<PageSnapshot, HostError>>,
    },
    Evaluate {
        js: String,
        reply: Sender<Result<String, HostError>>,
    },
    QueryText {
        selector: String,
        reply: Sender<Result<Option<String>, HostError>>,
    },
    Shutdown,
}

enum RouteSessionCmd {
    Fetch {
        url: String,
        max_redirects: u8,
        reply: Sender<Result<HttpSnapshot, HostError>>,
    },
    NavigateWarm {
        url: String,
        reply: Sender<Result<PageSnapshot, HostError>>,
    },
    ResolveRedirect {
        url: String,
        max_redirects: u8,
        reply: Sender<Result<RedirectSnapshot, HostError>>,
    },
    Shutdown,
}

/// A route-affine warm BrowserOxide session. The dedicated engine thread owns
/// one immutable profile, one isolated native HTTP client and one PagePool.
/// Only immutable snapshots cross the thread boundary.
pub struct RouteSessionHandle {
    tx: Mutex<Option<Sender<RouteSessionCmd>>>,
    thread: Mutex<Option<JoinHandle<()>>>,
}

impl RouteSessionHandle {
    pub fn spawn(profile: StealthProfile, pool_size: usize) -> Result<Self, HostError> {
        Self::spawn_with_connect_timeout(profile, pool_size, Duration::from_secs(10))
    }

    pub fn spawn_with_connect_timeout(
        profile: StealthProfile,
        pool_size: usize,
        connect_timeout: Duration,
    ) -> Result<Self, HostError> {
        Self::spawn_with_timeouts(
            profile,
            pool_size,
            connect_timeout,
            DEFAULT_ROUTE_REQUEST_TIMEOUT,
        )
    }

    /// `request_timeout` is one overall budget per `fetch` /
    /// `resolve_redirect` call: connect, proxy handshake, TLS, every redirect
    /// hop, response headers and body. On expiry the in-flight future is
    /// dropped (closing its sockets), pooled connections are discarded, and
    /// the call returns [`HostError::Timeout`]; the session keeps serving.
    pub fn spawn_with_timeouts(
        profile: StealthProfile,
        pool_size: usize,
        connect_timeout: Duration,
        request_timeout: Duration,
    ) -> Result<Self, HostError> {
        if pool_size == 0 {
            return Err(HostError::Engine(
                "route session pool size must be positive".into(),
            ));
        }
        if request_timeout.is_zero() {
            return Err(HostError::Engine(
                "route session request timeout must be positive".into(),
            ));
        }
        let (tx, rx) = channel::<RouteSessionCmd>();
        let (ready_tx, ready_rx) = channel::<Result<(), HostError>>();
        let thread = std::thread::Builder::new()
            .name("browser-oxide-route-session".into())
            .spawn(move || {
                route_session_loop(
                    rx,
                    profile,
                    pool_size,
                    connect_timeout,
                    request_timeout,
                    ready_tx,
                )
            })
            .map_err(|e| HostError::Engine(format!("failed to spawn route session thread: {e}")))?;

        match ready_rx.recv().map_err(|_| HostError::Disconnected)? {
            Ok(()) => Ok(Self {
                tx: Mutex::new(Some(tx)),
                thread: Mutex::new(Some(thread)),
            }),
            Err(error) => {
                let _ = thread.join();
                Err(error)
            }
        }
    }

    pub fn fetch(&self, url: &str, max_redirects: u8) -> Result<HttpSnapshot, HostError> {
        let (reply, rx) = channel();
        let guard = self.tx.lock().map_err(|_| HostError::Disconnected)?;
        let tx = guard.as_ref().ok_or(HostError::Disconnected)?;
        tx.send(RouteSessionCmd::Fetch {
            url: url.to_string(),
            max_redirects,
            reply,
        })
        .map_err(|_| HostError::Disconnected)?;
        drop(guard);
        rx.recv().map_err(|_| HostError::Disconnected)?
    }

    pub fn navigate_warm(&self, url: &str) -> Result<PageSnapshot, HostError> {
        let (reply, rx) = channel();
        let guard = self.tx.lock().map_err(|_| HostError::Disconnected)?;
        let tx = guard.as_ref().ok_or(HostError::Disconnected)?;
        tx.send(RouteSessionCmd::NavigateWarm {
            url: url.to_string(),
            reply,
        })
        .map_err(|_| HostError::Disconnected)?;
        drop(guard);
        rx.recv().map_err(|_| HostError::Disconnected)?
    }

    pub fn resolve_redirect(
        &self,
        url: &str,
        max_redirects: u8,
    ) -> Result<RedirectSnapshot, HostError> {
        let (reply, rx) = channel();
        let guard = self.tx.lock().map_err(|_| HostError::Disconnected)?;
        let tx = guard.as_ref().ok_or(HostError::Disconnected)?;
        tx.send(RouteSessionCmd::ResolveRedirect {
            url: url.to_string(),
            max_redirects,
            reply,
        })
        .map_err(|_| HostError::Disconnected)?;
        drop(guard);
        rx.recv().map_err(|_| HostError::Disconnected)?
    }

    pub fn close(&self) -> Result<(), HostError> {
        let tx = self.tx.lock().map_err(|_| HostError::Disconnected)?.take();
        if let Some(tx) = tx {
            let _ = tx.send(RouteSessionCmd::Shutdown);
        }
        if let Some(thread) = self
            .thread
            .lock()
            .map_err(|_| HostError::Disconnected)?
            .take()
        {
            thread
                .join()
                .map_err(|_| HostError::Engine("route session thread panicked".into()))?;
        }
        Ok(())
    }
}

impl Drop for RouteSessionHandle {
    fn drop(&mut self) {
        let _ = self.close();
    }
}

fn snapshot_page(page: &mut crate::Page) -> PageSnapshot {
    let verdict = page.challenge_verdict();
    PageSnapshot {
        url: page.url().to_string(),
        title: page.title(),
        html: page.content(),
        text: page.visible_text(),
        verdict: verdict.as_str().to_string(),
        is_challenge: verdict.is_challenge(),
    }
}

/// Whole-request budget for route-session native HTTP when the caller does
/// not choose one.
pub const DEFAULT_ROUTE_REQUEST_TIMEOUT: Duration = Duration::from_secs(30);

/// Run `request` under one overall deadline. Expiry drops the future, which
/// closes every socket it owned; `client`'s pools are then emptied so a
/// connection that stalled once (an H2 sender, a returned H1 lease) is never
/// reused.
async fn with_request_deadline<T>(
    client: &crate::net::HttpClient,
    operation: &'static str,
    timeout: Duration,
    request: impl std::future::Future<Output = Result<T, crate::net::error::NetError>>,
) -> Result<T, HostError> {
    match tokio::time::timeout(timeout, request).await {
        Ok(Ok(value)) => Ok(value),
        // A connection-establishment bound (same budget, started later) can win
        // the race in the deadline's final tick; it is the same timeout.
        Ok(Err(crate::net::error::NetError::Timeout(_))) | Err(_) => {
            client.discard_pooled_connections().await;
            Err(HostError::Timeout { operation, timeout })
        }
        Ok(Err(error)) => Err(HostError::Engine(error.to_string())),
    }
}

fn route_session_loop(
    rx: Receiver<RouteSessionCmd>,
    profile: StealthProfile,
    pool_size: usize,
    connect_timeout: Duration,
    request_timeout: Duration,
    ready: Sender<Result<(), HostError>>,
) {
    let rt = match tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
    {
        Ok(runtime) => runtime,
        Err(error) => {
            let _ = ready.send(Err(HostError::Engine(format!(
                "failed to build route session runtime: {error}"
            ))));
            return;
        }
    };
    let local = tokio::task::LocalSet::new();

    local.block_on(&rt, async move {
        let client = match crate::net::HttpClient::new_with_timeouts(
            &profile,
            connect_timeout,
            Some(request_timeout),
        ) {
            Ok(client) => client,
            Err(error) => {
                let _ = ready.send(Err(HostError::Engine(error.to_string())));
                return;
            }
        };
        let pool = crate::pool::PagePool::new(pool_size);
        let _ = ready.send(Ok(()));

        while let Ok(cmd) = rx.recv() {
            match cmd {
                RouteSessionCmd::Shutdown => break,
                RouteSessionCmd::Fetch {
                    url,
                    max_redirects,
                    reply,
                } => {
                    let result = with_request_deadline(
                        &client,
                        "fetch",
                        request_timeout,
                        client.get_follow(&url, max_redirects),
                    )
                    .await
                    .map(|response| HttpSnapshot {
                        url: response.url.clone(),
                        status: response.status,
                        html: response.text(),
                    });
                    let _ = reply.send(result);
                }
                RouteSessionCmd::NavigateWarm { url, reply } => {
                    let result = match pool
                        .navigate_with_client(&url, profile.clone(), &client)
                        .await
                    {
                        Ok(mut page) => {
                            let snapshot = snapshot_page(&mut page);
                            pool.release(page);
                            Ok(snapshot)
                        }
                        Err(error) => Err(HostError::Engine(error.to_string())),
                    };
                    let _ = reply.send(result);
                }
                RouteSessionCmd::ResolveRedirect {
                    url,
                    max_redirects,
                    reply,
                } => {
                    let result = with_request_deadline(
                        &client,
                        "resolve_redirect",
                        request_timeout,
                        client.get_follow_until_site_change(&url, max_redirects),
                    )
                    .await
                    .map(|response| RedirectSnapshot {
                        url: response.url,
                        status: response.status,
                    });
                    let _ = reply.send(result);
                }
            }
        }
    });
}

/// A movable, cloneable* handle to the engine thread.
///
/// \*Clone the inner `Sender` if you need multiple producers; the bundled
/// thread join lives on the original handle and runs on `Drop`.
pub struct EngineHandle {
    // `Mutex` makes the handle `Sync` (a bare `mpsc::Sender` is `!Sync`), so it
    // can sit behind an `Arc` shared by the Python `Browser`/`Page` objects and
    // be borrowed across `Python::allow_threads`.
    tx: Mutex<Sender<Cmd>>,
    thread: Option<JoinHandle<()>>,
}

impl EngineHandle {
    /// Spawn the dedicated engine thread and return a handle to it.
    pub fn spawn() -> Self {
        let (tx, rx) = channel::<Cmd>();
        let thread = std::thread::Builder::new()
            .name("browser-oxide-engine".into())
            .spawn(move || engine_loop(rx))
            .expect("failed to spawn browser_oxide engine thread");
        EngineHandle {
            tx: Mutex::new(tx),
            thread: Some(thread),
        }
    }

    /// Navigate (cold path, humanized) and return a snapshot. Blocks the caller
    /// until the engine thread finishes the navigation.
    pub fn navigate(
        &self,
        url: &str,
        profile: StealthProfile,
        max_iter: u8,
    ) -> Result<PageSnapshot, HostError> {
        self.navigate_within(url, profile, max_iter, None)
    }

    /// [`Self::navigate`] that returns the page it has once `budget` runs
    /// out, for a caller that stops waiting then (see
    /// [`crate::page::set_navigation_deadline`]).
    pub fn navigate_within(
        &self,
        url: &str,
        profile: StealthProfile,
        max_iter: u8,
        budget: Option<Duration>,
    ) -> Result<PageSnapshot, HostError> {
        let (reply, rx) = channel();
        self.tx
            .lock()
            .map_err(|_| HostError::Disconnected)?
            .send(Cmd::Navigate {
                url: url.to_string(),
                profile: Box::new(profile),
                max_iter,
                budget,
                reply,
            })
            .map_err(|_| HostError::Disconnected)?;
        rx.recv().map_err(|_| HostError::Disconnected)?
    }

    /// Evaluate JS against the page from the most recent `navigate`.
    pub fn evaluate(&self, js: &str) -> Result<String, HostError> {
        let (reply, rx) = channel();
        self.tx
            .lock()
            .map_err(|_| HostError::Disconnected)?
            .send(Cmd::Evaluate {
                js: js.to_string(),
                reply,
            })
            .map_err(|_| HostError::Disconnected)?;
        rx.recv().map_err(|_| HostError::Disconnected)?
    }

    /// `querySelector(selector)?.textContent` against the current page.
    pub fn query_text(&self, selector: &str) -> Result<Option<String>, HostError> {
        let (reply, rx) = channel();
        self.tx
            .lock()
            .map_err(|_| HostError::Disconnected)?
            .send(Cmd::QueryText {
                selector: selector.to_string(),
                reply,
            })
            .map_err(|_| HostError::Disconnected)?;
        rx.recv().map_err(|_| HostError::Disconnected)?
    }
}

impl Drop for EngineHandle {
    fn drop(&mut self) {
        if let Ok(tx) = self.tx.lock() {
            let _ = tx.send(Cmd::Shutdown);
        }
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
    }
}

/// The engine thread's main loop. Owns the live `Page` and a current-thread
/// runtime + `LocalSet` (required because the engine spawns `!Send` tasks).
fn engine_loop(rx: Receiver<Cmd>) {
    let rt = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .expect("failed to build engine runtime");
    let local = tokio::task::LocalSet::new();

    local.block_on(&rt, async move {
        let mut current: Option<crate::Page> = None;

        // Blocking recv() between commands is fine: this thread does nothing
        // else, and during a navigate `.await` the LocalSet drives the engine's
        // own tasks. Commands are processed strictly one at a time.
        while let Ok(cmd) = rx.recv() {
            match cmd {
                Cmd::Shutdown => break,
                Cmd::Navigate {
                    url,
                    profile,
                    max_iter,
                    budget,
                    reply,
                } => {
                    let deadline = budget.map(|b| std::time::Instant::now() + b);
                    crate::page::set_navigation_deadline(deadline);
                    let res = crate::Page::navigate(&url, *profile, max_iter).await;
                    crate::page::set_navigation_deadline(None);
                    let res = match res {
                        Ok(mut page) => {
                            let snap = snapshot_page(&mut page);
                            current = Some(page);
                            Ok(snap)
                        }
                        // A navigation that fails once the caller's deadline has passed
                        // ran out of time (a fetch cut off at the deadline, or a loop that
                        // had none left to build a page), whatever the engine's message.
                        Err(_) if deadline.is_some_and(|d| std::time::Instant::now() >= d) => {
                            Err(HostError::Timeout {
                                operation: "navigate",
                                timeout: budget.unwrap_or_default(),
                            })
                        }
                        Err(e) => Err(HostError::Engine(e.to_string())),
                    };
                    let _ = reply.send(res);
                }
                Cmd::Evaluate { js, reply } => {
                    let res = match current.as_mut() {
                        Some(p) => p
                            .evaluate(&js)
                            .map_err(|e| HostError::Engine(e.to_string())),
                        None => Err(HostError::NoPage),
                    };
                    let _ = reply.send(res);
                }
                Cmd::QueryText { selector, reply } => {
                    let res = match current.as_mut() {
                        Some(p) => Ok(p.text_of(&selector)),
                        None => Err(HostError::NoPage),
                    };
                    let _ = reply.send(res);
                }
            }
        }
    });
}
