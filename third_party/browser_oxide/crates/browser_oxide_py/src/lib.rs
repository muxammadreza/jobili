//! Python bindings for browser_oxide (PyO3).
//!
//! Idiomatic Python surface over [`browser_oxide_host`]: `Browser`, `Page`,
//! `Profile`. The engine is `!Send` (per-thread V8); `browser_oxide_host` runs
//! it on a dedicated thread, so the `Browser`/`Page` objects are ordinary
//! GIL-friendly Python objects and the GIL is released during navigation.

use std::sync::{Arc, Mutex};
use std::time::Duration;

use browser_oxide::host::{
    stealth::presets, EngineHandle, HostError, HttpSnapshot, PageSnapshot, RedirectSnapshot,
    RouteSessionHandle, StealthProfile,
};
use pyo3::exceptions::{PyRuntimeError, PyTimeoutError};
use pyo3::prelude::*;

fn to_pyerr<E: std::fmt::Display>(e: E) -> PyErr {
    PyRuntimeError::new_err(e.to_string())
}

/// Route-session and budgeted navigation errors: a deadline expiry surfaces
/// as the builtin `TimeoutError` so callers can tell a stalled route from
/// other native failures; everything else stays `RuntimeError`.
fn route_pyerr(e: HostError) -> PyErr {
    match e {
        HostError::Timeout { .. } => PyTimeoutError::new_err(e.to_string()),
        other => to_pyerr(other),
    }
}

/// A browser identity (TLS + headers + navigator + GPU + fingerprint seeds).
#[pyclass(module = "browser_oxide._native", from_py_object)]
#[derive(Clone)]
struct Profile {
    inner: StealthProfile,
}

#[pymethods]
impl Profile {
    /// Chrome 148 on macOS (the default).
    #[staticmethod]
    fn chrome() -> Self {
        Self {
            inner: presets::chrome_148_macos(),
        }
    }
    /// Firefox 135 on macOS (real NSS ClientHello).
    #[staticmethod]
    fn firefox() -> Self {
        Self {
            inner: presets::firefox_135_macos(),
        }
    }
    /// Safari 18 on iPhone 15 Pro.
    #[staticmethod]
    fn iphone() -> Self {
        Self {
            inner: presets::iphone_15_pro_safari_18(),
        }
    }
    /// Chrome 148 on Pixel 9 Pro (Android).
    #[staticmethod]
    fn pixel() -> Self {
        Self {
            inner: presets::pixel_9_pro_chrome_148(),
        }
    }
    /// Load a custom profile from a YAML or JSON file.
    #[staticmethod]
    fn from_file(path: &str) -> PyResult<Self> {
        StealthProfile::load_from_file(path)
            .map(|inner| Self { inner })
            .map_err(to_pyerr)
    }

    fn __repr__(&self) -> String {
        format!("Profile(user_agent={:?})", self.inner.user_agent)
    }
}

/// A stealth headless browser. Spawns the engine thread on construction; the
/// thread is shut down when the object (and any pages from it) are dropped.
#[pyclass(module = "browser_oxide._native")]
struct Browser {
    engine: Arc<EngineHandle>,
    profile: StealthProfile,
}

#[pymethods]
impl Browser {
    #[new]
    #[pyo3(signature = (profile=None))]
    fn new(profile: Option<Profile>) -> Self {
        Browser {
            engine: Arc::new(EngineHandle::spawn()),
            profile: profile
                .map(|p| p.inner)
                .unwrap_or_else(presets::chrome_148_macos),
        }
    }

    /// Navigate to `url` and return a `Page`. Releases the GIL while the engine
    /// thread does the work. With `budget_ms`, the navigation returns the page
    /// it has once that many milliseconds have passed; if it has none by then
    /// (for example the document fetch stalled), it raises `TimeoutError`.
    #[pyo3(signature = (url, max_iterations=5, budget_ms=None))]
    fn navigate(
        &self,
        py: Python<'_>,
        url: &str,
        max_iterations: u8,
        budget_ms: Option<u64>,
    ) -> PyResult<Page> {
        let engine = Arc::clone(&self.engine);
        let profile = self.profile.clone();
        let url = url.to_string();
        let budget = budget_ms.map(std::time::Duration::from_millis);
        let snap = py
            .detach(move || engine.navigate_within(&url, profile, max_iterations, budget))
            .map_err(route_pyerr)?;
        Ok(Page {
            engine: Arc::clone(&self.engine),
            snap,
        })
    }

    /// Evaluate JS against the most recently navigated page.
    fn evaluate(&self, py: Python<'_>, js: &str) -> PyResult<String> {
        let engine = Arc::clone(&self.engine);
        let js = js.to_string();
        py.detach(move || engine.evaluate(&js)).map_err(to_pyerr)
    }

    /// `querySelector(selector).textContent` against the current page.
    fn query_text(&self, py: Python<'_>, selector: &str) -> PyResult<Option<String>> {
        let engine = Arc::clone(&self.engine);
        let selector = selector.to_string();
        py.detach(move || engine.query_text(&selector))
            .map_err(to_pyerr)
    }

    /// Idempotent; the engine thread is also stopped on drop.
    fn close(&self) {}

    fn __enter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    #[pyo3(signature = (_exc_type=None, _exc_value=None, _traceback=None))]
    fn __exit__(
        &self,
        _exc_type: Option<Py<pyo3::PyAny>>,
        _exc_value: Option<Py<pyo3::PyAny>>,
        _traceback: Option<Py<pyo3::PyAny>>,
    ) -> bool {
        false
    }
}

/// An immutable snapshot returned by a warm route-session navigation.
#[pyclass(module = "browser_oxide._native")]
struct RoutePageSnapshot {
    snap: PageSnapshot,
}

#[pymethods]
impl RoutePageSnapshot {
    #[getter]
    fn url(&self) -> &str {
        &self.snap.url
    }
    #[getter]
    fn title(&self) -> &str {
        &self.snap.title
    }
    #[getter]
    fn html(&self) -> &str {
        &self.snap.html
    }
    #[getter]
    fn text(&self) -> &str {
        &self.snap.text
    }
    #[getter]
    fn verdict(&self) -> &str {
        &self.snap.verdict
    }
    #[getter]
    fn is_challenge(&self) -> bool {
        self.snap.is_challenge
    }
}

/// Immutable result from the route-scoped native HTTP client.
#[pyclass(module = "browser_oxide._native")]
struct RouteHttpSnapshot {
    snap: HttpSnapshot,
}

#[pymethods]
impl RouteHttpSnapshot {
    #[getter]
    fn url(&self) -> &str {
        &self.snap.url
    }
    #[getter]
    fn status(&self) -> u16 {
        self.snap.status
    }
    #[getter]
    fn html(&self) -> &str {
        &self.snap.html
    }
}

/// Immutable result from the native redirect-following client.
#[pyclass(module = "browser_oxide._native")]
struct RouteRedirectSnapshot {
    snap: RedirectSnapshot,
}

#[pymethods]
impl RouteRedirectSnapshot {
    #[getter]
    fn url(&self) -> &str {
        &self.snap.url
    }
    #[getter]
    fn status(&self) -> u16 {
        self.snap.status
    }
}

/// A route-affine warm browser session. The native host owns one isolated
/// profile/HTTP client/PagePool on a dedicated engine thread.
#[pyclass(module = "browser_oxide._native")]
struct RouteSession {
    handle: Mutex<Option<Arc<RouteSessionHandle>>>,
}

impl RouteSession {
    fn live_handle(&self) -> PyResult<Arc<RouteSessionHandle>> {
        self.handle
            .lock()
            .map_err(|_| PyRuntimeError::new_err("route session lock poisoned"))?
            .as_ref()
            .cloned()
            .ok_or_else(|| PyRuntimeError::new_err("route session is closed"))
    }
}

#[pymethods]
impl RouteSession {
    #[new]
    #[pyo3(signature = (profile=None, pool_size=1, connect_timeout_ms=10000, request_timeout_ms=30000))]
    fn new(
        profile: Option<Profile>,
        pool_size: usize,
        connect_timeout_ms: u64,
        request_timeout_ms: u64,
    ) -> PyResult<Self> {
        let profile = profile
            .map(|p| p.inner)
            .unwrap_or_else(presets::chrome_148_macos);
        if connect_timeout_ms == 0 {
            return Err(PyRuntimeError::new_err("connect_timeout_ms must be positive"));
        }
        if request_timeout_ms == 0 {
            return Err(PyRuntimeError::new_err("request_timeout_ms must be positive"));
        }
        let handle = RouteSessionHandle::spawn_with_timeouts(
            profile,
            pool_size,
            Duration::from_millis(connect_timeout_ms),
            Duration::from_millis(request_timeout_ms),
        )
        .map_err(to_pyerr)?;
        Ok(Self {
            handle: Mutex::new(Some(Arc::new(handle))),
        })
    }

    #[pyo3(signature = (url, max_redirects=10))]
    fn fetch(
        &self,
        py: Python<'_>,
        url: &str,
        max_redirects: u8,
    ) -> PyResult<RouteHttpSnapshot> {
        let handle = self.live_handle()?;
        let url = url.to_string();
        let snap = py
            .detach(move || handle.fetch(&url, max_redirects))
            .map_err(route_pyerr)?;
        Ok(RouteHttpSnapshot { snap })
    }

    fn navigate_warm(&self, py: Python<'_>, url: &str) -> PyResult<RoutePageSnapshot> {
        let handle = self.live_handle()?;
        let url = url.to_string();
        let snap = py
            .detach(move || handle.navigate_warm(&url))
            .map_err(to_pyerr)?;
        Ok(RoutePageSnapshot { snap })
    }

    #[pyo3(signature = (url, max_redirects=10))]
    fn resolve_redirect(
        &self,
        py: Python<'_>,
        url: &str,
        max_redirects: u8,
    ) -> PyResult<RouteRedirectSnapshot> {
        let handle = self.live_handle()?;
        let url = url.to_string();
        let snap = py
            .detach(move || handle.resolve_redirect(&url, max_redirects))
            .map_err(route_pyerr)?;
        Ok(RouteRedirectSnapshot { snap })
    }

    fn close(&self, py: Python<'_>) -> PyResult<()> {
        let handle = self
            .handle
            .lock()
            .map_err(|_| PyRuntimeError::new_err("route session lock poisoned"))?
            .take();
        if let Some(handle) = handle {
            py.detach(move || handle.close()).map_err(to_pyerr)?;
        }
        Ok(())
    }

    fn __enter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    #[pyo3(signature = (_exc_type=None, _exc_value=None, _traceback=None))]
    fn __exit__(
        &self,
        py: Python<'_>,
        _exc_type: Option<Py<pyo3::PyAny>>,
        _exc_value: Option<Py<pyo3::PyAny>>,
        _traceback: Option<Py<pyo3::PyAny>>,
    ) -> PyResult<bool> {
        self.close(py)?;
        Ok(false)
    }
}

/// A rendered page. Accessors are properties; `evaluate`/`query_text` run
/// against the engine's current page.
#[pyclass(module = "browser_oxide._native")]
struct Page {
    engine: Arc<EngineHandle>,
    snap: PageSnapshot,
}

#[pymethods]
impl Page {
    #[getter]
    fn url(&self) -> &str {
        &self.snap.url
    }
    #[getter]
    fn title(&self) -> &str {
        &self.snap.title
    }
    #[getter]
    fn html(&self) -> &str {
        &self.snap.html
    }
    #[getter]
    fn text(&self) -> &str {
        &self.snap.text
    }
    /// One of: pass / thin-shell / render-incomplete / edge-block / sensor-fail
    /// / challenge-incomplete (compares equal to the Python `Verdict` enum).
    #[getter]
    fn verdict(&self) -> &str {
        &self.snap.verdict
    }
    #[getter]
    fn is_challenge(&self) -> bool {
        self.snap.is_challenge
    }

    fn evaluate(&self, py: Python<'_>, js: &str) -> PyResult<String> {
        let engine = Arc::clone(&self.engine);
        let js = js.to_string();
        py.detach(move || engine.evaluate(&js)).map_err(to_pyerr)
    }

    fn query_text(&self, py: Python<'_>, selector: &str) -> PyResult<Option<String>> {
        let engine = Arc::clone(&self.engine);
        let selector = selector.to_string();
        py.detach(move || engine.query_text(&selector))
            .map_err(to_pyerr)
    }

    fn __repr__(&self) -> String {
        format!(
            "Page(url={:?}, verdict={:?}, bytes={})",
            self.snap.url,
            self.snap.verdict,
            self.snap.html.len()
        )
    }
}

#[pymodule]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Browser>()?;
    m.add_class::<Page>()?;
    m.add_class::<Profile>()?;
    m.add_class::<RoutePageSnapshot>()?;
    m.add_class::<RouteHttpSnapshot>()?;
    m.add_class::<RouteRedirectSnapshot>()?;
    m.add_class::<RouteSession>()?;
    Ok(())
}
