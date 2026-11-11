// Run with: node tests/test_max_session.js
//
// Page-side session logic (MaxSession in examples/webapp/max-bridge.js) against
// a small in-memory imitation of the server endpoints. No network, no real
// timers: time is a number the test moves forward.
const assert = require("node:assert/strict");
const { MaxBridge, MaxSession } = require("../examples/webapp/max-bridge.js");

function response(status, body) {
    return { ok: status >= 200 && status < 300, status, json: async () => body };
}

/** Imitation of WebAppMiddleware(sessions=...): one session, keys k1, k2, … */
function makeServer({ keyTtl = 900 } = {}) {
    const server = {
        calls: [],            // "METHOD path" of every request, in order
        current: null,        // the key the server accepts
        counter: 0,
        initDataUsed: false,
        down: false,          // true -> every request fails like a dead network
        refreshStatus: 200,   // set to 503 to imitate server trouble
        tickets: 0,
        grant() {
            server.counter += 1;
            server.current = "k" + server.counter;
            return { ok: true, key: server.current, expires_in: keyTtl, refresh_in: keyTtl / 2, session_expires_in: 43200 };
        },
        fetch: async (url, options = {}) => {
            const method = options.method || "GET";
            server.calls.push(method + " " + url);
            if (server.down) throw new TypeError("network down");
            const auth = (options.headers || {})["Authorization"] || "";
            if (url === "/api/session") {
                if (!auth.startsWith("MaxWebApp ") || server.initDataUsed) {
                    return response(401, { ok: false, code: "init_data_used", error: "used" });
                }
                server.initDataUsed = true;
                return response(200, server.grant());
            }
            const key = auth.startsWith("MaxSession ") ? auth.slice("MaxSession ".length) : "";
            if (key !== server.current) {
                return response(401, { ok: false, code: "session_invalid", error: "invalid" });
            }
            if (url === "/api/session/refresh") {
                if (server.refreshStatus !== 200) return response(server.refreshStatus, { ok: false });
                return response(200, server.grant());
            }
            if (url === "/api/session/ticket") {
                server.tickets += 1;
                return response(200, { ok: true, ticket: "t" + server.tickets, expires_in: 30 });
            }
            if (url === "/api/session/close") { server.current = null; return response(200, { ok: true }); }
            return response(200, { ok: true, url, key });
        },
    };
    return server;
}

/** Manual clock + timers: advance(ms) runs what became due. */
function makeClock() {
    const clock = { t: 1_000_000, pending: [], seq: 0 };
    clock.now = () => clock.t;
    clock.timers = {
        setTimeout: (fn, ms) => { const id = ++clock.seq; clock.pending.push({ id, at: clock.t + ms, fn }); return id; },
        clearTimeout: (id) => { clock.pending = clock.pending.filter((p) => p.id !== id); },
    };
    clock.advance = async (ms) => {
        const target = clock.t + ms;
        for (;;) {
            const due = clock.pending.filter((p) => p.at <= target).sort((a, b) => a.at - b.at)[0];
            if (!due) break;
            clock.pending = clock.pending.filter((p) => p !== due);
            clock.t = due.at;
            due.fn();
            await flush();
        }
        clock.t = target;
        await flush();
    };
    return clock;
}

const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };

function makeStorage() {
    const data = new Map();
    return {
        getItem: (k) => (data.has(k) ? data.get(k) : null),
        setItem: (k, v) => { data.set(k, String(v)); },
        removeItem: (k) => { data.delete(k); },
        data,
    };
}

class FakeEventSource {
    constructor(url) { this.url = url; this.listeners = {}; this.closed = false; FakeEventSource.instances.push(this); }
    addEventListener(name, fn) { this.listeners[name] = fn; }
    emit(name, data) { this.listeners[name]({ data: JSON.stringify(data) }); }
    close() { this.closed = true; }
}
FakeEventSource.instances = [];

function makeSession(server, clock, extra = {}) {
    return new MaxSession({
        initData: "auth_date=1&hash=abc",
        fetch: server.fetch, now: clock.now, timers: clock.timers,
        storage: makeStorage(), EventSource: FakeEventSource, ...extra,
    });
}

const tests = [];
const test = (name, fn) => tests.push([name, fn]);

test("initData is sent once; requests carry the session key", async () => {
    const server = makeServer(), clock = makeClock();
    const session = makeSession(server, clock);
    const first = await session.json("/me");
    const second = await session.json("/me");
    assert.equal(first.key, "k1");
    assert.equal(second.key, "k1");
    assert.deepEqual(server.calls, ["POST /api/session", "GET /api/me", "GET /api/me"]);
    assert.equal(session.active, true);
});

test("concurrent first requests open exactly one session", async () => {
    const server = makeServer(), clock = makeClock();
    const session = makeSession(server, clock);
    await Promise.all([session.json("/a"), session.json("/b"), session.json("/c")]);
    assert.equal(server.calls.filter((c) => c === "POST /api/session").length, 1);
});

test("the key is renewed in the background at refresh_in", async () => {
    const server = makeServer(), clock = makeClock();
    const session = makeSession(server, clock);
    await session.start();
    await clock.advance(449_000);
    assert.equal(server.current, "k1", "not renewed before refresh_in");
    await clock.advance(2_000);
    assert.equal(server.current, "k2", "renewed at refresh_in");
    assert.equal((await session.json("/me")).key, "k2");
    await clock.advance(450_000);
    assert.equal(server.current, "k3", "keeps renewing");
});

test("a 401 renews the key and repeats the request once", async () => {
    const server = makeServer(), clock = makeClock();
    const session = makeSession(server, clock);
    await session.start();
    // Imitate a renewal whose answer never reached the page: the server has
    // moved on to k2 but still honours k1 for renewal (grace).
    const real = server.fetch;
    let graceUsed = false;
    session._fetch = async (url, options = {}) => {
        if (url === "/api/session/refresh" && !graceUsed) {
            graceUsed = true;
            server.calls.push("POST " + url);
            return response(200, server.grant());
        }
        return real(url, options);
    };
    server.grant();                      // server now expects k2; the page still holds k1
    const data = await session.json("/me");
    assert.equal(data.key, server.current);
    assert.equal(server.calls.filter((c) => c === "GET /api/me").length, 2, "request repeated once");
});

test("when the session cannot be continued onExpired fires exactly once", async () => {
    const server = makeServer(), clock = makeClock();
    const expired = [];
    const session = makeSession(server, clock, { onExpired: (e) => expired.push(e.code) });
    await session.start();
    server.current = "revoked-elsewhere";       // the server closed the session
    await assert.rejects(session.json("/me"), (e) => e.status === 401);
    await assert.rejects(session.json("/me"), (e) => e.code === "session_expired");
    assert.deepEqual(expired, ["init_data_used"]);
    assert.equal(session.expired, true);
    assert.equal(session.active, false);
});

test("a page that slept past the key lifetime is told to reopen", async () => {
    const server = makeServer(), clock = makeClock();
    const expired = [];
    const session = makeSession(server, clock, { onExpired: (e) => expired.push(e.code) });
    await session.start();
    clock.pending = [];                 // the device slept: timers never fired
    clock.t += 901_000;                 // past expires_in
    await assert.rejects(session.json("/me"));
    assert.deepEqual(expired, ["init_data_used"]);
    assert.ok(!server.calls.includes("GET /api/me"), "no request with a dead key");
});

test("server trouble during renewal keeps the key and retries", async () => {
    const server = makeServer(), clock = makeClock();
    const expired = [];
    const session = makeSession(server, clock, { onExpired: (e) => expired.push(e.code) });
    await session.start();
    server.refreshStatus = 503;
    await clock.advance(451_000);
    assert.equal(server.current, "k1");
    assert.equal(session.active, true, "a 503 is not a verdict on the key");
    server.refreshStatus = 200;
    await clock.advance(20_000);
    assert.equal(server.current, "k2", "renewed on a later attempt");
    assert.deepEqual(expired, []);
});

test("a dead network during renewal keeps the key and retries", async () => {
    const server = makeServer(), clock = makeClock();
    const session = makeSession(server, clock);
    await session.start();
    server.down = true;
    await clock.advance(451_000);
    assert.equal(session.active, true);
    server.down = false;
    await clock.advance(20_000);
    assert.equal(server.current, "k2");
});

test("the next page of the same launch continues the stored session", async () => {
    const server = makeServer(), clock = makeClock(), storage = makeStorage();
    const first = makeSession(server, clock, { storage });
    await first.start();
    const second = makeSession(server, clock, { storage });
    assert.equal((await second.json("/me")).key, "k1");
    assert.equal(server.calls.filter((c) => c === "POST /api/session").length, 1, "initData not sent again");
});

test("a stored session of another launch is not reused", async () => {
    const server = makeServer(), clock = makeClock(), storage = makeStorage();
    const first = makeSession(server, clock, { storage });
    await first.start();
    server.initDataUsed = false;        // the new launch has its own, unused initData
    const other = makeSession(server, clock, { storage, initData: "auth_date=2&hash=other" });
    await other.start();
    assert.equal(server.calls.filter((c) => c === "POST /api/session").length, 2);
});

test("a later page without initData continues the stored session", async () => {
    const server = makeServer(), clock = makeClock(), storage = makeStorage();
    const first = makeSession(server, clock, { storage });
    await first.start();
    const later = makeSession(server, clock, { storage, initData: "" });
    assert.equal((await later.json("/me")).key, "k1");
});

test("without initData and without a stored session there is nothing to continue", async () => {
    const server = makeServer(), clock = makeClock();
    const expired = [];
    const session = makeSession(server, clock, { initData: "", onExpired: (e) => expired.push(e.code) });
    await assert.rejects(session.json("/me"), (e) => e.code === "no_init_data");
    assert.deepEqual(expired, ["no_init_data"]);
    assert.deepEqual(server.calls, [], "nothing was sent to the server");
});

test("the stored value never contains initData", async () => {
    const server = makeServer(), clock = makeClock(), storage = makeStorage();
    const session = makeSession(server, clock, { storage, initData: "auth_date=1&hash=SECRETSIGNATURE" });
    await session.start();
    const stored = [...storage.data.values()].join("");
    assert.ok(stored.includes("k1"));
    assert.ok(!stored.includes("SECRETSIGNATURE"));
});

test("event stream: a ticket in the URL, never the key or initData", async () => {
    FakeEventSource.instances = [];
    const server = makeServer(), clock = makeClock();
    const session = makeSession(server, clock);
    const got = [];
    const stream = session.events("/events", { events: { notify: (data) => got.push(data) } });
    await flush();
    const source = FakeEventSource.instances[0];
    assert.equal(source.url, "/api/events?ticket=t1");
    assert.ok(!source.url.includes("k1") && !source.url.includes("hash"));
    source.emit("notify", { text: "hi" });
    assert.deepEqual(got, [{ text: "hi" }]);
    stream.close();
    assert.equal(source.closed, true);
});

test("event stream reconnects itself with a NEW ticket", async () => {
    FakeEventSource.instances = [];
    const server = makeServer(), clock = makeClock();
    const session = makeSession(server, clock);
    let down = 0;
    session.events("/events", { onDown: () => { down += 1; } });
    await flush();
    const first = FakeEventSource.instances[0];
    first.onerror();                                  // connection dropped
    assert.equal(first.closed, true, "EventSource is not left to reconnect with the spent ticket");
    await clock.advance(2_500);
    assert.equal(FakeEventSource.instances.length, 2);
    assert.equal(FakeEventSource.instances[1].url, "/api/events?ticket=t2");
    assert.equal(down, 1);
});

test("event stream: auth_expired from the server renews and reconnects", async () => {
    FakeEventSource.instances = [];
    const server = makeServer(), clock = makeClock();
    const session = makeSession(server, clock);
    session.events("/events", {});
    await flush();
    FakeEventSource.instances[0].emit("auth_expired", { code: "expired" });
    await clock.advance(10);
    assert.equal(FakeEventSource.instances.length, 2);
    assert.equal(FakeEventSource.instances[1].url, "/api/events?ticket=t2");
});

test("event stream stops for good when the session has ended", async () => {
    FakeEventSource.instances = [];
    const server = makeServer(), clock = makeClock();
    const expired = [];
    const session = makeSession(server, clock, { onExpired: (e) => expired.push(e.code) });
    session.events("/events", {});
    await flush();
    server.current = "revoked-elsewhere";
    FakeEventSource.instances[0].emit("auth_expired", { code: "expired" });
    await clock.advance(120_000);
    assert.equal(FakeEventSource.instances.length, 1, "no reconnect attempts after the end");
    assert.deepEqual(expired, ["init_data_used"]);
});

test("close() tells the server and forgets the key", async () => {
    const server = makeServer(), clock = makeClock(), storage = makeStorage();
    const session = makeSession(server, clock, { storage });
    await session.start();
    await session.close();
    assert.equal(server.current, null);
    assert.equal(session.active, false);
    assert.equal(storage.data.size, 0);
    assert.equal(clock.pending.length, 0, "no renewal timer left behind");
});

test("MaxBridge.createSession passes the launch initData", () => {
    try {
        global.window = { WebApp: { initData: "native-signed-data" }, location: { hash: "" } };
        const session = new MaxBridge().createSession({ storage: null });
        assert.equal(session._initData, "native-signed-data");
    } finally {
        delete global.window;
    }
});

(async () => {
    for (const [name, fn] of tests) {
        try {
            await fn();
        } catch (error) {
            console.error("FAILED: " + name);
            console.error(error);
            process.exit(1);
        }
    }
    console.log(`MaxSession: all ${tests.length} checks passed`);
})();
