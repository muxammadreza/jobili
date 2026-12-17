((globalThis) => {
    const core = Deno.core;
    const ops = core.ops;
    // Engine state bag (stealth_bootstrap.js), captured: hidden from page
    // realms once bootstrap ends.
    const _bo = globalThis._browser_oxide;
    const _nodeIds = new WeakMap();
    const _nodeCache = new Map();
    const _scrollState = new Map(); // nodeId -> {top, left}

    function _getNodeId(node) {
        if (node === null || node === undefined) return -1;
        if (node === globalThis || node === globalThis.window) return -999;
        // WeakMap.get on a non-object returns undefined per spec — no throw.
        const id = _nodeIds.get(node);
        if (id === undefined) {
            // node is not a registered DOM node. Returning 0 (the DOCUMENT
            // id) here used to be a "resilience" default, but it caused
            // every appendChild(weirdValue) to surface as
            // appendChild(parent, document) → cycle assertion fires.
            // -1 makes the Rust op layer's `dom.get(NodeId(u32::MAX))` miss
            // and silently no-op, which is the right behaviour for a JS
            // mutation against a non-node argument.
            return -1;
        }
        return id;
    }

    function _wrapNode(nodeId) {
        if (nodeId === null || nodeId === undefined || nodeId === -1) return null;
        const cached = _nodeCache.get(nodeId);
        if (cached) {
            const obj = cached.deref();
            if (obj) return obj;
        }
        const nodeType = ops.op_dom_get_node_type(nodeId);
        return _wrapNodeWithType(nodeId, nodeType);
    }

    // HTMLFormElement's named and indexed property getters: `form.fieldName`
    // and `form[0]` reach its controls, as in Chrome. Own and inherited
    // members always win over a control of the same name.
    const _FORM_LISTED = new Set(['button', 'fieldset', 'input', 'object', 'output', 'select', 'textarea', 'img']);
    function _formNamedItem(form, name) {
        const v = name.replace(/[\\"]/g, '\\$&');
        const ids = ops.op_dom_query_selector_all(_getNodeId(form), `[name="${v}"],[id="${v}"]`);
        const hits = [];
        for (const id of ids) {
            const el = _wrapNode(id);
            if (el && _FORM_LISTED.has(el.localName)) hits.push(id);
        }
        if (hits.length === 0) return undefined;
        return hits.length === 1 ? _wrapNode(hits[0]) : new NodeList(hits);
    }
    function _formWithNamedAccess(form, nodeId) {
        const proxy = new Proxy(form, {
            get(t, p, r) {
                if (typeof p === 'string' && !(p in t)) {
                    if (/^\d+$/.test(p)) {
                        const els = t.elements;
                        return els ? els[+p] : undefined;
                    }
                    const hit = _formNamedItem(t, p);
                    if (hit !== undefined) return hit;
                }
                return Reflect.get(t, p, r);
            },
            has(t, p) {
                if (p in t) return true;
                if (typeof p !== 'string') return false;
                if (/^\d+$/.test(p)) { const els = t.elements; return !!(els && els[+p]); }
                return _formNamedItem(t, p) !== undefined;
            },
        });
        _nodeIds.set(proxy, nodeId);
        return proxy;
    }

    function _wrapNodeWithType(nodeId, nodeType) {
        if (nodeId === null || nodeId === undefined || nodeId === -1) return null;
        const cached = _nodeCache.get(nodeId);
        if (cached) {
            const obj = cached.deref();
            if (obj) return obj;
        }
        let node;
        switch (nodeType) {
            case 1:
                node = new Element(nodeId);
                _retargetElementProto(node);
                if (node instanceof HTMLFormElement) node = _formWithNamedAccess(node, nodeId);
                break;
            case 3: node = new Text(nodeId); break;
            case 8: node = new Comment(nodeId); break;
            // A DOMParser / createHTMLDocument document is a separate
            // Document node in the same arena, not the page's document.
            case 9: node = nodeId === ops.op_dom_document_node() ? _document : new HTMLDocument(nodeId); break;
            case 11: node = new DocumentFragment(nodeId); break;
            default: node = new Node(nodeId); break;
        }
        _nodeCache.set(nodeId, new WeakRef(node));
        return node;
    }

    // Tracks base URLs (query-stripped) of scripts currently being sync-fetched.
    // Guards against re-entrant fetch loops: e.g. Yandex Metrika's bootstrap IIFE
    // inserts a new <script src="tag.js?timestamp"> while tag.js is still being
    // evaluated. Without this guard the fetch recurses infinitely.
    const _syncFetchInFlight = new Set();

    // Tracks nesting depth of sync eval chains. Each _onNodeInserted call that
    // fetches+evals a script increments this. Scripts beyond MAX nesting are
    // degraded to async — prevents C++ stack overflow when deeply-nested
    // third-party SDKs load more scripts during their own synchronous eval
    // (each pending eval adds a large V8 interpreter frame to the C stack;
    // 6-9 levels can overflow an 8 MB Rust thread stack).
    let _syncEvalDepth = 0;
    const _MAX_SYNC_EVAL_DEPTH = 4;

    // Guards against unbounded `document.write` chains. Two failure modes
    // we observed on bot.sannysoft.com:
    //   (a) A script does `document.write('<script>...</script>')` and the
    //       written script does the same — direct cycle. Caught by depth.
    //   (b) `document.write` dispatches every new node through
    //       `_onNodeInserted`, which evals scripts. If a written script
    //       calls `document.write` again during its eval (synchronously),
    //       we re-enter `_onNodeInserted` from inside its own call.
    let _onNodeInsertedDepth = 0;
    const _MAX_NODE_INSERT_DEPTH = 64;

    function _onNodeInserted(child, sync = true) {
        if (!child) return;
        if (_onNodeInsertedDepth >= _MAX_NODE_INSERT_DEPTH) {
            // Bail — log once and skip. This breaks document.write recursion
            // chains that would otherwise blow the C-stack via deep nested
            // eval -> op_dom_document_write -> _onNodeInserted.
            ops.op_engine_debug(`[DOM] _onNodeInserted depth limit (${_MAX_NODE_INSERT_DEPTH}) — skipping`);
            return;
        }
        _onNodeInsertedDepth++;
        try {
            return _onNodeInsertedInner(child, sync);
        } finally {
            _onNodeInsertedDepth--;
        }
    }

    class DOMPointReadOnly {
        constructor(x = 0, y = 0, z = 0, w = 1) {
            this.x = x; this.y = y; this.z = z; this.w = w;
        }
        static fromPoint(p) { return new DOMPointReadOnly(p.x, p.y, p.z, p.w); }
        toJSON() { return { x: this.x, y: this.y, z: this.z, w: this.w }; }
    }
    globalThis.DOMPointReadOnly = DOMPointReadOnly;

    class DOMPoint extends DOMPointReadOnly {
        constructor(x = 0, y = 0, z = 0, w = 1) { super(x, y, z, w); }
    }
    globalThis.DOMPoint = DOMPoint;

    class DOMRectReadOnly {
        constructor(x = 0, y = 0, width = 0, height = 0) {
            this.x = x; this.y = y; this.width = width; this.height = height;
        }
        get top() { return this.y; }
        get left() { return this.x; }
        get right() { return this.x + this.width; }
        get bottom() { return this.y + this.height; }
        toJSON() { return { x: this.x, y: this.y, width: this.width, height: this.height, top: this.top, left: this.left, right: this.right, bottom: this.bottom }; }
    }
    globalThis.DOMRectReadOnly = DOMRectReadOnly;

    class DOMRect extends DOMRectReadOnly {
        constructor(x = 0, y = 0, width = 0, height = 0) { super(x, y, width, height); }
        static fromRect(r) { return new DOMRect(r.x, r.y, r.width, r.height); }
    }
    globalThis.DOMRect = DOMRect;

    if (typeof _maskFunction === 'function') {
        _maskFunction(DOMPointReadOnly, 'DOMPointReadOnly');
        _maskFunction(DOMPoint, 'DOMPoint');
        _maskFunction(DOMRectReadOnly, 'DOMRectReadOnly');
        _maskFunction(DOMRect, 'DOMRect');
    }

    // A dynamically inserted <script> runs with document.currentScript set to
    // itself, as in Chrome. Loaders read their own src through it: Turnstile's
    // api.js finds its `?onload=` callback that way, and without it the widget
    // never renders, so every Cloudflare managed challenge stalls.
    //
    // The code is compiled as a classic script named by its URL (the src for
    // an external script, the document URL for an inline one), so its stack
    // frames read `at https://host/app.js:1:42` as in Chrome rather than an
    // eval frame. Loaders send their own stacks to bot-detection backends.
    // An exception propagates to the caller as before.
    function _runClassicScript(code, url) {
        let res = null;
        if (url) {
            try { res = core.evalContext(code, url); } catch (_) { res = null; }
        }
        if (!res) {
            (0, eval)(code);
            return;
        }
        if (res[1]) throw res[1].thrown;
    }
    function _evalAsCurrentScript(el, code, url) {
        const prev = _currentScript;
        _setCurrentScript(el);
        try {
            _runClassicScript(code, url);
        } finally {
            _setCurrentScript(prev);
        }
    }
    // A script element fires exactly one of load / error. dispatchEvent also
    // runs the on<type> handler property, so that is never called directly.
    function _fireScriptEvent(el, type) {
        try { el.dispatchEvent(new Event(type)); } catch (_) {}
    }
    // A fetched script that throws while running has still loaded: as in
    // Chrome the exception is reported to the global (window.onerror) and
    // `load` fires. `error` is only for a script that could not be fetched.
    function _runFetchedScript(el, code, url) {
        try {
            _evalAsCurrentScript(el, code, url);
            ops.op_engine_debug(`[DOM] script execution SUCCESS: ${url}`);
        } catch (e) {
            ops.op_engine_debug(`[DOM] script eval ERROR for ${url}: ${e && e.message}\n${e && e.stack}`);
            const report = _bo && _bo.reportException;
            if (report) report(e);
        }
        _fireScriptEvent(el, 'load');
    }
    function _onNodeInsertedInner(child, sync = true) {
        // 1. Dynamic script loading
        const childTag = (child.tagName || child.nodeName || "").toLowerCase();
        const type = (child.getAttribute?.('type') || '').toLowerCase();
        const isJs = !type || type === 'text/javascript' || type === 'application/javascript' || type === 'module';
        
        if (childTag === 'script' && !isJs) {
            return; // Skip non-JS scripts like application/ld+json
        }

        const childSrc = (childTag === 'script') ? (child.src || child.getAttribute?.('src')) : null;

        if (childTag === 'script' && !childSrc) {
            const code = child.textContent || child.innerText || '';
            if (code && code.trim() && _markScriptStarted(child)) {
                ops.op_engine_debug(`[DOM] executing inline script (${code.length} bytes)`);
                try { _evalAsCurrentScript(child, code, globalThis.location?.href || ''); } catch (e) {
                    ops.op_engine_debug(`[DOM] inline eval error: ${e.message}`);
                }
            }
        }

        // A stylesheet link fires load or error once its sheet is fetched;
        // loaders chain the app bundle on it.
        if (childTag === 'link' && child.href && !child.__boLinkStarted
                && String(child.rel || '').toLowerCase().split(/\s+/).includes('stylesheet')) {
            child.__boLinkStarted = true;
            const href = child.href;
            globalThis.fetch(href).then(
                (resp) => _fireScriptEvent(child, resp.ok ? 'load' : 'error'),
                () => _fireScriptEvent(child, 'error'),
            );
        }

        // A module script is fetched and run by the module loader, never as a
        // classic script, and runs after the document like a deferred one.
        if (childTag === 'script' && childSrc && type === 'module') {
            if (!_markScriptStarted(child)) return;
            let moduleUrl = childSrc;
            try { moduleUrl = new URL(childSrc, globalThis.location?.href || 'about:blank').href; } catch (_) {}
            import(moduleUrl).then(
                () => _fireScriptEvent(child, 'load'),
                (e) => {
                    ops.op_engine_debug(`[DOM] module script ERROR for ${moduleUrl}: ${e && e.message}`);
                    const report = _bo && _bo.reportException;
                    if (report) report(e);
                    _fireScriptEvent(child, 'error');
                },
            );
            return;
        }

        if (childTag === 'script' && childSrc) {
            if (!_markScriptStarted(child)) return;
            const src = childSrc;
            const scriptEl = child;
            let fullUrl = src;
            if (!src.startsWith('http') && !src.startsWith('data:')) {
                try {
                    const base = globalThis.location ? globalThis.location.href : 'about:blank';
                    fullUrl = new URL(src, base).href;
                } catch(e) {}
            }

            // Third-party trackers known to trigger uncontrolled C-stack recursion
            // inside their own VM (not in our shims). Skip them — they add no
            // signal to fingerprint scoring, and crashing the engine on them
            // costs us all subsequent tests on the page.
            // Known offenders identified via stack-overflow crashes on real
            // sites: bot.sannysoft.com loads Yandex Metrika; leboncoin.fr
            // loads it too.
            const _RECURSIVE_TRACKERS = [
                "mc.yandex.ru/metrika/tag.js",
                "mc.yandex.ru/metrika/watch.js",
                "mc.yandex.ru/webvisor/",
            ];
            for (const pat of _RECURSIVE_TRACKERS) {
                if (fullUrl.includes(pat)) {
                    _fireScriptEvent(scriptEl, 'load');
                    return;
                }
            }

            if (sync) {
                // Strip query params for in-flight dedup: scripts that reload themselves
                // with a cache-busting timestamp (e.g. Yandex Metrika tag.js?<timestamp>)
                // share the same base URL and would recurse infinitely without this guard.
                const baseUrl = fullUrl.split('?')[0];
                if (_syncFetchInFlight.has(baseUrl)) {
                    // Re-entrant same-URL fetch — fire load event and bail to break the cycle.
                    _fireScriptEvent(scriptEl, 'load');
                    return;
                }
                // Depth guard: if sync evals are already nested beyond the safe limit,
                // degrade to async. This prevents C++ stack overflow from chains like
                // tag.js → pixel.js → tracker.js → … where each level blocks the V8
                // thread inside op_net_fetch_sync while its eval frame stays on stack.
                if (_syncEvalDepth >= _MAX_SYNC_EVAL_DEPTH) {
                    ops.op_engine_debug(`[DOM] sync eval depth limit (${_MAX_SYNC_EVAL_DEPTH}) — falling back to async: ${fullUrl}`);
                    (async () => {
                        try {
                            const resp = await globalThis.fetch(fullUrl);
                            if (resp.ok) _runFetchedScript(scriptEl, await resp.text(), fullUrl);
                            else _fireScriptEvent(scriptEl, 'error');
                        } catch(_) {
                            _fireScriptEvent(scriptEl, 'error');
                        }
                    })();
                    return;
                }
                _syncFetchInFlight.add(baseUrl);
                _syncEvalDepth++;
                ops.op_engine_debug(`[DOM] sync fetching script (depth ${_syncEvalDepth}): ${fullUrl}`);
                try {
                    // The nonce is set as a property (`a.nonce = …`) by most loaders, so
                    // read it before the attribute; CSP checks it against script-src.
                    const _nonce = (typeof scriptEl.nonce === 'string' && scriptEl.nonce) || scriptEl.getAttribute?.('nonce') || '';
                    const code = ops.op_net_fetch_sync(fullUrl, globalThis.location?.href || "", _nonce);
                    if (code) {
                        ops.op_engine_debug(`[DOM] sync executing script (${code.length} bytes): ${fullUrl}`);
                        _runFetchedScript(scriptEl, code, fullUrl);
                    } else {
                        ops.op_engine_debug(`[DOM] sync fetch FAILED (empty) for ${fullUrl}`);
                        _fireScriptEvent(scriptEl, 'error');
                    }
                } catch(e) {
                    ops.op_engine_debug(`[DOM] sync fetch OP error for ${fullUrl}: ${e.message}`);
                    _fireScriptEvent(scriptEl, 'error');
                } finally {
                    _syncFetchInFlight.delete(baseUrl);
                    _syncEvalDepth--;
                }
            } else {
                ops.op_engine_debug(`[DOM] async fetching script: ${fullUrl}`);
                (async () => {
                    try {
                        const resp = await globalThis.fetch(fullUrl);
                        if (resp.ok) {
                            const code = await resp.text();
                            ops.op_engine_debug(`[DOM] async executing script (${code.length} bytes): ${fullUrl}`);
                            _runFetchedScript(scriptEl, code, fullUrl);
                        } else {
                            ops.op_engine_debug(`[DOM] async fetch FAILED (status ${resp.status}) for ${fullUrl}`);
                            _fireScriptEvent(scriptEl, 'error');
                        }
                    } catch(e) {
                        ops.op_engine_debug(`[DOM] async fetch ERROR for ${fullUrl}: ${e.message}`);
                        _fireScriptEvent(scriptEl, 'error');
                    }
                })();
            }
        }

        // 2. Recursive check for children (handles <div><script>...</script></div>)
        if (child.childNodes && child.childNodes.length > 0) {
            for (let i = 0; i < child.childNodes.length; i++) {
                _onNodeInserted(child.childNodes[i], sync);
            }
        }
    }

    globalThis.__onNodeInserted = _onNodeInserted;

    // Node ids behind a collection, unpacked from the ops' flat
    // [id, type, id, type, ...] form when `isTyped`.
    const _unpackIds = (data, isTyped, out) => {
        const ids = [];
        if (isTyped) {
            for (let i = 0; i < data.length; i += 2) {
                ids.push(data[i]);
                out[i / 2] = _wrapNodeWithType(data[i], data[i + 1]);
            }
        } else {
            for (let i = 0; i < data.length; i++) {
                ids.push(data[i]);
                out[i] = _wrapNode(data[i]);
            }
        }
        return ids;
    };
    const _indexIterator = (self, map) => {
        let i = 0;
        return {
            next() { return i < self.length ? { value: map(i++), done: false } : { value: undefined, done: true }; },
            [Symbol.iterator]() { return this; },
        };
    };
    class NodeList {
        #ids;
        constructor(data, isTyped = false) {
            this.#ids = _unpackIds(data, isTyped, this);
        }
        get length() { return this.#ids.length; }
        item(index) { index = index >>> 0; return index < this.#ids.length ? _wrapNode(this.#ids[index]) : null; }
        forEach(cb, thisArg) {
            for (let i = 0; i < this.#ids.length; i++) cb.call(thisArg, this[i], i, this);
        }
        entries() { return _indexIterator(this, (i) => [i, this[i]]); }
        keys() { return _indexIterator(this, (i) => i); }
        values() { return _indexIterator(this, (i) => this[i]); }
        [Symbol.iterator]() { return _indexIterator(this, (i) => this[i]); }
    }
    // HTMLCollection: what Chrome returns from children, getElementsBy*,
    // document.forms/images/links. Indexed and named (id, then name) access;
    // no forEach.
    class HTMLCollection {
        #ids;
        constructor(data, isTyped = false) {
            this.#ids = _unpackIds(data, isTyped, this);
        }
        get length() { return this.#ids.length; }
        item(index) { index = index >>> 0; return index < this.#ids.length ? _wrapNode(this.#ids[index]) : null; }
        namedItem(name) {
            name = String(name);
            if (!name) return null;
            for (let i = 0; i < this.#ids.length; i++) if (this[i] && this[i].id === name) return this[i];
            for (let i = 0; i < this.#ids.length; i++) {
                const el = this[i];
                if (el && el.namespaceURI === 'http://www.w3.org/1999/xhtml' && el.getAttribute('name') === name) return el;
            }
            return null;
        }
        [Symbol.iterator]() { return _indexIterator(this, (i) => this[i]); }
    }

    class DOMTokenList {
        #nodeId;
        constructor(nodeId) { this.#nodeId = nodeId; }
        add(cls) { ops.op_dom_class_list_add(this.#nodeId, cls); }
        remove(cls) { ops.op_dom_class_list_remove(this.#nodeId, cls); }
        toggle(cls) {
            if (this.contains(cls)) { this.remove(cls); return false; }
            this.add(cls); return true;
        }
        contains(cls) {
            const attr = ops.op_dom_get_attribute(this.#nodeId, "class");
            return attr ? attr.split(/\s+/).includes(cls) : false;
        }
        get value() { return ops.op_dom_get_attribute(this.#nodeId, "class") || ""; }
        get length() { return this.value.split(/\s+/).filter(Boolean).length; }
        toString() { return this.value; }
        item(index) {
            const tokens = this.value.split(/\s+/).filter(Boolean);
            return tokens[index] != null ? tokens[index] : null;
        }
        // Real Chrome DOMTokenList is iterable; iterating yields each token
        // string. Some scripts spread element.classList — without
        // Symbol.iterator we throw "non-iterable" while Chrome returns the
        // token array.
        [Symbol.iterator]() {
            const tokens = this.value.split(/\s+/).filter(Boolean);
            let i = 0;
            return {
                next() {
                    if (i < tokens.length) return { value: tokens[i++], done: false };
                    return { value: undefined, done: true };
                },
                [Symbol.iterator]() { return this; }
            };
        }
        entries() {
            const tokens = this.value.split(/\s+/).filter(Boolean);
            let i = 0;
            return {
                next() {
                    if (i < tokens.length) { const idx = i; return { value: [idx, tokens[i++]], done: false }; }
                    return { value: undefined, done: true };
                },
                [Symbol.iterator]() { return this; }
            };
        }
        keys() {
            const n = this.length;
            let i = 0;
            return {
                next() {
                    if (i < n) return { value: i++, done: false };
                    return { value: undefined, done: true };
                },
                [Symbol.iterator]() { return this; }
            };
        }
        values() { return this[Symbol.iterator](); }
        forEach(cb, thisArg) {
            const tokens = this.value.split(/\s+/).filter(Boolean);
            for (let i = 0; i < tokens.length; i++) {
                cb.call(thisArg, tokens[i], i, this);
            }
        }
    }

    // EventTarget is the base of the DOM prototype chain in real Chrome:
    //   EventTarget ← Node ← Element ← HTMLElement ← HTMLDivElement etc.
    // Some scripts check `document instanceof EventTarget === true`
    // and walk Object.getPrototypeOf chains expecting this layout.
    const EventTarget = globalThis.EventTarget || class EventTarget {
        constructor() {}
        addEventListener(type, listener, options) {}
        removeEventListener(type, listener, options) {}
        dispatchEvent(event) { return true; }
    };
    globalThis.EventTarget = EventTarget;

    // Inserting a DocumentFragment inserts its children, in order, and
    // leaves the fragment empty. Returns null for any other node.
    function _fragmentKids(node) {
        if (!node || node.nodeType !== 11) return null;
        const kids = [];
        for (let c = node.firstChild; c; c = c.nextSibling) kids.push(c);
        return kids;
    }
    class Node extends EventTarget {
        constructor(nodeId) {
            super();
            _nodeIds.set(this, nodeId);
        }
        // nodeType constants
        static ELEMENT_NODE = 1;
        static TEXT_NODE = 3;
        static COMMENT_NODE = 8;
        static DOCUMENT_NODE = 9;
        static DOCUMENT_FRAGMENT_NODE = 11;
        static DOCUMENT_TYPE_NODE = 10;
        static PROCESSING_INSTRUCTION_NODE = 7;
        static ATTRIBUTE_NODE = 2;
        static CDATA_SECTION_NODE = 4;

        get nodeType() { return ops.op_dom_get_node_type(_getNodeId(this)); }
        get nodeName() {
            const type = this.nodeType;
            if (type === 1) return ops.op_dom_get_tag_name(_getNodeId(this)).toUpperCase();
            if (type === 3) return "#text";
            if (type === 8) return "#comment";
            if (type === 9) return "#document";
            if (type === 11) return "#document-fragment";
            return "";
        }
        get nodeValue() {
            const type = this.nodeType;
            if (type === 3 || type === 8) return ops.op_dom_get_text_content(_getNodeId(this));
            return null;
        }
        set nodeValue(val) {
            const type = this.nodeType;
            if (type === 3 || type === 8) ops.op_dom_set_text_content(_getNodeId(this), String(val));
        }
        get ownerDocument() {
            if (this.nodeType === 9) return null;
            const root = this.getRootNode();
            if (root && root.nodeType === 9) return root;
            return _createdIn.get(root) || _createdIn.get(this) || _document;
        }
        get isConnected() {
            let n = this;
            while (n) {
                if (n.nodeType === 9) return n === _document;
                // A shadow tree is connected through its host, not a parentNode.
                n = n.parentNode || (n.nodeType === 11 && n.host) || null;
            }
            return false;
        }
        get baseURI() {
            return globalThis.location?.href || "about:blank";
        }
        get parentNode() { return _wrapNode(ops.op_dom_get_parent(_getNodeId(this))); }
        get parentElement() {
            const p = this.parentNode;
            return p && p.nodeType === 1 ? p : null;
        }
        get childNodes() { return new NodeList(ops.op_dom_get_children_with_types(_getNodeId(this)), true); }
        get firstChild() { return _wrapNode(ops.op_dom_get_first_child(_getNodeId(this))); }
        get lastChild() { return _wrapNode(ops.op_dom_get_last_child(_getNodeId(this))); }
        get nextSibling() { return _wrapNode(ops.op_dom_get_next_sibling(_getNodeId(this))); }
        get previousSibling() { return _wrapNode(ops.op_dom_get_prev_sibling(_getNodeId(this))); }
        get textContent() { return ops.op_dom_get_text_content(_getNodeId(this)); }
        set textContent(val) { ops.op_dom_set_text_content(_getNodeId(this), String(val)); }
        appendChild(child) {
            const kids = _fragmentKids(child);
            if (kids) {
                const parent = _getNodeId(this);
                for (const k of kids) { ops.op_dom_append_child(parent, _getNodeId(k)); _onNodeInserted(k); }
                return child;
            }
            ops.op_dom_append_child(_getNodeId(this), _getNodeId(child));
            _onNodeInserted(child);
            return child;
        }
        removeChild(child) {
            _ceDisconnected(child);
            ops.op_dom_remove_child(_getNodeId(this), _getNodeId(child));
            return child;
        }
        replaceChild(newChild, oldChild) {
            const parent = _getNodeId(this);
            const oldId = _getNodeId(oldChild);
            const newId = _getNodeId(newChild);
            _ceDisconnected(oldChild);
            const kids = _fragmentKids(newChild);
            if (kids) {
                for (const k of kids) ops.op_dom_insert_before(parent, _getNodeId(k), oldId);
                ops.op_dom_remove_child(parent, oldId);
                for (const k of kids) _onNodeInserted(k);
                return oldChild;
            }
            ops.op_dom_insert_before(parent, newId, oldId);
            ops.op_dom_remove_child(parent, oldId);
            _onNodeInserted(newChild);
            return oldChild;
        }
        insertBefore(newChild, refChild) {
            if (refChild === null || refChild === undefined) return this.appendChild(newChild);
            const kids = _fragmentKids(newChild);
            if (kids) {
                const parent = _getNodeId(this), ref = _getNodeId(refChild);
                for (const k of kids) { ops.op_dom_insert_before(parent, _getNodeId(k), ref); _onNodeInserted(k); }
                return newChild;
            }
            ops.op_dom_insert_before(_getNodeId(this), _getNodeId(newChild), _getNodeId(refChild));
            _onNodeInserted(newChild);
            return newChild;
        }
        cloneNode(deep = false) {
            const newId = ops.op_dom_clone_node(_getNodeId(this), !!deep);
            return _wrapNode(newId);
        }
        contains(other) {
            if (!other) return false;
            if (other === this) return true;
            let p = other.parentNode;
            while (p) {
                if (p === this) return true;
                p = p.parentNode;
            }
            return false;
        }
        hasChildNodes() { return ops.op_dom_get_children(_getNodeId(this)).length > 0; }
        getRootNode() {
            let n = this;
            while (n.parentNode) n = n.parentNode;
            return n;
        }
        normalize() {
            // Merge adjacent text nodes
            const children = ops.op_dom_get_children(_getNodeId(this));
            let prevTextId = null;
            for (const cid of children) {
                if (ops.op_dom_get_node_type(cid) === 3) {
                    if (prevTextId !== null) {
                        const prevText = ops.op_dom_get_text_content(prevTextId);
                        const curText = ops.op_dom_get_text_content(cid);
                        ops.op_dom_set_text_content(prevTextId, prevText + curText);
                        ops.op_dom_remove_child(_getNodeId(this), cid);
                    } else {
                        prevTextId = cid;
                    }
                } else {
                    prevTextId = null;
                }
            }
        }
        isEqualNode(other) {
            if (!other) return false;
            if (this === other) return true;
            if (this.nodeType !== other.nodeType) return false;
            if (this.nodeType === 1) return this.outerHTML === other.outerHTML;
            return this.textContent === other.textContent;
        }
        isSameNode(other) { return this === other; }
        compareDocumentPosition(other) {
            if (this === other) return 0;
            if (this.contains(other)) return 20; // DOCUMENT_POSITION_CONTAINED_BY | FOLLOWING
            if (other.contains(this)) return 10; // DOCUMENT_POSITION_CONTAINS | PRECEDING
            return 4; // DOCUMENT_POSITION_FOLLOWING
        }
    }

    // --- Internal Bridge ---
    if (!globalThis.__browser_oxide) {
        Object.defineProperty(globalThis, '__browser_oxide', { value: {}, enumerable: false, configurable: true });
    }
    // Kept in the closure: cleanup_bootstrap.js deletes the global before
    // page scripts run, and the Document constructor writes _baseUrl later.
    const _boBridge = globalThis.__browser_oxide;
    globalThis.__browser_oxide._getNodeId = _getNodeId;
    globalThis.__browser_oxide._wrapNode = _wrapNode;
    globalThis.__browser_oxide._setCurrentScript = _setCurrentScript;
    globalThis.__browser_oxide._markScriptStarted = _markScriptStarted;

    function _createStyleProxy(nodeId) {
        const cache = {};
        const raw = ops.op_dom_get_attribute(nodeId, "style") || "";
        for (const part of raw.split(";")) {
            const idx = part.indexOf(":");
            if (idx > 0) cache[part.slice(0, idx).trim()] = part.slice(idx + 1).trim();
        }
        function flush() {
            const parts = [];
            for (const k in cache) { if (cache[k] !== "") parts.push(k + ": " + cache[k]); }
            ops.op_dom_set_attribute(nodeId, "style", parts.join("; "));
        }
        const toKebab = (p) => p.replace(/[A-Z]/g, m => "-" + m.toLowerCase());
        const style = Object.create(globalThis.CSSStyleDeclaration.prototype || Object.prototype);
        return new Proxy(style, {
            get(target, prop) {
                if (prop === "setProperty") return (name, value) => { cache[name] = String(value); flush(); };
                if (prop === "getPropertyValue") return (name) => cache[name] || "";
                if (prop === "removeProperty") return (name) => { const old = cache[name] || ""; delete cache[name]; flush(); return old; };
                if (prop === "cssText") return ops.op_dom_get_attribute(nodeId, "style") || "";
                if (prop === "length") return Object.keys(cache).length;
                if (prop === Symbol.toStringTag) return "CSSStyleDeclaration";
                if (typeof prop === "string") {
                    if (/^\d+$/.test(prop)) return Object.keys(cache)[parseInt(prop, 10)];
                    return cache[toKebab(prop)] || "";
                }
                return undefined;
            },
            set(target, prop, value) {
                if (prop === "cssText") {
                    for (const k in cache) delete cache[k];
                    for (const part of String(value).split(";")) {
                        const idx = part.indexOf(":");
                        if (idx > 0) cache[part.slice(0, idx).trim()] = part.slice(idx + 1).trim();
                    }
                    flush();
                    return true;
                }
                cache[toKebab(prop)] = String(value);
                flush();
                return true;
            },
            // V8 Proxy invariant: has/ownKeys/getOwnPropertyDescriptor must
            // agree. Without explicit traps V8 reconciles against the empty
            // target object on every `prop in style` / Object.keys(style)
            // call — hot work that fingerprint scripts hit per WebIDL property under test.
            has(target, prop) {
                if (prop === "setProperty" || prop === "getPropertyValue" ||
                    prop === "removeProperty" || prop === "cssText") return true;
                if (typeof prop === "string") return Object.prototype.hasOwnProperty.call(cache, toKebab(prop));
                return false;
            },
            ownKeys() {
                return Object.keys(cache);
            },
            getOwnPropertyDescriptor(target, prop) {
                if (typeof prop !== "string") return undefined;
                const key = toKebab(prop);
                if (Object.prototype.hasOwnProperty.call(cache, key)) {
                    return { value: cache[key], enumerable: true, configurable: true, writable: true };
                }
                return undefined;
            }
        });
    }

    class Element extends Node {
        get tagName() { return ops.op_dom_get_tag_name(_getNodeId(this)).toUpperCase(); }
        get localName() { return ops.op_dom_get_tag_name(_getNodeId(this)); }
        get id() { return ops.op_dom_get_attribute(_getNodeId(this), "id") || ""; }
        set id(val) { ops.op_dom_set_attribute(_getNodeId(this), "id", String(val)); }
        get className() { return ops.op_dom_get_attribute(_getNodeId(this), "class") || ""; }
        set className(val) { ops.op_dom_set_attribute(_getNodeId(this), "class", String(val)); }
        // HTML attribute-backed properties (script.src, link.href, img.src, etc.)
        // `.src` reflects the IDL attribute, which real Chrome returns as an
        // ABSOLUTE URL (resolved against the document base) — not the raw
        // relative attribute. Returning the raw relative value is a parity gap
        // that breaks any script deriving paths from its own `.src`. Resolve
        // against the document base; fall back to the raw value if URL parsing
        // fails, and keep "" for an absent/empty attribute (Chrome parity).
        get src() {
            const _raw = this.getAttribute("src");
            if (!_raw) return "";
            try {
                const _base = (globalThis.location && globalThis.location.href)
                    || _boBridge._baseUrl
                    || undefined;
                return new URL(_raw, _base).href;
            } catch (_) {
                return _raw;
            }
        }
        set src(val) { this.setAttribute("src", String(val)); }
        get href() { return this.getAttribute("href") || ""; }
        set href(val) { this.setAttribute("href", String(val)); }
        get type() { return this.getAttribute("type") || ""; }
        set type(val) { this.setAttribute("type", String(val)); }
        get rel() { return this.getAttribute("rel") || ""; }
        set rel(val) { this.setAttribute("rel", String(val)); }
        get async() { return this.hasAttribute("async"); }
        set async(val) { if (val) this.setAttribute("async", ""); else this.removeAttribute("async"); }
        get defer() { return this.hasAttribute("defer"); }
        set defer(val) { if (val) this.setAttribute("defer", ""); else this.removeAttribute("defer"); }
        get crossOrigin() { return this.getAttribute("crossorigin"); }
        set crossOrigin(val) { if (val != null) this.setAttribute("crossorigin", String(val)); else this.removeAttribute("crossorigin"); }
        get integrity() { return this.getAttribute("integrity") || ""; }
        set integrity(val) { this.setAttribute("integrity", String(val)); }
        get referrerPolicy() { return this.getAttribute("referrerpolicy") || ""; }
        set referrerPolicy(val) { this.setAttribute("referrerpolicy", String(val)); }
        get classList() { return new DOMTokenList(_getNodeId(this)); }
        get innerHTML() { return ops.op_dom_get_inner_html(_getNodeId(this)); }
        set innerHTML(val) { ops.op_dom_set_inner_html(_getNodeId(this), String(val)); }
        get outerHTML() { return ops.op_dom_get_outer_html(_getNodeId(this)); }
        get children() {
            return new HTMLCollection(ops.op_dom_get_child_elements_with_types(_getNodeId(this)), true);
        }
        get firstElementChild() {
            const els = ops.op_dom_get_child_elements(_getNodeId(this));
            return els.length > 0 ? _wrapNode(els[0]) : null;
        }
        get lastElementChild() {
            const els = ops.op_dom_get_child_elements(_getNodeId(this));
            return els.length > 0 ? _wrapNode(els[els.length - 1]) : null;
        }
        // null for an absent attribute, as in Chrome; scripts tell "absent" from "empty"
        // this way (Turnstile rejects every data-* option it reads back as "").
        getAttribute(name) {
            const id = _getNodeId(this);
            return ops.op_dom_has_attribute(id, name) ? ops.op_dom_get_attribute(id, name) : null;
        }
        setAttribute(name, value) { ops.op_dom_set_attribute(_getNodeId(this), name, String(value)); }
        removeAttribute(name) { ops.op_dom_remove_attribute(_getNodeId(this), name); }
        hasAttribute(name) { return ops.op_dom_has_attribute(_getNodeId(this), name); }
        querySelector(sel) {
            const id = ops.op_dom_query_selector(_getNodeId(this), sel);
            return id !== null ? _wrapNode(id) : null;
        }
        querySelectorAll(sel) {
            return new NodeList(ops.op_dom_query_selector_all(_getNodeId(this), sel));
        }
        matches(sel) {
            const all = ops.op_dom_query_selector_all(
                ops.op_dom_get_parent(_getNodeId(this)) || ops.op_dom_document_node(),
                sel
            );
            return all.includes(_getNodeId(this));
        }
        closest(sel) {
            let el = this;
            while (el) {
                if (el.matches && el.matches(sel)) return el;
                el = el.parentElement;
            }
            return null;
        }
        getElementsByTagName(tag) {
            return new HTMLCollection(ops.op_dom_get_elements_by_tag_name(_getNodeId(this), tag));
        }
        getElementsByClassName(cls) {
            return new HTMLCollection(ops.op_dom_get_elements_by_class_name(_getNodeId(this), cls));
        }
        // Layout APIs (wired to taffy via layout_ext ops)
        getBoundingClientRect() {
            const r = ops.op_layout_get_bounding_rect(_getNodeId(this));
            return new DOMRect(r.x, r.y, r.width, r.height);
        }
        getClientRects() { return [this.getBoundingClientRect()]; }
        get offsetWidth() { return ops.op_layout_get_offset_width(_getNodeId(this)); }
        get offsetHeight() { return ops.op_layout_get_offset_height(_getNodeId(this)); }
        get offsetTop() { return ops.op_layout_get_offset_top(_getNodeId(this)); }
        get offsetLeft() { return ops.op_layout_get_offset_left(_getNodeId(this)); }
        get clientWidth() { return this.offsetWidth; }
        get clientHeight() { return this.offsetHeight; }
        get scrollWidth() { return this.offsetWidth; }
        get scrollHeight() { return this.offsetHeight; }
        get scrollTop() {
            const s = _scrollState.get(_getNodeId(this));
            return s ? s.top : 0;
        }
        set scrollTop(v) {
            const id = _getNodeId(this);
            const n = Number(v);
            const top = Number.isFinite(n) ? n : 0;
            const cur = _scrollState.get(id);
            if (cur) cur.top = top; else _scrollState.set(id, { top, left: 0 });
        }
        get scrollLeft() {
            const s = _scrollState.get(_getNodeId(this));
            return s ? s.left : 0;
        }
        set scrollLeft(v) {
            const id = _getNodeId(this);
            const n = Number(v);
            const left = Number.isFinite(n) ? n : 0;
            const cur = _scrollState.get(id);
            if (cur) cur.left = left; else _scrollState.set(id, { top: 0, left });
        }
        scrollIntoView(_arg) { /* spec no-op when no scrollable ancestor; safe stub */ }
        scrollTo(xOrOpts, y) {
            if (typeof xOrOpts === "object" && xOrOpts !== null) {
                if (xOrOpts.left !== undefined) this.scrollLeft = xOrOpts.left;
                if (xOrOpts.top !== undefined) this.scrollTop = xOrOpts.top;
            } else {
                this.scrollLeft = xOrOpts;
                this.scrollTop = y;
            }
        }
        scrollBy(xOrOpts, y) {
            if (typeof xOrOpts === "object" && xOrOpts !== null) {
                if (xOrOpts.left !== undefined) this.scrollLeft = this.scrollLeft + xOrOpts.left;
                if (xOrOpts.top !== undefined) this.scrollTop = this.scrollTop + xOrOpts.top;
            } else {
                this.scrollLeft = this.scrollLeft + xOrOpts;
                this.scrollTop = this.scrollTop + y;
            }
        }
        get offsetParent() { return this.parentElement; }
        // --- Modern DOM manipulation ---
        remove() {
            const parent = ops.op_dom_get_parent(_getNodeId(this));
            if (parent !== -1 && parent !== null) {
                ops.op_dom_remove_child(parent, _getNodeId(this));
            }
        }
        append(...nodes) {
            for (const node of nodes) {
                if (typeof node === "string") {
                    this.appendChild(_document.createTextNode(node));
                } else {
                    this.appendChild(node);
                }
            }
        }
        prepend(...nodes) {
            const first = this.firstChild;
            for (const node of nodes) {
                const n = typeof node === "string" ? _document.createTextNode(node) : node;
                if (first) {
                    this.insertBefore(n, first);
                } else {
                    this.appendChild(n);
                }
            }
        }
        after(...nodes) {
            const parent = this.parentNode;
            if (!parent) return;
            const next = this.nextSibling;
            for (const node of nodes) {
                const n = typeof node === "string" ? _document.createTextNode(node) : node;
                if (next) {
                    parent.insertBefore(n, next);
                } else {
                    parent.appendChild(n);
                }
            }
        }
        before(...nodes) {
            const parent = this.parentNode;
            if (!parent) return;
            for (const node of nodes) {
                const n = typeof node === "string" ? _document.createTextNode(node) : node;
                parent.insertBefore(n, this);
            }
        }
        replaceWith(...nodes) {
            const parent = this.parentNode;
            if (!parent) return;
            const next = this.nextSibling;
            this.remove();
            for (const node of nodes) {
                const n = typeof node === "string" ? _document.createTextNode(node) : node;
                if (next) {
                    parent.insertBefore(n, next);
                } else {
                    parent.appendChild(n);
                }
            }
        }
        replaceChildren(...nodes) {
            // Remove all existing children
            while (this.firstChild) this.removeChild(this.firstChild);
            this.append(...nodes);
        }
        // --- insertAdjacent family ---
        insertAdjacentHTML(position, html) {
            ops.op_dom_insert_adjacent_html(_getNodeId(this), position, html);
        }
        insertAdjacentElement(position, element) {
            const parent = this.parentNode;
            switch (position) {
                case "beforebegin":
                    if (parent) parent.insertBefore(element, this);
                    break;
                case "afterbegin":
                    this.insertBefore(element, this.firstChild);
                    break;
                case "beforeend":
                    this.appendChild(element);
                    break;
                case "afterend":
                    if (parent) {
                        const next = this.nextSibling;
                        if (next) parent.insertBefore(element, next);
                        else parent.appendChild(element);
                    }
                    break;
            }
            return element;
        }
        insertAdjacentText(position, text) {
            const textNode = _document.createTextNode(text);
            this.insertAdjacentElement(position, textNode);
        }
        toggleAttribute(name, force) {
            if (force !== undefined) {
                if (force) { this.setAttribute(name, ""); return true; }
                else { this.removeAttribute(name); return false; }
            }
            if (this.hasAttribute(name)) { this.removeAttribute(name); return false; }
            this.setAttribute(name, ""); return true;
        }
        // --- Attribute helpers ---
        get attributes() {
            // NamedNodeMap-like object. Uses op_dom_get_attribute_names to
            // enumerate real attributes; previous shim hardcoded length: 0
            // which violates the V8 Proxy invariant ownKeys ⇔ has and made
            // per-element attribute audits do redundant work.
            const el = this;
            const id = _getNodeId(this);
            const namesOf = () => ops.op_dom_get_attribute_names(id);
            const itemFor = (name) => {
                const val = ops.op_dom_get_attribute(id, name);
                return val ? { name, value: val, specified: true } : null;
            };
            return new Proxy([], {
                get(target, prop) {
                    // Real Chrome reports
                    // Object.prototype.toString.call(el.attributes) ===
                    // "[object NamedNodeMap]". The Proxy target is [], so
                    // without this it leaked "[object Array]", which differs
                    // from real Chrome. @@toStringTag (a string)
                    // overrides the array builtin tag per spec step 5.
                    if (prop === Symbol.toStringTag) return "NamedNodeMap";
                    if (prop === "length") return namesOf().length;
                    if (prop === "getNamedItem") return (name) => itemFor(String(name));
                    if (prop === "item") return (i) => {
                        const n = namesOf()[i];
                        return n ? itemFor(n) : null;
                    };
                    if (prop === Symbol.iterator) return function* () {
                        for (const n of namesOf()) yield itemFor(n);
                    };
                    if (typeof prop === "string" && /^\d+$/.test(prop)) {
                        const n = namesOf()[parseInt(prop, 10)];
                        return n ? itemFor(n) : undefined;
                    }
                    if (typeof prop === "string") return itemFor(prop);
                    return undefined;
                },
                has(target, prop) {
                    if (prop === "length" || prop === "getNamedItem" || prop === "item") return true;
                    if (typeof prop === "string" && /^\d+$/.test(prop)) {
                        return parseInt(prop, 10) < namesOf().length;
                    }
                    if (typeof prop === "string") return ops.op_dom_has_attribute(id, prop);
                    return false;
                },
                ownKeys() {
                    const names = namesOf();
                    const keys = [];
                    for (let i = 0; i < names.length; i++) keys.push(String(i));
                    return keys.concat(["length"]);
                },
                getOwnPropertyDescriptor(target, prop) {
                    if (prop === "length") {
                        return { value: namesOf().length, enumerable: false, configurable: false, writable: false };
                    }
                    if (typeof prop === "string" && /^\d+$/.test(prop)) {
                        const n = namesOf()[parseInt(prop, 10)];
                        if (n) return { value: itemFor(n), enumerable: true, configurable: true, writable: false };
                    }
                    return undefined;
                }
            });
        }
        get dataset() {
            const el = this;
            const id = _getNodeId(this);
            const toKebab = (p) => "data-" + p.replace(/[A-Z]/g, m => "-" + m.toLowerCase());
            const fromKebab = (a) => a.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
            const dataNames = () => ops.op_dom_get_attribute_names(id).filter(n => n.startsWith("data-"));
            return new Proxy({}, {
                get(target, prop) {
                    if (typeof prop !== "string") return undefined;
                    return ops.op_dom_get_attribute(id, toKebab(prop)) || undefined;
                },
                set(target, prop, value) {
                    el.setAttribute(toKebab(prop), String(value));
                    return true;
                },
                has(target, prop) {
                    if (typeof prop !== "string") return false;
                    return ops.op_dom_has_attribute(id, toKebab(prop));
                },
                deleteProperty(target, prop) {
                    if (typeof prop === "string") el.removeAttribute(toKebab(prop));
                    return true;
                },
                ownKeys() {
                    return dataNames().map(fromKebab);
                },
                getOwnPropertyDescriptor(target, prop) {
                    if (typeof prop !== "string") return undefined;
                    const attr = toKebab(prop);
                    if (ops.op_dom_has_attribute(id, attr)) {
                        return {
                            value: ops.op_dom_get_attribute(id, attr) || "",
                            enumerable: true, configurable: true, writable: true,
                        };
                    }
                    return undefined;
                }
            });
        }
        get nextElementSibling() {
            let n = this.nextSibling;
            while (n) {
                if (n.nodeType === 1) return n;
                n = n.nextSibling;
            }
            return null;
        }
        get previousElementSibling() {
            let n = this.previousSibling;
            while (n) {
                if (n.nodeType === 1) return n;
                n = n.previousSibling;
            }
            return null;
        }
        get childElementCount() {
            return ops.op_dom_get_child_elements(_getNodeId(this)).length;
        }
        // element.style — CSSStyleDeclaration proxy
        get style() {
            if (!this._style) this._style = _createStyleProxy(_getNodeId(this));
            return this._style;
        }
        // Interaction stubs
        click() { this.dispatchEvent(new Event("click", { bubbles: true })); }
        focus() { this.dispatchEvent(new Event("focus")); }
        blur() { this.dispatchEvent(new Event("blur")); }
        checkVisibility() { return true; }
        animate(keyframes, options) {
            const anim = new Animation(_keyframeEffect(this, keyframes, options));
            if (options && typeof options === "object" && options.id) anim.id = String(options.id);
            anim.play();
            return anim;
        }
        getAnimations() { return []; }
        attachShadow(init = {}) {
            const mode = init.mode || "open";
            const shadowId = ops.op_dom_attach_shadow(_getNodeId(this), mode);
            // Use _wrapNode — _wrap is not a defined helper. Was a stale
            // reference that threw `ReferenceError: _wrap is not defined`
            // whenever attachShadow was actually called — observable to
            // scripts that exercise Shadow DOM.
            const shadowRoot = _wrapNode(shadowId);
            Object.setPrototypeOf(shadowRoot, ShadowRoot.prototype);
            // ShadowRoot inherits Node methods (appendChild, querySelector, etc.)
            Object.defineProperties(shadowRoot, {
                mode: { value: mode, enumerable: true },
                host: { value: this, enumerable: true },
                innerHTML: {
                    get() { return ops.op_dom_get_inner_html(shadowId); },
                    set(html) { ops.op_dom_set_inner_html(shadowId, html); },
                },
            });
            if (mode === "open") this._shadowRoot = shadowRoot;
            return shadowRoot;
        }
        get shadowRoot() { return this._shadowRoot || null; }
    }

    // Full DOM prototype chain:
    //   EventTarget ← Node ← Element ← HTMLElement ← HTML*Element
    // Subclasses are mostly empty markers for instanceof checks. When an
    // element is created via _wrapNode, we do setPrototypeOf based on the
    // tag name to select the right specific class (HTMLDivElement etc.)
    // without having to create a dedicated Rust-side dispatch.
    class HTMLElement extends Element {}
    class HTMLDivElement extends HTMLElement {}
    class HTMLSpanElement extends HTMLElement {}
    class HTMLParagraphElement extends HTMLElement {}
    class HTMLHeadingElement extends HTMLElement {}
    // HTMLHyperlinkElementUtils: `a.href` is the absolute URL and the URL
    // parts (`a.pathname`, `a.host`, ...) read and write through it, as in
    // Chrome. Routers parse paths with a throwaway <a> (Angular's base href).
    function _hyperlinkUrl(el) {
        const raw = el.getAttribute("href");
        if (raw === null) return null;
        try {
            return new URL(raw, (globalThis.location && globalThis.location.href) || _boBridge._baseUrl || undefined);
        } catch (_) {
            return null;
        }
    }
    class HTMLAnchorElement extends HTMLElement {
        get href() {
            const u = _hyperlinkUrl(this);
            return u ? u.href : (this.getAttribute("href") || "");
        }
        set href(val) { this.setAttribute("href", String(val)); }
        get origin() { const u = _hyperlinkUrl(this); return u ? u.origin : ""; }
        toString() { return this.href; }
    }
    for (const part of ["protocol", "username", "password", "host", "hostname", "port", "pathname", "search", "hash"]) {
        Object.defineProperty(HTMLAnchorElement.prototype, part, {
            get() { const u = _hyperlinkUrl(this); return u ? u[part] : ""; },
            set(val) {
                const u = _hyperlinkUrl(this);
                if (!u) return;
                u[part] = String(val);
                this.setAttribute("href", u.href);
            },
            enumerable: true,
            configurable: true,
        });
    }
    class HTMLImageElement extends HTMLElement {}
    Object.defineProperty(HTMLImageElement.prototype, "width", {
        get() {
            const attr = this.getAttribute("width");
            return attr ? parseInt(attr, 10) : 0;
        },
        enumerable: true, configurable: true
    });
    Object.defineProperty(HTMLImageElement.prototype, "height", {
        get() {
            const attr = this.getAttribute("height");
            return attr ? parseInt(attr, 10) : 0;
        },
        enumerable: true, configurable: true
    });
    Object.defineProperty(HTMLImageElement.prototype, "naturalWidth", {
        get() { return this.width; },
        enumerable: true, configurable: true
    });
    Object.defineProperty(HTMLImageElement.prototype, "naturalHeight", {
        get() { return this.height; },
        enumerable: true, configurable: true
    });
    Object.defineProperty(HTMLImageElement.prototype, "complete", {
        get() { return true; }, 
        enumerable: true, configurable: true
    });
    HTMLImageElement.prototype.decode = function() { return Promise.resolve(); };
    class HTMLInputElement extends HTMLElement {}
    class HTMLFormElement extends HTMLElement {
        submit() {
            const action = this.action || (globalThis.location ? globalThis.location.href : '');
            const method = (this.method || 'GET').toUpperCase();

            // Serialize form data
            const params = new URLSearchParams();
            const inputs = this.querySelectorAll('input, textarea, select');
            for (let i = 0; i < inputs.length; i++) {
                const el = inputs[i];
                const name = el.name;
                if (!name || el.disabled) continue;

                const type = (el.type || '').toLowerCase();
                if (type === 'submit' || type === 'button' || type === 'image') continue;
                if ((type === 'checkbox' || type === 'radio') && !el.checked) continue;

                params.append(name, el.value || '');
            }

            let finalUrl = action;
            let finalBody = null;

            if (method === 'GET') {
                const url = new URL(action, globalThis.location ? globalThis.location.href : 'about:blank');
                params.forEach((v, k) => url.searchParams.append(k, v));
                finalUrl = url.href;
            } else {
                finalBody = params.toString();
            }

            _bo.__pendingNavigation = {
                url: finalUrl,
                method: method,
                body: finalBody,
                kind: 'assign'
            };
            // Signal the Rust event loop to short-circuit run_until_idle —
            // see crates/js_runtime/src/extensions/nav_ext.rs.
            try { ops.op_set_pending_nav(); } catch (_) {}
        }
        requestSubmit(submitter) {
            this.submit();
        }
    }

    // IDL property ↔ HTML attribute reflection. Scripts that configure form
    // fields via properties (el.name = 'x', form.action = url, form.method =
    // 'POST') expect the read-back to see what they set — which only works if
    // the property setter writes the underlying attribute. Without this,
    // programmatically-built forms look empty to our submit() serializer.
    // Universal primitive — matches HTML spec "reflect" behavior.
    const _reflectStr = (proto, prop, attr = prop, dflt = '') => {
        Object.defineProperty(proto, prop, {
            get() { const v = this.getAttribute(attr); return v == null ? dflt : v; },
            set(v) { this.setAttribute(attr, String(v)); },
            enumerable: true, configurable: true,
        });
    };
    const _reflectBool = (proto, prop, attr = prop) => {
        Object.defineProperty(proto, prop, {
            get() { return this.hasAttribute(attr); },
            set(v) {
                if (v) this.setAttribute(attr, '');
                else this.removeAttribute(attr);
            },
            enumerable: true, configurable: true,
        });
    };
    _reflectStr(HTMLInputElement.prototype, 'name');
    _reflectStr(HTMLInputElement.prototype, 'value');
    _reflectStr(HTMLInputElement.prototype, 'type', 'type', 'text');
    _reflectStr(HTMLInputElement.prototype, 'placeholder');
    _reflectBool(HTMLInputElement.prototype, 'checked');
    _reflectBool(HTMLInputElement.prototype, 'disabled');
    _reflectBool(HTMLInputElement.prototype, 'readOnly', 'readonly');
    _reflectBool(HTMLInputElement.prototype, 'required');
    // input.files: an empty FileList for type=file, null otherwise. No file
    // is ever selected here, but libraries feature-detect on it (jQuery
    // bundles read `$("<input type='file'/>").get(0).files.length`).
    class FileList {
        constructor() { this.length = 0; }
        item(i) { return this[i] || null; }
        *[Symbol.iterator]() { for (let i = 0; i < this.length; i++) yield this[i]; }
    }
    if (!globalThis.FileList) globalThis.FileList = FileList;
    const _inputFiles = new WeakMap();
    Object.defineProperty(HTMLInputElement.prototype, 'files', {
        get() {
            if (String(this.type).toLowerCase() !== 'file') return null;
            let list = _inputFiles.get(this);
            if (!list) { list = new FileList(); _inputFiles.set(this, list); }
            return list;
        },
        set(_v) {},
        enumerable: true, configurable: true,
    });
    _reflectStr(HTMLFormElement.prototype, 'action');
    _reflectStr(HTMLFormElement.prototype, 'method', 'method', 'get');
    _reflectStr(HTMLFormElement.prototype, 'enctype', 'enctype', 'application/x-www-form-urlencoded');
    _reflectStr(HTMLFormElement.prototype, 'target');
    _reflectStr(HTMLFormElement.prototype, 'name');
    _reflectBool(HTMLFormElement.prototype, 'noValidate', 'novalidate');

    // HTMLFormElement.prototype.elements — live HTMLFormControlsCollection
    // of the form's listed elements (HTML spec §6.4.3: button, fieldset,
    // input, object, output, select, textarea). Reddit's verify-page solver
    // calls `form.elements.namedItem('solution').value = token`; without
    // this getter that throws TypeError, the SPA's pendingNavigation is
    // never set, and the page returns iter=0 with the challenge stub.
    Object.defineProperty(HTMLFormElement.prototype, 'elements', {
        get() {
            const form = this;
            const controls = form.querySelectorAll(
                'button, fieldset, input, object, output, select, textarea',
            );
            const len = controls.length;
            const ctor = globalThis.HTMLFormControlsCollection;
            const wrap = ctor && ctor.prototype
                ? Object.create(ctor.prototype)
                : Object.create(null);
            for (let i = 0; i < len; i++) {
                Object.defineProperty(wrap, i, {
                    value: controls[i],
                    writable: false, configurable: true, enumerable: true,
                });
            }
            Object.defineProperty(wrap, 'length', {
                value: len,
                writable: false, configurable: true, enumerable: false,
            });
            Object.defineProperty(wrap, 'item', {
                value: function item(idx) {
                    idx = Math.trunc(+idx);
                    return idx >= 0 && idx < len ? wrap[idx] : null;
                },
                writable: true, configurable: true, enumerable: false,
            });
            Object.defineProperty(wrap, 'namedItem', {
                value: function namedItem(name) {
                    if (typeof name !== 'string' || name === '') return null;
                    const matches = [];
                    for (let i = 0; i < len; i++) {
                        const el = controls[i];
                        if (el.name === name || el.id === name) matches.push(el);
                    }
                    if (matches.length === 0) return null;
                    if (matches.length === 1) return matches[0];
                    // Spec: multiple → RadioNodeList. Returning an array
                    // covers reddit's single-name case + iteration.
                    return matches;
                },
                writable: true, configurable: true, enumerable: false,
            });
            Object.defineProperty(wrap, Symbol.iterator, {
                value: function* () {
                    for (let i = 0; i < len; i++) yield wrap[i];
                },
                writable: true, configurable: true, enumerable: false,
            });
            return wrap;
        },
        configurable: true,
        enumerable: true,
    });

    class HTMLButtonElement extends HTMLElement {}
    class HTMLSelectElement extends HTMLElement {}
    class HTMLTextAreaElement extends HTMLElement {}
    class HTMLCanvasElement extends HTMLElement {}
    Object.defineProperty(HTMLCanvasElement.prototype, "width", {
        get() {
            const attr = this.getAttribute("width");
            return attr ? parseInt(attr, 10) : 300;
        },
        set(v) { this.setAttribute("width", v); },
        enumerable: true, configurable: true
    });
    Object.defineProperty(HTMLCanvasElement.prototype, "height", {
        get() {
            const attr = this.getAttribute("height");
            return attr ? parseInt(attr, 10) : 150;
        },
        set(v) { this.setAttribute("height", v); },
        enumerable: true, configurable: true
    });
    // Canvas backing-surface ids, shared with canvas_bootstrap.js so every
    // canvas method reaches the same surface without an own property.
    const _canvasIds = _bo.canvasIds = new WeakMap();
    HTMLCanvasElement.prototype.toDataURL = function(type, quality) {
        if (!_canvasIds.get(this)) {
            let osName = "Linux", canvasSeed = 0n;
            try {
                if (ops.op_has_stealth_profile && ops.op_has_stealth_profile()) {
                    osName = ops.op_get_profile_value("os_name") || "Linux";
                    canvasSeed = BigInt(ops.op_get_profile_value("canvas_seed") || "0");
                }
            } catch (_e) { /* fall back to defaults */ }
            _canvasIds.set(this, ops.op_canvas_create(this.width, this.height, osName, canvasSeed));
        }
        return ops.op_canvas_to_data_url(_canvasIds.get(this));
    };
    class HTMLScriptElement extends HTMLElement {}
    class HTMLStyleElement extends HTMLElement {}
    class HTMLLinkElement extends HTMLElement {}
    class HTMLMetaElement extends HTMLElement {}
    class HTMLTableElement extends HTMLElement {}
    class HTMLIFrameElement extends HTMLElement {}
    class HTMLVideoElement extends HTMLElement {}
    class HTMLAudioElement extends HTMLElement {}
    class HTMLBodyElement extends HTMLElement {}
    class HTMLHeadElement extends HTMLElement {}
    class HTMLHtmlElement extends HTMLElement {}
    class HTMLUListElement extends HTMLElement {}
    class HTMLOListElement extends HTMLElement {}
    class HTMLLIElement extends HTMLElement {}
    class HTMLTableRowElement extends HTMLElement {}
    class HTMLTableCellElement extends HTMLElement {}
    class HTMLTableSectionElement extends HTMLElement {}
    class HTMLLabelElement extends HTMLElement {}
    class HTMLOptionElement extends HTMLElement {}
    // A template's children belong to its inert `content` fragment, not to
    // the element (HTML §4.12.3). Parsed or innerHTML-set children move there
    // on first access, so `template.content.cloneNode(true)` works.
    const _templateContents = new WeakMap();
    class HTMLTemplateElement extends HTMLElement {
        get content() {
            let frag = _templateContents.get(this);
            if (!frag) {
                frag = _wrapNode(ops.op_dom_create_document_fragment());
                _templateContents.set(this, frag);
            }
            let c;
            while ((c = this.firstChild)) frag.appendChild(c);
            return frag;
        }
        get innerHTML() { return ops.op_dom_get_inner_html(_getNodeId(this.content)); }
        set innerHTML(val) {
            const frag = this.content;
            let c;
            while ((c = frag.firstChild)) frag.removeChild(c);
            ops.op_dom_set_inner_html(_getNodeId(this), String(val));
            this.content;
        }
    }
    class HTMLPreElement extends HTMLElement {}
    class HTMLQuoteElement extends HTMLElement {}

    // Tag → specific HTML*Element prototype map. Anything not listed falls
    // back to HTMLElement.prototype.
    const _tagToProto = {
        div: HTMLDivElement.prototype,
        span: HTMLSpanElement.prototype,
        p: HTMLParagraphElement.prototype,
        h1: HTMLHeadingElement.prototype,
        h2: HTMLHeadingElement.prototype,
        h3: HTMLHeadingElement.prototype,
        h4: HTMLHeadingElement.prototype,
        h5: HTMLHeadingElement.prototype,
        h6: HTMLHeadingElement.prototype,
        a: HTMLAnchorElement.prototype,
        img: HTMLImageElement.prototype,
        input: HTMLInputElement.prototype,
        form: HTMLFormElement.prototype,
        button: HTMLButtonElement.prototype,
        select: HTMLSelectElement.prototype,
        textarea: HTMLTextAreaElement.prototype,
        canvas: HTMLCanvasElement.prototype,
        script: HTMLScriptElement.prototype,
        style: HTMLStyleElement.prototype,
        link: HTMLLinkElement.prototype,
        meta: HTMLMetaElement.prototype,
        table: HTMLTableElement.prototype,
        iframe: HTMLIFrameElement.prototype,
        video: HTMLVideoElement.prototype,
        audio: HTMLAudioElement.prototype,
        body: HTMLBodyElement.prototype,
        head: HTMLHeadElement.prototype,
        html: HTMLHtmlElement.prototype,
        ul: HTMLUListElement.prototype,
        ol: HTMLOListElement.prototype,
        li: HTMLLIElement.prototype,
        tr: HTMLTableRowElement.prototype,
        td: HTMLTableCellElement.prototype,
        th: HTMLTableCellElement.prototype,
        thead: HTMLTableSectionElement.prototype,
        tbody: HTMLTableSectionElement.prototype,
        tfoot: HTMLTableSectionElement.prototype,
        label: HTMLLabelElement.prototype,
        option: HTMLOptionElement.prototype,
        template: HTMLTemplateElement.prototype,
        pre: HTMLPreElement.prototype,
        blockquote: HTMLQuoteElement.prototype,
        q: HTMLQuoteElement.prototype,
    };

    // The remaining HTML element interfaces Chrome exposes, keyed by
    // interface name with the tags that create them. Each is a plain
    // HTMLElement subclass so `instanceof` and the class string match.
    const _moreElementCtors = [];
    for (const [name, ...tags] of [
        ['HTMLBRElement', 'br'], ['HTMLHRElement', 'hr'], ['HTMLDListElement', 'dl'],
        ['HTMLDataElement', 'data'], ['HTMLDataListElement', 'datalist'],
        ['HTMLDetailsElement', 'details'], ['HTMLDialogElement', 'dialog'],
        ['HTMLDirectoryElement', 'dir'], ['HTMLAreaElement', 'area'], ['HTMLBaseElement', 'base'],
        ['HTMLTitleElement', 'title'], ['HTMLTimeElement', 'time'],
        ['HTMLProgressElement', 'progress'], ['HTMLMeterElement', 'meter'],
        ['HTMLOutputElement', 'output'], ['HTMLFieldSetElement', 'fieldset'],
        ['HTMLLegendElement', 'legend'], ['HTMLOptGroupElement', 'optgroup'],
        ['HTMLMapElement', 'map'], ['HTMLModElement', 'ins', 'del'],
        ['HTMLObjectElement', 'object'], ['HTMLEmbedElement', 'embed'],
        ['HTMLParamElement', 'param'], ['HTMLPictureElement', 'picture'],
        ['HTMLSourceElement', 'source'], ['HTMLTrackElement', 'track'],
        ['HTMLSlotElement', 'slot'], ['HTMLMenuElement', 'menu'],
        ['HTMLTableCaptionElement', 'caption'], ['HTMLTableColElement', 'col', 'colgroup'],
        ['HTMLFontElement', 'font'], ['HTMLFrameElement', 'frame'],
        ['HTMLFrameSetElement', 'frameset'], ['HTMLMarqueeElement', 'marquee'],
    ]) {
        const C = ({ [name]: class extends HTMLElement {} })[name];
        Object.defineProperty(C.prototype, Symbol.toStringTag, { value: name, configurable: true });
        for (const t of tags) _tagToProto[t] = C.prototype;
        _moreElementCtors.push(C);
    }

    // Adjust an Element instance's prototype to the tag-specific subclass
    // so `el instanceof HTMLDivElement` works as in real Chrome.
    function _retargetElementProto(el) {
        try {
            const tag = ops.op_dom_get_tag_name(_getNodeId(el)).toLowerCase();
            const proto = _tagToProto[tag] || HTMLElement.prototype;
            Object.setPrototypeOf(el, proto);
        } catch {}
    }

    // Text and Comment share CharacterData, as in Chrome: the data accessors
    // and the offset-based editing methods live on its prototype.
    function _checkCharDataOffset(node, method, offset) {
        const len = node.data.length;
        if (offset > len) {
            throw new DOMException(`Failed to execute '${method}' on 'CharacterData': The offset ${offset} is greater than the node's length (${len}).`, "IndexSizeError");
        }
    }
    class CharacterData extends Node {
        get data() { return ops.op_dom_get_text_content(_getNodeId(this)); }
        set data(val) { ops.op_dom_set_text_content(_getNodeId(this), String(val)); }
        get length() { return this.data.length; }
        substringData(offset, count) {
            offset = offset >>> 0; count = count >>> 0;
            _checkCharDataOffset(this, 'substringData', offset);
            return this.data.substr(offset, count);
        }
        appendData(data) { this.data = this.data + String(data); }
        insertData(offset, data) {
            offset = offset >>> 0;
            _checkCharDataOffset(this, 'insertData', offset);
            const d = this.data;
            this.data = d.slice(0, offset) + String(data) + d.slice(offset);
        }
        deleteData(offset, count) {
            offset = offset >>> 0; count = count >>> 0;
            _checkCharDataOffset(this, 'deleteData', offset);
            const d = this.data;
            this.data = d.slice(0, offset) + d.slice(offset + count);
        }
        replaceData(offset, count, data) {
            offset = offset >>> 0; count = count >>> 0;
            _checkCharDataOffset(this, 'replaceData', offset);
            const d = this.data;
            this.data = d.slice(0, offset) + String(data) + d.slice(offset + count);
        }
    }

    class Text extends CharacterData {
        get wholeText() { return this.data; }
    }

    class Comment extends CharacterData {}

    // ParentNode queries for fragments and shadow roots. Turnstile renders its widget
    // into a closed shadow root and finds it again with these.
    class DocumentFragment extends Node {
        querySelector(sel) {
            const id = ops.op_dom_query_selector(_getNodeId(this), sel);
            return id !== null ? _wrapNode(id) : null;
        }
        querySelectorAll(sel) {
            return new NodeList(ops.op_dom_query_selector_all(_getNodeId(this), sel));
        }
        getElementById(id) {
            return this.querySelector("#" + CSS.escape(String(id)));
        }
    }
    // attachShadow returns one of these, so `root instanceof ShadowRoot` holds as in
    // Chrome; Turnstile drops a widget whose root fails that check.
    class ShadowRoot extends DocumentFragment {}

    let _currentScript = null;
    function _setCurrentScript(el) { _currentScript = el; }
    // A script element runs at most once (HTML "already started"): moving an
    // executed <script> to another parent, or re-appending it, must not run
    // it again. Keyed by node id; parser scripts are marked as Rust runs them.
    const _startedScripts = new Set();
    function _markScriptStarted(el) {
        const id = typeof el === 'number' ? el : _getNodeId(el);
        if (_startedScripts.has(id)) return false;
        _startedScripts.add(id);
        return true;
    }

    class HTMLAllCollection {
        constructor(doc) {
            this._doc = doc;
        }
        get length() { return this._doc.querySelectorAll("*").length; }
        item(i) { return this._doc.querySelectorAll("*")[i] || null; }
        namedItem(n) {
            return this._doc.getElementById(n) || 
                   this._doc.querySelector(`[name="${CSS.escape(n)}"]`) || 
                   null;
        }
        [Symbol.iterator]() {
            const nodes = this._doc.querySelectorAll("*");
            let i = 0;
            return {
                next() {
                    return i < nodes.length ? { value: nodes[i++], done: false } : { value: undefined, done: true };
                },
                [Symbol.iterator]() { return this; }
            };
        }
    }

    const _allCollections = new WeakMap();
    const _pointInViewport = (x, y) => {
        x = +x; y = +y;
        const w = globalThis.innerWidth || 0;
        const h = globalThis.innerHeight || 0;
        return x >= 0 && y >= 0 && x < w && y < h;
    };
    // The Document node a Document method acts on: its own node, so a
    // DOMParser document (or `document.getElementsByTagName.call(doc, …)`,
    // as DOMPurify does) searches that document rather than the page's.
    function _docNodeId(doc) {
        const id = _nodeIds.get(doc);
        return id === undefined ? ops.op_dom_document_node() : id;
    }
    // Detached nodes a secondary document created, for their ownerDocument.
    const _createdIn = new WeakMap();
    function _ownedBy(doc, node) {
        if (node && doc !== _document && _nodeIds.has(doc)) _createdIn.set(node, doc);
        return node;
    }
    class Document extends Node {
        constructor(nodeId) {
            // Forward the document node id to Node so _getNodeId returns
            // the real Rust-side Document. Without this, document.nodeType
            // resolved to 0 (the "no such node" sentinel), which broke
            // anything walking parentNode→isConnected. Phase 7 follow-up.
            super(nodeId);
            // Capture initial base URL from ops or a global hint
            if (nodeId === ops.op_dom_document_node()) {
                _boBridge._baseUrl = ops.op_dom_get_base_url && ops.op_dom_get_base_url();
            }
        }
        get all() {
            let all = _allCollections.get(this);
            if (!all) { all = new HTMLAllCollection(this); _allCollections.set(this, all); }
            return all;
        }
        get scripts() { return this.getElementsByTagName("script"); }
        get currentScript() { return _currentScript; }
        get visibilityState() { return "visible"; }
        get hidden() { return false; }
        get webkitVisibilityState() { return "visible"; }
        get webkitHidden() { return false; }
        get fullscreenEnabled() { return true; }
        get webkitFullscreenEnabled() { return true; }
        get webkitIsFullScreen() { return false; }

        get documentElement() {
            const els = ops.op_dom_get_child_elements(_docNodeId(this));
            return els.length > 0 ? _wrapNode(els[0]) : null;
        }
        get head() { return this.querySelector("head"); }
        get body() { return this.querySelector("body"); }
        get title() {
            // Strip and collapse ASCII whitespace, as the spec's title getter does.
            const el = this.querySelector("title");
            return el ? el.textContent.replace(/[\t\n\f\r ]+/g, " ").replace(/^ | $/g, "") : "";
        }
        set title(val) {
            let el = this.querySelector("title");
            if (!el && this.head) {
                el = this.createElement("title");
                this.head.appendChild(el);
            }
            if (el) { el.textContent = val; }
        }
        getElementById(id) {
            if (_docNodeId(this) !== ops.op_dom_document_node()) {
                return this.querySelector("#" + CSS.escape(String(id)));
            }
            const nodeId = ops.op_dom_get_element_by_id(id);
            return nodeId !== null ? _wrapNode(nodeId) : null;
        }
        getElementsByTagName(tag) {
            return new HTMLCollection(ops.op_dom_get_elements_by_tag_name(_docNodeId(this), tag));
        }
        getElementsByClassName(cls) {
            return new HTMLCollection(ops.op_dom_get_elements_by_class_name(_docNodeId(this), cls));
        }
        getElementsByName(name) {
            const v = String(name).replace(/[\\"]/g, '\\$&');
            return new NodeList(ops.op_dom_query_selector_all(_docNodeId(this), '[name="' + v + '"]'));
        }
        querySelector(sel) {
            const id = ops.op_dom_query_selector(_docNodeId(this), sel);
            return id !== null ? _wrapNode(id) : null;
        }
        querySelectorAll(sel) {
            return new NodeList(ops.op_dom_query_selector_all(_docNodeId(this), sel));
        }
        createElement(tag) {
            const el = _wrapNode(ops.op_dom_create_element(tag));
            if (tag.toLowerCase() === "script") {
                let _src = "";
                // Capture the real descriptor to avoid infinite recursion
                const proto = Object.getPrototypeOf(el);
                const origSrc = Object.getOwnPropertyDescriptor(proto, 'src');

                Object.defineProperty(el, "src", {
                    get: () => _src,
                    set: (v) => {
                        _src = v;
                        if (v.includes("akam") || v.includes("ips.js") || v.includes("kpsdk")) {
                            ops.op_engine_debug(`[DOM] dynamic script: ${v}`);
                        }
                        if (origSrc && origSrc.set) {
                            origSrc.set.call(el, v);
                        } else {
                            el.setAttribute("src", v);
                        }
                    },
                    configurable: true,
                });
            }
            return _ownedBy(this, el);
        }
        createElementNS(ns, tag) {
            // For now, treat namespaced elements same as regular ones.
            return this.createElement(tag);
        }
        createTextNode(text) {
            return _ownedBy(this, _wrapNode(ops.op_dom_create_text_node(text)));
        }
        createDocumentFragment() {
            return _ownedBy(this, _wrapNode(ops.op_dom_create_document_fragment()));
        }
        createComment(text) {
            return _ownedBy(this, _wrapNode(ops.op_dom_create_comment(String(text))));
        }
        createEvent(type) {
            // Legacy event factory
            return new Event(type);
        }
        createRange() {
            return new Range();
        }
        createTreeWalker(root, whatToShow, filter) {
            return { currentNode: root, nextNode() { return null; }, previousNode() { return null; } };
        }
        createNodeIterator(root, whatToShow, filter) {
            return { nextNode() { return null; }, previousNode() { return null; } };
        }
        importNode(node, deep) { return node.cloneNode(deep); }
        adoptNode(node) {
            // Detach from current parent, adopt into this document
            if (node.parentNode) node.parentNode.removeChild(node);
            return node;
        }
        createAttribute(name) {
            return { name, value: "", specified: true };
        }
        // document.open/close — reset and finalize document stream
        open() { return this; }
        close() {}
        write(html) {
            // Document.write in Chrome synchronously executes any <script> tags
            // it inserts. Since op_dom_document_write returns the IDs of the
            // newly created nodes, we wrap them and trigger our insertion logic.
            const newIds = ops.op_dom_document_write(String(html));
            if (Array.isArray(newIds)) {
                for (const id of newIds) {
                    const node = _wrapNode(id);
                    if (node) _onNodeInserted(node, true); // Always sync for document.write
                }
            }
        }
        writeln(html) {
            this.write(html + "\n");
        }
        // Selection and editing
        execCommand(command, showUI, value) { return false; }
        queryCommandSupported(command) { return false; }
        queryCommandEnabled(command) { return false; }
        getSelection() { return globalThis.getSelection ? globalThis.getSelection() : null; }
        // Point-based queries. Per spec, a point OUTSIDE the viewport
        // (negative, or >= innerWidth/innerHeight) returns null / []. Real
        // Chrome returns null for elementFromPoint(-1,-1) and (99999,99999);
        // the previous unconditional `return this.body` differed from
        // real Chrome's layout behaviour for out-of-bounds points.
        // We lack full layout, so an in-viewport
        // point still approximates the topmost element with body (falling back
        // to documentElement) — but the viewport-bounds null result, which is
        // the detectable behaviour, is now spec-correct.
        elementFromPoint(x, y) {
            if (!_pointInViewport(x, y)) return null;
            return this.body || this.documentElement || null;
        }
        elementsFromPoint(x, y) {
            if (!_pointInViewport(x, y)) return [];
            return this.body ? [this.body] : [];
        }
        caretPositionFromPoint(x, y) { return null; }
        hasFocus() { return true; }  // Anti-bot: must return true
        get readyState() { 
            return _bo.__documentReadyState || "complete";
        }
        get URL() { return globalThis.location?.href || "about:blank"; }
        get documentURI() { return this.URL; }
        get domain() { return globalThis.location?.hostname || ""; }
        get location() { return globalThis.location; }
        set location(val) { if (globalThis.location) globalThis.location.href = val; }
        get referrer() { return ""; }
        get hidden() { return false; }
        get visibilityState() { return "visible"; }
        get cookie() {
            // Unified cookie jar: returns the mirror of net::cookies for this origin.
            // The mirror is refreshed synchronously on every page navigation and after
            // each fetch() response via _syncCookiesFromNet().
            if (!_bo.__jsCookies) _bo.__jsCookies = {};
            return Object.entries(_bo.__jsCookies)
                .map(([k, v]) => `${k}=${v}`)
                .join("; ");
        }
        set cookie(val) {
            // Parse "name=value; path=/; ..." — update local mirror AND push to net::cookies.
            if (!_bo.__jsCookies) _bo.__jsCookies = {};
            const parts = String(val).split(";");
            const [name, ...rest] = (parts[0] || "").split("=");
            const key = name.trim();
            const value = rest.join("=").trim();
            if (!key) return;
            // Check for max-age=0 or expires in the past (delete cookie)
            const lower = String(val).toLowerCase();
            if (lower.includes("max-age=0") || lower.includes("max-age=-")) {
                delete _bo.__jsCookies[key];
            } else {
                _bo.__jsCookies[key] = value;
            }
            // Fire-and-forget propagation to the net layer.
            try {
                let url = globalThis.location?.href;
                if (!url || url === "about:blank" || url === "javascript:;" || url === "") {
                    url = _boBridge._baseUrl;
                }
                if (url) {
                    // Persist into the Rust
                    // jar SYNCHRONOUSLY. The async op_cookie_set was
                    // fire-and-forget, so a cookie set in the last microtasks
                    // before location.reload() (e.g. a challenge token) was
                    // lost — the reload re-fetched the stub. op_cookie_set_sync
                    // writes immediately (try_lock) with an async fallback.
                    if (ops.op_cookie_set_sync) {
                        ops.op_cookie_set_sync(url, String(val));
                    } else if (ops.op_cookie_set) {
                        ops.op_cookie_set(url, String(val));
                    }
                }
            } catch (e) { /* ignore */ }
        }
        // HTML legacy default per HTML Standard §2.4 — Chrome reports
        // "windows-1252" for HTML documents without an explicit
        // `<meta charset>` declaration. Verified against a real browser
        // (which reports "windows-1252").
        get characterSet() { return "windows-1252"; }
        get charset() { return "windows-1252"; }
        get contentType() { return "text/html"; }
        get compatMode() { return "CSS1Compat"; }
        // document.implementation — the DOMImplementation API. fpCollect and
        // several bot tests call createHTMLDocument() to verify the surface.
        get implementation() {
            return {
                createHTMLDocument(title) {
                    // A real, separate Document: sanitizers parse untrusted
                    // markup into it and read `body` back.
                    const t = title === undefined ? "" : "<title>" + String(title).replace(/[&<]/g, c => c === "&" ? "&amp;" : "&lt;") + "</title>";
                    return _wrapNode(ops.op_dom_create_document("<!DOCTYPE html><html><head>" + t + "</head><body></body></html>", true));
                },
                createDocument(ns, qualifiedName, doctype) {
                    const doc = _wrapNode(ops.op_dom_create_document("", false));
                    if (qualifiedName) doc.appendChild(doc.createElementNS(ns, qualifiedName));
                    return doc;
                },
                createDocumentType(qualifiedName, publicId, systemId) {
                    return { name: qualifiedName, publicId, systemId };
                },
                hasFeature() { return true; },
            };
        }
        get doctype() { return null; }
        get defaultView() { return globalThis; }
        get activeElement() { return this.body; }
        get scripts() { return this.getElementsByTagName("script"); }
        get forms() { return this.getElementsByTagName("form"); }
        get images() { return this.getElementsByTagName("img"); }
        get links() { return this.getElementsByTagName("a"); }
        get embeds() { return this.getElementsByTagName("embed"); }
        get anchors() { return this.querySelectorAll("a[name]"); }
        get styleSheets() {
            const count = ops.op_dom_get_stylesheet_count();
            const sheets = [];
            for (let i = 0; i < count; i++) {
                sheets.push(new CSSStyleSheet(i));
            }
            return sheets;
        }
        get fullscreenElement() { return null; }
        get pointerLockElement() { return null; }
        exitFullscreen() { return Promise.resolve(); }
        exitPointerLock() {}
    }

    // --- CSSOM ---
    class CSSStyleSheet {
        constructor(index) { this._index = index; }
        get type() { return "text/css"; }
        get disabled() { return false; }
        get ownerNode() { return null; }
        get parentStyleSheet() { return null; }
        get title() { return null; }
        get media() { return { length: 0, mediaText: "" }; }
        get cssRules() {
            const raw = ops.op_dom_get_stylesheet_rules(this._index);
            return raw.map(r => new CSSStyleRule(r));
        }
        get rules() { return this.cssRules; }
        insertRule(_rule, _index) { return 0; }
        deleteRule(_index) {}
    }

    class CSSStyleRule {
        constructor({ selector_text, css_text, rule_type }) {
            this.selectorText = selector_text;
            this.cssText = css_text;
            this.type = rule_type;
            // Parse declarations into style-like object
            const styleObj = {};
            const declMatch = css_text.match(/\{([^}]*)\}/);
            if (declMatch) {
                for (const part of declMatch[1].split(";")) {
                    const [prop, ...vals] = part.split(":");
                    if (prop && vals.length) {
                        const p = prop.trim();
                        const v = vals.join(":").trim();
                        styleObj[p] = v;
                        // Also set camelCase version
                        const camel = p.replace(/-([a-z])/g, (_, c) => c.toUpperCase());
                        if (camel !== p) styleObj[camel] = v;
                    }
                }
            }
            this.style = styleObj;
        }
    }

    // --- Range (minimal) ---
    class Range {
        constructor() {
            this.startContainer = null; this.startOffset = 0;
            this.endContainer = null; this.endOffset = 0;
            this.collapsed = true; this.commonAncestorContainer = null;
        }
        setStart(node, offset) { this.startContainer = node; this.startOffset = offset; this.collapsed = false; }
        setEnd(node, offset) { this.endContainer = node; this.endOffset = offset; }
        collapse(toStart) { this.collapsed = true; }
        cloneRange() { return new Range(); }
        getBoundingClientRect() { return new DOMRect(); }
        getClientRects() { return []; }
        createContextualFragment(html) {
            const div = _document.createElement("div");
            div.innerHTML = html;
            const frag = _document.createDocumentFragment();
            while (div.firstChild) frag.appendChild(div.firstChild);
            return frag;
        }
        toString() { return ""; }
    }

    // --- Selection (minimal) ---
    class Selection {
        get anchorNode() { return null; }
        get anchorOffset() { return 0; }
        get focusNode() { return null; }
        get focusOffset() { return 0; }
        get isCollapsed() { return true; }
        get rangeCount() { return 0; }
        getRangeAt(i) { return new Range(); }
        addRange(range) {}
        removeRange(range) {}
        removeAllRanges() {}
        collapse(node, offset) {}
        toString() { return ""; }
    }
    const _selection = new Selection();

    // Create the global document
    // As in Chrome: Document carries the members, HTMLDocument is an empty
    // subinterface, and the page's document is an HTMLDocument.
    class HTMLDocument extends Document {}
    const _document = new Document(ops.op_dom_document_node());
    Object.setPrototypeOf(_document, HTMLDocument.prototype);
    _nodeCache.set(ops.op_dom_document_node(), new WeakRef(_document));

    // Set globals
    // Symbol.toStringTag on every DOM class — some scripts
    // check Object.prototype.toString.call(node) and expect the Chrome
    // WebIDL brand name like "[object HTMLDivElement]". Without these
    // tags every node shows as "[object Object]", which differs from
    // real Chrome.
    const _tag = (cls, name) => {
        try {
            Object.defineProperty(cls.prototype, Symbol.toStringTag, {
                value: name, configurable: true,
            });
        } catch {}
    };
    _tag(EventTarget, "EventTarget");
    _tag(Node, "Node");
    _tag(Element, "Element");
    _tag(HTMLElement, "HTMLElement");
    _tag(HTMLDivElement, "HTMLDivElement");
    _tag(HTMLSpanElement, "HTMLSpanElement");
    _tag(HTMLParagraphElement, "HTMLParagraphElement");
    _tag(HTMLHeadingElement, "HTMLHeadingElement");
    _tag(HTMLAnchorElement, "HTMLAnchorElement");
    _tag(HTMLImageElement, "HTMLImageElement");
    _tag(HTMLInputElement, "HTMLInputElement");
    _tag(HTMLFormElement, "HTMLFormElement");
    _tag(HTMLButtonElement, "HTMLButtonElement");
    _tag(HTMLSelectElement, "HTMLSelectElement");
    _tag(HTMLTextAreaElement, "HTMLTextAreaElement");
    _tag(HTMLCanvasElement, "HTMLCanvasElement");
    _tag(HTMLScriptElement, "HTMLScriptElement");
    _tag(HTMLStyleElement, "HTMLStyleElement");
    _tag(HTMLLinkElement, "HTMLLinkElement");
    _tag(HTMLMetaElement, "HTMLMetaElement");
    _tag(HTMLTableElement, "HTMLTableElement");
    _tag(HTMLIFrameElement, "HTMLIFrameElement");
    _tag(HTMLVideoElement, "HTMLVideoElement");
    _tag(HTMLAudioElement, "HTMLAudioElement");
    _tag(HTMLBodyElement, "HTMLBodyElement");
    _tag(HTMLHeadElement, "HTMLHeadElement");
    _tag(HTMLHtmlElement, "HTMLHtmlElement");
    _tag(HTMLUListElement, "HTMLUListElement");
    _tag(HTMLOListElement, "HTMLOListElement");
    _tag(HTMLLIElement, "HTMLLIElement");
    _tag(HTMLTableRowElement, "HTMLTableRowElement");
    _tag(HTMLTableCellElement, "HTMLTableCellElement");
    _tag(HTMLTableSectionElement, "HTMLTableSectionElement");
    _tag(HTMLLabelElement, "HTMLLabelElement");
    _tag(HTMLOptionElement, "HTMLOptionElement");
    _tag(HTMLTemplateElement, "HTMLTemplateElement");
    _tag(HTMLPreElement, "HTMLPreElement");
    _tag(HTMLQuoteElement, "HTMLQuoteElement");
    _tag(CharacterData, "CharacterData");
    _tag(Text, "Text");
    _tag(Comment, "Comment");
    _tag(DocumentFragment, "DocumentFragment");
    _tag(ShadowRoot, "ShadowRoot");
    _tag(Document, "Document");
    _tag(HTMLDocument, "HTMLDocument");
    _tag(NodeList, "NodeList");
    _tag(HTMLCollection, "HTMLCollection");
    _tag(DOMTokenList, "DOMTokenList");

    // documentElement (HTMLHtmlElement) and body (HTMLBodyElement) layout
    // dimensions in standards mode are viewport-clipped, NOT full document.
    // Default Element getters return offsetWidth/Height = full document
    // (e.g. 1914 × 28638 on some sites) which differs from real Chrome.
    // Real Chrome returns innerWidth × innerHeight (1440 × 789 on a typical
    // macOS 1440x900 viewport).
    {
        const _viewportW = () => (globalThis.innerWidth | 0) || 1440;
        const _viewportH = () => (globalThis.innerHeight | 0) || 789;
        Object.defineProperty(HTMLHtmlElement.prototype, 'clientWidth',  { get() { return _viewportW(); }, configurable: true });
        Object.defineProperty(HTMLHtmlElement.prototype, 'clientHeight', { get() { return _viewportH(); }, configurable: true });
        // documentElement.scrollWidth/Height are still full content size,
        // so leave the inherited offset-based getters in place for those.
    }

    // ---- DOM completeness ----------------------------------------------
    // Members Chrome exposes on Node / Element / HTMLElement / Document that
    // pages read and write. Each is added only where nothing on the chain
    // already defines it, so the specific implementations above win.
    {
        const _HTML_NS = 'http://www.w3.org/1999/xhtml';
        const _SVG_NS = 'http://www.w3.org/2000/svg';
        const _MATH_NS = 'http://www.w3.org/1998/Math/MathML';
        const _def = (proto, prop, desc) => {
            if (prop in proto) return;
            Object.defineProperty(proto, prop, { enumerable: true, configurable: true, ...desc });
        };
        const _getter = (proto, prop, get, set) => _def(proto, prop, set ? { get, set } : { get });
        const _method = (proto, prop, fn) => _def(proto, prop, { value: fn, writable: true });
        const _attrStr = (proto, prop, attr) => _getter(proto, prop,
            { [prop]() { const v = this.getAttribute(attr); return v == null ? '' : v; } }[prop],
            { [prop](v) { this.setAttribute(attr, String(v)); } }[prop]);
        const _attrBool = (proto, prop, attr) => _getter(proto, prop,
            { [prop]() { return this.hasAttribute(attr); } }[prop],
            { [prop](v) { if (v) this.setAttribute(attr, ''); else this.removeAttribute(attr); } }[prop]);
        const _enumAttr = (el, attr, allowed, missing, invalid) => {
            const v = el.getAttribute(attr);
            if (v == null) return missing;
            const l = v.toLowerCase();
            return allowed.includes(l) ? l : invalid;
        };
        const _N = Node.prototype, _E = Element.prototype, _H = HTMLElement.prototype, _D = Document.prototype;

        // Node: type and document-position constants, namespace lookups.
        const _NODE_CONSTS = {
            ELEMENT_NODE: 1, ATTRIBUTE_NODE: 2, TEXT_NODE: 3, CDATA_SECTION_NODE: 4,
            ENTITY_REFERENCE_NODE: 5, ENTITY_NODE: 6, PROCESSING_INSTRUCTION_NODE: 7,
            COMMENT_NODE: 8, DOCUMENT_NODE: 9, DOCUMENT_TYPE_NODE: 10,
            DOCUMENT_FRAGMENT_NODE: 11, NOTATION_NODE: 12,
            DOCUMENT_POSITION_DISCONNECTED: 1, DOCUMENT_POSITION_PRECEDING: 2,
            DOCUMENT_POSITION_FOLLOWING: 4, DOCUMENT_POSITION_CONTAINS: 8,
            DOCUMENT_POSITION_CONTAINED_BY: 16, DOCUMENT_POSITION_IMPLEMENTATION_SPECIFIC: 32,
        };
        for (const k of Object.keys(_NODE_CONSTS)) {
            const d = { value: _NODE_CONSTS[k], writable: false, enumerable: true, configurable: false };
            try { Object.defineProperty(Node, k, d); } catch (_) {}
            try { Object.defineProperty(_N, k, d); } catch (_) {}
        }
        _method(_N, 'lookupNamespaceURI', { lookupNamespaceURI(prefix) { return prefix == null || prefix === '' ? (this.namespaceURI || _HTML_NS) : null; } }.lookupNamespaceURI);
        _method(_N, 'lookupPrefix', { lookupPrefix() { return null; } }.lookupPrefix);
        _method(_N, 'isDefaultNamespace', { isDefaultNamespace(ns) { return (ns || null) === (this.namespaceURI || _HTML_NS); } }.isDefaultNamespace);

        // Element
        const _nsOf = (el) => {
            let n = el;
            while (n && n.nodeType === 1) {
                const t = n.localName;
                if (t === 'svg') return _SVG_NS;
                if (t === 'math') return _MATH_NS;
                if (t === 'foreignobject' && n !== el) return _HTML_NS;
                n = n.parentNode;
            }
            return _HTML_NS;
        };
        _getter(_E, 'namespaceURI', { namespaceURI() { return _nsOf(this); } }.namespaceURI);
        _getter(_E, 'prefix', { prefix() { return null; } }.prefix);
        _attrStr(_E, 'slot', 'slot');
        _getter(_E, 'role', { role() { return this.getAttribute('role'); } }.role,
            { role(v) { if (v == null) this.removeAttribute('role'); else this.setAttribute('role', String(v)); } }.role);
        _getter(_E, 'clientTop', { clientTop() { return 0; } }.clientTop);
        _getter(_E, 'clientLeft', { clientLeft() { return 0; } }.clientLeft);
        _getter(_E, 'assignedSlot', { assignedSlot() { return null; } }.assignedSlot);
        _method(_E, 'getAttributeNames', { getAttributeNames() { return ops.op_dom_get_attribute_names(_getNodeId(this)).slice(); } }.getAttributeNames);
        _method(_E, 'hasAttributes', { hasAttributes() { return ops.op_dom_get_attribute_names(_getNodeId(this)).length > 0; } }.hasAttributes);
        const _local = (q) => { q = String(q); const i = q.indexOf(':'); return i < 0 ? q : q.slice(i + 1); };
        _method(_E, 'getAttributeNS', { getAttributeNS(ns, name) { return this.getAttribute(ns ? name : _local(name)); } }.getAttributeNS);
        _method(_E, 'setAttributeNS', { setAttributeNS(ns, qname, value) { this.setAttribute(String(qname), String(value)); } }.setAttributeNS);
        _method(_E, 'removeAttributeNS', { removeAttributeNS(ns, name) { this.removeAttribute(String(name)); } }.removeAttributeNS);
        _method(_E, 'hasAttributeNS', { hasAttributeNS(ns, name) { return this.hasAttribute(String(name)); } }.hasAttributeNS);
        _method(_E, 'getAttributeNode', { getAttributeNode(name) { return this.attributes.getNamedItem(String(name).toLowerCase()); } }.getAttributeNode);
        _method(_E, 'getAttributeNodeNS', { getAttributeNodeNS(ns, name) { return this.attributes.getNamedItem(String(name)); } }.getAttributeNodeNS);
        _method(_E, 'setAttributeNode', { setAttributeNode(attr) {
            const old = this.getAttributeNode(attr.name);
            this.setAttribute(attr.name, attr.value);
            return old;
        } }.setAttributeNode);
        _method(_E, 'setAttributeNodeNS', { setAttributeNodeNS(attr) { return this.setAttributeNode(attr); } }.setAttributeNodeNS);
        _method(_E, 'removeAttributeNode', { removeAttributeNode(attr) { this.removeAttribute(attr.name); return attr; } }.removeAttributeNode);
        _method(_E, 'getElementsByTagNameNS', { getElementsByTagNameNS(ns, name) { return this.getElementsByTagName(name); } }.getElementsByTagNameNS);
        _method(_E, 'webkitMatchesSelector', { webkitMatchesSelector(sel) { return this.matches(sel); } }.webkitMatchesSelector);
        _method(_E, 'scroll', { scroll(...a) { return this.scrollTo(...a); } }.scroll);
        _method(_E, 'scrollIntoViewIfNeeded', { scrollIntoViewIfNeeded() {} }.scrollIntoViewIfNeeded);
        const _captures = new WeakMap();
        _method(_E, 'setPointerCapture', { setPointerCapture(id) { _captures.set(this, id); } }.setPointerCapture);
        _method(_E, 'releasePointerCapture', { releasePointerCapture() { _captures.delete(this); } }.releasePointerCapture);
        _method(_E, 'hasPointerCapture', { hasPointerCapture(id) { return _captures.get(this) === id; } }.hasPointerCapture);
        const _fsDenied = () => Promise.reject(new TypeError('Permissions check failed'));
        _method(_E, 'requestFullscreen', { requestFullscreen() { return _fsDenied(); } }.requestFullscreen);
        _method(_E, 'webkitRequestFullscreen', { webkitRequestFullscreen() {} }.webkitRequestFullscreen);
        _method(_E, 'webkitRequestFullScreen', { webkitRequestFullScreen() {} }.webkitRequestFullScreen);
        _method(_E, 'requestPointerLock', { requestPointerLock() { return Promise.reject(new DOMException('The root document of this element is not valid for pointer lock.', 'WrongDocumentError')); } }.requestPointerLock);
        _method(_E, 'getHTML', { getHTML() { return this.innerHTML; } }.getHTML);
        _method(_E, 'setHTMLUnsafe', { setHTMLUnsafe(html) { this.innerHTML = String(html); } }.setHTMLUnsafe);

        // HTMLElement: reflected attributes
        for (const [p, a] of [['title', 'title'], ['lang', 'lang'], ['accessKey', 'accesskey'],
            ['autocapitalize', 'autocapitalize'], ['inputMode', 'inputmode'],
            ['enterKeyHint', 'enterkeyhint'], ['nonce', 'nonce'], ['virtualKeyboardPolicy', 'virtualkeyboardpolicy']]) {
            _attrStr(_H, p, a);
        }
        for (const [p, a] of [['hidden', 'hidden'], ['inert', 'inert'], ['autofocus', 'autofocus']]) {
            _attrBool(_H, p, a);
        }
        _getter(_H, 'dir', { dir() { return _enumAttr(this, 'dir', ['ltr', 'rtl', 'auto'], '', ''); } }.dir,
            { dir(v) { this.setAttribute('dir', String(v)); } }.dir);
        _getter(_H, 'popover', { popover() {
            const v = this.getAttribute('popover');
            if (v == null) return null;
            const l = v.toLowerCase();
            return l === 'manual' || l === 'hint' ? l : 'auto';
        } }.popover, { popover(v) { if (v == null) this.removeAttribute('popover'); else this.setAttribute('popover', String(v)); } }.popover);
        _getter(_H, 'draggable', { draggable() {
            const v = (this.getAttribute('draggable') || '').toLowerCase();
            if (v === 'true') return true;
            if (v === 'false') return false;
            const t = this.localName;
            return (t === 'img') || (t === 'a' && this.hasAttribute('href'));
        } }.draggable, { draggable(v) { this.setAttribute('draggable', v ? 'true' : 'false'); } }.draggable);
        _getter(_H, 'spellcheck', { spellcheck() {
            for (let n = this; n && n.nodeType === 1; n = n.parentNode) {
                const v = n.getAttribute('spellcheck');
                if (v != null) return v.toLowerCase() !== 'false';
            }
            return true;
        } }.spellcheck, { spellcheck(v) { this.setAttribute('spellcheck', v ? 'true' : 'false'); } }.spellcheck);
        _getter(_H, 'translate', { translate() {
            for (let n = this; n && n.nodeType === 1; n = n.parentNode) {
                const v = n.getAttribute('translate');
                if (v != null) return v.toLowerCase() !== 'no';
            }
            return true;
        } }.translate, { translate(v) { this.setAttribute('translate', v ? 'yes' : 'no'); } }.translate);
        _getter(_H, 'autocorrect', { autocorrect() { return (this.getAttribute('autocorrect') || 'on').toLowerCase() !== 'off'; } }.autocorrect,
            { autocorrect(v) { this.setAttribute('autocorrect', v ? 'on' : 'off'); } }.autocorrect);
        _getter(_H, 'writingSuggestions', { writingSuggestions() { return (this.getAttribute('writingsuggestions') || '').toLowerCase() === 'false' ? 'false' : 'true'; } }.writingSuggestions,
            { writingSuggestions(v) { this.setAttribute('writingsuggestions', String(v)); } }.writingSuggestions);
        const _FOCUSABLE = new Set(['button', 'input', 'select', 'textarea', 'iframe', 'object', 'embed', 'summary']);
        _getter(_H, 'tabIndex', { tabIndex() {
            const v = this.getAttribute('tabindex');
            if (v != null && /^\s*[-+]?\d+/.test(v)) return parseInt(v, 10);
            const t = this.localName;
            if (_FOCUSABLE.has(t) || ((t === 'a' || t === 'area') && this.hasAttribute('href'))) return 0;
            return this.isContentEditable ? 0 : -1;
        } }.tabIndex, { tabIndex(v) { this.setAttribute('tabindex', String(v | 0)); } }.tabIndex);
        _getter(_H, 'contentEditable', { contentEditable() {
            const v = this.getAttribute('contenteditable');
            if (v == null) return 'inherit';
            const l = v.toLowerCase();
            if (l === '' || l === 'true') return 'true';
            if (l === 'false' || l === 'plaintext-only') return l;
            return 'inherit';
        } }.contentEditable, { contentEditable(v) {
            const l = String(v).toLowerCase();
            if (l === 'inherit') this.removeAttribute('contenteditable');
            else if (l === 'true' || l === 'false' || l === 'plaintext-only') this.setAttribute('contenteditable', l);
            else throw new DOMException(`Failed to set the 'contentEditable' property on 'HTMLElement': The value provided ('${v}') is not one of 'true', 'false', 'plaintext-only', or 'inherit'.`, 'SyntaxError');
        } }.contentEditable);
        _getter(_H, 'isContentEditable', { isContentEditable() {
            for (let n = this; n && n.nodeType === 1; n = n.parentNode) {
                const v = n.getAttribute('contenteditable');
                if (v != null) {
                    const l = v.toLowerCase();
                    if (l === '' || l === 'true' || l === 'plaintext-only') return true;
                    if (l === 'false') return false;
                }
            }
            return (this.ownerDocument && this.ownerDocument.designMode === 'on') || false;
        } }.isContentEditable);
        // innerText / outerText: rendered text with line breaks (Rust
        // Dom::inner_text); the setter turns "\n" into <br> as Chrome does.
        const _textToNodes = (el, value) => {
            const doc = el.ownerDocument || _document;
            const frag = doc.createDocumentFragment();
            const parts = String(value).replace(/\r\n?/g, '\n').split('\n');
            parts.forEach((p, i) => {
                if (i > 0) frag.appendChild(doc.createElement('br'));
                if (p) frag.appendChild(doc.createTextNode(p));
            });
            return frag;
        };
        _getter(_H, 'innerText', { innerText() { return ops.op_dom_get_inner_text(_getNodeId(this)); } }.innerText,
            { innerText(v) { this.textContent = ''; this.appendChild(_textToNodes(this, v == null ? '' : v)); } }.innerText);
        _getter(_H, 'outerText', { outerText() { return ops.op_dom_get_inner_text(_getNodeId(this)); } }.outerText,
            { outerText(v) {
                const p = this.parentNode;
                if (!p) throw new DOMException("Failed to set the 'outerText' property on 'HTMLElement': The element has no parent.", 'NoModificationAllowedError');
                p.replaceChild(_textToNodes(this, v == null ? '' : v), this);
            } }.outerText);
        const _popoverOpen = new WeakSet();
        _method(_H, 'showPopover', { showPopover() { _popoverOpen.add(this); } }.showPopover);
        _method(_H, 'hidePopover', { hidePopover() { _popoverOpen.delete(this); } }.hidePopover);
        _method(_H, 'togglePopover', { togglePopover(force) {
            const open = force === undefined ? !_popoverOpen.has(this) : !!force;
            if (open) _popoverOpen.add(this); else _popoverOpen.delete(this);
            return open;
        } }.togglePopover);
        _method(_H, 'attachInternals', { attachInternals() {
            throw new DOMException("Failed to execute 'attachInternals' on 'HTMLElement': Unable to attach ElementInternals to non-custom elements.", 'NotSupportedError');
        } }.attachInternals);

        // Event-handler IDL attributes on elements and the document. A
        // handler set from script wins; otherwise the content attribute
        // (`onclick="..."`) is compiled once per distinct source, with the
        // element as `this` and `event` as its parameter.
        const _handlers = new WeakMap();
        const _compiled = new WeakMap();
        const _handlerFor = (el, name) => {
            const own = _handlers.get(el);
            if (own && own.has(name)) return own.get(name);
            if (el.nodeType !== 1) return null;
            const src = el.getAttribute(name);
            if (src == null) return null;
            let cache = _compiled.get(el);
            if (!cache) { cache = new Map(); _compiled.set(el, cache); }
            const hit = cache.get(name);
            if (hit && hit.src === src) return hit.fn;
            let fn = null;
            try { fn = new Function('event', src); } catch (e) { if (_bo.reportException) _bo.reportException(e); }
            cache.set(name, { src, fn });
            return fn;
        };
        const _HANDLER_NAMES = [
            'onabort', 'onanimationcancel', 'onanimationend', 'onanimationiteration', 'onanimationstart',
            'onauxclick', 'onbeforeinput', 'onbeforematch', 'onbeforetoggle', 'onblur', 'oncancel',
            'oncanplay', 'oncanplaythrough', 'onchange', 'onclick', 'onclose', 'oncontextlost',
            'oncontextmenu', 'oncontextrestored', 'oncopy', 'oncuechange', 'oncut', 'ondblclick',
            'ondrag', 'ondragend', 'ondragenter', 'ondragleave', 'ondragover', 'ondragstart', 'ondrop',
            'ondurationchange', 'onemptied', 'onended', 'onerror', 'onfocus', 'onformdata',
            'ongotpointercapture', 'oninput', 'oninvalid', 'onkeydown', 'onkeypress', 'onkeyup',
            'onload', 'onloadeddata', 'onloadedmetadata', 'onloadstart', 'onlostpointercapture',
            'onmousedown', 'onmouseenter', 'onmouseleave', 'onmousemove', 'onmouseout', 'onmouseover',
            'onmouseup', 'onmousewheel', 'onpaste', 'onpause', 'onplay', 'onplaying', 'onpointercancel',
            'onpointerdown', 'onpointerenter', 'onpointerleave', 'onpointermove', 'onpointerout',
            'onpointerover', 'onpointerrawupdate', 'onpointerup', 'onprogress', 'onratechange',
            'onreset', 'onresize', 'onscroll', 'onscrollend', 'onsecuritypolicyviolation', 'onseeked',
            'onseeking', 'onselect', 'onselectionchange', 'onselectstart', 'onslotchange', 'onstalled',
            'onsubmit', 'onsuspend', 'ontimeupdate', 'ontoggle', 'ontransitioncancel', 'ontransitionend',
            'ontransitionrun', 'ontransitionstart', 'onvolumechange', 'onwaiting',
            'onwebkitanimationend', 'onwebkitanimationiteration', 'onwebkitanimationstart',
            'onwebkittransitionend', 'onwheel',
        ];
        const _DOC_ONLY_HANDLERS = ['onreadystatechange', 'onvisibilitychange', 'onfreeze', 'onresume',
            'onpointerlockchange', 'onpointerlockerror', 'onfullscreenchange', 'onfullscreenerror',
            'onprerenderingchange', 'onbeforecopy', 'onbeforecut', 'onbeforepaste', 'onsearch',
            'onwebkitfullscreenchange', 'onwebkitfullscreenerror'];
        const _defHandler = (proto, name) => _getter(proto, name,
            { [name]() { return _handlerFor(this, name); } }[name],
            { [name](v) {
                let own = _handlers.get(this);
                if (!own) { own = new Map(); _handlers.set(this, own); }
                own.set(name, (typeof v === 'function' || (v !== null && typeof v === 'object')) ? v : null);
            } }[name]);
        for (const h of _HANDLER_NAMES) { _defHandler(_H, h); _defHandler(_D, h); }
        for (const h of _DOC_ONLY_HANDLERS) _defHandler(_D, h);
        for (const h of ['onbeforecopy', 'onbeforecut', 'onbeforepaste', 'onfullscreenchange',
            'onfullscreenerror', 'onsearch', 'onwebkitfullscreenchange', 'onwebkitfullscreenerror']) {
            _defHandler(_E, h);
        }

        // Document
        _method(_D, 'getElementsByTagNameNS', { getElementsByTagNameNS(ns, name) { return this.getElementsByTagName(name); } }.getElementsByTagNameNS);
        const _docEl = (d) => d.documentElement || null;
        _getter(_D, 'children', { children() {
            const ids = [];
            for (let c = this.firstChild; c; c = c.nextSibling) if (c.nodeType === 1) ids.push(_getNodeId(c));
            return new HTMLCollection(ids);
        } }.children);
        _getter(_D, 'firstElementChild', { firstElementChild() { return _docEl(this); } }.firstElementChild);
        _getter(_D, 'lastElementChild', { lastElementChild() { return _docEl(this); } }.lastElementChild);
        _getter(_D, 'childElementCount', { childElementCount() { return _docEl(this) ? 1 : 0; } }.childElementCount);
        const _toNode = (doc, n) => (n !== null && typeof n === 'object' && 'nodeType' in n) ? n : doc.createTextNode(String(n));
        _method(_D, 'append', { append(...nodes) { for (const n of nodes) this.appendChild(_toNode(this, n)); } }.append);
        _method(_D, 'prepend', { prepend(...nodes) {
            const first = this.firstChild;
            for (const n of nodes) this.insertBefore(_toNode(this, n), first);
        } }.prepend);
        _method(_D, 'replaceChildren', { replaceChildren(...nodes) {
            while (this.firstChild) this.removeChild(this.firstChild);
            for (const n of nodes) this.appendChild(_toNode(this, n));
        } }.replaceChildren);
        const _pad = (n) => String(n).padStart(2, '0');
        const _loadedAt = new Date();
        _getter(_D, 'lastModified', { lastModified() {
            const d = _loadedAt;
            return `${_pad(d.getMonth() + 1)}/${_pad(d.getDate())}/${d.getFullYear()} ${_pad(d.getHours())}:${_pad(d.getMinutes())}:${_pad(d.getSeconds())}`;
        } }.lastModified);
        _getter(_D, 'scrollingElement', { scrollingElement() { return _docEl(this); } }.scrollingElement);
        _getter(_D, 'dir', { dir() { const e = _docEl(this); return e ? e.dir : ''; } }.dir,
            { dir(v) { const e = _docEl(this); if (e) e.dir = v; } }.dir);
        let _designMode = 'off';
        _getter(_D, 'designMode', { designMode() { return _designMode; } }.designMode,
            { designMode(v) { const l = String(v).toLowerCase(); if (l === 'on' || l === 'off') _designMode = l; } }.designMode);
        _getter(_D, 'inputEncoding', { inputEncoding() { return this.characterSet || 'UTF-8'; } }.inputEncoding);
        _getter(_D, 'xmlEncoding', { xmlEncoding() { return null; } }.xmlEncoding);
        _getter(_D, 'xmlVersion', { xmlVersion() { return null; } }.xmlVersion, { xmlVersion() {} }.xmlVersion);
        _getter(_D, 'xmlStandalone', { xmlStandalone() { return false; } }.xmlStandalone, { xmlStandalone() {} }.xmlStandalone);
        _getter(_D, 'rootElement', { rootElement() { return null; } }.rootElement);
        _getter(_D, 'fullscreen', { fullscreen() { return false; } }.fullscreen);
        _getter(_D, 'webkitFullscreenElement', { webkitFullscreenElement() { return null; } }.webkitFullscreenElement);
        _getter(_D, 'webkitCurrentFullScreenElement', { webkitCurrentFullScreenElement() { return null; } }.webkitCurrentFullScreenElement);
        _getter(_D, 'pictureInPictureElement', { pictureInPictureElement() { return null; } }.pictureInPictureElement);
        _getter(_D, 'pictureInPictureEnabled', { pictureInPictureEnabled() { return true; } }.pictureInPictureEnabled);
        _getter(_D, 'prerendering', { prerendering() { return false; } }.prerendering);
        _getter(_D, 'wasDiscarded', { wasDiscarded() { return false; } }.wasDiscarded);
        for (const [p, a] of [['bgColor', 'bgcolor'], ['fgColor', 'text'], ['linkColor', 'link'], ['vlinkColor', 'vlink'], ['alinkColor', 'alink']]) {
            _getter(_D, p, { [p]() { const b = this.body; return (b && b.getAttribute(a)) || ''; } }[p],
                { [p](v) { const b = this.body; if (b) b.setAttribute(a, String(v)); } }[p]);
        }
        _getter(_D, 'plugins', { plugins() { return this.getElementsByTagName('embed'); } }.plugins);
        _getter(_D, 'applets', { applets() { return new HTMLCollection([]); } }.applets);
        _method(_D, 'clear', { clear() {} }.clear);
        _method(_D, 'captureEvents', { captureEvents() {} }.captureEvents);
        _method(_D, 'releaseEvents', { releaseEvents() {} }.releaseEvents);
        _method(_D, 'queryCommandState', { queryCommandState() { return false; } }.queryCommandState);
        _method(_D, 'queryCommandValue', { queryCommandValue() { return ''; } }.queryCommandValue);
        _method(_D, 'queryCommandIndeterm', { queryCommandIndeterm() { return false; } }.queryCommandIndeterm);
        _method(_D, 'webkitExitFullscreen', { webkitExitFullscreen() {} }.webkitExitFullscreen);
        _method(_D, 'webkitCancelFullScreen', { webkitCancelFullScreen() {} }.webkitCancelFullScreen);
        _method(_D, 'exitPictureInPicture', { exitPictureInPicture() { return Promise.reject(new DOMException('There is no Picture-in-Picture element in this document.', 'InvalidStateError')); } }.exitPictureInPicture);
        _method(_D, 'caretRangeFromPoint', { caretRangeFromPoint() { return null; } }.caretRangeFromPoint);
        _method(_D, 'createAttributeNS', { createAttributeNS(ns, qname) { return this.createAttribute(String(qname)); } }.createAttributeNS);
        _method(_D, 'createCDATASection', { createCDATASection() {
            throw new DOMException("Failed to execute 'createCDATASection' on 'Document': This operation is not supported for HTML documents.", 'NotSupportedError');
        } }.createCDATASection);
    }

    globalThis.document = _document;
    globalThis.Document = Document;
    globalThis.HTMLDocument = HTMLDocument;
    globalThis.Node = Node;
    globalThis.Element = Element;
    // Expose the real HTMLElement subclasses — the prototype chain is
    // EventTarget ← Node ← Element ← HTMLElement ← HTML*Element so that
    // `el instanceof HTMLDivElement` etc. works as in real Chrome.
    globalThis.HTMLElement = HTMLElement;
    globalThis.HTMLDivElement = HTMLDivElement;
    globalThis.HTMLSpanElement = HTMLSpanElement;
    globalThis.HTMLParagraphElement = HTMLParagraphElement;
    globalThis.HTMLHeadingElement = HTMLHeadingElement;
    globalThis.HTMLAnchorElement = HTMLAnchorElement;
    globalThis.HTMLImageElement = HTMLImageElement;
    globalThis.HTMLInputElement = HTMLInputElement;
    globalThis.HTMLFormElement = HTMLFormElement;
    globalThis.HTMLButtonElement = HTMLButtonElement;
    globalThis.HTMLSelectElement = HTMLSelectElement;
    globalThis.HTMLTextAreaElement = HTMLTextAreaElement;
    globalThis.HTMLCanvasElement = HTMLCanvasElement;
    globalThis.HTMLScriptElement = HTMLScriptElement;
    globalThis.HTMLStyleElement = HTMLStyleElement;
    globalThis.HTMLLinkElement = HTMLLinkElement;
    globalThis.HTMLMetaElement = HTMLMetaElement;
    globalThis.HTMLTableElement = HTMLTableElement;
    globalThis.HTMLIFrameElement = HTMLIFrameElement;
    globalThis.HTMLVideoElement = HTMLVideoElement;
    globalThis.HTMLAudioElement = HTMLAudioElement;
    globalThis.HTMLBodyElement = HTMLBodyElement;
    globalThis.HTMLHeadElement = HTMLHeadElement;
    globalThis.HTMLHtmlElement = HTMLHtmlElement;
    globalThis.HTMLUListElement = HTMLUListElement;
    globalThis.HTMLOListElement = HTMLOListElement;
    globalThis.HTMLLIElement = HTMLLIElement;
    globalThis.HTMLTableRowElement = HTMLTableRowElement;
    globalThis.HTMLTableCellElement = HTMLTableCellElement;
    globalThis.HTMLTableSectionElement = HTMLTableSectionElement;
    globalThis.HTMLLabelElement = HTMLLabelElement;
    globalThis.HTMLOptionElement = HTMLOptionElement;
    globalThis.HTMLTemplateElement = HTMLTemplateElement;
    globalThis.HTMLPreElement = HTMLPreElement;
    globalThis.HTMLQuoteElement = HTMLQuoteElement;
    for (const C of _moreElementCtors) globalThis[C.name] = C;
    globalThis.SVGElement = Element;
    globalThis.CharacterData = CharacterData;
    globalThis.Text = Text;
    globalThis.Comment = Comment;
    globalThis.DocumentFragment = DocumentFragment;
    globalThis.ShadowRoot = ShadowRoot;
    globalThis.Document = Document;
    globalThis.NodeList = NodeList;
    globalThis.HTMLCollection = HTMLCollection;
    globalThis.DOMTokenList = DOMTokenList;
    globalThis.DOMRect = DOMRect;
    globalThis.DOMRectReadOnly = DOMRect;
    globalThis.Range = Range;
    globalThis.Selection = Selection;
    globalThis.getSelection = function() { return _selection; };

    // Image constructor — new Image(width, height). Returns an
    // HTMLImageElement whose naturalWidth/naturalHeight/complete are
    // accessors defined on the prototype (getters; not writable).
    // Constructor return of an object is the caller's `new Image(...)`.
    globalThis.Image = function Image(width, height) {
        const el = _document.createElement("img");
        if (width !== undefined) el.setAttribute("width", String(width));
        if (height !== undefined) el.setAttribute("height", String(height));
        return el;
    };

    // DOMParser
    globalThis.DOMParser = class DOMParser {
        parseFromString(str, type) {
            // A separate Document, as in Chrome: "text/html" gets the HTML
            // parser's html/head/body; XML types keep the markup's own roots.
            return _wrapNode(ops.op_dom_create_document(String(str), String(type) === "text/html"));
        }
    };

    // --- MutationObserver (real implementation) ---
    const _moObservers = []; // { observer, target, options }

    class MutationRecord {
        constructor(type, target) {
            this.type = type;
            this.target = target;
            this.addedNodes = [];
            this.removedNodes = [];
            this.attributeName = null;
            this.oldValue = null;
            this.previousSibling = null;
            this.nextSibling = null;
        }
    }

    class MutationObserver {
        constructor(callback) {
            this._callback = callback;
            this._records = [];
            this._active = false;
            this._targets = new Map(); // nodeId → options
        }
        observe(target, options = {}) {
            const nodeId = _getNodeId(target);
            this._targets.set(nodeId, { target, options });
            this._active = true;
            _moObservers.push(this);
        }
        disconnect() {
            this._active = false;
            this._targets.clear();
            const idx = _moObservers.indexOf(this);
            if (idx !== -1) _moObservers.splice(idx, 1);
        }
        takeRecords() {
            const r = this._records.slice();
            this._records = [];
            return r;
        }
        _notify(record) {
            if (!this._active) return;
            this._records.push(record);
            // Schedule microtask to deliver
            if (this._records.length === 1) {
                Promise.resolve().then(() => {
                    if (!this._active) return;
                    const batch = this._records.slice();
                    this._records = [];
                    if (batch.length > 0) this._callback(batch, this);
                });
            }
        }
    }

    // Notify matching observers of a mutation
    function _notifyMO(type, targetNodeId, init) {
        for (const obs of _moObservers) {
            if (!obs._active) continue;
            // Check if this observer watches this target (or subtree ancestor)
            let matched = obs._targets.has(targetNodeId);
            if (!matched) {
                // Check subtree: walk ancestors
                for (const [watchedId, { options }] of obs._targets) {
                    if (options.subtree) {
                        // Walk up from targetNodeId to see if watchedId is ancestor
                        let nid = targetNodeId;
                        while (nid !== -1 && nid !== null) {
                            if (nid === watchedId) { matched = true; break; }
                            nid = ops.op_dom_get_parent(nid);
                        }
                    }
                    if (matched) break;
                }
            }
            if (!matched) continue;

            // Check options match
            const opts = obs._targets.get(targetNodeId)?.options ||
                         [...obs._targets.values()].find(v => v.options.subtree)?.options || {};
            if (type === "childList" && !opts.childList) continue;
            if (type === "attributes" && !opts.attributes) continue;
            if (type === "characterData" && !opts.characterData) continue;

            const record = new MutationRecord(type, init.target || null);
            if (init.addedNodes) record.addedNodes = init.addedNodes;
            if (init.removedNodes) record.removedNodes = init.removedNodes;
            if (init.attributeName) record.attributeName = init.attributeName;
            obs._notify(record);
        }
    }

    // Custom element lifecycle helper
    function _ceConnected(el) {
        if (el && el._ceUpgraded && typeof el.connectedCallback === "function") {
            try { el.connectedCallback(); } catch (e) { _bo.reportException(e); }
        }
    }
    function _ceDisconnected(el) {
        if (el && el._ceUpgraded && typeof el.disconnectedCallback === "function") {
            try { el.disconnectedCallback(); } catch (e) { _bo.reportException(e); }
        }
    }

    // Window frame registry: tracks appended iframes so window[0], window[1], etc.
    // work correctly. Some scripts access window.frames[0].navigator.webdriver
    // (which is window[0] since frames===window in our engine). Without this,
    // window[0] is undefined → TypeError "Cannot read properties of undefined
    // (reading 'webdriver')".
    const _appendedIframes = [];

    // Wrap DOM mutation methods to fire MO notifications
    const _origAppendChild = Node.prototype.appendChild;
    Node.prototype.appendChild = function(child) {
        const result = _origAppendChild.call(this, child);
        // Register iframes in the parent window's frame list (window[N] access)
        try {
            if (typeof HTMLIFrameElement !== 'undefined' && child instanceof HTMLIFrameElement) {
                const _fi = _appendedIframes.length;
                _appendedIframes.push(child);
                // Debug counter — readable via _browser_oxide.__ifAppendCount for diagnostics
                try { _bo.__ifAppendCount = (_appendedIframes.length); } catch (_) {}
                // Define lazy getter for window[N] — contentWindow is created on demand
                Object.defineProperty(globalThis, String(_fi), {
                    get: function() { return _getIframeWindow(_appendedIframes[_fi]); },
                    configurable: true, enumerable: false,
                });
                // Update window.length (= number of child frames)
                try {
                    Object.defineProperty(globalThis, 'length', {
                        value: _appendedIframes.length, configurable: true, writable: true,
                    });
                } catch (_) {}
            }
        } catch (_) {}
        if (_moObservers.length > 0) {
            _notifyMO("childList", _getNodeId(this), { target: this, addedNodes: [child] });
        }
        return result;
    };

    const _origRemoveChild = Node.prototype.removeChild;
    Node.prototype.removeChild = function(child) {
        const result = _origRemoveChild.call(this, child);
        if (_moObservers.length > 0) {
            _notifyMO("childList", _getNodeId(this), { target: this, removedNodes: [child] });
        }
        return result;
    };

    const _origInsertBefore = Node.prototype.insertBefore;
    Node.prototype.insertBefore = function(newChild, refChild) {
        const result = _origInsertBefore.call(this, newChild, refChild);
        // Register iframes inserted via insertBefore (same logic as appendChild)
        try {
            if (typeof HTMLIFrameElement !== 'undefined' && newChild instanceof HTMLIFrameElement
                    && !_appendedIframes.includes(newChild)) {
                const _fi = _appendedIframes.length;
                _appendedIframes.push(newChild);
                try { _bo.__ifAppendCount = (_appendedIframes.length); } catch (_) {}
                Object.defineProperty(globalThis, String(_fi), {
                    get: function() { return _getIframeWindow(_appendedIframes[_fi]); },
                    configurable: true, enumerable: false,
                });
                try {
                    Object.defineProperty(globalThis, 'length', {
                        value: _appendedIframes.length, configurable: true, writable: true,
                    });
                } catch (_) {}
            }
        } catch (_) {}
        if (_moObservers.length > 0) {
            _notifyMO("childList", _getNodeId(this), { target: this, addedNodes: [newChild] });
        }
        return result;
    };

    const _origSetAttribute = Element.prototype.setAttribute;
    Element.prototype.setAttribute = function(name, value) {
        const oldVal = this.getAttribute(name);
        _origSetAttribute.call(this, name, value);
        if (_moObservers.length > 0) {
            _notifyMO("attributes", _getNodeId(this), { target: this, attributeName: name });
        }
        // Custom element attributeChangedCallback
        if (this._ceUpgraded && typeof this.attributeChangedCallback === "function") {
            const observed = this.constructor.observedAttributes;
            if (Array.isArray(observed) && observed.includes(name)) {
                try { this.attributeChangedCallback(name, oldVal, value); } catch (e) { _bo.reportException(e); }
            }
        }
    };

    const _origRemoveAttribute = Element.prototype.removeAttribute;
    Element.prototype.removeAttribute = function(name) {
        const oldVal = this.getAttribute(name);
        _origRemoveAttribute.call(this, name);
        if (_moObservers.length > 0) {
            _notifyMO("attributes", _getNodeId(this), { target: this, attributeName: name });
        }
        // Custom element attributeChangedCallback
        if (this._ceUpgraded && typeof this.attributeChangedCallback === "function") {
            const observed = this.constructor.observedAttributes;
            if (Array.isArray(observed) && observed.includes(name)) {
                try { this.attributeChangedCallback(name, oldVal, null); } catch (e) { _bo.reportException(e); }
            }
        }
    };

    // Element.remove() also triggers childList on parent
    const _origRemove = Element.prototype.remove;
    Element.prototype.remove = function() {
        const parent = this.parentNode;
        _ceDisconnected(this);
        _origRemove.call(this);
        if (_moObservers.length > 0 && parent) {
            _notifyMO("childList", _getNodeId(parent), { target: parent, removedNodes: [this] });
        }
    };

    globalThis.MutationObserver = MutationObserver;
    globalThis.MutationRecord = MutationRecord;

    // --- Web Animations ---
    // Nothing is painted, so an Animation only keeps time: it plays for its
    // active duration, then fires `finish` and resolves `finished`. Frameworks
    // (Angular's WebAnimationsPlayer) listen for that before they move on.
    function _keyframeEffect(target, keyframes, options) {
        const timing = typeof options === "number" ? { duration: options } : Object.assign({}, options);
        const kfs = Array.isArray(keyframes) ? keyframes.slice() : (keyframes ? [keyframes] : []);
        return {
            target,
            getKeyframes() { return kfs.slice(); },
            setKeyframes(k) { kfs.length = 0; if (Array.isArray(k)) kfs.push(...k); },
            getTiming() { return Object.assign({ delay: 0, endDelay: 0, iterations: 1, duration: "auto", fill: "auto" }, timing); },
            updateTiming(t) { Object.assign(timing, t); },
            getComputedTiming() {
                const t = this.getTiming();
                const d = typeof t.duration === "number" ? t.duration : 0;
                return Object.assign(t, { duration: d, activeDuration: d * t.iterations, endTime: t.delay + d * t.iterations + t.endDelay });
            },
        };
    }
    class Animation extends EventTarget {
        constructor(effect = null, timeline = undefined) {
            super();
            this.effect = effect;
            this.id = "";
            this.playbackRate = 1;
            this.onfinish = null;
            this.oncancel = null;
            this.onremove = null;
            this._state = "idle";
            this._timer = null;
            this._start = null;
            this._newFinished();
        }
        _newFinished() {
            this._finished = new Promise((res, rej) => { this._resolve = res; this._reject = rej; });
            this._finished.catch(() => {});
        }
        _endTime() {
            const e = this.effect;
            const t = e && e.getComputedTiming ? e.getComputedTiming().endTime : 0;
            return Number.isFinite(t) ? Math.max(0, t) : Infinity;
        }
        _clear() { if (this._timer !== null) { clearTimeout(this._timer); this._timer = null; } }
        get timeline() { return document.timeline || null; }
        get playState() { return this._state; }
        get pending() { return false; }
        get replaceState() { return "active"; }
        get ready() { return Promise.resolve(this); }
        get finished() { return this._finished; }
        get startTime() { return this._start; }
        get currentTime() {
            if (this._state === "idle") return null;
            if (this._state === "finished" || this._start === null) return this._state === "finished" ? this._endTime() : 0;
            return Math.min(performance.now() - this._start, this._endTime());
        }
        set currentTime(v) {}
        play() {
            if (this._state === "finished") this._newFinished();
            this._clear();
            this._state = "running";
            this._start = performance.now();
            const end = this._endTime();
            if (end !== Infinity) this._timer = setTimeout(() => { this._timer = null; this.finish(); }, end / (this.playbackRate || 1));
        }
        pause() { this._clear(); if (this._state !== "finished") this._state = "paused"; }
        reverse() { this.playbackRate = -this.playbackRate; this.play(); }
        updatePlaybackRate(rate) { this.playbackRate = Number(rate); }
        finish() {
            this._clear();
            if (this._state === "finished") return;
            this._state = "finished";
            this._resolve(this);
            setTimeout(() => this.dispatchEvent(new Event("finish")), 0);
        }
        cancel() {
            this._clear();
            if (this._state === "idle") return;
            this._state = "idle";
            this._start = null;
            this._reject(new DOMException("The user aborted a request.", "AbortError"));
            this._newFinished();
            setTimeout(() => this.dispatchEvent(new Event("cancel")), 0);
        }
        commitStyles() {}
        persist() {}
    }
    Object.defineProperty(Animation.prototype, Symbol.toStringTag, { value: "Animation", configurable: true });
    globalThis.Animation = Animation;

    // --- iframe support (contentWindow / contentDocument) ---
    //
    // Many scripts perform iframe-realm checks:
    // they create or find an <iframe>, access `.contentWindow`, then pull
    // native constructors (TextEncoder, Function, Array, ...) from the iframe
    // window to compare against the main window's versions. A mismatch
    // reveals monkey-patching; an `undefined` contentWindow reveals a headless
    // browser that doesn't support iframes.
    //
    // We install `contentWindow` and `contentDocument` as GETTERS on
    // HTMLIFrameElement.prototype so EVERY iframe — whether parsed from HTML
    // or created via document.createElement — returns a valid window-shaped
    // Proxy that falls through to globalThis for any unknown property. The
    // per-iframe state is cached in a WeakMap keyed by the element.

    const _iframeState = new WeakMap();

    // Build a mirror realm: fresh constructors that mimic the parent's shape
    // but are reference-distinct, so cross-realm probes like
    //   iframe.contentWindow.Navigator !== Navigator
    //   iframe.contentWindow.Navigator.prototype !== Navigator.prototype
    // hold true while own-property-names lists remain identical. Each
    // mirrored function carries a native name so Function.prototype.toString
    // produces "function NAME() { [native code] }" cross-realm.
    const _MIRRORED_CONSTRUCTORS = [
        "Navigator", "Window", "Document", "HTMLDocument",
        "EventTarget", "Node", "Element", "HTMLElement",
        "HTMLDivElement", "HTMLSpanElement", "HTMLBodyElement",
        "HTMLAnchorElement", "HTMLImageElement", "HTMLInputElement",
        "HTMLFormElement", "HTMLButtonElement", "HTMLSelectElement",
        "HTMLTextAreaElement", "HTMLCanvasElement", "HTMLScriptElement",
        "HTMLIFrameElement", "Event", "CustomEvent", "MouseEvent",
        "KeyboardEvent", "MessageEvent", "Array", "Object", "Function",
        "String", "Number", "Boolean", "Promise", "Error", "TypeError",
        "RangeError", "Map", "Set", "WeakMap", "WeakSet", "Date",
        "RegExp", "Symbol",
    ];

    // Native-name setter (stealth_bootstrap.js), captured for the mirrors
    // built at runtime, after cleanup has removed the global.
    const _setNativeName = globalThis._setNativeName || ((fn) => fn);

    function _mkNativeFn(name) {
        // Method shorthand: like a native method, no [[Construct]] and no
        // own `prototype`.
        const fn = ({ [name]() {} })[name];
        try {
            Object.defineProperty(fn, "name", { value: name, configurable: true });
            _setNativeName(fn, name);
        } catch (_) {}
        return fn;
    }

    // Constructors where `new w.X(...)` is genuinely "Illegal constructor"
    // in real Chrome (DOM interfaces with no exposed constructor). Calls
    // to `new` on these throw `TypeError: Illegal constructor`.
    // Constructors NOT in this set are real callable types — for those we
    // delegate `new` to the parent realm's constructor via `Reflect.construct`
    // so e.g. `new iframe.contentWindow.Function("return 1")` returns a
    // function in the iframe realm, matching real Chrome. Some scripts use
    // `new w.Function(...)` to materialize a fresh-realm function; if we
    // throw where real Chrome succeeds, that differs from real Chrome.
    const _ILLEGAL_CONSTRUCTORS = new Set([
        "Navigator", "Window", "Document", "HTMLDocument",
        "Node", "Element", "HTMLElement",
        "HTMLDivElement", "HTMLSpanElement", "HTMLBodyElement",
        "HTMLAnchorElement", "HTMLImageElement", "HTMLInputElement",
        "HTMLFormElement", "HTMLButtonElement", "HTMLSelectElement",
        "HTMLTextAreaElement", "HTMLCanvasElement", "HTMLScriptElement",
        "HTMLIFrameElement",
    ]);

    function _mkMirroredConstructor(parentCtor, name, freshGrandparentProto) {
        // Fresh constructor function — different identity than parent's.
        // For DOM-interface types real Chrome throws on `new`; for genuine
        // callable types (Function/Array/Map/Date/Event/...) we delegate to
        // the parent constructor via Reflect.construct so the result lives
        // in our fresh realm (via fresh.prototype = freshProto below).
        const isIllegal = _ILLEGAL_CONSTRUCTORS.has(name);
        const fresh = isIllegal
            ? function() {
                throw new TypeError("Failed to construct '" + name + "': Illegal constructor");
            }
            : function(...args) {
                try {
                    return Reflect.construct(parentCtor, args, fresh);
                } catch (e) {
                    // Symbol() throws on `new`; re-throw with the parent's
                    // exact shape (don't reword) so feature-detection that
                    // catches "Symbol is not a constructor" still matches.
                    throw e;
                }
            };
        try {
            Object.defineProperty(fresh, "name", { value: name, configurable: true });
            _setNativeName(fresh, name);
        } catch (_) {}

        // Build a fresh prototype mirroring own-property-names of parent's prototype.
        // Each method/getter/setter is a fresh function with native toString shape.
        let parentProto = null;
        try { parentProto = parentCtor && parentCtor.prototype; } catch (_) {}
        // The fresh prototype's own __proto__ must point at the FRESH grandparent
        // prototype (built earlier in _buildRemoteRealm's topological pass),
        // NOT at the parent realm's grandparent. Crossing realms here makes
        // a prototype-chain walk traverse the parent realm's full chain on
        // top of the fresh chain, multiplying its work O(N) → O(N²+).
        const freshProto = Object.create(freshGrandparentProto || Object.prototype);

        if (parentProto) {
            const propNames = Object.getOwnPropertyNames(parentProto);
            for (const propName of propNames) {
                if (propName === "constructor") continue;
                let desc;
                try { desc = Object.getOwnPropertyDescriptor(parentProto, propName); } catch (_) { continue; }
                if (!desc) continue;
                const newDesc = {
                    configurable: desc.configurable !== false,
                    enumerable: !!desc.enumerable,
                };
                if (desc.get || desc.set) {
                    if (desc.get) newDesc.get = _mkNativeFn("get " + propName);
                    if (desc.set) newDesc.set = _mkNativeFn("set " + propName);
                } else {
                    newDesc.writable = desc.writable !== false;
                    if (typeof desc.value === "function") {
                        // Function-valued props: replace with our fresh native-shape stub
                        // (so cross-realm Function.prototype.toString.call(this) returns
                        // "function NAME() { [native code] }").
                        newDesc.value = _mkNativeFn(propName);
                    } else {
                        newDesc.value = desc.value;
                    }
                }
                try { Object.defineProperty(freshProto, propName, newDesc); } catch (_) {}
            }
        }

        try {
            Object.defineProperty(freshProto, "constructor", {
                value: fresh, writable: true, enumerable: false, configurable: true,
            });
            Object.defineProperty(fresh, "prototype", {
                value: freshProto, writable: false, enumerable: false, configurable: false,
            });
        } catch (_) {}
        return fresh;
    }

    // For each mirrored constructor name, find the nearest ancestor in
    // _MIRRORED_CONSTRUCTORS by walking the real prototype chain. Returns
    // an array of names in topological order (ancestors before descendants)
    // and a name -> direct-parent-name map.
    function _topoSortMirrored(names) {
        const realCtors = {};
        for (const n of names) {
            try {
                const c = globalThis[n];
                if (typeof c === "function") realCtors[n] = c;
            } catch (_) {}
        }
        const directParent = {};
        for (const n of names) {
            const ctor = realCtors[n];
            if (!ctor) { directParent[n] = null; continue; }
            let proto = null;
            try { proto = Object.getPrototypeOf(ctor.prototype); } catch (_) {}
            let parentName = null;
            let guard = 0;
            while (proto && guard++ < 32) {
                for (const m of names) {
                    const mc = realCtors[m];
                    if (mc && mc.prototype === proto) { parentName = m; break; }
                }
                if (parentName) break;
                try { proto = Object.getPrototypeOf(proto); } catch (_) { break; }
            }
            directParent[n] = parentName;
        }
        const ordered = [];
        const remaining = new Set(names);
        while (remaining.size > 0) {
            let progress = false;
            for (const n of Array.from(remaining)) {
                const p = directParent[n];
                if (p == null || !remaining.has(p)) {
                    ordered.push(n);
                    remaining.delete(n);
                    progress = true;
                }
            }
            if (!progress) {
                // Defensive: cyclic dependency in the real prototype graph
                // shouldn't happen, but if it does, append remaining without
                // ordering rather than infinite-looping.
                for (const n of remaining) ordered.push(n);
                break;
            }
        }
        return { ordered: ordered, directParent: directParent };
    }

    // Module-level cache: every iframe in this realm shares the same set of
    // mirrored constructors. Some scripts tag function/descriptor objects on
    // a first scope-chain walk and re-read them on a later walk; without this
    // cache every _getIframeWindow() call rebuilt the realm and any such
    // sentinel property set by the script was lost on the second read.
    let _cachedRemoteRealm = null;

    function _buildRemoteRealm() {
        if (_cachedRemoteRealm) return _cachedRemoteRealm;
        const realm = {};
        const sorted = _topoSortMirrored(_MIRRORED_CONSTRUCTORS);
        for (const name of sorted.ordered) {
            try {
                const parentCtor = globalThis[name];
                if (typeof parentCtor !== "function") continue;
                const parentName = sorted.directParent[name];
                const freshGrandparentProto = parentName && realm[parentName]
                    ? realm[parentName].prototype
                    : Object.prototype;
                realm[name] = _mkMirroredConstructor(parentCtor, name, freshGrandparentProto);
            } catch (_) {}
        }
        _cachedRemoteRealm = realm;
        return realm;
    }

    // Monotonically-increasing ID for child realms; used as the Rust-side
    // cache key in IframeRealmStore (HashMap<u32, ...>).
    let _nextRealmId = 0;

    // Frame registry: window[0], window[1], ... and window.length.
    // Some scripts access child iframes via window[N]
    // (frames[N]), NOT via iframe.contentWindow. Real Chrome updates
    // window[N] and window.length when iframes are appended to the DOM.
    const _frameRegistry = [];

    // Register contentWindow cw at frame index _fi in the main window.
    // Pass the iframe element el so we can find its DOM position and also
    // handle cases where the iframe was inserted via a non-tracked method
    // (insertBefore, innerHTML, insertAdjacentHTML, etc.).
    function _registerFrame(cw, el) {
        // Try to find the iframe's true DOM position
        var _fi = -1;
        // First: check if el is already tracked in _appendedIframes
        if (el) {
            for (var _ai = 0; _ai < _appendedIframes.length; _ai++) {
                if (_appendedIframes[_ai] === el) { _fi = _ai; break; }
            }
        }
        // Second: if not tracked, query the DOM for its position
        if (_fi < 0) {
            try {
                var _all = document.getElementsByTagName && document.getElementsByTagName('iframe');
                if (_all) {
                    for (var _di = 0; _di < _all.length; _di++) {
                        if (_all[_di] === el) { _fi = _di; break; }
                    }
                }
            } catch (_) {}
        }
        // Fallback: use sequential registry length
        if (_fi < 0) {
            _fi = _frameRegistry.length;
        }
        // Track in registry
        while (_frameRegistry.length <= _fi) _frameRegistry.push(null);
        _frameRegistry[_fi] = cw;
        // Register in _appendedIframes if not already there (for lazy getter)
        if (el && _fi >= _appendedIframes.length) {
            while (_appendedIframes.length < _fi) _appendedIframes.push(null);
            _appendedIframes.push(el);
            try { _bo.__ifAppendCount = _appendedIframes.length; } catch (_) {}
        }
        // Install as window[N] — replace lazy getter (if any) with actual value
        try {
            Object.defineProperty(globalThis, String(_fi), {
                value: cw, writable: true, enumerable: true, configurable: true,
            });
        } catch (_) {}
        // Update window.length
        var _newLen = _fi + 1;
        try {
            const _ld = Object.getOwnPropertyDescriptor(globalThis, 'length');
            if (_ld && _ld.writable) {
                if (globalThis.length < _newLen) globalThis.length = _newLen;
            } else {
                Object.defineProperty(globalThis, 'length', {
                    value: _newLen, writable: true, configurable: true, enumerable: true,
                });
            }
        } catch (_) {}
    }

    // Extract scheme+host+port from a URL without using new URL().
    // Returns "null" for non-http(s) URLs (data:, about:, etc.) or empty input.
    const _xOrigin = function(u) {
        var m = u && u.match(/^(https?:\/\/[^/?#:]+(?::\d+)?)/i);
        return m ? m[1].toLowerCase() : "null";
    };

    // Cross-origin WindowProxy for a framed document that lives in its own
    // isolate (the embedder materializes it as a child page). Like Chrome it
    // exposes only the cross-origin-safe members; everything else throws a
    // SecurityError. postMessage queues onto __frameOutbox keyed by the
    // iframe's node id; the embedder drains it into the child and relays the
    // child's replies back through __deliverFromFrame (window_bootstrap.js).
    function _mkCrossOriginWindow(el, pOrigin, frameOrigin) {
        const _xMsg = 'Blocked a frame with origin "' + pOrigin + '" from accessing a cross-origin frame.';
        const _pm = ({ postMessage(message, targetOrigin, transfer) {
            let target = targetOrigin;
            if (targetOrigin && typeof targetOrigin === "object") target = targetOrigin.targetOrigin;
            target = target === undefined ? "/" : String(target);
            if (target !== "*" && target !== "/") {
                try { target = new URL(target).origin; }
                catch (_) { throw new DOMException("Failed to execute 'postMessage' on 'Window': Invalid target origin '" + target + "' in a call to 'postMessage'.", "SyntaxError"); }
            }
            if (target === "/") target = pOrigin;
            // Chrome drops a message whose targetOrigin does not match the
            // frame's current document.
            if (target !== "*" && target !== frameOrigin) return;
            const _ob = _bo;
            if (_ob && _ob.__frameOutbox) {
                _ob.__frameOutbox.push([_getNodeId(el), JSON.stringify(message === undefined ? null : message)]);
            }
        } }).postMessage;
        try { _setNativeName(_pm, "postMessage"); } catch (_) {}
        const _noop = (name) => { const f = ({ [name]() {} })[name]; try { _setNativeName(f, name); } catch (_) {} return f; };
        const _allowed = { postMessage: _pm, focus: _noop("focus"), blur: _noop("blur"), close: _noop("close"),
            closed: false, length: 0, opener: null };
        let proxy = null;
        proxy = new Proxy({}, {
            get(t, p) {
                if (typeof p === "symbol" || p === "then") return undefined;
                if (p === "window" || p === "self" || p === "frames") return proxy;
                if (p === "top") return globalThis.top;
                if (p === "parent") return globalThis;
                if (Object.prototype.hasOwnProperty.call(_allowed, p)) return _allowed[p];
                throw new DOMException(_xMsg, "SecurityError");
            },
            set() { throw new DOMException(_xMsg, "SecurityError"); },
            has(t, p) { return Object.prototype.hasOwnProperty.call(_allowed, p); },
        });
        return proxy;
    }

    function _getIframeWindow(el) {
        let state = _iframeState.get(el);
        if (state) {
            // Cross-origin transition: a script creates an iframe with no src, accesses
            // contentWindow (creates child realm), then sets src to a cross-origin URL and re-accesses.
            // When src changes to cross-origin, invalidate the cached realm and return a
            // SecurityError proxy — exactly what real Chrome does.
            try {
                const _cSrc = (el && typeof el.getAttribute === "function")
                    ? (el.getAttribute("src") || el.src || "")
                    : (el && el.src || "");
                if (_cSrc && _cSrc !== "about:blank" && !/^javascript:/i.test(_cSrc) && _cSrc !== "") {
                    const _pOrig = _xOrigin((globalThis.location && globalThis.location.href) || "");
                    const _sOrig = _xOrigin(_cSrc);
                    if (_sOrig !== _pOrig) {
                        // Same cross-origin document as before: keep the proxy so
                        // `event.source === iframe.contentWindow` holds.
                        if (state._xoOrigin === _sOrig) return state.contentWindow;
                        const _xo2 = _mkCrossOriginWindow(el, _pOrig, _sOrig);
                        const _xoS2 = { contentWindow: _xo2, contentDocument: null, _realmId: undefined, _processedSrcdoc: '', _xoOrigin: _sOrig };
                        _iframeState.set(el, _xoS2);
                        return _xo2;
                    }
                }
            } catch (_) {}
            // Re-run srcdoc scripts if srcdoc was set after initial contentWindow access.
            // A script may set iframe.srcdoc = "..." before or after first contentWindow
            // access; in either case we must execute the scripts in the child realm.
            if (state._realmId !== undefined) {
                let _cur = "";
                try { _cur = el.getAttribute("srcdoc") || el.srcdoc || ""; } catch (_) {}
                if (_cur && _cur !== state._processedSrcdoc) {
                    state._processedSrcdoc = _cur;
                    try {
                        const _re = /<script[^>]*>([\s\S]*?)<\/script>/gi;
                        let _m2;
                        while ((_m2 = _re.exec(_cur)) !== null) {
                            const _s2 = _m2[1];
                            if (_s2 && _s2.trim()) {
                                try { ops.op_eval_in_child_realm(state._realmId, _s2); } catch (_) {}
                            }
                        }
                    } catch (_) {}
                }
            }
            return state.contentWindow;
        }

        // ── Cross-origin iframe detection ────────────────────
        // Some scripts create an iframe with a different origin (e.g. a
        // data: URI or cross-origin https URL) and expect a SecurityError
        // when accessing contentWindow.document. Return a Proxy that throws
        // SecurityError on any property read — matches real Chrome behaviour.
        try {
            const _iSrc = (el && typeof el.getAttribute === "function")
                ? (el.getAttribute("src") || el.src || "")
                : (el && el.src || "");
            if (_iSrc && _iSrc !== "about:blank" && !/^javascript:/i.test(_iSrc) && _iSrc !== "") {
                const _pOrigin = _xOrigin((globalThis.location && globalThis.location.href) || "");
                const _srcOrigin = _xOrigin(_iSrc);
                if (_srcOrigin !== _pOrigin) {
                    const _xo = _mkCrossOriginWindow(el, _pOrigin, _srcOrigin);
                    const _xoState = { contentWindow: _xo, contentDocument: null, _realmId: undefined, _processedSrcdoc: '', _xoOrigin: _srcOrigin };
                    _iframeState.set(el, _xoState);
                    _registerFrame(_xo, el);
                    return _xo;
                }
            }
        } catch (_) {}

        // ── Build the iframe document shell ──────────────────────────────
        // srcdoc iframes: expose the source text for
        // reads (`iframe.contentDocument.body.innerHTML`).
        let _srcdoc = "";
        try {
            if (el && typeof el.getAttribute === "function") {
                _srcdoc = el.getAttribute("srcdoc") || "";
            }
            // Also check direct JS property (set via el.srcdoc = "...") since
            // property assignment may not update the HTML attribute in our DOM.
            if (!_srcdoc && el && typeof el.srcdoc === "string") {
                _srcdoc = el.srcdoc;
            }
        } catch (_) {}
        const _mkHtmlMirror = (tag, inner) => ({
            tagName: tag.toUpperCase(),
            nodeType: 1,
            innerHTML: inner,
            outerHTML: "<" + tag + ">" + inner + "</" + tag + ">",
            textContent: "",
            children: [],
            childNodes: [],
            firstChild: null, lastChild: null,
            parentNode: null,
            getAttribute() { return null; },
            setAttribute() {},
            hasAttribute() { return false; },
            appendChild(_c) {},
            removeChild(_c) {},
        });
        const _docEl = _srcdoc ? _mkHtmlMirror("html", _srcdoc) : null;
        const _body = _srcdoc ? _mkHtmlMirror("body", _srcdoc) : null;
        const _head = _srcdoc ? _mkHtmlMirror("head", "") : null;
        const iframeDoc = {
            documentElement: _docEl,
            head: _head,
            body: _body,
            title: "",
            readyState: "complete",
            visibilityState: "visible",
            hidden: false,
            hasFocus() { return false; },
            querySelector() { return null; },
            querySelectorAll() { return new NodeList([]); },
            getElementById() { return null; },
            getElementsByTagName(tag) {
                const t = String(tag).toLowerCase();
                if (_srcdoc && t === "html" && _docEl) return new NodeList([_docEl]);
                if (_srcdoc && t === "body" && _body) return new NodeList([_body]);
                if (_srcdoc && t === "head" && _head) return new NodeList([_head]);
                return new NodeList([]);
            },
            createElement(tag) { return _document.createElement(tag); },
            createElementNS(ns, tag) { return _document.createElementNS(ns, tag); },
            createEvent(type) { return _document.createEvent(type); },
            createRange() { return _document.createRange(); },
            createTextNode(text) { return _document.createTextNode(text); },
            write(html) { return _document.write(html); },
            writeln(html) { return _document.writeln(html); },
            open() { return _document.open(); },
            close() { return _document.close(); },
        };

        // ── Screen mirror ─────────────────────────────────────────────────
        const _parentScreen = globalThis.screen || {};
        const _iframeScreen = {
            availWidth:  _parentScreen.availWidth  || 1920,
            availHeight: _parentScreen.availHeight || 1080,
            width:       _parentScreen.width       || 1920,
            height:      _parentScreen.height      || 1080,
            availLeft:   _parentScreen.availLeft   || 0,
            availTop:    _parentScreen.availTop    || 0,
            colorDepth:  _parentScreen.colorDepth  || 24,
            pixelDepth:  _parentScreen.pixelDepth  || 24,
            orientation: _parentScreen.orientation,
        };
        if (!/Firefox\/|Gecko\/20100101/.test(
            (typeof navigator !== "undefined" && navigator.userAgent) || ""
        )) {
            _iframeScreen.isExtended = false;
        }

        // ── Obtain the child window object ───────────────────────────────
        // PRIMARY PATH: genuine v8::Context child realm.
        // op_create_child_realm returns the child global:
        //   - Real, realm-distinct native intrinsics (Object/Function/… ≠ parent)
        //   - constructor.name === "Window" (set up in Rust)
        //   - Genuine-native Function.prototype.toString in child realm
        //   - self/window/globalThis/frames self-refs (set in Rust)
        // Matches real Chrome, where contentWindow is a genuine realm rather
        // than a Proxy or a parent alias.
        const _realmId = _nextRealmId++;
        let cw = null;
        try {
            const _got = ops.op_create_child_realm(_realmId);
            if (_got && typeof _got === "object") cw = _got;
        } catch (_) {}

        if (cw) {
            // ── Populate child realm with DOM/FP properties ───────────────
            // CRITICAL: use op_set_child_realm_prop for properties that must be
            // visible to code running INSIDE the child realm (e.g. srcdoc
            // script eval). Direct `cw.x = v` from parent JS goes to the global PROXY's
            // own dict; code inside the realm reads from the INNER global.
            // op_set_child_realm_prop enters the child ContextScope and calls
            // child_global.set() which forwards via [[Set]] to the inner global.
            const _sp = (k, v) => {
                try { ops.op_set_child_realm_prop(_realmId, k, v); } catch (_) {}
            };

            // iframeDoc back-reference to default view (set before _sp calls)
            try { iframeDoc.defaultView = cw; } catch (_) {}

            // Document
            _sp("document", iframeDoc);

            // Location stub — about:blank inherits the parent origin per HTML spec.
            // Some scripts read document.domain (= hostname) and
            // location.origin; empty values differ from real Chrome.
            const _pLoc = globalThis.location || {};
            _sp("location", {
                href: "about:blank",
                origin: _pLoc.origin || "null",
                pathname: "/",
                hash: "", search: "",
                host: _pLoc.host || "",
                hostname: _pLoc.hostname || "",
                port: _pLoc.port || "",
                protocol: _pLoc.protocol || "https:",
                assign() {}, replace() {}, reload() {},
                toString() { return "about:blank"; },
            });

            // Parent / top / name
            _sp("parent", globalThis);
            _sp("top", globalThis);
            _sp("name", "");

            // Screen mirror (some scripts read these from inside child realm)
            _sp("screen", _iframeScreen);
            _sp("availWidth",  _iframeScreen.availWidth);
            _sp("availHeight", _iframeScreen.availHeight);

            // Viewport dimensions
            _sp("innerWidth",   globalThis.innerWidth  || 1920);
            _sp("innerHeight",  globalThis.innerHeight || 1080);
            _sp("outerWidth",   globalThis.outerWidth  || 1920);
            _sp("outerHeight",  globalThis.outerHeight || 1080);
            _sp("scrollX", 0); _sp("scrollY", 0);
            _sp("pageXOffset", 0); _sp("pageYOffset", 0);
            // Window state properties some scripts expect to be present.
            _sp("closed", false);
            _sp("name", "");
            _sp("status", "");
            _sp("defaultStatus", "");
            _sp("screenTop", globalThis.screenTop || 0);
            _sp("screenLeft", globalThis.screenLeft || 0);
            _sp("screenX", globalThis.screenX || 0);
            _sp("screenY", globalThis.screenY || 0);
            // history stub — basic object so `.toString()` doesn't throw.
            _sp("history", { length: 0, state: null, scrollRestoration: "auto",
                back() {}, forward() {}, go() {}, pushState() {}, replaceState() {} });
            // Storage stubs — some scripts may call `.toString()` on these.
            const _storageStub = Object.create(null);
            Object.defineProperty(_storageStub, Symbol.toStringTag, { value: "Storage", configurable: true });
            _storageStub.length = 0;
            _storageStub.getItem = function getItem() { return null; };
            _storageStub.setItem = function setItem() {};
            _storageStub.removeItem = function removeItem() {};
            _storageStub.clear = function clear() {};
            _storageStub.key = function key() { return null; };
            try { _sp("localStorage", _storageStub); } catch (_) {}
            try { _sp("sessionStorage", _storageStub); } catch (_) {}
            // indexedDB — basic stub so typeof is "object".
            _sp("indexedDB", { open() {}, deleteDatabase() {}, databases() { return Promise.resolve([]); }, cmp() { return 0; } });
            // visualViewport — propagate from parent (some scripts may call .toString()).
            try { if (globalThis.visualViewport !== undefined) _sp("visualViewport", globalThis.visualViewport); } catch (_) {}

            // Event handler stubs — Chrome defines all on* handlers as null (data property,
            // enumerable:true) on the Window global. The child realm gets genuine V8 natives
            // but NOT these Window interface additions. Some scripts iterate the parent
            // window's enumerable properties and for each key check it in the child realm;
            // calling .toString() on the undefined value throws, while null.toString()
            // would throw too but with the correct Chrome-matching TypeError shape.
            // Setting them null here makes child[key] !== undefined for all on* keys.
            const _onHandlers = [
                'onabort','onafterprint','onanimationcancel','onanimationend',
                'onanimationiteration','onanimationstart','onappinstalled','onauxclick',
                'onbeforeinput','onbeforeinstallprompt','onbeforematch','onbeforeprint',
                'onbeforetoggle','onbeforeunload','onbeforexrselect','onblur',
                'oncancel','oncanplay','oncanplaythrough','onchange',
                'onclick','onclose','oncommand','oncontentvisibilityautostatechange',
                'oncontextlost','oncontextmenu','oncontextrestored','oncuechange',
                'ondblclick','ondrag','ondragend','ondragenter',
                'ondragleave','ondragover','ondragstart','ondrop',
                'ondurationchange','onemptied','onended','onfocus',
                'onformdata','ongamepadconnected','ongamepaddisconnected','ongotpointercapture',
                'onhashchange','oninput','oninvalid','onkeydown',
                'onkeypress','onkeyup','onlanguagechange','onload',
                'onloadeddata','onloadedmetadata','onloadstart','onlostpointercapture',
                'onmessage','onmessageerror','onmousedown','onmouseenter',
                'onmouseleave','onmousemove','onmouseout','onmouseover',
                'onmouseup','onmousewheel','onoffline','ononline',
                'onpagehide','onpagereveal','onpageshow','onpageswap',
                'onpause','onplay','onplaying','onpointercancel',
                'onpointerdown','onpointerenter','onpointerleave','onpointermove',
                'onpointerout','onpointerover','onpointerrawupdate','onpointerup','onpopstate',
                'onprogress','onratechange','onrejectionhandled','onreset',
                'onresize','onscroll','onscrollend','onscrollsnapchange',
                'onscrollsnapchanging','onsearch','onsecuritypolicyviolation','onseeked',
                'onseeking','onselect','onselectionchange','onselectstart',
                'onslotchange','onstalled','onstorage','onsubmit',
                'onsuspend','ontimeupdate','ontoggle','ontransitioncancel',
                'ontransitionend','ontransitionrun','ontransitionstart','onunhandledrejection',
                'onunload','onvolumechange','onwaiting','onwebkitanimationend',
                'onwebkitanimationiteration','onwebkitanimationstart','onwebkittransitionend','onwheel',
            ];
            for (const _oh of _onHandlers) {
                try { _sp(_oh, null); } catch (_) {}
            }

            // Blanket-copy ALL remaining enumerable parent-window properties to child
            // realm. Some scripts iterate parent window's enumerable props and
            // check them in child; any that are undefined in child cause errors.
            // Real Chrome child frames have the same complete set as parent.
            // We skip child-specific properties (document, location, self-refs) that
            // are already set above or will be overridden below with correct values.
            const _basSkip = new Set([
                'window','self','globalThis','frames','top','parent',
                'document','location','opener',
                'length',
                // Carefully configured below (accessor or child-specific value):
                'devicePixelRatio','navigator','fetch','postMessage',
                // Already set above:
                'screen','availWidth','availHeight','innerWidth','innerHeight',
                'outerWidth','outerHeight','scrollX','scrollY','pageXOffset','pageYOffset',
                'screenTop','screenLeft','screenX','screenY',
                'closed','name','status','defaultStatus',
                'history','localStorage','sessionStorage','indexedDB','visualViewport',
            ]);
            try {
                for (const _bk of Object.keys(globalThis)) {
                    if (_basSkip.has(_bk)) continue;
                    // Skip numeric frame indices (not enumerable in real Chrome iframes)
                    if (_bk.length <= 4 && /^\d+$/.test(_bk)) continue;
                    try {
                        const _bv = globalThis[_bk];
                        _sp(_bk, _bv !== undefined ? _bv : null);
                    } catch (_) {}
                }
            } catch (_) {}

            // devicePixelRatio: define as a native-tagged accessor so that
            // A script inspecting these sees both a proper descriptor (getter:fn,
            // not data) AND [native code] from Function.prototype.toString.
            // The eval runs inside the child realm so Symbol.for resolves via
            // the isolate-level global symbol registry (same symbol as parent).
            const _dprVal = globalThis.devicePixelRatio || 1;
            try {
                ops.op_eval_in_child_realm(_realmId,
                    `(function(){var _g=({g(){return ${_dprVal};}}).g;Object.defineProperty(_g,'name',{value:'get devicePixelRatio',configurable:true});__boSetNativeName(_g,'get devicePixelRatio');var _s=({s(v){Object.defineProperty(this,'devicePixelRatio',{value:v,writable:true,enumerable:true,configurable:true});}}).s;Object.defineProperty(_s,'name',{value:'set devicePixelRatio',configurable:true});__boSetNativeName(_s,'set devicePixelRatio');Object.defineProperty(globalThis,'devicePixelRatio',{get:_g,set:_s,enumerable:true,configurable:true});})();`
                );
            } catch (_) {
                _sp("devicePixelRatio", _dprVal);
            }

            // ── iframe EventTarget + bidirectional postMessage (FP-E1) ───────
            // The child v8::Context has a genuine MessageEvent but NO
            // addEventListener/dispatchEvent: those live on the parent's
            // EventTarget/Window prototype chain, which the own-enumerable
            // blanket-copy above never reaches. So a framed document's
            // `window.addEventListener('message', …)` threw (swallowed),
            // leaving the iframe unable to receive OR answer messages. That
            // both (a) gates real iframe-based challenge flows (which load
            // the challenge in an <iframe> and postMessage with it) and (b)
            // differs from real Chrome (real iframes expose these). Install a
            // native-shaped EventTarget backed
            // by a realm-local listener registry + a `__deliverMessage` hook the
            // parent uses to post INTO the realm. `parent`/`top` identity is
            // left untouched (set to globalThis above) — replies route via the
            // delivered event's `source` (the standard postMessage pattern), so
            // no `iframe.contentWindow.parent === window` FP invariant changes.
            try {
                ops.op_eval_in_child_realm(_realmId,
                    "(function(){var _L=Object.create(null);"
                    + "function _n(fn,nm){try{Object.defineProperty(fn,'name',{value:nm,configurable:true});__boSetNativeName(fn,nm);}catch(_){}return fn;}"
                    + "var ael=({ael(type,fn){if(!(typeof fn==='function'||(fn&&typeof fn.handleEvent==='function')))return;var t=String(type);(_L[t]||(_L[t]=[])).push(fn);}}).ael;"
                    + "var rel=({rel(type,fn){var a=_L[String(type)];if(a){var i=a.indexOf(fn);if(i>=0)a.splice(i,1);}}}).rel;"
                    + "var de=({de(ev){try{var t=ev&&ev.type;var a=_L[t];if(a)a.slice().forEach(function(h){try{(typeof h==='function'?h:h.handleEvent).call(globalThis,ev);}catch(_){}});"
                    + "var on=globalThis['on'+t];if(typeof on==='function'){try{on.call(globalThis,ev);}catch(_){}}}catch(_){}return true;}}).de;"
                    + "Object.defineProperty(globalThis,'addEventListener',{value:_n(ael,'addEventListener'),writable:true,configurable:true});"
                    + "Object.defineProperty(globalThis,'removeEventListener',{value:_n(rel,'removeEventListener'),writable:true,configurable:true});"
                    + "Object.defineProperty(globalThis,'dispatchEvent',{value:_n(de,'dispatchEvent'),writable:true,configurable:true});"
                    // Handed to the parent, which takes it off the global
                    // right after this snippet (see `_deliverIntoRealm`).
                    + "Object.defineProperty(globalThis,'__deliverMessage',{value:function(dataJson,origin,source){var data=JSON.parse(dataJson);Promise.resolve().then(function(){try{de(new MessageEvent('message',{data:data,origin:origin||'',source:source||null}));}catch(_){}});},configurable:true});})();"
                );
            } catch (_) {}

            // The child's message-delivery hook, kept here instead of on the
            // framed document's global.
            let _deliverIntoRealm = null;
            try {
                if (cw) {
                    _deliverIntoRealm = cw.__deliverMessage || null;
                    delete cw.__deliverMessage;
                }
            } catch (_) {}

            // child→parent reply target: a Proxy over the real parent window
            // whose ONLY override is postMessage — lands a 'message' on the MAIN
            // window with source === this iframe's contentWindow (cw), what
            // solvers assert (`event.source === iframe.contentWindow`). Exposed
            // to the framed doc as the delivered event's `source`, NOT as
            // `parent`, so the parent-identity invariant is preserved.
            const _parentOrigin = (globalThis.location && globalThis.location.origin) || "";
            const _postToParent = ({ postMessage(msg, origin) {
                Promise.resolve().then(() => {
                    try {
                        globalThis.dispatchEvent(new MessageEvent("message", {
                            data: msg,
                            origin: (origin && origin !== "*") ? String(origin) : _parentOrigin,
                            source: cw,
                        }));
                    } catch (_) {}
                });
            } }).postMessage;
            _setNativeName(_postToParent, "postMessage");
            let _msgSource = null;
            try {
                _msgSource = new Proxy(globalThis, {
                    get(t, p) { return (p === "postMessage") ? _postToParent : Reflect.get(t, p); },
                });
            } catch (_) { _msgSource = { postMessage: _postToParent }; }

            // parent→child: cw.postMessage(...) (and the framed doc's own
            // window.postMessage) deliver a 'message' INTO the child realm. Data
            // crosses the realm boundary as a JSON literal; the event's source
            // is the reply-routing proxy above.
            const _pm = ({ postMessage(msg, origin) {
                Promise.resolve().then(() => {
                    try {
                        if (!_deliverIntoRealm) return;
                        _deliverIntoRealm(
                            JSON.stringify(msg === undefined ? null : msg),
                            (origin && origin !== "*") ? String(origin) : _parentOrigin,
                            _msgSource,
                        );
                    } catch (_) {}
                });
            } }).postMessage;
            _setNativeName(_pm, "postMessage");
            _sp("postMessage", _pm);

            // Navigator: fresh instance proxying parent values.
            try {
                const _parentNav = globalThis.navigator;
                const _nav = Object.create(Object.prototype);
                for (const _k of [
                    "userAgent", "platform", "language", "languages",
                    "hardwareConcurrency", "deviceMemory", "maxTouchPoints",
                    "vendor", "vendorSub", "product", "productSub",
                    "appName", "appVersion", "appCodeName", "cookieEnabled",
                    "onLine", "doNotTrack", "pdfViewerEnabled",
                    "plugins", "mimeTypes",
                ]) {
                    try {
                        const _v = _parentNav[_k];
                        if (_v !== undefined) Object.defineProperty(_nav, _k, { value: _v, writable: true, configurable: true, enumerable: true });
                    } catch (_) {}
                }
                // webdriver: `false` in modern Chrome (property present,
                // value false; `undefined` would differ from real Chrome).
                // Some scripts check cw.navigator.webdriver; false is the
                // Chrome-faithful value.
                Object.defineProperty(_nav, 'webdriver', { value: false, writable: true, configurable: true, enumerable: true });
                _sp("navigator", _nav);
            } catch (_) {}

            // Own realm `fetch` — distinct reference (cw.fetch !== parent.fetch)
            try {
                const _ifetch = ({ fetch(...a) { return globalThis.fetch.apply(this, a); } }).fetch;
                Object.defineProperty(_ifetch, "length", { value: 1, configurable: true });
                _setNativeName(_ifetch, "fetch");
                _sp("fetch", _ifetch);
            } catch (_) {}

            // Copy key browser APIs that some scripts read from the child realm.
            // e.g. reading MediaSource.isTypeSupported from inside the child realm.
            const _apisToCopy = [
                'MediaSource', 'MediaSourceHandle', 'MediaCapabilities',
                'MediaRecorder', 'MediaStream', 'MediaStreamTrack',
                'HTMLVideoElement', 'HTMLAudioElement', 'HTMLMediaElement',
                'AudioContext', 'OfflineAudioContext',
                'RTCPeerConnection', 'RTCDataChannel',
                'Blob', 'File', 'FileReader',
                'URL', 'URLSearchParams',
                'WebSocket', 'Worker',
                'CSS', 'crypto', 'performance',
                'structuredClone', 'queueMicrotask', 'reportError',
                'crossOriginIsolated', 'isSecureContext', 'origin',
                'CustomEvent', 'Event', 'EventTarget',
                'PromiseRejectionEvent', 'ErrorEvent',
                'MessageChannel', 'MessagePort', 'MessageEvent',
                'MutationObserver', 'IntersectionObserver', 'ResizeObserver',
                'PerformanceObserver',
                'TextEncoder', 'TextDecoder',
                'AbortController', 'AbortSignal',
                'ReadableStream', 'WritableStream', 'TransformStream',
                'Request', 'Response', 'Headers', 'FormData',
                'XMLHttpRequest', 'DOMParser',
                'Node', 'Element', 'Document',
                'HTMLElement', 'DocumentFragment',
                'Notification',
                // Singleton constructors the npc/crs probes expect in child realm.
                'Navigator', 'Location', 'History', 'Screen',
                'Performance', 'Permissions', 'ScreenOrientation',
                // The canvas/graphics constructor surface. Without these,
                // an iframe child realm has `CanvasRenderingContext2D ===
                // undefined` (all ctx2d proto methods missing on the child
                // realm). A script that fetches such a constructor/method
                // from the child realm gets `undefined` and then accessing a
                // property on it throws `TypeError: Cannot read properties of
                // undefined`, which differs from real Chrome. Real Chrome
                // iframe realms expose the full set. Only names that are
                // genuine main-realm globals are copied (the loop skips
                // `undefined`), so this is Chrome-faithful, not a stub.
                'CanvasRenderingContext2D', 'HTMLCanvasElement',
                'OffscreenCanvas', 'ImageData', 'Path2D', 'ImageBitmap',
                'WebGLRenderingContext', 'WebGL2RenderingContext',
                'DOMMatrix', 'DOMMatrixReadOnly', 'DOMPoint',
                'DOMRect', 'DOMRectReadOnly',
            ];
            for (const _ak of _apisToCopy) {
                try {
                    const _v = globalThis[_ak];
                    if (_v !== undefined) _sp(_ak, _v);
                } catch (_) {}
            }

            // Some scripts read MediaSource.isTypeSupported from inside the
            // child realm. Wrap in IIFE to prevent __kms leaking into child realm globals
            // (some scripts detect unexpected global variables).
            // globalThis.X = Y inside an IIFE IS visible to subsequent op_eval_in_child_realm
            // calls because they all run in the same child v8::Context.
            try {
                ops.op_eval_in_child_realm(_realmId,
                    '(function(){\n' +
                    'var __kms=new Set(["video/mp4","video/webm","audio/mp4","audio/webm",' +
                    '"audio/mpeg","audio/aac","audio/x-m4a","audio/mp3","audio/x-wav",' +
                    '"audio/ogg","audio/acc","audio/mp4;codecs=\\"mp4a.40.2\\"",' +
                    '"video/mp4;codecs=\\"avc1.42E01E,mp4a.40.2\\"",' +
                    '"video/webm;codecs=\\"vp9\\""]);\n' +
                    'var _its=function isTypeSupported(t){if(typeof t!=="string")return false;var b=t.split(";")[0].trim();return __kms.has(t)||__kms.has(b);};\n' +
                    'if(typeof MediaSource==="undefined"||MediaSource===undefined){\n' +
                    'globalThis.MediaSource=function MediaSource(){throw new TypeError("Failed to construct \'MediaSource\': Illegal constructor");};\n' +
                    '}\n' +
                    'if(typeof MediaSource.isTypeSupported!=="function") MediaSource.isTypeSupported=_its;\n' +
                    'if(typeof MediaRecorder==="undefined"||MediaRecorder===undefined){\n' +
                    'globalThis.MediaRecorder=function MediaRecorder(){throw new TypeError("Failed to construct \'MediaRecorder\': Illegal constructor");};\n' +
                    '}\n' +
                    'if(typeof MediaRecorder.isTypeSupported!=="function") MediaRecorder.isTypeSupported=_its;\n' +
                    '})();\n'
                );
            } catch (_) {}

            // Align child realm globals with main window so the realms don't diverge.
            // Chrome without COOP/COEP: SharedArrayBuffer is disabled in all frames.
            // Our V8 child context natively has SAB; delete it to match.
            try {
                ops.op_eval_in_child_realm(_realmId,
                    'if(typeof SharedArrayBuffer!=="undefined"&&typeof globalThis.SharedArrayBuffer!=="undefined")' +
                    '{try{delete globalThis.SharedArrayBuffer;}catch(_){globalThis.SharedArrayBuffer=undefined;}}'
                );
            } catch (_) {}

            // Execute srcdoc scripts in the child realm.
            // Some scripts inject content via srcdoc to
            // run code inside the iframe. A real browser executes those
            // scripts; we extract and eval them in the child realm context.
            if (_srcdoc) {
                try {
                    const _scriptRe = /<script[^>]*>([\s\S]*?)<\/script>/gi;
                    let _m;
                    while ((_m = _scriptRe.exec(_srcdoc)) !== null) {
                        const _src = _m[1];
                        if (_src && _src.trim()) {
                            try { ops.op_eval_in_child_realm(_realmId, _src); } catch (_) {}
                        }
                    }
                } catch (_) {}
            }

            // ── Same-origin src document: fetch + execute ────────
            // Real iframe-based challenge flows
            // point the iframe at a same-origin URL whose document
            // runs the challenge and postMessages the result to the parent.
            // Cross-origin src already returned a SecurityError proxy above, so
            // any src reaching here is same-origin. Fetch the doc, reflect its
            // URL into the child realm's location (challenge scripts read
            // location.search for ?parentOrigin=…), and execute its scripts in
            // document order. Bounded + best-effort: a failed/slow fetch is
            // swallowed and the (empty) realm is returned — never hangs the nav.
            let _iSrcUrl2 = "";
            try {
                const _rawSrc2 = (el && typeof el.getAttribute === "function")
                    ? (el.getAttribute("src") || el.src || "") : (el && el.src || "");
                if (_rawSrc2 && _rawSrc2 !== "about:blank"
                    && !/^javascript:/i.test(_rawSrc2) && !/^data:/i.test(_rawSrc2)) {
                    try { _iSrcUrl2 = new URL(_rawSrc2, (globalThis.location && globalThis.location.href) || undefined).href; }
                    catch (_) { _iSrcUrl2 = _rawSrc2; }
                }
            } catch (_) {}
            if (_iSrcUrl2) {
                try {
                    let _u2 = null;
                    try { _u2 = new URL(_iSrcUrl2); } catch (_) {}
                    if (_u2) {
                        _sp("location", {
                            href: _u2.href, origin: _u2.origin, pathname: _u2.pathname,
                            search: _u2.search, hash: _u2.hash, host: _u2.host,
                            hostname: _u2.hostname, port: _u2.port, protocol: _u2.protocol,
                            assign() {}, replace() {}, reload() {},
                            toString() { return _u2.href; },
                        });
                    }
                    const _docHtml = ops.op_net_fetch_sync(_iSrcUrl2, (globalThis.location && globalThis.location.href) || "", "");
                    if (_docHtml && typeof _docHtml === "string" && _docHtml.length < 5000000) {
                        const _tagRe = /<script\b([^>]*)>([\s\S]*?)<\/script>/gi;
                        let _sm;
                        let _guard = 0;
                        while ((_sm = _tagRe.exec(_docHtml)) !== null && _guard++ < 64) {
                            const _attrs = _sm[1] || "";
                            const _inline = _sm[2] || "";
                            const _typeM = /\btype\s*=\s*["']?([^"'\s>]+)/i.exec(_attrs);
                            const _ty = _typeM ? _typeM[1].toLowerCase() : "";
                            if (_ty && _ty !== "text/javascript" && _ty !== "application/javascript" && _ty !== "module") continue;
                            const _srcM = /\bsrc\s*=\s*["']([^"']+)["']/i.exec(_attrs);
                            if (_srcM) {
                                let _eu = _srcM[1];
                                try { _eu = new URL(_eu, _iSrcUrl2).href; } catch (_) {}
                                try {
                                    const _code = ops.op_net_fetch_sync(_eu, _iSrcUrl2, "");
                                    if (_code && typeof _code === "string") {
                                        try { ops.op_eval_in_child_realm(_realmId, _code); } catch (_) {}
                                    }
                                } catch (_) {}
                            } else if (_inline && _inline.trim()) {
                                try { ops.op_eval_in_child_realm(_realmId, _inline); } catch (_) {}
                            }
                        }
                    }
                } catch (_) {}
            }

            state = { contentWindow: cw, contentDocument: iframeDoc, _realmId: _realmId, _processedSrcdoc: _srcdoc };
            _iframeState.set(el, state);
            _registerFrame(cw, el);
            return cw;
        }

        // ── FALLBACK: Proxy-based approach (if op unavailable) ───────────
        // Keeps existing behaviour when op_create_child_realm is not accessible
        // (e.g. worker runtime that doesn't load dom_extension).
        const remoteRealm = _buildRemoteRealm();
        const iframeLocals = {
            document: iframeDoc,
            location: { href: "about:blank" },
            parent: globalThis,
            top: globalThis,
            self: null,
            frames: [],
            screen: _iframeScreen,
            innerWidth:  globalThis.innerWidth  || 1920,
            innerHeight: globalThis.innerHeight || 1080,
            outerWidth:  globalThis.outerWidth  || 1920,
            outerHeight: globalThis.outerHeight || 1080,
            scrollX: 0, scrollY: 0, pageXOffset: 0, pageYOffset: 0,
            postMessage(msg, origin) {
                Promise.resolve().then(() => {
                    globalThis.dispatchEvent(new MessageEvent("message", { data: msg, origin: origin || "" }));
                });
            },
        };
        try {
            if (remoteRealm.Window && remoteRealm.Window.prototype) {
                Object.setPrototypeOf(iframeLocals, remoteRealm.Window.prototype);
            }
        } catch (_) {}
        try {
            const _ifetch = ({ fetch(...a) { return globalThis.fetch.apply(this, a); } }).fetch;
            Object.defineProperty(_ifetch, "length", { value: 1, configurable: true });
            _setNativeName(_ifetch, "fetch");
            iframeLocals.fetch = _ifetch;
        } catch (_) {}
        try {
            const _dg = ({ g() { return globalThis.devicePixelRatio || 1; } }).g;
            const _ds = ({ s(v) {
                Object.defineProperty(iframeLocals, "devicePixelRatio", {
                    value: v, writable: true, enumerable: true, configurable: true,
                });
            } }).s;
            Object.defineProperty(_dg, "name", { value: "get devicePixelRatio", configurable: true });
            _setNativeName(_dg, "get devicePixelRatio");
            Object.defineProperty(_ds, "name", { value: "set devicePixelRatio", configurable: true });
            _setNativeName(_ds, "set devicePixelRatio");
            Object.defineProperty(iframeLocals, "devicePixelRatio", {
                get: _dg, set: _ds, enumerable: true, configurable: true,
            });
        } catch (_) {}
        const iframeWindow = new Proxy(iframeLocals, {
            get(target, prop) {
                if (prop in target) return target[prop];
                if (typeof prop === "string" && prop in remoteRealm) return remoteRealm[prop];
                try { return globalThis[prop]; } catch { return undefined; }
            },
            has(target, prop) {
                return prop in target || prop in remoteRealm || prop in globalThis;
            },
            getOwnPropertyDescriptor(target, prop) {
                if (prop in target) {
                    return Object.getOwnPropertyDescriptor(target, prop);
                }
                if (typeof prop === "string" && prop in remoteRealm) {
                    return { value: remoteRealm[prop], writable: true, enumerable: true, configurable: true };
                }
                return undefined;
            },
        });
        iframeLocals.self = iframeWindow;
        iframeLocals.window = iframeWindow;
        iframeLocals.globalThis = iframeWindow;
        iframeLocals.frames = iframeWindow;
        iframeLocals.length = 0;
        state = { contentWindow: iframeWindow, contentDocument: iframeDoc };
        _iframeState.set(el, state);
        _registerFrame(iframeWindow, el);
        return iframeWindow;
    }
    function _getIframeDocument(el) {
        _getIframeWindow(el); // ensure state is built
        return _iframeState.get(el).contentDocument;
    }

    // Install on HTMLIFrameElement.prototype — covers parsed AND created iframes.
    if (typeof HTMLIFrameElement !== 'undefined') {
        Object.defineProperty(HTMLIFrameElement.prototype, 'contentWindow', {
            get: function() {
                return _getIframeWindow(this);
            },
            configurable: true,
            enumerable: true,
        });
        Object.defineProperty(HTMLIFrameElement.prototype, 'contentDocument', {
            get: function() { return _getIframeDocument(this); },
            configurable: true,
            enumerable: true,
        });
        // srcdoc setter: when a script sets iframe.srcdoc = "..." BEFORE the first
        // contentWindow access, the value lands on the element's own property dict
        // (no setter exists, so JS creates an own data property). Our fallback in
        // _getIframeWindow reads el.srcdoc if getAttribute("srcdoc") is empty.
        //
        // When srcdoc is set AFTER the first contentWindow access (child realm
        // already cached), this setter fires immediately and re-executes the scripts.
        const _srcdocValues = new WeakMap();
        Object.defineProperty(HTMLIFrameElement.prototype, 'srcdoc', {
            get: function() { return _srcdocValues.get(this) || this.getAttribute('srcdoc') || ''; },
            set: function(v) {
                _srcdocValues.set(this, String(v));
                const _st = _iframeState.get(this);
                if (_st && _st._realmId !== undefined && v && String(v) !== _st._processedSrcdoc) {
                    _st._processedSrcdoc = String(v);
                    try {
                        const _re = /<script[^>]*>([\s\S]*?)<\/script>/gi;
                        let _m3;
                        while ((_m3 = _re.exec(String(v))) !== null) {
                            const _s3 = _m3[1];
                            if (_s3 && _s3.trim()) {
                                try { ops.op_eval_in_child_realm(_st._realmId, _s3); } catch (_) {}
                            }
                        }
                    } catch (_) {}
                }
            },
            configurable: true,
            enumerable: true,
        });
    }

    // Keep the createElement customElements-upgrade hook — still needed for
    // user-defined custom elements.
    const _origCreateElement = Document.prototype.createElement;
    Document.prototype.createElement = function(tag) {
        const el = _origCreateElement.call(this, tag);
        const ceEntry = globalThis._customElementsRegistry && globalThis._customElementsRegistry.get(tag.toLowerCase());
        if (ceEntry) {
            Object.setPrototypeOf(el, ceEntry.constructor.prototype);
            try { ceEntry.constructor.call(el); } catch (e) { _bo.reportException(e); }
            el._ceUpgraded = true;
        }
        return el;
    };

    // ================================================================
    // Native-code mask sweep for every JS-defined Web API method.
    //
    // Without this, Function.prototype.toString called on attachShadow,
    // queueMicrotask, Document.createElement, etc. returns the literal
    // JS source — including our deno_core op names like
    // `op_dom_attach_shadow`. Real Chrome returns
    // `function NAME() { [native code] }`; without masking, scripts that
    // inspect these would see our op names and detect the difference.
    //
    // Strategy: walk every named own property of every Web API
    // prototype we define, find any function-typed values + getters +
    // setters, and apply _maskFunction. Idempotent — re-masking a
    // tagged function is a no-op.
    if (typeof globalThis._maskFunction === 'function') {
        const _mask = globalThis._maskFunction;
        const _walkProto = (ctor, ctorName) => {
            if (!ctor) return;
            try { _mask(ctor, ctorName); } catch (_) {}
            const proto = ctor.prototype;
            if (!proto) return;
            for (const key of Object.getOwnPropertyNames(proto)) {
                if (key === 'constructor') continue;
                const desc = Object.getOwnPropertyDescriptor(proto, key);
                if (!desc) continue;
                try {
                    if (typeof desc.value === 'function') _mask(desc.value, key);
                    if (typeof desc.get === 'function') _mask(desc.get, `get ${key}`);
                    if (typeof desc.set === 'function') _mask(desc.set, `set ${key}`);
                } catch (_) {}
            }
        };
        // Every JS-defined Web API class in this bootstrap, plus
        // siblings from window_bootstrap, fetch_bootstrap,
        // canvas_bootstrap, etc. Listed by name so the sweep is
        // conservative — only masks what we've verified exists.
        const _toMask = [
            'EventTarget', 'Node', 'Element', 'HTMLElement',
            'Document', 'HTMLDocument', 'DocumentFragment',
            'ShadowRoot', 'CharacterData', 'Text', 'Comment', 'Attr',
            'NodeList', 'HTMLCollection', 'NamedNodeMap',
            'DOMTokenList', 'CSSStyleDeclaration',
            // Window-bootstrap-defined classes that previously leaked
            // their JS source via Function.prototype.toString.
            'Bluetooth', 'StorageManager', 'SharedWorker',
            'WorkerGlobalScope', 'NetworkInformation', 'MediaDevices',
            'ServiceWorkerContainer', 'Permissions', 'PermissionStatus',
            'Notification', 'Clipboard', 'CredentialsContainer',
            'PresentationConnection', 'XRSystem', 'GPUAdapter',
            // Canvas/Audio
            'AudioContext', 'BaseAudioContext', 'OfflineAudioContext',
            'AudioWorkletNode', 'OscillatorNode', 'GainNode',
            'AnalyserNode', 'BiquadFilterNode', 'DynamicsCompressorNode',
            // Workers
            'Worker', 'BroadcastChannel', 'MessageChannel', 'MessagePort',
            // Media
            'MediaRecorder', 'MediaSource', 'MediaSession',
            // HTML element subclasses (mostly empty markers, but their
            // class source still leaks via toString without masking).
            'HTMLDivElement', 'HTMLSpanElement', 'HTMLParagraphElement',
            'HTMLAnchorElement', 'HTMLImageElement', 'HTMLCanvasElement',
            'HTMLScriptElement', 'HTMLStyleElement', 'HTMLLinkElement',
            'HTMLMetaElement', 'HTMLTableElement', 'HTMLIFrameElement',
            'HTMLBodyElement', 'HTMLHtmlElement', 'HTMLHeadElement',
            'HTMLInputElement', 'HTMLButtonElement', 'HTMLSelectElement',
            'HTMLTextAreaElement', 'HTMLFormElement', 'HTMLLabelElement',
            'HTMLOptionElement', 'HTMLUListElement', 'HTMLOListElement',
            'HTMLLIElement', 'HTMLHeadingElement', 'HTMLHRElement',
            'HTMLBRElement', 'HTMLPreElement', 'HTMLBlockquoteElement',
            'HTMLVideoElement', 'HTMLAudioElement', 'HTMLMediaElement',
            'HTMLSourceElement', 'HTMLTrackElement', 'HTMLPictureElement',
            'HTMLTemplateElement', 'HTMLSlotElement', 'HTMLDialogElement',
            'HTMLDetailsElement', 'HTMLProgressElement', 'HTMLMeterElement',
            ..._moreElementCtors.map(C => C.name),
        ];
        for (const name of _toMask) {
            const ctor = globalThis[name];
            if (typeof ctor === 'function') _walkProto(ctor, name);
        }

        // Top-level globalThis function-typed members that should be
        // native. queueMicrotask + fetch were the worst offenders —
        // both leaked their literal JS source via
        // Function.prototype.toString.
        const _topLevelFns = [
            'queueMicrotask', 'fetch', 'setTimeout', 'clearTimeout',
            'setInterval', 'clearInterval', 'requestAnimationFrame',
            'cancelAnimationFrame', 'requestIdleCallback', 'cancelIdleCallback',
            'structuredClone', 'reportError',
            'getComputedStyle', 'matchMedia', 'scroll', 'scrollTo', 'scrollBy',
            'alert', 'confirm', 'prompt', 'open', 'close', 'focus', 'blur',
            'postMessage', 'addEventListener', 'removeEventListener',
            'dispatchEvent',
        ];
        for (const name of _topLevelFns) {
            const fn = globalThis[name];
            if (typeof fn === 'function') {
                try { _mask(fn, name); } catch (_) {}
            }
        }
    }

    // Minimal window stub
    globalThis.window = globalThis;
    globalThis.self = globalThis;

    // Expose node-id resolution to sibling bootstrap files that need it
    // (event_bootstrap.js wires listeners by nodeId, not by Node identity;
    // window_bootstrap.js resolves a framed document's iframe by nodeId).
    // Installed non-enumerable; cleanup_bootstrap.js deletes __browser_oxide
    // before page scripts run. Callers must CAPTURE the helper during
    // their own bootstrap execution, not look it up per-call.
    // Reuses the object installed above, which already carries
    // _setCurrentScript and _baseUrl; a fresh object here dropped them.
    Object.defineProperty(globalThis, '__browser_oxide', {
        value: Object.assign(_boBridge, { _getNodeId, _wrapNode }),
        enumerable: false,
        configurable: true,
        writable: false,
    });

    // Warm-reuse DOM-registry reaper. Every registry below is module-private
    // and keyed by (or holding) state that belongs to ONE document, yet it
    // lives as long as the `JsRuntime`. On the cold path that is exactly the
    // life of the page, so nothing was ever pruned; on the warm path
    // (`PagePool` / `Page::navigate_warm`) `replace_dom` swaps the document
    // underneath them and they accumulate forever. See
    // `Page::reset_for_reuse`, which calls this.
    //
    // `_nodeCache` is doubly wrong across a swap: it is keyed by `nodeId`, and
    // node IDs restart at zero for the new document, so a surviving entry
    // hands the NEW page's node the OLD page's wrapper (with the old page's
    // expandos on it). The `WeakRef` values do not save us — an old wrapper
    // stays alive as long as any listener closure references it.
    Object.defineProperty(globalThis, '__resetDomRegistries', {
        value: function __resetDomRegistries() {
            _nodeCache.clear();
            _scrollState.clear();
            _syncFetchInFlight.clear();
            _startedScripts.clear();
            // Observers registered by the previous page's scripts. Pages
            // routinely never call `disconnect()`, so this only shrinks on
            // reuse — each retained observer pins its callback closure and
            // every observed target wrapper.
            _moObservers.length = 0;
            _appendedIframes.length = 0;
            _frameRegistry.length = 0;
            try { _bo.__ifAppendCount = 0; } catch (_) {}
            // Re-seed the document wrapper: `_wrapNode` must keep returning
            // the singleton `_document` for the document node id, which
            // `replace_dom` preserves.
            try { _nodeCache.set(ops.op_dom_document_node(), new WeakRef(_document)); } catch (_) {}
        },
        writable: true,
        configurable: true,
        enumerable: false,
    });
})(globalThis);
