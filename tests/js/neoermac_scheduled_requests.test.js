const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

function fixture(fetch) {
    const clock = {now: () => 1000};
    const window = {fetch};
    const source = fs.readFileSync("app/static/js/neoermac_scheduled_requests.js", "utf8");
    const dataset = {operation: "17", physicalEnd: "2000", heartbeat: "/google", renew: "/csrf-token"};
    vm.runInNewContext(source, {Date: clock, URL, Response, Request, window,
        location: new URL("https://fixture.test/"), document: {currentScript: {dataset}}});
    return {window, clock};
}
const state = "/neoermac/door-view/state?snapshot_operation=17";
const pulse = "/google?snapshot_operation=17";
const token = "/csrf-token?snapshot_operation=17";

for (const first of [state, pulse, token]) {
    test("immediate closure admits just the first scheduled request: " + first, async () => {
        const sent = [];
        let finish;
        const {window} = fixture(url => {
            sent.push(url);
            return new Promise(resolve => { finish = resolve; });
        });
        const requests = [first, ...[state, pulse, token].filter(url => url !== first)];
        const responses = requests.map(url => window.fetch(url, {method: url === pulse ? "POST" : "GET"}));
        await Promise.resolve();
        assert.deepEqual(sent, [first]);
        finish(new Response("{}", {headers: {"X-Neo-Ermac-Physical-End": "0"}}));
        const results = await Promise.all(responses);
        assert.deepEqual(sent, [first]);
        for (const res of results) assert.equal(res.headers.get("X-Neo-Ermac-Physical-End"), "0");
        assert.equal(window.NeoErmacScheduled.closed(), true);
    });
}
test("shortened known boundary stops at equality and leaves manual requests available", async () => {
    const sent = [];
    const {window, clock} = fixture(async url => {
        sent.push(String(url));
        return new Response("{}", {headers: {"X-Neo-Ermac-Physical-End": "1250"}});
    });
    await window.fetch(state);
    clock.now = () => 1250;
    await window.fetch(pulse, {method: "POST"});
    await window.fetch(state);
    await window.fetch(window.NeoErmacScheduled.renewalUrl("/csrf-token"));
    await window.fetch("/csrf-token");
    await window.fetch("/neoermac/door-view", {method: "POST"});
    assert.deepEqual(sent, [state, "/csrf-token", "/neoermac/door-view"]);
});
