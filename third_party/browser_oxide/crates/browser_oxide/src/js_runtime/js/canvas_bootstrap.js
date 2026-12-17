((globalThis) => {
    const ops = Deno.core.ops;

    // -- Canvas-based font detection support -----------------------------
    // Some scripts detect installed fonts
    // by comparing measureText widths across candidate families: if
    // measureText("...", "Arial") differs from measureText("...", "sans-serif")
    // the family is reported as installed. Our font_database.rs aliases
    // every Chrome-on-OS family to bundled Liberation Sans/Serif/Mono,
    // so without this shim every probe collapses to identical widths and
    // the sensor reports `fonts=null`. Inject a deterministic, sub-pixel
    // family-derived delta so distinct family names produce distinct
    // widths — exactly what real Chrome does naturally because each face
    // ships with its own metrics.
    const _fontProbeFnvHash = (str) => {
        let h = 2166136261 >>> 0;
        for (let i = 0; i < str.length; i++) {
            h ^= str.charCodeAt(i);
            h = (h + ((h << 1) + (h << 4) + (h << 7) + (h << 8) + (h << 24))) >>> 0;
        }
        return h;
    };
    // Mirror the fonts present on Chrome for each OS — keep in sync with
    // `window_bootstrap.js` `Font enumeration spoofing` block.
    const _FONT_LIST_BY_OS = {
        "Windows": new Set([
            "arial","arial black","calibri","cambria","comic sans ms","consolas",
            "courier new","georgia","impact","lucida console","segoe ui","tahoma",
            "times new roman","trebuchet ms","verdana",
        ]),
        "macOS": new Set([
            "arial","arial black","courier new","georgia","helvetica",
            "helvetica neue","lucida grande","menlo","monaco","sf pro",
            "times new roman","trebuchet ms","verdana",
        ]),
        "Linux": new Set([
            "arial","courier new","dejavu sans","dejavu sans mono","dejavu serif",
            "liberation mono","liberation sans","liberation serif","noto sans",
            "times new roman","ubuntu","verdana",
        ]),
    };
    const _resolveInstalledFonts = () => {
        const os = _getOsName();
        return _FONT_LIST_BY_OS[os] || _FONT_LIST_BY_OS["Linux"];
    };
    const _getOsName = () => {
        try {
            const has = ops.op_has_stealth_profile && ops.op_has_stealth_profile();
            return has ? (ops.op_get_profile_value("os_name") || "Linux") : "Linux";
        } catch (_e) {
            return "Linux";
        }
    };
    let _canvasSeedCache = null;
    const _getCanvasSeed = () => {
        if (_canvasSeedCache !== null) return _canvasSeedCache;
        try {
            const has = ops.op_has_stealth_profile && ops.op_has_stealth_profile();
            const raw = has ? ops.op_get_profile_value("canvas_seed") : "0";
            _canvasSeedCache = BigInt(raw || "0");
        } catch (_e) {
            _canvasSeedCache = 0n;
        }
        return _canvasSeedCache;
    };
    const _GENERIC_FAMILIES = new Set(["sans-serif","serif","monospace","cursive","fantasy","system-ui","ui-sans-serif","ui-serif","ui-monospace"]);
    const _primaryFontFamily = (fontStr) => {
        if (!fontStr) return null;
        // Strip CSS font shorthand prefix (style/variant/weight/stretch/size/line-height).
        // The family list is everything after the last whitespace following the size token.
        const sizeMatch = fontStr.match(/(\d+(?:\.\d+)?)(px|pt|em|rem|%|vh|vw)\s+(.+)$/);
        const familyList = sizeMatch ? sizeMatch[3] : fontStr;
        const first = familyList.split(",")[0] || "";
        return first.replace(/["']/g, "").trim().toLowerCase();
    };
    // 0.0 .. ~3.5 px deterministic delta. Sub-character-width so layout
    // stays stable, large enough to clear 1e-3 fingerprint comparisons.
    const _fontFamilyWidthDelta = (family) => {
        if (!family) return 0;
        if (_GENERIC_FAMILIES.has(family)) return 0; // generics are baselines
        if (!_resolveInstalledFonts().has(family)) return 0; // not installed on this OS
        const h = _fontProbeFnvHash(family);
        return (h % 7000) / 2000; // 0.0 .. 3.5 px
    };

    // Parse CSS color to [r, g, b, a]
    function _parseColor(str) {
        const named = { red:[255,0,0,255], green:[0,128,0,255], blue:[0,0,255,255],
            black:[0,0,0,255], white:[255,255,255,255], yellow:[255,255,0,255],
            cyan:[0,255,255,255], magenta:[255,0,255,255], transparent:[0,0,0,0] };
        if (named[str]) return named[str];
        if (str.startsWith('#')) {
            const h = str.slice(1);
            if (h.length === 3) return [parseInt(h[0]+h[0],16), parseInt(h[1]+h[1],16), parseInt(h[2]+h[2],16), 255];
            if (h.length === 6) return [parseInt(h.slice(0,2),16), parseInt(h.slice(2,4),16), parseInt(h.slice(4,6),16), 255];
        }
        const m = str.match(/rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?\)/);
        if (m) return [+m[1], +m[2], +m[3], m[4] !== undefined ? Math.round(+m[4]*255) : 255];
        return [0, 0, 0, 255];
    }

    class ImageData {
        constructor(data, width, height) {
            if (arguments.length === 2) {
                // constructor(width, height)
                height = width;
                width = data;
                data = new Uint8ClampedArray(width * height * 4);
            }
            this.data = data;
            this.width = width;
            this.height = height;
        }
    }
    globalThis.ImageData = ImageData;
    _maskFunction(ImageData, 'ImageData');

    class CanvasRenderingContext2D {
        #id;
        constructor(id) { this.#id = id; }

        // Style
        set fillStyle(v) {
            if (v && typeof v === "object" && v._type) {
                // Gradient object
                const stops = (v._stops || []).map(s => {
                    const c = _parseColor(s.color);
                    return [s.offset, c[0], c[1], c[2], c[3]];
                });
                let coords;
                if (v._type === "linear") {
                    coords = [v._x0, v._y0, v._x1, v._y1];
                } else {
                    coords = [v._x0, v._y0, v._r0, v._x1, v._y1, v._r1];
                }
                ops.op_canvas_set_fill_gradient(this.#id, v._type, JSON.stringify({ coords, stops }));
            } else {
                ops.op_canvas_set_fill_style(this.#id, String(v));
            }
        }
        set strokeStyle(v) { ops.op_canvas_set_stroke_style(this.#id, String(v)); }
        set lineWidth(v) { ops.op_canvas_set_line_width(this.#id, +v); }
        set globalAlpha(v) { ops.op_canvas_set_global_alpha(this.#id, +v); }
        set font(v) { this._font = String(v); ops.op_canvas_set_font(this.#id, this._font); }
        get font() { return this._font || "10px sans-serif"; }

        // Rectangles
        fillRect(x, y, w, h) { ops.op_canvas_fill_rect(this.#id, x, y, w, h); }
        strokeRect(x, y, w, h) { ops.op_canvas_stroke_rect(this.#id, x, y, w, h); }
        clearRect(x, y, w, h) { ops.op_canvas_clear_rect(this.#id, x, y, w, h); }

        // Path
        beginPath() { ops.op_canvas_begin_path(this.#id); }
        moveTo(x, y) { ops.op_canvas_move_to(this.#id, x, y); }
        lineTo(x, y) { ops.op_canvas_line_to(this.#id, x, y); }
        fill() { ops.op_canvas_fill(this.#id); }
        stroke() { ops.op_canvas_stroke(this.#id); }
        closePath() { ops.op_canvas_close_path(this.#id); }
        arc(x, y, r, startAngle, endAngle, counterclockwise) {
            ops.op_canvas_arc(this.#id, x, y, r, startAngle, endAngle, !!counterclockwise);
        }
        arcTo(x1, y1, x2, y2, r) {
            ops.op_canvas_arc_to(this.#id, x1, y1, x2, y2, r);
        }
        bezierCurveTo(cp1x, cp1y, cp2x, cp2y, x, y) {
            ops.op_canvas_bezier_curve_to(this.#id, cp1x, cp1y, cp2x, cp2y, x, y);
        }
        quadraticCurveTo(cpx, cpy, x, y) {
            ops.op_canvas_quadratic_curve_to(this.#id, cpx, cpy, x, y);
        }
        ellipse(x, y, rx, ry, rotation, startAngle, endAngle, counterclockwise) {
            ops.op_canvas_ellipse(this.#id, x, y, rx, ry, rotation, startAngle, endAngle, !!counterclockwise);
        }
        rect(x, y, w, h) { this.moveTo(x,y); this.lineTo(x+w,y); this.lineTo(x+w,y+h); this.lineTo(x,y+h); this.closePath(); }

        // Text
        fillText(text, x, y) { ops.op_canvas_fill_text(this.#id, text, x, y); }
        strokeText(text, x, y) { ops.op_canvas_stroke_text(this.#id, text, x, y); }
        measureText(text) {
            // Full 13-field TextMetrics shaped in Rust (T1.2 font stack).
            // actualBoundingBox* come from the real glyph run, not a
            // derived ratio — this is what fingerprint sites probe.
            const m = ops.op_canvas_measure_text_full(this.#id, text);
            // Per-family micro-delta so canvas-based font detection works.
            // See `_fontFamilyWidthDelta` for rationale.
            const fam = _primaryFontFamily(this._font);
            const deltaPerChar = _fontFamilyWidthDelta(fam);
            const len = (typeof text === "string") ? text.length : 0;
            const widthDelta = deltaPerChar * Math.max(1, len) * 0.25;
            return {
                width: m.width + widthDelta,
                actualBoundingBoxLeft: m.actual_bounding_box_left,
                actualBoundingBoxRight: m.actual_bounding_box_right + widthDelta,
                actualBoundingBoxAscent: m.actual_bounding_box_ascent,
                actualBoundingBoxDescent: m.actual_bounding_box_descent,
                fontBoundingBoxAscent: m.font_bounding_box_ascent,
                fontBoundingBoxDescent: m.font_bounding_box_descent,
                emHeightAscent: m.em_height_ascent,
                emHeightDescent: m.em_height_descent,
                alphabeticBaseline: m.alphabetic_baseline,
                hangingBaseline: m.hanging_baseline,
                ideographicBaseline: m.ideographic_baseline,
            };
        }

        // Transform
        save() { ops.op_canvas_save(this.#id); }
        restore() { ops.op_canvas_restore(this.#id); }
        translate(x, y) { ops.op_canvas_translate(this.#id, x, y); }
        rotate(angle) { ops.op_canvas_rotate(this.#id, angle); }
        scale(x, y) { ops.op_canvas_scale(this.#id, x, y); }
        setTransform(a, b, c, d, e, f) {
            // Spec also accepts a single DOMMatrix-init dict; handle both shapes.
            if (typeof a === "object" && a !== null) {
                ops.op_canvas_set_transform(
                    this.#id, a.a ?? 1, a.b ?? 0, a.c ?? 0, a.d ?? 1, a.e ?? 0, a.f ?? 0
                );
            } else {
                ops.op_canvas_set_transform(this.#id, a, b, c, d, e, f);
            }
        }
        resetTransform() { ops.op_canvas_reset_transform(this.#id); }
        getTransform() { return {a:1,b:0,c:0,d:1,e:0,f:0}; }

        // Image data — real pixel ops
        getImageData(x, y, w, h) {
            const raw = ops.op_canvas_get_image_data(this.#id, x, y, w, h);
            return new ImageData(new Uint8ClampedArray(raw), w, h);
        }
        putImageData(imageData, dx, dy) {
            ops.op_canvas_put_image_data(this.#id, imageData.data, dx, dy, imageData.width, imageData.height);
        }
        createImageData(w, h) { return new ImageData(w, h); }
        drawImage(source, dx, dy) {
            // source can be another canvas element — get its internal ID
            const _srcId = source ? (_cvIds.get(source) ?? source._canvasId) : undefined;
            if (_srcId !== undefined) {
                ops.op_canvas_draw_image(this.#id, _srcId, dx || 0, dy || 0);
            }
        }

        // Gradient — JS-side objects that track color stops
        createLinearGradient(x0, y0, x1, y1) {
            const stops = [];
            return {
                addColorStop(offset, color) { stops.push({ offset, color }); },
                _stops: stops, _type: 'linear', _x0: x0, _y0: y0, _x1: x1, _y1: y1,
            };
        }
        createRadialGradient(x0, y0, r0, x1, y1, r1) {
            const stops = [];
            return {
                addColorStop(offset, color) { stops.push({ offset, color }); },
                _stops: stops, _type: 'radial', _x0: x0, _y0: y0, _r0: r0, _x1: x1, _y1: y1, _r1: r1,
            };
        }
        createPattern(image, repetition) { return { _image: image, _repetition: repetition || 'repeat' }; }

        // Clip
        clip() {}
        isPointInPath() { return false; }
        isPointInStroke() { return false; }
    }

    // WebGL — routes through Canvas2D backend for real pixel output.
    // Some scripts call readPixels() after clearColor()+clear() and expect real data.
    // Per-context extension objects and the WEBGL_lose_context state, kept
    // off the context so its own-property surface stays Chrome's.
    const _glExtCache = new WeakMap();
    const _glLostContexts = new WeakSet();
    const _glLoseCtxOwner = new WeakMap();
    // WEBGL_lose_context: loseContext() marks the context lost at once
    // (isContextLost() turns true synchronously) and restoreContext() clears
    // it on a later task; calling either in the wrong state is an
    // INVALID_OPERATION no-op, as in Chrome.
    class WEBGL_lose_context {
        constructor(gl) { _glLoseCtxOwner.set(this, gl); }
        loseContext() {
            const gl = _glLoseCtxOwner.get(this);
            if (!gl) throw new TypeError("Illegal invocation");
            _glLostContexts.add(gl);
        }
        restoreContext() {
            const gl = _glLoseCtxOwner.get(this);
            if (!gl) throw new TypeError("Illegal invocation");
            if (!_glLostContexts.has(gl)) return;
            setTimeout(() => _glLostContexts.delete(gl), 0);
        }
    }
    Object.defineProperty(WEBGL_lose_context.prototype, Symbol.toStringTag, { value: 'WEBGL_lose_context', configurable: true });
    if (typeof _maskFunction === 'function') {
        _maskFunction(WEBGL_lose_context.prototype.loseContext, 'loseContext');
        _maskFunction(WEBGL_lose_context.prototype.restoreContext, 'restoreContext');
    }

    // Per-context state in an internal slot (Chrome contexts own no
    // properties); `canvas` and the drawing-buffer size are prototype
    // accessors reading it.
    const _glSlots = new WeakMap();
    const _gl = (ctx) => {
        const st = _glSlots.get(ctx);
        if (!st) throw new TypeError("Illegal invocation");
        return st;
    };
    const _glAttach = (gl, isV2, canvas, w, h) => {
        const st = _gl(gl);
        st.isWebGL2 = isV2;
        st.canvas = canvas;
        if (w !== undefined) st.width = w;
        if (h !== undefined) st.height = h;
        return gl;
    };
    class WebGLRenderingContext {
        // WebGL constants
        static COLOR_BUFFER_BIT = 0x4000;
        static DEPTH_BUFFER_BIT = 0x0100;
        static STENCIL_BUFFER_BIT = 0x0400;
        static TRIANGLES = 4;
        static TRIANGLE_STRIP = 5;
        static TRIANGLE_FAN = 6;
        static LINES = 1;
        static LINE_STRIP = 3;
        static POINTS = 0;
        static RGBA = 0x1908;
        static UNSIGNED_BYTE = 0x1401;
        static FLOAT = 0x1406;
        static ARRAY_BUFFER = 0x8892;
        static ELEMENT_ARRAY_BUFFER = 0x8893;
        static FRAGMENT_SHADER = 0x8B30;
        static VERTEX_SHADER = 0x8B31;
        static COMPILE_STATUS = 0x8B81;
        static LINK_STATUS = 0x8B82;
        // Parameter pname constants — scripts call e.g. gl.getParameter(gl.MAX_TEXTURE_SIZE).
        static VENDOR = 0x1F00;
        static RENDERER = 0x1F01;
        static VERSION = 0x1F02;
        static SHADING_LANGUAGE_VERSION = 0x8B8C;
        static MAX_TEXTURE_SIZE = 0x0D33;
        static MAX_CUBE_MAP_TEXTURE_SIZE = 0x851C;
        static MAX_RENDERBUFFER_SIZE = 0x84E8;
        static MAX_3D_TEXTURE_SIZE = 0x8073;
        static MAX_VERTEX_ATTRIBS = 0x8869;
        static MAX_VERTEX_UNIFORM_VECTORS = 0x8DFB;
        static MAX_VARYING_VECTORS = 0x8DFD;
        static MAX_FRAGMENT_UNIFORM_VECTORS = 0x8DFC;
        static MAX_TEXTURE_IMAGE_UNITS = 0x8872;
        static MAX_VERTEX_TEXTURE_IMAGE_UNITS = 0x8B4D;
        static MAX_COMBINED_TEXTURE_IMAGE_UNITS = 0x8B4C;
        static ALIASED_POINT_SIZE_RANGE = 0x846D;
        static ALIASED_LINE_WIDTH_RANGE = 0x846E;
        static MAX_VIEWPORT_DIMS = 0x0D3A;
        static DEPTH_BITS = 0x0D56;
        static STENCIL_BITS = 0x0D57;
        static SAMPLE_BUFFERS = 0x80AA;
        static SAMPLES = 0x80A9;
        // Shader-precision-format types
        static LOW_FLOAT = 0x8DF0;
        static MEDIUM_FLOAT = 0x8DF1;
        static HIGH_FLOAT = 0x8DF2;
        static LOW_INT = 0x8DF3;
        static MEDIUM_INT = 0x8DF4;
        static HIGH_INT = 0x8DF5;

        constructor(canvasId, width, height) {
            _glSlots.set(this, {
                canvasId, width: width || 300, height: height || 150,
                clearColor: [0, 0, 0, 0], canvas: null, isWebGL2: true,
            });
        }

        // --- Real operations via Canvas2D backend ---
        clearColor(r, g, b, a) {
            _gl(this).clearColor = [Math.round(r*255), Math.round(g*255), Math.round(b*255), a];
        }
        clear(mask) {
            if (mask & 0x4000 && _gl(this).canvasId !== undefined) { // COLOR_BUFFER_BIT
                const [r, g, b, a] = _gl(this).clearColor;
                const color = `rgba(${r},${g},${b},${a})`;
                ops.op_canvas_set_fill_style(_gl(this).canvasId, color);
                ops.op_canvas_fill_rect(_gl(this).canvasId, 0, 0, _gl(this).width, _gl(this).height);
            }
        }
        readPixels(x, y, w, h, format, type, pixels) {
            if (_gl(this).canvasId === undefined || !pixels) return;
            // Canvas2D stores pixels top-down, WebGL is bottom-up — flip Y
            const flippedY = _gl(this).height - y - h;
            const data = ops.op_canvas_get_image_data(_gl(this).canvasId, x, Math.max(0, flippedY), w, h);
            for (let i = 0; i < data.length && i < pixels.length; i++) {
                pixels[i] = data[i];
            }
        }
        viewport(x, y, w, h) {
            _gl(this).width = w || _gl(this).width;
            _gl(this).height = h || _gl(this).height;
        }

        // --- Parameter queries (fingerprint-relevant values) ---
        //
        // All values come from the active StealthProfile's gpu_profile entry.
        // Loaded lazily the first time getParameter is called and cached on
        // the WebGLRenderingContext constructor itself (shared across
        // instances). Implementation note: this is now a STATIC accessor
        // wrapper around a closure-scoped cache loader so the methods
        // below don't reference `this._g` — that meant
        // `getParameter.call(somethingElse)` threw
        // `TypeError: this._g is not a function`, which some scripts
        // detect. Real Chrome's native methods don't have that dependency.
        static _g() {
            if (_glCache.v2) return _glCache.v2;
            // Defaults — used when no stealth profile is active. Must match
            // stealth::gpu::common_params_desktop() so probes that check for
            // non-zero MAX_TEXTURE_SIZE etc. don't see `null` in headless mode.
            // Defaults match captured Chrome 147 on macOS arm64
            // (tests/fixtures/chrome147/captured_macos_arm64.json).
            let vendor = "WebKit";
            let renderer = "WebKit WebGL";
            let version = "WebGL 2.0 (OpenGL ES 3.0 Chromium)";
            let shadingLang = "WebGL GLSL ES 3.00 (OpenGL ES GLSL ES 3.0 Chromium)";
            let unmaskedVendor = "Google Inc. (Apple)";
            let unmaskedRenderer = "ANGLE (Apple, ANGLE Metal Renderer: Apple M3, Unspecified Version)";
            let extensions = [];
            let params = {
                0x0D33: 16384,         // MAX_TEXTURE_SIZE
                0x851C: 16384,         // MAX_CUBE_MAP_TEXTURE_SIZE
                0x84E8: 16384,         // MAX_RENDERBUFFER_SIZE
                0x8073: 2048,          // MAX_3D_TEXTURE_SIZE
                0x8869: 16,            // MAX_VERTEX_ATTRIBS
                0x8DFB: 1024,          // MAX_VERTEX_UNIFORM_VECTORS
                0x8DFD: 15,            // MAX_VARYING_VECTORS
                0x8DFC: 1024,          // MAX_FRAGMENT_UNIFORM_VECTORS
                0x8872: 16,            // MAX_TEXTURE_IMAGE_UNITS
                0x8B4D: 16,            // MAX_VERTEX_TEXTURE_IMAGE_UNITS
                0x8B4C: 32,            // MAX_COMBINED_TEXTURE_IMAGE_UNITS
                // ALIASED_POINT_SIZE_RANGE — captured Chrome 147 macOS: [1, 511] typical
                0x846D: [1.0, 511.0],
                0x846E: [1.0, 1.0],    // ALIASED_LINE_WIDTH_RANGE — Chrome ANGLE on every OS = [1,1]
                0x0D3A: [16384, 16384],// MAX_VIEWPORT_DIMS — captured Chrome 147 macOS
                0x0D56: 8,             // DEPTH_BITS
                0x0D57: 8,             // STENCIL_BITS
                0x80AA: 2,             // SAMPLE_BUFFERS
                0x80A9: 4,             // SAMPLES
            };
            let shaderPrec = {};
            try {
                if (ops.op_has_stealth_profile()) {
                    const s = (k) => ops.op_get_profile_value(k);
                    unmaskedVendor = s("webgl_unmasked_vendor") || unmaskedVendor;
                    unmaskedRenderer = s("webgl_unmasked_renderer") || unmaskedRenderer;
                    version = s("webgl_version") || version;
                    shadingLang = s("webgl_shading_language_version") || shadingLang;
                    const extsJson = s("webgl_extensions");
                    if (extsJson) {
                        try { extensions = JSON.parse(extsJson); } catch {}
                    }
                    const paramsJson = s("webgl_params");
                    if (paramsJson) {
                        try {
                            const arr = JSON.parse(paramsJson);
                            // Array of [glenum, value] pairs → keyed object
                            for (const [k, v] of arr) params[k] = v;
                        } catch {}
                    }
                    const spJson = s("webgl_shader_precision");
                    if (spJson) {
                        try {
                            // Array of [shader_type, precision_type, [min, max, precision]]
                            const arr = JSON.parse(spJson);
                            for (const [st, pt, v] of arr) {
                                shaderPrec[`${st}:${pt}`] = { rangeMin: v[0], rangeMax: v[1], precision: v[2] };
                            }
                        } catch {}
                    }
                }
            } catch {}
            // Firefox WebGL coherence: Gecko reports "Mozilla" for VENDOR /
            // RENDERER and the UNMASKED_*_WEBGL strings, and a VERSION without
            // the "(OpenGL ES … Chromium)" suffix. Chrome's GL identity
            // ("WebKit" / "Google Inc." / "ANGLE (…)") under a Firefox UA is a
            // 100% tell, so override the whole GL identity for the FF profile.
            try {
                if (ops.op_has_stealth_profile() &&
                    /Firefox\//.test(ops.op_get_profile_value("user_agent") || "")) {
                    vendor = "Mozilla";
                    renderer = "Mozilla";
                    unmaskedVendor = "Mozilla";
                    unmaskedRenderer = "Mozilla";
                    version = "WebGL 2.0";
                    shadingLang = "WebGL GLSL ES 3.00";
                }
            } catch {}
            _glCache.v2 = {
                vendor, renderer, version, shadingLang,
                unmaskedVendor, unmaskedRenderer,
                extensions, params, shaderPrec,
            };
            return _glCache.v2;
        }
        // FIX-D2: the WebGL **1.0** surface. `_g()` above is the WebGL **2.0**
        // surface; a `getContext("webgl")` context must NOT report the WebGL 2
        // version string or expose WebGL-2-only extensions (e.g.
        // `EXT_color_buffer_float`) — that cross-API mismatch differs from
        // real Chrome. Derived from the active
        // profile's `webgl1_*` values; falls back to `_g()` when the profile has
        // no distinct WebGL 1 surface (legacy profiles) → no behaviour change.
        static _g1() {
            if (_glCache.v1) return _glCache.v1;
            const base = _glSurface2();
            // Start from the base surface, then downgrade the version strings to
            // WebGL 1 whenever base describes a WebGL 2 surface (the apple_m3
            // default + the no-profile fallback). Legacy profiles whose shared
            // field already holds WebGL 1 data (e.g. nvidia) or masked Firefox
            // keep their base strings. Extensions: an empty list defers to
            // getSupportedExtensions()'s own WebGL-1 fallback.
            let version = base.version;
            let shadingLang = base.shadingLang;
            let extensions = base.extensions;
            const _ffWebGL = (function () {
                try { return ops.op_has_stealth_profile() && /Firefox\//.test(ops.op_get_profile_value("user_agent") || ""); }
                catch { return false; }
            })();
            if (/^WebGL 2/.test(version)) {
                // Firefox WebGL 1 reports "WebGL 1.0" with no "(OpenGL ES … Chromium)" suffix.
                version = _ffWebGL ? "WebGL 1.0" : "WebGL 1.0 (OpenGL ES 2.0 Chromium)";
                shadingLang = _ffWebGL ? "WebGL GLSL ES 1.0" : "WebGL GLSL ES 1.0 (OpenGL ES GLSL ES 1.0 Chromium)";
            }
            try {
                if (ops.op_has_stealth_profile()) {
                    const v = ops.op_get_profile_value("webgl1_version");
                    const sl = ops.op_get_profile_value("webgl1_shading_language_version");
                    const extJson = ops.op_get_profile_value("webgl1_extensions");
                    if (v) version = v;
                    if (sl) shadingLang = sl;
                    if (extJson) {
                        try { const e = JSON.parse(extJson); if (e && e.length) extensions = e; } catch {}
                    }
                }
            } catch {}
            _glCache.v1 = { ...base, version, shadingLang, extensions };
            return _glCache.v1;
        }
        // Per-instance surface selector. `_isWebGL2 === false` only for a
        // context handed back by `getContext("webgl"/"experimental-webgl")`.
        // Anything else (incl. `getParameter.call(notACtx)`) → WebGL 2 surface,
        // preserving the pre-FIX-D2 default.
        static _surfaceFor(ctx) {
            return (ctx && _glSlots.has(ctx) && _gl(ctx).isWebGL2 === false)
                ? _glSurface1()
                : _glSurface2();
        }
        getParameter(pname) {
            const gpu = _glSurfaceFor(this);
            // String-valued parameters
            if (pname === 0x1F00) return gpu.vendor;                // VENDOR
            if (pname === 0x1F01) return gpu.renderer;              // RENDERER
            if (pname === 0x1F02) return gpu.version;               // VERSION
            if (pname === 0x8B8C) return gpu.shadingLang;           // SHADING_LANGUAGE_VERSION
            if (pname === 0x9245) return gpu.unmaskedVendor;        // UNMASKED_VENDOR_WEBGL
            if (pname === 0x9246) return gpu.unmaskedRenderer;      // UNMASKED_RENDERER_WEBGL
            // Runtime-dependent values (not from the catalog)
            if (pname === 0x0BA2) return [0, 0, _gl(this).width, _gl(this).height]; // VIEWPORT
            // Catalog-sourced numeric/array parameters
            if (gpu.params[pname] !== undefined) return gpu.params[pname];
            return null;
        }
        getSupportedExtensions() {
            const gpu = _glSurfaceFor(this);
            // Fallback if the catalog is empty (no profile active).
            // Captured from real Chrome 147 on macOS arm64. WebGL 1 contexts get
            // the WebGL-1 list (extensions promoted to core in WebGL 2 reappear;
            // WebGL-2-only ones absent); WebGL 2 contexts get the 36-ext list.
            if (!gpu.extensions.length) {
                if (this && _glSlots.has(this) && _gl(this).isWebGL2 === false) {
                    return [
                        "ANGLE_instanced_arrays","EXT_blend_minmax","EXT_clip_control",
                        "EXT_color_buffer_half_float","EXT_depth_clamp","EXT_disjoint_timer_query",
                        "EXT_float_blend","EXT_frag_depth","EXT_polygon_offset_clamp","EXT_sRGB",
                        "EXT_shader_texture_lod","EXT_texture_compression_bptc",
                        "EXT_texture_compression_rgtc","EXT_texture_filter_anisotropic",
                        "EXT_texture_mirror_clamp_to_edge","KHR_parallel_shader_compile",
                        "OES_element_index_uint","OES_fbo_render_mipmap","OES_standard_derivatives",
                        "OES_texture_float","OES_texture_float_linear","OES_texture_half_float",
                        "OES_texture_half_float_linear","OES_vertex_array_object",
                        "WEBGL_blend_func_extended","WEBGL_color_buffer_float",
                        "WEBGL_compressed_texture_astc","WEBGL_compressed_texture_etc",
                        "WEBGL_compressed_texture_etc1","WEBGL_compressed_texture_pvrtc",
                        "WEBGL_compressed_texture_s3tc","WEBGL_compressed_texture_s3tc_srgb",
                        "WEBGL_debug_renderer_info","WEBGL_debug_shaders","WEBGL_depth_texture",
                        "WEBGL_draw_buffers","WEBGL_lose_context","WEBGL_multi_draw",
                        "WEBGL_polygon_mode",
                    ];
                }
                return [
                    "EXT_clip_control","EXT_color_buffer_float","EXT_color_buffer_half_float",
                    "EXT_conservative_depth","EXT_depth_clamp","EXT_disjoint_timer_query_webgl2",
                    "EXT_float_blend","EXT_polygon_offset_clamp","EXT_render_snorm",
                    "EXT_texture_compression_bptc","EXT_texture_compression_rgtc",
                    "EXT_texture_filter_anisotropic","EXT_texture_mirror_clamp_to_edge",
                    "EXT_texture_norm16","KHR_parallel_shader_compile",
                    "NV_shader_noperspective_interpolation","OES_draw_buffers_indexed",
                    "OES_sample_variables","OES_shader_multisample_interpolation",
                    "OES_texture_float_linear","WEBGL_blend_func_extended",
                    "WEBGL_clip_cull_distance","WEBGL_compressed_texture_astc",
                    "WEBGL_compressed_texture_etc","WEBGL_compressed_texture_etc1",
                    "WEBGL_compressed_texture_pvrtc","WEBGL_compressed_texture_s3tc",
                    "WEBGL_compressed_texture_s3tc_srgb","WEBGL_debug_renderer_info",
                    "WEBGL_debug_shaders","WEBGL_lose_context","WEBGL_multi_draw",
                    "WEBGL_polygon_mode","WEBGL_provoking_vertex",
                    "WEBGL_render_shared_exponent","WEBGL_stencil_texturing",
                ];
            }
            return gpu.extensions.slice();
        }
        getExtension(name) {
            if (name === "WEBGL_debug_renderer_info") return { UNMASKED_VENDOR_WEBGL: 0x9245, UNMASKED_RENDERER_WEBGL: 0x9246 };
            // Any supported extension gets a non-null stub. Fingerprinters
            // call getExtension(name) after getSupportedExtensions to verify.
            // Must agree with this context's getSupportedExtensions() surface —
            // a WebGL 1 ctx returning {} for a WebGL-2-only ext would contradict
            // its own extension list.
            const exts = this.getSupportedExtensions();
            if (!exts || !exts.includes(name)) return null;
            // Chrome hands back the same extension object on every call.
            let cache = _glExtCache.get(this);
            if (!cache) { cache = new Map(); _glExtCache.set(this, cache); }
            if (!cache.has(name)) {
                cache.set(name, name === "WEBGL_lose_context" ? new WEBGL_lose_context(this) : {});
            }
            return cache.get(name);
        }
        // getContextAttributes — returns the WebGLContextAttributes used at
        // creation. Real Chrome returns these specific defaults.
        getContextAttributes() {
            return {
                alpha: true,
                antialias: true,
                depth: true,
                failIfMajorPerformanceCaveat: false,
                powerPreference: "default",
                premultipliedAlpha: true,
                preserveDrawingBuffer: false,
                stencil: false,
                desynchronized: false,
                xrCompatible: false,
            };
        }
        isContextLost() { return _glLostContexts.has(this); }
        getShaderPrecisionFormat(shaderType, precisionType) {
            const gpu = _glSurface2();
            const key = `${shaderType}:${precisionType}`;
            if (gpu.shaderPrec[key]) return gpu.shaderPrec[key];
            // Fallback for unknown combinations — float-style values (our old behavior)
            return { rangeMin: 127, rangeMax: 127, precision: 23 };
        }

        // --- Shader/program stubs (needed for API surface) ---
        createShader() { return { _id: 1 }; }
        shaderSource() {}
        compileShader() {}
        getShaderInfoLog() { return ""; }
        getShaderParameter() { return true; }
        createProgram() { return { _id: 1 }; }
        attachShader() {}
        linkProgram() {}
        getProgramInfoLog() { return ""; }
        getProgramParameter() { return true; }
        useProgram() {}
        getUniformLocation() { return { _id: 0 }; }
        getAttribLocation() { return 0; }
        uniform1f() {}
        uniform1i() {}
        uniform2f() {}
        uniform3f() {}
        uniform4f() {}
        uniformMatrix4fv() {}
        createBuffer() { return { _id: 1 }; }
        bindBuffer() {}
        bufferData() {}
        enableVertexAttribArray() {}
        disableVertexAttribArray() {}
        vertexAttribPointer() {}
        drawArrays() {}
        drawElements() {}
        createTexture() { return { _id: 1 }; }
        bindTexture() {}
        texImage2D() {}
        texParameteri() {}
        activeTexture() {}
        generateMipmap() {}
        createFramebuffer() { return { _id: 1 }; }
        bindFramebuffer() {}
        framebufferTexture2D() {}
        createRenderbuffer() { return { _id: 1 }; }
        bindRenderbuffer() {}
        renderbufferStorage() {}
        framebufferRenderbuffer() {}
        checkFramebufferStatus() { return 0x8CD5; } // FRAMEBUFFER_COMPLETE
        enable() {}
        disable() {}
        blendFunc() {}
        blendEquation() {}
        depthFunc() {}
        depthMask() {}
        colorMask() {}
        scissor() {}
        pixelStorei() {}
        getError() { return 0; }
        flush() {}
        finish() {}
        deleteShader() {}
        deleteProgram() {}
        deleteBuffer() {}
        deleteTexture() {}
        deleteFramebuffer() {}
        deleteRenderbuffer() {}
        isContextLost() { return _glLostContexts.has(this); }
    }

    // FIX-D2: WebGL2RenderingContext is a SEPARATE constructor from
    // WebGLRenderingContext (real Chrome: `WebGLRenderingContext !==
    // WebGL2RenderingContext`, and a webgl2 ctx has its own constructor +
    // "[object WebGL2RenderingContext]" tag). Pre-FIX-D2 we aliased the two,
    // so `WebGLRenderingContext === WebGL2RenderingContext` was a one-line bot
    // tell. The class shares all method bodies via inheritance; instances
    // carry `_isWebGL2 = true` (set in getContext) so the surface selector
    // returns the WebGL 2 surface. Static `_g/_g1/_surfaceFor/_gpuCache*` are
    // inherited and resolve to the same shared caches.
    {
        const _acc = (name, get, set) => Object.defineProperty(WebGLRenderingContext.prototype, name, {
            get: Object.getOwnPropertyDescriptor(get, name).get,
            set: set ? Object.getOwnPropertyDescriptor(set, name).set : undefined,
            enumerable: true, configurable: true,
        });
        _acc('canvas', { get canvas() { return _gl(this).canvas; } });
        _acc('drawingBufferWidth', { get drawingBufferWidth() { return _gl(this).width; } });
        _acc('drawingBufferHeight', { get drawingBufferHeight() { return _gl(this).height; } });
        const _cs = new WeakMap();
        _acc('drawingBufferColorSpace', { get drawingBufferColorSpace() { return _cs.get(this) || 'srgb'; } },
            { set drawingBufferColorSpace(v) { if (v === 'srgb' || v === 'display-p3') _cs.set(this, v); } });
        const _ucs = new WeakMap();
        _acc('unpackColorSpace', { get unpackColorSpace() { return _ucs.get(this) || 'srgb'; } },
            { set unpackColorSpace(v) { if (v === 'srgb' || v === 'display-p3') _ucs.set(this, v); } });
        _acc('drawingBufferFormat', { get drawingBufferFormat() { return 0x8058; } }); // RGBA8
    }

    // Surface loaders live in closures, not as statics on the constructor
    // (Chrome's WebGLRenderingContext owns only length/name/prototype and
    // the GL constants).
    const _glCache = { v1: null, v2: null };
    const _glSurface2 = WebGLRenderingContext._g;
    const _glSurface1 = WebGLRenderingContext._g1;
    const _glSurfaceFor = WebGLRenderingContext._surfaceFor;
    delete WebGLRenderingContext._g;
    delete WebGLRenderingContext._g1;
    delete WebGLRenderingContext._surfaceFor;
    for (const k of Object.getOwnPropertyNames(WebGLRenderingContext)) {
        if (typeof WebGLRenderingContext[k] === 'number') delete WebGLRenderingContext[k];
    }
    // GL enums as Chrome 154 (macOS) exposes them: read-only, enumerable,
    // on both the constructor and its prototype.
    const _GL1_CONSTS = {
        ACTIVE_ATTRIBUTES:35721, ACTIVE_TEXTURE:34016, ACTIVE_UNIFORMS:35718,
        ALIASED_LINE_WIDTH_RANGE:33902, ALIASED_POINT_SIZE_RANGE:33901, ALPHA:6406, ALPHA_BITS:3413,
        ALWAYS:519, ARRAY_BUFFER:34962, ARRAY_BUFFER_BINDING:34964, ATTACHED_SHADERS:35717,
        BACK:1029, BLEND:3042, BLEND_COLOR:32773, BLEND_DST_ALPHA:32970, BLEND_DST_RGB:32968,
        BLEND_EQUATION:32777, BLEND_EQUATION_ALPHA:34877, BLEND_EQUATION_RGB:32777,
        BLEND_SRC_ALPHA:32971, BLEND_SRC_RGB:32969, BLUE_BITS:3412, BOOL:35670, BOOL_VEC2:35671,
        BOOL_VEC3:35672, BOOL_VEC4:35673, BROWSER_DEFAULT_WEBGL:37444, BUFFER_SIZE:34660,
        BUFFER_USAGE:34661, BYTE:5120, CCW:2305, CLAMP_TO_EDGE:33071, COLOR_ATTACHMENT0:36064,
        COLOR_BUFFER_BIT:16384, COLOR_CLEAR_VALUE:3106, COLOR_WRITEMASK:3107, COMPILE_STATUS:35713,
        COMPRESSED_TEXTURE_FORMATS:34467, CONSTANT_ALPHA:32771, CONSTANT_COLOR:32769,
        CONTEXT_LOST_WEBGL:37442, CULL_FACE:2884, CULL_FACE_MODE:2885, CURRENT_PROGRAM:35725,
        CURRENT_VERTEX_ATTRIB:34342, CW:2304, DECR:7683, DECR_WRAP:34056, DELETE_STATUS:35712,
        DEPTH_ATTACHMENT:36096, DEPTH_BITS:3414, DEPTH_BUFFER_BIT:256, DEPTH_CLEAR_VALUE:2931,
        DEPTH_COMPONENT:6402, DEPTH_COMPONENT16:33189, DEPTH_FUNC:2932, DEPTH_RANGE:2928,
        DEPTH_STENCIL:34041, DEPTH_STENCIL_ATTACHMENT:33306, DEPTH_TEST:2929, DEPTH_WRITEMASK:2930,
        DITHER:3024, DONT_CARE:4352, DST_ALPHA:772, DST_COLOR:774, DYNAMIC_DRAW:35048,
        ELEMENT_ARRAY_BUFFER:34963, ELEMENT_ARRAY_BUFFER_BINDING:34965, EQUAL:514, FASTEST:4353,
        FLOAT:5126, FLOAT_MAT2:35674, FLOAT_MAT3:35675, FLOAT_MAT4:35676, FLOAT_VEC2:35664,
        FLOAT_VEC3:35665, FLOAT_VEC4:35666, FRAGMENT_SHADER:35632, FRAMEBUFFER:36160,
        FRAMEBUFFER_ATTACHMENT_OBJECT_NAME:36049, FRAMEBUFFER_ATTACHMENT_OBJECT_TYPE:36048,
        FRAMEBUFFER_ATTACHMENT_TEXTURE_CUBE_MAP_FACE:36051,
        FRAMEBUFFER_ATTACHMENT_TEXTURE_LEVEL:36050, FRAMEBUFFER_BINDING:36006,
        FRAMEBUFFER_COMPLETE:36053, FRAMEBUFFER_INCOMPLETE_ATTACHMENT:36054,
        FRAMEBUFFER_INCOMPLETE_DIMENSIONS:36057, FRAMEBUFFER_INCOMPLETE_MISSING_ATTACHMENT:36055,
        FRAMEBUFFER_UNSUPPORTED:36061, FRONT:1028, FRONT_AND_BACK:1032, FRONT_FACE:2886,
        FUNC_ADD:32774, FUNC_REVERSE_SUBTRACT:32779, FUNC_SUBTRACT:32778,
        GENERATE_MIPMAP_HINT:33170, GEQUAL:518, GREATER:516, GREEN_BITS:3411, HIGH_FLOAT:36338,
        HIGH_INT:36341, IMPLEMENTATION_COLOR_READ_FORMAT:35739,
        IMPLEMENTATION_COLOR_READ_TYPE:35738, INCR:7682, INCR_WRAP:34055, INT:5124, INT_VEC2:35667,
        INT_VEC3:35668, INT_VEC4:35669, INVALID_ENUM:1280, INVALID_FRAMEBUFFER_OPERATION:1286,
        INVALID_OPERATION:1282, INVALID_VALUE:1281, INVERT:5386, KEEP:7680, LEQUAL:515, LESS:513,
        LINEAR:9729, LINEAR_MIPMAP_LINEAR:9987, LINEAR_MIPMAP_NEAREST:9985, LINES:1, LINE_LOOP:2,
        LINE_STRIP:3, LINE_WIDTH:2849, LINK_STATUS:35714, LOW_FLOAT:36336, LOW_INT:36339,
        LUMINANCE:6409, LUMINANCE_ALPHA:6410, MAX_COMBINED_TEXTURE_IMAGE_UNITS:35661,
        MAX_CUBE_MAP_TEXTURE_SIZE:34076, MAX_FRAGMENT_UNIFORM_VECTORS:36349,
        MAX_RENDERBUFFER_SIZE:34024, MAX_TEXTURE_IMAGE_UNITS:34930, MAX_TEXTURE_SIZE:3379,
        MAX_VARYING_VECTORS:36348, MAX_VERTEX_ATTRIBS:34921, MAX_VERTEX_TEXTURE_IMAGE_UNITS:35660,
        MAX_VERTEX_UNIFORM_VECTORS:36347, MAX_VIEWPORT_DIMS:3386, MEDIUM_FLOAT:36337,
        MEDIUM_INT:36340, MIRRORED_REPEAT:33648, NEAREST:9728, NEAREST_MIPMAP_LINEAR:9986,
        NEAREST_MIPMAP_NEAREST:9984, NEVER:512, NICEST:4354, NONE:0, NOTEQUAL:517, NO_ERROR:0,
        ONE:1, ONE_MINUS_CONSTANT_ALPHA:32772, ONE_MINUS_CONSTANT_COLOR:32770,
        ONE_MINUS_DST_ALPHA:773, ONE_MINUS_DST_COLOR:775, ONE_MINUS_SRC_ALPHA:771,
        ONE_MINUS_SRC_COLOR:769, OUT_OF_MEMORY:1285, PACK_ALIGNMENT:3333, POINTS:0,
        POLYGON_OFFSET_FACTOR:32824, POLYGON_OFFSET_FILL:32823, POLYGON_OFFSET_UNITS:10752,
        RED_BITS:3410, RENDERBUFFER:36161, RENDERBUFFER_ALPHA_SIZE:36179,
        RENDERBUFFER_BINDING:36007, RENDERBUFFER_BLUE_SIZE:36178, RENDERBUFFER_DEPTH_SIZE:36180,
        RENDERBUFFER_GREEN_SIZE:36177, RENDERBUFFER_HEIGHT:36163,
        RENDERBUFFER_INTERNAL_FORMAT:36164, RENDERBUFFER_RED_SIZE:36176,
        RENDERBUFFER_STENCIL_SIZE:36181, RENDERBUFFER_WIDTH:36162, RENDERER:7937, REPEAT:10497,
        REPLACE:7681, RGB:6407, RGB565:36194, RGB5_A1:32855, RGB8:32849, RGBA:6408, RGBA4:32854,
        RGBA8:32856, SAMPLER_2D:35678, SAMPLER_CUBE:35680, SAMPLES:32937,
        SAMPLE_ALPHA_TO_COVERAGE:32926, SAMPLE_BUFFERS:32936, SAMPLE_COVERAGE:32928,
        SAMPLE_COVERAGE_INVERT:32939, SAMPLE_COVERAGE_VALUE:32938, SCISSOR_BOX:3088,
        SCISSOR_TEST:3089, SHADER_TYPE:35663, SHADING_LANGUAGE_VERSION:35724, SHORT:5122,
        SRC_ALPHA:770, SRC_ALPHA_SATURATE:776, SRC_COLOR:768, STATIC_DRAW:35044,
        STENCIL_ATTACHMENT:36128, STENCIL_BACK_FAIL:34817, STENCIL_BACK_FUNC:34816,
        STENCIL_BACK_PASS_DEPTH_FAIL:34818, STENCIL_BACK_PASS_DEPTH_PASS:34819,
        STENCIL_BACK_REF:36003, STENCIL_BACK_VALUE_MASK:36004, STENCIL_BACK_WRITEMASK:36005,
        STENCIL_BITS:3415, STENCIL_BUFFER_BIT:1024, STENCIL_CLEAR_VALUE:2961, STENCIL_FAIL:2964,
        STENCIL_FUNC:2962, STENCIL_INDEX8:36168, STENCIL_PASS_DEPTH_FAIL:2965,
        STENCIL_PASS_DEPTH_PASS:2966, STENCIL_REF:2967, STENCIL_TEST:2960, STENCIL_VALUE_MASK:2963,
        STENCIL_WRITEMASK:2968, STREAM_DRAW:35040, SUBPIXEL_BITS:3408, TEXTURE:5890, TEXTURE0:33984,
        TEXTURE1:33985, TEXTURE10:33994, TEXTURE11:33995, TEXTURE12:33996, TEXTURE13:33997,
        TEXTURE14:33998, TEXTURE15:33999, TEXTURE16:34000, TEXTURE17:34001, TEXTURE18:34002,
        TEXTURE19:34003, TEXTURE2:33986, TEXTURE20:34004, TEXTURE21:34005, TEXTURE22:34006,
        TEXTURE23:34007, TEXTURE24:34008, TEXTURE25:34009, TEXTURE26:34010, TEXTURE27:34011,
        TEXTURE28:34012, TEXTURE29:34013, TEXTURE3:33987, TEXTURE30:34014, TEXTURE31:34015,
        TEXTURE4:33988, TEXTURE5:33989, TEXTURE6:33990, TEXTURE7:33991, TEXTURE8:33992,
        TEXTURE9:33993, TEXTURE_2D:3553, TEXTURE_BINDING_2D:32873, TEXTURE_BINDING_CUBE_MAP:34068,
        TEXTURE_CUBE_MAP:34067, TEXTURE_CUBE_MAP_NEGATIVE_X:34070,
        TEXTURE_CUBE_MAP_NEGATIVE_Y:34072, TEXTURE_CUBE_MAP_NEGATIVE_Z:34074,
        TEXTURE_CUBE_MAP_POSITIVE_X:34069, TEXTURE_CUBE_MAP_POSITIVE_Y:34071,
        TEXTURE_CUBE_MAP_POSITIVE_Z:34073, TEXTURE_MAG_FILTER:10240, TEXTURE_MIN_FILTER:10241,
        TEXTURE_WRAP_S:10242, TEXTURE_WRAP_T:10243, TRIANGLES:4, TRIANGLE_FAN:6, TRIANGLE_STRIP:5,
        UNPACK_ALIGNMENT:3317, UNPACK_COLORSPACE_CONVERSION_WEBGL:37443, UNPACK_FLIP_Y_WEBGL:37440,
        UNPACK_PREMULTIPLY_ALPHA_WEBGL:37441, UNSIGNED_BYTE:5121, UNSIGNED_INT:5125,
        UNSIGNED_SHORT:5123, UNSIGNED_SHORT_4_4_4_4:32819, UNSIGNED_SHORT_5_5_5_1:32820,
        UNSIGNED_SHORT_5_6_5:33635, VALIDATE_STATUS:35715, VENDOR:7936, VERSION:7938,
        VERTEX_ATTRIB_ARRAY_BUFFER_BINDING:34975, VERTEX_ATTRIB_ARRAY_ENABLED:34338,
        VERTEX_ATTRIB_ARRAY_NORMALIZED:34922, VERTEX_ATTRIB_ARRAY_POINTER:34373,
        VERTEX_ATTRIB_ARRAY_SIZE:34339, VERTEX_ATTRIB_ARRAY_STRIDE:34340,
        VERTEX_ATTRIB_ARRAY_TYPE:34341, VERTEX_SHADER:35633, VIEWPORT:2978, ZERO:0,
    };
    const _GL2_ONLY_CONSTS = {
        ACTIVE_UNIFORM_BLOCKS:35382, ALREADY_SIGNALED:37146, ANY_SAMPLES_PASSED:35887,
        ANY_SAMPLES_PASSED_CONSERVATIVE:36202, COLOR:6144, COLOR_ATTACHMENT1:36065,
        COLOR_ATTACHMENT10:36074, COLOR_ATTACHMENT11:36075, COLOR_ATTACHMENT12:36076,
        COLOR_ATTACHMENT13:36077, COLOR_ATTACHMENT14:36078, COLOR_ATTACHMENT15:36079,
        COLOR_ATTACHMENT2:36066, COLOR_ATTACHMENT3:36067, COLOR_ATTACHMENT4:36068,
        COLOR_ATTACHMENT5:36069, COLOR_ATTACHMENT6:36070, COLOR_ATTACHMENT7:36071,
        COLOR_ATTACHMENT8:36072, COLOR_ATTACHMENT9:36073, COMPARE_REF_TO_TEXTURE:34894,
        CONDITION_SATISFIED:37148, COPY_READ_BUFFER:36662, COPY_READ_BUFFER_BINDING:36662,
        COPY_WRITE_BUFFER:36663, COPY_WRITE_BUFFER_BINDING:36663, CURRENT_QUERY:34917, DEPTH:6145,
        DEPTH24_STENCIL8:35056, DEPTH32F_STENCIL8:36013, DEPTH_COMPONENT24:33190,
        DEPTH_COMPONENT32F:36012, DRAW_BUFFER0:34853, DRAW_BUFFER1:34854, DRAW_BUFFER10:34863,
        DRAW_BUFFER11:34864, DRAW_BUFFER12:34865, DRAW_BUFFER13:34866, DRAW_BUFFER14:34867,
        DRAW_BUFFER15:34868, DRAW_BUFFER2:34855, DRAW_BUFFER3:34856, DRAW_BUFFER4:34857,
        DRAW_BUFFER5:34858, DRAW_BUFFER6:34859, DRAW_BUFFER7:34860, DRAW_BUFFER8:34861,
        DRAW_BUFFER9:34862, DRAW_FRAMEBUFFER:36009, DRAW_FRAMEBUFFER_BINDING:36006,
        DYNAMIC_COPY:35050, DYNAMIC_READ:35049, FLOAT_32_UNSIGNED_INT_24_8_REV:36269,
        FLOAT_MAT2x3:35685, FLOAT_MAT2x4:35686, FLOAT_MAT3x2:35687, FLOAT_MAT3x4:35688,
        FLOAT_MAT4x2:35689, FLOAT_MAT4x3:35690, FRAGMENT_SHADER_DERIVATIVE_HINT:35723,
        FRAMEBUFFER_ATTACHMENT_ALPHA_SIZE:33301, FRAMEBUFFER_ATTACHMENT_BLUE_SIZE:33300,
        FRAMEBUFFER_ATTACHMENT_COLOR_ENCODING:33296, FRAMEBUFFER_ATTACHMENT_COMPONENT_TYPE:33297,
        FRAMEBUFFER_ATTACHMENT_DEPTH_SIZE:33302, FRAMEBUFFER_ATTACHMENT_GREEN_SIZE:33299,
        FRAMEBUFFER_ATTACHMENT_RED_SIZE:33298, FRAMEBUFFER_ATTACHMENT_STENCIL_SIZE:33303,
        FRAMEBUFFER_ATTACHMENT_TEXTURE_LAYER:36052, FRAMEBUFFER_DEFAULT:33304,
        FRAMEBUFFER_INCOMPLETE_MULTISAMPLE:36182, HALF_FLOAT:5131, INTERLEAVED_ATTRIBS:35980,
        INT_2_10_10_10_REV:36255, INT_SAMPLER_2D:36298, INT_SAMPLER_2D_ARRAY:36303,
        INT_SAMPLER_3D:36299, INT_SAMPLER_CUBE:36300, INVALID_INDEX:4294967295, MAX:32776,
        MAX_3D_TEXTURE_SIZE:32883, MAX_ARRAY_TEXTURE_LAYERS:35071,
        MAX_CLIENT_WAIT_TIMEOUT_WEBGL:37447, MAX_COLOR_ATTACHMENTS:36063,
        MAX_COMBINED_FRAGMENT_UNIFORM_COMPONENTS:35379, MAX_COMBINED_UNIFORM_BLOCKS:35374,
        MAX_COMBINED_VERTEX_UNIFORM_COMPONENTS:35377, MAX_DRAW_BUFFERS:34852,
        MAX_ELEMENTS_INDICES:33001, MAX_ELEMENTS_VERTICES:33000, MAX_ELEMENT_INDEX:36203,
        MAX_FRAGMENT_INPUT_COMPONENTS:37157, MAX_FRAGMENT_UNIFORM_BLOCKS:35373,
        MAX_FRAGMENT_UNIFORM_COMPONENTS:35657, MAX_PROGRAM_TEXEL_OFFSET:35077, MAX_SAMPLES:36183,
        MAX_SERVER_WAIT_TIMEOUT:37137, MAX_TEXTURE_LOD_BIAS:34045,
        MAX_TRANSFORM_FEEDBACK_INTERLEAVED_COMPONENTS:35978,
        MAX_TRANSFORM_FEEDBACK_SEPARATE_ATTRIBS:35979,
        MAX_TRANSFORM_FEEDBACK_SEPARATE_COMPONENTS:35968, MAX_UNIFORM_BLOCK_SIZE:35376,
        MAX_UNIFORM_BUFFER_BINDINGS:35375, MAX_VARYING_COMPONENTS:35659,
        MAX_VERTEX_OUTPUT_COMPONENTS:37154, MAX_VERTEX_UNIFORM_BLOCKS:35371,
        MAX_VERTEX_UNIFORM_COMPONENTS:35658, MIN:32775, MIN_PROGRAM_TEXEL_OFFSET:35076,
        OBJECT_TYPE:37138, PACK_ROW_LENGTH:3330, PACK_SKIP_PIXELS:3332, PACK_SKIP_ROWS:3331,
        PIXEL_PACK_BUFFER:35051, PIXEL_PACK_BUFFER_BINDING:35053, PIXEL_UNPACK_BUFFER:35052,
        PIXEL_UNPACK_BUFFER_BINDING:35055, QUERY_RESULT:34918, QUERY_RESULT_AVAILABLE:34919,
        R11F_G11F_B10F:35898, R16F:33325, R16I:33331, R16UI:33332, R32F:33326, R32I:33333,
        R32UI:33334, R8:33321, R8I:33329, R8UI:33330, R8_SNORM:36756, RASTERIZER_DISCARD:35977,
        READ_BUFFER:3074, READ_FRAMEBUFFER:36008, READ_FRAMEBUFFER_BINDING:36010, RED:6403,
        RED_INTEGER:36244, RENDERBUFFER_SAMPLES:36011, RG:33319, RG16F:33327, RG16I:33337,
        RG16UI:33338, RG32F:33328, RG32I:33339, RG32UI:33340, RG8:33323, RG8I:33335, RG8UI:33336,
        RG8_SNORM:36757, RGB10_A2:32857, RGB10_A2UI:36975, RGB16F:34843, RGB16I:36233,
        RGB16UI:36215, RGB32F:34837, RGB32I:36227, RGB32UI:36209, RGB8I:36239, RGB8UI:36221,
        RGB8_SNORM:36758, RGB9_E5:35901, RGBA16F:34842, RGBA16I:36232, RGBA16UI:36214,
        RGBA32F:34836, RGBA32I:36226, RGBA32UI:36208, RGBA8I:36238, RGBA8UI:36220,
        RGBA8_SNORM:36759, RGBA_INTEGER:36249, RGB_INTEGER:36248, RG_INTEGER:33320,
        SAMPLER_2D_ARRAY:36289, SAMPLER_2D_ARRAY_SHADOW:36292, SAMPLER_2D_SHADOW:35682,
        SAMPLER_3D:35679, SAMPLER_BINDING:35097, SAMPLER_CUBE_SHADOW:36293, SEPARATE_ATTRIBS:35981,
        SIGNALED:37145, SIGNED_NORMALIZED:36764, SRGB:35904, SRGB8:35905, SRGB8_ALPHA8:35907,
        STATIC_COPY:35046, STATIC_READ:35045, STENCIL:6146, STREAM_COPY:35042, STREAM_READ:35041,
        SYNC_CONDITION:37139, SYNC_FENCE:37142, SYNC_FLAGS:37141, SYNC_FLUSH_COMMANDS_BIT:1,
        SYNC_GPU_COMMANDS_COMPLETE:37143, SYNC_STATUS:37140, TEXTURE_2D_ARRAY:35866,
        TEXTURE_3D:32879, TEXTURE_BASE_LEVEL:33084, TEXTURE_BINDING_2D_ARRAY:35869,
        TEXTURE_BINDING_3D:32874, TEXTURE_COMPARE_FUNC:34893, TEXTURE_COMPARE_MODE:34892,
        TEXTURE_IMMUTABLE_FORMAT:37167, TEXTURE_IMMUTABLE_LEVELS:33503, TEXTURE_MAX_LEVEL:33085,
        TEXTURE_MAX_LOD:33083, TEXTURE_MIN_LOD:33082, TEXTURE_WRAP_R:32882, TIMEOUT_EXPIRED:37147,
        TIMEOUT_IGNORED:-1, TRANSFORM_FEEDBACK:36386, TRANSFORM_FEEDBACK_ACTIVE:36388,
        TRANSFORM_FEEDBACK_BINDING:36389, TRANSFORM_FEEDBACK_BUFFER:35982,
        TRANSFORM_FEEDBACK_BUFFER_BINDING:35983, TRANSFORM_FEEDBACK_BUFFER_MODE:35967,
        TRANSFORM_FEEDBACK_BUFFER_SIZE:35973, TRANSFORM_FEEDBACK_BUFFER_START:35972,
        TRANSFORM_FEEDBACK_PAUSED:36387, TRANSFORM_FEEDBACK_PRIMITIVES_WRITTEN:35976,
        TRANSFORM_FEEDBACK_VARYINGS:35971, UNIFORM_ARRAY_STRIDE:35388,
        UNIFORM_BLOCK_ACTIVE_UNIFORMS:35394, UNIFORM_BLOCK_ACTIVE_UNIFORM_INDICES:35395,
        UNIFORM_BLOCK_BINDING:35391, UNIFORM_BLOCK_DATA_SIZE:35392, UNIFORM_BLOCK_INDEX:35386,
        UNIFORM_BLOCK_REFERENCED_BY_FRAGMENT_SHADER:35398,
        UNIFORM_BLOCK_REFERENCED_BY_VERTEX_SHADER:35396, UNIFORM_BUFFER:35345,
        UNIFORM_BUFFER_BINDING:35368, UNIFORM_BUFFER_OFFSET_ALIGNMENT:35380,
        UNIFORM_BUFFER_SIZE:35370, UNIFORM_BUFFER_START:35369, UNIFORM_IS_ROW_MAJOR:35390,
        UNIFORM_MATRIX_STRIDE:35389, UNIFORM_OFFSET:35387, UNIFORM_SIZE:35384, UNIFORM_TYPE:35383,
        UNPACK_IMAGE_HEIGHT:32878, UNPACK_ROW_LENGTH:3314, UNPACK_SKIP_IMAGES:32877,
        UNPACK_SKIP_PIXELS:3316, UNPACK_SKIP_ROWS:3315, UNSIGNALED:37144,
        UNSIGNED_INT_10F_11F_11F_REV:35899, UNSIGNED_INT_24_8:34042,
        UNSIGNED_INT_2_10_10_10_REV:33640, UNSIGNED_INT_5_9_9_9_REV:35902,
        UNSIGNED_INT_SAMPLER_2D:36306, UNSIGNED_INT_SAMPLER_2D_ARRAY:36311,
        UNSIGNED_INT_SAMPLER_3D:36307, UNSIGNED_INT_SAMPLER_CUBE:36308, UNSIGNED_INT_VEC2:36294,
        UNSIGNED_INT_VEC3:36295, UNSIGNED_INT_VEC4:36296, UNSIGNED_NORMALIZED:35863,
        VERTEX_ARRAY_BINDING:34229, VERTEX_ATTRIB_ARRAY_DIVISOR:35070,
        VERTEX_ATTRIB_ARRAY_INTEGER:35069, WAIT_FAILED:37149,
    };
    const _GL2_DROPPED = new Set([]);
    // Public interface objects. The classes stay internal (the engine
    // constructs contexts through them); pages get plain functions that,
    // as in Chrome, throw "Illegal constructor" and share the classes'
    // prototypes. Plain functions also take the ~860 constant properties
    // cheaply: adding that many to a class constructor made V8 copy its
    // descriptor array on each add (about 7 MB of garbage per realm).
    const _illegalCtor = (name, proto, consts) => {
        const F = { [name]: function () { throw new TypeError("Illegal constructor"); } }[name];
        Object.defineProperty(F, 'prototype', { value: proto, writable: false, enumerable: false, configurable: false });
        Object.defineProperty(proto, 'constructor', { value: F, writable: true, enumerable: false, configurable: true });
        const descs = {};
        for (const k of Object.keys(consts)) {
            descs[k] = { value: consts[k], writable: false, enumerable: true, configurable: false };
        }
        Object.defineProperties(F, descs);
        Object.defineProperties(proto, descs);
        if (typeof _setNativeName === "function") _setNativeName(F, name);
        return F;
    };

    // WebGL2RenderingContext is a separate interface in Chrome: its
    // prototype chain goes straight to Object.prototype rather than through
    // WebGLRenderingContext. Instance setup and the shared method bodies are
    // borrowed instead of inherited.
    const _gl1Ctor = WebGLRenderingContext;
    class WebGL2RenderingContext {
        constructor(canvasId, width, height) {
            return Reflect.construct(_gl1Ctor, [canvasId, width, height], WebGL2RenderingContext);
        }
        getInternalformatParameter(target, internalformat, pname) {
            // SAMPLES (0x80A9): the multisample counts the profile's GPU
            // supports for a renderbuffer format, highest first.
            if (pname === 0x80A9) {
                const max = (_glSurface2().params || {})[0x8D57] || 4; // MAX_SAMPLES
                const out = [];
                for (let n = max; n >= 1; n >>= 1) out.push(n);
                return new Int32Array(out);
            }
            return null;
        }
    }
    for (const k of Object.getOwnPropertyNames(_gl1Ctor.prototype)) {
        if (k === 'constructor') continue;
        Object.defineProperty(WebGL2RenderingContext.prototype, k,
            Object.getOwnPropertyDescriptor(_gl1Ctor.prototype, k));
    }
    // WebGL 2 entry points with no backend: inert.
    for (const k of ["beginQuery", "beginTransformFeedback", "bindBufferBase", "bindBufferRange", "bindSampler", "bindTransformFeedback", "bindVertexArray", "blitFramebuffer", "clearBufferfi", "clearBufferfv", "clearBufferiv", "clearBufferuiv", "clientWaitSync", "compressedTexImage3D", "compressedTexSubImage3D", "copyBufferSubData", "copyTexSubImage3D", "createQuery", "createSampler", "createTransformFeedback", "createVertexArray", "deleteQuery", "deleteSampler", "deleteSync", "deleteTransformFeedback", "deleteVertexArray", "drawArraysInstanced", "drawBuffers", "drawElementsInstanced", "drawRangeElements", "endQuery", "endTransformFeedback", "fenceSync", "framebufferTextureLayer", "getActiveUniformBlockName", "getActiveUniformBlockParameter", "getActiveUniforms", "getBufferSubData", "getFragDataLocation", "getIndexedParameter", "getQuery", "getQueryParameter", "getSamplerParameter", "getSyncParameter", "getTransformFeedbackVarying", "getUniformBlockIndex", "getUniformIndices", "invalidateFramebuffer", "invalidateSubFramebuffer", "isQuery", "isSampler", "isSync", "isTransformFeedback", "isVertexArray", "pauseTransformFeedback", "readBuffer", "renderbufferStorageMultisample", "resumeTransformFeedback", "samplerParameterf", "samplerParameteri", "texImage3D", "texStorage2D", "texStorage3D", "texSubImage3D", "transformFeedbackVaryings", "uniform1ui", "uniform1uiv", "uniform2ui", "uniform2uiv", "uniform3ui", "uniform3uiv", "uniform4ui", "uniform4uiv", "uniformBlockBinding", "uniformMatrix2x3fv", "uniformMatrix2x4fv", "uniformMatrix3x2fv", "uniformMatrix3x4fv", "uniformMatrix4x2fv", "uniformMatrix4x3fv", "vertexAttribDivisor", "vertexAttribI4i", "vertexAttribI4iv", "vertexAttribI4ui", "vertexAttribI4uiv", "vertexAttribIPointer", "waitSync"]) {
        if (Object.prototype.hasOwnProperty.call(WebGL2RenderingContext.prototype, k)) continue;
        const fn = { [k]() { return null; } }[k];
        Object.defineProperty(WebGL2RenderingContext.prototype, k, {
            value: fn, writable: true, enumerable: true, configurable: true,
        });
    }
    const _gl1Public = _illegalCtor("WebGLRenderingContext", WebGLRenderingContext.prototype, _GL1_CONSTS);
    const _gl2Consts = { ..._GL2_ONLY_CONSTS };
    for (const k of Object.keys(_GL1_CONSTS)) if (!_GL2_DROPPED.has(k)) _gl2Consts[k] = _GL1_CONSTS[k];
    const _gl2Public = _illegalCtor("WebGL2RenderingContext", WebGL2RenderingContext.prototype, _gl2Consts);

    // AudioContext + OfflineAudioContext
    // Simulates the pipeline commonly used for audio fingerprinting:
    //   OscillatorNode → DynamicsCompressorNode → destination
    
    class AudioNode extends EventTarget {
        constructor() { super(); }
        connect() {}
        disconnect() {}
    }

    class AudioScheduledSourceNode extends AudioNode {
        constructor() { super(); }
        start() {}
        stop() {}
    }

    class OscillatorNode extends AudioScheduledSourceNode {
        _type = "sine";
        constructor(context) {
            super();
            this._context = context;
            this.frequency = {
                _value: 440,
                get value() { return this._value; },
                set value(v) { this._value = v; if (context._setOscFreq) context._setOscFreq(v); }
            };
            this.detune = { value: 0 };
        }
        get type() { return this._type; }
        set type(v) { this._type = v; if (this._context._setOscType) this._context._setOscType(v); }
    }

    class AudioParam {
        constructor(val, context, setter) {
            this._value = val;
            this._context = context;
            this._setter = setter;
        }
        get value() { return this._value; }
        set value(v) { this._value = v; if (this._setter) this._setter(v); }
        setValueAtTime() { return this; }
        linearRampToValueAtTime() { return this; }
        exponentialRampToValueAtTime() { return this; }
        setTargetAtTime() { return this; }
        setValueCurveAtTime() { return this; }
        cancelScheduledValues() { return this; }
        cancelAndHoldAtTime() { return this; }
    }

    class GainNode extends AudioNode {
        constructor() {
            super();
            this.gain = new AudioParam(1);
        }
    }

    class DynamicsCompressorNode extends AudioNode {
        constructor(context) {
            super();
            this.threshold = new AudioParam(-24, context, v => { if (context._setCompThreshold) context._setCompThreshold(v); });
            this.knee = new AudioParam(30, context, v => { if (context._setCompKnee) context._setCompKnee(v); });
            this.ratio = new AudioParam(12, context, v => { if (context._setCompRatio) context._setCompRatio(v); });
            this.attack = new AudioParam(0.003, context, v => { if (context._setCompAttack) context._setCompAttack(v); });
            this.release = new AudioParam(0.25, context, v => { if (context._setCompRelease) context._setCompRelease(v); });
        }
    }

    class BiquadFilterNode extends AudioNode {
        constructor() {
            super();
            this.type = "lowpass";
            this.frequency = new AudioParam(350);
            this.detune = new AudioParam(0);
            this.Q = new AudioParam(1);
            this.gain = new AudioParam(0);
        }
        getFrequencyResponse(freqArr, magOut, phaseOut) {
            if (!(freqArr instanceof Float32Array)) return;
            const _typeIds = {
                lowpass: 0, highpass: 1, bandpass: 2, lowshelf: 3,
                highshelf: 4, peaking: 5, notch: 6, allpass: 7,
            };
            const tid = _typeIds[this.type] ?? 0;
            const sr = (this._sampleRate || 44100);
            const inBytes = new Uint8Array(freqArr.buffer, freqArr.byteOffset, freqArr.byteLength);
            const out = ops.op_audio_biquad_response(
                inBytes, tid,
                this.frequency.value, this.Q.value,
                this.gain.value, sr
            );
            const result = new Float32Array(out.buffer, out.byteOffset, out.byteLength / 4);
            const n = freqArr.length;
            const lenM = Math.min(magOut.length, n);
            const lenP = Math.min(phaseOut.length, n);
            for (let i = 0; i < lenM; i++) magOut[i] = result[i];
            for (let i = 0; i < lenP; i++) phaseOut[i] = result[n + i];
        }
    }

    class AnalyserNode extends AudioNode {
        constructor() {
            super();
            this.fftSize = 2048;
            this.smoothingTimeConstant = 0.8;
            this.minDecibels = -100;
            this.maxDecibels = -30;
            this._timeDomain = null;
            this._prevFreq = null;
        }
        get frequencyBinCount() { return this.fftSize / 2; }
        getByteFrequencyData(arr) {
            const f = new Float32Array(this.frequencyBinCount);
            this.getFloatFrequencyData(f);
            const range = this.maxDecibels - this.minDecibels;
            const len = Math.min(arr.length, f.length);
            for (let i = 0; i < len; i++) {
                const norm = (f[i] - this.minDecibels) / range;
                arr[i] = Math.max(0, Math.min(255, Math.round(norm * 255)));
            }
        }
        getFloatFrequencyData(arr) {
            if (!this._timeDomain || this._timeDomain.length < this.fftSize) {
                for (let i = 0; i < arr.length; i++) arr[i] = this.minDecibels;
                return;
            }
            const tdBytes = new Uint8Array(this._timeDomain.buffer, 0, this.fftSize * 4);
            const prevBytes = this._prevFreq
                ? new Uint8Array(this._prevFreq.buffer)
                : new Uint8Array(0);
            const out = ops.op_audio_analyser_freq_data(
                tdBytes, this.fftSize,
                Math.round(this.smoothingTimeConstant * 100),
                prevBytes
            );
            const result = new Float32Array(out.buffer, out.byteOffset, out.byteLength / 4);
            const len = Math.min(arr.length, result.length);
            for (let i = 0; i < len; i++) arr[i] = result[i];
            this._prevFreq = result.slice();
        }
        getByteTimeDomainData(arr) {
            if (!this._timeDomain) {
                for (let i = 0; i < arr.length; i++) arr[i] = 128;
                return;
            }
            const len = Math.min(arr.length, this._timeDomain.length);
            for (let i = 0; i < len; i++) {
                arr[i] = Math.max(0, Math.min(255, Math.round((this._timeDomain[i] + 1) * 127.5)));
            }
        }
        getFloatTimeDomainData(arr) {
            if (!this._timeDomain) {
                for (let i = 0; i < arr.length; i++) arr[i] = 0;
                return;
            }
            const len = Math.min(arr.length, this._timeDomain.length);
            for (let i = 0; i < len; i++) arr[i] = this._timeDomain[i];
        }
    }

    class AudioDestinationNode extends AudioNode {
        constructor() { super(); this.maxChannelCount = 2; }
    }

    // AudioContext fingerprintable surface. Real Chrome reports a
    // stable per-device value across page loads. Previously this used
    // `Math.random()` per-IIFE which made sequential page loads in the
    // same SharedSession return DIFFERENT sampleRates — an inconsistency
    // a real browser would not exhibit.
    //
    // Now: sampleRate reads from profile.audio_sample_rate (48000 on
    // Apple Silicon, 44100 elsewhere). baseLatency + outputLatency are
    // derived deterministically from `audio_seed` so they look like real
    // hardware variation but stay stable across page loads.
    const _audioSampleRate = (() => {
        try {
            const has = ops.op_has_stealth_profile && ops.op_has_stealth_profile();
            if (has) {
                const raw = ops.op_get_profile_value("audio_sample_rate");
                const v = parseInt(raw, 10);
                // Stealth profile validate() restricts this to
                // {44100, 48000, 96000, 192000}; we trust it here.
                if (Number.isInteger(v) && v > 0) return v;
            }
        } catch (_) {}
        return 44100;
    })();
    const _audioBaseLatency = (() => {
        // Real Chrome reports baseLatency in [0.005, 0.030] sec range
        // depending on output device. Derive deterministically from
        // bits 0-9 of audio_seed so it's stable per profile.
        let bits = 512; // mid-range fallback
        try {
            const has = ops.op_has_stealth_profile && ops.op_has_stealth_profile();
            if (has) {
                const raw = ops.op_get_profile_value("audio_seed");
                if (raw) {
                    bits = Number(BigInt(raw) & 0x3ffn); // 0..1023
                }
            }
        } catch (_) {}
        const v = 0.005 + (bits / 1023) * 0.025;
        return Math.round(v * 1000) / 1000;
    })();
    const _audioOutputLatency = (() => {
        // outputLatency > baseLatency typically. Add 5-30ms on top,
        // derived from bits 10-19 of audio_seed.
        let bits = 512;
        try {
            const has = ops.op_has_stealth_profile && ops.op_has_stealth_profile();
            if (has) {
                const raw = ops.op_get_profile_value("audio_seed");
                if (raw) {
                    bits = Number((BigInt(raw) >> 10n) & 0x3ffn);
                }
            }
        } catch (_) {}
        const v = _audioBaseLatency + 0.005 + (bits / 1023) * 0.025;
        return Math.round(v * 1000) / 1000;
    })();

    class BaseAudioContext extends EventTarget {
        constructor() {
            super();
            this.sampleRate = _audioSampleRate;
            this.baseLatency = _audioBaseLatency;
            this.outputLatency = _audioOutputLatency;
            this.state = "running";
            this.currentTime = 0;
            this.destination = new AudioDestinationNode();
            this.listener = {}; // AudioListener stub
        }
        createOscillator() { return new OscillatorNode(this); }
        createDynamicsCompressor() { return new DynamicsCompressorNode(this); }
        createAnalyser() { return new AnalyserNode(this); }
        createGain() { return new GainNode(this); }
        createBiquadFilter() { return new BiquadFilterNode(this); }
        createBufferSource() {
             return { connect() {}, start() {}, stop() {}, buffer: null, loop: false };
        }
        createBuffer(channels, length, sampleRate) {
            const bufs = [];
            for (let c = 0; c < channels; c++) bufs.push(new Float32Array(length));
            return {
                numberOfChannels: channels, length, sampleRate,
                duration: length / sampleRate,
                getChannelData(c) { return bufs[c]; }
            };
        }
        decodeAudioData() { return Promise.resolve(); }
        resume() { return Promise.resolve(); }
    }
    globalThis.BaseAudioContext = BaseAudioContext;

    class AudioContext extends BaseAudioContext {
        constructor() {
            super();
        }
        close() { return Promise.resolve(); }
        suspend() { return Promise.resolve(); }
    }

    class OfflineAudioContext extends BaseAudioContext {
        constructor(channels, length, sampleRate) {
            super();
            this._channels = channels || 1;
            this._length = length || _audioSampleRate;
            this.sampleRate = sampleRate || _audioSampleRate;
            this._oscType = "triangle";
            this._oscFreq = 10000;
            this._compThreshold = -24;
            this._compKnee = 30;
            this._compRatio = 12;
            this._compAttack = 0.003;
            this._compRelease = 0.25;
        }
        _setOscType(v) { this._oscType = v; }
        _setOscFreq(v) { this._oscFreq = v; }
        _setCompThreshold(v) { this._compThreshold = v; }
        _setCompKnee(v) { this._compKnee = v; }
        _setCompRatio(v) { this._compRatio = v; }
        _setCompAttack(v) { this._compAttack = v; }
        _setCompRelease(v) { this._compRelease = v; }

        startRendering() {
            const self = this;
            return new Promise((resolve) => {
                const sr = self.sampleRate;
                const len = self._length;
                const freq = self._oscFreq;
                const type = self._oscType;
                const waveTypeId = type === "sine" ? 0
                    : type === "square" ? 2
                    : type === "sawtooth" ? 3
                    : 1; // triangle

                let seed = 0;
                try {
                    // Use the local `ops` binding (same as canvas_seed path
                    // at line 59) — `Deno` may be removed by stealth cleanup,
                    // but `ops` was captured at IIFE entry.
                    if (ops.op_has_stealth_profile && ops.op_has_stealth_profile()) {
                        const raw = ops.op_get_profile_value("audio_seed");
                        if (raw) {
                            // op_get_profile_value returns u64 stringified.
                            // parseInt → Number lossy-coerces past 2^53, then
                            // `| 0` truncates a rounded float — distinct u64s
                            // can collapse to the same int32. BigInt.asIntN(32)
                            // does exact 32-bit truncation.
                            try {
                                seed = Number(BigInt.asIntN(32, BigInt(raw)));
                            } catch (_) {
                                const parsed = parseInt(raw, 10);
                                if (!Number.isNaN(parsed)) seed = parsed | 0;
                            }
                        }
                    }
                } catch (e) {}

                let data;
                try {
                    const bytes = ops.op_offline_audio_render(
                        seed, sr | 0, len | 0, freq, waveTypeId,
                        self._compThreshold, self._compKnee, self._compRatio,
                        self._compAttack, self._compRelease,
                    );
                    data = new Float32Array(bytes.buffer, bytes.byteOffset, len);
                } catch (e) {
                    data = new Float32Array(len);
                }

                const buf = {
                    numberOfChannels: self._channels,
                    length: len,
                    sampleRate: sr,
                    duration: len / sr,
                    getChannelData() { return data; },
                };
                resolve(buf);
            });
        }
    }

    // HTMLCanvasElement: getContext returns the right context
    class HTMLCanvasElement {
        #canvasId;
        #attrs;
        constructor(width = 300, height = 150) {
            this.#canvasId = ops.op_canvas_create(width, height, _getOsName(), _getCanvasSeed());
            this.#attrs = { width: String(width), height: String(height) };
            Object.defineProperty(this, 'width', { value: width, writable: true, enumerable: true, configurable: true });
            Object.defineProperty(this, 'height', { value: height, writable: true, enumerable: true, configurable: true });
            // Element base properties — fpCollect and bot.sannysoft expect these.
            // Use defineProperty because Element.prototype (which we chain into
            // at the bottom of this file) has tagName/nodeName/etc. as getters
            // with no setters — direct assignment would fail.
            Object.defineProperty(this, 'tagName', { value: 'CANVAS', configurable: true, writable: true });
            Object.defineProperty(this, 'nodeName', { value: 'CANVAS', configurable: true, writable: true });
            Object.defineProperty(this, 'nodeType', { value: 1, configurable: true, writable: true });
            Object.defineProperty(this, 'style', { value: { cssText: "" }, configurable: true, writable: true });
            Object.defineProperty(this, 'classList', {
                value: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
                configurable: true, writable: true,
            });
            Object.defineProperty(this, 'dataset', { value: {}, configurable: true, writable: true });
            Object.defineProperty(this, 'childNodes', { value: [], configurable: true, writable: true });
            Object.defineProperty(this, 'children', { value: [], configurable: true, writable: true });
        }
        // Attribute API — required by canvas fingerprinters that do
        // `canvas.setAttribute('width', 200)` before drawing.
        setAttribute(name, value) {
            this.#attrs[name] = String(value);
            if (name === "width") {
                Object.defineProperty(this, 'width', { value: parseInt(value, 10) || this.width, writable: true, enumerable: true, configurable: true });
            }
            if (name === "height") {
                Object.defineProperty(this, 'height', { value: parseInt(value, 10) || this.height, writable: true, enumerable: true, configurable: true });
            }
        }
        getAttribute(name) { return this.#attrs[name] !== undefined ? this.#attrs[name] : null; }
        removeAttribute(name) { delete this.#attrs[name]; }
        hasAttribute(name) { return name in this.#attrs; }
        getContext(type) {
            if (type === "2d") return new CanvasRenderingContext2D(this.#canvasId);
            if (type === "webgl" || type === "webgl2" || type === "experimental-webgl") {
                // FIX-D2: webgl2 → WebGL2RenderingContext (distinct class +
                // WebGL 2 surface); webgl/experimental-webgl → WebGLRenderingContext
                // with the WebGL 1 surface (_isWebGL2 = false).
                const isV2 = (type === "webgl2");
                const gl = isV2 ? new WebGL2RenderingContext() : new WebGLRenderingContext();
                return _glAttach(gl, isV2, this, this.width, this.height);
            }
            return null;
        }
        toDataURL(type) { return ops.op_canvas_to_data_url(this.#canvasId); }
        toBlob(cb, type) { cb(new Blob([this.toDataURL()])); }
        // Minimal Node API
        appendChild(child) { this.childNodes.push(child); return child; }
        removeChild(child) {
            const i = this.childNodes.indexOf(child);
            if (i >= 0) this.childNodes.splice(i, 1);
            return child;
        }
        addEventListener(type, listener, options) {
            // Inherit from Node -> EventTarget
            return super.addEventListener(type, listener, options);
        }
        removeEventListener(type, listener, options) {
            return super.removeEventListener(type, listener, options);
        }
        dispatchEvent(event) {
            return super.dispatchEvent(event);
        }
        // Clone / get bounding box — fingerprint probes may call these
        cloneNode() { return new HTMLCanvasElement(this.width, this.height); }
        getBoundingClientRect() {
            return { x: 0, y: 0, width: this.width, height: this.height, top: 0, left: 0, right: this.width, bottom: this.height };
        }
    }

    // Do NOT replace globalThis.HTMLCanvasElement — dom_bootstrap already
    // exposes it as a subclass of HTMLElement ← Element ← Node ← EventTarget.
    // Instead, chain our standalone canvas class's prototype to the dom
    // HTMLCanvasElement.prototype so `standalone instanceof HTMLCanvasElement`
    // returns true.
    //
    // Capture the DOM-side HTMLCanvasElement.prototype BEFORE the swap so we
    // Canvas backing ids and cached contexts, kept off the element objects.
    const _cvIds = (globalThis._browser_oxide && globalThis._browser_oxide.canvasIds) || new WeakMap();
    const _cvCtxMap = new WeakMap();
    const _cvCtxs = (c) => { let m = _cvCtxMap.get(c); if (!m) { m = {}; _cvCtxMap.set(c, m); } return m; };
    // can also install the lazy `_canvasId`-based methods (getContext,
    // toDataURL, ...) onto it. HTML-parsed <canvas> elements have THIS
    // prototype in their chain — not the standalone's — so without this
    // double install they would not see `getContext`. The lazy methods
    // installed further down work on both kinds of canvas (`_canvasId`
    // is initialised on demand via `_lazyInitCanvas`).
    let _domCanvasProto = null;
    if (globalThis.HTMLCanvasElement) {
        _domCanvasProto = globalThis.HTMLCanvasElement.prototype;
        Object.setPrototypeOf(HTMLCanvasElement.prototype, globalThis.HTMLCanvasElement.prototype);
        Object.setPrototypeOf(HTMLCanvasElement, globalThis.HTMLCanvasElement);
    }
    globalThis.HTMLCanvasElement = HTMLCanvasElement;
    globalThis.CanvasRenderingContext2D = CanvasRenderingContext2D;
    globalThis.WebGLRenderingContext = _gl1Public;
    // Symbol.toStringTag — some scripts check
    // Object.prototype.toString.call(ctx) which must return
    // "[object CanvasRenderingContext2D]" / "[object WebGLRenderingContext]"
    // (not "[object Object]"). Without this tag we show as a bot.
    try {
        Object.defineProperty(CanvasRenderingContext2D.prototype, Symbol.toStringTag, {
            value: "CanvasRenderingContext2D",
            configurable: true,
        });
        Object.defineProperty(WebGLRenderingContext.prototype, Symbol.toStringTag, {
            value: "WebGLRenderingContext",
            configurable: true,
        });
        // FIX-D2: WebGL2RenderingContext is its own class now — give it its own
        // toStringTag so `Object.prototype.toString.call(gl2)` returns
        // "[object WebGL2RenderingContext]" (own prop shadows the inherited one).
        Object.defineProperty(WebGL2RenderingContext.prototype, Symbol.toStringTag, {
            value: "WebGL2RenderingContext",
            configurable: true,
        });
        Object.defineProperty(WebGLRenderingContext.prototype, 'constructor', {
            value: _gl1Public,
            configurable: true,
            writable: true,
        });
        Object.defineProperty(WebGL2RenderingContext.prototype, 'constructor', {
            value: _gl2Public,
            configurable: true,
            writable: true,
        });
        Object.defineProperty(CanvasRenderingContext2D.prototype, 'constructor', {
            value: CanvasRenderingContext2D,
            configurable: true,
            writable: true,
        });
    } catch {}
    globalThis.WebGL2RenderingContext = _gl2Public;
    globalThis.AudioContext = AudioContext;
    globalThis.OfflineAudioContext = OfflineAudioContext;
    globalThis.BaseAudioContext = BaseAudioContext;
    globalThis.webkitAudioContext = AudioContext;
    // Symbol.toStringTag for audio contexts — some scripts probe these.
    try {
        Object.defineProperty(AudioContext.prototype, Symbol.toStringTag, {
            value: "AudioContext", configurable: true,
        });
        Object.defineProperty(OfflineAudioContext.prototype, Symbol.toStringTag, {
            value: "OfflineAudioContext", configurable: true,
        });
        Object.defineProperty(BaseAudioContext.prototype, Symbol.toStringTag, {
            value: "BaseAudioContext", configurable: true,
        });
    } catch {}

    // Patch document.createElement to return HTMLCanvasElement for 'canvas'
    const _origCreateElement = globalThis.document?.createElement?.bind(globalThis.document);
    if (_origCreateElement) {
        let _owner = globalThis.document;
        while (_owner && !Object.prototype.hasOwnProperty.call(_owner, "createElement")) {
            _owner = Object.getPrototypeOf(_owner);
        }
        const _origFn = _owner.createElement;
        const _canvasCreate = {
            createElement(tag) {
                if (String(tag).toLowerCase() === "canvas") return new HTMLCanvasElement();
                return _origFn.apply(this, arguments);
            },
        }.createElement;
        if (typeof _setNativeName === "function") _setNativeName(_canvasCreate, "createElement");
        Object.defineProperty(_owner, "createElement", {
            value: _canvasCreate, writable: true, enumerable: true, configurable: true,
        });
    }

    // Install canvas-specific methods on `HTMLCanvasElement.prototype`
    // directly (NOT on Element.prototype). Real Chrome's DOM uses
    // WebIDL-generated bindings where `getContext` / `toDataURL` /
    // `toBlob` are own properties of HTMLCanvasElement.prototype with
    // brand-checking that throws `TypeError: Illegal invocation` when
    // called on a non-canvas `this`. Fingerprint probes check for
    // this via `Object.getOwnPropertyDescriptor(HTMLCanvasElement
    // .prototype, 'getContext')` and by calling methods with bogus
    // `this` to observe the error message.
    const _HTMLCanvasProto = globalThis.HTMLCanvasElement &&
        globalThis.HTMLCanvasElement.prototype;
    if (_HTMLCanvasProto) {
        // Brand-check helper: Chrome throws `TypeError: Illegal
        // invocation` with no stack-relevant info beyond the message.
        //
        // We accept either `tagName === "CANVAS"` (for HTML-parsed
        // canvases whose tag name is authoritative) or
        // `this instanceof HTMLCanvasElement` (for standalone
        // canvases from createElement whose constructor sets
        // tagName after assigning width/height). This matches the
        // shape probes fingerprinters actually run while allowing
        // partially-constructed canvases to pass the setter path.
        function _requireCanvas(self, methodName) {
            const ok =
                self &&
                (self.tagName === "CANVAS" ||
                    self instanceof globalThis.HTMLCanvasElement);
            if (!ok) {
                throw new TypeError(
                    "Failed to execute '" +
                        methodName +
                        "' on 'HTMLCanvasElement': Illegal invocation"
                );
            }
        }
        function _lazyInitCanvas(self) {
            if (!_cvIds.get(self)) {
                const w = parseInt(self.getAttribute && self.getAttribute("width")) || 300;
                const h = parseInt(self.getAttribute && self.getAttribute("height")) || 150;
                _cvIds.set(self, ops.op_canvas_create(w, h, _getOsName(), _getCanvasSeed()));
            }
        }

        Object.defineProperty(_HTMLCanvasProto, "getContext", {
            value: function getContext(type) {
                _requireCanvas(this, "getContext");
                _lazyInitCanvas(this);
                if (type === "2d") return new CanvasRenderingContext2D(_cvIds.get(this));
                if (
                    type === "webgl" ||
                    type === "webgl2" ||
                    type === "experimental-webgl"
                ) {
                    const w = parseInt(this.getAttribute("width")) || 300;
                    const h = parseInt(this.getAttribute("height")) || 150;
                    // FIX-D2: distinct class + surface per requested version.
                    const isV2 = (type === "webgl2");
                    const gl = isV2
                        ? new WebGL2RenderingContext(_cvIds.get(this), w, h)
                        : new WebGLRenderingContext(_cvIds.get(this), w, h);
                    return _glAttach(gl, isV2, this);
                }
                return null;
            },
            writable: true,
            configurable: true,
            enumerable: false,
        });

        Object.defineProperty(_HTMLCanvasProto, "toDataURL", {
            value: function toDataURL(_type) {
                _requireCanvas(this, "toDataURL");
                // Auto-allocate a canvas if none yet — real Chrome
                // serializes any HTMLCanvasElement, even one whose 2D
                // context was never requested. The result is a fully
                // transparent PNG of the element's width × height.
                if (!_cvIds.get(this)) {
                    try { this.getContext("2d"); } catch (_e) {}
                }
                if (!_cvIds.get(this)) return "data:,";
                return ops.op_canvas_to_data_url(_cvIds.get(this));
            },
            writable: true,
            configurable: true,
            enumerable: false,
        });

        Object.defineProperty(_HTMLCanvasProto, "toBlob", {
            value: function toBlob(cb, type) {
                _requireCanvas(this, "toBlob");
                if (typeof cb !== "function") {
                    throw new TypeError(
                        "Failed to execute 'toBlob' on 'HTMLCanvasElement': callback is not a function"
                    );
                }
                // Match Chrome: the callback fires asynchronously on
                // the next microtask, not synchronously.
                const url = _cvIds.get(this) ? ops.op_canvas_to_data_url(_cvIds.get(this)) : "data:,";
                queueMicrotask(() => {
                    try {
                        cb(new Blob([url], { type: type || "image/png" }));
                    } catch (_e) {}
                });
            },
            writable: true,
            configurable: true,
            enumerable: false,
        });

        // Note: `width` and `height` are deliberately NOT installed on
        // the prototype here. The standalone canvas class in this
        // bootstrap sets them as own instance properties in its
        // constructor before `tagName` is defined, so adding a
        // brand-checking prototype setter breaks construction. A
        // prototype-level width/height accessor would also collide
        // with HTML-parsed `<canvas>` elements whose `getAttribute`
        // path is already canonical. Leave them as instance props.
    }

    // OffscreenCanvas — real canvas-backed implementation.
    //
    // Replaces the minimal stub from window_bootstrap.js (which had
    // `getContext() → null`). With canvas_ext already wired in for
    // the main thread and an identical bootstrap loading in workers,
    // `new OffscreenCanvas(w, h).getContext('2d')` now returns a
    // functional CanvasRenderingContext2D backed by the same ops the
    // on-DOM `<canvas>` element uses — real fillRect, real text,
    // real toDataURL.
    //
    // Anti-fingerprint sites probe this path via
    // `const ctx = new OffscreenCanvas(w, h).getContext('2d'); ctx.fillText(...)`.
    class RealOffscreenCanvas extends EventTarget {
        constructor(width, height) {
            super();
            this.width = width | 0;
            this.height = height | 0;
            _cvIds.set(this, 0);
        }
        getContext(type, _opts) {
            if (type === "2d") {
                if (!_cvIds.get(this)) {
                    _cvIds.set(this, ops.op_canvas_create(this.width, this.height, _getOsName(), _getCanvasSeed()));
                }
                const ctxs = _cvCtxs(this);
                if (!ctxs['2d']) {
                    ctxs['2d'] = new CanvasRenderingContext2D(_cvIds.get(this));
                    ctxs['2d'].canvas = this;
                }
                return ctxs['2d'];
            }
            if (type === "webgl" || type === "webgl2" || type === "experimental-webgl") {
                // FP parity: a real OffscreenCanvas exposes WebGL. Some
                // fingerprint workers read webGLVendor/webGLRenderer via
                // `new OffscreenCanvas(1,1).getContext('webgl')` →
                // gl.getParameter(UNMASKED_VENDOR_WEBGL); returning null here
                // differed from real Chrome (the on-DOM <canvas> already
                // supports WebGL).
                // Back it with the same profile-spoofed context that <canvas>
                // getContext uses (canvas_bootstrap.js:1232-1234).
                if (!_cvIds.get(this)) {
                    _cvIds.set(this, ops.op_canvas_create(this.width, this.height, _getOsName(), _getCanvasSeed()));
                }
                const _k = (type === "webgl2") ? "webgl2" : "webgl";
                const ctxs = _cvCtxs(this);
                if (!ctxs[_k]) {
                    const isV2 = (type === "webgl2");
                    const gl = isV2
                        ? new WebGL2RenderingContext(_cvIds.get(this), this.width, this.height)
                        : new WebGLRenderingContext(_cvIds.get(this), this.width, this.height);
                    ctxs[_k] = _glAttach(gl, isV2, this);
                }
                return ctxs[_k];
            }
            return null;
        }
        transferToImageBitmap() {
            const self = this;
            return {
                width: self.width,
                height: self.height,
                _canvasId: _cvIds.get(self),
                close() {},
            };
        }
        async convertToBlob(options) {
            const type = (options && options.type) || "image/png";
            if (!_cvIds.get(this)) {
                return new Blob([], { type });
            }
            // toDataURL returns `data:<type>;base64,<data>` — strip
            // the prefix and decode to bytes for a real Blob body.
            const url = ops.op_canvas_to_data_url(_cvIds.get(this));
            const comma = url.indexOf(",");
            if (comma < 0) return new Blob([], { type });
            const b64 = url.slice(comma + 1);
            const bin = typeof atob === "function" ? atob(b64) : "";
            const bytes = new Uint8Array(bin.length);
            for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
            return new Blob([bytes], { type });
        }
    }
    Object.defineProperty(RealOffscreenCanvas.prototype, Symbol.toStringTag, {
        value: "OffscreenCanvas",
        configurable: true,
    });
    // Install as the canonical global — overwrites the window_bootstrap stub.
    globalThis.OffscreenCanvas = RealOffscreenCanvas;

    // Mask methods as native
    if (typeof _maskAsNative === 'function') {
        _maskAsNative(CanvasRenderingContext2D.prototype, 
            'fillRect', 'strokeRect', 'clearRect', 'beginPath', 'moveTo', 'lineTo',
            'fill', 'stroke', 'closePath', 'arc', 'arcTo', 'bezierCurveTo',
            'quadraticCurveTo', 'rect', 'fillText', 'strokeText', 'measureText',
            'save', 'restore', 'translate', 'rotate', 'scale', 'setTransform',
            'resetTransform', 'getTransform', 'createLinearGradient', 
            'createRadialGradient', 'createPattern', 'getImageData', 'putImageData',
            'drawImage', 'isPointInPath', 'isPointInStroke');
        
        _maskAsNative(RealOffscreenCanvas.prototype, 'getContext', 'transferToImageBitmap', 'convertToBlob');

        // HTMLCanvasElement.prototype.transferControlToOffscreen — Chrome
        // 69+ method that returns a new OffscreenCanvas bound to this
        // element. Commonly probed as a real-Chrome
        // signal. Spec: https://html.spec.whatwg.org/#dom-canvas-transfercontroltooffscreen
        if (_HTMLCanvasProto && typeof _HTMLCanvasProto.transferControlToOffscreen !== "function") {
            const _transferControlToOffscreen = function transferControlToOffscreen() {
                const ok = this && (this.tagName === "CANVAS" ||
                    this instanceof globalThis.HTMLCanvasElement);
                if (!ok) {
                    throw new TypeError(
                        "Failed to execute 'transferControlToOffscreen' on 'HTMLCanvasElement': Illegal invocation");
                }
                if (this._offscreenTransferred) {
                    throw new DOMException(
                        "Cannot transfer control from a canvas for more than one time.",
                        "InvalidStateError");
                }
                const w = this.width || 300;
                const h = this.height || 150;
                this._offscreenTransferred = true;
                return new RealOffscreenCanvas(w, h);
            };
            Object.defineProperty(_HTMLCanvasProto, "transferControlToOffscreen", {
                value: _transferControlToOffscreen, configurable: true, writable: true,
            });
            try { _maskAsNative(_HTMLCanvasProto, 'transferControlToOffscreen'); } catch (_) {}
        }

        if (_HTMLCanvasProto) {
            _maskAsNative(_HTMLCanvasProto, 'getContext', 'toDataURL', 'toBlob');
        }

        // Mirror the lazy-init canvas methods onto the DOM-side
        // HTMLCanvasElement.prototype too. HTML-parsed <canvas> elements
        // returned by `document.getElementById(...)` have that prototype
        // in their chain — not the standalone one — so without this
        // mirror, `elem.getContext` is `undefined` on every parsed canvas.
        // The standalone methods read `_cvIds.get(this)` (initialised lazily
        // via `_lazyInitCanvas`), which works for both kinds of canvas.
        if (_domCanvasProto && _domCanvasProto !== _HTMLCanvasProto) {
            for (const name of ['getContext', 'toDataURL', 'toBlob', 'transferControlToOffscreen']) {
                const desc = Object.getOwnPropertyDescriptor(_HTMLCanvasProto, name);
                if (desc && !Object.getOwnPropertyDescriptor(_domCanvasProto, name)) {
                    Object.defineProperty(_domCanvasProto, name, desc);
                }
            }
        }

        if (globalThis.AudioContext) {
            _maskAsNative(AudioContext.prototype, 'createOscillator', 'createDynamicsCompressor', 'close', 'suspend', 'resume');
        }
        if (globalThis.OfflineAudioContext) {
            _maskAsNative(OfflineAudioContext.prototype, 'startRendering');
        }
        if (globalThis.BaseAudioContext) {
            _maskAsNative(BaseAudioContext.prototype, 'createOscillator', 'createDynamicsCompressor', 'createAnalyser', 'createGain', 'createBiquadFilter');
        }
        
        // Mask every own-function method on WebGL[2]RenderingContext.prototype.
        // Many scripts inspect Function.prototype.toString of
        // these methods, which must serialize as native code. Iterating
        // the prototype's own names is durable as the engine grows method
        // coverage — every new method gets masked automatically.
        const _maskAllProtoFns = (proto) => {
            if (!proto) return;
            const names = [];
            for (const n of Object.getOwnPropertyNames(proto)) {
                if (n === 'constructor') continue;
                const d = Object.getOwnPropertyDescriptor(proto, n);
                if (d && typeof d.value === 'function') names.push(n);
            }
            if (names.length) _maskAsNative(proto, ...names);
        };
        if (globalThis.WebGLRenderingContext) {
            _maskAllProtoFns(globalThis.WebGLRenderingContext.prototype);
        }
        if (globalThis.WebGL2RenderingContext) {
            _maskAllProtoFns(globalThis.WebGL2RenderingContext.prototype);
        }
    }
})(globalThis);
