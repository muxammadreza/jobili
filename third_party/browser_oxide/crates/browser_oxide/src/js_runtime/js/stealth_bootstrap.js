((globalThis) => {
    const ops = Deno.core.ops;
    const print = (msg) => {
        try { Deno.core.print(msg + "\n"); } catch {}
    };

    // --- Native-name registry ---
    // The engine defines `__boSetNativeName` for the length of bootstrap: a
    // V8 API function that records a masked function's native name under a
    // private key. The engine's native Function.prototype.toString
    // (native_fns.rs) reads that key, so a masked function stringifies as
    // `function NAME() { [native code] }` without any own property a script
    // could find (Chrome natives own only `length` and `name`).
    const _setNativeName = globalThis.__boSetNativeName || ((fn) => fn);

    // The engine's state bag. Created here, first, so every bootstrap can
    // capture it; window_bootstrap.js fills it in. It is an engine global,
    // hidden from page realms (cleanup_bootstrap.js `__boEngineGlobals`).
    Object.defineProperty(globalThis, '_browser_oxide', {
        value: {}, configurable: true, enumerable: false, writable: true,
    });

    // --- Native code masking ---
    const _maskFunction = (fn, name) => {
        if (!fn) return fn;
        try {
            // Native fns have an own configurable `name` (Chrome-correct).
            Object.defineProperty(fn, 'name', { value: name, configurable: true });
            _setNativeName(fn, name);
        } catch (e) {}
        // Return fn so callers can use `{ get: _maskFunction(getter, name) }`
        // without the getter silently becoming undefined (property returns undefined).
        return fn;
    };

    // Chrome's native methods and accessors are not constructors and own no
    // `prototype`. A `function` expression is a constructor and owns a
    // non-configurable `prototype`, so it can only be replaced: by a
    // method-shorthand forwarder, which has neither. Only ordinary functions
    // still carrying their untouched default prototype qualify; capitalised
    // names are interface constructors and keep theirs. One forwarder per
    // function, so a method reachable from two places stays one identity.
    const _apply = Reflect.apply;
    const _forwarders = new WeakMap();
    const _asNonConstructor = (fn, name) => {
        const cached = _forwarders.get(fn);
        if (cached) return cached;
        if (typeof name !== 'string' || /^[A-Z]/.test(name)) return fn;
        const d = Object.getOwnPropertyDescriptor(fn, 'prototype');
        if (!d || !d.writable) return fn;
        const p = d.value;
        if (!p || typeof p !== 'object' || Object.getPrototypeOf(p) !== Object.prototype) return fn;
        const keys = Reflect.ownKeys(p);
        if (keys.length !== 1 || keys[0] !== 'constructor' || p.constructor !== fn) return fn;
        const fwd = ({ m(...args) { return _apply(fn, this, args); } }).m;
        Object.defineProperty(fwd, 'length', { value: fn.length, configurable: true });
        _forwarders.set(fn, fwd);
        return fwd;
    };

    const _maskAsNative = (obj, ...names) => {
        for (const name of names) {
            try {
                // Find where the property actually lives (own or prototype)
                let target = obj;
                let desc = Object.getOwnPropertyDescriptor(target, name);
                while (!desc && target && target !== Object.prototype) {
                    target = Object.getPrototypeOf(target);
                    if (target) desc = Object.getOwnPropertyDescriptor(target, name);
                }

                if (desc) {
                    let swapped = false;
                    const _mask = (fn, label) => {
                        _maskFunction(fn, label);
                        if (!desc.configurable) return fn;
                        const fwd = _asNonConstructor(fn, label);
                        if (fwd !== fn) {
                            _maskFunction(fwd, label);
                            swapped = true;
                        }
                        return fwd;
                    };
                    if (desc.get) desc.get = _mask(desc.get, `get ${name}`);
                    if (desc.set) desc.set = _mask(desc.set, `set ${name}`);
                    if (typeof desc.value === 'function') desc.value = _mask(desc.value, name);
                    if (swapped) Object.defineProperty(target, name, desc);
                } else {
                    // Fallback for direct prototype access
                    const val = obj[name];
                    if (typeof val === 'function') _maskFunction(val, name);
                }
            } catch (e) {}
        }
    };

    // Expose helpers globally for other bootstraps
    Object.defineProperty(globalThis, '_setNativeName', { value: _setNativeName, enumerable: false, configurable: true });
    Object.defineProperty(globalThis, '_maskFunction', { value: _maskFunction, enumerable: false, configurable: true });
    Object.defineProperty(globalThis, '_maskAsNative', { value: _maskAsNative, enumerable: false, configurable: true });

    // Expose seeded random under a Symbol-keyed
    // slot that survives cleanup_bootstrap's string-keyed `internals`
    // purge. humanize.js (injected per-navigation, AFTER cleanup) reads
    // this via `globalThis[Symbol.for('__browser_oxide_behavior_rand__')]`
    // and uses it instead of Math.random(), so synthetic mouse/scroll/
    // key event streams are deterministic per page lifetime (two-level
    // seed pattern). Falls back to undefined if the op is unavailable —
    // humanize.js degrades to Math.random().
    try {
        const _randOp = Deno && Deno.core && Deno.core.ops
            && Deno.core.ops.op_behavior_random;
        if (typeof _randOp === 'function') {
            const _sym = Symbol.for('__browser_oxide_behavior_rand__');
            Object.defineProperty(globalThis, _sym, {
                value: function () {
                    try { return _randOp(); } catch (_e) { return Math.random(); }
                },
                writable: false, configurable: true, enumerable: false,
            });
        }
    } catch (_e) {}

    // Expose CMU+Buffalo keystroke-schedule
    // generator under a Symbol-keyed slot. humanize.js calls it on
    // input focus to synthesize plausible per-char timings (LogNormal
    // dwell + bigram-modulated flight). The Rust generator existed at
    // crates/stealth/src/behavior.rs but had no JS consumer; this is
    // the wiring.
    try {
        const _ksOp = Deno && Deno.core && Deno.core.ops
            && Deno.core.ops.op_human_keystroke_schedule;
        if (typeof _ksOp === 'function') {
            const _sym = Symbol.for('__browser_oxide_keystroke_schedule__');
            Object.defineProperty(globalThis, _sym, {
                value: function (text, wpm) {
                    try { return _ksOp(text || '', (wpm | 0) || 0); }
                    catch (_e) { return []; }
                },
                writable: false, configurable: true, enumerable: false,
            });
        }
    } catch (_e) {}

    // `eval.toString().length === 33` for Chromium is a known invariant.
    // V8 natively produces "function eval() { [native code] }" (33 chars), so this
    // is usually a no-op. We tag `eval` defensively so any V8 build drift is
    // self-corrected to Chrome's canonical shape.
    try { _maskFunction(eval, 'eval'); } catch (_) {}

    // Native-mask every console method. console_bootstrap.js is
    // concatenated BEFORE this file in the V8 snapshot (snapshot.rs),
    // so it could not call _maskAsNative itself (undefined then) —
    // `globalThis.console` already exists here, and _maskAsNative is
    // now defined, so this is the correct place. Some scripts dump
    // `console.<method>.toString()` for all ~19 methods; without masking,
    // ours would leak `log(...args) { core.ops.op_console_log(...) }`,
    // which differs from real Chrome. Real Chrome returns
    // `function log() { [native code] }` for every console method.
    try {
        if (globalThis.console) {
            _maskAsNative(
                globalThis.console,
                'log', 'warn', 'error', 'info', 'debug', 'dir', 'dirxml',
                'trace', 'group', 'groupCollapsed', 'groupEnd', 'clear',
                'count', 'countReset', 'assert', 'table', 'time',
                'timeLog', 'timeEnd',
            );
        }
    } catch (_) {}

})(globalThis);
