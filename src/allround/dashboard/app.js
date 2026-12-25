"use strict";

const $ = id => document.getElementById(id);
const view = $("view"), promptBox = $("prompt"), list = $("tasks");
const labels = {
  queued: "排队中", running: "执行中", completed: "已完成",
  failed: "失败", cancelled: "已取消", interrupted: "已中断",
};
const kinds = {
  observe: "观察", planning: "计划", action: "操作", success: "完成",
  verify: "复核", reply: "回复", warning: "提示", model: "模型",
};
const drafts = new Map();
const openSteps = new Map();
// Keep only the open panels. Never copy detail text to turns, drafts or storage.
const openDetails = new Map();
let mode, ready = false, sending = false, missing = false;
let timer, toastTimer, request, searchTimer;
let current = "", chats = [], turns = [], hasOlder = false, follow = true;
let chatPage = 1, lastNav = "", lastThread = "", showNewest = true;

function el(tag, cls, text) {
  const item = document.createElement(tag);
  if (cls) item.className = cls;
  if (text != null) item.textContent = text;
  return item;
}

function icon(name) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  const use = document.createElementNS(ns, "use");
  svg.setAttribute("aria-hidden", "true");
  if (name !== "logo") svg.setAttribute("class", "icon");
  use.setAttribute("href", "#" + name);
  svg.append(use);
  return svg;
}

function message(text) {
  clearTimeout(toastTimer);
  $("toast").textContent = text;
  $("toast").hidden = false;
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, 4500);
}

const clock = new Intl.DateTimeFormat("zh-CN", {
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
function timestamp(iso) {
  const date = new Date(iso);
  const time = el("time", "", clock.format(date));
  time.dateTime = iso;
  time.title = date.toLocaleString("zh-CN");
  return time;
}

function dayLabel(iso, group = false) {
  const d = new Date(iso), now = new Date();
  const midnight = x => Date.UTC(x.getFullYear(), x.getMonth(), x.getDate());
  const days = (midnight(now) - midnight(d)) / 86400000;
  if (days === 0 || days === 1) return days ? "昨天" : "今天";
  if (group && days < 7 && days > 0) return "过去 7 天";
  return d.toLocaleDateString("zh-CN", group
    ? {year: "numeric", month: "long"} : {year: "numeric", month: "long", day: "numeric"});
}

function controls() {
  $("submit").disabled = !ready || sending || missing || !promptBox.value.trim();
  for (const btn of document.querySelectorAll("[data-action]")) btn.disabled = !ready || sending;
}

function station(data) {
  if (mode && mode !== data.mode) {
    drafts.clear();
    promptBox.value = "";
    resetSearch();
    history.replaceState(null, "", location.pathname);
    select("", true);
    message("运行模式已切换，请重新确认任务。");
  }
  mode = data.mode;
  ready = data.ready && ["local", "live"].includes(mode);
  const live = mode === "live";
  document.body.dataset.mode = mode;
  $("mode").hidden = false;
  $("mode").textContent = live ? "桌面控制" : "内置指令";
  $("model-name").hidden = !live;
  $("model-name").textContent = $("model-name").title = data.model || "未设置模型";
  $("probe").textContent = live ? "测试视觉模型" : "测试任务链路";
  $("hint").textContent = live
    ? "测试视觉模型仅发送合成图。自由文字任务会发送桌面截图并操作电脑，按 Esc 可中断。"
    : "本地模式支持 5 条快捷指令。配置模型后可使用自由文字。";
  $("current-model").textContent = live
    ? "当前模型为 " + (data.model || "未设置") + "。"
    : "当前为本地模式。接入视觉模型后可用自然语言操作桌面。";
  $("resolution").textContent = data.screen ? data.screen.width + " × " + data.screen.height : "";
  $("connection").textContent = ready ? "服务在线" : "未就绪";
  $("connection").classList.toggle("online", ready);
  $("warning").hidden = ready;
  $("warning").textContent = ready ? "" : data.detail;
}

function showActive(task) {
  $("active").hidden = !task || (task.conversation_id === current && turns.some(t => t.id === task.id));
  if ($("active").hidden) return;
  $("active-link").href = "#" + task.conversation_id;
  $("active-link").textContent = "正在执行 · " + task.text;
  $("stop-active").dataset.action = "cancel";
  $("stop-active").dataset.id = task.id;
}

function sidebar() {
  const query = $("search").value.trim();
  const signature = JSON.stringify([chats, query, current, new Date().toDateString()]);
  if (lastNav === signature) return;
  lastNav = signature;
  const fragment = document.createDocumentFragment();
  let group;
  for (const chat of chats) {
    const when = dayLabel(chat.updated_at, true);
    if (group !== when) {
      group = when;
      fragment.append(el("h3", "", when));
    }
    const link = el("a");
    link.href = "#" + chat.id;
    link.title = chat.title;
    if (current === chat.id) link.setAttribute("aria-current", "page");
    const line = el("div");
    const meta = el("small");
    const date = new Date(chat.updated_at);
    const shortDate = when === "今天" || when === "昨天"
      ? clock.format(date).slice(0, 5) : date.toLocaleDateString("zh-CN");
    meta.append(shortDate + " · " + chat.task_count + " 轮 · ", el("span", chat.status, labels[chat.status]));
    line.append(el("strong", "", chat.title), meta);
    link.append(icon("chat"), line);
    fragment.append(link);
  }
  $("history").replaceChildren(fragment);
  $("no-history").hidden = chats.length > 0;
  $("no-history").textContent = query ? "没有找到相关会话" : "暂无会话记录";
}

function discardDetails(taskId) {
  for (const entry of openDetails.values()) {
    if (taskId === undefined || entry.taskId === taskId) entry.close();
  }
}

function modelDetail(taskId, eventId) {
  const key = taskId + ":" + eventId;
  // An ordinary progress update rebuilds the thread. Keep the panel's request
  // separate from the polling controller so new actions never refetch details.
  if (openDetails.has(key)) return openDetails.get(key).panel;

  const panel = el("div", "model-detail");
  const toggle = el("button", "model-toggle");
  toggle.type = "button";
  const body = el("div", "model-text");
  body.id = "model-text-" + taskId + "-" + eventId;
  body.setAttribute("role", "region");
  body.setAttribute("aria-label", "模型思考详情");
  body.tabIndex = 0;
  toggle.setAttribute("aria-controls", body.id);
  function expand(open) {
    toggle.setAttribute("aria-expanded", String(open));
    toggle.textContent = open ? "收起思考" : "展开思考";
    toggle.append(icon("down"));
    body.hidden = !open;
    body.textContent = open ? "正在读取…" : "";
    body.setAttribute("aria-busy", String(open));
  }
  expand(false);
  panel.append(toggle, body);
  toggle.onclick = async () => {
    if (!panel.isConnected) return;
    if (!body.hidden) {
      openDetails.get(key).close();
      scrolled();
      return;
    }
    const controller = new AbortController();
    const entry = {
      panel, body, taskId,
      close() {
        openDetails.delete(key);
        controller.abort();
        expand(false);
      },
    };
    openSteps.set(taskId, true);
    openDetails.set(key, entry);
    expand(true);
    const timeout = setTimeout(() => controller.abort(), 8000);
    try {
      const url = "/api/tasks/" + encodeURIComponent(taskId) +
        "/events/" + encodeURIComponent(eventId) + "/reasoning";
      const response = await fetch(url, {
        headers: {"X-AllRound": "1", "X-AllRound-Mode": mode},
        cache: "no-store", redirect: "error", signal: controller.signal,
      });
      if (!response.ok) throw Error(response.status);
      const data = await response.json();
      // A late result must not reopen a collapsed panel, even if the user has
      // already reopened this event or returned to this conversation.
      if (openDetails.get(key) !== entry) return;
      if (typeof data.reasoning !== "string" || !data.reasoning.trim()) throw Error();
      body.textContent = data.reasoning;
      body.setAttribute("aria-busy", "false");
    } catch {
      if (openDetails.get(key) !== entry) return;
      entry.close();
      message("无法读取模型思考详情，请重新展开后再试。");
    } finally {
      clearTimeout(timeout);
      if (panel.isConnected) scrolled();
    }
  };
  return panel;
}

function trace(task, latest) {
  const box = el("div", "trace");
  const toggle = el("button", "", "执行过程 · " + task.events.length + " 条记录");
  toggle.append(icon("down"));
  const steps = el("ol", "steps");
  for (const event of task.events) {
    const row = el("li", event.kind);
    row.append(el("b", "", kinds[event.kind] || "记录"), el("span", "", event.message),
               timestamp(event.created_at));
    if (event.kind === "model" && event.has_reasoning && event.id != null) {
      row.append(modelDetail(task.id, event.id));
    }
    steps.append(row);
  }
  function expand(open) {
    if (!open) discardDetails(task.id);
    steps.hidden = !open;
    toggle.setAttribute("aria-expanded", String(open));
  }
  expand(openSteps.get(task.id) ?? (latest || task.status === "running"));
  toggle.onclick = () => {
    openSteps.set(task.id, steps.hidden);
    expand(steps.hidden);
    scrolled();
  };
  box.append(toggle, steps);
  return box;
}

function turn(task, latest) {
  const row = el("article");
  row.dataset.id = task.id;
  row.append(el("p", "question", task.text), timestamp(task.created_at));
  const profile = el("div", "profile");
  profile.append(icon("logo"), el("strong", "", "AllRound"),
                 el("span", "state " + task.status, labels[task.status]));
  if (task.finished_at) profile.append(timestamp(task.finished_at));
  if (task.started_at && task.finished_at) {
    const elapsed = (Date.parse(task.finished_at) - Date.parse(task.started_at)) / 1000;
    if (elapsed >= 0) profile.append(el("span", "elapsed", "· 耗时 " + elapsed.toFixed(1) + " 秒"));
  }
  if (task.status !== "completed") {
    const active = task.status === "queued" || task.status === "running";
    const button = el("button", active ? "stop" : "", active ? (task.status === "running" ? "停止" : "取消") : "重试");
    button.dataset.action = active ? "cancel" : "retry";
    button.dataset.id = task.id;
    profile.append(button);
  }
  const answer = el("div", "answer");
  if (task.events?.length) answer.append(trace(task, latest));
  if (task.result) answer.append(el("p", "", task.result));
  if (task.error) answer.append(el("p", "error", task.error));
  row.append(profile, answer);
  return row;
}

function scrolled() {
  follow = view.scrollHeight - view.offsetHeight - view.scrollTop < 50;
  $("latest").hidden = follow;
}

function bottom() {
  view.scrollTop = view.scrollHeight;
  scrolled();
}

function renderThread() {
  const chat = chats.find(c => c.id === current);
  $("title").textContent = missing ? "无法打开会话" : chat?.title || turns[0]?.text || "新会话";
  $("meta").textContent = current && !missing
    ? "会话记录 · " + (chat?.task_count || turns.length + (hasOlder ? "+" : "")) + " 轮"
    : "Windows 工作站";
  promptBox.disabled = missing;
  promptBox.placeholder = missing ? "请先选择可用的会话" : mode === "live"
    ? (current ? "继续这段对话…" : "描述你想在电脑上完成的任务…")
    : "选择快捷指令，或在这里输入指令…";
  $("empty").hidden = turns.length > 0;
  $("intro").textContent = missing ? "未找到会话" : "开始新会话";
  $("intro-text").textContent = missing ? "请检查会话地址，或切换回创建它时的运行模式。"
    : "用桌面悬浮条下达任务，或在下方发送指令。执行过程和回复会保存在这台电脑上。";
  const signature = JSON.stringify([turns, hasOlder]);
  if (signature === lastThread) return;
  lastThread = signature;
  // Anchor the first visible turn when an older page is inserted or a step changes.
  const atBottom = follow;
  const anchor = [...list.children].find(a => a.getBoundingClientRect().bottom > view.getBoundingClientRect().top);
  const y = anchor?.getBoundingClientRect().top;
  const focused = document.activeElement;
  for (const entry of openDetails.values()) entry.scrollTop = entry.body.scrollTop;
  $("earlier").hidden = !hasOlder;
  const fragment = document.createDocumentFragment();
  let previous, replacement;
  for (const task of turns) {
    const row = turn(task, task === turns.at(-1));
    if (anchor?.dataset.id === task.id) replacement = row;
    const day = dayLabel(task.created_at);
    if (day !== previous) row.prepend(el("div", "day", day));
    previous = day;
    fragment.append(row);
  }
  list.replaceChildren(fragment);
  for (const entry of openDetails.values()) {
    if (!entry.panel.isConnected) entry.close();
    else {
      entry.body.scrollTop = entry.scrollTop;
      if (entry.panel.contains(focused)) focused.focus({preventScroll: true});
    }
  }
  if (atBottom) bottom();
  else if (replacement) view.scrollTop += replacement.getBoundingClientRect().top - y;
}

function select(id, auto = false) {
  discardDetails();
  if (current !== id) {
    if (promptBox.value) drafts.set(current, promptBox.value);
    else drafts.delete(current);
    promptBox.value = drafts.get(id) || "";
  }
  current = id;
  showNewest = auto;
  missing = hasOlder = false;
  follow = true;
  turns = [];
  lastThread = "";
  openSteps.clear();
  $("earlier").hidden = $("empty").hidden = $("latest").hidden = true;
  list.replaceChildren();
  $("title").textContent = id ? "正在读取会话…" : "新会话";
  $("meta").textContent = "";
  $("active").hidden = true;
  controls();
}

function fromHash() {
  const id = location.hash.slice(1);
  select(id === "new" ? "" : id, !id);
  drawer(false);
  refresh();
}

async function read(path, signal) {
  const response = await fetch(path, {signal, cache: "no-store"});
  if (response.status === 404) return null;
  if (!response.ok) throw Error(response.status);
  return response.json();
}

function chatUrl(page) {
  return "/api/conversations?" + new URLSearchParams({q: $("search").value.trim(), page});
}

function threadUrl() {
  return "/api/conversations/" + encodeURIComponent(current);
}

// Merge pages by ID. Keep already loaded history when polling the newest page.
function merge(first, second) {
  const ids = new Set(first.map(row => row.id));
  return first.concat(second.filter(row => !ids.has(row.id)));
}

async function refresh() {
  clearTimeout(timer);
  request?.abort();
  const reader = request = new AbortController();
  const limit = setTimeout(() => reader.abort(), 8000);
  let busy = false;
  try {
    const data = await read("/api/status", reader.signal);
    if (reader !== request) return;
    station(data);
    busy = Boolean(data.active_task || data.queue.running || data.queue.queued);
    const page = await read(chatUrl(1), reader.signal);
    if (reader !== request) return;
    chats = chatPage === 1 ? page.conversations : merge(page.conversations, chats);
    if (chatPage === 1) $("more-chats").hidden = !page.has_more;
    if (showNewest && !$("search").value.trim() && chats.length && !promptBox.value) {
      select(chats[0].id);
      history.replaceState(null, "", "#" + current);
    }
    sidebar();
    if (current) {
      const thread = /^[\w-]+$/.test(current) ? await read(threadUrl(), reader.signal) : null;
      if (reader !== request) return;
      missing = !thread;
      if (!thread || !thread.has_more || !turns.length) {
        turns = thread?.tasks || [];
        hasOlder = !!thread?.has_more;
      } else {
        const start = turns.findIndex(t => t.id === thread.tasks[0].id);
        if (start < 0) hasOlder = true;
        turns = turns.slice(0, Math.max(0, start)).concat(thread.tasks);
      }
    }
    renderThread();
    showActive(data.active_task);
  } catch {
    if (reader !== request) return;
    ready = false;
    $("connection").classList.remove("online");
    $("connection").textContent = "连接中断";
    $("warning").hidden = false;
    $("warning").textContent = "服务已断开。运行 start.bat 或 start-live.bat 后，页面会自动重连。";
  } finally {
    clearTimeout(limit);
    if (reader === request) {
      controls();
      if (!document.hidden) timer = setTimeout(refresh, busy ? 1000 : 4500);
    }
  }
}

async function more(older) {
  const button = $(older ? "earlier" : "more-chats");
  const id = current, search = $("search").value, initialMode = mode;
  const url = older ? threadUrl() + "?before=" + encodeURIComponent(turns[0].id) : chatUrl(chatPage + 1);
  button.disabled = true;
  try {
    const page = await read(url, AbortSignal.timeout(8000));
    if (mode !== initialMode || (older ? current !== id : search !== $("search").value)) return;
    if (older) {
      turns = merge(page.tasks, turns);
      hasOlder = page.has_more;
      follow = false;
      renderThread();
      scrolled();
    } else {
      chatPage = page.page;
      chats = merge(chats, page.conversations);
      button.hidden = !page.has_more;
      sidebar();
    }
  } catch {
    message("未能读取更多记录，请稍后重试。");
  } finally {
    button.disabled = false;
    controls();
  }
}

async function post(path, body) {
  if (!ready || sending || missing && body.text) return;
  const id = current, initialMode = mode;
  sending = true;
  controls();
  try {
    const response = await fetch(path, {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-AllRound": "1", "X-AllRound-Mode": mode},
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(10000),
    });
    const task = await response.json();
    if (!response.ok) {
      message(task.error || "操作失败，请刷新后再试。");
      return;
    }
    if (current !== id || initialMode !== mode) return;
    if (body.text && promptBox.value.trim() === body.text) promptBox.value = "";
    if (!path.endsWith("/cancel")) {
      if (!id) {
        resetSearch();
        history.replaceState(null, "", "#" + task.conversation_id);
        select(task.conversation_id);
      }
      follow = true;
    }
  } catch {
    message("未收到操作结果。请先核对会话记录，避免重复执行。");
  } finally {
    sending = false;
    await refresh();
  }
}

function resetSearch() {
  $("search").value = "";
  searchChanged();
}

function searchChanged() {
  clearTimeout(searchTimer);
  chatPage = 1;
  chats = [];
  $("more-chats").hidden = true;
  searchTimer = setTimeout(refresh, 220);
}

function drawer(open) {
  document.body.classList.toggle("drawer", open);
  $("shade").hidden = !open;
  $("open-side").setAttribute("aria-expanded", String(open));
}

function quick(open) {
  $("shortcuts").hidden = !open;
  $("quick").setAttribute("aria-expanded", String(open));
}

$("search").oninput = searchChanged;
$("more-chats").onclick = () => more(false);
$("earlier").onclick = () => more(true);
$("latest").onclick = bottom;
view.onscroll = scrolled;
$("new-chat").onclick = () => {
  resetSearch();
  history.pushState(null, "", "#new");
  fromHash();
  promptBox.focus();
};
$("open-side").onclick = () => drawer(true);
$("close-side").onclick = $("shade").onclick = $("history").onclick = () => drawer(false);
$("configure").onclick = () => $("guide").showModal();
$("dismiss").onclick = () => $("guide").close();
$("composer").onsubmit = event => {
  event.preventDefault();
  const text = promptBox.value.trim();
  if (text) post("/api/tasks", {text, conversation_id: current || null});
};
promptBox.oninput = controls;
promptBox.onkeydown = event => {
  if (!event.isComposing && event.key === "Enter" && event.ctrlKey) {
    event.preventDefault();
    $("composer").requestSubmit();
  }
};
$("quick").onclick = () => quick($("shortcuts").hidden);
$("shortcuts").onclick = event => {
  const button = event.target.closest("button");
  if (button) {
    promptBox.value = button.textContent;
    promptBox.focus();
    controls();
    quick(false);
  }
};
document.addEventListener("click", event => {
  if (!event.target.closest("#shortcut-wrap")) quick(false);
  const button = event.target.closest("[data-action]");
  if (button) post("/api/tasks/" + encodeURIComponent(button.dataset.id) + "/" + button.dataset.action, {});
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape") { quick(false); drawer(false); }
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) clearTimeout(timer);
  else refresh();
});
window.addEventListener("hashchange", fromHash);
window.addEventListener("pagehide", () => discardDetails());
fromHash();
