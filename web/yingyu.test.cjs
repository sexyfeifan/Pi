// Run with jsdom 26.1.0. All Cue, NAS and chart API calls remain in-memory.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const { createHash } = require("node:crypto");
const path = require("node:path");
const { JSDOM, VirtualConsole } = require("jsdom");
const src = file => fs.readFileSync(path.join(__dirname, "../cinebridge/static", file), "utf8");
const tick = () => new Promise(resolve => setImmediate(resolve));
const response = (data, status = 200) => ({ ok: status === 200, status, json: async () => data, text: async () => JSON.stringify(data) });
const local = "/api/yingyu/poster/" + "a".repeat(32);
const alternate = "/api/yingyu/poster/" + "b".repeat(32);
const catalog = { platforms: [{ id: "one", name: "平台一" }, { id: "two", name: "平台二" }], updated_at: 1766937600 };
const feed = {
  updated_at: 1766937600,
  items: [
    { title: "演示剧集", year: 2025, rank: 2, kind: "tv", poster: null },
    { title: "演示 & 电影", year: "2026", rank: 1, kind: "movie", poster: local, magnet: "private-field" },
    { title: "另一部电影", year: 2023, rank: 3, kind: "movie", poster: alternate }
  ]
};
const second = { updated_at: 1766937600, items: [{ title: "平台二电影", rank: 1, kind: "movie", year: 2025 }] };
const cold = { items: [], profile: { bound: false, status: "unbound" } };
const setup = async (t, width, fetchChart, wallRoute, detailRoute, onWindow) => {
  const calls = [], errors = [];
  const virtualConsole = new VirtualConsole();
  virtualConsole.on("jsdomError", e => errors.push(e.message));
  const dom = new JSDOM(src("index.html"), {
    url: "https://fixture.invalid/", runScripts: "outside-only", pretendToBeVisual: true, virtualConsole
  });
  const w = dom.window;
  const doc = w.document;
  t.after(() => {
    w.close();
    assert.deepEqual(errors, []);
    assert.deepEqual(calls.filter(c => c.url.startsWith("/api/nas/") && c.url !== "/api/nas/tasks"), []);
    for (const c of calls.filter(c => c.url.startsWith("/api/yingyu/"))) {
      assert.equal(c.init.method, c.url.startsWith("/api/yingyu/ratings") ? "POST" : "GET");
      assert.equal(c.init.headers["X-Cue-Request"], "1");
      assert.equal(c.init.mode, "same-origin");
      assert.equal(c.init.redirect, "error");
    }
  });
  const $ = sel => doc.querySelector(sel);
  const all = sel => [...doc.querySelectorAll(sel)];
  const style = doc.createElement("style");
  style.textContent = ["style.css", "nas.css", "yingyu.css"].map(src).join("\n");
  doc.head.appendChild(style);
  w.innerWidth = width;
  w.CSS = { escape: encodeURIComponent };
  w.requestAnimationFrame = () => 0;
  w.HTMLCanvasElement.prototype.getContext = () => new Proxy({
    createImageData: () => ({ data: [] }), measureText: () => ({ width: 0 })
  }, { get: (obj, key) => obj[key] || (() => ({ addColorStop() {} })) });
  w.HTMLCanvasElement.prototype.toDataURL = () => "data:,";
  w.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  w.HTMLDialogElement.prototype.close = function () { this.open = false; this.dispatchEvent(new w.Event("close")); };
  w.fetch = async (url, init) => {
    calls.push({ url, init });
    if (url === "/api/cue/state") return response({ mode: "magnet", has_115: false, has_source: true, tasks: [], connections: [], watchlist: [] });
    if (url === "/api/nas/tasks") return response({ tasks: [], ready: { thunder: true, motrix: true } });
    if (url.startsWith("/api/search?q=")) return response({ items: [
      { id: "fixture", title: "演示 & 电影", name: "演示 & 电影", resolution: 2160, magnet: "magnet:?xt=urn:btih:" + "1".repeat(40) }
    ] });
    if (url.startsWith("/api/yingyu/")) {
      if (url.startsWith("/api/yingyu/detail?") && detailRoute) return detailRoute(url, init);
      if (url.startsWith("/api/yingyu/wall") || url.startsWith("/api/yingyu/ratings")) {
        return wallRoute ? wallRoute(url, init) : response(cold);
      }
      if (fetchChart) return fetchChart(url, init);
      if (url === "/api/yingyu/catalog") return response(catalog);
      if (url === "/api/yingyu/feed?platform=one") return response(feed);
      if (url === "/api/yingyu/feed?platform=two") return response(second);
    }
    errors.push("Unexpected request");
    throw new Error();
  };
  onWindow?.(w);
  w.eval(["app.js", "nas.js", "yingyu.js"].map(src).join("\n"));
  await tick();
  const openWall = async () => { $(".yy-open").click(); await tick(); };
  const open = async () => { await openWall(); $(".yy-tabs button:last-child").click(); await tick(); };
  const select = async id => {
    $(".yy-platform").value = id;
    $(".yy-platform").dispatchEvent(new w.Event("change"));
    await tick();
  };
  return { w, $, all, calls, open, select, openWall };
};

for (const width of [320, 390, 1280]) test("Pi native search hand-off, filters, cache and ordering at " + width, async t => {
  const { $, w, all, calls, open, select } = await setup(t, width);
  assert.ok($("#dock-wrap .yy-open"));
  assert.equal($(".topbar .yy-open"), null);
  const charts = () => calls.filter(c => c.url.startsWith("/api/yingyu/") && !c.url.startsWith("/api/yingyu/wall"));
  assert.equal(charts().length, 0);
  await open();
  assert.equal(charts().length, 2);
  assert.equal(all(".yy-card").length, 3);
  assert.deepEqual(all(".yy-rank").map(r => r.textContent), ["01", "02", "03"]);
  assert.equal($(".yy-name").textContent, "演示 & 电影");
  assert.match($(".yy-time").textContent, /更新/);
  assert.deepEqual(all(".yy-grid img").map(img => img.getAttribute("src")), [local, alternate]);
  assert.ok(!JSON.stringify(w.sessionStorage).includes("private-field"));
  $('[data-kind="tv"]').click();
  assert.equal(all(".yy-card").length, 1);
  assert.equal($(".yy-name").textContent, "演示剧集");
  assert.equal($(".yy-grid img"), null);
  assert.equal($(".yy-fallback").textContent, "演示剧集");
  await select("two");
  assert.equal(all(".yy-card").length, 0);
  assert.match($(".yy-summary").textContent, /暂无剧集/);
  $('[data-kind="movie"]').click();
  assert.equal($(".yy-name").textContent, "平台二电影");
  await select("one");
  assert.equal(all(".yy-card").length, 2);
  assert.equal(charts().length, 3);
  $("#yy-panel .icon-close").click();
  await open();
  assert.equal(charts().length, 3);
  assert.ok(!calls.some(c => c.url.includes("/api/search?")));
  $(".yy-search").click();
  await tick();
  assert.ok(!calls.some(c => c.url.includes("/yingyu/detail?")));
  assert.equal($("#yy-panel").open, false);
  assert.equal($("#search-input").value, "演示 & 电影");
  assert.equal($("#drawer-backdrop").hidden, false);
  assert.match($("#drawer-title").textContent, /演示 & 电影/);
  assert.deepEqual(calls.filter(c => c.url.includes("/api/search?")).map(c => c.url), ["/api/search?q=" + encodeURIComponent("演示 & 电影")]);
  assert.ok($(".nas-send"));
  assert.ok($('[data-action="copy-magnet"]'));
});

// Replay the packaged chart data with the same local poster URLs as Boards.merge.
function bundledCharts() {
  const boards = JSON.parse(fs.readFileSync(path.join(__dirname, "../nasbridge/yingyu_seed.json"), "utf8"));
  const names = {
    iqiyi: "爱奇艺", tencent: "腾讯视频", youku: "优酷", mango: "芒果 TV", bilibili: "哔哩哔哩",
    netflix: "Netflix", hbo: "HBO Max", disney: "Disney+"
  };
  const platforms = Object.entries(names).map(([id, name]) => ({ id, name }));
  const updated_at = Math.max(...platforms.map(({ id }) => boards[id].updated_at));
  for (const { id } of platforms) {
    for (const item of boards[id].items) {
      if (item.poster) item.poster = "/api/yingyu/poster/" + createHash("sha256").update(item.poster).digest("hex").slice(0, 32);
    }
  }
  const route = url => {
    if (url === "/api/yingyu/catalog") return response({ platforms, updated_at });
    const id = /^\/api\/yingyu\/feed\?platform=([a-z]+)$/.exec(url)?.[1];
    return boards[id] ? response(boards[id]) : response({}, 404);
  };
  return { boards, platforms, route };
}

for (const width of [390, 1280]) test("Switch all eight bundled boards, return to Disney+ and refresh at " + width, async t => {
  const { boards, platforms, route } = bundledCharts();
  const { $, all, calls, open, select, w } = await setup(t, width, route);
  const check = (id, kind = "all") => {
    const items = boards[id].items.filter(item => kind === "all" || item.kind === kind).sort((a, b) => a.rank - b.rank);
    assert.equal($(".yy-platform").value, id);
    assert.equal($(".yy-summary.yy-warning"), null, $(".yy-summary").textContent);
    assert.deepEqual(all(".yy-name").map(el => el.textContent), items.map(item => item.title), id);
    assert.deepEqual(all(".yy-grid img").map(img => img.getAttribute("src")), items.map(item => item.poster).filter(Boolean), id);
  };
  await open();
  assert.deepEqual(all(".yy-platform option").map(el => el.textContent), platforms.map(p => p.name));
  check(platforms[0].id);
  for (const { id } of platforms.slice(1)) {
    await select(id);
    check(id);
  }
  for (const kind of ["tv", "movie", "all"]) {
    $('[data-kind="' + kind + '"]').click();
    check("disney", kind);
  }
  await select("hbo");
  await select("disney");
  check("disney");
  const disneyRequests = () => calls.filter(c => c.url === "/api/yingyu/feed?platform=disney");
  assert.equal(disneyRequests().length, 1);
  $(".yy-refresh").click();
  await tick();
  check("disney");
  assert.equal(disneyRequests().length, 2);
  for (const img of all(".yy-grid img")) img.dispatchEvent(new w.Event("error"));
  assert.equal(all(".yy-grid img").length, 0);
  assert.equal(all(".yy-card").length, boards.disney.items.length);
  assert.equal($(".yy-summary.yy-warning"), null);
  assert.ok(!calls.some(c => c.url.startsWith("/api/search?")));
});

test("A timed-out catalog may reuse stale options without cancelling the first Disney+ feed", async t => {
  const { route, boards } = bundledCharts();
  let expireCatalog = false, catalogPending = false;
  const { $, all, open, select, w } = await setup(t, 390, (url, { signal }) => {
    signal.throwIfAborted();
    if (expireCatalog && url === "/api/yingyu/catalog") {
      catalogPending = true;
      return new Promise((_, reject) => {
        signal.addEventListener("abort", () => reject(signal.reason), { once: true });
      });
    }
    return route(url);
  });
  await open();
  assert.equal($(".yy-platform").value, "iqiyi");
  const later = w.Date.now() + 11 * 60000;
  w.Date.now = () => later;
  expireCatalog = true;
  const timeout = w.setTimeout.bind(w);
  w.setTimeout = (fn, ms, ...args) => {
    if (ms >= 1000 && expireCatalog) {
      queueMicrotask(() => {
        if (catalogPending) { expireCatalog = false; fn(...args); }
      });
      return 0;
    }
    return timeout(fn, ms, ...args);
  };
  await select("disney");
  assert.equal($(".yy-platform").value, "disney");
  assert.doesNotMatch($(".yy-summary").textContent, /暂时无法读取榜单/);
  assert.equal(all(".yy-card").length, boards.disney.items.length);
});

test("Poster allowlist, error fallback and untrusted metadata", async t => {
  const urls = [local, alternate, "//third.invalid/p.jpg", "https://pictures.invalid/t/p/w342/one.jpg",
    "https://posters.invalid/t/p/w342/../one.jpg", "https://posters.invalid/t/p/w342/one.jpg?x=1",
    "/api/yingyu/poster/../../private", "data:text/html,hi", "javascript:alert(1)"];
  const { $, w, all, open } = await setup(t, 390, url => response(url.endsWith("catalog") ? catalog :
    { items: urls.map((poster, i) => ({ title: "<script>text</script>", kind: "movie", rank: i + 1, poster })) }));
  await open();
  assert.equal($(".yy-grid script"), null);
  assert.deepEqual(all(".yy-grid img").map(img => img.getAttribute("src")), [local, alternate]);
  $(".yy-grid img").dispatchEvent(new w.Event("error"));
  assert.equal(all(".yy-grid img").length, 1);
  assert.equal($(".yy-card .yy-fallback").textContent, "<script>text</script>");
});

test("Stale refresh, auth failure and manual retry", async t => {
  let status = 200;
  const { $, open } = await setup(t, 390, url => response(url.endsWith("catalog") ? catalog : feed, status));
  await open();
  status = 503;
  $(".yy-refresh").click();
  await tick();
  assert.match($(".yy-warning").textContent, /缓存/);
  assert.ok($(".yy-card"));
  status = 401;
  $(".yy-refresh").click();
  await tick();
  assert.match($(".yy-warning").textContent, /登录/);
  assert.equal($(".yy-card"), null);
  status = 200;
  $(".yy-refresh").click();
  await tick();
  assert.ok($(".yy-card"));
});

test("A slow response never overwrites the current platform", async t => {
  let release;
  const { $, open, select } = await setup(t, 390, url => {
    if (url.endsWith("catalog")) return response(catalog);
    if (url.endsWith("two")) return response(second);
    return new Promise(resolve => { release = resolve; });
  });
  await open();
  await select("two");
  release(response(feed));
  await tick();
  assert.equal($(".yy-name").textContent, "平台二电影");
});

const profile = {
  bound: true, status: "ready", watched: 73, rated: 62, matched: 60, preferences: ["喜剧", "悬疑"],
  updated_at: 1766937600, imported: 0
};
const douban = "https://img3.doubanio.com/view/photo/s_ratio_poster/public/p123456.webp";
const entries = [
  { id: "f1", title: "旧日", year: 1988, poster: local, kind: "movie", genres: ["剧情"], regions: ["法国"], rating: 9.1, score: 71.2, reason: "常看剧情片" },
  { id: "t1", title: "昨夜", year: 2022, poster: null, kind: "tv", genres: ["喜剧", "悬疑"], regions: ["日本"], rating: null, score: 88, reason: "偏爱悬疑" },
  { id: "123456", title: "演示 & 电影", year: 2011, poster: douban, kind: "movie", genres: ["喜剧"], regions: ["中国大陆", "日本"], rating: 8.6, score: 96, reason: "喜欢日式喜剧" },
  { id: "f3", title: "小城", year: 2019, poster: "https://img3.doubanio.com.fake.test/view/photo/a/p1.webp", kind: "movie", genres: ["喜剧"], regions: ["日本"], rating: 7.9, score: 77 },
];
const wallData = { profile, items: [...entries, entries[0], { ...entries[2], id: "duplicate" }] };
const filmData = {
  id: "123456", title: "演示 & 电影", original_title: "An Original Title", kind: "movie", year: 2011,
  poster: local, regions: ["日本"], genres: ["喜剧"], overview: "演示影片的简介。", directors: ["导演甲"], cast: ["演员甲", "演员乙"],
  ratings: [{ source: "豆瓣", value: 8.7, votes: 12600 }, { source: "IMDb", value: 7, via: "Cinemeta" }],
  links: [{source: "豆瓣", url: "https://movie.douban.com/subject/123456/"},
    {source: "IMDb", url: "https://www.imdb.com/title/tt7654321/"}, {source: "TMDB", url: "https://www.themoviedb.org/movie/456"}]
};
const pickFacet = (w, $, selector, value) => {
  const select = $(".yy-facets " + selector);
  select.value = value;
  select.dispatchEvent(new w.Event("change"));
};

for (const width of [320, 390, 1280]) test("Wall filters, film details, explicit search and two-step return " + width, async t => {
  const { w, $, all, calls, openWall } = await setup(t, width, null, () => response(wallData), () => response(filmData));
  await openWall();
  assert.equal($(".yy-tabs button").getAttribute("aria-pressed"), "true");
  assert.equal($(".yy-open").textContent, "映屿");
  assert.match($(".yy-profile").textContent, /喜剧 · 悬疑/);
  assert.match($(".yy-profile").textContent, /已看 73/);
  assert.equal(all(".yy-card").length, 4);
  $(".yy-modes button:first-child").click();
  const featured = all(".yy-card").find(card => card.querySelector(".yy-name").textContent === filmData.title);
  assert.equal(featured.querySelector(".yy-rating").textContent, "★ 8.6");
  assert.match(featured.querySelector(".yy-reason").textContent, /契合度 96 · 喜欢日式喜剧/);
  assert.equal(featured.querySelector("img").getAttribute("referrerpolicy"), "no-referrer");
  assert.deepEqual(new Set(all(".yy-grid img").map(img => img.getAttribute("src"))), new Set([douban, local]));
  assert.doesNotMatch(JSON.stringify(w.sessionStorage), /日式喜剧|喜剧|偏爱悬疑/);
  pickFacet(w, $, ".yy-region", "日本");
  assert.equal(all(".yy-card").length, 3);
  pickFacet(w, $, ".yy-kind", "movie");
  pickFacet(w, $, ".yy-genre", "喜剧");
  pickFacet(w, $, ".yy-year", "d2010");
  assert.equal(all(".yy-card").length, 2);
  pickFacet(w, $, ".yy-year", "2011");
  assert.equal(all(".yy-card").length, 1);
  assert.ok(!calls.some(c => c.url.includes("/api/search?")));
  const selected = $(".yy-view");
  $(".yy-scroll").scrollTop = 175;
  $(".yy-card img").click();
  await tick();
  assert.equal(calls.at(-1).url, "/api/yingyu/detail?id=123456");
  assert.equal(calls.at(-1).init.credentials, "same-origin");
  assert.equal(calls.at(-1).init.cache, "no-store");
  assert.equal($("#yy-panel").open, true);
  assert.equal($(".yy-scroll").hidden, true);
  assert.equal($(".yy-detail").hidden, false);
  assert.equal(w.document.activeElement, $(".yy-detail-back"));
  assert.equal($("#yy-film-name").textContent, "演示 & 电影");
  assert.equal($(".yy-original").textContent, "An Original Title");
  assert.equal($(".yy-detail img").getAttribute("src"), local);
  assert.match($(".yy-description").textContent, /演示影片的简介。.*导演甲.*演员甲、演员乙/);
  assert.deepEqual(all(".yy-score strong").map(el => el.textContent), ["8.7 / 10", "暂无", "7.0 / 10"]);
  assert.match($(".yy-scores").textContent, /12,600 人评分.*来自 Cinemeta/);
  assert.equal(all("a.yy-score[rel='noopener noreferrer'][target='_blank']").length, 3);
  assert.ok(!calls.some(c => c.url.startsWith("/api/search?")));
  $(".yy-detail-scroll").scrollTop = 89;
  $(".yy-detail-search").click();
  await tick();
  assert.equal($("#search-input").value, "演示 & 电影");
  assert.equal($("#yy-panel").open, false);
  assert.ok($(".nas-send"));
  assert.ok($(".yy-back"));
  $(".yy-back").click();
  await tick();
  assert.equal($("#yy-panel").open, true);
  assert.equal($(".yy-detail").hidden, false);
  assert.equal($(".yy-detail-scroll").scrollTop, 89);
  assert.equal(calls.filter(c => c.url.startsWith("/api/yingyu/detail?")).length, 1);
  $(".yy-detail-back").click();
  assert.equal($(".yy-scroll").hidden, false);
  assert.equal($(".yy-scroll").scrollTop, 175);
  assert.equal(w.document.activeElement, selected);
  assert.equal($(".yy-reset").hidden, false);
  assert.equal($(".yy-year").value, "2011");
  assert.equal(all(".yy-card").length, 1);
  $(".yy-reset").click();
  assert.equal(all(".yy-card").length, 4);
  $(".yy-tabs button:last-child").click();
  await tick();
  assert.equal($(".yy-platform").value, "one");
  $(".yy-tabs button:first-child").click();
  await tick();
  assert.equal(all(".yy-card").length, 4);
});

test("Chart detail lookup sends only title, kind and known year. Esc cancels and late responses are discarded", async t => {
  const requests = [];
  const charts = url => response(url.endsWith("catalog") ? catalog : url.endsWith("one") ? feed :
    { ...second, items: [{ ...second.items[0], year: null }] });
  const { w, $, calls, open, select } = await setup(t, 390, charts, null, (url, init) =>
    new Promise(resolve => requests.push({url, init, resolve})));
  await open();
  const trigger = $(".yy-view");
  $(".yy-name").click();
  assert.equal(requests[0].url, "/api/yingyu/detail?title=" + encodeURIComponent("演示") + "+%26+" + encodeURIComponent("电影") + "&kind=movie&year=2026");
  assert.match($(".yy-detail-back").textContent, /平台热榜/);
  assert.match($(".yy-film-status").textContent, /正在读取/);
  const escape = new w.KeyboardEvent("keydown", {key: "Escape", bubbles: true, cancelable: true});
  $(".yy-detail-back").dispatchEvent(escape);
  assert.ok(escape.defaultPrevented);
  assert.ok(requests[0].init.signal.aborted);
  assert.equal(w.document.activeElement, trigger);
  assert.equal($("#yy-panel").open, true);
  await select("two");
  $(".yy-poster").click();
  assert.equal(requests[1].url, "/api/yingyu/detail?title=" + encodeURIComponent("平台二电影") + "&kind=movie");
  requests[1].resolve(response({ title: "平台二电影", overview: "新的简介" }));
  await tick();
  requests[0].resolve(response(filmData));
  await tick();
  assert.equal($("#yy-film-name").textContent, "平台二电影");
  assert.match($(".yy-description").textContent, /新的简介/);
  assert.match($(".yy-scores").textContent, /暂无/);
  assert.equal($(".yy-detail img"), null);
  const cancel = new w.Event("cancel", {cancelable: true});
  $("#yy-panel").dispatchEvent(cancel);
  assert.ok(cancel.defaultPrevented);
  assert.equal($(".yy-platform").value, "two");
  $(".yy-name").click();
  $(".yy-detail-head .icon-close").click();
  assert.ok(requests[2].init.signal.aborted);
  requests[2].resolve(response(filmData));
  await tick();
  assert.equal($("#yy-panel").open, false);
  assert.equal($("#yy-film-name"), null);
  assert.ok(!calls.some(c => c.url.startsWith("/api/search?")));
});

test("Detail fallback keeps a known rating and manual search, with explicit retry and safe source links", async t => {
  let tries = 0;
  const { $, all, calls, openWall, w } = await setup(t, 1280, null, () => response(wallData), () => {
    if (!tries++) return response({detail:"raw-upstream-error"}, 503);
    return response({
      ...filmData, overview: "<img onerror=bad()>", cast: ["<script>text</script>"],
      original_title: "https://example.invalid/never-use", poster: "//example.invalid/poster",
      ratings: [{source:"豆瓣", value: 23}, {source:"TMDB", value: "9.5"}, {source:"IMDb", value: 0}],
      links: [
        {source:"豆瓣", url:"https://movie.douban.com/subject/123456/?unsafe=1"},
        {source:"TMDB", url:"https://www.themoviedb.org.evil.invalid/movie/22"},
        {source:"IMDb", url:"javascript:alert(1)"}
      ]
    });
  });
  await openWall();
  all(".yy-name").find(name => name.textContent === filmData.title).click();
  await tick();
  assert.match($(".yy-film-status").textContent, /重试/);
  assert.doesNotMatch($(".yy-detail").textContent, /raw-upstream-error/);
  assert.equal($(".yy-detail-search").disabled, false);
  assert.equal($(".yy-score strong").textContent, "8.6 / 10");
  $(".yy-film-status button").click();
  await tick();
  assert.equal(tries, 2);
  assert.equal($(".yy-detail a, .yy-detail script, .yy-description img, .yy-detail .yy-original"), null);
  assert.match($(".yy-description").textContent, /<script>text<\/script>/);
  assert.equal($(".yy-detail img").getAttribute("src"), douban);
  $(".yy-detail img").dispatchEvent(new w.Event("error"));
  assert.equal($(".yy-detail img"), null);
  assert.equal($(".yy-detail .yy-fallback").textContent, "演示 & 电影");
  assert.deepEqual(all(".yy-score strong").map(n => n.textContent), ["8.6 / 10", "暂无", "暂无"]);
  assert.ok(!JSON.stringify(w.sessionStorage).includes("演示 & 电影"));
  assert.ok(!calls.some(c => c.url.startsWith("/api/search?")));
});

test("Searching during a pending TV detail aborts it and triggers exactly one native search", async t => {
  let settle, signal;
  const { $, calls, open } = await setup(t, 320, null, null, (url, init) => {
    signal = init.signal;
    return new Promise(resolve => { settle = resolve; });
  });
  await open();
  $('[data-kind="tv"]').click();
  $(".yy-name").click();
  assert.match(calls.at(-1).url, /kind=tv&year=2025$/);
  $(".yy-detail-search").click();
  $(".yy-detail-search").click();
  await tick();
  assert.equal($("#yy-panel").open, false);
  assert.equal(signal.aborted, true);
  settle(response(filmData));
  await tick();
  assert.equal($("#yy-film-name"), null);
  assert.deepEqual(calls.filter(c => c.url.startsWith("/api/search?")).map(c => c.url), ["/api/search?q=" + encodeURIComponent("演示剧集")]);
});

test("A 48-poster batch keeps the three-image queue through detail open and return", async t => {
  let observer;
  const items = Array.from({length:48}, (_, i) => ({...entries[0], title: "示例电影" + i, id: String(10 + i)}));
  const { $, w, all, openWall } = await setup(t, 1280, null,
    () => response({profile, items}), () => response({title:"示例电影0"}), win => {
      win.IntersectionObserver = class {
        constructor(cb, options) {
          this.cb = cb;
          this.targets = new Set();
          if (options?.root?.classList.contains("yy-scroll")) observer = this;
        }
        observe(img) { this.targets.add(img); }
        unobserve(img) { this.targets.delete(img); }
        disconnect() { this.targets.clear(); }
        enter() { this.cb([...this.targets].map(target => ({target, isIntersecting: true}))); }
      };
    });
  await openWall();
  assert.equal(observer.targets.size, 48);
  observer.enter();
  assert.equal(all(".yy-grid img[src]").length, 3);
  $(".yy-grid img").dispatchEvent(new w.Event("load"));
  assert.equal(all(".yy-grid img[src]").length, 4);
  $(".yy-grid img").click();
  await tick();
  assert.equal(observer.targets.size, 0);
  assert.equal(all(".yy-grid img[src]").length, 1);
  assert.equal($(".yy-detail img").getAttribute("src"), local);
  $(".yy-detail-back").click();
  assert.equal(observer.targets.size, 47);
  observer.enter();
  assert.equal(all(".yy-grid img[src]").length, 4);
  assert.equal(all(".yy-grid img.yy-ready").length, 1);
});

test("Unrated profiles use random nonrepeating batches and do not show scores or reasons", async t => {
  const items = Array.from({ length: 103 }, (_, i) => ({ ...entries[1], id: "x" + i, title: "第" + i + "部" }));
  const { $, all, openWall, calls } = await setup(t, 390, null, () => response({ profile: { ...profile, rated: 0 }, items }));
  await openWall();
  assert.ok($(".yy-modes button").disabled);
  assert.equal($(".yy-modes button:last-child").getAttribute("aria-pressed"), "true");
  assert.equal($(".yy-reason"), null);
  assert.equal($(".yy-rating"), null);
  const names = () => all(".yy-name").map(n => n.textContent);
  const batch1 = names();
  $(".yy-more").click();
  const batch2 = names();
  $(".yy-more").click();
  const batch3 = names();
  assert.deepEqual([batch1.length, batch2.length, batch3.length], [48,48,7]);
  assert.equal(new Set([...batch1,...batch2,...batch3]).size, 103);
  assert.equal(calls.filter(c => c.url.includes("/yingyu/wall")).length, 1);
});

test("Manual modes, explicit rating refresh, and a slow wall cannot overwrite charts", async t => {
  let resolveDelayed;
  const { $, all, openWall, calls } = await setup(t, 390, null,
    url => url.endsWith("?refresh=1") ? new Promise(resolve => { resolveDelayed = resolve; }) : response(wallData));
  await openWall();
  const names = () => all(".yy-name").map(el => el.textContent);
  const before = names();
  $(".yy-more").click();
  assert.notDeepEqual(names(), before);
  assert.equal($(".yy-reason"), null);
  $(".yy-modes button:first-child").click();
  assert.ok(all(".yy-reason").some(reason => reason.textContent.includes("契合度 96")));
  $(".yy-refresh").click();
  assert.equal(calls.at(-1).url, "/api/yingyu/wall?refresh=1");
  $(".yy-tabs button:last-child").click();
  await tick();
  resolveDelayed(response(wallData));
  await tick();
  assert.equal($(".yy-platform").value, "one");
  assert.equal($(".yy-reason"), null);
  assert.ok($(".yy-rank"));
});

const upload = async ({ w, $ }, text) => {
  const file = $(".yy-file");
  Object.defineProperty(file, "files", { value: [{ text: async () => text }], configurable: true });
  file.dispatchEvent(new w.Event("change"));
  await tick();
};
test("CSV preview, filtered payload, confirmed local import and deliberate clear", async t => {
  let imported = 0;
  const ui = await setup(t, 320, null, (url, init) => {
    if (url.endsWith("/ratings")) { imported = JSON.parse(init.body).items.length; return response({ imported }); }
    if (url.endsWith("/ratings/clear")) { imported = 0; return response({ cleared: true }); }
    return response({ items: entries, profile: { ...profile, status: imported ? "ready" : "unavailable", imported } });
  });
  const { $, w, calls, openWall } = ui;
  await openWall();
  const writes = () => calls.filter(c => c.url.includes("/ratings"));
  await upload(ui, '\ufeff片名,我的评分,豆瓣链接,年份,短评\r\n"风,声",4,https://movie.douban.com/subject/1234/,2022,"只有我看得到\n不上传"\r\n另一个片名 (2013),,,"",私密内容');
  assert.equal(writes().length, 0);
  assert.match($(".yy-import-prompt").textContent, /2 条已看.*1 条有个人评分/);
  $(".yy-import-prompt .primary").click();
  await tick();
  assert.equal(writes().length, 1);
  assert.equal(writes()[0].url, "/api/yingyu/ratings");
  assert.deepEqual(JSON.parse(writes()[0].init.body), { items: [
    { id: "1234", title: "风,声", year: 2022, rating: 4 },
    { id: "", title: "另一个片名", year: 2013, rating: null }
  ]});
  assert.ok(!JSON.stringify(w.sessionStorage).includes("风,声"));
  assert.match($(".yy-result").textContent, /已导入 2/);
  $(".yy-clear").click();
  $(".yy-import-prompt .text-link").click();
  assert.equal(writes().length, 1);
  $(".yy-clear").click();
  $(".yy-clear-confirm").click();
  await tick();
  assert.equal(writes().length, 2);
  assert.equal(writes()[1].url, "/api/yingyu/ratings/clear");
  assert.deepEqual(JSON.parse(writes()[1].init.body), {});
  assert.equal($(".yy-clear"), null);
});

test("Local JSON parser rejects malformed and oversized files and preserves only user stars", async t => {
  const ui = await setup(t, 390, null, url => url.endsWith("/ratings") ? response({ imported: 2 }) :
    response({ items: entries, profile: { ...profile, status: "empty" } }));
  await ui.openWall();
  await upload(ui, "bad csv");
  assert.match(ui.$(".yy-import-prompt").textContent, /未能读取/);
  await upload(ui, JSON.stringify(Array(10001).fill({ title: "演示", rating: 1 })));
  assert.match(ui.$(".yy-import-prompt").textContent, /10,000/);
  assert.equal(ui.calls.filter(c => c.init.method === "POST").length, 0);
  await upload(ui, JSON.stringify({ items: [
    { subject: { title: "短片", id: 10002, year: "2023" }, rating: { value: 5 }, remark: "私密" },
    { title: "片名", rating: 8.4, unrelated: "不发送" }
  ] }));
  ui.$(".yy-import-prompt .primary").click();
  await tick();
  assert.deepEqual(JSON.parse(ui.calls.find(c => c.init.method === "POST").init.body).items, [
    { id: "10002", title: "短片", rating: 5, year: 2023 }, { id: "", title: "片名", rating: null, year: null }
  ]);
});

test("Sync polling keeps the grid stable between first available scores and completion", async t => {
  const frames = [
    { ...profile, status: "loading", syncing: true, watched: 0, rated: 0, matched: 0 },
    { ...profile, syncing: true, partial: true, watched: 20 },
    { ...profile, syncing: true, partial: true, watched: 52 },
    { ...profile, syncing: false, partial: false, watched: 73 }
  ];
  const { w, $, calls, openWall } = await setup(t, 390, null, () =>
    response({ items: entries, profile: frames.shift() }));
  let next;
  const timeout = w.setTimeout.bind(w);
  w.setTimeout = (fn, ms, ...args) => {
    if (ms === 15000) { next = fn; return 0; }
    return timeout(fn, ms, ...args);
  };
  const poll = async () => {
    const callback = next;
    next = null;
    assert.equal(typeof callback, "function");
    callback();
    await tick();
  };
  await openWall();
  assert.equal($(".yy-reason"), null);
  const first = $(".yy-card");
  await poll();
  assert.equal($(".yy-card"), first);
  assert.match($(".yy-sync").textContent, /仍在同步.*已同步的评分推荐/);
  assert.equal($(".yy-reason"), null);
  assert.equal($(".yy-modes button:first-child").disabled, false);
  assert.equal($(".yy-partial"), null);
  $(".yy-modes button:first-child").click();
  assert.ok($(".yy-reason"));
  pickFacet(w, $, ".yy-region", "日本");
  const scored = $(".yy-card");
  const smartHistoryBefore = w.localStorage.getItem("pi.yingyu.recent-smart-posters");
  $(".yy-scroll").scrollTop = 188;
  await poll();
  assert.equal(scored, $(".yy-card"));
  assert.match($(".yy-intro").textContent, /已看 52/);
  assert.equal($(".yy-scroll").scrollTop, 188);
  await poll();
  assert.equal(scored, $(".yy-card"));
  assert.equal($(".yy-scroll").scrollTop, 188);
  assert.match($(".yy-intro").textContent, /已看 73/);
  assert.equal($(".yy-region").value, "日本");
  assert.equal($(".yy-sync"), null);
  assert.equal(next, null);
  assert.equal(w.localStorage.getItem("pi.yingyu.recent-smart-posters"), smartHistoryBefore);
  assert.equal(calls.filter(c => c.url === "/api/yingyu/wall").length, 4);
  assert.ok(!calls.some(c => c.url.includes("?refresh=1")));
});

test("Completed partial history is labelled, offers import and never invents personalized scores", async t => {
  const { $, openWall } = await setup(t, 390, null, () =>
    response({ items: entries, profile: { ...profile, syncing: false, partial: true } }));
  await openWall();
  assert.match($(".yy-partial").textContent, /部分公开已看或上次缓存/);
  assert.ok($(".yy-import"));
  $(".yy-modes button:first-child").click();
  assert.ok($(".yy-reason"));
  assert.equal($(".yy-sync"), null);
});

test("Smart batches mix genres and regions across nearby scores without duplicates", async t => {
  const items = Array.from({length:120}, (_,i) => ({
    ...entries[i % 2], id: "film" + i, title: "示例" + i + "集",
    score: i % 2 ? 96 : 93
  }));
  const { $, all, openWall } = await setup(t, 390, null, () => response({profile,items}), null,
    window => { window.Math.random = () => 0.5; });
  await openWall();
  $(".yy-modes button:first-child").click();
  const names = () => all(".yy-name").map(el => el.textContent);
  const first = names();
  assert.equal(new Set(all(".yy-reason").slice(0,5).map(el => el.textContent)).size, 2);
  $(".yy-more").click();
  const second = names();
  $(".yy-more").click();
  assert.deepEqual([first.length, second.length, names().length], [48,48,24]);
  assert.equal(new Set([...first,...second,...names()]).size, 120);
});

test("Each new poster-wall opening uses the full random pool and excludes the previous batch", async t => {
  const items = Array.from({ length: 240 }, (_, i) => ({
    ...entries[0], id: String(1000 + i), title: "全量候选" + i,
    score: i < 180 ? 99 : 1
  }));
  // A fixed shuffle makes overlap checks independent of chance.
  const fixedRandom = w => { w.Math.random = () => 0; };
  const init = onWindow => setup(t, 390, null, () => response({ profile, items }), null, onWindow);
  const { $, all, openWall, w } = await init(fixedRandom);
  const names = () => all(".yy-name").map(el => el.textContent);
  await openWall();
  assert.equal($(".yy-modes button:last-child").getAttribute("aria-pressed"), "true");
  const first = names();
  assert.equal(first.length, 48);

  $(".yy-tabs button:last-child").click();
  await tick();
  $(".yy-tabs button:first-child").click();
  await tick();
  assert.deepEqual(names(), first);

  $(".yy-head .icon-close").click();
  await openWall();
  const second = names();
  assert.equal(second.length, 48);
  assert.equal(new Set([...first, ...second]).size, 96);

  // A reload still excludes the saved previous page and keeps all candidates.
  const reloaded = await init(window => {
    window.Math.random = () => 0.999999;
    const [latest] = JSON.parse(w.localStorage.getItem("pi.yingyu.recent-posters"));
    assert.equal(latest.length, 48);
    // An older install stored only the previous batch.
    window.localStorage.setItem("pi.yingyu.last-posters", JSON.stringify(latest));
  });
  await reloaded.openWall();
  const third = reloaded.all(".yy-name").map(el => el.textContent);
  assert.equal(third.length, 48);
  assert.equal(new Set([...second, ...third]).size, 96);

  const fullPool = [...third];
  for (let batch = 0; batch < 4; batch++) {
    reloaded.$(".yy-more").click();
    fullPool.push(...reloaded.all(".yy-name").map(el => el.textContent));
  }
  assert.equal(new Set(fullPool).size, 240);
  assert.ok(fullPool.slice(0, 192).includes("全量候选239"));
  reloaded.$(".yy-modes button:first-child").click();
  assert.equal(reloaded.$(".yy-modes button:first-child").getAttribute("aria-pressed"), "true");
  reloaded.$(".yy-head .icon-close").click();
  await reloaded.openWall();
  assert.equal(reloaded.$(".yy-modes button:first-child").getAttribute("aria-pressed"), "true");
});

test("A narrow filter keeps as many posters as possible and changes identical ordering", async t => {
  const items = Array.from({ length: 70 }, (_, i) => ({
    ...entries[0], id: String(3000 + i), title: "筛选候选" + i, year: i < 2 ? 2012 : 2013
  }));
  const { $, all, w, openWall } = await setup(t, 390, null, () => response({ profile, items }), null,
    window => { window.Math.random = () => 0.999999; });
  const names = () => all(".yy-name").map(el => el.textContent);
  const reopen = async () => { $(".yy-head .icon-close").click(); await openWall(); };
  await openWall();
  const first = names();
  await reopen();
  assert.equal(new Set([...first, ...names()]).size, 70);
  pickFacet(w, $, ".yy-year", "2012");
  const small = names();
  assert.equal(small.length, 2);
  await reopen();
  assert.equal($(".yy-year").value, "2012");
  assert.deepEqual(names(), [...small].reverse());
});

test("Smart mode draws beyond the old 180-title band and retains filters and four-batch history", async t => {
  const items = Array.from({ length: 366 }, (_, i) => ({
    ...entries[0], id: String(4000 + i), title: "口味候选" + i,
    regions: [i < 360 ? "日本" : "美国"], score: i < 180 ? 94 : 47
  }));
  const seedRandom = window => {
    let state = 90210;
    window.Math.random = () => {
      state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
      return state / 2 ** 32;
    };
  };
  const { $, all, w, openWall } = await setup(t, 390, null, () => response({ profile, items }), null, seedRandom);
  const names = () => all(".yy-name").map(el => Number(el.textContent.slice("口味候选".length)));
  const smart = () => $(".yy-modes button:first-child").click();
  const next = () => $(".yy-more").click();
  await openWall();
  pickFacet(w, $, ".yy-region", "日本");
  smart();
  const first = names();
  const highMatches = first.filter(i => i < 180).length;
  assert.ok(highMatches >= 32 && highMatches < 48, "Favor high matches while sampling from outside the old band");
  next();
  const second = names();
  next();
  const third = names();

  $(".yy-modes button:last-child").click();
  smart();
  const fourth = names();
  $(".yy-head .icon-close").click();
  await openWall();
  assert.equal($(".yy-modes button:first-child").getAttribute("aria-pressed"), "true");
  const fifth = names();
  assert.equal($(".yy-region").value, "日本");
  const combined = [...first, ...second, ...third, ...fourth, ...fifth];
  assert.equal(combined.length, 5 * 48);
  assert.equal(new Set(combined).size, combined.length);
  assert.ok(combined.every(i => i < 360));
  const saved = JSON.parse(w.localStorage.getItem("pi.yingyu.recent-smart-posters"));
  assert.equal(saved.length, 4);
  assert.deepEqual(saved[0], fifth.map(i => "douban:" + (4000 + i)));

  $(".yy-tabs button:last-child").click();
  await tick();
  $(".yy-tabs button:first-child").click();
  await tick();
  assert.deepEqual(names(), fifth);
  assert.deepEqual(JSON.parse(w.localStorage.getItem("pi.yingyu.recent-smart-posters")), saved);
});

test("Smart mode prioritizes the last smart page after an intervening random page", async t => {
  const items = Array.from({ length: 96 }, (_, i) => ({
    ...entries[0], id: String(6000 + i), title: "换批候选" + i, year: i < 2 ? 2012 : 2013
  }));
  const { $, all, w, openWall } = await setup(t, 390, null, () => response({ profile, items }), null,
    window => { window.Math.random = () => 0.5; });
  const names = () => all(".yy-name").map(el => el.textContent);
  await openWall();
  $(".yy-modes button:first-child").click();
  const first = names();
  $(".yy-modes button:last-child").click();
  $(".yy-modes button:first-child").click();
  assert.equal(new Set([...first, ...names()]).size, 96);

  pickFacet(w, $, ".yy-year", "2012");
  const narrow = names();
  assert.equal($(".yy-more").disabled, false);
  $(".yy-more").click();
  assert.equal($(".yy-year").value, "2012");
  assert.deepEqual(names(), [...narrow].reverse());
});

const wallPrefsKey = "pi.yingyu.wall-preferences";
for (const mode of ["smart", "random"]) test("Poster preferences and recent batches survive close and page reload in " + mode, async t => {
  const selected = { kind: "movie", region: "日本", year: "d2010", genre: "喜剧" };
  const matching = { ...entries[2], regions: ["日本"] };
  const items = Array.from({ length: 260 }, (_, i) => ({
    ...matching, id: String(10000 + i), title: "筛选匹配" + i
  }));
  const offFilter = [
    { kind: "tv" }, { regions: ["美国"] }, { year: 2021 }, { genres: ["动画"] }
  ].map((field, i) => ({ ...matching, ...field, id: String(20000 + i), title: "筛选之外" + i }));
  const setupWall = onWindow => setup(t, 390, null, () => response({ profile, items: [...items, ...offFilter] }),
    null, window => { window.Math.random = () => 0.5; onWindow?.(window); });
  const ui = await setupWall();
  await ui.openWall();
  ui.$(".yy-modes button:first-child").click();
  if (mode === "random") ui.$(".yy-modes button:last-child").click();
  for (const [id, value] of Object.entries(selected)) pickFacet(ui.w, ui.$, ".yy-" + id, value);

  function readBatch(view) {
    assert.equal(view.$(".yy-modes .active").textContent, mode === "smart" ? "智能推荐" : "随机探索");
    for (const [id, value] of Object.entries(selected)) assert.equal(view.$(".yy-facets .yy-" + id).value, value);
    const names = view.all(".yy-name").map(el => el.textContent);
    assert.equal(names.length, 48);
    assert.ok(names.every(name => name.startsWith("筛选匹配")));
    return names;
  }
  const first = readBatch(ui);
  ui.$(".yy-head .icon-close").click();
  await ui.openWall();
  const second = readBatch(ui);
  const reloaded = await setupWall(window => {
    for (const [key, value] of Object.entries(ui.w.localStorage)) {
      if (key.startsWith("pi.yingyu.")) window.localStorage.setItem(key, value);
    }
  });
  await reloaded.openWall();
  const third = readBatch(reloaded);
  assert.equal(new Set([...first, ...second, ...third]).size, 144);
  assert.deepEqual(JSON.parse(reloaded.w.localStorage.getItem(wallPrefsKey)), { mode, facets: selected });
});

test("Temporary score and filter gaps preserve preferences until explicitly changed or cleared", async t => {
  const japan = entries[2];
  const usa = { ...japan, id: "456789", title: "其他地区", regions: ["美国"] };
  const stored = { mode: "smart", facets: { kind: "movie", region: "日本", year: "2011", genre: "喜剧" } };
  let data = { profile: { ...profile, status: "unavailable" }, items: [usa] };
  const { $, w, openWall } = await setup(t, 390, null, () => response(data), null,
    window => { window.localStorage.setItem(wallPrefsKey, JSON.stringify(stored)); });
  const prefs = () => JSON.parse(w.localStorage.getItem(wallPrefsKey));
  await openWall();
  assert.equal($(".yy-modes .active").textContent, "随机探索");
  assert.equal($(".yy-modes button:first-child").disabled, true);
  assert.equal($(".yy-region").value, "日本");
  assert.match($(".yy-summary").textContent, /没有符合条件/);
  pickFacet(w, $, ".yy-year", "d2010");
  assert.deepEqual(prefs(), { mode: "smart", facets: { ...stored.facets, year: "d2010" } });

  data = { profile, items: [japan, usa] };
  $(".yy-refresh").click();
  await tick();
  assert.equal($(".yy-modes .active").textContent, "智能推荐");
  assert.equal($(".yy-name").textContent, filmData.title);

  data = { profile: { ...profile, status: "unavailable" }, items: [usa] };
  $(".yy-refresh").click();
  await tick();
  $(".yy-modes button:last-child").click();
  assert.equal(prefs().mode, "random");
  $(".yy-reset").click();
  assert.deepEqual(prefs(), { mode: "random", facets: {} });
  data = { profile, items: [japan, usa] };
  $(".yy-head .icon-close").click();
  await openWall();
  assert.equal($(".yy-modes .active").textContent, "随机探索");
  assert.ok(Object.keys(stored.facets).every(id => $(".yy-facets .yy-" + id).value === ""));
});

test("Poster preferences still work within the page with browser storage unavailable", async t => {
  const { $, w, openWall } = await setup(t, 390, null, () => response(wallData), null, window => {
    Object.defineProperty(window, "localStorage", { get() { throw new Error("disabled"); } });
  });
  await openWall();
  $(".yy-modes button:first-child").click();
  pickFacet(w, $, ".yy-year", "2011");
  $(".yy-head .icon-close").click();
  await openWall();
  assert.equal($(".yy-modes .active").textContent, "智能推荐");
  assert.equal($(".yy-year").value, "2011");
  assert.equal($(".yy-name").textContent, filmData.title);
});
