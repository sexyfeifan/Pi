
/* Cue 2.1.0 · NAS 下载。只扩展现有结果行，保留原版搜索、磁力复制及片单逻辑。 */
;(() => {
  "use strict";
  const drawer = document.getElementById("drawer-content");
  const top = document.querySelector(".topbar-actions");
  if (!drawer || !top || document.getElementById("nas-panel")) return;

  const labels = {
    preparing: "准备中", submitting: "提交中", unknown: "待核对", queued: "排队中",
    downloading: "下载中", paused: "已暂停", error: "任务异常",
    complete: "下载完成", published: "已放入待入库目录", replaced: "已切换",
    deleting: "正在删除", delete_check: "删除待核对"
  };
  const engines = { auto: "自动", thunder: "迅雷", motrix: "Motrix" };
  const running = new Set(["preparing", "submitting", "queued", "downloading", "deleting"]);
  const deleting = task => ["deleting", "delete_check"].includes(task.status);
  const canDelete = task => task?.can_delete === true && task.status !== "deleting";
  const lookup = (dict, key, fallback) => Object.hasOwn(dict, key) ? dict[key] : fallback;
  const engineName = value => lookup(engines, value, "NAS");
  const statusName = value => lookup(labels, value, "待核对");
  const libraryLabels = {
    imported: "已入库", pending: "等待入库确认", failed: "入库失败",
    unknown: "入库待核对", partial: "部分入库"
  };
  function libraryState(task) {
    if (task.status !== "published" || !task.library_status) return "";
    return Object.hasOwn(libraryLabels, task.library_status) ? task.library_status : "unknown";
  }
  function completed(task) {
    const state = libraryState(task);
    if (state) return state === "imported";
    if (task.status === "published") return true;
    // A completed movie can still be waiting for a file check or a failed handoff.
    return task.status === "complete" && task.kind === "tv" &&
      !/核对|核实|失败|异常|错误|中断|待确认|待处理/.test(task.message || "");
  }
  function taskLabel(task) {
    if (task.status === "complete" && !completed(task)) {
      return task.kind === "tv" ? "下载待核对" : /未交接|失败|异常/.test(task.message || "") ? "交接待核对" : "等待交接";
    }
    return libraryLabels[libraryState(task)] || statusName(task.status);
  }

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  }
  function button(cls, label, click) {
    const b = el("button", cls, label);
    b.type = "button";
    b.addEventListener("click", click);
    b.addEventListener("keydown", e => e.stopPropagation());
    return b;
  }
  // Never mirror a raw transport error, link, token or hash into the interface.
  function safe(value, fallback = "", limit = 200) {
    if (typeof value !== "string" || /magnet\s*(?::|%3a)|btih|https?:|[a-f0-9]{40}|(?:token|secret|password|cookie|authorization)\s*[:=]/i.test(value)) return fallback;
    return Array.from(value.replace(/[\u0000-\u001f\u202a-\u202e\u2066-\u2069]/g, " ").trim()).slice(0, limit).join("") || fallback;
  }
  function percent(task) {
    if (Number.isFinite(task.progress)) return Math.min(100, Math.max(0, task.progress));
    if (Number.isFinite(task.total) && task.total > 0 && Number.isFinite(task.downloaded) && task.downloaded >= 0) {
      return Math.min(100, task.downloaded / task.total * 100);
    }
    return ["complete","published"].includes(task.status) ? 100 : null;
  }
  const headers = { Accept: "application/json", "X-Cue-Request": "1" };
  const api = (path, body) => request("/api/nas/" + path, body);
  async function request(url, body, ctl = new AbortController()) {
    const timeout = setTimeout(() => ctl.abort(), body ? 110000 : url.startsWith("/api/search?") ? 45000 : 12000);
    try {
      const response = await fetch(url, {
        method: body ? "POST" : "GET", mode: "same-origin", cache: "no-store",
        redirect: "error", signal: ctl.signal,
        headers: body ? { ...headers, "Content-Type": "application/json" } : headers,
        body: body ? JSON.stringify(body) : undefined
      });
      const data = await response.json();
      if (!response.ok) {
        const failure = new Error(safe(data?.detail, "请求失败，请检查 NAS 任务"));
        failure.rejected = response.status >= 400 && response.status < 500 && response.status !== 408;
        throw failure;
      }
      return data;
    } finally {
      clearTimeout(timeout);
    }
  }

  let tasks = [];
  let ready;
  let stale = false;
  let pollTimer;
  let refreshing = false;
  let refreshAgain = false;
  const pending = new Map();
  const topButton = button("top-status nas-top", "", openPanel);
  const dot = el("span", "status-dot");
  const count = el("span", "num", "NAS 任务");
  topButton.setAttribute("aria-haspopup", "dialog");
  const alertCount = el("span", "nas-alert-count");
  alertCount.hidden = true;
  topButton.append(dot, count, alertCount);
  top.insertBefore(topButton, top.querySelector("#sync-douban-top"));

  const panel = el("dialog");
  panel.id = "nas-panel";
  panel.setAttribute("aria-labelledby", "nas-title");
  const head = el("div", "dialog-head");
  const heading = el("h2", "dialog-title", "NAS 任务");
  heading.id = "nas-title";
  const reload = button("text-link", "刷新", refresh);
  const close = button("icon-close", "×", () => panel.close());
  close.setAttribute("aria-label", "关闭 NAS 任务");
  head.append(heading, reload, close);
  const body = el("div", "dialog-body");
  const service = el("div", "nas-service");
  const warning = el("p", "help error");
  warning.setAttribute("role", "status");
  const list = el("ul", "row-list nas-list");
  list.id = "nas-task-list";
  const displayKey = "pi.tasks.showCompleted.v1";
  const overview = el("div", "nas-overview");
  const counters = el("div", "nas-counters num");
  const filter = el("label", "nas-finished");
  const showCompleted = el("input", "nas-show-completed");
  showCompleted.type = "checkbox";
  showCompleted.setAttribute("aria-controls", list.id);
  const finishedCount = el("span", "nas-done-count num");
  try { showCompleted.checked = localStorage.getItem(displayKey) === "1"; }
  catch { /* Default to active tasks only. */ }
  showCompleted.addEventListener("change", () => {
    try { localStorage.setItem(displayKey, showCompleted.checked ? "1" : "0"); }
    catch { /* Session-only when browser storage isn't available. */ }
    renderPanel();
  });
  filter.append(showCompleted, el("span", "", "显示已完成"), finishedCount);
  overview.append(counters, filter);
  const alertSummary = el("p", "nas-alert-summary");
  alertSummary.setAttribute("role", "status");
  const feedback = el("p", "nas-feedback");
  feedback.hidden = true;
  feedback.setAttribute("role", "status");
  const editor = el("section", "nas-editor");
  editor.hidden = true;
  const services = el("div", "nas-service-line");
  services.append(service);
  body.append(services, warning, feedback, alertSummary, editor, list, el("p", "nas-foot", "电影完成后会硬链接至 ready 目录，剧集仅下载。可另行配置媒体库监控 ready。"));
  panel.append(head, overview, body);
  panel.addEventListener("keydown", e => e.stopPropagation());
  let onBackdrop = false;
  panel.addEventListener("pointerdown", e => { onBackdrop = e.target === panel; });
  panel.addEventListener("click", e => {
    if (onBackdrop && e.target === panel) panel.close();
    onBackdrop = false;
  });
  document.body.append(panel);

  const notice = el("div", "nas-notice");
  notice.hidden = true;
  const note = el("span");
  note.setAttribute("role", "status");
  notice.append(note, button("text-link", "查看任务", openPanel));
  document.body.append(notice);
  let noteTimer;
  function notify(message) {
    if (panel.open) return;
    note.textContent = message;
    notice.hidden = false;
    clearTimeout(noteTimer);
    noteTimer = setTimeout(() => { notice.hidden = true; }, 5400);
  }
  function openPanel() {
    notice.hidden = true;
    renderPanel();
    if (!panel.open) panel.showModal();
    refresh();
  }

  function amount(value) {
    if (!Number.isFinite(value) || value < 0) return "未提供";
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let i = 0;
    while (value >= 1024 && i < units.length - 1) { value /= 1024; i++; }
    return value.toFixed(i === 0 ? 0 : value >= 100 ? 1 : 2) + " " + units[i];
  }
  function stalled(task) {
    return task.stalled === true && !deleting(task) && !["complete", "replaced", "published"].includes(task.status);
  }
  function stallLabel(task) {
    if (!Number.isFinite(task.zero_since) || task.zero_since <= 0) return "已停滞 ≥ 10 分钟";
    const mins = Math.max(10, Math.floor((Date.now() / 1000 - task.zero_since) / 60));
    return "已停滞 " + (mins >= 60 ? Math.floor(mins / 60) + " 小时 " : "") + mins % 60 + " 分钟";
  }
  function dateLabel(value, clock = false) {
    if (!Number.isFinite(value) || value <= 0) return "";
    const date = new Date(value * 1000);
    if (!Number.isFinite(date.getTime())) return "";
    const today = new Date();
    const sameDay = date.toDateString() === today.toDateString();
    const year = today.getFullYear() === date.getFullYear() ? "" : date.getFullYear() + "年";
    const day = sameDay && clock ? "" : year + (date.getMonth() + 1) + "月" + date.getDate() + "日 ";
    return day + date.toTimeString().slice(0, clock ? 8 : 5);
  }
  function duration(seconds) {
    if (seconds < 60) return Math.max(1, Math.ceil(seconds)) + " 秒";
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return minutes + " 分钟";
    const hours = Math.floor(minutes / 60);
    if (hours >= 24) return Math.floor(hours / 24) + " 天 " + hours % 24 + " 小时";
    return hours + " 小时 " + minutes % 60 + " 分钟";
  }
  function currentSample(task) {
    if (stale || !dateLabel(task.sampled_at)) return false;
    const age = Date.now() / 1000 - task.sampled_at;
    return age >= -30 && age <= 75;
  }
  function timeLeft(task) {
    if (task.status !== "downloading" || !currentSample(task) ||
        !Number.isFinite(task.speed) || task.speed <= 0 ||
        !Number.isFinite(task.downloaded) || task.downloaded < 0 ||
        !Number.isFinite(task.total) || task.total <= task.downloaded) return "";
    const estimate = (task.total - task.downloaded) / task.speed;
    return Number.isFinite(estimate) ? duration(estimate) : "";
  }
  function metrics(task) {
    const stats = el("div", "nas-stats num");
    const active = ["downloading", "queued", "paused", "error"].includes(task.status);
    if (active) {
      const speed = Number.isFinite(task.speed) && task.speed >= 0;
      const fresh = currentSample(task);
      const speedText = speed ? (fresh ? "" : "上次 ") + amount(task.speed) + "/s" : "速度未提供";
      const eta = timeLeft(task);
      stats.append(el("span", "nas-speed", speedText));
      if (task.status === "downloading") {
        const noSpeed = fresh && !stalled(task) && task.speed === 0 &&
          Number.isFinite(task.zero_since) && task.zero_since > 0 && task.sampled_at > task.zero_since;
        const text = noSpeed ? "零速 " + duration(task.sampled_at - task.zero_since) :
          eta ? "预计剩余 " + eta : "剩余时间待估算";
        stats.append(el("span", "nas-eta", text));
      }
    }
    if (active || Number.isFinite(task.downloaded) || Number.isFinite(task.total)) {
      stats.append(el("span", "nas-size", "已下 " + amount(task.downloaded) + " / " + amount(task.total)));
    }
    if (active) {
      const count = n => Number.isInteger(n) && n >= 0 ? n + " 人" : "未提供";
      stats.append(el("span", "nas-seeds", "做种 " + count(task.seeds)),
        el("span", "nas-peers", "连接 " + count(task.peers)));
    }
    const sampled = dateLabel(task.sampled_at, true);
    if (sampled) stats.append(el("span", "nas-sample", "采样 " + sampled));
    return stats;
  }

  // Notifications are local to this tab. No push registration, title, URL or task ID.
  const seenStalls = new Set();
  let alertsEnabled = false;
  if (location.protocol === "https:" && window.isSecureContext && typeof window.Notification === "function" &&
      typeof Notification.requestPermission === "function") {
    const toggle = button("text-link nas-notify", "开启停滞提醒", async () => {
      toggle.disabled = true;
      try {
        if (alertsEnabled) alertsEnabled = false;
        else if (await Notification.requestPermission() === "granted") alertsEnabled = true;
        else report("未获得通知权限，仍会在页面提示。");
      } catch { report("此浏览器不支持系统通知，仍会在页面提示。"); }
      toggle.textContent = alertsEnabled ? "关闭停滞提醒" : "开启停滞提醒";
      toggle.setAttribute("aria-pressed", String(alertsEnabled));
      toggle.disabled = false;
    });
    toggle.title = "仅当前标签页打开时，在设备上提醒新停滞的下载";
    toggle.setAttribute("aria-pressed", "false");
    services.append(toggle);
  }
  function report(text) {
    feedback.textContent = text;
    feedback.hidden = !text;
    if (!panel.open && text) notify(text);
  }
  function showStalls(blocked) {
    const issueKey = t => JSON.stringify([t.id, t.auto_source && ["exhausted", "failed"].includes(t.auto_status) ? t.auto_status : "stalled"]);
    const current = new Set(blocked.map(issueKey));
    for (const id of seenStalls) if (!current.has(id)) seenStalls.delete(id);
    const fresh = blocked.filter(t => !seenStalls.has(issueKey(t)));
    if (!fresh.length) return;
    for (const task of fresh) seenStalls.add(issueKey(task));
    const issue=fresh.some(t=>t.auto_source && ["exhausted","failed"].includes(t.auto_status));
    const msg = issue ? "自动换源候选已用尽或停止，请查看 NAS 任务" : fresh.length + " 个 NAS 任务已停滞至少 10 分钟";
    notify(msg);
    if (alertsEnabled && Notification.permission === "granted") {
      try { new Notification("派 · 下载提醒", { body: msg }); }
      catch { alertsEnabled = false; report("系统通知不可用，仍会在页面提示。"); }
    }
  }
  const locks = new Map();
  const switchedHint = "已提交，请核对下载器状态。";
  const deleteHint = "删除结果未知，请先核对下载器和文件。未自动重试。";
  let flow = null;
  // The editor is a sibling of the refreshed list. Polling never replaces its input or selection.
  function leaveEditor() {
    if (!flow) return;
    flow.searchRequest?.abort();
    if (flow.action === "delete") {
      clearTimeout(flow.timer);
      flow.ticket = null;
    }
    flow = null;
    editor.replaceChildren();
    editor.hidden = true;
    list.hidden = overview.hidden = false;
    if (panel.open) renderPanel();
  }
  panel.addEventListener("close", leaveEditor);
  function syncFlow() {
    const current = tasks.find(t => t.id === flow.id);
    if (flow.action === "delete") {
      const expired = Date.now() >= flow.until;
      const eligible = canDelete(current) && current.downloader === flow.engine &&
        (current.status === "replaced") === flow.replaced &&
        (current.status === "delete_check") === flow.check;
      flow.confirm.disabled = !!(flow.busy || !flow.ticket || stale || expired || !eligible);
      flow.reason.textContent = flow.busy ? "正在处理，请勿重复操作。" :
        !eligible ? "任务状态已变化，请返回任务列表核对。" :
        stale ? "请刷新任务状态后再决定是否删除。" :
        !flow.ticket ? "正在核对关联文件…" :
        expired ? "确认已过期，请返回任务列表重新核对。" : "";
      flow.reason.hidden = !flow.reason.textContent;
      return;
    }
    const available = current && !deleting(current) && current.status !== "replaced" && current["can_" + flow.action] === true;
    const missingSource = flow.action === "replace" && (!flow.choice || !installed.includes(flow.downloader));
    flow.confirm.disabled = !!(flow.busy || stale || !available || missingSource);
    flow.reason.textContent = flow.busy ? "正在提交，请勿重复操作。" : stale ? "请刷新任务状态后再提交。" :
      available ? "" : "原任务状态已变化，当前不能执行此操作。";
    flow.reason.hidden = !flow.reason.textContent;
  }
  // Preview data never becomes an editable path. The short-lived ticket lives only in this view.
  async function previewDelete(task) {
    if (flow || !panel.open || stale || !canDelete(task) || locks.has(task.id)) return;
    const back = button("text-link nas-delete-back", "‹ 返回任务", leaveEditor);
    const reason = el("p", "help error");
    reason.setAttribute("role", "status");
    const card = el("div", "nas-delete-card");
    const confirm = button("primary nas-confirm nas-delete-confirm", "确认停止并删除", deleteTask);
    confirm.hidden = confirm.disabled = true;
    const view = { action: "delete", id: task.id, engine: task.downloader, replaced: task.status === "replaced",
      check: task.status === "delete_check", confirm, back, reason };
    flow = view;
    report("");
    list.hidden = overview.hidden = alertSummary.hidden = true;
    editor.hidden = false;
    editor.replaceChildren(back, el("h3", "nas-editor-title", "核对下载任务"), card, reason, confirm);
    body.scrollTop = 0;
    syncFlow();
    back.focus();
    try {
      const data = await api("delete-preview", { id: view.id });
      if (flow !== view || !panel.open) return;
      const action = data?.action === undefined ? "delete" : data.action;
      if (!["delete", "cleanup", "forget"].includes(action)) throw new Error();
      const forget = action === "forget";
      const cleanup = action === "cleanup";
      const empty = data?.empty === true;
      if (cleanup && empty) throw new Error();
      const name = empty || forget ? "" : safe(data?.name, "", 512);
      const title = safe(data?.title, safe(task.title, "NAS 下载"));
      const invalidTarget = !forget && !empty && (!name || name !== data.name || /[\\/]/.test(name) ||
        name === "." || name === ".." || typeof data.is_dir !== "boolean");
      if (data?.id !== view.id || data.downloader !== view.engine || invalidTarget ||
          !Number.isFinite(data.expires_at) || typeof data.confirmation !== "string" ||
          !data.confirmation.trim() || name.includes(data.confirmation) || title.includes(data.confirmation)) {
        throw new Error();
      }
      const owner = engineName(data.downloader);
      const details = el("dl", "nas-delete-details");
      const field = (label, value) => details.append(el("dt", "", label), el("dd", "", value));
      field("下载任务", title);
      field("下载器", owner);
      view.operation = action;
      view.empty = empty;
      if (!forget && !empty) {
        field(data.is_dir ? "文件夹" : "文件", name);
        if (Number.isSafeInteger(data.file_count) && data.file_count >= 0) field("文件数量", data.file_count + " 个");
        field("已下 / 总计", amount(data.downloaded) + " / " + amount(data.total));
      }
      const heading = editor.querySelector(".nas-editor-title");
      const target = data.is_dir ? "上方文件夹及其全部内容" : "上方文件";
      let warning;
      if (forget) {
        heading.textContent = "仅移除派中的记录";
        confirm.textContent = "确认仅移除记录";
        warning = "只移除派中的这条记录。下载器任务和本地文件都会保留。";
      } else if (cleanup) {
        heading.textContent = "清理残留文件";
        confirm.textContent = "确认清理残留文件";
        warning = "将永久删除已核实的" + target + "并移除派中的记录，文件无法恢复。不会操作下载器。";
      } else if (empty) {
        heading.textContent = "停止并移除任务";
        confirm.textContent = "确认停止并移除";
        warning = "尚未生成文件，仅停止并移除这条任务。";
      } else {
        heading.textContent = "停止并删除任务";
        warning = "将停止并移除该下载任务，永久删除" + target + "。已下载的数据无法恢复。";
      }
      card.append(details, el("p", "nas-delete-warning", warning));
      if (view.replaced) card.append(el("p", "nas-delete-scope", "只清理原任务，已换源的新任务不受影响。"));
      view.ticket = data.confirmation;
      view.until = data.expires_at * 1000;
      confirm.hidden = false;
      syncFlow();
      if (view.until > Date.now()) {
        view.timer = setTimeout(() => { if (flow === view) syncFlow(); }, view.until - Date.now() + 10);
      }
    } catch {
      if (flow !== view) return;
      leaveEditor();
      report("无法核对关联文件，未执行删除。请核对下载器和文件后重新预览。");
      refresh();
    }
  }
  async function deleteTask(event) {
    if (!panel.open || flow?.action !== "delete" || flow.confirm !== event.currentTarget ||
        flow.busy || locks.has(flow.id)) return;
    syncFlow();
    if (flow.confirm.disabled) return;
    const view = flow;
    const { id, ticket } = view;
    view.busy = view.back.disabled = true;
    view.ticket = null;
    clearTimeout(view.timer);
    locks.set(id, "正在处理，请勿重复操作。");
    syncFlow();
    let message;
    try {
      const result = await api("delete", { id, confirmation: ticket });
      if (result?.deleted !== true || result.id !== id ||
          (result.action ?? "delete") !== view.operation) throw new Error();
      for (const [key, item] of pending) if (item.task?.id === id) pending.delete(key);
      tasks = tasks.filter(t => t.id !== id);
      locks.delete(id);
      message = view.operation === "forget" ? "已移除派中的记录，下载器和文件未变更。" :
        view.operation === "cleanup" ? "已清理残留文件并移除记录。" :
        view.empty ? "已停止并移除该任务，未删除文件。" : "已删除该任务和关联下载文件。";
    } catch (err) {
      if (err.rejected) {
        locks.delete(id);
        message = "删除未获确认，请核对任务和关联文件。";
      } else {
        message = deleteHint;
        locks.set(id, message);
      }
    } finally {
      if (flow === view) leaveEditor();
      report(message);
      render();
      // Discard any in-flight, pre-deletion snapshot and refresh without resubmitting.
      if (refreshing) refreshAgain = true;
      else refresh();
    }
  }
  function edit(task, action) {
    if (locks.has(task.id) || flow) return;
    const replacing = action === "replace";
    const name = safe(task.title, "NAS 下载");
    const back = button("text-link", "‹ 返回任务", leaveEditor);
    const reason = el("p", "help error");
    reason.setAttribute("role", "status");
    const confirm = button("primary nas-confirm", replacing ? "确认换源下载" : "确认切到 Motrix", commit);
    flow = { id: task.id, source: task.source_rid, action, confirm, reason };
    report("");
    list.hidden = overview.hidden = true;
    alertSummary.hidden = true;
    editor.hidden = false;
    const headline = replacing ? "换源" : "切到 Motrix";
    editor.replaceChildren(back, el("h3", "nas-editor-title", headline), el("p", "nas-origin", name));
    const policy = task.kind === "tv" ? "剧集仅下载，不交给电影库。" : "只有新任务会放入待入库目录。";
    editor.append(el("p", "nas-caution", "新任务将独立重新下载，不继承原进度。保留原下载，不会自动暂停。两份文件会分别占用空间。" + policy));
    if (replacing) {
      const view = flow;
      const target = el("label", "nas-target");
      const select = el("select");
      select.setAttribute("aria-label", "本次换源下载器");
      if (installed.includes("thunder")) select.add(new Option("迅雷", "thunder"));
      if (installed.includes("motrix")) select.add(new Option("Motrix", "motrix"));
      select.value = installed.includes(task.downloader) ? task.downloader : installed[0];
      const choose = () => {
        if (view !== flow || view.busy) return;
        view.downloader = select.value;
        confirm.textContent = "确认换源到 " + engineName(view.downloader);
      };
      choose();
      select.addEventListener("change", choose);
      target.append(el("span", "", "本次换源下载器"), select);
      editor.append(target);
      addSearch(flow, name);
    }
    editor.append(reason, confirm);
    body.scrollTop = 0;
    syncFlow();
    back.focus();
  }
  // This picker belongs to a single replacement, independent of the search default.
  function sourcePicker() {
    const api = window.piSources;
    if (!api?.options) return null;
    const select = el("select", "nas-source");
    select.setAttribute("aria-label", "本次换源的片源接口");
    select.add(new Option("全部来源", ""));
    const seen = new Set([""]);
    for (const option of api.options()) {
      const id = option?.id;
      const label = safe(option?.name, "", 80);
      if (!label || !id || typeof id !== "string" || id.length > 256 || seen.has(id)) continue;
      select.add(new Option(label, id));
      seen.add(id);
    }
    const current = api.get?.();
    select.value = seen.has(current) ? current : "";
    return select;
  }
  function addSearch(view, name) {
    const form = el("form", "nas-find");
    const source = sourcePicker();
    if (source) {
      const label = el("label", "nas-source-field");
      label.append(el("span", "", "本次搜索来源"), source);
      editor.append(label);
    }
    const query = el("input", "input");
    query.type = "search";
    query.setAttribute("aria-label", "换源搜索片名");
    query.placeholder = "输入片名";
    query.maxLength = 100;
    // Strip release metadata, alternate translations and trailing year from the suggested query.
    const stem = name.replace(/\s*[\[【](?:HDR|杜比|国[语英粤]|中[英字文]|简[繁中]|原[盘声]|多音轨|[\d.]+(?:p|k|gb)|高清|中字).*$/i, "")
      .replace(/\s*[(（](?:19|20)\d\d[)）]\s*$/, "")
      .replace(/^(.{1,48}[\u3400-\u9fff])\s+[a-zA-Z][a-zA-Z .'’-]*$/, "$1")
      .replace(/^([\u3400-\u9fff]{2,})\+([\u3400-\u9fff]{2,})$/, "$2")
      .trim();
    query.value = name === "NAS 下载" ? "" : (stem || name).slice(0, 100);
    query.autocomplete = "off";
    const search = el("button", "secondary", "搜索");
    search.type = "submit";
    const hint = el("p", "nas-detail", "可修改片名，搜索后选择一个新资源。");
    hint.setAttribute("role", "status");
    const results = el("div", "nas-results");
    let serial = 0;
    function reset() {
      serial++;
      view.searchRequest?.abort();
      results.replaceChildren();
      view.choice = null;
      search.disabled = !query.value.trim();
      syncFlow();
    }
    query.addEventListener("input", () => {
      reset();
      hint.textContent = "点击搜索查找资源。";
    });
    source?.addEventListener("change", () => {
      if (view !== flow || view.busy) return;
      reset();
      if (query.value.trim()) form.requestSubmit();
      else hint.textContent = "输入片名后点击搜索。";
    });
    form.addEventListener("submit", async e => {
      e.preventDefault();
      if (view !== flow || view.busy || search.disabled || !query.value.trim()) return;
      reset();
      const seq = serial;
      const sourceId = source?.value || "";
      view.searchRequest = new AbortController();
      search.disabled = true;
      hint.textContent = "正在查找其他资源…";
      try {
        const path = "/api/search?q=" + encodeURIComponent(query.value.trim()) +
          (sourceId ? "&source_id=" + encodeURIComponent(sourceId) : "");
        const data = await request(path, null, view.searchRequest);
        if (view !== flow || serial !== seq) return;
        const seen = new Set([view.source]);
        for (const item of data.items || []) {
          const label = safe(item?.name, safe(item?.title));
          if (!label || typeof item?.id !== "string" || !/^[\w:.-]{1,256}$/.test(item.id) || seen.has(item.id)) continue;
          if (sourceId && item.source_id && item.source_id !== sourceId) continue;
          const origin = item.source_id || sourceId;
          const sourceName = origin && safe(window.piSources?.name?.(origin), "", 80);
          seen.add(item.id);
          const row = button("nas-candidate", "", () => {
            if (view !== flow || view.busy || serial !== seq) return;
            view.choice = item.id;
            for (const option of results.children) option.setAttribute("aria-pressed", String(row === option));
            hint.textContent = sourceName ? "已选来源 · " + sourceName + "，请核对后确认。" : "已选择新资源，请核对后确认。";
            syncFlow();
          });
          row.setAttribute("aria-pressed", "false");
          const fields = [item.year, item.resolution, item.size].map(x => Number.isFinite(x) && x > 0 ? x : null);
          const [year, resolution, size] = fields;
          const info = [sourceName || (source && "来源未标注"), year, resolution && resolution + "p", size && amount(size)].filter(Boolean);
          row.append(el("span", "", label));
          if (info.length) row.append(el("small", "", info.join(" · ")));
          results.append(row);
        }
        const n = results.childElementCount;
        hint.textContent = n ? "找到 " + n + " 个备选资源，请选择。" :
          data.errors?.length ? "片源暂时不可用，请稍后重试。" : "没有其他可用资源，请调整片名。";
      } catch {
        if (view === flow && serial === seq) hint.textContent = "搜索失败，请稍后重试。";
      } finally {
        if (view === flow && serial === seq) {
          view.searchRequest = null;
          search.disabled = false;
        }
      }
    });
    form.append(query, search);
    editor.append(form, hint, results);
    // Looking up candidates is read-only. Never select or submit one implicitly.
    if (query.value) form.requestSubmit();
    else search.disabled = true;
  }

  async function commit() {
    if (!flow || flow.action === "delete" || flow.busy || locks.has(flow.id)) return;
    syncFlow();
    if (flow.confirm.disabled) return;
    const view = flow;
    view.busy = true;
    const { id, action, choice, downloader: target } = view;
    locks.set(id, "正在提交更换请求…");
    editor.querySelectorAll("input,button,select").forEach(node => { node.disabled = true; });
    syncFlow();
    let message;
    try {
      const data = await api(action, action === "replace" ? { id, rid: choice, downloader: target } : { id });
      if (data?.task?.id == null) throw new Error();
      const received = data.task;
      if (data.duplicate) {
        locks.delete(id);
        message = "该任务已存在，请核对原任务状态。";
      } else {
        locks.set(id, switchedHint);
        message = engineName(received.downloader) + " · " + statusName(received.status);
        if (choice) pending.set("r:" + choice, { task: received });
      }
      tasks = [received, ...tasks.filter(t => t.id !== received.id)];
    } catch (err) {
      if (err.rejected) {
        locks.delete(id);
        message = err.message;
      } else {
        message = "提交结果未知，请先核对下载器，避免重复下载。";
        locks.set(id, message);
      }
    } finally {
      if (flow === view) leaveEditor();
      report(message);
      render();
      refresh();
    }
  }

  function attention(task) {
    return stalled(task) || (task.auto_source && ["exhausted", "failed"].includes(task.auto_status) &&
      ["queued", "downloading", "paused", "error"].includes(task.status));
  }
  function needsReview(task) {
    return attention(task) || ["unknown", "error", "delete_check"].includes(task.status) ||
      ["failed", "partial", "unknown"].includes(libraryState(task)) ||
      (task.status === "complete" && !completed(task) && /待核对/.test(taskLabel(task)));
  }
  const rowIds = new WeakMap();
  function taskRow(task) {
    const done = completed(task);
    const review = needsReview(task);
    const row = el("li", "nas-task" + (stalled(task) ? " nas-stalled" : "") +
      (done ? " nas-done" : review ? " nas-review" : ""));
    rowIds.set(row, task.id);
    const meta = el("div", "row-sub nas-task-meta");
    const tone = done ? "ok" : review ? "warn" : "blue";
    const kindLabel = task.kind === "tv" ? "剧集" : task.kind === "movie" ? "电影" : "";
    const source = [engineName(task.downloader), kindLabel].filter(Boolean).join(" · ");
    meta.append(el("span", "badge " + tone, taskLabel(task)), el("span", "", source));
    if (stalled(task)) meta.append(el("span", "nas-stall-label", stallLabel(task)));
    const created = dateLabel(task.created_at);
    if (created) meta.append(el("span", "nas-created num", "创建 " + created));
    row.append(meta, el("h3", "row-title", safe(task.title, "NAS 下载")));
    const progress = percent(task);
    if (progress != null) {
      const bar = el("progress", "task-progress");
      bar.setAttribute("aria-label", "下载进度");
      bar.max = 100;
      bar.value = progress;
      const line = el("div", "nas-progress");
      line.append(bar, el("span", "num", progress.toFixed(2) + "%"));
      row.append(line);
    }
    const stats = metrics(task);
    if (stats.childElementCount) row.append(stats);
    const desc = task.status === "unknown" ? "请到下载器核对，避免重复提交。" : safe(task.message);
    const detail = task.status === "replaced" ? desc || "原任务保留，不再交接入库。" : desc;
    if (detail && task.status !== "published") row.append(el("p", "nas-detail", detail));
    const library = libraryState(task);
    if (library) {
      const checkedAt = dateLabel(task.library_checked_at, true);
      const parts = [library === "imported" ? "" : labels.published, safe(task.library_message),
        checkedAt ? "核验 " + checkedAt : ""].filter(Boolean);
      if (parts.length) row.append(el("p", "nas-detail nas-library", parts.join(" · ")));
    }
    if (task.auto_source) {
      const remaining = Number.isInteger(task.auto_remaining) && task.auto_remaining >= 0 ? task.auto_remaining : null;
      const watching = task.auto_status === "watching";
      const description = safe(task.auto_message, watching ? "自动换源" : "自动换源已停止");
      const suffix = watching && remaining != null ? " · 剩余 " + remaining + " 个候选" : "";
      row.append(el("p", "nas-detail pi-auto-state", description + suffix));
    }
    if (task.status === "deleting") return row;
    if (locks.has(task.id)) {
      row.append(el("p", "nas-detail", locks.get(task.id)));
    } else if (!stale) {
      const actions = el("div", "nas-changes");
      const changeable = !deleting(task) && task.status !== "replaced";
      if (changeable && task.can_switch === true && installed.includes("motrix")) actions.append(button("secondary btn-sm nas-switch", "切到 Motrix", () => edit(task, "switch")));
      if (changeable && task.can_replace === true) actions.append(button("ghost btn-sm nas-replace", "换源", () => edit(task, "replace")));
      if (canDelete(task)) {
        const caption = task.status === "delete_check" ? "重新核对并清理" :
          task.status === "replaced" ? "清理原任务" : "停止并删除";
        actions.append(button("text-link nas-delete", caption, () => previewDelete(task)));
      }
      if (actions.childElementCount) row.append(actions);
    }
    return row;
  }
  function renderPanel() {
    service.replaceChildren();
    for (const name of installed) {
      const state = !ready || stale ? "状态未知" : ready[name] ? "已就绪" : "未就绪";
      service.append(el("span", "badge " + (stale || !ready ? "" : ready[name] ? "ok" : "warn"), engineName(name) + " " + state));
    }
    warning.textContent = stale ? "暂时无法更新任务状态，请稍后刷新。" : "";
    warning.hidden = !stale;
    const blocked = tasks.filter(needsReview);
    const summary = blocked.length ? "有 " + blocked.length + " 个任务需要核对，已排在最前。" : "";
    if (alertSummary.textContent !== summary) alertSummary.textContent = summary;
    alertSummary.hidden = !blocked.length || !!flow;
    if (flow) {
      syncFlow();
      return;
    }
    const done = tasks.filter(completed);
    const other = tasks.filter(task => !completed(task) && !needsReview(task));
    const shown = [...blocked, ...other, ...(showCompleted.checked ? done : [])];
    finishedCount.textContent = String(done.length);
    const transferring = tasks.filter(t => t.status === "downloading");
    const speeds = transferring.filter(t => currentSample(t) && Number.isFinite(t.speed) && t.speed >= 0);
    const totalSpeed = speeds.reduce((sum,t) => sum + t.speed, 0);
    counters.replaceChildren(el("span", "", "下载中 " + transferring.length));
    if (speeds.length === transferring.length && speeds.length) {
      counters.append(el("span", "nas-total-speed", amount(totalSpeed) + "/s"));
    }
    const focus = document.activeElement;
    const focusedRow = focus?.closest(".nas-task");
    const control = ["nas-switch", "nas-replace", "nas-delete"].find(cls => focus?.classList.contains(cls));
    const cards = shown.map(taskRow);
    list.replaceChildren(...cards);
    if (focusedRow && control) {
      const item = cards.find(card => rowIds.get(card) === rowIds.get(focusedRow));
      (item?.querySelector("." + control) || showCompleted).focus({preventScroll:true});
    }
    if (!cards.length) {
      const empty = stale ? "未获取到任务" : !ready ? "正在读取任务…" :
        done.length ? "暂无进行中的任务。勾选「显示已完成」查看 " + done.length + " 条记录。" :
        "暂无任务。在搜片结果或想看列表中点「下载到 NAS」。";
      list.append(el("li", "empty-row", empty));
    }
  }
  function render() {
    const n = tasks.filter(t => running.has(t.status)).length;
    count.textContent = n ? "NAS 任务 " + n : "NAS 任务";
    const blocked = tasks.filter(attention);
    alertCount.hidden = !blocked.length;
    alertCount.textContent = blocked.length ? "停滞 " + blocked.length : "";
    topButton.classList.toggle("nas-attention", !!blocked.length);
    if (!stale) showStalls(blocked);
    dot.className = "status-dot " + (stale || tasks.some(needsReview) ? "warn" : n ? "blue" : "");
    if (panel.open) renderPanel();
    paintButtons();
  }
  async function refresh() {
    if (refreshing || (document.hidden && !alertsEnabled)) return;
    clearTimeout(pollTimer);
    refreshing = reload.disabled = true;
    try {
      const data = await api("tasks");
      if (refreshAgain) return;
      if (!Array.isArray(data?.tasks) || !data.ready) throw new Error();
      if (Array.isArray(data.engines)) {
        const active = ["thunder","motrix"].filter(k=>data.engines.includes(k));
        if (installed.join()!==active.join()) {
          installed=active;
          topButton.hidden=!installed.length;
          downloader = installed.length === 1 ? installed[0] : loadDownloader();
          if (!installed.length) autoSource = false;
          drawer.querySelectorAll(".nas-tools,.pi-pref,.nas-send,.nas-tv").forEach(n=>n.remove());
          mountRows();
          mountSettings();
        }
      }
      ready = data.ready;
      tasks = data.tasks.filter(t => t && t.id != null);
      const byId = new Map(tasks.map(t => [t.id, t]));
      for (const [id, message] of locks) {
        // Only a fresh server snapshot can authorize another preview. Never replay a receipt.
        if (message === deleteHint && (!byId.has(id) || canDelete(byId.get(id)))) locks.delete(id);
      }
      for (const t of tasks) if (t.status === "replaced" && locks.get(t.id) === switchedHint) locks.delete(t.id);
      for (const item of pending.values()) {
        if (item.task && byId.has(item.task.id)) item.task = byId.get(item.task.id);
      }
      stale = false;
    } catch {
      stale = true;
    } finally {
      refreshing = reload.disabled = false;
      if (refreshAgain) {
        refreshAgain = false;
        refresh();
        return;
      }
      if (installed.length) pollTimer = setTimeout(refresh, panel.open || tasks.some(t => running.has(t.status)) ? 6000 : 45000);
      render();
    }
  }
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refresh();
  });

  // Only an explicit downloader choice overrides the server's safe fallback policy.
  const engineKey = "pi.downloader.v1";
  function loadDownloader() {
    try {
      const found = localStorage.getItem(engineKey);
      if (Object.hasOwn(engines, found)) return found;
    } catch { /* Keep using the current page if storage is blocked. */ }
    return "auto";
  }
  let downloader = loadDownloader();
  let kind = "auto";
  let scope = "";
  function picker(label, options, initial, apply) {
    const select = el("select");
    select.setAttribute("aria-label", label);
    for (const [value, text] of Object.entries(options)) select.add(new Option(text, value));
    select.value = initial;
    const holder = el("label", "nas-choice");
    const text = el("span", "", options[initial]);
    select.addEventListener("change", () => {
      text.textContent = options[select.value];
      apply(select.value);
      paintButtons();
    });
    holder.append(text, select);
    return holder;
  }
  const prefKey = "pi.sources.v1";
  const languageNames = {zh:"中文（含字幕）","zh-Hans":"简中","zh-Hant":"繁中","zh-audio":"国语配音","zh-yue":"粤语",en:"英语",ja:"日语",ko:"韩语",fr:"法语",de:"德语",es:"西班牙语"};
  const patterns = {
    zh: /中字|中文字幕|中文|中英|双字|雙字|\b(chinese|chi|zho|zh)\b/i,
    "zh-Hans": /简中|简体|簡中|簡體|简繁|簡繁|(?:chs|zh[-_]hans)\b/i,
    "zh-Hant": /繁中|繁体|繁體|简繁|簡繁|(?:cht|zh[-_]hant)\b/i,
    "zh-audio": /国语|國語|普通话|普通話|国配|國配|国粤|國粵|国英|國英|\bmandarin\b/i,
    "zh-yue": /粤语|粵語|国粤|國粵|\b(cantonese|yue)\b/i,
    en: /英语|英語|英文|英字|中英|国英|國英|\b(english|eng)\b/i,
    ja: /日语|日語|日文|\b(japanese|jpn)\b/i,
    ko: /韩语|韓語|韩文|韓文|\b(korean|kor)\b/i,
    fr: /法语|法語|\b(french|fra|fre)\b/i,
    de: /德语|德語|\b(german|deu|ger)\b/i, es: /西班牙语|西班牙語|\b(spanish|spa)\b/i
  };
  function defaults() { return {qualities:[2160,1080], languages:[]}; }
  function loadPrefs() {
    try {
      const v = JSON.parse(localStorage.getItem(prefKey));
      const qualities = [2160,1080,720].filter(x => v.qualities.includes(x));
      const languages = Object.keys(patterns).filter(x => v.languages.includes(x));
      if (qualities.length) return {qualities,languages};
    } catch { /* Browser storage is optional. */ }
    return defaults();
  }
  let prefs = loadPrefs();
  let unfiltered = false;
  let autoSource = false;
  let installed = ["thunder", "motrix"];
  function engineOptions() {
    if (installed.length === 1) return { [installed[0]]: engineName(installed[0]) };
    return { auto: "自动 · 迅雷优先", thunder: "仅迅雷", motrix: "仅 Motrix" };
  }
  function settingsNote(text, warning = false) {
    const note = document.querySelector("#pi-download-settings .pi-default-note");
    if (note) {
      note.textContent = text;
      note.classList.toggle("warn", warning);
    }
  }
  function savePreference(key, value) {
    try {
      localStorage.setItem(key, value);
      settingsNote("已保存到本浏览器");
    } catch {
      settingsNote("无法保存，仅当前页面生效", true);
    }
  }
  function selectEngine(value) {
    const options = engineOptions();
    if (!installed.length || !Object.hasOwn(options, value)) return;
    downloader = value;
    savePreference(engineKey, value);
    const defaults = document.querySelector("#pi-download-settings .pi-default-engine");
    if (defaults) defaults.value = value;
    const current = drawer.querySelector(".nas-engine");
    if (current) {
      current.querySelector("select").value = value;
      current.querySelector("span").textContent = options[value];
    }
    paintButtons();
  }
  function sourceInfo(row) {
    const tags = (row.dataset.piTags || row.querySelector(".row-title")?.textContent || "").normalize("NFKC").replace(/_/g, " ");
    const parts = tags + " " + (row.querySelector(".row-sub")?.textContent || "");
    const quality = Number(row.dataset.piRes) || (/2160p?|\b4k\b|\buhd\b/i.test(parts) ? 2160 : /1080[pi]?/i.test(parts) ? 1080 : /720p?/i.test(parts) ? 720 : 0);
    const languages = Object.keys(patterns).filter(k => patterns[k].test(tags));
    if (languages.some(k=>k.startsWith("zh-"))) languages.push("zh");
    const allowed = prefs.qualities.includes(quality) && (!prefs.languages.length || prefs.languages.some(k=>languages.includes(k)));
    return {quality, languages, allowed, rid:row.querySelector(copySelector)?.dataset.rid};
  }
  function filterSources() {
    const block = drawer.querySelector(".pi-pref");
    if (!block) return;
    const rows = [...drawer.querySelectorAll(".row-item[data-row-rid]")];
    const info = rows.map(sourceInfo);
    const matches = info.filter(v => v.allowed).length;
    const languages = prefs.languages.map(k => languageNames[k]);
    const quality = prefs.qualities.map(n=>n===2160?"4K":n+"P").join(" / ");
    block.querySelector("summary").textContent = "片源偏好 · "+quality+" · "+(languages.length?languages.join("、"):"不限语言")+(autoSource?" · 自动换源已开启":"");
    rows.forEach((row,index)=> {
      row.hidden = !unfiltered && !info[index].allowed;
      if (row.hidden) row.setAttribute("aria-hidden","true"); else row.removeAttribute("aria-hidden");
    });
    const note = block.querySelector(".pi-match");
    const text = (unfiltered?"显示本页全部":"符合偏好")+" "+(unfiltered?rows.length:matches)+" / "+rows.length;
    note.textContent = matches || unfiltered ? text : "未找到符合偏好的片源，可调整偏好或查看全部。";
    const expand = block.querySelector(".pi-all");
    expand.hidden = matches === rows.length;
    expand.textContent = unfiltered ? "按偏好筛选" : "查看全部";
    const help = block.querySelector(".pi-auto-note");
    if (help) help.hidden = !autoSource;
  }
  function preferenceFields(inSettings) {
    const panelBody = el("div","pi-pref-body");
    function persist() {
      savePreference(prefKey, JSON.stringify(prefs));
      for (const input of document.querySelectorAll(".pi-pref-body .pi-chip input")) {
        if (input.name === "qualities") input.checked = prefs.qualities.includes(Number(input.value));
        if (input.name === "languages") input.checked = prefs.languages.includes(input.value);
        if (input.name === "auto") input.checked = autoSource;
      }
      unfiltered=false;
      filterSources();
    }
    function toggle(group,labelText,value,checked) {
      const label = el("label","pi-chip");
      const input = el("input");
      input.type = "checkbox";
      input.name = group;
      input.value = String(value);
      input.checked = checked;
      input.addEventListener("change",()=>{
        if (group==="auto") { autoSource=input.checked; filterSources(); return; }
        const choices=prefs[group];
        if (input.checked) choices.push(value);
        else if (group==="qualities" && choices.length===1) {
          input.checked=true;
          if (inSettings) settingsNote("请至少选择一种清晰度", true);
          else notify("请至少选择一种清晰度");
          return;
        } else prefs[group]=choices.filter(v=>v!==value);
        prefs.qualities.sort((a,b)=>b-a);
        persist();
      });
      label.append(input,el("span","",labelText));
      return label;
    }
    function group(label) {
      const line=el("fieldset","pi-pref-line");
      line.append(el("legend","",label));
      panelBody.append(line);
      return line;
    }
    const quality=group("画质 · 至少选择一项");
    for(const q of [2160,1080,720]) quality.append(toggle("qualities",q===2160?"4K":q+"P",q,prefs.qualities.includes(q)));
    const language=group("语言或字幕 · 多选匹配任一项，不选则不限");
    for(const [code,label] of Object.entries(languageNames)) language.append(toggle("languages",label,code,prefs.languages.includes(code)));
    if (!inSettings && installed.length) {
      const opt=toggle("auto","本次搜索的新任务连续 10 分钟无速度时自动换源",true,autoSource);
      opt.classList.add("pi-auto");
      panelBody.append(opt,el("p","pi-auto-note","仅尝试同一影片、同一下载器和所选画质与语言。未选语言时须与原片源语言标记一致。每次切换先暂停原任务并保留已有文件，最多尝试 3 个备用源，耗尽时提醒。"));
    }
    panelBody.append(button("text-link", inSettings ? "恢复默认画质和语言" : "恢复默认值",()=>{
      prefs=defaults();autoSource=false;
      persist();
    }));
    return panelBody;
  }
  function preferences() {
    const outer = el("div","pi-pref");
    const panel = el("details");
    const note = el("span","pi-match");
    note.setAttribute("role","status");
    const showAll = button("text-link pi-all","查看全部",()=>{unfiltered=!unfiltered;filterSources();});
    panel.append(el("summary"), preferenceFields(false));
    const short=el("div","pi-matches");
    short.append(note,showAll);
    outer.append(panel,short);
    return outer;
  }
  function mountSettings() {
    const host = document.getElementById("pi-download-settings");
    if (!host) return;
    const section = el("section", "setting-group pi-download-defaults");
    const heading = el("div", "setting-head");
    const note = el("span", "pi-default-note", "在本浏览器保存");
    note.setAttribute("role", "status");
    heading.append(el("h3", "setting-title", "下载源与下载器"));
    const source = document.querySelector("#pi-source-settings [data-pi-source-select]");
    if (source) {
      heading.append(button("text-link pi-source-jump", "选择搜索来源 ↓", () => {
        source.scrollIntoView?.({ block: "center" });
        source.focus({ preventScroll: true });
      }));
    }
    section.append(heading);
    if (installed.length) {
      const label = el("label", "pi-engine-field");
      const select = el("select", "pi-default-engine");
      select.setAttribute("aria-label", "默认 NAS 下载器");
      for (const [value, text] of Object.entries(engineOptions())) select.add(new Option(text, value));
      select.value = downloader;
      select.addEventListener("change", () => selectEngine(select.value));
      label.append(el("span", "", "默认下载器"), select);
      section.append(label, el("p", "help", installed.length === 1 ?
        "当前仅配置了 " + engineName(installed[0]) + "。" :
        "自动模式优先使用迅雷。仅在提交前确认迅雷不可用时，才会改用 Motrix。"));
    } else {
      section.append(el("p", "help", "未配置 NAS 下载器。可筛选片源、复制磁力或用本机下载器打开。"));
    }
    const fields = preferenceFields(true);
    fields.append(note);
    section.append(fields);
    const explanation = "偏好与搜索结果同步，不影响已有任务。";
    section.append(el("p", "pi-default-help", explanation + (installed.length ?
      "自动换源需每次在搜索结果的「片源偏好」中勾选，仅对本次新提交的任务生效。" : "")));
    host.replaceChildren(section);
  }
  window.addEventListener("pi-settings-rendered", mountSettings);
  function autoPlan(btn,rid) {
    if (!autoSource || !rid || !drawer.querySelector(".pi-pref")) return null;
    const primary=sourceInfo(btn.closest(".row-item"));
    if (!primary.allowed) return false;
    const candidates=[...drawer.querySelectorAll(".row-item[data-row-rid]")].map(sourceInfo)
      .filter(o=>o.rid && o.rid!==rid && o.allowed)
      .sort((a,b)=>b.quality-a.quality).map(o=>o.rid);
    return {qualities:prefs.qualities,languages:prefs.languages,candidates:[...new Set(candidates)].slice(0,20)};
  }
  function toolbar() {
    const tools = el("div", "nas-tools");
    const engine = picker("NAS 下载器", engineOptions(), downloader, selectEngine);
    engine.classList.add("nas-engine");
    engine.title = installed.length === 1 ? "当前仅配置 " + engineName(installed[0]) : "自动模式仅在提交前确认迅雷不可用时改用 Motrix";
    const type = picker("本列表资源类型", { auto: "按片名判断", movie: "电影待入库", tv: "剧集仅下载" }, kind, value => { kind = value; });
    type.title = "本列表按片名判断类型，可手动切换";
    tools.append(engine, type, button("text-link", "NAS 任务", openPanel), el("span", "nas-policy", "电影放入待入库目录，剧集仅下载"));
    return tools;
  }
  function kindFor(title) {
    if (kind !== "auto") return kind;
    const series = /(?:^|[^a-z0-9])(?:s\d{1,2}(?:e\d{1,4})?|ep?\d{1,4}|season[ ._-]*\d{1,2})(?![a-z0-9])|(?:第|全|共)\s*[零〇一二两三四五六七八九十百\d]+\s*[季集话]|\d+\s*集全|电视剧|连续剧|剧集|美剧|韩剧|日剧/i;
    return series.test(title) ? "tv" : "movie";
  }

  const copySelector = '[data-action="copy-magnet"][data-rid],[data-action="copy-raw-magnet"][data-magnet]';
  function resource(btn) {
    const row = btn.closest(".row-item");
    const source = row.querySelector(copySelector);
    const rid = source?.dataset.rid;
    const magnet = source?.dataset.magnet;
    const title = row.querySelector(".row-title")?.textContent || "";
    const hash = magnet?.match(/btih:([a-z0-9]{32,40})(?=&|$)/i)?.[1].toLowerCase();
    const keys = [];
    if (rid) keys.push("r:" + rid);
    if (hash) keys.push("h:" + hash);
    return { rid, magnet, title: safe(title, "NAS 下载"), kind: kindFor(title), keys,
      item: keys.map(k => pending.get(k)).find(Boolean) };
  }
  function paint(btn) {
    const { kind: category, item, keys } = resource(btn);
    const task = item?.task;
    const badge = btn.closest(".row-item").querySelector(".nas-tv");
    if (badge) badge.hidden = category !== "tv" || !!item;
    const busy = !!item?.busy;
    let text = "下载到 NAS";
    if (busy) text = "提交中…";
    else if (item) text = task?.status === "published" ? (libraryState(task) ? taskLabel(task) : "已交接") : statusName(task?.status);
    btn.disabled = busy || !keys.length;
    btn.classList.toggle("nas-sent", !!item && !busy);
    btn.title = item ? "查看 NAS 任务" : engineName(downloader) + " · " + (category === "tv" ? "剧集仅下载" : "电影放入待入库目录");
    if (btn.textContent !== text) btn.textContent = text;
  }
  function paintButtons() {
    drawer.querySelectorAll(".nas-send").forEach(paint);
  }
  async function submit(event) {
    const btn = event.currentTarget;
    const { rid, magnet, title, kind: category, keys, item } = resource(btn);
    if (item) {
      if (!item.busy) openPanel();
      return;
    }
    if (!keys.length) return;
    if (!stale && ready && !(downloader === "auto" ? ready.thunder || ready.motrix : ready[downloader])) {
      notify("所选下载器未就绪，请检查 NAS 任务或切换下载器");
      refresh();
      return;
    }
    const plan = autoPlan(btn,rid);
    if (plan === false) {notify("此来源不符合自动换源偏好，请改选来源或关闭自动换源");return;}
    const slot = { busy: true };
    for (const key of keys) pending.set(key, slot);
    paintButtons();
    try {
      const result = await api("download", { ...(rid ? { rid } : { magnet }), title, kind: category, downloader, ...(plan ? {auto_source:plan} : {}) });
      const task = result?.task;
      if (task?.id == null) throw new Error();
      slot.task = task;
      tasks = [task, ...tasks.filter(t => t.id !== task.id)];
      notify((result.duplicate ? "任务已存在 · " : "") + engineName(task.downloader) + " · " + statusName(task.status));
    } catch (err) {
      // A network/5xx failure may follow a successful dispatch. Never retry it automatically.
      if (err.rejected) {
        for (const key of keys) pending.delete(key);
        notify(err.message);
      } else {
        notify("提交结果未知，请核对 NAS 任务，避免重复下载");
      }
    } finally {
      slot.busy = false;
      render();
      refresh();
    }
  }

  function mountRows() {
    const heading = drawer.querySelector("#drawer-title")?.textContent || "";
    if (scope !== heading) { kind = "auto"; scope = heading; unfiltered = false; autoSource = false; }
    const sources = drawer.querySelectorAll(copySelector);
    const tools = drawer.querySelector(".nas-tools");
    if (!sources.length) {
      autoSource = false;
      tools?.remove();
      drawer.querySelector(".pi-pref")?.remove();
      return;
    }
    const head=drawer.querySelector(".drawer-head");
    if (!tools && installed.length) head?.after(toolbar());
    if (drawer.querySelector(".row-item[data-row-rid]") && !drawer.querySelector(".pi-pref")) {
      (drawer.querySelector(".nas-tools") || head)?.after(preferences());
    }
    filterSources();
    if (!installed.length) return;
    for (const source of sources) {
      const actions = source.closest(".row-actions");
      if (!actions || actions.querySelector(".nas-send")) continue;
      actions.classList.add("nas-actions");
      const btn = button("primary btn-sm nas-send", "下载到 NAS", submit);
      source.before(btn);
      const open = actions.querySelector('[data-action="open-magnet"]');
      if (open) open.textContent = "本机打开 ›";
      const row = actions.closest(".row-item");
      row.querySelector(".row-sub")?.append(el("span", "badge warn nas-tv", "剧集仅下载"));
      paint(btn);
    }
  }
  // Cue replaces drawer content on search, filter and watchlist refresh.
  const observer = new MutationObserver(records => {
    if (records.some(r => r.target === drawer || r.target.id === "sheet-list-slot" ||
      [...r.addedNodes].some(n => n.nodeType === 1 && (n.matches(".row-item") || n.querySelector(".row-item"))))) mountRows();
  });
  observer.observe(drawer, { childList: true, subtree: true });
  mountSettings();
  mountRows();
  refresh();
})();
