
/* 映屿 · discovery and local ratings, with an explicit hand-off to Cue’s native search. */
;(() => {
  "use strict";
  const dock = document.querySelector("#dock-wrap .dock-actions");
  const form = document.getElementById("search-form");
  const input = document.getElementById("search-input");
  if (!dock || !form || !input || document.getElementById("yy-panel")) return;

  function node(tag, cls, label) {
    const element = document.createElement(tag);
    if (cls) element.className = cls;
    if (label != null) element.textContent = label;
    return element;
  }
  function button(cls, label, action) {
    const btn = node("button", cls, label);
    btn.type = "button";
    btn.addEventListener("click", action);
    return btn;
  }
  function chart() {
    const icon = node("span", "yy-chart");
    icon.setAttribute("aria-hidden", "true");
    icon.append(node("i"), node("i"), node("i"));
    return icon;
  }
  function clean(value, limit) {
    if (typeof value !== "string" || /magnet\s*(?::|%3a)|btih|https?:|(?:token|cookie|password)\s*[:=]/i.test(value)) return "";
    return Array.from(value.replace(/[\u0000-\u001f\u202a-\u202e\u2066-\u2069]/g, " ").trim()).slice(0, limit).join("");
  }
  function poster(value) {
    if (typeof value !== "string" || value.length > 280) return "";
    const internal = /^\/api\/yingyu\/poster\/[a-f0-9]{32}$/;
    const tmdb = /^https:\/\/image\.tmdb\.org\/t\/p\/(?:w\d{2,4}|original)\/[\w-]+\.(?:jpe?g|png|webp)$/;
    const douban = /^https:\/\/img\d{1,2}\.doubanio\.com\/view\/photo\/(?:[\w-]+\/){1,3}[\w-]+\.(?:jpe?g|png|webp)$/;
    return internal.test(value) || tmdb.test(value) || douban.test(value) ? value : "";
  }
  function normalize(data, catalog) {
    const key = catalog ? "platforms" : "items";
    if (!Array.isArray(data?.[key])) throw new Error();
    const safe = { updated_at: Number.isFinite(data.updated_at) ? data.updated_at : null, [key]: [] };
    const ids = new Set();
    for (const value of data[key]) {
      if (catalog) {
        const id = String(value?.id ?? "");
        const name = clean(value?.name, 48);
        if (!id || !name || ids.has(id) || !/^[\w:.-]{1,100}$/.test(id)) continue;
        ids.add(id);
        safe.platforms.push({ id, name });
      } else {
        const title = clean(value?.title, 100);
        if (!title || !["movie", "tv"].includes(value.kind)) continue;
        safe.items.push({
          title, kind: value.kind, poster: poster(value.poster),
          year: /^\d{4}$/.test(String(value.year)) ? String(value.year) : "",
          rank: Number.isInteger(value.rank) && value.rank > 0 ? value.rank : safe.items.length + 1
        });
      }
    }
    if (catalog && !safe.platforms.length) throw new Error();
    if (!catalog) safe.items.sort((a, b) => a.rank - b.rank);
    return safe;
  }

  // Only public chart fields are bundled. A lost WAN connection cannot erase
  // the current list, or leave first-time visitors to another platform stranded.
  const bundled = /* CUE_PUBLIC_BOARDS */ null;
  const memory = new Map();
  const cacheKey = path => "cue.yingyu.v2:" + path;
  const feedKey = id => "feed?platform=" + encodeURIComponent(id);
  let authLost = false;
  function cached(path) {
    if (authLost) return null;
    try {
      const entry = memory.get(path) || JSON.parse(sessionStorage.getItem(cacheKey(path)) || "null");
      if (!entry || !Number.isFinite(entry.at)) return null;
      const age = Date.now() - entry.at;
      if (age > 86400000 || age < 0) return null;
      const value = normalize(entry.value, path === "catalog");
      if (value.items && !value.items.length) return null;
      return { value, fresh: !entry.preview && age < 600000 };
    } catch { return null; }
  }
  function storeList(path, value, preview = false) {
    const entry = { at: Date.now(), value, preview };
    memory.set(path, entry);
    try { sessionStorage.setItem(cacheKey(path), JSON.stringify(entry)); } catch { /* memory only */ }
  }
  function backup(path) {
    if (authLost) return null;
    const prior = cached(path);
    if (prior) return prior;
    if (!bundled) return null;
    const data = path === "catalog" ? bundled : bundled.feeds[path.slice("feed?platform=".length)];
    if (!data) return null;
    try { return { value: normalize(data, path === "catalog"), fresh: false, packaged: true }; }
    catch { return null; }
  }
  function receiveCatalog(catalog, feeds) {
    if (!feeds || typeof feeds !== "object") return;
    for (const { id } of catalog.platforms) {
      if (!Object.hasOwn(feeds, id)) continue;
      try {
        const value = normalize(feeds[id], false);
        if (!value.items.length) continue;
        const path = feedKey(id);
        const prior = cached(path);
        if (!prior || prior.value.updated_at < value.updated_at) {
          // A subsequent feed read still checks freshness at the source.
          storeList(path, value, true);
        }
      } catch { /* Isolate invalid entries to a single platform. */ }
    }
  }
  async function fetchList(path, force, ctrl) {
    const saved = backup(path);
    if (saved?.fresh && !force) return { value: saved.value };
    // A catalog timeout must never cancel the next feed request.
    const request = new AbortController();
    const cancel = () => request.abort();
    ctrl.signal.addEventListener("abort", cancel, { once: true });
    const timeout = setTimeout(cancel, 10000);
    try {
      const res = await fetch("/api/yingyu/" + path, {
        method: "GET", credentials: "same-origin", mode: "same-origin", redirect: "error",
        headers: { Accept: "application/json", "X-Cue-Request": "1" },
        signal: request.signal, priority: "high", cache: "no-store"
      });
      if (res.status === 401 || res.status === 403) throw new Error("auth");
      if (!res.ok) throw new Error("network");
      const raw = await res.json();
      if (ctrl !== active || request.signal.aborted) throw new Error("cancelled");
      const value = normalize(raw, path === "catalog");
      if (value.items && !value.items.length && saved) throw new Error("empty");
      authLost = false;
      if (path === "catalog") receiveCatalog(value, raw.feeds);
      storeList(path, value);
      return { value };
    } catch (e) {
      if (ctrl !== active || ctrl.signal.aborted) throw e;
      if (e.message === "auth") {
        authLost = true;
        for (const path of ["catalog", ...Array.from(platform.options, o => feedKey(o.value))]) {
          try { sessionStorage.removeItem(cacheKey(path)); } catch { /* memory only */ }
        }
        memory.clear();
        throw e;
      }
      if (saved) return { value: saved.value, stale: true, packaged: saved.packaged };
      throw e;
    } finally {
      clearTimeout(timeout);
      ctrl.signal.removeEventListener("abort", cancel);
    }
  }

  const open = button("dock-link yy-open", "映屿", () => show("wall"));
  open.prepend(chart());
  open.setAttribute("aria-haspopup", "dialog");
  open.addEventListener("keydown", e => e.stopPropagation());
  dock.prepend(open);
  const panel = node("dialog");
  panel.id = "yy-panel";
  panel.setAttribute("aria-labelledby", "yy-title");
  const head = node("div", "yy-head");
  const title = node("h2", "dialog-title", "映屿");
  title.id = "yy-title";
  const update = node("time", "yy-time num");
  const tabs = node("div", "yy-tabs");
  tabs.setAttribute("role", "group");
  tabs.setAttribute("aria-label", "映屿视图");
  const wallTab = button("", "海报墙", () => show("wall"));
  const chartTab = button("", "平台热榜", () => show("charts"));
  tabs.append(wallTab, chartTab);
  const reload = button("text-link yy-refresh", "刷新", () => page === "wall" ? loadWall(true) : load(true));
  const close = button("icon-close", "×", () => panel.close());
  close.setAttribute("aria-label", "关闭映屿");
  head.append(chart(), title, tabs, reload, close);
  const scroll = node("div", "yy-scroll");
  const wall = node("section", "yy-wall");
  const profileBox = node("div", "yy-profile");
  const result = node("p", "yy-result");
  result.setAttribute("role", "status");
  result.hidden = true;
  const wallActions = node("div", "yy-wall-actions");
  const modes = node("div", "segmented yy-modes");
  const smart = button("", "智能推荐", () => chooseMode("smart"));
  const random = button("", "随机探索", () => chooseMode("random"));
  modes.append(smart, random);
  const more = button("text-link yy-more", "换一批 ↻", () => drawBatch(true));
  wallActions.append(modes, more);
  const facets = node("div", "yy-facets");
  const facetInputs = {};
  for (const [id, label] of Object.entries({kind: "分类", region: "地区", year: "年份", genre: "影片类型"})) {
    const select = node("select", "yy-" + id);
    select.setAttribute("aria-label", label);
    select.addEventListener("change", () => {
      wallPreferences.facets[id] = select.value;
      saveWallPreferences();
      drawBatch();
    });
    const wrap = node("label");
    wrap.append(node("span", "", label), select);
    facets.append(wrap);
    facetInputs[id] = select;
  }
  const reset = button("text-link yy-reset", "清空筛选", () => {
    wallPreferences.facets = {};
    for (const select of Object.values(facetInputs)) select.value = "";
    saveWallPreferences();
    drawBatch();
  });
  wall.append(profileBox, result, wallActions, facets);
  const tools = node("div", "yy-tools");
  const platform = node("select", "yy-platform");
  platform.setAttribute("aria-label", "选择榜单平台");
  const filters = node("div", "segmented yy-filter");
  filters.setAttribute("role", "group");
  filters.setAttribute("aria-label", "筛选电影或剧集");
  const types = { all: "全部", movie: "电影", tv: "剧集" };
  let kind = "all";
  for (const [id, text] of Object.entries(types)) {
    const btn = button("", text, () => { kind = id; render(); });
    btn.dataset.kind = id;
    filters.append(btn);
  }
  tools.append(platform, filters);
  const summary = node("p", "yy-summary");
  summary.setAttribute("role", "status");
  const grid = node("div", "yy-grid");
  const details = node("div", "yy-grid-info");
  details.append(summary, reset, update);
  scroll.append(wall, tools, details, grid);
  const film = node("section", "yy-detail");
  film.hidden = true;
  const filmHead = node("div", "yy-detail-head");
  const goBack = button("text-link yy-detail-back", "", () => leaveDetail());
  const filmSearch = button("primary yy-detail-search", "搜片源", () => {
    if (viewing) search(viewing.item, viewing.trigger);
  });
  const filmClose = button("icon-close", "×", () => panel.close());
  filmClose.setAttribute("aria-label", "关闭映屿");
  filmHead.append(goBack, filmSearch, filmClose);
  const filmScroll = node("div", "yy-detail-scroll");
  filmScroll.tabIndex = 0;
  filmScroll.setAttribute("role", "region");
  filmScroll.setAttribute("aria-label", "影片资料");
  const filmBody = node("article", "yy-detail-body");
  filmScroll.append(filmBody);
  film.append(filmHead, filmScroll);
  panel.append(head, scroll, film);
  document.body.append(panel);

  let active = null;
  let feed = null;
  let stale = false;
  let page = "wall";
  const batchSize = 48;
  const preferencesStorageKey = "pi.yingyu.wall-preferences";
  const posterStorageKey = "pi.yingyu.recent-posters";
  const smartStorageKey = "pi.yingyu.recent-smart-posters";
  const historyLimit = 4;
  let wallPreferences = { mode: "random", facets: {} };
  let posterHistory = [], smartHistory = [];
  let wallData = null, pollTimer, order = [], offset = 0, mode = "random";
  let writing = false;
  const positions = { wall: 0, charts: 0 };
  let resume = false;
  let viewing = null, returnTo = null;
  platform.addEventListener("change", () => { positions.charts = 0; load(false); });
  panel.addEventListener("keydown", e => {
    e.stopPropagation();
    if (viewing && e.key === "Escape") {
      e.preventDefault();
      leaveDetail();
    }
  });
  panel.addEventListener("cancel", e => {
    if (viewing) { e.preventDefault(); leaveDetail(); }
  });
  let backdrop = false;
  panel.addEventListener("pointerdown", e => { backdrop = e.target === panel; });
  panel.addEventListener("click", e => {
    if (backdrop && e.target === panel) panel.close();
    backdrop = false;
  });
  panel.addEventListener("close", () => {
    if (panel.open) return;
    leaveDetail(false);
    clearImages();
    clearTimeout(pollTimer);
    active?.abort();
    active = null;
  });

  function show(next, returning = false) {
    if (panel.open && page === next) return;
    const fresh = !panel.open && !returning;
    if (fresh) {
      restoreWallPreferences();
      order = [];
      positions.wall = 0;
    }
    leaveDetail(false);
    if (!returning) { searched = ""; returnTo = null; }
    if (panel.open) positions[page] = scroll.scrollTop;
    clearTimeout(pollTimer);
    active?.abort();
    active = null;
    page = next;
    const isWall = page === "wall";
    wall.hidden = !isWall;
    tools.hidden = isWall;
    wallTab.setAttribute("aria-pressed", String(isWall));
    chartTab.setAttribute("aria-pressed", String(!isWall));
    if (!returning) reset.hidden = true;
    reload.title = isWall ? "刷新海报墙与豆瓣已看" : "刷新平台热榜";
    if (!panel.open) panel.showModal();
    if (returning) {
      trackImages();
      scroll.scrollTop = positions[page];
      if (isWall) scheduleRefresh();
      const to = returnTo;
      returnTo = null;
      if (to?.detail) openDetail(to.detail.item, to.trigger, to.detail.info, to.top);
      else to?.trigger?.focus({ preventScroll: true });
      return;
    }
    resume = true;
    if (isWall && !fresh && wallData && order.length) {
      renderBatch();
      scheduleRefresh();
    } else if (isWall) loadWall(false);
    else load(false);
  }
  // The native drawer is rebuilt for search results and changes in quality.
  const drawer = document.getElementById("drawer-content");
  let searched = "";
  if (drawer) new MutationObserver(() => {
    if (!searched) return;
    const line = drawer.querySelector(".drawer-head-left");
    if (!line || !line.querySelector("#drawer-title")?.textContent.includes("“" + searched + "”")) {
      searched = "";
      return;
    }
    if (!line.querySelector(".yy-back")) line.prepend(button("drawer-back-btn yy-back", "‹ 返回映屿", () => {
      searched = "";
      drawer.querySelector('[data-action="close-drawer"]')?.click();
      show(page, true);
    }));
  }).observe(drawer, { childList: true });
  function search(item, trigger) {
    // No direct search/download API, no automatic selection or task submission.
    if (!panel.open) return;
    returnTo = { trigger, detail: viewing, top: filmScroll.scrollTop };
    if (viewing) leaveDetail(false);
    else positions[page] = scroll.scrollTop;
    searched = item.title;
    panel.close();
    input.value = item.title;
    input.dispatchEvent(new Event("input", { bubbles: true }));
    if (typeof form.requestSubmit === "function") form.requestSubmit();
    else form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  }
  // Avoid a burst of requests for every image in a long chart. Offscreen
  // cards keep their title placeholder and are not fetched until scrolled to.
  const artwork = new WeakMap();
  const waiting = new Set();
  const inflight = new Set();
  const observer = typeof IntersectionObserver === "function" ? new IntersectionObserver(entries => {
    for (const entry of entries) {
      const img = entry.target;
      if (!entry.isIntersecting || !img.isConnected) { waiting.delete(img); continue; }
      if (!img.hasAttribute("src")) waiting.add(img);
    }
    pumpImages();
  }, { root: scroll, rootMargin: "80px 0px" }) : null;
  function pumpImages() {
    if (!panel.open || viewing) return;
    for (const img of waiting) {
      if (inflight.size >= 3) return;
      waiting.delete(img);
      if (!img.isConnected || img.hasAttribute("src")) continue;
      observer.unobserve(img);
      inflight.add(img);
      img.src = artwork.get(img);
    }
  }
  function clearImages() {
    observer?.disconnect();
    waiting.clear();
    for (const img of inflight) img.removeAttribute("src");
    inflight.clear();
  }
  function trackImages() {
    if (!observer) return;
    for (const img of grid.querySelectorAll("img:not([src])")) {
      if (artwork.has(img)) observer.observe(img);
    }
  }
  function card(item, wallItem = false) {
    const wrapper = node("article", "yy-card");
    const btn = button("yy-view", "", () => openDetail(item, btn));
    btn.setAttribute("aria-label", "查看《" + item.title + "》" + (item.year || "") + types[item.kind] + "详情");
    const quick = button("yy-search", "搜片源", () => search(item, quick));
    quick.setAttribute("aria-label", "搜索《" + item.title + "》片源");
    const image = node("span", "yy-poster");

    const fallback = node("span", "yy-fallback", item.title);
    fallback.setAttribute("aria-hidden", "true");
    image.append(fallback);
    if (item.poster) {
      const img = node("img");
      img.loading = observer ? "eager" : "lazy";
      img.fetchPriority = "low";
      img.decoding = "async";
      img.setAttribute("referrerpolicy", "no-referrer");
      img.alt = "";
      img.addEventListener("error", () => {
        if (!img.hasAttribute("src")) return;
        inflight.delete(img);
        if (observer && !img.dataset.retry && img.isConnected) {
          img.dataset.retry = "1";
          img.removeAttribute("src");
          setTimeout(() => {
            if (img.isConnected && panel.open && !img.hasAttribute("src")) observer.observe(img);
          }, 16000);
        } else img.remove();
        pumpImages();
      });
      img.addEventListener("load", () => {
        img.classList.add("yy-ready");
        inflight.delete(img);
        pumpImages();
      }, { once: true });
      if (observer) {
        artwork.set(img, item.poster);
        observer.observe(img);
      } else img.src = item.poster;
      image.append(img);
    }
    if (!wallItem) {
      const rank = node("span", "yy-rank num", String(item.rank).padStart(2, "0"));
      if (item.rank <= 3) rank.classList.add("yy-leading");
      image.append(rank);
    } else if (item.rating != null) {
      const rating = node("span", "yy-rank yy-rating num", "★ " + item.rating.toFixed(1));
      rating.title = "影片评分，满分 10 分";
      image.append(rating);
    }
    btn.append(image, node("span", "yy-name", item.title),
      node("span", "yy-meta", [item.year, types[item.kind], item.genres?.[0]].filter(Boolean).join(" · ")));
    if (wallItem && mode === "smart" && item.score != null) {
      const why = node("span", "yy-reason");
      why.append(node("b", "num", "契合度 " + Math.round(item.score)));
      if (item.reason) {
        why.append(document.createTextNode(" · " + item.reason));
        why.title = item.reason;
      }
      btn.append(why);
    }
    const shortcuts = node("div", "yy-shortcuts");
    shortcuts.append(quick);
    wrapper.append(btn, shortcuts);
    return wrapper;
  }
  let checked = false;
  let renderedKey = "";
  function render() {
    for (const btn of filters.children) {
      const selected = btn.dataset.kind === kind;
      btn.classList.toggle("active", selected);
      btn.setAttribute("aria-pressed", String(selected));
    }
    if (!feed) return;
    const items = feed.items.filter(item => kind === "all" || item.kind === kind);
    const date = new Date(feed.updated_at * 1000);
    update.textContent = feed.updated_at > 0 && Number.isFinite(date.getTime()) ?
      date.toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }) + " 更新" : "";
    summary.classList.toggle("yy-warning", stale);
    const label = stale ? "暂时无法更新，显示缓存榜单。 " : !checked ? "正在核对更新 · " : "";
    summary.textContent = label +
      (items.length ? "共 " + items.length + " 部 · 点击海报查看详情" : "当前榜单暂无" + (kind === "all" ? "内容" : types[kind]) + "，可切换平台或类型。");
    const nextKey = JSON.stringify([platform.value, kind, items]);
    if (nextKey === renderedKey && grid.childElementCount === items.length) {
      trackImages();
      return;
    }
    renderedKey = nextKey;
    clearImages();
    grid.replaceChildren(...items.map(item => card(item)));
    scroll.scrollTop = resume ? positions.charts : 0;
    resume = false;
  }
  function setOptions(platforms) {
    const selected = platform.value;
    if (platforms.length === platform.options.length &&
        platforms.every(({ id, name }, i) => platform.options[i].value === id && platform.options[i].text === name)) return;
    platform.replaceChildren(...platforms.map(p => new Option(p.name, p.id)));
    if (platforms.some(p => p.id === selected)) platform.value = selected;
  }
  function provisional() {
    const saved = platform.value && backup(feedKey(platform.value));
    if (saved) {
      checked = saved.fresh;
      stale = false;
      feed = saved.value;
      render();
      return;
    }
    feed = null;
    renderedKey = "";
    clearImages();
    grid.replaceChildren();
    update.textContent = "";
    summary.classList.remove("yy-warning");
    summary.textContent = "正在读取榜单…";
    render();
  }
  async function load(force) {
    active?.abort();
    const ctrl = new AbortController();
    active = ctrl;
    reload.disabled = true;
    try {
      const saved = backup("catalog");
      if (saved) setOptions(saved.value.platforms);
      provisional();
      const catalog = await fetchList("catalog", force, ctrl);
      if (active !== ctrl) return;
      setOptions(catalog.value.platforms);
      provisional();
      const result = await fetchList(feedKey(platform.value), force, ctrl);
      if (active !== ctrl) return;
      feed = result.value;
      checked = true;
      stale = !!result.stale;
      render();
    } catch (e) {
      if (active !== ctrl) return;
      if (feed && e.message !== "auth") {
        stale = true;
        render();
        return;
      }
      feed = null;
      renderedKey = "";
      clearImages();
      grid.replaceChildren();
      update.textContent = "";
      summary.classList.add("yy-warning");
      summary.textContent = e.message === "auth" ? "登录已失效，请刷新页面后登录。" : "暂时无法读取榜单，请点击刷新重试。";
    } finally {
      if (active === ctrl) reload.disabled = false;
    }
  }

  const number = n => Number.isInteger(n) && n >= 0 ? n : 0;
  const fields = source => Array.isArray(source) ? [...new Set(source.map(v => clean(v, 40)).filter(Boolean))] : [];
  const ratingSites = [
    ["豆瓣", /^https:\/\/movie\.douban\.com\/subject\/[1-9]\d{0,11}\/?$/],
    ["TMDB", /^https:\/\/www\.themoviedb\.org\/(?:movie|tv)\/[1-9]\d{0,11}\/?$/],
    ["IMDb", /^https:\/\/www\.imdb\.com\/title\/tt\d{7,12}\/?$/]
  ];
  function filmInfo(item, data = {}) {
    const ratings = Array.isArray(data.ratings) ? data.ratings : [];
    const links = Array.isArray(data.links) ? data.links : [];
    const values = (source, fallback = []) => {
      const result = fields(source);
      return result.length ? result : fallback;
    };
    return {
      title: clean(data.title, 120) || item.title,
      original: clean(data.original_title, 160),
      year: /^\d{4}$/.test(String(data.year)) ? String(data.year) : item.year,
      poster: poster(data.poster) || item.poster,
      genres: values(data.genres, item.genres),
      regions: values(data.regions, item.regions),
      overview: clean(data.overview, 3200),
      directors: fields(data.directors).slice(0, 12),
      cast: fields(data.cast).slice(0, 24),
      ratings: ratingSites.map(([source, rule]) => {
        const rating = ratings.find(r => r?.source === source && Number.isFinite(r.value) && r.value > 0 && r.value <= 10);
        const link = links.find(l => l?.source === source && typeof l.url === "string" && rule.test(l.url));
        return {
          source, url: link?.url, votes: number(rating?.votes),
          via: ["豆瓣", "豆瓣快照", "TMDB", "Cinemeta"].includes(rating?.via) ? rating.via : "",
          value: rating?.value ?? (source === "豆瓣" ? item.rating : null)
        };
      })
    };
  }

  function drawFilm(state, error = "") {
    const { item } = state;
    const info = state.info || filmInfo(item);
    const loading = !state.info && !error;
    const old = filmBody.querySelector(".yy-poster");
    const cover = old && old.querySelector("img")?.getAttribute("src") === info.poster ? old : node("div", "yy-poster");
    if (!cover.childElementCount) {
      cover.append(node("span", "yy-fallback", item.title));
      if (info.poster) {
        const img = node("img");
        img.alt = info.title + " 海报";
        img.decoding = "async";
        img.setAttribute("referrerpolicy", "no-referrer");
        img.addEventListener("error", () => {
          if (item.poster && img.getAttribute("src") !== item.poster) img.src = item.poster;
          else img.remove();
        });
        img.addEventListener("load", () => img.classList.add("yy-ready"), { once: true });
        img.src = info.poster;
        cover.append(img);
      }
    }
    const intro = node("div", "yy-detail-title");
    const name = node("h2", "", info.title);
    name.id = "yy-film-name";
    intro.append(node("p", "yy-film-meta", [types[item.kind], info.year, ...info.regions].filter(Boolean).join("  ·  ")), name);
    if (info.original && info.original !== info.title) intro.append(node("p", "yy-original", info.original));
    if (info.genres.length) intro.append(node("p", "yy-genres", info.genres.join(" / ")));
    const scores = node("div", "yy-scores");
    scores.setAttribute("role", "group");
    scores.setAttribute("aria-label", "平台评分，满分 10 分");
    for (const {source, url, value, votes, via} of info.ratings) {
      const cell = node(url ? "a" : "div", "yy-score");
      if (url) {
        cell.href = url;
        cell.target = "_blank";
        cell.rel = "noopener noreferrer";
        cell.title = "在 " + source + " 查看影片（新窗口）";
      }
      cell.append(node("span", "", source + (url ? " ↗" : "")));
      if (value != null) {
        const rating = node("strong", "num", value.toFixed(1));
        rating.append(node("small", "", " / 10"));
        cell.append(rating);
      } else cell.append(node("strong", "yy-unrated", loading ? "…" : "暂无"));
      if (votes) cell.append(node("small", "num", votes.toLocaleString("zh-CN") + " 人评分"));
      if (via && via !== source) cell.append(node("small", "", "来自 " + via));
      scores.append(cell);
    }
    const text = node("div", "yy-description");
    if (loading || error) {
      const status = node("div", "yy-film-status", error || "正在读取影片详情…");
      status.setAttribute("role", "status");
      if (error) status.append(button("text-link", "重试", () => {
        filmSearch.focus({ preventScroll: true });
        fetchDetail(state);
      }));
      text.append(status);
    } else {
      text.append(node("h3", "", "剧情简介"), node("p", "", info.overview || "暂无简介"));
      const people = node("dl", "yy-credits");
      for (const [label, names] of [["导演", info.directors], ["演员", info.cast]]) {
        people.append(node("dt", "", label), node("dd", "", names.join("、") || "暂无资料"));
      }
      text.append(people);
    }
    filmBody.setAttribute("aria-busy", String(loading));
    filmBody.replaceChildren(cover, intro, scores, text);
  }

  async function fetchDetail(state) {
    if (state !== viewing || state.request) return;
    const { item } = state;
    const params = new URLSearchParams(item.id ? { id: item.id } : { title: item.title, kind: item.kind });
    if (!item.id && item.year) params.set("year", item.year);
    const request = new AbortController();
    state.request = request;
    const timeout = setTimeout(() => request.abort(), 23000);
    drawFilm(state);
    try {
      const res = await fetch("/api/yingyu/detail?" + params.toString(), {
        method: "GET", headers: { Accept: "application/json", "X-Cue-Request": "1" },
        credentials: "same-origin", mode: "same-origin", redirect: "error", cache: "no-store", signal: request.signal
      });
      if (!res.ok) throw new Error(String(res.status));
      const data = await res.json();
      if (viewing !== state || !panel.open) return;
      if (request.signal.aborted || !data || !clean(data.title, 120) ||
          (item.id && data.id && String(data.id) !== item.id)) throw new Error();
      state.info = filmInfo(item, data);
      drawFilm(state);
    } catch (e) {
      if (viewing !== state || !panel.open) return;
      const message = {
        401: "登录已失效，请刷新页面后登录。", 403: "无法访问详情，请刷新页面后登录。",
        404: "没有匹配到这部影片的详细资料，仍可直接搜片源。",
        429: "查询较频繁，请稍后重试。"
      }[e.message];
      drawFilm(state, message || "暂时无法读取详情，仍可直接搜片源。");
    } finally {
      clearTimeout(timeout);
      state.request = null;
    }
  }

  // Keep the original batch and controls mounted while inspecting a film.
  function openDetail(item, trigger, info = null, top = 0) {
    if (!panel.open || viewing) return;
    positions[page] = scroll.scrollTop;
    viewing = { item, trigger, info };
    active?.abort();
    active = null;
    reload.disabled = false;
    clearTimeout(pollTimer);
    clearImages();
    head.hidden = scroll.hidden = true;
    film.hidden = false;
    goBack.textContent = page === "wall" ? "‹ 返回海报墙" : "‹ 返回平台热榜";
    panel.setAttribute("aria-labelledby", "yy-film-name");
    if (info) drawFilm(viewing);
    else fetchDetail(viewing);
    filmScroll.scrollTop = top;
    (info ? filmSearch : goBack).focus({ preventScroll: true });
  }
  function leaveDetail(restore = true) {
    if (!viewing) return;
    const { trigger, request } = viewing;
    viewing = null;
    request?.abort();
    film.hidden = true;
    filmBody.replaceChildren();
    head.hidden = scroll.hidden = false;
    panel.setAttribute("aria-labelledby", "yy-title");
    if (!restore) return;
    scroll.scrollTop = positions[page];
    trigger.focus({ preventScroll: true });
    trackImages();
    if (page === "wall") scheduleRefresh();
    else if (!checked) load(false);
  }

  function wallTitleKey({ kind, title, year }) {
    return [kind, title.normalize("NFKC").toLowerCase().replace(/\s/g, ""), year].join("|");
  }
  function wallKey(item) {
    return item.id ? "douban:" + item.id : wallTitleKey(item);
  }
  function normalizeWall(data) {
    if (!Array.isArray(data?.items) || !data.profile) throw new Error();
    const p = data.profile;
    const profile = {
      bound: p.bound === true, declared: number(p.declared), visible: number(p.visible), syncing: p.syncing === true, partial: p.partial === true,
      status: ["unbound", "loading", "ready", "unavailable", "empty"].includes(p.status) ? p.status : "unavailable",
      watched: number(p.watched), rated: number(p.rated), matched: number(p.matched), imported: number(p.imported),
      preferences: fields(p.preferences).slice(0, 5), updated: number(p.updated_at)
    };
    const ids = new Set(), names = new Set(), items = [];
    const personalized = profile.status === "ready" && profile.rated > 0 && profile.matched > 0;
    for (const v of data.items) {
      const title = clean(v?.title, 100);
      if (!title || !["movie", "tv"].includes(v.kind)) continue;
      const year = /^\d{4}$/.test(String(v.year)) ? String(v.year) : "";
      const key = wallTitleKey({ kind: v.kind, title, year });
      const id = /^[1-9]\d{0,11}$/.test(String(v.id)) ? String(v.id) : "";
      if (names.has(key) || (id && ids.has(id))) continue;
      names.add(key);
      if (id) ids.add(id);
      items.push({
        id,
        title, year, kind: v.kind, poster: poster(v.poster), genres: fields(v.genres), regions: fields(v.regions),
        rating: Number.isFinite(v.rating) && v.rating > 0 && v.rating <= 10 ? v.rating : null,
        score: personalized && Number.isFinite(v.score) && v.score >= 0 && v.score <= 100 ? v.score : null,
        reason: personalized ? clean(v.reason, 90) : ""
      });
    }
    return { profile, items, personalized: items.some(item => item.score != null) };
  }

  function restoreWallPreferences() {
    try {
      const saved = JSON.parse(localStorage.getItem(preferencesStorageKey));
      if (!saved || typeof saved !== "object" || Array.isArray(saved)) return;
      const { kind, year, region, genre } = saved.facets || {};
      wallPreferences = {
        mode: saved.mode === "smart" ? "smart" : "random",
        facets: {
          kind: kind === "movie" || kind === "tv" ? kind : "",
          year: typeof year === "string" && /^(?:\d{4}|d\d{3}0)$/.test(year) ? year : "",
          region: clean(region, 40),
          genre: clean(genre, 40)
        }
      };
    } catch {}
  }
  function saveWallPreferences() {
    try { localStorage.setItem(preferencesStorageKey, JSON.stringify(wallPreferences)); } catch {}
  }
  function fillFacets() {
    function options(key, values) {
      const chosen = wallPreferences.facets[key] || "";
      // Keep an applied filter even when this response has no matching option.
      if (chosen && !values.some(([id]) => id === chosen)) {
        const label = key === "year" && chosen.startsWith("d") ? chosen.slice(1) + " 年代" : chosen;
        values.unshift([chosen, label]);
      }
      const select = facetInputs[key];
      select.replaceChildren(new Option("全部", ""), ...values.map(([id, label]) => new Option(label, id)));
      select.value = chosen;
    }
    const values = key => [...new Set(wallData.items.flatMap(t => t[key]).filter(Boolean))];
    const chinese = key => values(key).sort((a, b) => a.localeCompare(b, "zh-CN")).map(v => [v, v]);
    options("kind", [["movie", "电影"], ["tv", "剧集"]]);
    options("region", chinese("regions"));
    options("genre", chinese("genres"));
    const years = values("year").sort().reverse();
    const decades = [...new Set(years.map(y => y.slice(0, 3) + "0"))];
    options("year", [...decades.map(d => ["d" + d, d + " 年代"]), ...years.map(y => [y, y])]);
  }
  function chooseMode(next) {
    if (!wallData || wallPreferences.mode === next || (next === "smart" && !wallData.personalized)) return;
    wallPreferences.mode = next;
    saveWallPreferences();
    if (mode !== next) {
      mode = next;
      drawBatch();
    }
  }
  function filtered() {
    const { kind, year, region, genre } = facetInputs;
    return wallData.items.filter(t =>
      (!kind.value || t.kind === kind.value) &&
      (!region.value || t.regions.includes(region.value)) &&
      (!genre.value || t.genres.includes(genre.value)) &&
      (!year.value || (year.value.startsWith("d") ? t.year.startsWith(year.value.slice(1, 4)) : year.value === t.year))
    );
  }
  function validPosterBatch(batch) {
    return Array.isArray(batch) && batch.length > 0 && batch.length <= batchSize &&
      batch.every(key => typeof key === "string");
  }
  function readPosterHistory(key) {
    try {
      const saved = JSON.parse(localStorage.getItem(key));
      if (Array.isArray(saved) && saved.length <= historyLimit && saved.every(validPosterBatch)) return saved;
    } catch {}
    return null;
  }
  function recentPosters() {
    const saved = readPosterHistory(posterStorageKey);
    if (saved) return saved;
    if (posterHistory.length) return posterHistory;
    try {
      const legacy = JSON.parse(localStorage.getItem("pi.yingyu.last-posters"));
      if (validPosterBatch(legacy)) return [legacy];
    } catch {}
    return [];
  }
  function posterRecency(batches) {
    const recency = new Map();
    for (const [index, keys] of batches.entries()) {
      for (const key of keys) {
        if (!recency.has(key)) recency.set(key, batches.length - index);
      }
    }
    return recency;
  }
  function randomOrder(items, recent) {
    for (let i = items.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1));
      [items[i], items[j]] = [items[j], items[i]];
    }
    const recency = posterRecency(recent);
    // Keep the shuffled order among titles last seen in the same batch.
    return items.map(item => ({ item, age: recency.get(wallKey(item)) || 0 }))
      .sort((a, b) => a.age - b.age).map(entry => entry.item);
  }
  function sameBatch(a, b) {
    return a.length === b.length && a.every((key, index) => key === b[index]);
  }
  function rememberBatch(keys, recent, smartBatches) {
    if (!keys.length) return;
    if (!sameBatch(keys, recent[0] || [])) {
      posterHistory = [keys, ...recent].slice(0, historyLimit);
      try { localStorage.setItem(posterStorageKey, JSON.stringify(posterHistory)); } catch {}
    }
    if (!smartBatches || sameBatch(keys, smartBatches[0] || [])) return;
    smartHistory = [keys, ...smartBatches].slice(0, historyLimit);
    try { localStorage.setItem(smartStorageKey, JSON.stringify(smartHistory)); } catch {}
  }
  function smartOrder(items, recent, smartBatches) {
    const [lastSmart = [], ...olderSmart] = smartBatches;
    const [latest = [], ...earlier] = recent;
    const recency = posterRecency([lastSmart, latest, ...olderSmart, ...earlier]);
    return items.map(item => {
      // Higher taste scores get higher odds; every eligible title can enter.
      const weight = 2 ** (((item.score ?? 35) - 50) / 24);
      return { item, recency: recency.get(wallKey(item)) || 0, draw: -Math.log1p(-Math.random()) / weight };
    }).sort((a, b) => a.recency - b.recency || a.draw - b.draw).map(entry => entry.item);
  }
  function diversifySmartBatch(items) {
    const series = title => title.replace(/(?:\s*第[一二三四五六七八九十百0-9]+季|[：:·].*)$/u, "");
    const close = (before, entry) =>
      (series(before.title) === series(entry.title) ? 8 : 0) +
      (before.genres[0] && before.genres[0] === entry.genres[0] ? 2 : 0) +
      (before.regions[0] && before.regions[0] === entry.regions[0] ? 1 : 0);
    for (let i = 1; i < items.length; i++) {
      let best = i, cost = close(items[i - 1], items[i]);
      for (let j = i + 1; j < items.length; j++) {
        const candidate = close(items[i - 1], items[j]) + 0.05 * (j - i);
        if (candidate < cost) { best = j; cost = candidate; }
      }
      if (best !== i) items.splice(i, 0, items.splice(best, 1)[0]);
    }
  }
  function drawBatch(next = false) {
    if (!wallData) return;
    const advancing = next && offset + batchSize < order.length;
    if (advancing) offset += batchSize;
    else {
      order = filtered();
      offset = 0;
    }
    const recent = recentPosters();
    const smartBatches = mode === "smart" ? (readPosterHistory(smartStorageKey) || smartHistory) : null;
    if (smartBatches) {
      // Resample the entire remaining pool each time without repeating this round.
      const candidates = smartOrder(order.slice(offset), recent, smartBatches);
      const visible = candidates.slice(0, batchSize);
      diversifySmartBatch(visible);
      order.splice(offset, order.length - offset, ...visible, ...candidates.slice(batchSize));
    } else if (!advancing) order = randomOrder(order, recent);

    const current = order.slice(offset, offset + batchSize).map(wallKey);
    const prior = smartBatches?.[0] || recent[0] || [];
    if (current.length > 1 && sameBatch(current, prior)) {
      const swap = 1 + Math.floor(Math.random() * (current.length - 1));
      [order[offset], order[offset + swap]] = [order[offset + swap], order[offset]];
      [current[0], current[swap]] = [current[swap], current[0]];
    }
    renderBatch();
    rememberBatch(current, recent, smartBatches);
  }
  function updateSmart() {
    smart.disabled = !wallData.personalized;
    smart.title = smart.disabled ? "匹配到已评分的影片后可用" : "按契合度从全部符合筛选的影片中抽取，优先避开最近几批";
  }
  function renderBatch() {
    for (const [btn, checked] of [[smart, mode === "smart"], [random, mode === "random"]]) {
      btn.classList.toggle("active", checked);
      btn.setAttribute("aria-pressed", String(checked));
    }
    updateSmart();
    more.disabled = order.length < 2;
    reset.hidden = !Object.values(facetInputs).some(s => s.value);
    const visible = order.slice(offset, offset + batchSize);
    const hint = order.length > batchSize ? "第 " + (1 + offset / batchSize) + " / " + Math.ceil(order.length / batchSize) + " 批 · " : "";
    summary.textContent = order.length ? hint + "共 " + order.length + " 部 · 点击海报查看详情" :
      wallData.items.length ? "没有符合条件的影片，请调整筛选。" : "暂时没有海报，请稍后刷新。";
    renderedKey = "";
    clearImages();
    grid.replaceChildren(...visible.map(item => card(item, true)));
    scroll.scrollTop = resume ? positions.wall : 0;
    resume = false;
  }

  function profilePanel(introOnly = false) {
    const { profile: p, personalized } = wallData;
    const intro = node("div", "yy-intro");
    const headline = {
      unbound: "绑定豆瓣，按你的口味选片",
      loading: "正在同步豆瓣已看，可先随机探索",
      unavailable: "暂时无法读取豆瓣公开已看",
      empty: "没有读到豆瓣公开已看",
      ready: personalized ? (p.preferences.join(" · ") || "根据你的已看与评分推荐") :
        p.rated === 0 ? "还没有个人评分，先随机探索" : "暂无可匹配的评分，先随机探索"
    };
    intro.append(node("strong", "", headline[p.status]));
    const counts = "已看 " + p.watched + " 部 · 已评分 " + p.rated + " 部 · 匹配 " + p.matched + " 部";
    intro.append(node("span", "num", p.status === "unbound" ? "在派的设置中填写豆瓣主页" :
      p.status === "unavailable" || p.status === "empty" ? "可手动导入 CSV 或 JSON 评分记录" : counts));
    if (p.syncing && p.status !== "loading") {
      intro.append(node("span", "yy-sync", personalized ? "仍在同步豆瓣已看，暂按已同步的评分推荐。" : "仍在同步豆瓣已看，完成后会自动更新。"));
    } else if (p.partial && !p.syncing && p.status !== "loading") {
      intro.append(node("span", "yy-partial", "仅获取到部分公开已看或上次缓存，可导入记录补充。"));
    }
    else if (p.declared > p.visible && !p.syncing) {
      intro.append(node("span", "yy-partial", "豆瓣共标记 " + p.declared + " 部，公开可读 " + p.visible + " 部。可导入记录补充。"));
    }
    const previous = profileBox.querySelector(".yy-intro");
    if (introOnly && previous) {
      previous.replaceWith(intro);
      return;
    }
    const profile = node("details", "yy-profile-info");
    profile.open = profileBox.querySelector(".yy-profile-info")?.open === true;
    profile.append(node("summary", "", p.imported ? "已导入 " + p.imported + " 条" : "推荐依据"));
    profile.append(node("p", "", "已看过的影片会从推荐中排除。派根据你给的 1 至 5 星，比较不同题材、地区和年代的评分，再穿插一些不同风格的作品。派仅在本机使用你的评分。契合度是口味预测，满分 100。海报星标是豆瓣评分，满分 10 分。"));
    if (p.updated) {
      const date = new Date(p.updated * 1000);
      if (Number.isFinite(date.getTime())) profile.append(node("p", "num", "已看更新于 " + date.toLocaleString("zh-CN", { hour12: false })));
    }
    profileBox.replaceChildren(intro);
    if (p.status === "unbound") profileBox.append(button("ghost btn-sm", "去设置", () => {
      panel.close();
      document.getElementById("open-settings")?.click();
    }));
    if (p.status === "unavailable" || p.status === "empty" || p.imported ||
        ((p.partial || p.declared > p.visible) && !p.syncing && p.status !== "loading") || (p.status === "ready" && !personalized)) {
      addImport(profile, p);
    }
    profileBox.append(profile);
  }
  const syncing = profile => profile?.syncing || profile?.status === "loading";
  function scheduleRefresh() {
    clearTimeout(pollTimer);
    if (!panel.open || viewing || page !== "wall" || !syncing(wallData?.profile)) return;
    pollTimer = setTimeout(() => {
      if (document.hidden || writing || profileBox.querySelector(".yy-import-prompt .primary")) scheduleRefresh();
      else loadWall(false, true);
    }, 15000);
  }
  async function wallRequest(path, body, ctrl = new AbortController()) {
    const timeout = setTimeout(() => ctrl.abort(), 45000);
    try {
      const headers = { Accept: "application/json", "X-Cue-Request": "1" };
      if (body) headers["Content-Type"] = "application/json";
      const res = await fetch("/api/yingyu/" + path, {
        method: body ? "POST" : "GET", headers, body: body ? JSON.stringify(body) : undefined,
        signal: ctrl.signal, credentials: "same-origin", mode: "same-origin", redirect: "error", cache: "no-store"
      });
      if (!res.ok) throw new Error(res.status === 401 || res.status === 403 ? "auth" : "request");
      return await res.json();
    } finally { clearTimeout(timeout); }
  }
  async function loadWall(force, silent = false) {
    clearTimeout(pollTimer);
    active?.abort();
    const ctrl = new AbortController();
    active = ctrl;
    reload.disabled = true;
    update.textContent = "";
    summary.classList.remove("yy-warning");
    if (!silent) {
      clearImages();
      renderedKey = "";
      wall.hidden = true;
      summary.textContent = "正在读取映屿海报墙…";
      grid.replaceChildren();
    }
    try {
      const data = normalizeWall(await wallRequest(force ? "wall?refresh=1" : "wall", null, ctrl));
      if (active !== ctrl || page !== "wall" || !panel.open) return;
      // Keep the same batch, focus, image elements and scroll position during a long public-history sync.
      const firstScores = data.personalized && !wallData?.personalized;
      const firstPosters = data.items.length && !wallData?.items.length;
      if (silent && syncing(data.profile) && !firstScores && !firstPosters && wallData) {
        wallData.profile = data.profile;
        profilePanel(true);
        return;
      }
      if (silent) { positions.wall = scroll.scrollTop; resume = true; }
      const previousMode = mode;
      wallData = data;
      mode = wallData.personalized ? wallPreferences.mode : "random";
      wall.hidden = false;
      profilePanel();
      fillFacets();
      if (silent && mode === previousMode && order.length) {
        const eligible = new Map(filtered().map(item => [wallKey(item), item]));
        if (eligible.size === order.length && order.every(item => eligible.has(wallKey(item)))) {
          order = order.map(item => eligible.get(wallKey(item)));
          updateSmart();
          resume = false;
          return;
        }
      }
      drawBatch();
    } catch (e) {
      if (active !== ctrl) return;
      if (e.message === "auth" || !silent) {
        wallData = null;
        wall.hidden = reset.hidden = true;
        grid.replaceChildren();
      }
      summary.classList.add("yy-warning");
      summary.textContent = e.message === "auth" ? "登录已失效，请刷新页面后登录。" : "暂时无法读取海报墙，请点击刷新重试。";
    } finally {
      if (active === ctrl) {
        reload.disabled = false;
        scheduleRefresh();
      }
    }
  }

  // Only normalized film fields leave the file picker. Never upload the file, comments or tags.
  function csvRows(text) {
    const rows = [];
    const delimiter = text.split(/\r?\n/, 1)[0].includes("\t") ? "\t" : ",";
    let quoted = false, cell = "", row = [];
    for (let i = 0; i <= text.length; i++) {
      const c = text[i] ?? "\n";
      if (c === '"') {
        if (quoted && text[i + 1] === '"') { cell += '"'; i++; }
        else quoted = !quoted;
      } else if (!quoted && (c === delimiter || c === "\r" || c === "\n")) {
        row.push(cell.trim());
        cell = "";
        if (c !== delimiter) {
          if (row.some(Boolean)) rows.push(row);
          row = [];
          if (rows.length > 10001) throw new Error("limit");
        }
      } else cell += c;
    }
    if (quoted || !rows.length) throw new Error();
    const headers = rows.shift();
    return rows.map(values => Object.fromEntries(headers.map((h, i) => [h, values[i]])));
  }
  function parseRecords(raw) {
    const text = raw.replace(/^\ufeff/, "").trim();
    const data = /^[{\[]/.test(text) ? JSON.parse(text) : csvRows(text);
    const rows = Array.isArray(data) ? data : data?.items ?? data?.movies ?? data?.data ?? data?.interests;
    if (!Array.isArray(rows)) throw new Error();
    if (rows.length > 10000) throw new Error("limit");
    const cleanRows = new Map();
    for (const row of rows) {
      if (!row || typeof row !== "object") continue;
      const values = new Map(Object.entries(row).map(([key, value]) => [key.trim().toLowerCase().replace(/[\s_-]+/g, ""), value]));
      const get = (...keys) => keys.map(k => values.get(k)).find(v => v != null && v !== "");
      const subject = row.subject;
      const rawTitle = clean(get("片名", "中文名", "电影名", "电影名称", "标题", "名称", "影片名称", "title", "name") ?? subject?.title, 200);
      if (!rawTitle) continue;
      const yearFromTitle = rawTitle.match(/[（(](\d{4})[）)]\s*$/);
      const title = rawTitle.replace(/\s*[（(]\d{4}[）)]\s*$/, "").split(/\s+\/\s+/)[0].trim();
      if (!title) continue;
      const rawId = String(get("豆瓣id", "豆瓣编号", "条目id", "doubanid", "subjectid") ?? subject?.id ??
        get("豆瓣链接", "条目链接", "链接", "url", "link", "id") ?? "");
      const id = /^\d+$/.test(rawId) ? rawId : rawId.match(/\/subject\/(\d+)(?:[/?#]|$)/)?.[1] ?? "";
      const rawScore = get("我的评分", "个人评分", "我的星级", "myrating", "userrating", "评分", "星级", "rating", "stars");
      const score = String(rawScore?.value ?? rawScore ?? "").trim();
      const rating = /^[1-5](?:\.0)?\s*星?$/.test(score) ? Number(score[0]) : /^★{1,5}$/.test(score) ? score.length : null;
      const date = String(get("年份", "上映年份", "年", "year") ?? subject?.year ?? yearFromTitle?.[1] ?? "");
      const year = /^\d{4}$/.test(date) ? Number(date) : null;
      cleanRows.set(id || title + "|" + year, { id, title, rating, year });
    }
    if (!cleanRows.size) throw new Error();
    return [...cleanRows.values()];
  }
  function reportImport(message) {
    result.hidden = !message;
    result.textContent = message;
  }
  function addImport(info, profile) {
    const file = node("input", "yy-file");
    file.type = "file";
    file.accept = ".json,.csv";
    file.hidden = true;
    file.setAttribute("aria-label", "选择已看记录文件");
    const prompt = node("div", "yy-import-prompt");
    const choose = button("ghost btn-sm yy-import", "导入已看", () => {
      if (writing) return;
      file.value = "";
      file.click();
    });
    const guide = node("p", "", "支持 UTF-8 的 CSV 或 JSON，最多 10,000 条。需要片名，豆瓣 ID、年份和我的评分（1–5 星）可选。派只在本机保存这四项。");
    const controls = node("div", "yy-import-controls");
    controls.append(file, choose);
    function confirm(label, warning, payload) {
      info.open = true;
      const cancel = button("text-link", "取消", () => prompt.replaceChildren());
      const apply = button("primary btn-sm", label, async () => {
        if (writing || !apply.isConnected) return;
        writing = true;
        const clearing = payload === null;
        [apply, cancel, choose, reload].forEach(btn => { btn.disabled = true; });
        prompt.replaceChildren(node("p", "", clearing ? "正在清除导入记录…" : "正在保存已看记录…"));
        let message;
        try {
          const data = await wallRequest(clearing ? "ratings/clear" : "ratings", clearing ? {} : { items: payload });
          if (clearing ? data?.cleared !== true : !Number.isInteger(data?.imported)) throw new Error();
          message = clearing ? "已清除手动导入的已看记录。" : "已导入 " + data.imported + " 条已看记录。";
        } catch {
          message = "未能确认操作结果，请刷新并核对已导入数量。";
        } finally {
          writing = false;
          reportImport(message);
          if (panel.open && page === "wall") loadWall(false);
        }
      });
      if (payload === null) apply.classList.add("yy-clear-confirm");
      prompt.replaceChildren(node("p", "", warning), cancel, apply);
      cancel.focus();
    }
    file.addEventListener("change", async () => {
      const selected = file.files?.[0];
      if (!selected || writing) return;
      reportImport("");
      try {
        const rows = parseRecords(await selected.text());
        if (!file.isConnected || file.files?.[0] !== selected) return;
        const rated = rows.filter(r => r.rating != null).length;
        confirm("确认导入", "识别到 " + rows.length + " 条已看，其中 " + rated + " 条有个人评分。确认后将保存到本机。", rows);
      } catch (err) {
        if (!file.isConnected) return;
        info.open = true;
        prompt.replaceChildren(node("p", "yy-warning", err.message === "limit" ?
          "超过 10,000 条，请精简文件后重试。" : "未能读取已看记录，请检查文件格式和片名字段。"));
      }
    });
    if (profile.imported) controls.append(button("text-link danger yy-clear", "清除导入", () => {
      if (!writing) confirm("确认清除", "将清除本机导入的 " + profile.imported + " 条已看记录，豆瓣账号中的记录将保留。", null);
    }));
    info.append(guide, prompt);
    profileBox.append(controls);
  }
})();
