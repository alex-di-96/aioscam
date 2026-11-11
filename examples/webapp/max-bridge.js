/**
 * max-bridge.js — Promise-based wrapper for Max WebApp Bridge SDK
 *
 * Wraps window.WebApp.* with clean async API and graceful fallback
 * when not running inside the Max client (browser/dev mode).
 *
 * Usage:
 *   const bridge = new MaxBridge();
 *   if (!bridge.isAvailable) console.warn("Not in Max client");
 *
 *   const user = bridge.user;
 *   const contact = await bridge.requestContact();
 *   await bridge.haptic.impact("light");
 *
 * All async methods reject with { error: { code: string } }
 * when the Bridge returns an error or is unavailable.
 */

class MaxBridge {
    constructor() {
        this._wb = (typeof window !== "undefined" && window.WebApp) || null;
    }

    // ── Meta ────────────────────────────────────────────────────────────────

    /** True when running inside the Max client WebView. */
    get isAvailable() { return !!this._wb; }

    /** Platform string: 'ios' | 'android' | 'desktop' | 'web' | null */
    get platform() { return this._wb?.platform ?? null; }

    /** Max version string, e.g. "25.9.16" */
    get version() { return this._wb?.version ?? null; }

    // ── initData ────────────────────────────────────────────────────────────

    /**
     * Raw initData string for server-side HMAC validation.
     * Send this to your backend — never trust initDataUnsafe directly.
     */
    get initData() {
        if (this._wb?.initData) return this._wb.initData;
        // MAX also supplies WebAppData in the launch URL fragment. Decode
        // this outer layer once; the backend validates the inner query string.
        if (typeof window === "undefined") return "";
        const values = new URLSearchParams((window.location?.hash ?? "").slice(1)).getAll("WebAppData");
        return values.length === 1 ? values[0] : "";
    }

    /** Parsed initData WITHOUT signature — do NOT use for auth decisions. */
    get initDataUnsafe() { return this._wb?.initDataUnsafe ?? {}; }

    /** Shortcut: current user from initDataUnsafe. */
    get user() { return this._wb?.initDataUnsafe?.user ?? null; }

    /** start_param from OpenAppButton payload or deeplink. */
    get startParam() { return this._wb?.initDataUnsafe?.start_param ?? null; }

    // ── Contact ─────────────────────────────────────────────────────────────

    /**
     * Request user's phone number.
     * Validate the returned hash server-side via validate_contact().
     *
     * @returns {Promise<{phone: string, authDate: string, hash: string}>}
     */
    async requestContact() {
        this._require("requestContact");
        return this._wb.requestContact();
    }

    // ── Links & Files ────────────────────────────────────────────────────────

    /**
     * Open a URL in the external browser.
     * Must be called from a user click handler.
     * @param {string} url
     */
    openLink(url) {
        this._require("openLink");
        this._wb.openLink(url);
    }

    /**
     * Open a Max deeplink (https://max.ru/...) or fall back to browser.
     * @param {string} url
     */
    openMaxLink(url) {
        this._require("openMaxLink");
        this._wb.openMaxLink(url);
    }

    /**
     * Download a file. Must be HTTPS and called from a user click handler.
     * @param {string} url
     * @param {string} fileName
     * @returns {Promise<{status: 'downloading'|'cancelled'}>}
     */
    async downloadFile(url, fileName) {
        this._require("downloadFile");
        return this._wb.downloadFile(url, fileName);
    }

    // ── Sharing ──────────────────────────────────────────────────────────────

    /**
     * Native OS share sheet (iOS/Android only).
     * @param {{text?: string, link?: string}} params  At least one required.
     * @returns {Promise<{status: 'shared'|'cancelled'}>}
     */
    async shareContent(params) {
        this._require("shareContent");
        return this._wb.shareContent(params);
    }

    /**
     * Share inside Max (text/link OR forward a message by mid).
     * @param {{text?: string, link?: string}|{mid: string, chatType: 'DIALOG'|'CHAT'}} params
     * @returns {Promise<{status: 'shared'|'cancelled'}>}
     */
    async shareMaxContent(params) {
        this._require("shareMaxContent");
        return this._wb.shareMaxContent(params);
    }

    // ── QR Code ─────────────────────────────────────────────────────────────

    /**
     * Open QR / barcode scanner.
     * @param {boolean} [fileSelect=true]  Allow gallery selection in addition to camera.
     * @returns {Promise<{value: string}>}
     */
    async openCodeReader(fileSelect = true) {
        this._require("openCodeReader");
        return this._wb.openCodeReader(fileSelect);
    }

    // ── Closing Confirmation ─────────────────────────────────────────────────

    /** Show "are you sure?" dialog when user tries to close the mini-app. */
    enableClosingConfirmation() {
        this._wb?.enableClosingConfirmation();
    }

    disableClosingConfirmation() {
        this._wb?.disableClosingConfirmation();
    }

    // ── Screen ───────────────────────────────────────────────────────────────

    /**
     * Set screen to maximum brightness for 30 seconds (iOS/Android).
     * @returns {Promise<{maxBrightness: boolean}>}
     */
    async requestMaxBrightness() {
        this._require("requestScreenMaxBrightness");
        return this._wb.requestScreenMaxBrightness();
    }

    /**
     * Restore screen brightness to user setting.
     * @returns {Promise<{maxBrightness: boolean}>}
     */
    async restoreBrightness() {
        this._require("restoreScreenBrightness");
        return this._wb.restoreScreenBrightness();
    }

    // ── Back Button ──────────────────────────────────────────────────────────

    /**
     * Back button controller.
     *
     * @example
     * bridge.backButton.show();
     * bridge.backButton.onClick(() => history.back());
     */
    get backButton() {
        const wb = this._wb;
        return {
            get isVisible() { return wb?.BackButton?.isVisible ?? false; },
            show: () => wb?.BackButton?.show(),
            hide: () => wb?.BackButton?.hide(),
            onClick: (cb) => wb?.BackButton?.onClick(cb),
            offClick: (cb) => wb?.BackButton?.offClick(cb),
        };
    }

    // ── Haptic Feedback ──────────────────────────────────────────────────────

    /**
     * Haptic feedback controller (iOS/Android only).
     *
     * @example
     * await bridge.haptic.impact("medium");
     * await bridge.haptic.notification("success");
     * await bridge.haptic.selectionChanged();
     */
    get haptic() {
        const wb = this._wb;
        return {
            /**
             * @param {'light'|'medium'|'heavy'|'rigid'|'soft'} style
             * @param {boolean} [disableVibrationFallback=false]
             */
            impact: (style, disableVibrationFallback = false) =>
                wb?.HapticFeedback?.impactOccurred(style, disableVibrationFallback)
                    ?? Promise.resolve({ status: "unavailable" }),

            /**
             * @param {'error'|'success'|'warning'} type
             * @param {boolean} [disableVibrationFallback=false]
             */
            notification: (type, disableVibrationFallback = false) =>
                wb?.HapticFeedback?.notificationOccurred(type, disableVibrationFallback)
                    ?? Promise.resolve({ status: "unavailable" }),

            /** Use on selection change, not on confirmation. */
            selectionChanged: (disableVibrationFallback = false) =>
                wb?.HapticFeedback?.selectionChanged(disableVibrationFallback)
                    ?? Promise.resolve({ status: "unavailable" }),
        };
    }

    // ── Device Storage ───────────────────────────────────────────────────────

    /**
     * Unencrypted per-bot local storage (iOS/Android).
     * Do NOT store secrets here — use secureStorage instead.
     *
     * @example
     * await bridge.deviceStorage.set("theme", "dark");
     * const { value } = await bridge.deviceStorage.get("theme");
     */
    get deviceStorage() {
        const wb = this._wb;
        return {
            set: (key, value) => wb?.DeviceStorage?.setItem(key, value),
            get: (key) => wb?.DeviceStorage?.getItem(key),
            remove: (key) => wb?.DeviceStorage?.removeItem(key),
            clear: () => wb?.DeviceStorage?.clear(),
        };
    }

    // ── Secure Storage ───────────────────────────────────────────────────────

    /**
     * Encrypted per-bot secure storage (iOS/Android, max 10 keys).
     * Use for auth tokens and user preferences that need protection.
     *
     * @example
     * await bridge.secureStorage.set("session", token);
     * const { value } = await bridge.secureStorage.get("session");
     */
    get secureStorage() {
        const wb = this._wb;
        return {
            set: (key, value) => wb?.SecureStorage?.setItem(key, value),
            get: (key) => wb?.SecureStorage?.getItem(key),
            remove: (key) => wb?.SecureStorage?.removeItem(key),
            clear: () => wb?.SecureStorage?.clear(),
        };
    }

    // ── Biometric ────────────────────────────────────────────────────────────

    /**
     * Biometric authentication manager (iOS/Android).
     *
     * @example
     * const info = await bridge.biometric.init();
     * if (info.available) {
     *   const { token } = await bridge.biometric.authenticate("Confirm payment");
     * }
     */
    get biometric() {
        const wb = this._wb;
        return {
            /**
             * @returns {Promise<{available, type, accessRequested, accessGranted, tokenSaved, deviceId}>}
             */
            init: () => wb?.BiometricManager?.init(),

            get isInited() { return wb?.BiometricManager?.isInited ?? false; },
            get isAvailable() { return wb?.BiometricManager?.isBiometricAvailable ?? false; },
            get isAccessGranted() { return wb?.BiometricManager?.isAccessGranted ?? false; },
            get type() { return wb?.BiometricManager?.biometricType ?? []; },
            get deviceId() { return wb?.BiometricManager?.deviceId ?? null; },

            /** @param {string} [reason]  Shown to user. Max 128 chars. */
            requestAccess: (reason) => wb?.BiometricManager?.requestAccess(reason),

            /** @param {string} [reason]  @returns {Promise<{status:'authorized', token:string}>} */
            authenticate: (reason) => wb?.BiometricManager?.authenticate(reason),

            /** @param {string} [token]  Omit to delete saved token. */
            updateToken: (token, reason) => wb?.BiometricManager?.updateBiometricToken(token, reason),

            /** Opens privacy settings; closes the mini-app. */
            openSettings: () => wb?.BiometricManager?.openSettings(),
        };
    }

    // ── Camera / microphone permissions ──────────────────────────────────────

    /**
     * Access to the device camera and microphone (MAX Bridge, October 2026).
     * Available on Android and in the web client only — check `isCameraAvailable`
     * / `isMicAvailable` and hide the feature elsewhere.
     *
     * Consent has two levels: the mini-app's own permission inside MAX and the
     * system permission of MAX itself; both must be granted before
     * `navigator.mediaDevices.getUserMedia()` works. On the web call
     * getUserMedia() on every launch.
     *
     * @example
     * await bridge.permissions.init();
     * const info = await bridge.permissions.requestAccess(["camera", "mic"], "Для видеозвонка");
     * if (info.camera.appAccessGranted && info.camera.systemAccessGranted) {
     *   const stream = await navigator.mediaDevices.getUserMedia({ video: true });
     * }
     */
    get permissions() {
        const wb = this._wb;
        return {
            /** Loads the current permission state; call before the getters. */
            init: () => wb?.PermissionsManager?.init(),

            get isInited() { return wb?.PermissionsManager?.isInited ?? false; },
            get isCameraAvailable() { return wb?.PermissionsManager?.isCameraAvailable ?? false; },
            get isMicAvailable() { return wb?.PermissionsManager?.isMicAvailable ?? false; },
            get isCameraGranted() {
                const pm = wb?.PermissionsManager;
                return Boolean(pm?.isCameraAppAccessGranted && pm?.isCameraSystemAccessGranted);
            },
            get isMicGranted() {
                const pm = wb?.PermissionsManager;
                return Boolean(pm?.isMicAppAccessGranted && pm?.isMicSystemAccessGranted);
            },

            /**
             * @param {'camera'|'mic'|Array<'camera'|'mic'>} kinds
             * @param {string} [reason]  Shown to the user, 1-128 characters.
             * @returns {Promise<{camera?: object, mic?: object}>}
             */
            requestAccess: (kinds, reason) => wb?.PermissionsManager?.requestAccess(kinds, reason),

            /** Opens the mini-app's permissions inside MAX. */
            openMaxSettings: () => wb?.PermissionsManager?.openMaxSettings(),

            /** Opens the system permission settings of MAX. */
            openSystemSettings: () => wb?.PermissionsManager?.openSystemSettings(),
        };
    }

    // ── NFC ──────────────────────────────────────────────────────────────────

    /**
     * NFC tag emulation (Android only).
     *
     * @example
     * const info = await bridge.nfc.init();
     * if (info.available && info.enabled) {
     *   const result = await bridge.nfc.emulate("payload");
     * }
     */
    get nfc() {
        const wb = this._wb;
        return {
            /** @returns {Promise<{available, enabled, accessRevoked?}>} */
            init: () => wb?.NfcManager?.init(),

            get isInited() { return wb?.NfcManager?.isInited ?? false; },

            /** Opens NFC system settings; closes the mini-app. */
            openSettings: () => wb?.NfcManager?.openSystemSettings(),

            /**
             * Emulate NFC tag. Call without argument to stop broadcasting.
             * @param {string} [payload]
             * @returns {Promise<{status:'scanned'|'stopped'}>}
             */
            emulate: (payload) => wb?.NfcManager?.emulateNfcTag(payload),
        };
    }

    // ── Screen Capture ───────────────────────────────────────────────────────

    /**
     * Screen capture control (iOS/Android).
     *
     * @example
     * await bridge.screenCapture.disable();  // block screenshots
     */
    get screenCapture() {
        const wb = this._wb;
        return {
            enable: () => wb?.ScreenCapture?.enableScreenCapture(),
            disable: () => wb?.ScreenCapture?.disableScreenCapture(),
        };
    }

    // ── Auth helper ──────────────────────────────────────────────────────────

    /**
     * Send initData to the bot API for server-side validation.
     * The server responds with the validated user object.
     *
     * @param {string} apiUrl  Your bot's /api/auth endpoint URL
     * @returns {Promise<Object>}  Parsed JSON response
     */
    async authenticate(apiUrl) {
        const resp = await fetch(apiUrl, {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "Authorization": `MaxWebApp ${this.initData}`,
            },
            body: JSON.stringify({}),
        });
        if (!resp.ok) {
            const err = await resp.json().catch(() => ({}));
            throw new Error(err.error || `HTTP ${resp.status}`);
        }
        return resp.json();
    }

    /**
     * Open a short-lived server session for this mini-app launch
     * (needs WebAppMiddleware(sessions=...) on the server). See MaxSession.
     *
     * @param {Object} [options]  MaxSession options (apiBase, apiPrefix, onExpired, …)
     * @returns {MaxSession}
     */
    createSession(options = {}) {
        return new MaxSession({ initData: this.initData, ...options });
    }

    // ── Internal ─────────────────────────────────────────────────────────────

    _require(method) {
        if (!this._wb) {
            throw new Error(`MaxBridge.${method}: not running inside Max client`);
        }
    }
}

/**
 * MaxSession — page side of aioscam WebApp sessions.
 *
 * initData is a bearer credential: whoever holds the string acts as the user
 * until it expires, and MAX gives no way to get a fresh one without reopening
 * the mini-app. A session avoids both a long-lived string and hourly
 * reopening:
 *
 *   1. start() sends initData to the server ONCE and receives a session key
 *      that lives for minutes;
 *   2. while the page is open the key is swapped for a new one in the
 *      background (and right away when the page wakes up after sleeping);
 *   3. fetch()/json() send `Authorization: MaxSession <key>` and, when the
 *      server answers 401, renew the key and repeat the request once;
 *   4. events() opens an event stream with a single-use ticket, so nothing
 *      reusable is ever put into a URL (URLs end up in access logs).
 *
 * When the session cannot be continued (the page slept longer than the key
 * lives, the server closed the session, the bot restarted without session
 * storage) `onExpired` is called once — show "Session expired, reopen the
 * mini-app" there.
 *
 * The key is kept in sessionStorage, so reloading the page or moving between
 * pages of the same mini-app continues the session. Do NOT close the session
 * on `pagehide`: that event also fires on navigation, and the next page
 * could not open a new session with the already used initData.
 *
 * Usage:
 *   const bridge = new MaxBridge();
 *   const session = bridge.createSession({
 *       onExpired: () => showBanner("Сессия истекла — откройте заново"),
 *   });
 *   const me = await session.json("/me");                      // GET /api/me
 *   await session.json("/send", { method: "POST", json: { text: "hi" } });
 *   const stream = session.events("/events", {
 *       events: { notify: (data) => console.log(data) },
 *   });
 *   // stream.close();
 */
class MaxSession {
    /**
     * @param {Object}   [options]
     * @param {string}   [options.initData]   Raw initData (bridge.initData).
     * @param {string}   [options.apiBase=""] Origin of the bot API when it differs from the page's.
     * @param {string}   [options.apiPrefix="/api"]  Same value as WebAppMiddleware(api_prefix=...).
     * @param {Function} [options.onExpired]  Called once with an Error ({code, status}) when the
     *                                        session cannot be continued.
     * @param {Storage|null} [options.storage]  Where the key lives between page loads
     *                                        (default sessionStorage; null = memory only).
     * @param {Function} [options.fetch] [options.EventSource] [options.now] [options.timers]
     *                                        Replacements for tests.
     */
    constructor(options = {}) {
        this._initData = options.initData ?? "";
        this._base = (options.apiBase ?? "") + (options.apiPrefix ?? "/api");
        this.onExpired = options.onExpired ?? null;

        this._fetch = options.fetch ?? ((...args) => fetch(...args));
        this._EventSource = options.EventSource
            ?? (typeof EventSource !== "undefined" ? EventSource : null);
        this._now = options.now ?? (() => Date.now());
        this._timers = options.timers ?? {
            setTimeout: (fn, ms) => setTimeout(fn, ms),
            clearTimeout: (id) => clearTimeout(id),
        };
        this._storage = options.storage !== undefined ? options.storage : MaxSession._sessionStorage();
        this._storageKey = "aioscam.session:" + this._base;

        this._key = "";
        this._keyExpiresAt = 0;   // ms: the server stops accepting the key
        this._refreshAt = 0;      // ms: time to ask for the next key
        this._timer = null;
        this._renewing = null;    // the renewal in flight, shared by all callers
        this._starting = null;
        this._expired = false;
        this._streams = new Set();

        // Timers do not run while the mini-app is in the background. When it
        // comes back, renew at once instead of waiting for the next request.
        if (typeof document !== "undefined" && document.addEventListener) {
            document.addEventListener("visibilitychange", () => {
                if (document.visibilityState === "visible") this._wake();
            });
        }
    }

    /** True while the page holds a key the server should still accept. */
    get active() { return !this._expired && this._hasKey(); }

    /** True once the session has ended for good (onExpired was called). */
    get expired() { return this._expired; }

    /**
     * Make sure a session exists: continue the stored one or open a new one
     * with initData. fetch()/json()/events() call this themselves.
     */
    start() {
        if (this._expired) return Promise.reject(MaxSession._error("session_expired", 401));
        if (this._hasKey()) return Promise.resolve();
        if (!this._starting) {
            this._starting = this._start().finally(() => { this._starting = null; });
        }
        return this._starting;
    }

    /**
     * fetch() with the session key attached. `path` is relative to the API
     * prefix ("/me" -> "/api/me"); an absolute URL is used as is.
     * On 401 the key is renewed and the request repeated once.
     *
     * @returns {Promise<Response>}
     */
    async fetch(path, options = {}) {
        await this.start();
        let response = await this._send(path, options);
        if (response.status === 401) {
            // The key was replaced or ran out (for instance the page slept).
            try {
                await this._renew();
            } catch (_) {
                return response;   // could not continue; onExpired has been told if it is final
            }
            response = await this._send(path, options);
        }
        return response;
    }

    /**
     * fetch() + JSON. Pass `json: {...}` to send a JSON body. Rejects with an
     * Error carrying `status` and the server's `code` when the answer is not 2xx.
     *
     * @returns {Promise<Object>}
     */
    async json(path, options = {}) {
        const { json, ...rest } = options;
        if (json !== undefined) {
            rest.body = JSON.stringify(json);
            rest.headers = { "Content-Type": "application/json", ...(rest.headers || {}) };
            rest.method = rest.method || "POST";
        }
        const response = await this.fetch(path, rest);
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw MaxSession._error(data.code, response.status, data.error);
        return data;
    }

    /**
     * Subscribe to the server's event stream (EventStreamManager.stream()).
     *
     * A fresh single-use ticket is requested for every connection, and the
     * stream is re-established by this method — never by EventSource itself,
     * whose automatic reconnect would repeat the URL with the spent ticket.
     *
     * @param {string} path  Stream endpoint relative to the API prefix.
     * @param {Object} [handlers]
     * @param {Object<string, Function>} [handlers.events]  Event name -> fn(data, rawEvent).
     * @param {Function} [handlers.onOpen]  The stream is connected.
     * @param {Function} [handlers.onDown]  The stream dropped (a reconnect is scheduled).
     * @returns {{close: Function}}
     */
    events(path, handlers = {}) {
        const { events = {}, onOpen = null, onDown = null } = handlers;
        const stream = { closed: false, source: null, timer: null, attempt: 0 };

        const retry = (delay) => {
            if (stream.closed || this._expired) return;
            stream.attempt += 1;
            const wait = delay ?? Math.min(30000, 1000 * 2 ** Math.min(stream.attempt, 5));
            stream.timer = this._timers.setTimeout(run, wait);
        };

        const connect = async () => {
            stream.timer = null;
            if (stream.closed || this._expired) return;
            let ticket;
            try {
                ({ ticket } = await this.json("/session/ticket", { method: "POST" }));
            } catch (_) {
                return retry();   // offline or busy; retry() stops by itself once the session has ended
            }
            if (stream.closed || this._expired) return;

            const url = this._url(path);
            const source = new this._EventSource(
                url + (url.includes("?") ? "&" : "?") + "ticket=" + encodeURIComponent(ticket),
            );
            stream.source = source;
            source.onopen = () => { stream.attempt = 0; if (onOpen) onOpen(); };
            for (const [name, handler] of Object.entries(events)) {
                source.addEventListener(name, (event) => {
                    let data = event.data;
                    try { data = JSON.parse(event.data); } catch (_) { /* not JSON: pass the text */ }
                    handler(data, event);
                });
            }
            const reconnect = (delay) => {
                if (stream.source !== source) return;   // already replaced
                source.close();
                stream.source = null;
                if (onDown) onDown();
                retry(delay);
            };
            // The server ended the stream because its authorisation ran out:
            // come back at once — the ticket request renews the key or
            // finds out that the session is over.
            source.addEventListener("auth_expired", () => reconnect(0));
            source.onerror = () => reconnect();
        };

        // connect() must never leave a rejected promise behind: whatever goes
        // wrong while connecting is just another reason to try again.
        const run = () => { connect().catch(() => retry()); };

        const controller = {
            close: () => {
                stream.closed = true;
                if (stream.timer !== null) this._timers.clearTimeout(stream.timer);
                if (stream.source) stream.source.close();
                stream.source = null;
                this._streams.delete(controller);
            },
        };
        this._streams.add(controller);
        if (!this._EventSource) {
            controller.close();
            throw new Error("MaxSession.events: EventSource is not available");
        }
        run();
        return controller;
    }

    /**
     * End the session now: the server forgets the key, streams are closed.
     * For an explicit "log out" — not for `pagehide` (see the class comment).
     */
    async close() {
        const key = this._key;
        this._stop();
        if (!key) return;
        try {
            await this._fetch(this._base + "/session/close", {
                method: "POST",
                headers: { "Authorization": "MaxSession " + key },
                keepalive: true,   // allowed to finish while the page is going away
            });
        } catch (_) { /* the key dies by itself within its lifetime */ }
    }

    // ── Internal ─────────────────────────────────────────────────────────────

    async _start() {
        if (this._restore()) {
            if (this._now() < this._refreshAt) { this._schedule(); return; }
            // Stored key is due for renewal (the previous page left a while ago).
            try { await this._renew(); return; } catch (error) {
                if (this._expired) throw error;
                if (this._hasKey()) { this._schedule(); return; }   // server busy/offline, key still good
            }
        }
        if (this._expired) throw MaxSession._error("session_expired", 401);
        if (!this._hasKey()) await this._renew();
    }

    _hasKey() { return Boolean(this._key) && this._now() < this._keyExpiresAt; }

    _url(path) {
        return /^https?:\/\//i.test(path) ? path : this._base + path;
    }

    _send(path, options) {
        const headers = { ...MaxSession._plainHeaders(options.headers) };
        headers["Authorization"] = "MaxSession " + this._key;
        return this._fetch(this._url(path), { ...options, headers });
    }

    /** One renewal at a time: concurrent callers share the same attempt. */
    _renew() {
        if (!this._renewing) {
            this._renewing = this._doRenew().finally(() => { this._renewing = null; });
        }
        return this._renewing;
    }

    async _doRenew() {
        if (this._expired) throw MaxSession._error("session_expired", 401);
        if (this._key) {
            const response = await this._fetch(this._base + "/session/refresh", {
                method: "POST",
                headers: { "Authorization": "MaxSession " + this._key },
            });
            if (response.ok) { this._accept(await response.json()); return; }
            if (response.status !== 401) {
                // Server trouble, not a verdict on the key: keep it and try later.
                throw MaxSession._error("unavailable", response.status);
            }
            this._forget();   // the server does not accept this key any more
        }
        // No usable key: the only other credential is this launch's initData,
        // which the server accepts once and only while it is fresh.
        try {
            await this._open();
        } catch (error) {
            if (error.status === 401 || error.status === 404 || error.code === "no_init_data") {
                this._expire(error);
            }
            throw error;
        }
    }

    async _open() {
        if (!this._initData) throw MaxSession._error("no_init_data", 0, "initData is not available");
        const response = await this._fetch(this._base + "/session", {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "Authorization": "MaxWebApp " + this._initData,
            },
            body: "{}",
        });
        if (!response.ok) {
            const data = await response.json().catch(() => ({}));
            throw MaxSession._error(data.code, response.status, data.error);
        }
        this._accept(await response.json());
    }

    _accept(grant) {
        const now = this._now();
        this._key = grant.key;
        this._keyExpiresAt = now + grant.expires_in * 1000;
        this._refreshAt = now + grant.refresh_in * 1000;
        this._save();
        this._schedule();
    }

    _schedule(delay) {
        if (this._timer !== null) this._timers.clearTimeout(this._timer);
        const wait = delay ?? Math.max(0, this._refreshAt - this._now());
        this._timer = this._timers.setTimeout(() => {
            this._timer = null;
            this._renew().catch(() => {
                // Offline or server trouble: try again while the key is alive.
                if (this._expired || !this._hasKey()) return;
                const left = this._keyExpiresAt - this._now();
                this._schedule(Math.max(1000, Math.min(15000, left / 4)));
            });
        }, wait);
    }

    _wake() {
        if (this._expired || !this._key) return;
        if (this._now() >= this._refreshAt) this._renew().catch(() => {});
    }

    _expire(error) {
        if (this._expired) return;
        this._expired = true;
        this._stop();
        if (this.onExpired) {
            try { this.onExpired(error); } catch (_) { /* a broken handler must not break the page */ }
        }
    }

    _stop() {
        if (this._timer !== null) this._timers.clearTimeout(this._timer);
        this._timer = null;
        for (const stream of [...this._streams]) stream.close();
        this._forget();
    }

    _forget() {
        this._key = "";
        this._keyExpiresAt = 0;
        this._refreshAt = 0;
        try { this._storage?.removeItem(this._storageKey); } catch (_) { /* storage disabled */ }
    }

    _save() {
        try {
            this._storage?.setItem(this._storageKey, JSON.stringify({
                key: this._key,
                keyExpiresAt: this._keyExpiresAt,
                refreshAt: this._refreshAt,
                launch: MaxSession._fingerprint(this._initData),
            }));
        } catch (_) { /* storage disabled or full: the session lives until the page unloads */ }
    }

    /** Continue a session saved by a previous page of the SAME launch. */
    _restore() {
        let saved = null;
        try { saved = JSON.parse(this._storage?.getItem(this._storageKey) ?? "null"); } catch (_) { saved = null; }
        if (!saved || typeof saved.key !== "string" || !saved.key) return false;
        // A different initData means the mini-app was opened again (possibly
        // by another account): that launch gets its own session. A page that
        // has no initData at all cannot open one, so it may only continue.
        if (this._initData && saved.launch !== MaxSession._fingerprint(this._initData)) {
            this._forget();
            return false;
        }
        if (!(Number(saved.keyExpiresAt) > this._now())) { this._forget(); return false; }
        this._key = saved.key;
        this._keyExpiresAt = Number(saved.keyExpiresAt);
        this._refreshAt = Number(saved.refreshAt) || 0;
        return true;
    }

    static _sessionStorage() {
        try {
            return (typeof window !== "undefined" && window.sessionStorage) || null;
        } catch (_) {
            return null;   // access is denied in some embedded contexts
        }
    }

    static _plainHeaders(headers) {
        if (!headers) return {};
        if (typeof headers.forEach === "function" && typeof headers.get === "function") {
            const plain = {};
            headers.forEach((value, name) => { plain[name] = value; });
            return plain;
        }
        return headers;
    }

    /** Not a security measure — only tells one launch's initData from another's. */
    static _fingerprint(text) {
        let hash = 0x811c9dc5;
        for (let i = 0; i < text.length; i++) {
            hash ^= text.charCodeAt(i);
            hash = Math.imul(hash, 0x01000193) >>> 0;
        }
        return text.length + ":" + hash.toString(16);
    }

    static _error(code, status, message) {
        const error = new Error(message || code || ("HTTP " + status));
        error.code = code || "";
        error.status = status;
        return error;
    }
}

// Export as ES module and global variable
if (typeof module !== "undefined" && module.exports) {
    module.exports = { MaxBridge, MaxSession };
} else if (typeof window !== "undefined") {
    window.MaxBridge = MaxBridge;
    window.MaxSession = MaxSession;
}
