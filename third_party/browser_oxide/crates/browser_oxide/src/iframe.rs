//! Iframe support for browser_oxide.
//!
//! Each iframe with `srcdoc` gets its own DOM tree, V8 runtime, and event loop.
//! Communication between parent and child is via serialized postMessage: the
//! JS side of each realm queues outgoing messages (`_browser_oxide.__frameOutbox`)
//! and the owning [`crate::page::Page`] relays them between isolates as JSON
//! (see `Page::pump_iframes`).

use crate::dom::node::{NodeData, NodeId};
use crate::dom::Dom;
use crate::event_loop::BrowserEventLoop;
use crate::js_runtime::runtime::BrowserRuntimeOptions;
use crate::js_runtime::BrowserJsRuntime;
use std::time::Duration;
use tracing;

/// Info about an iframe found in the DOM.
pub struct IframeInfo {
    pub node_id: NodeId,
    pub srcdoc: Option<String>,
    pub src: Option<String>,
}

/// A child iframe with its own V8 runtime and DOM.
pub struct ChildIframe {
    pub node_id: NodeId,
    pub event_loop: BrowserEventLoop,
    /// Origin of the framed document (`"null"` for srcdoc frames), checked
    /// against a postMessage targetOrigin and reported as `event.origin`.
    pub origin: String,
}

fn iframe_debug() -> bool {
    static ON: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
    *ON.get_or_init(|| std::env::var_os("BROWSER_OXIDE_IFRAME_DEBUG").is_some())
}

impl ChildIframe {
    /// Create a child iframe from srcdoc HTML.
    pub async fn from_srcdoc(
        node_id: NodeId,
        html: &str,
        profile: &crate::stealth::StealthProfile,
    ) -> Result<Self, deno_core::error::AnyError> {
        let dom = crate::html_parser::parse_html(html);
        let scripts = crate::script_runner::find_scripts(&dom);
        let stylesheet_entries = crate::stylesheet_collector::find_stylesheets(&dom);
        let stylesheets = crate::stylesheet_collector::resolve_inline_only(&stylesheet_entries);

        let runtime = BrowserJsRuntime::with_options(
            dom,
            BrowserRuntimeOptions {
                stealth_profile: Some(profile.clone()),
                stylesheets,
                ..Default::default()
            },
        );
        let mut event_loop = BrowserEventLoop::new(runtime);

        // Execute scripts in the child's own V8 context. W2.7 — Chrome
        // reports `about:srcdoc` for srcdoc iframe stack frames.
        for (i, script) in scripts.iter().enumerate() {
            if script.src.is_some() {
                continue;
            } // Skip external scripts in srcdoc
            if script.code.trim().is_empty() {
                continue;
            }
            let _ = event_loop.execute_script(&format!("_browser_oxide.__setCurrentScript({})", script.node_id));
            if let Err(e) = event_loop.execute_script_with_name(&script.code, "about:srcdoc") {
                tracing::warn!(script_index = i, error = %e, "iframe script error");
            }
            let _ = event_loop.execute_script("_browser_oxide.__setCurrentScript(null)");
        }

        // Run child event loop
        event_loop.run_until_idle(Duration::from_secs(5)).await?;

        Ok(Self {
            node_id,
            event_loop,
            origin: "null".to_string(),
        })
    }

    /// Create a child iframe by fetching src URL via HTTP client.
    ///
    /// `parent_url` is the embedding document: when given, the frame is
    /// requested as an iframe navigation from it (`sec-fetch-dest: iframe`)
    /// and its `window.parent`/`top` become a cross-origin proxy that relays
    /// postMessage back to the parent. `initial_idle` bounds the first event
    /// loop run; a frame the caller keeps pumping only needs a short one.
    pub async fn from_url(
        node_id: NodeId,
        url: &str,
        client: &crate::net::HttpClient,
        stealth_profile: Option<&crate::stealth::StealthProfile>,
        parent_url: Option<&str>,
        initial_idle: Duration,
    ) -> Result<Self, deno_core::error::AnyError> {
        // CSP `frame-src` enforcement (falls back to child-src then
        // default-src). Real Chrome refuses to navigate iframes whose
        // src violates the parent's CSP, surfacing the same network-
        // error shape we return on op_fetch blocks.
        if let Ok(parsed_url) = url::Url::parse(url) {
            if let Err(violated) = crate::js_runtime::extensions::fetch_ext::check_csp(
                crate::net::csp::Directive::FrameSrc,
                &parsed_url,
                None,
                false,
            ) {
                eprintln!(
                    "[csp] Refused to frame '{}' because it violates the following Content Security Policy directive: \"{}\".",
                    url, violated
                );
                return Err(deno_core::error::AnyError::msg(format!(
                    "iframe blocked by CSP: {}",
                    url
                )));
            }
        }

        let resp = match parent_url {
            Some(parent) => Self::fetch_frame_document(client, url, parent).await,
            None => client.get(url).await,
        }
        .map_err(|e| deno_core::error::AnyError::msg(format!("iframe fetch error: {}", e)))?;

        if !resp.ok() {
            return Err(deno_core::error::AnyError::msg(format!(
                "iframe fetch {} returned {}",
                url, resp.status
            )));
        }

        let html = resp.text();
        let header_csp = resp.headers.get("content-security-policy").cloned().unwrap_or_default();
        if iframe_debug() {
            eprintln!("[iframe] {} -> {} ({} bytes)", url, resp.status, html.len());
        }
        // Skip if response looks like non-HTML (binary, error page)
        if html.trim().is_empty() {
            return Self::from_srcdoc(
                node_id,
                "<html><body></body></html>",
                stealth_profile.unwrap(),
            )
            .await;
        }

        let dom = crate::html_parser::parse_html(&html);
        let scripts = crate::script_runner::find_scripts(&dom);
        let stylesheet_entries = crate::stylesheet_collector::find_stylesheets(&dom);

        // Fetch external stylesheets
        let mut stylesheets = Vec::new();
        for entry in &stylesheet_entries {
            match entry {
                crate::stylesheet_collector::StylesheetEntry::Inline(css) => {
                    stylesheets.push(css.clone());
                }
                crate::stylesheet_collector::StylesheetEntry::External(href) => {
                    let full_url = if href.starts_with("http") {
                        href.clone()
                    } else if href.starts_with('/') {
                        if let Ok(base) = url::Url::parse(url) {
                            format!(
                                "{}://{}{}",
                                base.scheme(),
                                base.host_str().unwrap_or(""),
                                href
                            )
                        } else {
                            continue;
                        }
                    } else {
                        continue;
                    };
                    if let Ok(resp) = client.get_follow(&full_url, 5).await {
                        if resp.ok() {
                            let text = resp.text();
                            if !text.trim_start().starts_with("<!") {
                                stylesheets.push(text);
                            }
                        }
                    }
                }
            }
        }

        let mut options = BrowserRuntimeOptions {
            stylesheets,
            is_secure_context: crate::page::is_secure_url(url),
            ..Default::default()
        };
        if let Some(profile) = stealth_profile {
            options.stealth_profile = Some(profile.clone());
        }

        let runtime = BrowserJsRuntime::with_options(dom, options);
        let mut event_loop = BrowserEventLoop::new(runtime);

        // Set location (URL-state setup, not a real navigation — reset the
        // nav-pending signal so the frame's event loop doesn't short-circuit).
        let url_js = url.replace('\\', "\\\\").replace('\'', "\\'");
        event_loop
            .execute_script(&format!("location.href = '{}';", url_js))
            .ok();
        event_loop.reset_nav_pending();
        // Only a cross-origin frame gets the relaying parent proxy: a same-origin
        // one would need synchronous access to the parent's DOM, which lives in
        // another isolate, so it keeps the self-referential parent.
        let parent_origin = parent_url
            .and_then(|p| url::Url::parse(p).ok())
            .map(|p| p.origin())
            .filter(|p| url::Url::parse(url).map(|u| &u.origin() != p).unwrap_or(false));
        if let Some(parent_origin) = parent_origin {
            let origin_js = serde_json::to_string(&parent_origin.ascii_serialization())
                .unwrap_or_else(|_| "\"null\"".to_string());
            event_loop
                .execute_script(&format!("_browser_oxide.__setFrameParent({});", origin_js))
                .ok();
        }

        // Trusted Types enforcement must be in place before the document's own
        // scripts run (CSP `require-trusted-types-for`, header or <meta>).
        let csp_js = serde_json::to_string(&header_csp).unwrap_or_else(|_| "\"\"".to_string());
        event_loop
            .execute_script(&format!(
                "_browser_oxide.__applyTrustedTypesCsp && _browser_oxide.__applyTrustedTypesCsp({});",
                csp_js
            ))
            .ok();

        // Execute scripts, fetching external ones
        for (i, script) in scripts.iter().enumerate() {
            let code = if let Some(src) = &script.src {
                let full_url = if src.starts_with("http") {
                    src.clone()
                } else if src.starts_with('/') {
                    if let Ok(base) = url::Url::parse(url) {
                        format!(
                            "{}://{}{}",
                            base.scheme(),
                            base.host_str().unwrap_or(""),
                            src
                        )
                    } else {
                        continue;
                    }
                } else {
                    continue;
                };
                match client.get_follow(&full_url, 5).await {
                    Ok(resp) if resp.ok() => {
                        let text = resp.text();
                        if text.trim_start().starts_with("<!") {
                            continue;
                        }
                        text
                    }
                    _ => continue,
                }
            } else {
                script.code.clone()
            };

            if code.trim().is_empty() {
                continue;
            }
            // W2.7 — name scripts by their actual URL (external src or
            // the iframe document URL for inline). Chrome stack frames
            // are URL-tagged, not anonymous.
            let name = if let Some(src) = &script.src {
                src.clone()
            } else {
                url.to_string()
            };
            // document.currentScript is this element while it runs.
            let _ = event_loop.execute_script(&format!("_browser_oxide.__setCurrentScript({})", script.node_id));
            if let Err(e) = event_loop.execute_script_with_name(&code, &name) {
                if iframe_debug() {
                    eprintln!("[iframe] script {} ({}) error: {}", i, name, e);
                }
                tracing::warn!(script_index = i, error = %e, "iframe script error");
            }
            let _ = event_loop.execute_script("_browser_oxide.__setCurrentScript(null)");
        }

        // Advance the document lifecycle the way the top-level build does
        // (loading -> interactive -> complete): framed documents gate their
        // start-up on DOMContentLoaded / load / readyState like any other.
        event_loop
            .execute_script(
                r#"setTimeout(() => {
                try { globalThis._browser_oxide.__documentReadyState = 'interactive'; } catch (_e) {}
                document.dispatchEvent(new Event('readystatechange'));
                document.dispatchEvent(new Event('DOMContentLoaded', {bubbles: true}));
                window.dispatchEvent(new Event('DOMContentLoaded', {bubbles: true}));
                try { globalThis._browser_oxide.__documentReadyState = 'complete'; } catch (_e) {}
                document.dispatchEvent(new Event('readystatechange'));
                window.dispatchEvent(new Event('load'));
            }, 0);"#,
            )
            .ok();

        event_loop.run_until_idle(initial_idle).await?;

        let origin = url::Url::parse(url)
            .map(|u| u.origin().ascii_serialization())
            .unwrap_or_else(|_| "null".to_string());
        Ok(Self {
            node_id,
            event_loop,
            origin,
        })
    }

    /// GET `url` as an iframe navigation embedded by `parent_url`: Chrome's
    /// navigation headers with `sec-fetch-dest: iframe`, a `sec-fetch-site`
    /// relative to the parent, and no `sec-fetch-user` (no user gesture).
    async fn fetch_frame_document(
        client: &crate::net::HttpClient,
        url: &str,
        parent_url: &str,
    ) -> Result<crate::net::Response, crate::net::error::NetError> {
        let (Ok(target), Ok(parent)) = (url::Url::parse(url), url::Url::parse(parent_url)) else {
            return client.get(url).await;
        };
        let host = target.host_str().unwrap_or("");
        let accept_ch = client.has_accept_ch(host).await;
        let mut hdrs = crate::net::headers::nav_headers_for_url(client.profile(), url, accept_ch);
        let site = if target.origin() == parent.origin() {
            "same-origin"
        } else if registrable_domain(host) == registrable_domain(parent.host_str().unwrap_or("")) {
            "same-site"
        } else {
            "cross-site"
        };
        hdrs.retain(|(k, _)| !k.eq_ignore_ascii_case("sec-fetch-user"));
        for (k, v) in hdrs.iter_mut() {
            if k.eq_ignore_ascii_case("sec-fetch-site") {
                *v = site.to_string();
            } else if k.eq_ignore_ascii_case("sec-fetch-dest") {
                *v = "iframe".to_string();
            }
        }
        client.get_with_exact_headers(url, &hdrs).await
    }

    /// Run the frame's event loop for up to `budget`, so its timers and
    /// fetches keep progressing while the parent page is polled.
    pub async fn pump(&mut self, budget: Duration) {
        let _ = self.event_loop.run_until_idle(budget).await;
    }

    /// Deliver a message the parent posted to this frame (`data_json` is the
    /// JSON-serialized payload, `origin` the parent's origin).
    pub fn deliver_message(&mut self, data_json: &str, origin: &str) {
        let data = serde_json::to_string(data_json).unwrap_or_else(|_| "\"null\"".to_string());
        let origin = serde_json::to_string(origin).unwrap_or_else(|_| "\"\"".to_string());
        // Listener exceptions come back as the returned stack string.
        let js = format!(
            "(() => {{ try {{ _browser_oxide.__deliverFrameMessage && _browser_oxide.__deliverFrameMessage({}, {}); return ''; }} catch (e) {{ return String((e && e.stack) || e); }} }})()",
            data, origin
        );
        let thrown = self.event_loop.execute_script(&js).unwrap_or_default();
        if !thrown.is_empty() && iframe_debug() {
            eprintln!("[iframe] message listener in {} threw: {}", self.origin, thrown);
        }
    }

    /// Thread-safe handle to this frame's isolate, for a deadline watchdog.
    pub fn isolate_handle(&mut self) -> deno_core::v8::IsolateHandle {
        self.event_loop.runtime_mut().isolate_handle()
    }

    /// Clear a watchdog's `terminate_execution` so the frame can run again.
    pub fn cancel_terminate_execution(&mut self) {
        self.event_loop.runtime_mut().cancel_terminate_execution();
    }

    /// Take the messages this frame posted to its parent since the last call,
    /// as `(data_json, target_origin)` pairs.
    pub fn drain_outbox(&mut self) -> Vec<(String, String)> {
        self.event_loop
            .execute_script("_browser_oxide.__drainFrameOutbox ? _browser_oxide.__drainFrameOutbox() : '[]'")
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_default()
    }

    /// Evaluate JS in the child's V8 context.
    pub fn evaluate(&mut self, js: &str) -> Result<String, deno_core::error::AnyError> {
        self.event_loop.execute_script(js)
    }

    /// Query the child's DOM for text content of a selector match.
    pub fn query_text(&mut self, selector: &str) -> Option<String> {
        self.evaluate(&format!(
            r#"(() => {{ const el = document.querySelector("{}"); return el ? el.textContent : ""; }})()"#,
            selector.replace('"', "\\\"")
        )).ok().filter(|s| !s.is_empty())
    }
}

/// Last two labels of a host — a coarse registrable-domain approximation used
/// only to tell `same-site` from `cross-site` for frame requests.
fn registrable_domain(host: &str) -> String {
    let labels: Vec<&str> = host.trim_end_matches('.').rsplit('.').take(2).collect();
    labels.into_iter().rev().collect::<Vec<_>>().join(".")
}

/// Find all `<iframe>` elements in the DOM.
pub fn find_iframes(dom: &Dom) -> Vec<IframeInfo> {
    let mut iframes = Vec::new();
    collect_iframes(dom, NodeId::DOCUMENT, &mut iframes);
    iframes
}

fn collect_iframes(dom: &Dom, node_id: NodeId, iframes: &mut Vec<IframeInfo>) {
    let children = dom.children(node_id);
    for child_id in children {
        if let Some(node) = dom.get(child_id) {
            if let NodeData::Element(elem) = &node.data {
                if elem.name.local.eq_ignore_ascii_case("iframe") {
                    let srcdoc = elem
                        .attrs
                        .iter()
                        .find(|a| a.name.local == "srcdoc")
                        .map(|a| a.value.clone());
                    let src = elem
                        .attrs
                        .iter()
                        .find(|a| a.name.local == "src")
                        .map(|a| a.value.clone());
                    iframes.push(IframeInfo {
                        node_id: child_id,
                        srcdoc,
                        src,
                    });
                }
                // Widgets such as Turnstile mount their iframe inside a (closed) shadow
                // root, which hangs off the host rather than its children.
                if let Some(shadow) = elem.shadow_root {
                    collect_iframes(dom, shadow, iframes);
                }
            }
            collect_iframes(dom, child_id, iframes);
        }
    }
}
