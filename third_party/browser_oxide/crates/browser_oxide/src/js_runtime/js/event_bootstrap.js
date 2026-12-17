((globalThis) => {
    // ---- Trusted-event authenticity (v0.1.0 behavioral E1) ----------------
    // `isTrusted` MUST be both unforgeable and shaped like a real browser's:
    //   * a GETTER on Event.prototype — NOT an own data property. Scripts
    //     that read `getOwnPropertyDescriptor(evt,'isTrusted')` can flag an
    //     own-data `isTrusted` as synthetic (real browsers expose it via
    //     the prototype).
    //   * backed by a MODULE-PRIVATE WeakSet that page JS cannot reach. The
    //     old design keyed trust off `Symbol.for('__bo_trusted__')` — the
    //     GLOBAL symbol registry — so any page could re-derive the symbol and
    //     forge a trusted event (`new Event('x', {[Symbol.for(...)]: true})`).
    // Only our privileged init scripts mint trust, via `_markTrusted`, handed
    // off below through a temp global they capture-and-delete before any page
    // script runs. There is no in-band (options/symbol) path from page JS.
    const _trustedEvents = new WeakSet();
    const _markTrusted = (ev) => {
        try { if (ev && typeof ev === 'object') _trustedEvents.add(ev); } catch (_) {}
        return ev;
    };

    // Event state lives in an internal slot, as in Chrome: the public
    // fields are prototype accessors and an instance owns only the
    // unforgeable `isTrusted` accessor. `_evState` is the engine's way in.
    const _evSlots = new WeakMap();
    const _evState = (ev) => _evSlots.get(ev);
    const _isTrustedGet = { get isTrusted() { return _trustedEvents.has(this); } };
    const _isTrustedGetter = Object.getOwnPropertyDescriptor(_isTrustedGet, 'isTrusted').get;
    if (typeof _maskFunction === 'function') _maskFunction(_isTrustedGetter, 'get isTrusted');
    class Event {
        constructor(type, options = {}) {
            if (arguments.length < 1) {
                throw new TypeError("Failed to construct 'Event': 1 argument required, but only 0 present.");
            }
            const o = options == null ? {} : options;
            _evSlots.set(this, {
                type: String(type),
                bubbles: !!o.bubbles,
                cancelable: !!o.cancelable,
                composed: !!o.composed,
                defaultPrevented: false,
                target: null,
                currentTarget: null,
                eventPhase: 0,
                timeStamp: performance.now(),
                stopped: false,
                stoppedImmediate: false,
                dispatching: false,
            });
            Object.defineProperty(this, 'isTrusted', {
                get: _isTrustedGetter, set: undefined, enumerable: true, configurable: false,
            });
        }
        get type() { return _evSlots.get(this).type; }
        get target() { return _evSlots.get(this).target; }
        get currentTarget() { return _evSlots.get(this).currentTarget; }
        get srcElement() { return _evSlots.get(this).target; }
        get eventPhase() { return _evSlots.get(this).eventPhase; }
        get bubbles() { return _evSlots.get(this).bubbles; }
        get cancelable() { return _evSlots.get(this).cancelable; }
        get composed() { return _evSlots.get(this).composed; }
        get defaultPrevented() { return _evSlots.get(this).defaultPrevented; }
        get timeStamp() { return _evSlots.get(this).timeStamp; }
        get returnValue() { return !_evSlots.get(this).defaultPrevented; }
        set returnValue(v) { if (!v) this.preventDefault(); }
        get cancelBubble() { return _evSlots.get(this).stopped; }
        set cancelBubble(v) { if (v) _evSlots.get(this).stopped = true; }
        preventDefault() {
            const st = _evSlots.get(this);
            if (st.cancelable) st.defaultPrevented = true;
        }
        stopPropagation() { _evSlots.get(this).stopped = true; }
        stopImmediatePropagation() {
            const st = _evSlots.get(this);
            st.stopped = true;
            st.stoppedImmediate = true;
        }
        composedPath() {
            const st = _evSlots.get(this);
            if (!st.dispatching) return [];
            const path = [];
            let node = st.target;
            while (node) { path.push(node); node = node.parentNode; }
            if (path.length && path[path.length - 1] && path[path.length - 1].nodeType === 9) path.push(globalThis);
            return path;
        }
        initEvent(type, bubbles = false, cancelable = false) {
            const st = _evSlots.get(this);
            if (st.dispatching) return;
            st.type = String(type);
            st.bubbles = !!bubbles;
            st.cancelable = !!cancelable;
            st.defaultPrevented = false;
            st.stopped = false;
            st.stoppedImmediate = false;
            st.target = null;
        }
    }
    {
        const _phases = { NONE: 0, CAPTURING_PHASE: 1, AT_TARGET: 2, BUBBLING_PHASE: 3 };
        for (const k of Object.keys(_phases)) {
            const d = { value: _phases[k], writable: false, enumerable: true, configurable: false };
            Object.defineProperty(Event, k, d);
            Object.defineProperty(Event.prototype, k, d);
        }
        for (const k of ['type', 'target', 'currentTarget', 'srcElement', 'eventPhase', 'bubbles',
            'cancelable', 'composed', 'defaultPrevented', 'timeStamp', 'returnValue', 'cancelBubble']) {
            const d = Object.getOwnPropertyDescriptor(Event.prototype, k);
            d.enumerable = true;
            Object.defineProperty(Event.prototype, k, d);
        }
    }

    class CustomEvent extends Event {
        constructor(type, options = {}) {
            super(type, options);
            this.detail = options.detail !== undefined ? options.detail : null;
        }
        initCustomEvent(type, bubbles, cancelable, detail) {
            this.initEvent(type, bubbles, cancelable);
            this.detail = detail;
        }
    }

    // --- UI Event hierarchy ---
    class UIEvent extends Event {
        constructor(type, options = {}) {
            super(type, options);
            this.view = options.view || globalThis;
            this.detail = options.detail || 0;
        }
    }

    class MouseEvent extends UIEvent {
        constructor(type, options = {}) {
            super(type, { bubbles: true, cancelable: true, ...options });
            this.screenX = options.screenX || 0;
            this.screenY = options.screenY || 0;
            this.clientX = options.clientX || 0;
            this.clientY = options.clientY || 0;
            this.pageX = options.pageX || this.clientX;
            this.pageY = options.pageY || this.clientY;
            this.offsetX = options.offsetX || 0;
            this.offsetY = options.offsetY || 0;
            this.button = options.button || 0;
            this.buttons = options.buttons || 0;
            this.ctrlKey = !!options.ctrlKey;
            this.shiftKey = !!options.shiftKey;
            this.altKey = !!options.altKey;
            this.metaKey = !!options.metaKey;
            this.relatedTarget = options.relatedTarget || null;
            this.movementX = options.movementX || 0;
            this.movementY = options.movementY || 0;
        }
        getModifierState(key) { return false; }
    }

    class KeyboardEvent extends UIEvent {
        constructor(type, options = {}) {
            super(type, { bubbles: true, cancelable: true, ...options });
            this.key = options.key || "";
            this.code = options.code || "";
            this.keyCode = options.keyCode || 0;
            this.charCode = options.charCode || 0;
            this.which = options.which || options.keyCode || 0;
            this.ctrlKey = !!options.ctrlKey;
            this.shiftKey = !!options.shiftKey;
            this.altKey = !!options.altKey;
            this.metaKey = !!options.metaKey;
            this.repeat = !!options.repeat;
            this.isComposing = !!options.isComposing;
            this.location = options.location || 0;
        }
        getModifierState(key) { return false; }
    }

    class InputEvent extends UIEvent {
        constructor(type, options = {}) {
            super(type, { bubbles: true, cancelable: false, ...options });
            this.data = options.data || null;
            this.inputType = options.inputType || "";
            this.isComposing = !!options.isComposing;
        }
    }

    class FocusEvent extends UIEvent {
        constructor(type, options = {}) {
            super(type, options);
            this.relatedTarget = options.relatedTarget || null;
        }
    }

    class PointerEvent extends MouseEvent {
        constructor(type, options = {}) {
            super(type, options);
            this.pointerId = options.pointerId || 0;
            this.width = options.width || 1;
            this.height = options.height || 1;
            this.pressure = options.pressure || 0;
            this.tangentialPressure = options.tangentialPressure || 0;
            this.tiltX = options.tiltX || 0;
            this.tiltY = options.tiltY || 0;
            this.twist = options.twist || 0;
            this.pointerType = options.pointerType || "mouse";
            this.isPrimary = options.isPrimary !== undefined ? options.isPrimary : true;
        }
    }

    class WheelEvent extends MouseEvent {
        constructor(type, options = {}) {
            super(type, options);
            this.deltaX = options.deltaX || 0;
            this.deltaY = options.deltaY || 0;
            this.deltaZ = options.deltaZ || 0;
            this.deltaMode = options.deltaMode || 0;
        }
        static DOM_DELTA_PIXEL = 0;
        static DOM_DELTA_LINE = 1;
        static DOM_DELTA_PAGE = 2;
    }

    class TouchEvent extends UIEvent {
        constructor(type, options = {}) {
            super(type, { bubbles: true, cancelable: true, ...options });
            this.touches = options.touches || [];
            this.targetTouches = options.targetTouches || [];
            this.changedTouches = options.changedTouches || [];
            this.ctrlKey = !!options.ctrlKey;
            this.shiftKey = !!options.shiftKey;
            this.altKey = !!options.altKey;
            this.metaKey = !!options.metaKey;
        }
    }

    class MessageEvent extends Event {
        constructor(type, options = {}) {
            super(type, options);
            this.data = options.data !== undefined ? options.data : null;
            this.origin = options.origin || "";
            this.lastEventId = options.lastEventId || "";
            this.source = options.source || null;
            this.ports = options.ports || [];
        }
    }

    class ErrorEvent extends Event {
        constructor(type, options = {}) {
            super(type, options);
            this.message = options.message || "";
            this.filename = options.filename || "";
            this.lineno = options.lineno || 0;
            this.colno = options.colno || 0;
            this.error = options.error || null;
        }
    }

    // HTML "report the exception": an exception from a listener (or another
    // callback the engine invokes) never reaches whoever triggered the
    // callback. It fires a cancelable `error` ErrorEvent at the global and
    // is recorded engine-side — not through the page's own `console`, which
    // a page can replace and watch.
    const _consoleError = Deno.core.ops.op_console_error;
    let _inReport = false;
    const _reportException = (e) => {
        let msg = "";
        try { msg = "Uncaught " + String(e); } catch (_) { msg = "Uncaught exception"; }
        try { _consoleError((e && e.stack) ? "Uncaught " + e.stack : msg); } catch (_) {}
        if (_inReport) return;
        _inReport = true;
        try {
            globalThis.dispatchEvent(new ErrorEvent("error", { message: msg, error: e, cancelable: true }));
        } catch (_) {
        } finally {
            _inReport = false;
        }
    };
    if (globalThis._browser_oxide) globalThis._browser_oxide.reportException = _reportException;

    class ProgressEvent extends Event {
        constructor(type, options = {}) {
            super(type, options);
            this.lengthComputable = !!options.lengthComputable;
            this.loaded = options.loaded || 0;
            this.total = options.total || 0;
        }
    }

    class AnimationEvent extends Event {
        constructor(type, options = {}) {
            super(type, { bubbles: true, ...options });
            this.animationName = options.animationName || "";
            this.elapsedTime = options.elapsedTime || 0;
            this.pseudoElement = options.pseudoElement || "";
        }
    }

    class TransitionEvent extends Event {
        constructor(type, options = {}) {
            super(type, { bubbles: true, ...options });
            this.propertyName = options.propertyName || "";
            this.elapsedTime = options.elapsedTime || 0;
            this.pseudoElement = options.pseudoElement || "";
        }
    }

    class ClipboardEvent extends Event {
        constructor(type, options = {}) {
            super(type, { bubbles: true, cancelable: true, ...options });
            this.clipboardData = options.clipboardData || null;
        }
    }

    class PopStateEvent extends Event {
        constructor(type, options = {}) {
            super(type, options);
            this.state = options.state !== undefined ? options.state : null;
        }
    }

    class HashChangeEvent extends Event {
        constructor(type, options = {}) {
            super(type, options);
            this.oldURL = options.oldURL || "";
            this.newURL = options.newURL || "";
        }
    }

    class StorageEvent extends Event {
        constructor(type, options = {}) {
            super(type, options);
            this.key = options.key || null;
            this.oldValue = options.oldValue || null;
            this.newValue = options.newValue || null;
            this.url = options.url || "";
            this.storageArea = options.storageArea || null;
        }
    }

    class PageTransitionEvent extends Event {
        constructor(type, options = {}) {
            super(type, options);
            this.persisted = !!options.persisted;
        }
    }

    class BeforeUnloadEvent extends Event {
        constructor(type, options = {}) {
            super(type, { cancelable: true, ...options });
            this.returnValue = "";
        }
    }

    class DragEvent extends MouseEvent {
        constructor(type, options = {}) {
            super(type, options);
            this.dataTransfer = options.dataTransfer || null;
        }
    }

    // --- EventTarget core logic ---
    const _nodeListeners = new Map(); // nodeId → Map<eventType, [{callback, capture, once}]>
    let _objListeners = new WeakMap(); // object → Map<eventType, [{callback, capture, once}]>

    // Warm-reuse listener reaper — the events-side analogue of
    // `timer_bootstrap.js`'s `__cancelAllTimers()`. A pooled `Page`
    // (`PagePool` / `Page::navigate_warm`) keeps ONE `JsRuntime` alive across
    // navigations, so both registries above outlive the document they were
    // populated for. Two distinct failures follow:
    //
    //   * Leak. `_objListeners` is keyed by target *object*; listeners a page
    //     attaches to `window`/`globalThis` (analytics, scroll handlers, …)
    //     are keyed against the one global that is never collected for the
    //     life of the isolate, so those callbacks — and every closure
    //     variable they capture, which can be the page's whole object graph —
    //     are retained forever. `_nodeListeners` is worse: it is a *strong*
    //     Map that is never pruned at all. Measured at ~10 MB/page of live
    //     (non-GC-able) V8 heap on real product pages, unbounded.
    //   * Cross-page misfire. `_nodeListeners` is keyed by `nodeId`, and node
    //     IDs restart from zero when `replace_dom` swaps the document. The
    //     previous page's handler for node 42 therefore fires on the *new*
    //     page's node 42.
    //
    // Called from `Page::reset_for_reuse` alongside `__cancelAllTimers()`.
    // Non-enumerable so it does not widen `Object.getOwnPropertyNames(window)`.
    Object.defineProperty(globalThis, '__cancelAllListeners', {
        value: function __cancelAllListeners() {
            _nodeListeners.clear();
            // Reassign rather than clear: WeakMap has no `clear()`, and the
            // whole point is to drop the `window`-keyed entry.
            _objListeners = new WeakMap();
        },
        writable: true,
        configurable: true,
        enumerable: false,
    });

    const _getNodeIdOrMinusOne = (globalThis.__browser_oxide && globalThis.__browser_oxide._getNodeId)
        ? globalThis.__browser_oxide._getNodeId
        : (() => -1);

    function _getListenersMap(target) {
        const nodeId = _getNodeIdOrMinusOne(target);
        // Node IDs: >0 for elements/text, 0 for document (sometimes), -999 for window.
        // We use the Map for any node that has a stable ID.
        if (nodeId !== -1) {
            let m = _nodeListeners.get(nodeId);
            if (!m) { m = new Map(); _nodeListeners.set(nodeId, m); }
            return m;
        } else {
            let m = _objListeners.get(target);
            if (!m) { m = new Map(); _objListeners.set(target, m); }
            return m;
        }
    }

    function _getListeners(target, type) {
        const nodeMap = _getListenersMap(target);
        let arr = nodeMap.get(type);
        if (!arr) { arr = []; nodeMap.set(type, arr); }
        return arr;
    }

    const _addEventListener = function addEventListener(type, callback, options) {
        if (typeof callback !== "function" && typeof callback !== "object") return;
        const capture = typeof options === "boolean" ? options : !!(options && options.capture);
        const once = typeof options === "object" && options ? !!options.once : false;
        const passive = typeof options === "object" && options ? !!options.passive : false;
        const listeners = _getListeners(this, type);
        // Prevent duplicate
        if (listeners.some(l => l.callback === callback && l.capture === capture)) return;
        listeners.push({ callback, capture, once, passive });
    };

    const _removeEventListener = function removeEventListener(type, callback, options) {
        const capture = typeof options === "boolean" ? options : !!(options && options.capture);
        const listeners = _getListeners(this, type);
        const idx = listeners.findIndex(l => l.callback === callback && l.capture === capture);
        if (idx !== -1) {
            // A dispatch in progress holds a copy of the list; the flag keeps
            // it from invoking a listener removed meanwhile.
            listeners[idx].removed = true;
            listeners.splice(idx, 1);
        }
    };

    // window.event: the event being dispatched, undefined otherwise.
    let _currentEvent = undefined;
    {
        const _evGet = Object.getOwnPropertyDescriptor({ get event() { return _currentEvent; } }, 'event').get;
        const _evSet = Object.getOwnPropertyDescriptor({ set event(v) {
            Object.defineProperty(globalThis, 'event', { value: v, writable: true, enumerable: true, configurable: true });
        } }, 'event').set;
        if (typeof _maskFunction === 'function') { _maskFunction(_evGet, 'get event'); _maskFunction(_evSet, 'set event'); }
        if (!Object.prototype.hasOwnProperty.call(globalThis, 'event') && typeof globalThis.document !== 'undefined') {
            Object.defineProperty(globalThis, 'event', { get: _evGet, set: _evSet, enumerable: true, configurable: true });
        }
    }

    const _dispatchEvent = function dispatchEvent(event) {
        if (!(event instanceof Event)) {
            throw new TypeError("Failed to execute 'dispatchEvent' on 'EventTarget': parameter 1 is not of type 'Event'.");
        }
        const st = _evState(event);
        if (st.dispatching) {
            throw new DOMException("Failed to execute 'dispatchEvent' on 'EventTarget': The event is already being dispatched.", "InvalidStateError");
        }
        st.dispatching = true;
        st.target = this;
        const _prevEvent = _currentEvent;
        _currentEvent = event;
        const nodeId = _getNodeIdOrMinusOne(this);

        // Build propagation path (target → root) if it's a DOM node.
        // Real Chrome's EventTarget.prototype.dispatchEvent handles the
        // tree-walk automatically if 'this' is a Node.
        const path = [];
        if (nodeId !== -1 && this.parentNode !== undefined) {
            let current = this;
            while (current) {
                path.push(current);
                current = current.parentNode;
            }
        }

        // Capture phase (root → target)
        if (path.length > 0 && !_evState(event).stopped) {
            for (let i = path.length - 1; i > 0; i--) {
                st.currentTarget = path[i];
                st.eventPhase = 1;
                _fireListeners(path[i], event, true);
                if (_evState(event).stopped) break;
            }
        }

        // Target phase
        if (!_evState(event).stopped) {
            st.currentTarget = this;
            st.eventPhase = 2;
            _fireListeners(this, event, false);
            _fireListeners(this, event, true);
        }

        // Bubble phase (target → root)
        if (path.length > 0 && !_evState(event).stopped && event.bubbles) {
            for (let i = 1; i < path.length; i++) {
                st.currentTarget = path[i];
                st.eventPhase = 3;
                _fireListeners(path[i], event, false);
                if (_evState(event).stopped) break;
            }
        }

        st.eventPhase = 0;
        st.currentTarget = null;
        st.dispatching = false;
        _currentEvent = _prevEvent;
        st.stopped = false;
        st.stoppedImmediate = false;
        return !st.defaultPrevented;
    };

    function _fireListeners(target, event, capturePhase) {
        // --- 1. Fire on* handler (Target phase only, not capture phase) ---
        if (!capturePhase && !_evState(event).stoppedImmediate) {
            const handlerName = `on${event.type}`;
            const handler = target[handlerName];
            if (typeof handler === "function") {
                try {
                    // The global's onerror takes (message, source, lineno,
                    // colno, error) for an ErrorEvent, and `true` cancels;
                    // every other handler takes the event, and `false`
                    // cancels.
                    if (event.type === "error" && target === globalThis && event instanceof ErrorEvent) {
                        const r = handler.call(target, event.message, event.filename, event.lineno, event.colno, event.error);
                        if (r === true) event.preventDefault();
                    } else if (handler.call(target, event) === false) {
                        event.preventDefault();
                    }
                } catch (e) {
                    _reportException(e);
                }
            }
        }

        // --- 2. Fire registered listeners ---
        // Over a copy, as the spec does: a listener that removes itself (or
        // adds others) must not make the loop skip or run extra listeners.
        const listeners = _getListeners(target, event.type);
        for (const l of listeners.slice()) {
            if (l.removed || l.capture !== capturePhase) continue;
            if (_evState(event).stoppedImmediate) break;
            if (l.once) {
                l.removed = true;
                const i = listeners.indexOf(l);
                if (i !== -1) listeners.splice(i, 1);
            }
            try {
                if (typeof l.callback === "function") {
                    l.callback.call(target, event);
                } else if (l.callback && typeof l.callback.handleEvent === "function") {
                    l.callback.handleEvent(event);
                }
            } catch (e) {
                _reportException(e);
            }
        }
    }

    // Install on EventTarget.prototype — this is the canonical location.
    // Real Chrome has them as configurable/writable/enumerable=true.
    const _ET = globalThis.EventTarget;
    if (_ET && _ET.prototype) {
        const proto = _ET.prototype;
        Object.defineProperty(proto, 'addEventListener', {
            value: _addEventListener, writable: true, enumerable: true, configurable: true,
        });
        Object.defineProperty(proto, 'removeEventListener', {
            value: _removeEventListener, writable: true, enumerable: true, configurable: true,
        });
        Object.defineProperty(proto, 'dispatchEvent', {
            value: _dispatchEvent, writable: true, enumerable: true, configurable: true,
        });
    }

    // Ensure Node.prototype does NOT shadow these. Real Chrome's
    // Node.prototype does not have its own addEventListener.
    const origNodeProto = globalThis.Node.prototype;
    if (origNodeProto) {
        delete origNodeProto.addEventListener;
        delete origNodeProto.removeEventListener;
        delete origNodeProto.dispatchEvent;
    }

    // Native-code masking — some scripts run
    // `Function.prototype.toString.call(addEventListener)` against both
    // window-level and prototype-level methods. Each must serialize as
    // `function NAME() { [native code] }`, as in a real browser.
    if (typeof _maskFunction === 'function') {
        _maskFunction(_addEventListener, 'addEventListener');
        _maskFunction(_removeEventListener, 'removeEventListener');
        _maskFunction(_dispatchEvent, 'dispatchEvent');
    }

    // Window (globalThis) inheritance: real Chrome's Window inherits from
    // EventTarget via the prototype chain. Our Window setup (Window →
    // WindowProperties → EventTarget) should already handle this, but
    // we ensure the global aliases are correct.
    const _winProto = Object.getPrototypeOf(globalThis);
    if (_winProto && _winProto !== Object.prototype) {
        // Just ensure they are there if not inherited.
        if (!('addEventListener' in _winProto)) {
            Object.defineProperty(_winProto, 'addEventListener', {
                value: _addEventListener, writable: true, enumerable: true, configurable: true,
            });
        }
        if (!('removeEventListener' in _winProto)) {
            Object.defineProperty(_winProto, 'removeEventListener', {
                value: _removeEventListener, writable: true, enumerable: true, configurable: true,
            });
        }
        if (!('dispatchEvent' in _winProto)) {
            Object.defineProperty(_winProto, 'dispatchEvent', {
                value: _dispatchEvent, writable: true, enumerable: true, configurable: true,
            });
        }
    } else {
        globalThis.addEventListener = _addEventListener;
        globalThis.removeEventListener = _removeEventListener;
        globalThis.dispatchEvent = _dispatchEvent;
    }

    // Export all event classes
    // SecurityPolicyViolationEvent — what real Chrome dispatches on
    // `document` (and propagates to `window`) when a CSP rule blocks
    // a fetch. Sites can listen for `securitypolicyviolation` to log
    // their own violations; we must surface the same shape so that
    // analytics/telemetry code probing the event fires correctly.
    // Spec: https://www.w3.org/TR/CSP3/#securitypolicyviolationevent
    class SecurityPolicyViolationEvent extends Event {
        constructor(type, init) {
            super(type, init || {});
            const i = init || {};
            this.blockedURI = String(i.blockedURI ?? "");
            this.documentURI = String(i.documentURI ?? (typeof location !== 'undefined' ? location.href : ""));
            this.referrer = String(i.referrer ?? (typeof document !== 'undefined' && document.referrer ? document.referrer : ""));
            this.violatedDirective = String(i.violatedDirective ?? "");
            this.effectiveDirective = String(i.effectiveDirective ?? this.violatedDirective);
            this.originalPolicy = String(i.originalPolicy ?? "");
            this.disposition = String(i.disposition ?? "enforce");
            this.sample = String(i.sample ?? "");
            this.sourceFile = String(i.sourceFile ?? "");
            this.statusCode = +i.statusCode || 0;
            this.lineNumber = +i.lineNumber || 0;
            this.columnNumber = +i.columnNumber || 0;
        }
    }

    globalThis.Event = Event;
    globalThis.CustomEvent = CustomEvent;
    globalThis.SecurityPolicyViolationEvent = SecurityPolicyViolationEvent;
    globalThis.UIEvent = UIEvent;
    globalThis.MouseEvent = MouseEvent;
    globalThis.KeyboardEvent = KeyboardEvent;
    globalThis.InputEvent = InputEvent;
    globalThis.FocusEvent = FocusEvent;
    globalThis.PointerEvent = PointerEvent;
    globalThis.WheelEvent = WheelEvent;
    globalThis.TouchEvent = TouchEvent;
    globalThis.MessageEvent = MessageEvent;
    globalThis.ErrorEvent = ErrorEvent;
    globalThis.ProgressEvent = ProgressEvent;
    globalThis.AnimationEvent = AnimationEvent;
    globalThis.TransitionEvent = TransitionEvent;
    globalThis.ClipboardEvent = ClipboardEvent;
    globalThis.PopStateEvent = PopStateEvent;
    globalThis.HashChangeEvent = HashChangeEvent;
    globalThis.StorageEvent = StorageEvent;
    globalThis.PageTransitionEvent = PageTransitionEvent;
    globalThis.BeforeUnloadEvent = BeforeUnloadEvent;
    globalThis.DragEvent = DragEvent;
    // EventTarget is already defined in dom_bootstrap.js as the base of
    // the Node prototype chain — do not reassign it here or the
    // `document instanceof EventTarget` check will break.

    // Privileged handoff of the trusted-event minter (behavioral E1/E2). Our
    // init scripts (humanize.js) capture this into a closure and `delete` it
    // synchronously at their top — before any page script runs — so page JS
    // never observes it. Non-enumerable to keep it off Object.keys scans even
    // in the brief window before capture.
    try {
        Object.defineProperty(globalThis, '__bo_mark_trusted', {
            value: _markTrusted,
            configurable: true,
            enumerable: false,
            writable: false,
        });
    } catch (_) { /* ignore */ }
})(globalThis);
