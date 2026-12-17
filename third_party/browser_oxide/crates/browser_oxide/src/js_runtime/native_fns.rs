//! Genuine-native host functions built from raw `v8::FunctionTemplate`
//! (the same primitive deno_core uses for every `#[op2]`, see
//! deno_core's `runtime/bindings.rs`).
//!
//! WHY: V8 builds the `class X extends <fn> {}` TypeError message,
//! `Object::NoSideEffectsToString`, error stacks and `eval`-stringify
//! from a function's internal `[[SourceText]]` via `JSFunction::ToString`,
//! which emits `function NAME() { [native code] }` ONLY when
//! `!SharedFunctionInfo::IsUserJavaScript()` — true exactly for API
//! functions (FunctionTemplate, `script()==undefined`). A JS-level
//! `Function.prototype.toString` patch (stealth_bootstrap.js) CANNOT
//! intercept these internal stringifiers, so our JS shims would leak
//! their source (e.g. `class K extends Function.prototype.toString{}`
//! leaks `_patchedFnToStr` source) — differs from real Chrome, where
//! these are native functions.
//!
//! This installs `Function.prototype.toString` as a genuine API
//! function. Behaviour preserved: masked host fns (carrying a native name
//! under a V8 private key, set through `install_native_name_setter`)
//! stringify as `function <tag>() { [native code] }`; everything else
//! delegates to the GENUINE original `Function.prototype.toString`
//! (captured BEFORE any bootstrap ran) so real JS user functions still
//! return their source and real natives return `[native code]` — exactly
//! as V8 would. Because the installed function is itself an API
//! function it is non-constructable, `.prototype`-less, and source-less:
//! the class-extends / NoSideEffectsToString leak is structurally gone.

use deno_core::v8;
use std::collections::HashMap;

const NATIVE_NAME_KEY: &str = "browser_oxide#nativeName";
/// Global name of the temporary native-name setter (see
/// `install_native_name_setter`).
pub const NATIVE_NAME_SETTER: &str = "__boSetNativeName";

/// Per-runtime storage for child iframe realms (genuine v8::Context instances).
///
/// Each entry keeps the child `v8::Context` alive (without a Global it would
/// be GC'd) and caches the child global object to avoid re-creating on
/// successive `contentWindow` reads from JS. Keyed by a monotonically-
/// increasing realm ID assigned by `_nextRealmId` in dom_bootstrap.js.
///
/// `orig_fp_tostring` is the builtin `Function.prototype.toString` captured
/// pre-bootstrap; it is installed into every child realm so cross-realm
/// `toString` calls (`cw.Function.prototype.toString.call(parent.fetch)`)
/// produce `[native code]` — same as the main window.
pub struct IframeRealmStore {
    pub contexts: HashMap<u32, v8::Global<v8::Context>>,
    pub globals: HashMap<u32, v8::Global<v8::Object>>,
    pub orig_fp_tostring: Option<v8::Global<v8::Function>>,
}

impl Default for IframeRealmStore {
    fn default() -> Self {
        Self::new()
    }
}

impl IframeRealmStore {
    pub fn new() -> Self {
        Self {
            contexts: HashMap::new(),
            globals: HashMap::new(),
            orig_fp_tostring: None,
        }
    }
}

/// Create a GENUINE child realm — a second `v8::Context` in the same
/// isolate, exactly what Chrome does per iframe (the primitive
/// deno_core itself uses, `jsruntime.rs:2048`). The child
/// gets its OWN full set of native builtins for free
/// (`Object`/`Function`/`Array`/`Reflect`/`Symbol`/`Map`/`TypeError`/…),
/// each genuinely `[native code]` and realm-distinct from the parent —
/// i.e. NOT a `Proxy` and NOT parent-aliased, matching real Chrome's
/// per-iframe realm semantics.
///
/// This is the PRIMITIVE only (additive, not yet wired into
/// `_getIframeWindow`) — proves the core mechanism works in our
/// single-isolate deno_core engine before the larger wiring pass.
/// Returns the child context's global object as a Global so callers
/// can hold it as `iframe.contentWindow` and keep the context alive.
pub fn create_child_realm(
    scope: &mut v8::PinScope,
) -> Option<(v8::Global<v8::Context>, v8::Global<v8::Object>)> {
    // A fresh context. Default options: the child gets the full native
    // intrinsic set + its own global. (Real Chrome exposes native
    // builtins/prototype-chains/ctor-names per realm — all native here;
    // DOM host shims are a later delegation step.)
    let ctx = v8::Context::new(scope, v8::ContextOptions::default());
    let global = {
        let cscope = &mut v8::ContextScope::new(scope, ctx);
        let g = ctx.global(cscope);
        v8::Global::new(cscope, g)
    };
    Some((v8::Global::new(scope, ctx), global))
}

/// Capture the genuine builtin `Function.prototype.toString` BEFORE any
/// bootstrap replaces it. Returned Global is passed as the API
/// function's `data` so untagged functions delegate to real V8
/// semantics. Call right after `JsRuntime::new`, before bootstrap.
pub fn capture_original_fp_tostring(scope: &mut v8::PinScope) -> Option<v8::Global<v8::Function>> {
    let ctx = scope.get_current_context();
    let global = ctx.global(scope);
    let fkey = v8::String::new(scope, "Function")?;
    let fctor = global.get(scope, fkey.into())?;
    let fctor = v8::Local::<v8::Object>::try_from(fctor).ok()?;
    let pkey = v8::String::new(scope, "prototype")?;
    let fproto = fctor.get(scope, pkey.into())?;
    let fproto = v8::Local::<v8::Object>::try_from(fproto).ok()?;
    let tskey = v8::String::new(scope, "toString")?;
    let ts = fproto.get(scope, tskey.into())?;
    let ts = v8::Local::<v8::Function>::try_from(ts).ok()?;
    Some(v8::Global::new(scope, ts))
}

/// The genuine-native `Function.prototype.toString` callback.
///
/// `args.data()` is the captured genuine `Function.prototype.toString`.
/// Masked host functions carry their native name under a V8 private key
/// (see `native_name_key`), which no script can enumerate or read: Chrome's
/// natives have no extra own keys, so a JS-visible tag (an own symbol)
/// showed up in `Reflect.ownKeys(fn)` on every masked function.
fn fp_to_string_cb<'s>(
    scope: &mut v8::PinScope<'s, '_>,
    args: v8::FunctionCallbackArguments<'s>,
    mut rv: v8::ReturnValue,
) {
    let this: v8::Local<v8::Value> = args.this().into();
    let orig_fn = v8::Local::<v8::Function>::try_from(args.data()).ok();

    // Masked host fn? Checked before the is_function() guard, so a tagged
    // Proxy also stringifies.
    if let Ok(this_obj) = v8::Local::<v8::Object>::try_from(this) {
        let key = native_name_key(scope);
        if let Some(tagv) = this_obj.get_private(scope, key) {
            if tagv.is_string() {
                let tag = tagv.to_rust_string_lossy(scope);
                let s = format!("function {tag}() {{ [native code] }}");
                if let Some(out) = v8::String::new(scope, &s) {
                    rv.set(out.into());
                    return;
                }
            }
        }
    }

    // Some scripts wrap DOM functions in Proxies and call
    // Function.prototype.toString on them. V8's original FP.toString throws
    // "requires that 'this' be a Function" for Proxy objects even when the
    // Proxy wraps a function (V8 checks the JSReceiver type directly, not
    // [[Call]]). Real Chrome returns a native string here; pre-detect
    // callable Proxies and do the same.
    if this.is_proxy() {
        if let Ok(proxy) = v8::Local::<v8::Proxy>::try_from(this) {
            let target = proxy.get_target(scope);
            if target.is_function() {
                let name = v8::Local::<v8::Object>::try_from(target)
                    .ok()
                    .and_then(|to| {
                        v8::String::new(scope, "name")
                            .and_then(|k| to.get(scope, k.into()))
                            .map(|nv| nv.to_rust_string_lossy(scope))
                    })
                    .unwrap_or_default();
                let s = format!("function {name}() {{ [native code] }}");
                if let Some(out) = v8::String::new(scope, &s) {
                    rv.set(out.into());
                }
                return;
            }
        }
    }

    // Delegate to the GENUINE original Function.prototype.toString
    // (captured pre-bootstrap, stored at index 0 of the data Array).
    if let Some(orig) = orig_fn {
        if let Some(res) = orig.call(scope, this, &[]) {
            rv.set(res);
        }
        // If orig.call returns None the exception is already set on the
        // scope (e.g. non-callable `this` → TypeError). Just return.
        return;
    }
    // Last-resort fallback (should be unreachable): anonymous native.
    if let Some(out) = v8::String::new(scope, "function () { [native code] }") {
        rv.set(out.into());
    }
}

/// The isolate-wide private key masked host functions keep their native
/// name under. `Private::for_api` is per isolate, so every realm in it
/// (the page, its lightweight child realms) shares the same key.
fn native_name_key<'s>(scope: &v8::PinScope<'s, '_>) -> v8::Local<'s, v8::Private> {
    private_key(scope, NATIVE_NAME_KEY)
}

/// `setNativeName(fn, name)`: records `name` as `fn`'s native name under the
/// private key and returns `fn`. Installed as a temporary global for the
/// bootstrap scripts, which capture it and delete the global.
fn set_native_name_cb<'s>(
    scope: &mut v8::PinScope<'s, '_>,
    args: v8::FunctionCallbackArguments<'s>,
    mut rv: v8::ReturnValue,
) {
    let target = args.get(0);
    if let Ok(obj) = v8::Local::<v8::Object>::try_from(target) {
        let name = args.get(1);
        if name.is_string() {
            let key = native_name_key(scope);
            obj.set_private(scope, key, name);
        }
    }
    rv.set(target);
}

/// Define the native-name setter on the current context's global as
/// `NATIVE_NAME_SETTER` (non-enumerable). Bootstrap code captures it and
/// deletes the global; `op_eval_in_child_realm` installs it around engine
/// snippets in a child realm the same way.
pub fn install_native_name_setter(scope: &mut v8::PinScope) -> bool {
    let Some(func) = v8::Function::builder(set_native_name_cb)
        .length(2)
        .constructor_behavior(v8::ConstructorBehavior::Throw)
        .build(scope)
    else {
        return false;
    };
    let global = scope.get_current_context().global(scope);
    let Some(k) = v8::String::new(scope, NATIVE_NAME_SETTER) else {
        return false;
    };
    global
        .define_own_property(scope, k.into(), func.into(), v8::PropertyAttribute::DONT_ENUM)
        .unwrap_or(false)
}

/// Remove the setter installed by `install_native_name_setter`.
pub fn remove_native_name_setter(scope: &mut v8::PinScope) {
    let global = scope.get_current_context().global(scope);
    if let Some(k) = v8::String::new(scope, NATIVE_NAME_SETTER) {
        global.delete(scope, k.into());
    }
}

/// Install the genuine-native `Function.prototype.toString`, replacing
/// the JS-level patch. `original` must be the builtin captured pre-
/// bootstrap (see `capture_original_fp_tostring`).
/// Run AFTER bootstrap + cleanup, before site/init scripts.
pub fn install_native_fp_tostring(
    scope: &mut v8::PinScope,
    original: &v8::Global<v8::Function>,
) -> bool {
    let orig_local = v8::Local::new(scope, original);
    let data_val: v8::Local<v8::Value> = orig_local.into();

    let tmpl = v8::FunctionTemplate::builder(fp_to_string_cb)
        .length(0)
        .constructor_behavior(v8::ConstructorBehavior::Throw)
        .side_effect_type(v8::SideEffectType::HasNoSideEffect)
        .data(data_val)
        .build(scope);
    if let Some(name) = v8::String::new(scope, "toString") {
        tmpl.set_class_name(name);
    }
    let func = match tmpl.get_function(scope) {
        Some(f) => f,
        None => return false,
    };
    if let Some(name) = v8::String::new(scope, "toString") {
        func.set_name(name);
    }

    // Install on Function.prototype with Chrome's attribute shape:
    // { value, writable:true, enumerable:false, configurable:true }.
    let ctx = scope.get_current_context();
    let global = ctx.global(scope);
    let Some(fkey) = v8::String::new(scope, "Function") else {
        return false;
    };
    let Some(fctor) = global.get(scope, fkey.into()) else {
        return false;
    };
    let Ok(fctor) = v8::Local::<v8::Object>::try_from(fctor) else {
        return false;
    };
    let Some(pkey) = v8::String::new(scope, "prototype") else {
        return false;
    };
    let Some(fproto) = fctor.get(scope, pkey.into()) else {
        return false;
    };
    let Ok(fproto) = v8::Local::<v8::Object>::try_from(fproto) else {
        return false;
    };
    let Some(tskey) = v8::String::new(scope, "toString") else {
        return false;
    };
    // define_own_property with DONT_ENUM (writable+configurable default).
    fproto.define_own_property(
        scope,
        tskey.into(),
        func.into(),
        v8::PropertyAttribute::DONT_ENUM,
    );
    true
}

/// The engine-globals hooks cleanup_bootstrap.js defines as
/// `__boEngineGlobals`: `hide` moves the engine's own globals off the
/// global object, `expose` puts them back for the length of an engine
/// snippet. Kept in OpState, out of every script's reach.
pub struct EngineGlobals {
    pub hide: v8::Global<v8::Function>,
    pub expose: v8::Global<v8::Function>,
}

/// Take `__boEngineGlobals` off the current context's global.
pub fn take_engine_globals(scope: &mut v8::PinScope) -> Option<EngineGlobals> {
    let global = scope.get_current_context().global(scope);
    let key = v8::String::new(scope, "__boEngineGlobals")?;
    let hooks = global.get(scope, key.into())?;
    let hooks = v8::Local::<v8::Object>::try_from(hooks).ok()?;
    global.delete(scope, key.into());
    let mut get = |name: &str| {
        let k = v8::String::new(scope, name)?;
        let f = hooks.get(scope, k.into())?;
        let f = v8::Local::<v8::Function>::try_from(f).ok()?;
        Some(v8::Global::new(scope, f))
    };
    Some(EngineGlobals {
        hide: get("hide")?,
        expose: get("expose")?,
    })
}

/// Private keys on a realm's global: the realm's own `Error` constructor
/// and the engine's stack formatter (see `install_stack_formatter`).
const ERROR_CTOR_KEY: &str = "browser_oxide#errorCtor";
const STACK_FORMATTER_KEY: &str = "browser_oxide#stackFormatter";

fn private_key<'s>(scope: &v8::PinScope<'s, '_>, name: &str) -> v8::Local<'s, v8::Private> {
    let name = v8::String::new(scope, name);
    v8::Private::for_api(scope, name)
}

/// Move the engine's stack formatter out of `Error.prepareStackTrace`.
///
/// window_bootstrap.js assigns the formatter to `Error.prepareStackTrace`,
/// where every page could read it (Chrome: `typeof Error.prepareStackTrace
/// === "undefined"`, and no such own key on `Error`). This keeps the
/// function under a private key on the global, deletes the public property,
/// and installs `prepare_stack_trace_cb`, which runs a page-assigned
/// `Error.prepareStackTrace` exactly as V8 does and the engine formatter
/// otherwise. Run after bootstrap + cleanup.
pub fn install_stack_formatter(scope: &mut v8::PinScope) {
    let global = scope.get_current_context().global(scope);
    let Some(error) = v8::String::new(scope, "Error")
        .and_then(|k| global.get(scope, k.into()))
        .and_then(|v| v8::Local::<v8::Object>::try_from(v).ok())
    else {
        return;
    };
    let key = private_key(scope, ERROR_CTOR_KEY);
    global.set_private(scope, key, error.into());
    let Some(pst) = v8::String::new(scope, "prepareStackTrace") else {
        return;
    };
    if let Some(f) = error.get(scope, pst.into()).filter(|v| v.is_function()) {
        let key = private_key(scope, STACK_FORMATTER_KEY);
        global.set_private(scope, key, f);
        error.delete(scope, pst.into());
    }
}

/// Isolate `PrepareStackTraceCallback` (replaces deno_core's).
///
/// A page-assigned `Error.prepareStackTrace` on the realm's own `Error`
/// wins, called as V8 calls it (receiver `Error`, args `(error, callsites)`).
/// Otherwise the engine formatter stored by `install_stack_formatter`
/// formats the stack; realms without one fall back to deno_core.
pub fn prepare_stack_trace_cb<'s, 'i>(
    scope: &mut v8::PinScope<'s, 'i>,
    error: v8::Local<'s, v8::Value>,
    callsites: v8::Local<'s, v8::Array>,
) -> v8::Local<'s, v8::Value> {
    let global = scope.get_current_context().global(scope);
    let key = private_key(scope, ERROR_CTOR_KEY);
    let error_ctor = global
        .get_private(scope, key)
        .and_then(|v| v8::Local::<v8::Object>::try_from(v).ok());
    let Some(error_ctor) = error_ctor else {
        return deno_core::error::prepare_stack_trace_callback(scope, error, callsites);
    };
    let user = v8::String::new(scope, "prepareStackTrace")
        .and_then(|k| error_ctor.get(scope, k.into()))
        .and_then(|v| v8::Local::<v8::Function>::try_from(v).ok());
    let args = [error, callsites.into()];
    if let Some(user) = user {
        return user
            .call(scope, error_ctor.into(), &args)
            .unwrap_or_else(|| v8::undefined(scope).into());
    }
    let key = private_key(scope, STACK_FORMATTER_KEY);
    if let Some(fmt) = global
        .get_private(scope, key)
        .and_then(|v| v8::Local::<v8::Function>::try_from(v).ok())
    {
        if let Some(out) = fmt.call(scope, error_ctor.into(), &args) {
            return out;
        }
    }
    deno_core::error::prepare_stack_trace_callback(scope, error, callsites)
}

#[cfg(test)]
mod tests {
    use super::*;
    use deno_core::{JsRuntime, RuntimeOptions};

    /// Verifies that `proxy.get_prototype()` returns the inner global (not
    /// Window.prototype), and that `create_data_property` on the inner global
    /// creates properties visible from INSIDE the child realm via script eval.
    /// Also tests that calling `set_prototype()` on the proxy (as done by
    /// `op_create_child_realm`) doesn't change what `get_prototype()` returns.
    #[test]
    fn verify_inner_global_property_visibility() {
        let mut rt = JsRuntime::new(RuntimeOptions::default());
        let main_ctx = rt.main_context();
        v8::scope_with_context!(let scope, rt.v8_isolate(), &main_ctx);

        let child_ctx = v8::Context::new(scope, v8::ContextOptions::default());
        {
            let cs = &mut v8::ContextScope::new(scope, child_ctx);

            // Simulate what op_create_child_realm does: set a Window prototype
            let window_proto_src = v8::String::new(cs, "(function Window(){}).prototype").unwrap();
            let window_proto_script = v8::Script::compile(cs, window_proto_src, None).unwrap();
            let window_proto_val = window_proto_script.run(cs).unwrap();

            let proxy = child_ctx.global(cs);
            proxy.set_prototype(cs, window_proto_val); // mimic op_create_child_realm

            // Now get inner global via get_prototype (must still be inner global, not window_proto)
            let proto_after = proxy
                .get_prototype(cs)
                .expect("proxy must have a prototype");
            let inner = v8::Local::<v8::Object>::try_from(proto_after)
                .expect("prototype after set_prototype must still be an Object (inner global)");

            // The inner global must NOT be the window_proto we set
            // (set_prototype sets inner_global's [[Prototype]], not the proxy's)
            let inner_hash = inner.get_identity_hash();
            let proxy_hash = proxy.get_identity_hash();
            assert_ne!(
                inner_hash, proxy_hash,
                "inner global must differ from proxy"
            );

            let key = v8::String::new(cs, "__testProp__").unwrap();
            let val = v8::Integer::new(cs, 42);
            inner.create_data_property(cs, key.into(), val.into());

            // Property must be readable from inside the realm via eval
            let src = v8::String::new(cs, "typeof __testProp__ + ':' + __testProp__").unwrap();
            let script = v8::Script::compile(cs, src, None).unwrap();
            let res = script.run(cs).unwrap().to_rust_string_lossy(cs);
            assert_eq!(res, "number:42",
                "inner-global property must be visible inside realm after set_prototype; got: {res}");
        }
    }

    /// Proves the child-realm PRIMITIVE: a raw `v8::Context::new` child
    /// in the same isolate has its OWN genuine native intrinsics
    /// (`[native code]`, correct ctor names) and a global object
    /// distinct from the parent — i.e. exactly what real Chrome exposes
    /// for `iframe.contentWindow` (real realm, NOT a Proxy, NOT
    /// parent-aliased). Foundation for the _getIframeWindow wiring.
    #[test]
    fn child_realm_has_genuine_native_intrinsics() {
        let mut rt = JsRuntime::new(RuntimeOptions::default());
        let main_ctx = rt.main_context();
        v8::scope_with_context!(let scope, rt.v8_isolate(), &main_ctx);

        // Parent realm Object identity (for distinctness check).
        let parent_obj_hash = {
            let g = scope.get_current_context().global(scope);
            let k = v8::String::new(scope, "Object").unwrap();
            let o = g.get(scope, k.into()).unwrap();
            v8::Local::<v8::Object>::try_from(o)
                .unwrap()
                .get_identity_hash()
        };

        let (ctx_g, _glob_g) = create_child_realm(scope).expect("child realm created");

        let ctx = v8::Local::new(scope, &ctx_g);
        let cs = &mut v8::ContextScope::new(scope, ctx);

        // Run a probe IN the child realm.
        let src = v8::String::new(
            cs,
            "JSON.stringify({\
               objTS: Function.prototype.toString.call(Object),\
               fnName: Function.name,\
               objName: Object.name,\
               arrTS: Array.prototype.slice.toString(),\
               typeofWin: typeof globalThis,\
               isProxyish: (function(){try{return String(globalThis).indexOf('Proxy')>=0}catch(e){return 'err'}})()\
             })",
        )
        .unwrap();
        let script = v8::Script::compile(cs, src, None).unwrap();
        let res = script.run(cs).unwrap();
        let json = res.to_rust_string_lossy(cs);

        // Child intrinsics must be GENUINE natives.
        assert!(
            json.contains("function Object() { [native code] }"),
            "child Object must be a real native, got: {json}"
        );
        assert!(
            json.contains("function slice() { [native code] }"),
            "child Array.prototype.slice must be native, got: {json}"
        );
        assert!(
            json.contains("\"objName\":\"Object\""),
            "child Object.name must be 'Object', got: {json}"
        );

        // Child global Object must be a DISTINCT object from parent's.
        let child_obj_hash = {
            let g = ctx.global(cs);
            let k = v8::String::new(cs, "Object").unwrap();
            let o = g.get(cs, k.into()).unwrap();
            v8::Local::<v8::Object>::try_from(o)
                .unwrap()
                .get_identity_hash()
        };
        assert_ne!(
            parent_obj_hash, child_obj_hash,
            "child realm Object must be realm-distinct from parent \
             (real per-frame realm, not parent-aliased)"
        );
    }
}
