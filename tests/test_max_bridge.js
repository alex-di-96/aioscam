// Run with: node tests/test_max_bridge.js
const assert = require("node:assert/strict");
const { MaxBridge } = require("../examples/webapp/max-bridge.js");

assert.equal(new MaxBridge().initData, "");
const inner = new URLSearchParams({
    user: JSON.stringify({ id: 1, first_name: "C++ %22" }),
    auth_date: "1788700000",
    hash: "signed-on-backend",
}).toString();
const outer = new URLSearchParams({ WebAppData: inner }).toString();

try {
    global.window = { location: { hash: `#${outer}` } };
    assert.equal(new MaxBridge().initData, inner);
    window.WebApp = { initData: "native-signed-data" };
    assert.equal(new MaxBridge().initData, "native-signed-data");
    window.WebApp.initData = "";
    assert.equal(new MaxBridge().initData, inner);
    window.location.hash = `#${outer}&${outer}`;
    assert.equal(new MaxBridge().initData, "");
    window.location.hash = "#unrelated=1";
    assert.equal(new MaxBridge().initData, "");
} finally {
    delete global.window;
}
console.log("MAX Bridge initData: all checks passed");
