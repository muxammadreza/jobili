use crate::js_runtime::state::{ConsoleLevel, ConsoleMessage, DomState};
use deno_core::op2;
use deno_core::OpState;

/// Mirrors page console output to stderr when BROWSER_OXIDE_JS_CONSOLE is set, for
/// diagnosing pages whose scripts stall without any engine-side error. Each message
/// is cut at BROWSER_OXIDE_JS_CONSOLE_MAX characters (default 400).
fn echo(level: &str, msg: &str) {
    static ON: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
    static MAX: std::sync::OnceLock<usize> = std::sync::OnceLock::new();
    if *ON.get_or_init(|| std::env::var_os("BROWSER_OXIDE_JS_CONSOLE").is_some()) {
        let max = *MAX.get_or_init(|| {
            std::env::var("BROWSER_OXIDE_JS_CONSOLE_MAX")
                .ok()
                .and_then(|v| v.parse().ok())
                .unwrap_or(400)
        });
        eprintln!("[js {level}] {}", msg.chars().take(max).collect::<String>());
    }
}

#[op2(fast)]
pub fn op_console_log(state: &mut OpState, #[string] msg: String) {
    let state = state.borrow_mut::<DomState>();
    echo("log", &msg);
    state.console_output.push(ConsoleMessage {
        level: ConsoleLevel::Log,
        args: vec![msg],
    });
}

#[op2(fast)]
pub fn op_console_warn(state: &mut OpState, #[string] msg: String) {
    let state = state.borrow_mut::<DomState>();
    echo("warn", &msg);
    state.console_output.push(ConsoleMessage {
        level: ConsoleLevel::Warn,
        args: vec![msg],
    });
}

#[op2(fast)]
pub fn op_console_error(state: &mut OpState, #[string] msg: String) {
    let state = state.borrow_mut::<DomState>();
    echo("error", &msg);
    state.console_output.push(ConsoleMessage {
        level: ConsoleLevel::Error,
        args: vec![msg],
    });
}

/// Engine-internal trace lines from the bootstrap layers (script loading,
/// XHR), printed to stderr when BROWSER_OXIDE_ENGINE_DEBUG is set. They go
/// here rather than through the page's `console`, which a page can
/// replace and watch.
#[op2(fast)]
pub fn op_engine_debug(#[string] msg: String) {
    static ON: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
    if *ON.get_or_init(|| std::env::var_os("BROWSER_OXIDE_ENGINE_DEBUG").is_some()) {
        eprintln!("[engine] {msg}");
    }
}

deno_core::extension!(
    console_extension,
    ops = [op_console_log, op_console_warn, op_console_error, op_engine_debug],
);
