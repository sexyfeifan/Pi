// Offline tests for the actual Pi settings, search drawer and setup wizard.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM, VirtualConsole } = require("jsdom");

const read = file => fs.readFileSync(path.join(__dirname, "../cinebridge/static", file), "utf8");
const tick = () => new Promise(resolve => setImmediate(resolve));
const response = data => ({ ok: true, text: async () => JSON.stringify(data) });
const sourceKey = "pi.search-source.v1";
const local = { id: "import", name: "本地导入" };
const builtin = { id: "builtin-gateway", name: "云端片源网关" };
const custom = { id: "library-B", name: "资料库 <B>" };
const selector = "[data-pi-source-select]";
const drawer = "#drawer-content " + selector;
const settings = "#pi-source-settings " + selector;
const item = (source, id = source) => ({
  id, source_id: source, name: "离线样片 2024 1080p", title: "离线样片",
  resolution: 1080, magnet: "magnet:?xt=urn:btih:" + "b".repeat(40),
});

async function fixture(t, opts = {}) {
  const errors = [];
  const console = new VirtualConsole();
  console.on("jsdomError", e => errors.push(e.message));
  const dom = new JSDOM(read("index.html"), {
    runScripts: "outside-only", pretendToBeVisual: true, virtualConsole: console,
    url: "http://fixture.invalid/" + (opts.setup ? "#setup" : ""),
  });
  const w = dom.window;
  const doc = w.document;
  const $ = sel => doc.querySelector(sel);
  const event = (node, type) => node.dispatchEvent(new w.Event(type, { bubbles: true, cancelable: true }));
  const choose = async (sel, id) => {
    $(sel).value = id;
    event($(sel), "change");
    await tick();
  };
  const search = async () => {
    $("#search-input").value = "离线样片 & 2024";
    event($("#search-form"), "submit");
    await tick();
  };
  t.after(() => { w.close(); assert.deepEqual(errors, []); });
  w.CSS = { escape: encodeURIComponent };
  w.requestAnimationFrame = () => 0;
  w.HTMLCanvasElement.prototype.getContext = () => new Proxy({
    createImageData: () => ({ data: [] }), measureText: () => ({ width: 0 }),
  }, { get: (obj, key) => obj[key] || (() => ({ addColorStop() {} })) });
  w.HTMLCanvasElement.prototype.toDataURL = () => "data:,";
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  if (opts.saved) w.localStorage.setItem(sourceKey, opts.saved);
  const api = {
    mode: "magnet", has_115: false, has_source: true, shortcut_available: true,
    tasks: [], connections: [], watchlist: [], search_sources: [builtin, local], ...opts.state,
  };
  const searches = [], renders = [];
  w.addEventListener("pi-settings-rendered", () => renders.push($("#pi-download-settings")));
  w.fetch = async (url, init) => {
    if (url === "/api/cue/state") return response(api);
    if (url === "/api/diagnostics") return response({});
    if (url.startsWith("/api/search?")) {
      const params = new URL(url, w.location.href).searchParams;
      const id = params.get("source_id") || "";
      searches.push({ id, q: params.get("q"), init });
      return opts.lookup ? opts.lookup(id) : response({ items: [item(id || api.search_sources[0].id)] });
    }
    if (init.method === "DELETE" && url === "/api/connections/" + custom.id) {
      api.connections = [];
      api.search_sources = [builtin, local];
      return response({ ok: true });
    }
    errors.push("unexpected request: " + url);
    throw new Error("unexpected request");
  };
  w.eval(read("app.js"));
  await tick();
  return { w, $, searches, renders, search, choose };
}

test("source selector and downloader mount lead settings, and defaults are local to this browser", async t => {
  const { w, $, searches, renders, choose } = await fixture(t);
  $("#open-settings").click();
  assert.equal(renders.length, 1);
  assert.equal(renders[0], $(".dialog-body").firstElementChild);
  assert.equal(renders[0].nextElementSibling.id, "pi-source-settings");
  assert.equal($("#pi-source-settings .setting-title").textContent, "搜索片源");
  assert.ok($("#pi-source-settings #add-source-form"));
  assert.ok($("#pi-source-settings #manual-import-form"));
  assert.equal($("#add-source-form").closest(".advanced-drawer"), null);
  assert.equal($("[download]").download, "Pi.shortcut");
  assert.deepEqual(Array.from($(settings).options, opt => opt.text), ["全部来源", builtin.name, local.name]);
  assert.equal(w.piSources.get(), "");
  await choose(settings, "import");
  assert.equal(w.piSources.get(), "import");
  assert.equal(w.localStorage.getItem(sourceKey), "import");
  assert.equal(searches.length, 0);
  $("#open-settings").click();
  assert.equal(renders.length, 2);
  assert.equal($(settings).value, "import");
});

test("source changes scope GETs and preserve the quality filter even for duplicate hashes", async t => {
  const { $, w, search, choose, searches } = await fixture(t, {
    state: { search_sources: [{ id: "a", name: "甲" }, custom, local] },
    lookup: id => response({ items: id ? [item(id)] : [item("a"), item(custom.id)] }),
  });
  await search();
  assert.equal($(drawer).value, "");
  assert.equal($(".pi-source-name").textContent, "甲");
  $('[data-res="1080"]').click();
  await choose(drawer, custom.id);
  assert.equal($(".pi-source-name").textContent, custom.name);
  assert.equal($(".pi-source-name b"), null);
  assert.equal($(".row-item").dataset.rowRid, custom.id);
  assert.ok($('[data-res="1080"]').classList.contains("active"));
  await choose(drawer, "import");
  assert.equal($(".pi-source-name").textContent, local.name);
  await choose(drawer, "");
  assert.deepEqual(searches.map(row => row.id), ["", custom.id, "import", ""]);
  assert.ok(searches.every(row => row.init.method === "GET" && row.q === "离线样片 & 2024"));
  assert.equal(w.piSources.name(custom.id), custom.name);
  assert.equal(w.piSources.options().length, 4);
});

test("switch in flight ignores late results, even if the new source is empty", async t => {
  let finish;
  const { $, search, choose, searches } = await fixture(t, {
    saved: builtin.id,
    lookup: id => id === builtin.id ? new Promise(resolve => { finish = resolve; }) : response({ items: [] }),
  });
  await search();
  assert.equal($(drawer).value, builtin.id);
  await choose(drawer, "import");
  assert.equal(searches[0].init.signal.aborted, true);
  finish(response({ items: [item(builtin.id)] }));
  await tick();
  assert.equal($(drawer).value, "import");
  assert.equal($("[data-row-rid]"), null);
  assert.deepEqual(searches.map(row => row.id), [builtin.id, "import"]);
});

test("disabled or removed sources cannot leak a previous query to the default gateway", async t => {
  const { $, w, search, searches } = await fixture(t, {
    state: {
      search_sources: [custom, local],
      connections: [{ ...custom, kind: "json", config: { url: "https://fixture.invalid/?key=fixture-only" } }],
    },
    saved: custom.id,
  });
  await search();
  $("#open-settings").click();
  assert.doesNotMatch($("#pi-source-settings").innerHTML, /fixture-only/);
  $('#pi-source-settings [data-action="del-conn"]').click();
  await tick();
  assert.equal(w.piSources.get(), "");
  assert.equal($(settings).value, "");
  assert.deepEqual(searches.map(row => row.id), [custom.id]);
  assert.equal($("[data-row-rid]"), null);
});

test("stale browser preferences fall back to available sources, with no disabled connections", async t => {
  const { w, $, search } = await fixture(t, {
    state: { search_sources: undefined, sources: [{ ...custom, enabled: 0 }] },
    saved: custom.id,
  });
  await search();
  assert.equal(w.piSources.get(), "");
  assert.deepEqual(Array.from($(drawer).options, o => o.value), ["", builtin.id, "import"]);
});

test("setup opens download settings and uses the new 115 folder only for fresh connections", async t => {
  const { $, renders } = await fixture(t, { setup: true });
  $('[data-action="setup-download-settings"]').click();
  assert.equal(renders.length, 1);
  assert.ok($(settings));
  $('[data-action="settings-mode"][data-mode="115"]').click();
  assert.equal($("#qr-root-input").value, "/派影音");
  const prior = await fixture(t, {
    state: { mode: "115", has_115: true, drive: { kind: "p115", name: "测试", config: { root: "/原有目录" } } },
  });
  prior.$("#open-settings").click();
  assert.equal(prior.$("#settings-root-input").value, "/原有目录");
});
