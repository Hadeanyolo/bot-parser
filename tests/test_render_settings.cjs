const assert = require("node:assert/strict");
const fs = require("node:fs");
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const script = fs.readFileSync(process.argv[2], "utf8");

(async () => {
  for (const installed of [false, true]) {
    const elements = new Map();
    const document = { getElementById(id) {
      if (!elements.has(id)) elements.set(id, { textContent: "", addEventListener(name, fn) { this[name] = fn; } });
      return elements.get(id);
    } };
    let fail = false;
    let calls = 0;
    const window = { AstrBotPluginView: {
      async ready() {},
      async apiGet(endpoint) {
        assert.equal(endpoint, "rendering");
        calls++;
        if (fail) throw new Error("private host error");
        return { dependency: installed ? "installed" : "missing", version: installed ? "0.6.0" : null,
          render_path: "unavailable", cards_requested: installed };
      },
    } };
    await new AsyncFunction("window", "document", script)(window, document);
    assert.match(elements.get("dependency").textContent, installed ? /installed.*0\.6\.0/ : /missing/);
    assert.match(elements.get("render-path").textContent, /unavailable/);
    assert.match(elements.get("cards").textContent, installed ? /不生效/ : /已关闭/);
    fail = true;
    await elements.get("refresh").click();
    assert.match(elements.get("dependency").textContent, /未知/);
    assert.match(elements.get("query-status").textContent, /请从已登录的 AstrBot/);
    assert.doesNotMatch(elements.get("query-status").textContent, /private/);
    assert.equal(elements.get("refresh").disabled, false);
    assert.equal(calls, 2);
  }
  console.log("settings script: missing / installed-but-unavailable / host failure passed");
})().catch(error => { console.error(error); process.exitCode = 1; });
