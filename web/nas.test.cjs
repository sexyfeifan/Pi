// Offline DOM integration check with jsdom@26.1.0. The entire fetch surface is stubbed.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM, VirtualConsole } = require("jsdom");
const read = name => fs.readFileSync(path.join(__dirname, "../cinebridge/static", name), "utf8");
const tick = () => new Promise(resolve => setImmediate(resolve));
const fake = c => "magnet:?xt=urn:btih:" + c.repeat(40);
const response = (obj, status = 200) => ({ ok: status === 200, status, json: async () => obj, text: async () => JSON.stringify(obj) });

async function searchFixture(t, width, opts = {}) {
  const errors = [];
  const console = new VirtualConsole();
  console.on("jsdomError", err => errors.push(err.message));
  const dom = new JSDOM(read("index.html"), {
    url: "http://fixture.invalid/", pretendToBeVisual: true, runScripts: "outside-only", virtualConsole: console,
  });
  const w = dom.window;
  t.after(() => { w.close(); assert.deepEqual(errors, []); });
  if (opts.stored !== undefined) w.localStorage.setItem("pi.sources.v1", opts.stored);
  if (opts.engine !== undefined) w.localStorage.setItem("pi.downloader.v1", opts.engine);
  const doc = w.document;
  const $ = sel => doc.querySelector(sel);
  const all = sel => [...doc.querySelectorAll(sel)];
  const trigger = (el, name) => el.dispatchEvent(new w.Event(name, { bubbles: true, cancelable: true }));
  const change = (el, value) => { el.value = value; trigger(el, "change"); };
  const styles = doc.createElement("style");
  styles.textContent = read("style.css") + read("nas.css");
  doc.head.appendChild(styles);
  w.innerWidth = width;
  w.CSS = { escape: encodeURIComponent };
  w.requestAnimationFrame = () => 0;
  w.HTMLCanvasElement.prototype.getContext = () => new Proxy({
    createImageData: () => ({ data: [] }), measureText: () => ({ width: 0 })
  }, { get: (obj, key) => obj[key] || (() => ({ addColorStop() {} })) });
  w.HTMLCanvasElement.prototype.toDataURL = () => "data:,";
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; };
  doc.execCommand = () => true;
  const tasks = [];
  const requests = [];
  const ready = opts.ready || { thunder: true, motrix: true };
  let respond;
  const titles = ["演示 1948 2160p", "剧名 S01E02 1080p", "影集 第二季", "剧场版", "片名", "电影"];
  const items = opts.items || titles.map((title, index) => ({ id: "r" + index, title, name: title, magnet: fake("abcdef"[index]), resolution: index ? 1080 : 2160 }));
  w.fetch = async (url, init) => {
    if (url === "/api/cue/state") return response({
      mode: "magnet", has_115: false, has_source: true, douban: { enabled: true, user_id: "1" },
      tasks: [], connections: [], watchlist: [{ id: "w", title: "想看", status: "ready_magnet", best_magnet: fake("1") }]
    });
    if (url.startsWith("/api/search?")) return response({ items });
    if (url === "/api/diagnostics") return response({});
    if (url === "/api/nas/tasks") return response({ tasks: structuredClone(tasks), ready, engines: opts.engines });
    if (url === "/api/nas/download") {
      requests.push({ url, init });
      return new Promise(resolve => { respond = resolve; });
    }
    errors.push("Unexpected route");
    throw new Error();
  };
  w.eval(read("app.js") + read("nas.js"));
  await tick();
  assert.equal(all(".nas-top").length, 1);
  async function search(title) {
    $("#search-input").value = title;
    trigger($("#search-form"), "submit");
    await tick();
  }
  if (!opts.noSearch) await search("无网络的本地演示");
  const action = (num, sel = ".nas-send") => $('[data-row-rid="r' + num + '"] ' + sel);
  const visible = () => all(".row-item[data-row-rid]").filter(row => !row.hidden).map(row => row.dataset.rowRid).sort();
  const check = value => $('.pi-pref input[value="' + value + '"]');
  return { w, $, all, search, action, visible, check, change, titles, items, tasks, requests, respond: data => respond(data) };
}

for (const width of [390, 1280]) test("Pi UI at " + width, async t => {
  const { $, all, action, change, titles, items, tasks, requests, respond } = await searchFixture(t, width);
  assert.equal(all(".nas-send").length, items.length);
  assert.equal(all(".nas-tools").length, 1);
  assert.equal(action(1, ".nas-tv").hidden, false);
  assert.equal(action(2, ".nas-tv").hidden, false);
  assert.equal(action(0, ".nas-tv").hidden, true);
  action(0).click();
  action(0).click();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].init.method, "POST");
  assert.equal(requests[0].init.headers["X-Cue-Request"], "1");
  assert.deepEqual(JSON.parse(requests[0].init.body), { rid: "r0", title: titles[0], downloader: "auto", kind: "movie" });
  $('[data-res="2160"]').click();
  await tick();
  assert.equal(all(".nas-send").length, 1);
  assert.ok(action(0).disabled);
  tasks.push({ id: "a", status: "downloading", progress: 39.4, downloader: "thunder", title: "<img src=x onerror=alert(1)>", message: fake("a") });
  respond(response({ task: tasks[0], duplicate: false }));
  await tick();
  action(0).click();
  await tick();
  assert.equal(requests.length, 1);
  assert.ok($("#nas-panel").open);
  assert.equal($("#nas-panel progress").value, 39.4);
  assert.match($(".nas-progress").textContent, /39\.40%/);
  assert.equal($(".nas-seeds").textContent, "做种 未提供");
  assert.equal($("#nas-panel img"), null);
  assert.ok(!$("#nas-panel").textContent.includes("magnet:"));
  tasks[0].status = "published";
  $("#nas-panel .text-link").click();
  await tick();
  assert.equal($(".nas-done-count").textContent, "1");
  assert.equal($(".nas-task"), null);
  $(".nas-show-completed").click();
  assert.match($("#nas-panel").textContent, /已放入待入库目录/);
  assert.doesNotMatch($("#nas-panel").textContent, /已入库/);
  $("#nas-panel .icon-close").click();
  $('[data-res="all"]').click();
  await tick();
  change($(".nas-choice select"), "motrix");
  action(1).click();
  assert.equal(JSON.parse(requests[1].init.body).downloader, "motrix");
  assert.equal(JSON.parse(requests[1].init.body).kind, "tv");
  respond(response({ detail: "failed " + fake("d") }, 500));
  await tick();
  assert.doesNotMatch($(".nas-notice").textContent, /magnet:/);
  action(1).click();
  assert.equal(requests.length, 2);
  $("#nas-panel .icon-close").click();
  change($(".nas-choice select"), "thunder");
  change(all(".nas-choice select")[1], "tv");
  action(3).click();
  assert.equal(JSON.parse(requests[2].init.body).downloader, "thunder");
  assert.equal(JSON.parse(requests[2].init.body).kind, "tv");
  respond(response({ detail: "不可投递" }, 422));
  await tick();
  assert.equal(action(3).textContent, "下载到 NAS");
  assert.match($(".nas-notice").textContent, /不可投递/);
  action(0, '[data-action="copy-magnet"]').click();
  await tick();
  assert.match($("#toast-text").textContent, /已复制磁力/);
  assert.equal(requests.length, 3);
  $("#open-sheet-btn").click();
  await tick();
  assert.equal(all(".nas-send").length, 1);
  $(".nas-send").click();
  assert.deepEqual(JSON.parse(requests[3].init.body), { magnet: fake("1"), title: "想看", downloader: "thunder", kind: "movie" });
  respond(response({ task: tasks[0], duplicate: true }));
  await tick();
  assert.match($(".nas-notice").textContent, /任务已存在/);
});

function source(id, resolution, language) {
  const title = ["示例影片 2024", resolution && resolution + "p", language, "版本" + id].filter(Boolean).join(" ");
  const magnet = "magnet:?xt=urn:btih:" + (id + 1).toString(16).padStart(40, "0");
  return { id: "r" + id, title, name: title, resolution, magnet };
}
const variants = () => [
  source(0, 2160, "简中 国语"), source(1, 1080, "繁中"), source(2, 2160, "日语"),
  source(3, 720, "粤语"), source(4, null, "英语"), source(5, 1080, "ENG")
];

function renderDownloadSettings(w) {
  let host = w.document.getElementById("pi-download-settings");
  if (!host) {
    host = w.document.createElement("div");
    host.id = "pi-download-settings";
    w.document.getElementById("dialog-content").append(host);
  }
  w.dispatchEvent(new w.Event("pi-settings-rendered"));
}

test("Main Settings renders the download section first with a shortcut to the search source", async t => {
  const { w, $, change, requests } = await searchFixture(t, 320, {noSearch:true});
  $("#open-settings").click();
  await tick();
  assert.ok($("#dialog").open);
  const select = $("#pi-source-settings [data-pi-source-select]");
  assert.ok(select);
  assert.equal($("#dialog .dialog-body").firstElementChild.id, "pi-download-settings");
  assert.ok($(".pi-default-engine"));
  $(".pi-source-jump").click();
  assert.equal(w.document.activeElement, select);
  change(select, "import");
  change($(".pi-default-engine"), "motrix");
  assert.equal(w.piSources.get(), "import");
  assert.equal(w.localStorage.getItem("pi.downloader.v1"), "motrix");
  assert.equal(requests.length, 0);
});

test("Persistent download settings are available before searching and synchronize with the results", async t => {
  const { w, $, all, visible, check, search, change, requests, action, respond } =
    await searchFixture(t, 390, { items: variants(), noSearch: true, engine: "motrix" });
  renderDownloadSettings(w);
  renderDownloadSettings(w);
  const local = value => $('#pi-download-settings input[value="' + value + '"]');
  assert.equal(all(".pi-download-defaults").length, 1);
  assert.match($(".pi-download-defaults").textContent, /下载源与下载器/);
  assert.match($(".pi-default-help").textContent, /不影响已有任务.*每次/);
  assert.equal($("#pi-download-settings .pi-auto"), null);
  assert.deepEqual(all(".pi-default-engine option").map(o => o.value), ["auto","thunder","motrix"]);
  assert.equal($(".pi-default-engine").value, "motrix");
  change($(".pi-default-engine"), "thunder");
  local("zh-Hant").click();
  local("2160").click();
  local("1080").click();
  assert.equal(local("1080").checked, true);
  assert.match($(".pi-default-note").textContent, /至少/);
  assert.equal(w.localStorage.getItem("pi.downloader.v1"), "thunder");
  await search("示例影片");
  assert.deepEqual(visible(), ["r1"]);
  assert.equal($(".nas-engine select").value, "thunder");
  assert.ok(check("zh-Hant").checked);
  check("zh-Hant").click();
  assert.equal(local("zh-Hant").checked, false);
  change($(".nas-engine select"), "auto");
  assert.equal($(".pi-default-engine").value, "auto");
  local("2160").click();
  local("ja").click();
  change($(".pi-default-engine"), "motrix");
  assert.equal($(".nas-engine select").value, "motrix");
  assert.match($(".nas-engine span").textContent, /Motrix/);
  assert.match(action(2).title, /Motrix/);
  assert.deepEqual(visible(), ["r2"]);
  assert.equal(requests.length, 0);
  renderDownloadSettings(w);
  assert.equal($(".pi-default-engine").value, "motrix");
  assert.equal(local("ja").checked, true);
  action(2).click();
  assert.equal(requests.length, 1);
  const data = JSON.parse(requests[0].init.body);
  assert.equal(data.downloader, "motrix");
  assert.equal(data.auto_source, undefined);
  respond(response({task:{id:"saved", downloader:"motrix", status:"queued"}}));
  await tick();
  $("#pi-download-settings .pi-pref-body button").click();
  assert.equal(check("ja").checked, false);
  assert.equal(requests.length, 1);
});

test("Single-engine and offline modes keep settings usable without advertising absent engines", async t => {
  for (const engines of [[], ["thunder"], ["motrix"]]) {
    const { w, $, all, visible, requests } = await searchFixture(t, 320, { engines, engine:"invalid" });
    renderDownloadSettings(w);
    assert.deepEqual(all(".pi-default-engine option").map(o => o.value), engines);
    if (!engines.length) assert.match($(".pi-download-defaults").textContent, /未配置 NAS 下载器/);
    Object.defineProperty(w, "localStorage", { get() { throw new Error("storage blocked"); } });
    $('#pi-download-settings input[value="1080"]').click();
    assert.deepEqual(visible(), ["r0"]);
    assert.match($(".pi-default-note").textContent, /仅当前页面/);
    assert.equal(requests.length, 0);
  }
});

test("Quality and language filters, hidden state, show-all and reset are local only", async t => {
  const { w, $, all, action, search, check, visible, requests } =
    await searchFixture(t, 390, { items: variants(), stored: "malformed" });
  assert.deepEqual(visible(), ["r0", "r1", "r2", "r5"]);
  assert.match($(".pi-match").textContent, /4 \/ 6/);
  assert.equal(check("2160").checked, true);
  assert.equal(check("1080").checked, true);
  assert.equal(check("720").checked, false);
  assert.equal(action(3).closest(".row-item").getAttribute("aria-hidden"), "true");
  assert.equal(all(".pi-pref").length, 1);
  $(".pi-pref summary").click();
  check("zh").click();
  assert.deepEqual(visible(), ["r0", "r1"]);
  check("zh").click();
  check("zh-audio").click();
  assert.deepEqual(visible(), ["r0"]);
  check("ja").click();
  assert.deepEqual(visible(), ["r0", "r2"]);
  check("2160").click();
  assert.deepEqual(visible(), []);
  assert.match($(".pi-match").textContent, /未找到符合偏好/);
  check("1080").click();
  assert.ok(check("1080").checked);
  assert.match($(".nas-notice").textContent, /至少选择一种清晰度/);
  $(".pi-all").click();
  assert.equal(visible().length, 6);
  assert.equal(action(3).closest(".row-item").hasAttribute("aria-hidden"), false);
  $(".pi-all").click();
  assert.deepEqual(visible(), []);
  check("en").click();
  assert.deepEqual(visible(), ["r5"]);
  check("720").click();
  check("zh-yue").click();
  assert.deepEqual(visible(), ["r3", "r5"]);
  const prefs = () => JSON.parse(w.localStorage.getItem("pi.sources.v1"));
  assert.deepEqual(prefs(), {qualities:[1080,720], languages:["zh-audio","ja","en","zh-yue"]});
  $(".pi-auto input").click();
  $(".pi-all").click();
  await search("另一部演示片");
  assert.deepEqual(visible(), ["r3", "r5"]);
  assert.equal($(".pi-auto input").checked, false);
  assert.equal($(".pi-auto-note").hidden, true);
  $(".pi-pref-body button").click();
  assert.deepEqual(prefs(), {qualities:[2160,1080], languages:[]});
  assert.deepEqual(visible(), ["r0", "r1", "r2", "r5"]);
  assert.equal(requests.length, 0);
});

test("An opt-in fallback plan uses only allowed resource IDs, in quality order, with a hard cap", async t => {
  const items = [...variants(), ...Array.from({length:24}, (_,i) => source(i+6, i%3 ? 1080 : 2160, "简中"))];
  const stored = JSON.stringify({qualities:[7200,1080,2160], languages:["zh-Hans","unknown"], auto:true});
  const { $, all, action, requests, respond, visible, change } = await searchFixture(t, 1280, {items, stored});
  assert.equal(visible().length, 25);
  assert.equal($(".pi-auto input").checked, false);
  assert.equal($(".pi-auto-note").hidden, true);
  $(".pi-auto input").click();
  assert.match($(".pi-pref summary").textContent, /自动换源已开启/);
  assert.equal($(".pi-auto-note").hidden, false);
  assert.match($(".pi-auto-note").textContent, /暂停原任务.*3 个备用源/);
  assert.equal(requests.length, 0);
  change($(".nas-choice select"), "motrix");
  $(".pi-all").click();
  action(2).click();
  assert.equal(requests.length, 0);
  assert.match($(".nas-notice").textContent, /不符合自动换源偏好/);
  action(0).click();
  action(0).click();
  assert.equal(requests.length, 1);
  const request = requests[0];
  assert.equal(request.init.headers["X-Cue-Request"], "1");
  assert.equal(request.url, "/api/nas/download");
  const body = JSON.parse(request.init.body);
  const expected = all(".row-item[data-row-rid]").map(el => el.dataset.rowRid)
    .filter(rid => Number(rid.slice(1)) >= 6)
    .sort((a,b) => items[Number(b.slice(1))].resolution - items[Number(a.slice(1))].resolution)
    .slice(0,20);
  assert.deepEqual(body, {
    title: items[0].title, kind:"movie", downloader:"motrix", rid:"r0",
    auto_source:{qualities:[2160,1080], languages:["zh-Hans"], candidates:expected}
  });
  assert.equal(body.auto_source.candidates.length, 20);
  assert.doesNotMatch(request.init.body, /magnet:|btih/);
  respond(response({task:{id:"job1", status:"queued", downloader:"motrix"}}));
  await tick();
});

for (const engine of ["motrix","thunder"]) test("Only the configured " + engine + " engine is selectable and submitted", async t => {
  const { $, all, tasks, requests, action, respond } = await searchFixture(t, 390,
    { engines:[engine], ready:{[engine]:true} });
  assert.equal($(".nas-top").hidden, false);
  assert.deepEqual(all('[aria-label="NAS 下载器"] option').map(o => o.value), [engine]);
  assert.equal($(".nas-choice select").value, engine);
  assert.ok($(".pi-auto"));
  action(0).click();
  assert.equal(requests.length, 1);
  const sent = JSON.parse(requests[0].init.body);
  assert.equal(sent.downloader, engine);
  assert.equal(sent.auto_source, undefined);
  tasks.push({ id:"job1", title:sent.title, downloader:engine, status:"queued", can_replace:true });
  respond(response({task:tasks[0]}));
  await tick();
  $(".nas-top").click();
  await tick();
  assert.equal(all(".nas-service .badge").length, 1);
  assert.equal($(".nas-switch"), null);
  $(".nas-replace").click();
  await tick();
  assert.deepEqual(all(".nas-target option").map(o => o.value), [engine]);
  assert.equal($(".nas-target select").value, engine);
  assert.equal(requests.length, 1);
});

test("Replacing a task from a retired engine selects the remaining configured engine", async t => {
  const { $, tasks, requests } = await searchFixture(t, 390, { engines:["motrix"], ready:{motrix:true} });
  tasks.push({ id:"old", title:"示例影片", downloader:"thunder", status:"paused", can_replace:true });
  $(".nas-top").click();
  await tick();
  $(".nas-replace").click();
  await tick();
  assert.equal($(".nas-target select").value, "motrix");
  assert.match($(".nas-confirm").textContent, /Motrix/);
  assert.equal(requests.length, 0);
});

test("No supported download engines leaves preferences, copy and local open usable", async t => {
  const { $, action, visible, check, requests } = await searchFixture(t, 390, { engines:[], ready:{} });
  assert.equal($(".nas-top").hidden, true);
  assert.equal($(".nas-tools, .nas-send, .nas-tv, .pi-auto, .pi-auto-note"), null);
  assert.ok(action(0, '[data-action="open-magnet"]'));
  check("1080").click();
  assert.deepEqual(visible(), ["r0"]);
  action(0, '[data-action="copy-magnet"]').click();
  await tick();
  assert.match($("#toast-text").textContent, /已复制磁力/);
  $("#open-sheet-btn").click();
  await tick();
  assert.ok($('[data-action="copy-raw-magnet"]'));
  assert.equal($(".nas-tools, .nas-send, .pi-pref"), null);
  assert.equal(requests.length, 0);
});

async function taskFixture(t, secure = true, lookup) {
  const errors = [], requests = [], notifications = [];
  const console = new VirtualConsole();
  console.on("jsdomError", err => errors.push(err.message));
  const dom = new JSDOM(read("index.html"), {
    url: (secure ? "https" : "http") + "://fixture.invalid/", pretendToBeVisual: true, runScripts: "outside-only", virtualConsole: console
  });
  const w = dom.window;
  t.after(() => { w.close(); assert.deepEqual(errors, []); });
  Object.defineProperty(w, "isSecureContext", { value: secure });
  w.Notification = class {
    static permission = "default";
    static async requestPermission() { this.permission = "granted"; return this.permission; }
    constructor(title, options) { notifications.push([title, options.body]); }
  };
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; this.dispatchEvent(new w.Event("close")); };
  const $ = sel => w.document.querySelector(sel);
  const all = sel => [...w.document.querySelectorAll(sel)];
  const trigger = (el, name) => el.dispatchEvent(new w.Event(name, { bubbles: true, cancelable: true }));
  const task = {
    id: "a", title: "片名", downloader: "thunder", kind: "movie", status: "downloading", progress: 6.749,
    speed: 1048576, downloaded: 2 * 1024 ** 3, total: 30 * 1024 ** 3, seeds: 0, peers: 3,
    sampled_at: Date.now() / 1000, stalled: false, zero_since: null,
    can_switch: true, can_replace: true, source_rid: "source-a"
  };
  const tasks = [task];
  let respond;
  const results = [
    { id: "source-a", name: "原资源" }, { id: "source-b", name: "<img src=x onerror=alert(1)>", title: "资源二", year: 2024, size: 1048576, magnet: fake("b") },
    { id: "source-b", name: "重复资源" }, { id: "source-c", title: "资源三", resolution: 2160 },
    { id: "source-d", title: fake("c") }
  ];
  w.fetch = async (url, init) => {
    if (url === "/api/nas/tasks") return response({ tasks: structuredClone(tasks), ready: { thunder: true, motrix: true } });
    requests.push({ url, init });
    if (url.startsWith("/api/search?")) return lookup ? lookup(url, init) : response({ items: results });
    if (["/api/nas/switch", "/api/nas/replace", "/api/nas/delete-preview", "/api/nas/delete", "/api/nas/download"].includes(url)) {
      return new Promise(resolve => { respond = resolve; });
    }
    errors.push("Unexpected route");
    throw new Error();
  };
  w.eval(read("nas.js"));
  await tick();
  const refresh = async () => { $("#nas-panel .dialog-head .text-link").click(); await tick(); };
  const open = async () => { $(".nas-top").click(); await tick(); };
  const finish = async (payload, code = 200) => { respond(response(payload, code)); await tick(); };
  return { $, all, open, task, tasks, trigger, requests, notifications, refresh, finish, w };
}

test("Auto fallback warns once when candidates run out after an existing stall", async t => {
  const { $, open, task, notifications, refresh } = await taskFixture(t);
  await open();
  $(".nas-notify").click();
  await tick();
  Object.assign(task, { auto_source:true, auto_status:"watching", auto_remaining:2,
    stalled:true, speed:0, zero_since:Date.now() / 1000 - 650 });
  await refresh();
  assert.equal(notifications.length, 1);
  assert.match($(".pi-auto-state").textContent, /剩余 2 个候选/);
  Object.assign(task, { auto_status:"exhausted", auto_remaining:0, auto_message:"候选已耗尽" });
  await refresh();
  await refresh();
  assert.equal($(".pi-auto-state").textContent, "候选已耗尽");
  assert.equal(notifications.length, 2);
  assert.match(notifications[1][1], /候选已用尽/);
  assert.equal($(".nas-alert-summary").hidden, false);
  task.stalled = false;
  await refresh();
  assert.equal(notifications.length, 2);
  assert.equal($(".nas-alert-count").hidden, false);
  task.status = "published";
  await refresh();
  assert.equal($(".nas-alert-count").hidden, true);
  assert.equal($(".nas-alert-summary").hidden, true);
});

test("Completion filter only hides passed work, preserves exceptions and remembers the browser choice", async t => {
  const { $, all, open, task, tasks, refresh, w, requests } = await taskFixture(t);
  const movie = (id, status, extra = {}) => ({id, title:id, status, kind:"movie", downloader:"motrix", ...extra});
  tasks.push(
    movie("unverified", "published"),
    movie("verified", "published", { library_status:"imported", library_message:"识别成功", library_checked_at:1700000000 }),
    movie("episode", "complete", {kind:"tv", message:"剧集仅下载，未交给电影库"}),
    movie("file-check", "complete", {message:"等待核对磁盘文件"}),
    movie("failed-transfer", "complete", {message:"未交接：文件识别异常"}),
    movie("waiting", "published", {library_status:"pending"}),
    movie("bad", "published", {library_status:"failed",library_message:"入库失败，请检查命名"}),
    movie("partial", "published", {library_status:"partial"}),
    movie("unknown", "published", {library_status:"unknown"}),
    movie("old-task", "replaced"), movie("uncertain", "delete_check"), movie("broken", "error")
  );
  await open();
  const names = () => all(".nas-task .row-title").map(e => e.textContent).sort();
  const expected = [task.title,"file-check","failed-transfer","waiting","bad","partial","unknown","old-task","uncertain","broken"].sort();
  assert.equal($(".nas-show-completed").checked, false);
  assert.equal($(".nas-done-count").textContent, "3");
  assert.deepEqual(names(), expected);
  assert.equal($(".nas-list > .nas-task").classList.contains("nas-review"), true);
  for (const label of ["等待入库确认","入库失败","部分入库","入库待核对","删除待核对","等待核对磁盘文件"]) {
    assert.ok($(".nas-list").textContent.includes(label));
  }
  assert.doesNotMatch($(".nas-list").textContent, /已入库/);
  $(".nas-show-completed").click();
  assert.equal(all(".nas-task").length, tasks.length);
  assert.equal(all(".nas-done").length, 3);
  assert.match($(".nas-list").textContent, /已入库/);
  assert.match($(".nas-list").textContent, /识别成功.*核验/);
  assert.equal(w.localStorage.getItem("pi.tasks.showCompleted.v1"), "1");
  $("#nas-panel .icon-close").click();
  await open();
  assert.equal($(".nas-show-completed").checked, true);
  $(".nas-show-completed").click();
  await refresh();
  assert.equal(w.localStorage.getItem("pi.tasks.showCompleted.v1"), "0");
  assert.deepEqual(names(), expected);
  assert.equal(requests.length, 0);
});

test("Transfer estimates use fresh samples, preserve missing values and keep keyboard focus on polling", async t => {
  const { $, w, open, task, refresh } = await taskFixture(t);
  task.created_at = task.sampled_at - 1000;
  task.progress = null;
  await open();
  assert.match($(".nas-created").textContent, /创建 .*\d\d:\d\d/);
  assert.match($(".nas-sample").textContent, /采样 .*\d\d:\d\d:\d\d/);
  assert.match($(".nas-progress").textContent, /6\.67%/);
  assert.equal($(".nas-total-speed").textContent, "1.00 MiB/s");
  assert.equal($(".nas-eta").textContent, "预计剩余 7 小时 57 分钟");
  assert.equal($(".nas-peers").textContent, "连接 3 人");
  $(".nas-replace").focus();
  task.sampled_at -= 120;
  await refresh();
  assert.equal(w.document.activeElement, $(".nas-replace"));
  assert.equal($(".nas-total-speed"), null);
  assert.equal($(".nas-eta").textContent, "剩余时间待估算");
  assert.match($(".nas-speed").textContent, /上次/);
  Object.assign(task, {downloaded:null, total:null, seeds:null, peers:null, speed:0, sampled_at:Date.now()/1000});
  task.zero_since = task.sampled_at - 155;
  await refresh();
  assert.equal($(".nas-eta").textContent, "零速 2 分钟");
  assert.equal($(".nas-peers").textContent, "连接 未提供");
  assert.equal($(".nas-seeds").textContent, "做种 未提供");
  assert.equal($(".nas-progress"), null);
  assert.equal($(".nas-size").textContent, "已下 未提供 / 未提供");
});

test("Two decimals, real zero vs missing seeds, stall alert once per episode, opt-in tab notices", async t => {
  const { $, open, task, notifications, refresh, w } = await taskFixture(t);
  assert.equal(w.Notification.permission, "default");
  await open();
  assert.equal($(".nas-speed").textContent, "1.00 MiB/s");
  assert.equal($(".nas-size").textContent, "已下 2.00 GiB / 30.00 GiB");
  assert.equal($(".nas-seeds").textContent, "做种 0 人");
  assert.match($(".nas-progress").textContent, /6\.75%/);
  $(".nas-notify").click();
  await tick();
  $("#nas-panel .icon-close").click();
  Object.assign(task, { seeds: null, stalled: true, speed: 0, zero_since: Date.now() / 1000 - 660 });
  await refresh();
  assert.equal($(".nas-top .num").textContent, "NAS 任务 1");
  assert.equal($(".nas-alert-count").textContent, "停滞 1");
  assert.match($(".nas-notice").textContent, /已停滞至少 10 分钟/);
  assert.equal($(".nas-notice").hidden, false);
  assert.equal(notifications.length, 1);
  assert.doesNotMatch(JSON.stringify(notifications), /片名|magnet:/);
  await open();
  assert.match($(".nas-stalled .nas-stall-label").textContent, /11 分钟/);
  assert.equal($(".nas-stalled .nas-speed").textContent, "0 B/s");
  assert.equal($(".nas-seeds").textContent, "做种 未提供");
  assert.equal(notifications.length, 1);
  task.stalled = false;
  await refresh();
  assert.equal($(".nas-alert-count").hidden, true);
  task.stalled = true;
  await refresh();
  assert.equal(notifications.length, 2);
  $(".nas-notify").click();
  task.stalled = false;
  await refresh();
  task.stalled = true;
  await refresh();
  assert.equal(notifications.length, 2);
});

test("Switch only on explicit confirmation, no duplicate writes while waiting, replaced remains visible", async t => {
  const { $, open, task, tasks, requests, refresh, finish } = await taskFixture(t, false);
  await open();
  assert.equal($(".nas-notify"), null);
  $(".nas-switch").click();
  assert.equal(requests.length, 0);
  assert.match($(".nas-caution").textContent, /保留原下载，不会自动暂停/);
  assert.match($(".nas-caution").textContent, /只有新任务/);
  $(".nas-confirm").click();
  $(".nas-confirm").click();
  await refresh();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, "/api/nas/switch");
  assert.equal(requests[0].init.mode, "same-origin");
  assert.equal(requests[0].init.method, "POST");
  assert.equal(requests[0].init.headers["X-Cue-Request"], "1");
  assert.deepEqual(JSON.parse(requests[0].init.body), { id: "a" });
  Object.assign(task, { status: "replaced", can_switch: false, can_replace: false });
  tasks.unshift({ ...task, id: "b", downloader: "motrix", status: "queued" });
  await finish({ task: tasks[0], duplicate: false });
  assert.match($(".row-list").textContent, /已切换/);
  assert.match($(".row-list").textContent, /不再交接入库/);
  assert.equal($(".nas-switch"), null);
  assert.equal($(".nas-replace"), null);
});

test("Replacement scopes the selected source to this task and invalidates stale results", async t => {
  const slow = [];
  const { w, $, all, open, trigger, requests, refresh, finish } = await taskFixture(t, true,
    () => new Promise(resolve => slow.push(resolve)));
  const sources = [{id:"", name:"全部来源"}, {id:"first", name:"片源甲"}, {id:"second", name:"片源乙"}];
  w.piSources = {get: () => "first", options: () => sources, name: id => sources.find(s => s.id === id)?.name};
  await open();
  $(".nas-replace").click();
  const source = $(".nas-source");
  const base = "/api/search?q=" + encodeURIComponent("片名");
  const select = value => { source.value = value; trigger(source, "change"); };
  const first = { id:"pick-a", title:"示例影片", source_id:"first" };
  const second = { id:"pick-b", title:"新片源", source_id:"second" };
  assert.equal(source.value, "first");
  assert.equal(requests[0].url, base + "&source_id=first");
  slow.shift()(response({items: [first,second]}));
  await tick();
  assert.equal(all(".nas-candidate").length, 1);
  assert.match($(".nas-candidate small").textContent, /片源甲/);
  $(".nas-candidate").click();
  assert.equal($(".nas-confirm").disabled, false);
  select("second");
  assert.equal($(".nas-candidate"), null);
  assert.equal($(".nas-confirm").disabled, true);
  assert.equal(requests[1].url, base + "&source_id=second");
  select("");
  assert.equal(requests[1].init.signal.aborted, true);
  assert.equal(requests[2].url, base);
  const late = slow.shift();
  slow.shift()(response({items: [first,second]}));
  await tick();
  late(response({items: []}));
  await tick();
  assert.deepEqual(all(".nas-candidate small").map(el => el.textContent), ["片源甲","片源乙"]);
  all(".nas-candidate")[1].click();
  await refresh();
  assert.equal(source.value, "");
  assert.equal(w.piSources.get(), "first");
  assert.equal($(".nas-confirm").disabled, false);
  $(".nas-confirm").click();
  assert.equal(source.disabled, true);
  assert.deepEqual(JSON.parse(requests[3].init.body), {id:"a", rid:"pick-b", downloader:"thunder"});
  await finish({task:{id:"b", downloader:"thunder", status:"queued"}});
});

test("Replacement uses same-origin Cue search, retains input across polls and excludes current source", async t => {
  const { $, all, open, task, requests, refresh, finish, trigger } = await taskFixture(t);
  await open();
  $(".nas-replace").click();
  const input = $(".nas-find input");
  assert.equal(input.value, "片名");
  const target = $(".nas-target select");
  assert.equal(target.value, "thunder");
  assert.deepEqual(all(".nas-target option").map(o => o.value), ["thunder", "motrix"]);
  target.value = "motrix";
  trigger(target, "change");
  assert.match($(".nas-confirm").textContent, /Motrix/);
  assert.equal(requests.length, 1);
  assert.equal(requests.shift().url, "/api/search?q=" + encodeURIComponent("片名"));
  input.value = "新片名 & 2026";
  trigger(input, "input");
  await refresh();
  assert.equal($(".nas-find input"), input);
  assert.equal($(".nas-target select"), target);
  assert.equal(target.value, "motrix");
  assert.equal(input.value, "新片名 & 2026");
  trigger($(".nas-find"), "submit");
  await tick();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, "/api/search?q=" + encodeURIComponent(input.value));
  assert.equal(requests[0].init.mode, "same-origin");
  assert.equal(requests[0].init.method, "GET");
  assert.equal(all(".nas-candidate").length, 2);
  assert.doesNotMatch($(".nas-results").innerHTML, /原资源|重复资源|magnet:/);
  assert.equal($(".nas-results img"), null);
  assert.ok($(".nas-confirm").disabled);
  $(".nas-candidate").click();
  await refresh();
  assert.equal($(".nas-candidate").getAttribute("aria-pressed"), "true");
  assert.equal($(".nas-confirm").disabled, false);
  task.can_replace = false;
  await refresh();
  assert.ok($(".nas-confirm").disabled);
  task.can_replace = true;
  await refresh();
  $(".nas-confirm").click();
  $(".nas-confirm").click();
  assert.equal(requests.length, 2);
  assert.equal(requests[1].url, "/api/nas/replace");
  assert.deepEqual(JSON.parse(requests[1].init.body), { id: "a", rid: "source-b", downloader: "motrix" });
  await finish({ detail: fake("e") }, 503);
  assert.doesNotMatch($("#nas-panel").textContent, /magnet:/);
  assert.match($(".nas-feedback").textContent, /结果未知/);
  assert.equal($(".nas-replace"), null);
  assert.equal($(".nas-switch"), null);
});

test("Task action visibility, TV download only, cancel and HTTP rejection are safe", async t => {
  const { $, open, task, requests, finish } = await taskFixture(t);
  Object.assign(task, { kind: "tv", can_replace: false });
  await open();
  assert.equal($(".nas-replace"), null);
  $(".nas-switch").click();
  assert.match($(".nas-caution").textContent, /剧集仅下载/);
  $(".nas-editor .text-link").click();
  assert.equal(requests.length, 0);
  $(".nas-switch").click();
  $(".nas-confirm").click();
  await finish({ detail: "暂不可操作" }, 409);
  assert.equal($(".nas-feedback").textContent, "暂不可操作");
  assert.ok($(".nas-switch"));
});

test("One click finds other sources from a release title without selecting one", async t => {
  const { $, open, task, requests } = await taskFixture(t);
  task.title = "测试影片[HDR+杜比视界双版本][国英多音轨";
  await open();
  $(".nas-replace").click();
  await tick();
  assert.equal($(".nas-find input").value, "测试影片");
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, "/api/search?q=" + encodeURIComponent("测试影片"));
  assert.equal(requests[0].init.method, "GET");
  assert.ok($(".nas-confirm").disabled);
  assert.equal($(".nas-candidate[aria-pressed=true]"), null);
});

const deletionPreview = (extra = {}) => ({
  id: "a", title: "片名", downloader: "thunder", name: "演示文件.mkv", is_dir: false,
  downloaded: 2 * 1024 ** 3, total: 30 * 1024 ** 3,
  confirmation: "fixture-ticket-never-display", expires_at: Math.floor(Date.now() / 1000) + 120, ...extra
});

test("Deletion requires an exact preview and a separate click. Old search buttons release only on success", async t => {
  const { $, open, task, tasks, requests, finish, refresh, w } = await taskFixture(t);
  task.can_delete = true;
  $("#drawer-content").innerHTML = '<div class="drawer-head"></div><div class="row-item"><div class="row-title">片名</div><div class="row-sub"></div><div class="row-actions"><button data-action="copy-magnet" data-rid="source-a">复制磁力</button></div></div>';
  await tick();
  $(".nas-send").click();
  await finish({ task, duplicate: false });
  assert.equal(requests.shift().url, "/api/nas/download");
  assert.equal($(".nas-send").textContent, "下载中");
  await open();
  const start = $(".nas-delete");
  start.click();
  start.click();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, "/api/nas/delete-preview");
  assert.deepEqual(JSON.parse(requests[0].init.body), { id: "a" });
  assert.ok($(".nas-delete-confirm").disabled);
  const preview = deletionPreview({ name: "演示文件夹 <img src=x>", is_dir: true });
  await finish(preview);
  assert.equal($(".nas-delete-card img"), null);
  assert.ok($(".nas-delete-card").textContent.includes(preview.name));
  assert.match($(".nas-delete-card").textContent, /迅雷/);
  assert.match($(".nas-delete-card").textContent, /文件夹及其全部内容/);
  assert.match($(".nas-delete-card").textContent, /无法恢复/);
  assert.match($(".nas-delete-card").textContent, /2\.00 GiB \/ 30\.00 GiB/);
  assert.ok(!w.document.body.innerHTML.includes(preview.confirmation));
  assert.equal(w.document.activeElement, $(".nas-delete-back"));
  const confirm = $(".nas-delete-confirm");
  await refresh();
  assert.equal(confirm, $(".nas-delete-confirm"));
  assert.equal(requests.length, 1);
  confirm.click();
  confirm.click();
  assert.equal(requests.length, 2);
  assert.equal(requests[1].url, "/api/nas/delete");
  assert.deepEqual(JSON.parse(requests[1].init.body), { id: "a", confirmation: preview.confirmation });
  for (const r of requests) {
    assert.equal(r.init.method, "POST");
    assert.equal(r.init.mode, "same-origin");
    assert.equal(r.init.headers["X-Cue-Request"], "1");
  }
  tasks.length = 0;
  await finish({ deleted: true, id: "a" });
  assert.equal($(".nas-task"), null);
  assert.match($(".nas-feedback").textContent, /已删除/);
  assert.equal($(".nas-send").textContent, "下载到 NAS");
});

test("Back, closing during preview, expired tickets and state changes never send delete", async t => {
  const { $, task, open, requests, finish, refresh } = await taskFixture(t);
  task.can_delete = true;
  await open();
  $(".nas-delete").click();
  await finish(deletionPreview());
  assert.match($(".nas-delete-details").textContent, /演示文件.mkv/);
  const detached = $(".nas-delete-confirm");
  $(".nas-delete-back").click();
  detached.click();
  $(".nas-delete").click();
  $("#nas-panel .icon-close").click();
  await finish(deletionPreview());
  await open();
  assert.equal($(".nas-delete-confirm"), null);
  $(".nas-delete").click();
  await finish(deletionPreview({ expires_at: Math.floor(Date.now() / 1000) - 1 }));
  assert.ok($(".nas-delete-confirm").disabled);
  assert.match($(".nas-editor").textContent, /确认已过期/);
  $(".nas-delete-back").click();
  $(".nas-delete").click();
  await finish(deletionPreview());
  task.can_delete = false;
  await refresh();
  assert.ok($(".nas-delete-confirm").disabled);
  $(".nas-delete-confirm").click();
  $(".nas-delete-back").click();
  assert.equal($(".nas-delete"), null);
  assert.equal(requests.length, 4);
  assert.ok(requests.every(r => r.url === "/api/nas/delete-preview"));
});

test("Mismatched preview, service rejection and uncertain deletion do not leak receipts or retry", async t => {
  const { $, task, open, requests, finish, refresh, w } = await taskFixture(t);
  task.can_delete = true;
  await open();
  $(".nas-delete").click();
  await finish(deletionPreview({ id: "other" }));
  assert.equal($(".nas-delete-confirm"), null);
  assert.match($(".nas-feedback").textContent, /未执行删除/);
  $(".nas-delete").click();
  await finish(deletionPreview());
  $(".nas-delete-confirm").click();
  await finish({ detail: deletionPreview().confirmation }, 409);
  assert.ok($(".nas-task"));
  assert.ok(!w.document.body.innerHTML.includes(deletionPreview().confirmation));
  $(".nas-delete").click();
  await finish(deletionPreview());
  $(".nas-delete-confirm").click();
  await finish({ detail: deletionPreview().confirmation }, 503);
  await refresh();
  assert.ok($(".nas-task"));
  assert.match($(".nas-feedback").textContent, /删除结果未知/);
  assert.ok($(".nas-delete"));
  assert.equal($(".nas-delete-confirm"), null);
  assert.ok(!w.document.body.innerHTML.includes(deletionPreview().confirmation));
  assert.equal(requests.filter(r => r.url === "/api/nas/delete").length, 2);
  $(".nas-delete").click();
  assert.equal(requests.at(-1).url, "/api/nas/delete-preview");
  await finish(deletionPreview({confirmation:"new-receipt"}));
  assert.equal(requests.filter(r => r.url === "/api/nas/delete").length, 2);
  $(".nas-delete-confirm").click();
  assert.deepEqual(JSON.parse(requests.at(-1).init.body), {id:"a",confirmation:"new-receipt"});
  await finish({detail:"refused"},409);
});

test("Deletion is strictly opt-in. Only authorized delete_check tasks can request a fresh preview", async t => {
  const { $, open, task, refresh } = await taskFixture(t);
  await open();
  assert.equal($(".nas-delete"), null);
  task.can_delete = "true";
  await refresh();
  assert.equal($(".nas-delete"), null);
  Object.assign(task, { status: "deleting", can_delete: true });
  await refresh();
  assert.equal($(".nas-changes"), null);
  assert.match($(".nas-task").textContent, /正在删除/);
  task.status = "delete_check";
  task.can_delete = false;
  await refresh();
  assert.equal($(".nas-changes"), null);
  assert.match($(".nas-task").textContent, /删除待核对/);
  task.can_delete = true;
  await refresh();
  assert.equal($(".nas-switch, .nas-replace"), null);
  assert.match($(".nas-delete").textContent, /重新核对/);
});

for (const action of ["cleanup","forget"]) test("A residual " + action + " needs its own preview and fresh explicit confirmation", async t => {
  const { $, task, tasks, open, requests, finish, refresh } = await taskFixture(t);
  Object.assign(task, {status:"delete_check", can_delete:true});
  await open();
  $(".nas-delete").click();
  const preview = deletionPreview({action, file_count:2, is_dir:true, name:"演示文件夹"});
  await finish(preview);
  assert.equal(requests.length, 1);
  assert.equal($(".nas-overview").hidden, true);
  if (action === "cleanup") {
    assert.match($(".nas-delete-details").textContent, /演示文件夹.*2 个/);
    assert.match($(".nas-delete-warning").textContent, /永久删除.*无法恢复.*不会操作下载器/);
    assert.match($(".nas-delete-confirm").textContent, /清理残留文件/);
  } else {
    assert.doesNotMatch($(".nas-delete-card").textContent, /演示文件夹|永久删除|停止/);
    assert.match($(".nas-delete-warning").textContent, /下载器任务和本地文件都会保留/);
    assert.match($(".nas-delete-confirm").textContent, /仅移除记录/);
  }
  await refresh();
  assert.equal(requests.length, 1);
  $(".nas-delete-confirm").click();
  $(".nas-delete-confirm").click();
  assert.equal(requests.length, 2);
  assert.deepEqual(JSON.parse(requests[1].init.body), {id:"a", confirmation:preview.confirmation});
  tasks.length = 0;
  await finish({id:"a", deleted:true, action});
  assert.equal($(".nas-task"), null);
  assert.equal($(".nas-overview").hidden, false);
  assert.match($(".nas-feedback").textContent, action === "forget" ? /记录.*文件未变更/ : /已清理残留文件/);
});

test("Unknown cleanup actions and a state change during confirmation are not actionable", async t => {
  const { $, task, open, requests, finish, refresh } = await taskFixture(t);
  Object.assign(task, {status:"delete_check", can_delete:true});
  await open();
  $(".nas-delete").click();
  await finish(deletionPreview({action:"unexpected"}));
  assert.equal($(".nas-delete-confirm"), null);
  $(".nas-delete").click();
  await finish(deletionPreview({action:"cleanup", file_count:1}));
  task.status = "downloading";
  await refresh();
  assert.ok($(".nas-delete-confirm").disabled);
  $(".nas-delete-confirm").click();
  assert.ok(requests.every(r => r.url.endsWith("/delete-preview")));
});

test("Motrix default can be changed to Thunder per replacement without changing other controls", async t => {
  const { $, task, open, requests, finish, refresh, trigger } = await taskFixture(t);
  task.downloader = "motrix";
  $("#drawer-content").innerHTML = '<div class="drawer-head"></div><div class="row-item"><div class="row-title">片名</div><div class="row-sub"></div><div class="row-actions"><button data-action="copy-magnet" data-rid="source-a">复制磁力</button></div></div>';
  await open();
  $(".nas-replace").click();
  await tick();
  const target = $(".nas-target select");
  assert.equal(target.value, "motrix");
  assert.match($(".nas-confirm").textContent, /Motrix/);
  target.value = "thunder";
  trigger(target, "change");
  $(".nas-candidate").click();
  await refresh();
  assert.equal($(".nas-target select").value, "thunder");
  assert.match($(".nas-confirm").textContent, /迅雷/);
  assert.equal($(".nas-choice select").value, "auto");
  $(".nas-confirm").click();
  assert.ok(target.disabled);
  assert.deepEqual(JSON.parse(requests[1].init.body), { id: "a", rid: "source-b", downloader: "thunder" });
  await finish({ detail: "本次未提交" }, 409);
  $(".nas-replace").click();
  assert.equal($(".nas-target select").value, "motrix");
});

test("Empty preview for a replaced download removes only its old record and keeps the new task", async t => {
  const { $, open, task, tasks, requests, finish, refresh } = await taskFixture(t);
  Object.assign(task, { status: "replaced", can_delete: true, downloaded: 0 });
  tasks.push({ ...task, id: "b", title: "新任务", status: "queued", can_delete: false });
  await open();
  $(".nas-delete").click();
  await finish(deletionPreview({ empty: true, name: "", is_dir: null, downloaded: 0 }));
  assert.match($(".nas-delete-card").textContent, /尚未生成文件，仅停止并移除这条任务/);
  assert.match($(".nas-delete-scope").textContent, /只清理原任务，已换源的新任务不受影响/);
  assert.doesNotMatch($(".nas-delete-card").textContent, /无法恢复|永久删除/);
  assert.equal($(".nas-delete-confirm").textContent, "确认停止并移除");
  await refresh();
  $(".nas-delete-confirm").click();
  assert.deepEqual(JSON.parse(requests[1].init.body), { id: "a", confirmation: deletionPreview().confirmation });
  tasks.shift();
  await finish({ deleted: true, id: "a" });
  assert.match($(".nas-feedback").textContent, /未删除文件/);
  assert.equal($(".nas-task .row-title").textContent, "新任务");
});

test("Replaced task with files still warns of permanent deletion and protects the new download", async t => {
  const { $, task, open, finish, requests } = await taskFixture(t);
  Object.assign(task, { status: "replaced", can_delete: true });
  await open();
  $(".nas-delete").click();
  await finish(deletionPreview({ empty: false }));
  assert.match($(".nas-delete-warning").textContent, /永久删除/);
  assert.match($(".nas-delete-scope").textContent, /新任务不受影响/);
  $(".nas-delete-back").click();
  assert.equal(requests.length, 1);
});
