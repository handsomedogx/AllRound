"use strict";

const $ = id => document.getElementById(id);
const view = $("view"), promptBox = $("prompt"), list = $("tasks");
const labels = {
  queued: "排队中", running: "执行中", completed: "已完成",
  failed: "失败", cancelled: "已取消", interrupted: "已中断",
};
const kinds = {
  screenshot: "截图",
  observe: "观察", planning: "计划", action: "操作", success: "完成",
  verify: "复核", reply: "回复", warning: "提示", model: "模型",
};
const drafts = new Map();
const filePicker = $("file-picker");
let pendingFiles = [];
const openSteps = new Map();
// Keep only the open panels. Never copy detail text to turns, drafts or storage.
const openDetails = new Map();
const mode = "live"; // Required by the workstation API.
// Only the dedicated tunnel serves HTTPS. Authorization is enforced on its listener.
const remoteView = location.protocol === "https:";
document.body.classList.toggle("remote-view", remoteView);
$("remote-logout").hidden = !remoteView;
let ready = false, needsSetup = false, setupPrompted = false, supportsUploads = false;
let switchingBar = false;
let sending = false, missing = false;
let timer, toastTimer, request, searchTimer;
let current = "", chats = [], turns = [], hasOlder = false, follow = true;
const recent = {query: "", pages: 1}, archived = {query: "", pages: 1};
let collection = recent, threadArchived = false, alignCollection = false, selection = 0;
const picked = new Set();
const batchLimit = 500;
let selecting = false, changingChats = false;
let lastNav = "", lastThread = "", showNewest = true;
let threadTitle = "", stoppingId;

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

// A draft can choose a target. Existing conversations always keep their original device.
let newTarget = "windows", choiceRequest, choiceHint = "", draftSerial = "";

function resetRoute() {
  choiceRequest?.abort();
  choiceRequest = null;
  newTarget = "windows";
  $("new-target").querySelector("input").checked = true;
  $("new-phone").replaceChildren();
  choiceHint = draftSerial = "";
}

function destination() {
  if (!ready) return null;
  if (!current) {
    if (newTarget === "windows") return {target: "windows", serial: ""};
    const serial = $("new-phone").value;
    return serial && !choiceRequest ? {target: newTarget, serial} : null;
  }
  const task = turns[0];
  if (task?.conversation_id !== current) return null;
  if (["android", "cooperative"].includes(task.target) && task.serial) {
    return {target: task.target, serial: task.serial};
  }
  return task.target === "windows" ? {target: "windows", serial: ""} : null;
}

function fileSize(bytes) {
  if (bytes < 1024) return bytes + " B";
  return bytes < 1048576 ? (bytes / 1024).toFixed(1) + " KiB" : (bytes / 1048576).toFixed(1) + " MiB";
}

function fileItem({name, size}, remove) {
  const item = el("div", "file-item");
  item.title = name;
  item.append(icon("clip-icon"), el("bdi", "", name), el("small", "", fileSize(size)));
  if (remove) {
    const button = el("button");
    button.type = "button";
    button.setAttribute("aria-label", "移除附件「" + name + "」");
    button.append(icon("close"));
    button.onclick = remove;
    item.append(button);
  }
  return item;
}

function setFiles(files) {
  pendingFiles = files;
  $("pending-files").hidden = !files.length;
  const total = files.reduce((sum, file) => sum + file.size, 0);
  $("file-summary").textContent = files.length + "/5 个附件 · " + fileSize(total) +
    " / 16 MiB · 仅本轮使用，图片将发送给模型";
  $("file-list").replaceChildren(...files.map(file => fileItem(file, () => {
    setFiles(pendingFiles.filter(other => other !== file));
    controls();
    $("attach").focus();
  })));
}

function addFiles(files, pasted = false) {
  if (!files.length || sending || changingChats) return;
  if (!supportsUploads) return message("请重启工作站以启用附件。");
  if (destination()?.target !== "windows" || missing) return message("请在 Windows 任务中添加附件。");
  if (pendingFiles.length + files.length > 5) return message("每次最多添加 5 个附件。");
  const allowed = filePicker.accept.split(",");
  const next = [...pendingFiles];
  for (const file of files) {
    const ext = file.name.slice(file.name.lastIndexOf(".")).toLowerCase();
    if (!allowed.includes(ext)) return message("不支持此格式。可添加常见图片、Office 文档、PDF、文本或 ZIP。");
    if (!file.size) return message("无法添加空文件。");
    let name = file.name;
    const exists = () => next.some(f => f.name.normalize().toLowerCase() === name.normalize().toLowerCase());
    // Clipboard screenshots often all have the same browser-generated name.
    if (pasted && file.type.startsWith("image/")) {
      for (let n = 2; exists(); n++) name = file.name.slice(0, -ext.length) + " (" + n + ")" + ext;
    }
    if ([...name].length > 140 || name.startsWith(".") || name !== name.trim() || /[<>:"/\\|?*]/.test(name)) {
      return message("请使用有效的 Windows 文件名，最多 140 字。");
    }
    if (exists()) return message("附件重名，请先重命名。");
    next.push(name === file.name ? file : new File([file], name, {type: file.type}));
  }
  if (next.reduce((sum, file) => sum + file.size, 0) > 16 * 1024 * 1024) {
    return message("附件合计不能超过 16 MiB。");
  }
  showNewest = false;
  quick(false);
  setFiles(next);
  $("file-list").scrollTop = $("file-list").scrollHeight;
  controls();
  promptBox.focus();
}

function encodeFile(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve({name: file.name, data: reader.result.split(",")[1]});
    reader.onerror = reader.onabort = reject;
    reader.readAsDataURL(file);
  });
}

function controls() {
  const locked = !ready || sending || changingChats;
  const route = destination();
  $("attach").hidden = route?.target !== "windows";
  $("attach").disabled = locked || !supportsUploads || missing || pendingFiles.length >= 5;
  for (const button of $("file-list").querySelectorAll("button")) button.disabled = sending || changingChats;
  $("quick").disabled = locked || !!pendingFiles.length;
  $("submit").disabled = locked || missing || !route || !promptBox.value.trim();
  $("new-target").disabled = $("new-manage").disabled = !ready || sending;
  $("new-phone").disabled = $("new-refresh").disabled = !ready || sending || !!choiceRequest;
  $("conversation-open").disabled = locked || selecting;
  $("multi-toggle").disabled = selecting ? changingChats : locked || !chats.length;
  for (const btn of document.querySelectorAll(".chat-manage, #conversation-menu button, #conversation-apply")) {
    btn.disabled = locked;
  }
  $("conversation-name").readOnly = changingChats;
  $("search").disabled = $("recent-chats").disabled = $("archived-chats").disabled = changingChats;
  if (selecting) updateSelection();
  for (const btn of document.querySelectorAll("[data-action]")) {
    btn.disabled = !ready || sending || btn.dataset.id === stoppingId;
  }
}

function station(data) {
  if (data.mode !== mode) throw Error("工作站版本不兼容。");
  supportsUploads = data.web_attachments === true;
  $("tunnel-indicator").hidden = remoteView || !data.tunnel_running;
  if (!remoteView && !$("tunnel-settings").open) $("tunnel-state").textContent = data.tunnel_running ? "运行中" : "已关闭";
  needsSetup = !!data.needs_setup;
  ready = !!data.ready && !needsSetup;
  if (!switchingBar) {
    $("bar-enabled").setAttribute("aria-checked", String(data.bar_enabled === true));
    $("bar-enabled").disabled = !ready;
  }
  $("configure").disabled = !ready && !needsSetup;
  $("mail-open").disabled = $("wechat-open").disabled = !ready;
  $("settings-open").disabled = !ready;
  $("schedules-open").disabled = $("schedules-mobile").disabled = !ready;
  if (needsSetup) {
    for (const dialog of [mailDialog, wechatDialog, settingsDialog, schedulesDialog]) {
      if (dialog.open) dialog.close();
    }
    if (!setupPrompted) {
      setupPrompted = true;
      if (!modelDialog.open) $("configure").click();
    }
  }
  if (!remoteView && !modelDialog.open) {
    if (location.hash === "#model") $("configure").click();
    if (ready && location.hash === "#mail" && !mailDialog.open) $("mail-open").click();
    if (ready && location.hash === "#wechat" && !wechatDialog.open) $("wechat-open").click();
    if (ready && location.hash === "#settings" && !settingsDialog.open) $("settings-open").click();
    if (ready && location.hash === "#schedules" && !schedulesDialog.open) $("schedules-open").click();
  }
  $("model-name").hidden = !data.model;
  $("model-name").textContent = $("model-name").title = data.model || "";
  $("resolution").textContent = data.screen ? data.screen.width + " × " + data.screen.height : "";
  $("connection").textContent = ready ? "服务在线" : needsSetup ? "待配置模型" : "未就绪";
  $("connection").classList.toggle("online", ready);
  stoppingId = data.stopping_id;
  const queue = (stoppingId ? "停止中" : data.active_task || data.queue?.running ? "执行中" : "空闲") +
    " · 排队 " + (data.queue?.queued || 0);
  const minutes = Math.floor((data.uptime_s || 0) / 60);
  const uptime = minutes >= 60 ? Math.floor(minutes / 60) + " 小时 " + minutes % 60 + " 分钟"
    : minutes ? minutes + " 分钟" : "不到 1 分钟";
  $("queue-status").textContent = ready ? queue : "";
  $("system-status").textContent = $("connection").textContent + " · " + queue;
  $("system-info").textContent = "AllRound " + (data.app_version || "") + " · 已运行 " + uptime;
  $("preview-state").hidden = !!data.preview_available;
  $("preview-state").textContent = "需在「模型配置 → 高级设置」中开启思考记录。";
  $("warning").hidden = ready && supportsUploads;
  $("warning").textContent = ready ? "请重启工作站以启用附件和远程访问。" : data.detail;
}

function deviceLabel(task, compact = false) {
  if (task.target === "cooperative") return compact ? "协同" : "Windows 与手机 " + task.serial + " 协同";
  if (task.target === "android") return compact ? "手机" : "手机 " + task.serial;
  return "Windows";
}

function showActive(task) {
  $("active").hidden = !task;
  if ($("active").hidden) return;
  const stopping = task.id === stoppingId;
  $("active-link").href = "#" + task.conversation_id;
  $("active-link").textContent = deviceLabel(task) + (stopping ? " 正在停止 · " : " 正在执行 · ") + task.text;
  $("stop-active").textContent = stopping ? "停止中…" : "停止任务";
  $("stop-active").dataset.action = "cancel";
  $("stop-active").dataset.id = task.id;
}

function sidebar() {
  const query = collection.query.trim();
  const signature = JSON.stringify([collection === archived, chats, query, current, selecting, new Date().toDateString()]);
  if (lastNav === signature) return;
  lastNav = signature;
  if (selecting) {
    const listed = new Set(chats.map(c => c.id));
    for (const id of picked) if (!listed.has(id)) picked.delete(id);
  }
  const fragment = document.createDocumentFragment();
  const focused = document.activeElement?.dataset?.history;
  let group, restore;
  for (const chat of chats) {
    const when = dayLabel(chat.updated_at, true);
    if (group !== when) {
      group = when;
      fragment.append(el("h3", "", when));
    }
    const row = el("div", "chat-row");
    const line = el("span", "chat-text");
    const meta = el("small");
    const date = new Date(chat.updated_at);
    const shortDate = when === "今天" || when === "昨天"
      ? clock.format(date).slice(0, 5) : date.toLocaleDateString("zh-CN");
    meta.append(deviceLabel(chat, true) + " · ", shortDate + " · " + chat.task_count + " 轮 · ",
                el("span", chat.status, labels[chat.status]));
    line.append(el("strong", "", chat.title), meta);
    if (selecting) {
      const label = el("label"), box = el("input");
      box.type = "checkbox";
      box.checked = picked.has(chat.id);
      box.dataset.history = chat.id;
      box.onchange = () => {
        if (box.checked && picked.size >= batchLimit) {
          box.checked = false;
          message("每次最多选择 " + batchLimit + " 个会话。");
          return;
        }
        if (box.checked) picked.add(chat.id);
        else picked.delete(chat.id);
        updateSelection();
      };
      if (focused === chat.id) restore = box;
      label.append(box, line);
      row.append(label);
      fragment.append(row);
      continue;
    }
    const link = el("a");
    link.href = "#" + chat.id;
    link.dataset.history = chat.id;
    link.onclick = () => drawer(false);
    link.title = deviceLabel(chat) + " · " + chat.title;
    if (current === chat.id) link.setAttribute("aria-current", "page");
    link.append(icon("chat"), line);
    const manage = el("button", "chat-manage");
    manage.title = "管理会话";
    manage.setAttribute("aria-label", "管理会话「" + chat.title + "」");
    manage.setAttribute("aria-haspopup", "menu");
    manage.setAttribute("aria-controls", "conversation-menu");
    manage.setAttribute("aria-expanded", "false");
    manage.dataset.history = "manage-" + chat.id;
    manage.append(icon("more-icon"));
    manage.onclick = () => openConversation(chat, manage);
    if (focused === link.dataset.history) restore = link;
    if (focused === manage.dataset.history) restore = manage;
    row.append(link, manage);
    fragment.append(row);
  }
  $("history").replaceChildren(fragment);
  $("no-history").hidden = chats.length > 0;
  $("no-history").textContent = query ? "没有找到相关会话" : collection === archived ? "暂无已归档会话" : "暂无最近会话";
  restore?.focus({preventScroll: true});
}

function discardDetails(taskId) {
  for (const entry of openDetails.values()) {
    if (taskId === undefined || entry.taskId === taskId) entry.close();
  }
}

function eventDetail(taskId, eventId, field) {
  const key = taskId + ":" + eventId + ":" + field;
  const reasoning = field === "reasoning";
  const label = reasoning ? "模型思考详情" : "操作收发详情";
  // An ordinary progress update rebuilds the thread. Keep the panel's request
  // separate from the polling controller so new actions never refetch details.
  if (openDetails.has(key)) return openDetails.get(key).panel;

  const panel = el("div", "model-detail");
  const toggle = el("button", "model-toggle");
  toggle.type = "button";
  const body = el("div", "model-text");
  body.id = field + "-" + taskId + "-" + eventId;
  body.setAttribute("role", "region");
  body.setAttribute("aria-label", label);
  body.tabIndex = 0;
  toggle.setAttribute("aria-controls", body.id);
  function expand(open) {
    toggle.setAttribute("aria-expanded", String(open));
    toggle.textContent = reasoning ? (open ? "收起思考" : "展开思考") : (open ? "收起详情" : "查看详情");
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
        "/events/" + encodeURIComponent(eventId) + "/" + field;
      const response = await fetch(url, {
        headers: {"X-AllRound": "1", "X-AllRound-Mode": mode},
        cache: "no-store", redirect: "error", signal: controller.signal,
      });
      if (!response.ok) throw Error(response.status);
      const data = await response.json();
      // A late result must not reopen a collapsed panel, even if the user has
      // already reopened this event or returned to this conversation.
      if (openDetails.get(key) !== entry) return;
      if (typeof data[field] !== "string" || !data[field].trim()) throw Error();
      body.textContent = data[field];
      body.setAttribute("aria-busy", "false");
    } catch {
      if (openDetails.get(key) !== entry) return;
      entry.close();
      message("无法读取" + label + "，请重新展开后再试。");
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
    if (!remoteView && event.has_detail === true && event.id != null) {
      row.append(eventDetail(task.id, event.id, "detail"));
    }
    if (!remoteView && event.kind === "model" && event.has_reasoning && event.id != null) {
      row.append(eventDetail(task.id, event.id, "reasoning"));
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

function phoneScreenshot(taskId, eventId) {
  const id = "screenshot-" + taskId + "-" + eventId;
  const existing = document.getElementById(id);
  if (existing) return existing;
  const button = el("button", "chat-screenshot", "正在读取手机截图…");
  button.id = id;
  button.type = "button";
  button.setAttribute("aria-label", "放大或缩小手机截图");
  async function load() {
    button.disabled = true;
    try {
      const path = "/api/tasks/" + encodeURIComponent(taskId) + "/events/" + eventId + "/screenshot";
      const {screenshot} = await consoleRequest(path, null, AbortSignal.timeout(15000));
      if (!screenshot?.startsWith("data:image/jpeg;base64,")) throw Error();
      const image = el("img");
      image.alt = "手机截图";
      image.onload = () => { if (follow && button.isConnected) bottom(); };
      image.src = screenshot;
      button.replaceChildren(image);
      button.onclick = () => button.classList.toggle("large");
    } catch {
      button.textContent = "截图读取失败，点击重试";
      button.onclick = load;
    } finally {
      button.disabled = false;
    }
  }
  load();
  return button;
}

function turn(task, latest) {
  const row = el("article");
  row.dataset.id = task.id;
  row.append(el("p", "question", task.text));
  if (task.attachments?.length) {
    const files = el("div", "file-list");
    files.append(...task.attachments.map(file => fileItem(file)));
    row.append(files);
  }
  row.append(timestamp(task.created_at));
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
  for (const event of task.events || []) {
    if (event.kind === "screenshot") answer.append(phoneScreenshot(task.id, event.id));
  }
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

let mirror = null;
let mirrorDevicesLoaded = false;
const mirrorMenu = $("mirror-serial");
function selectMirror(serial) {
  if (serial && !Array.from(mirrorMenu.options).some(option => option.value === serial)) {
    const option = el("option", "", serial);
    option.value = serial;
    mirrorMenu.append(option);
  }
  mirrorMenu.value = serial;
  mirrorMenu.title = serial;
  if (mirror?.serial === serial) return;
  if (powerConfirm.open) powerConfirm.close();
  if (mirror) stopStream(mirror);
  clearTimeout(mirror?.timer);
  mirror = serial ? {serial, playing: false, running: false, version: 0} : null;
  resetMirror(serial ? "仅在本机显示" : "请先选择投屏手机");
  $("mirror-play").disabled = !serial;
  if (mirror) pollMirror(mirror, "status");
}
function updateMirrorDevices(data) {
  if (remoteView) return;
  const phones = phoneOptions(data, mirrorMenu, true);
  const preferred = phones.find(phone => phone.serial === data.default_serial);
  const fallback = preferred || (phones.length === 1 && !data.default_serial ? phones[0] : null);
  selectMirror(destination()?.serial || mirror?.serial || fallback?.serial || "");
  if (!mirror) $("mirror-note").textContent = data.error ||
    (phones.length ? "请先选择投屏手机" : "未发现在线手机，请在设备管理中连接");
}
async function refreshMirrorDevices() {
  if (remoteView || $("mirror-refresh").disabled) return;
  $("mirror-refresh").disabled = true;
  try {
    updateMirrorDevices(await workRequest("/api/phones", null, AbortSignal.timeout(15000)));
  } catch (error) {
    if (!mirror) selectMirror("");
    $("mirror-state").textContent = error.message;
  } finally {
    $("mirror-refresh").disabled = false;
  }
}
mirrorMenu.onchange = () => selectMirror(mirrorMenu.value);
$("mirror-refresh").onclick = refreshMirrorDevices;
function renderMirror(serial) {
  if (remoteView || !ready) return;
  $("mirror").hidden = $("mirror-toggle").hidden = false;
  mirrorMenu.disabled = !!serial;
  if (serial && serial !== mirror?.serial) selectMirror(serial);
  if (!mirrorDevicesLoaded) {
    mirrorDevicesLoaded = true;
    if (!mirror) selectMirror("");
    refreshMirrorDevices();
  }
}
function resetMirror(note = "仅在本机显示") {
  $("mirror-image").hidden = true;
  $("mirror-image").width = 0;
  $("mirror-empty").hidden = false;
  $("mirror-note").textContent = note;
  $("mirror-play").textContent = "开始投屏";
  $("mirror-state").textContent = "";
  $("mirror-play").disabled = false;
  $("mirror-power").disabled = true;
  $("mirror-power").textContent = "开启关屏值守";
}
async function pollMirror(session, action) {
  clearTimeout(session.timer);
  const version = ++session.version;
  const active = () => session === mirror && version === session.version;
  const changing = action === "start" || action === "stop";
  if (changing) {
    $("mirror-power").disabled = $("mirror-play").disabled = true;
    $("mirror-state").textContent = action === "start" ? "正在关屏并验证保活…" : "正在恢复屏幕设置…";
  }
  try {
    const data = await workRequest("/api/phone-panel", {serial: session.serial, action},
      AbortSignal.timeout(changing ? 45000 : 20000));
    if (!active()) return;
    session.running = data.running;
    if (session.running && powerConfirm.open) powerConfirm.close();
    mirrorStatus(session);
  } catch (error) {
    if (!active()) return;
    $("mirror-state").textContent = error.message;
  }
  if (!active()) return;
  $("mirror-play").disabled = $("mirror-power").disabled = false;
  $("mirror-power").textContent = session.running ? "结束关屏值守" : "开启关屏值守";
  session.timer = setTimeout(() => {
    if (active()) pollMirror(session, "status");
  }, 6000);
}
const screenCanvas = $("mirror-image");
function mirrorStatus(session) {
  $("mirror-state").textContent = (session.running ? "关屏值守中" : "值守已关闭") +
    (session.playing ? " · 左键点击或拖动" : " · 本机投屏");
}
function stopStream(session, note = "投屏已停止") {
  const socket = session.socket;
  session.playing = false;
  session.pointer = session.socket = null;
  clearTimeout(session.timeout);
  socket?.close();
  if (session.decoder && session.decoder.state !== "closed") session.decoder.close();
  session.decoder = null;
  screenCanvas.hidden = true;
  screenCanvas.width = 0;
  $("mirror-empty").hidden = false;
  $("mirror-note").textContent = note;
  $("mirror-play").textContent = "开始投屏";
  mirrorStatus(session);
}
function startStream(session) {
  if (!window.VideoDecoder) return stopStream(session, "请使用支持 WebCodecs 的新版 Edge 或 Chrome。");
  const socket = session.socket = new WebSocket("ws://" + location.host + "/api/mirror");
  const active = () => mirror === session && session.socket === socket;
  const fail = message => { if (active()) stopStream(session, message); };
  session.playing = true;
  mirrorStatus(session);
  $("mirror-play").textContent = "停止投屏";
  $("mirror-note").textContent = "正在连接 scrcpy…";
  session.timeout = setTimeout(() => fail("等待画面超时，请重新投屏。"), 20000);
  socket.binaryType = "arraybuffer";
  socket.onopen = () => { if (active()) socket.send(JSON.stringify(session.serial)); };
  socket.onclose = () => fail("投屏已断开，请检查连接后重试。");
  socket.onmessage = event => {
    if (!active()) return;
    if (typeof event.data === "string") {
      const meta = JSON.parse(event.data);
      if (meta.error) return fail(meta.error);
      if (meta.notice) { $("mirror-state").textContent = meta.notice; return; }
      session.pointer = null;
      if (session.decoder && session.decoder.state !== "closed") session.decoder.close();
      screenCanvas.hidden = true;
      [screenCanvas.width, screenCanvas.height] = meta.size;
      const decoder = session.decoder = new VideoDecoder({
        output(frame) {
          try {
            if (!active() || session.decoder !== decoder) return;
            clearTimeout(session.timeout);
            screenCanvas.getContext("2d").drawImage(frame, 0, 0, screenCanvas.width, screenCanvas.height);
            screenCanvas.hidden = false;
            $("mirror-empty").hidden = true;
          } finally { frame.close(); }
        },
        error: () => fail("H.264 解码失败，请检查浏览器的视频支持。")
      });
      decoder.configure({codec: "avc1.42E01F", optimizeForLatency: true});
      return;
    }
    const bytes = new Uint8Array(event.data);
    session.decoder.decode(new EncodedVideoChunk({
      timestamp: Math.round(performance.now() * 1000), type: bytes[0] ? "key" : "delta", data: bytes.subarray(1)
    }));
  };
}
function mirrorPointer(event, action) {
  const session = mirror;
  if (!session?.playing || screenCanvas.hidden || session.socket.readyState !== 1) return;
  if (action === 0 ? event.button !== 0 || session.pointer != null : event.pointerId !== session.pointer) return;
  const rect = screenCanvas.getBoundingClientRect();
  const {width: w, height: h} = screenCanvas;
  const scale = Math.min(rect.width / w, rect.height / h);
  if (!scale) return;
  const x = Math.floor((event.clientX - rect.left - rect.width / 2) / scale + w / 2);
  const y = Math.floor((event.clientY - rect.top - rect.height / 2) / scale + h / 2);
  if (!action) {
    if (x < 0 || x >= w || y < 0 || y >= h) return;
    session.pointer = event.pointerId;
    screenCanvas.setPointerCapture(event.pointerId);
  }
  event.preventDefault();
  if (action === 1 || action === 3) session.pointer = null;
  session.socket.send(JSON.stringify([action, Math.max(0, Math.min(x, w-1)), Math.max(0, Math.min(y, h-1)), w, h]));
}
screenCanvas.onpointerdown = event => mirrorPointer(event, 0);
screenCanvas.onpointermove = event => mirrorPointer(event, 2);
screenCanvas.onpointerup = event => mirrorPointer(event, 1);
screenCanvas.onpointercancel = screenCanvas.onlostpointercapture = event => mirrorPointer(event, 3);
$("mirror-manage").onclick = () => $("new-manage").click();
$("mirror-play").onclick = () => mirror.playing ? stopStream(mirror) : startStream(mirror);
const powerConfirm = $("power-confirm");
const powerButton = $("mirror-power");
function positionPowerConfirm() {
  if (!powerConfirm.open) return;
  const rect = powerButton.getBoundingClientRect();
  if (!rect.width || rect.bottom < 0 || rect.top > innerHeight) return powerConfirm.close();
  const above = rect.top - 18, below = innerHeight - rect.bottom - 18;
  powerConfirm.style.maxHeight = Math.max(above, below) + "px";
  powerConfirm.style.left = Math.max(8, rect.right - powerConfirm.offsetWidth) + "px";
  powerConfirm.style.top = (above >= below ? rect.top - 10 - powerConfirm.offsetHeight : rect.bottom + 10) + "px";
}
powerButton.onclick = () => {
  if (!mirror) return;
  if (mirror.running) return pollMirror(mirror, "stop");
  const target = mirror;
  $("power-device").textContent = mirrorMenu.selectedOptions[0]?.textContent || target.serial;
  $("power-accept").onclick = () => {
    if (!powerConfirm.open) return;
    powerConfirm.close();
    if (mirror === target && !target.running && ready) pollMirror(target, "start");
  };
  powerConfirm.showModal();
  powerConfirm.scrollTop = 0;
  positionPowerConfirm();
};
$("power-cancel").onclick = () => powerConfirm.close();
powerConfirm.onclick = event => {
  if (event.target !== powerConfirm) return;
  const bounds = powerConfirm.getBoundingClientRect();
  if (event.clientX < bounds.left || event.clientX > bounds.right ||
      event.clientY < bounds.top || event.clientY > bounds.bottom) powerConfirm.close();
};
window.addEventListener("resize", positionPowerConfirm);
$("mirror").addEventListener("scroll", positionPowerConfirm);
function cancelMirrorGesture() {
  if (mirror?.pointer == null) return;
  const pointer = mirror.pointer;
  mirror.pointer = null;
  if (mirror.socket?.readyState === 1) {
    mirror.socket.send(JSON.stringify([3, 0, 0, screenCanvas.width, screenCanvas.height]));
  }
  if (screenCanvas.hasPointerCapture(pointer)) screenCanvas.releasePointerCapture(pointer);
}
$("mirror-toggle").onclick = () => {
  const expanded = $("mirror").classList.toggle("expanded");
  $("mirror-toggle").textContent = expanded ? "返回对话" : "手机投屏";
  if (!expanded) cancelMirrorGesture();
};
document.addEventListener("visibilitychange", () => {
  if (document.hidden && powerConfirm.open) powerConfirm.close();
  if (document.hidden) cancelMirrorGesture();
});
window.addEventListener("pagehide", () => { if (mirror) stopStream(mirror); });
function renderDestination() {
  const route = destination();
  renderMirror(route?.serial);
  $("archive-hint").hidden = !current || !threadArchived || missing;
  $("new-route").hidden = !!current || !ready;
  $("new-phone-row").hidden = newTarget === "windows";
  $("device-label").hidden = !route;
  $("quick").hidden = route?.target !== "windows";
  if ($("quick").hidden) quick(false);
  if (!route) {
    $("hint").textContent = current || !ready ? "" : choiceHint;
  } else if (route.target === "cooperative") {
    $("device-label").textContent = "跨设备协同";
    $("hint").textContent = "模型可在 Windows 和手机 " + route.serial +
      " 之间自动切换，查看并操作两端画面。按 Esc 可中断。";
  } else if (route.target === "android") {
    $("device-label").textContent = "手机控制";
    $("hint").textContent = "控制手机 " + route.serial + "。指令和手机画面会发送给模型，按 Esc 可中断。";
  } else {
    $("device-label").textContent = "Windows 控制";
    $("hint").textContent = "自由文字任务会发送桌面截图并操作电脑，按 Esc 可中断。";
  }
  if (remoteView && route) {
    $("hint").textContent = route.target === "windows"
      ? "模型可查看屏幕并操作电脑。离开网页后任务仍会继续。"
      : "模型可查看所选设备的画面并执行操作。离开网页后任务仍会继续。";
  }
}

function renderThread() {
  renderDestination();
  const chat = chats.find(c => c.id === current);
  $("title").textContent = missing ? "无法打开会话" : threadTitle || chat?.title || turns[0]?.text || "新会话";
  $("conversation-open").hidden = missing || !current || !turns.length;
  $("meta").textContent = current && !missing
    ? (threadArchived ? "已归档" : "会话记录") + " · " + (chat?.task_count || turns.length + (hasOlder ? "+" : "")) + " 轮"
    : "Windows 工作站";
  promptBox.disabled = (needsSetup || missing) && !promptBox.value;
  promptBox.readOnly = needsSetup || missing;
  $("copy-draft").hidden = !missing || !promptBox.value;
  promptBox.placeholder = needsSetup ? "保存模型配置后即可发送任务" : missing ? "请先选择可用的会话"
    : current ? "继续这段对话…" : "描述你想完成的任务…";
  $("empty").hidden = turns.length > 0;
  $("intro").textContent = needsSetup ? "先配置视觉模型" : missing ? "未找到会话" : "开始新会话";
  $("intro-text").textContent = needsSetup ? "点击右上角的「模型配置」，填写接口信息并保存后即可开始。"
    : missing ? (promptBox.value
    ? "该会话已不存在。未发送的草稿仍保留在下方，复制后可在新会话中使用。"
    : "请检查会话地址，或从侧栏选择其他会话。")
    : "在下方选择 Windows、手机或跨设备协同。发送后，这段会话将继续使用同一设备。";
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
  closeConversationPanel();
  if (selecting) setSelecting(false);
  discardDetails();
  selection++;
  if (current !== id) {
    if (promptBox.value || pendingFiles.length) drafts.set(current, {
      text: promptBox.value, files: pendingFiles, target: newTarget, serial: draftSerial || $("new-phone").value,
    });
    else drafts.delete(current);
    if (!current) resetRoute();
    const draft = drafts.get(id);
    drafts.delete(id);
    promptBox.value = draft?.text || "";
    setFiles(draft?.files || []);
    if (!id && draft && draft.target !== "windows") {
      newTarget = draft.target;
      draftSerial = draft.serial;
      $("new-target").querySelector('input[value="' + newTarget + '"]').checked = true;
    }
  }
  alignCollection = !!id && !chats.some(c => c.id === id);
  current = id;
  showNewest = auto;
  missing = hasOlder = false;
  promptBox.disabled = promptBox.readOnly = needsSetup;
  follow = true;
  turns = [];
  threadArchived = false;
  threadTitle = "";
  $("conversation-open").hidden = true;
  renderDestination();
  lastThread = "";
  openSteps.clear();
  $("earlier").disabled = false;
  $("earlier").hidden = $("empty").hidden = $("latest").hidden = true;
  list.replaceChildren();
  $("title").textContent = id ? "正在读取会话…" : "新会话";
  $("meta").textContent = "";
  controls();
  if (ready && !id && newTarget !== "windows") refreshChoices();
}

function fromHash() {
  const id = location.hash.slice(1);
  if (modelDialog.open && id !== "model") modelDialog.close();
  if (mailDialog.open && id !== "mail") mailDialog.close();
  if (wechatDialog.open && id !== "wechat") wechatDialog.close();
  if (settingsDialog.open && id !== "settings") settingsDialog.close();
  if (schedulesDialog.open && id !== "schedules") schedulesDialog.close();
  select(["new", "mail", "model", "wechat", "settings", "schedules"].includes(id) ? "" : id, !id);
  drawer(false);
  refresh();
}

async function read(path, signal) {
  const response = await fetch(path, {signal, cache: "no-store"});
  if (remoteView && response.status === 401) location.reload();
  if (response.status === 404) return null;
  if (!response.ok) throw Error(response.status);
  return response.json();
}

function chatUrl(page) {
  const params = new URLSearchParams({q: collection.query.trim(), page});
  if (collection === archived) params.set("archived", "true");
  return "/api/conversations?" + params;
}

function threadUrl(id = current) {
  return "/api/conversations/" + encodeURIComponent(id);
}

// Keep already loaded turns when polling the newest page of a conversation.
function merge(first, second) {
  const ids = new Set(first.map(row => row.id));
  return first.concat(second.filter(row => !ids.has(row.id)));
}

async function readHistory(reader) {
  // Rebuild loaded pages so an item moved or deleted elsewhere cannot linger on page two.
  const items = new Map();
  for (let index = 1; index <= collection.pages; index++) {
    const page = await read(chatUrl(index), reader.signal);
    if (reader !== request) return;
    for (const chat of page.conversations) {
      if (!!chat.archived === (collection === archived)) items.set(chat.id, chat);
    }
    if (!page.has_more || index === collection.pages) {
      collection.pages = index;
      $("more-chats").hidden = !page.has_more;
      break;
    }
  }
  chats = [...items.values()];
  $("more-chats").disabled = false;
}

async function refresh() {
  clearTimeout(timer);
  clearTimeout(searchTimer);
  request?.abort();
  const reader = request = new AbortController();
  const limit = setTimeout(() => reader.abort(), 8000);
  let busy = false, configuring = false;
  try {
    const data = await read("/api/status", reader.signal);
    if (reader !== request) return;
    station(data);
    showActive(data.active_task);
    configuring = needsSetup;
    busy = Boolean(data.active_task || data.queue?.running || data.queue?.queued);
    await readHistory(reader);
    if (reader !== request) return;
    if (showNewest && collection === recent && !collection.query.trim() &&
        chats.length && !promptBox.value && !pendingFiles.length) {
      select(chats[0].id);
      history.replaceState(null, "", "#" + current);
    }
    if (current) {
      const thread = /^[\w-]+$/.test(current) ? await read(threadUrl(), reader.signal) : null;
      if (reader !== request) return;
      const removed = !thread && turns.length > 0;
      missing = !thread;
      threadTitle = thread?.title || "";
      threadArchived = !!thread?.archived;
      if (thread && alignCollection && threadArchived !== (collection === archived)) {
        showCollection(threadArchived ? archived : recent);
        await readHistory(reader);
        if (reader !== request) return;
      }
      alignCollection = false;
      if (missing || threadArchived !== (collection === archived)) {
        chats = chats.filter(chat => chat.id !== current);
      }
      if (!thread || !thread.has_more || !turns.length) {
        turns = thread?.tasks || [];
        hasOlder = !!thread?.has_more;
      } else {
        const start = turns.findIndex(t => t.id === thread.tasks[0].id);
        if (start < 0) hasOlder = true;
        turns = turns.slice(0, Math.max(0, start)).concat(thread.tasks);
      }
      if (removed && !changingChats) {
        discardDetails();
        if (!promptBox.value && !pendingFiles.length) {
          history.replaceState(null, "", "#new");
          select("");
        }
        message("当前会话已被删除。");
      }
    }
    sidebar();
    checkConversation();
    renderThread();
  } catch {
    if (reader !== request) return;
    // A failed history request must not block first-time model setup.
    if (configuring) {
      if (!chats.length) $("no-history").textContent = "暂时无法读取会话记录";
      lastNav = "";
      renderThread();
      return;
    }
    ready = false;
    $("bar-enabled").disabled = true;
    $("mail-open").disabled = $("configure").disabled = $("wechat-open").disabled = true;
    $("settings-open").disabled = true;
    $("schedules-open").disabled = $("schedules-mobile").disabled = true;
    $("connection").classList.remove("online");
    $("connection").textContent = "连接中断";
    $("queue-status").textContent = "";
    $("system-status").textContent = "服务已断开。请检查工作站是否正在运行。";
    $("active").hidden = true;
    $("warning").hidden = false;
    $("warning").textContent = remoteView
      ? "与工作站的连接已断开，请检查网络或在电脑端确认远程网址。"
      : "服务已断开。运行 start.bat 后，页面会自动重连。";
  } finally {
    clearTimeout(limit);
    if (reader === request) {
      controls();
      if (!document.hidden) timer = setTimeout(refresh, busy ? 1000 : 4500);
    }
  }
}

async function earlier() {
  if (!turns.length) return;
  const button = $("earlier"), token = selection;
  const url = threadUrl() + "?before=" + encodeURIComponent(turns[0].id);
  button.disabled = true;
  try {
    const page = await read(url, AbortSignal.timeout(8000));
    if (token !== selection || missing || !page) return;
    turns = merge(page.tasks, turns);
    hasOlder = page.has_more;
    follow = false;
    renderThread();
    scrolled();
  } catch {
    if (token === selection) message("未能读取更多记录，请稍后重试。");
  } finally {
    if (token === selection) button.disabled = false;
    controls();
  }
}

async function post(path, body) {
  if (!ready || sending || changingChats || missing && body.text) return;
  const id = current, token = selection;
  const files = body.text ? pendingFiles : [];
  if (files.length && !supportsUploads) return message("请重启工作站以启用附件。");
  if (files.length && body.target !== "windows") return message("只有 Windows 任务可以发送附件。");
  sending = true;
  controls();
  try {
    if (files.length) {
      $("submit").textContent = "上传中…";
      try {
        body.attachments = await Promise.all(files.map(encodeFile));
      } catch {
        return message("读取附件失败，请重新选择文件。");
      }
    }
    const response = await fetch(path, {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-AllRound": "1", "X-AllRound-Mode": mode},
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(files.length ? 120000 : 10000),
    });
    const task = await response.json();
    if (!response.ok) {
      message(task.error || "操作失败，请刷新后再试。");
      return;
    }
    // The user may have switched chats during a large upload. Clear only the sent draft.
    if (body.text) {
      const draft = drafts.get(id);
      if (current === id && pendingFiles === files) {
        if (files.length) setFiles([]);
        if (promptBox.value.trim() === body.text) promptBox.value = "";
      } else if (draft?.files === files) {
        draft.files = [];
        if (draft.text.trim() === body.text || !draft.text) drafts.delete(id);
      }
    }
    if (selection !== token) return;
    if (!path.endsWith("/cancel")) {
      if (!id) {
        resetSearch();
        history.replaceState(null, "", "#" + task.conversation_id);
        select(task.conversation_id);
      } else if (threadArchived) {
        threadArchived = false;
        showCollection(recent);
      }
      follow = true;
    }
  } catch {
    message("未收到操作结果。请先核对会话记录，避免重复执行。");
  } finally {
    if (files.length) $("submit").replaceChildren("发送", icon("send"));
    sending = false;
    controls();
    await refresh();
  }
}

function showCollection(next) {
  closeConversationPanel();
  if (selecting) setSelecting(false);
  collection = next;
  const saved = next === archived;
  $("recent-chats").setAttribute("aria-pressed", String(!saved));
  $("archived-chats").setAttribute("aria-pressed", String(saved));
  if ($("search").value !== next.query) $("search").value = next.query;
  $("search").placeholder = saved ? "搜索已归档会话" : "搜索最近会话";
  $("search").setAttribute("aria-label", $("search").placeholder);
  lastNav = "";
  chats = [];
  $("history").replaceChildren();
  $("chat-list").scrollTop = 0;
  $("no-history").hidden = false;
  $("no-history").textContent = "正在读取记录…";
  $("more-chats").hidden = true;
}

function resetSearch() {
  recent.query = "";
  recent.pages = 1;
  showCollection(recent);
}

function searchChanged() {
  showNewest = alignCollection = false;
  collection.query = $("search").value;
  collection.pages = 1;
  showCollection(collection);
  clearTimeout(timer);
  clearTimeout(searchTimer);
  request?.abort();
  request = null;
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

async function consoleRequest(path, body, signal) {
  let response, data;
  try {
    response = await fetch(path, {
      method: body ? "POST" : "GET", body: body ? JSON.stringify(body) : undefined,
      headers: {"X-AllRound": "1", "X-AllRound-Mode": mode, "Content-Type": "application/json"},
      signal, cache: "no-store", redirect: "error",
    });
    data = await response.json();
  } catch {
    throw Error("未收到工作站响应，请刷新后核对。");
  }
  if (!response.ok) throw Error(data.error || "操作失败，请重试。");
  return data;
}

const conversationPanel = $("conversation-panel");
let conversationSession;

function setMoveLabel(button, restore) {
  button.replaceChildren(icon(restore ? "restore-icon" : "archive-icon"), restore ? "恢复" : "归档");
}

function updateSelection() {
  const count = picked.size, total = chats.length;
  $("selection-count").textContent = "已选 " + count + " 项";
  const all = $("select-loaded");
  all.checked = count > 0 && count === total;
  all.indeterminate = count > 0 && count < total;
  all.disabled = changingChats || !total;
  $("batch-archive").disabled = $("batch-delete").disabled = !count || !ready || sending || changingChats;
  for (const box of $("history").querySelectorAll("input")) {
    box.checked = picked.has(box.dataset.history);
    box.disabled = changingChats;
  }
}

function setSelecting(value, id) {
  closeConversationPanel();
  selecting = value;
  picked.clear();
  if (selecting) {
    showNewest = alignCollection = false;
    if (id) picked.add(id);
    setMoveLabel($("batch-archive"), collection === archived);
  }
  const toggle = $("multi-toggle");
  toggle.setAttribute("aria-pressed", String(selecting));
  toggle.querySelector("span").textContent = selecting ? "取消" : "多选";
  toggle.querySelector("use").setAttribute("href", selecting ? "#close" : "#select-icon");
  $("station-footer").hidden = selecting;
  $("selection-summary").hidden = $("batch-actions").hidden = !selecting;
  sidebar();
  controls();
}

$("multi-toggle").onclick = () => setSelecting(!selecting);
$("select-loaded").onchange = () => {
  const checked = $("select-loaded").checked;
  if (checked && chats.length > batchLimit) {
    message("每次最多选择 " + batchLimit + " 个会话，请缩小搜索范围。");
  } else {
    picked.clear();
    if (checked) for (const chat of chats) picked.add(chat.id);
  }
  updateSelection();
};

function closeConversationPanel(returnFocus = false) {
  if (!conversationSession) return;
  const {anchor} = conversationSession;
  conversationSession = null;
  conversationPanel.hidden = true;
  anchor.setAttribute("aria-expanded", "false");
  $("conversation-form").reset();
  if (returnFocus && anchor.isConnected) anchor.focus({preventScroll: true});
}

function positionPanel() {
  const session = conversationSession;
  if (!session) return;
  const anchor = session.anchor;
  const r = anchor.getBoundingClientRect();
  if (!r.width || !r.height) return closeConversationPanel();
  if (anchor.closest("#chat-list")) {
    const list = $("chat-list").getBoundingClientRect();
    if (r.bottom <= list.top || r.top >= list.bottom) return closeConversationPanel();
  }
  const height = conversationPanel.offsetHeight, width = conversationPanel.offsetWidth;
  const below = innerHeight - r.bottom, above = r.top;
  const y = below >= height + 12 || below >= above ? r.bottom + 5 : r.top - height - 5;
  const x = anchor === $("conversation-open") ? r.left : r.right - width;
  conversationPanel.style.left = Math.max(8, Math.min(x, innerWidth - width - 8)) + "px";
  conversationPanel.style.top = Math.max(8, Math.min(y, innerHeight - height - 8)) + "px";
}

function openConversation(chat, anchor) {
  if (!ready || changingChats || sending || selecting) return;
  if (conversationSession?.anchor === anchor) return closeConversationPanel(true);
  closeConversationPanel();
  conversationSession = {anchor, items: [{...chat}]};
  anchor.setAttribute("aria-expanded", "true");
  setMoveLabel($("conversation-archive"), chat.archived);
  $("conversation-select").hidden = !chats.some(row => row.id === chat.id);
  $("conversation-menu").hidden = false;
  $("conversation-form").hidden = $("conversation-feedback").hidden = true;
  conversationPanel.hidden = false;
  positionPanel();
  $("conversation-rename").focus({preventScroll: true});
}

function currentChat() {
  return current && !missing && turns.length
    ? {id: current, title: threadTitle, archived: threadArchived} : null;
}

function checkConversation() {
  const session = conversationSession;
  if (!session || changingChats) return;
  // A refresh can replace list elements, reorder conversations, or invalidate a confirmation.
  const listed = new Map(chats.map(chat => [chat.id, chat]));
  for (const item of session.items) {
    const next = session.anchor === $("conversation-open") ? currentChat() : listed.get(item.id);
    if (!next || next.id !== item.id || next.title !== item.title || !!next.archived !== !!item.archived ||
        (session.batch && !picked.has(item.id))) {
      closeConversationPanel();
      message("会话列表已变化，请重新选择。");
      return;
    }
  }
  if (!session.anchor.isConnected) {
    const key = session.anchor.dataset.history;
    const anchor = [...document.querySelectorAll(".chat-manage")].find(button => button.dataset.history === key);
    if (!anchor) return closeConversationPanel();
    session.anchor = anchor;
    anchor.setAttribute("aria-expanded", "true");
  }
  positionPanel();
}

function conversationForm(action) {
  const session = conversationSession;
  if (!session) return;
  session.action = action;
  const items = session.items, remove = action === "delete";
  const name = $("conversation-name"), apply = $("conversation-apply");
  $("conversation-menu").hidden = $("conversation-feedback").hidden = true;
  $("conversation-form").hidden = false;
  name.disabled = name.hidden = remove;
  name.value = remove ? "" : items[0].title;
  apply.classList.toggle("remove", remove);
  apply.textContent = remove ? "确认删除" : "保存";
  $("conversation-title").textContent = !remove ? "重命名会话"
    : items.length === 1 ? "删除「" + items[0].title + "」？" : "删除选中的 " + items.length + " 个会话？";
  const sample = $("conversation-sample");
  sample.hidden = !remove || items.length < 2;
  if (!sample.hidden) {
    sample.textContent = items.slice(0, 3).map(item => {
      const chars = [...item.title];
      return chars.length > 12 ? chars.slice(0, 12).join("") + "…" : item.title;
    }).join("、") + (items.length > 3 ? " 等" : "");
  }
  const hasDraft = items.some(item => item.id === current ? promptBox.value || pendingFiles.length : drafts.has(item.id));
  $("conversation-hint").hidden = !remove;
  $("conversation-hint").textContent = remove
    ? "会话及全部任务记录将永久删除，无法恢复。" + (hasDraft ? "未发送的草稿也会删除。" : "") +
      "\n待发回信可能取消，正在发送或已发出的回信无法撤回。"
    : "";
  conversationPanel.hidden = false;
  positionPanel();
  if (remove) $("conversation-dismiss").focus({preventScroll: true});
  else { name.focus({preventScroll: true}); name.select(); }
}

function applyChange(items, action, data) {
  const ids = new Set(items.map(item => item.id));
  if (action === "rename") {
    const chat = chats.find(row => row.id === data.id);
    if (chat) chat.title = data.title;
    if (data.id === current) threadTitle = $("title").textContent = data.title;
    return;
  }
  chats = chats.filter(chat => !ids.has(chat.id));
  if (action === "delete") {
    for (const id of ids) drafts.delete(id);
    if (ids.has(current)) {
      promptBox.value = "";
      setFiles([]);
      history.replaceState(null, "", "#new");
      select("");
    }
  } else if (ids.has(current)) {
    threadArchived = action === "archive";
    renderThread();
  }
}

async function editConversation(action, session = conversationSession) {
  if (!session || changingChats || !ready || sending || !session.items.length) return;
  const {items, batch} = session;
  const ids = items.map(item => item.id), id = ids[0];
  const body = batch ? {ids, action} : action === "rename" ? {title: $("conversation-name").value.trim()}
    : action === "delete" ? {} : {archived: action === "archive"};
  if (action === "delete") body.confirm = true;
  const path = batch ? "/api/conversations/batch" : threadUrl(id) + "/" + (action === "restore" ? "archive" : action);
  changingChats = true;
  $("conversation-feedback").hidden = true;
  controls();
  try {
    const data = await consoleRequest(path, body, AbortSignal.timeout(10000));
    const valid = batch ? data.action === action && data.count === ids.length &&
        Array.isArray(data.ids) && data.ids.length === ids.length && ids.every((cid, i) => data.ids[i] === cid)
      : data.id === id && (action === "delete" ? data.deleted === true : action === "rename"
        ? typeof data.title === "string" : data.archived === (action === "archive"));
    if (!valid) throw Error("请刷新后核对会话记录。");
    closeConversationPanel();
    applyChange(items, action, data);
    if (batch) setSelecting(false);
    sidebar();
    const verbs = {archive: "已归档", restore: "已恢复", delete: "已删除", rename: "已更新会话名称"};
    message(verbs[action] + (action === "rename" ? "" : batch ? " " + ids.length + " 个会话" : "会话") + "。");
  } catch (error) {
    if (session === conversationSession) {
      $("conversation-feedback").textContent = error.message;
      $("conversation-feedback").hidden = false;
      positionPanel();
    } else message(error.message);
  } finally {
    changingChats = false;
    controls();
    refresh();
  }
}

$("conversation-open").onclick = event => {
  const chat = currentChat();
  if (chat) openConversation(chat, event.currentTarget);
};
$("conversation-select").onclick = () => {
  const id = conversationSession.items[0].id;
  if (matchMedia("(max-width: 850px)").matches) drawer(true);
  setSelecting(true, id);
  const box = $("history").querySelector("input:checked");
  box?.scrollIntoView({block: "nearest"});
  box?.focus({preventScroll: true});
};
$("conversation-rename").onclick = () => conversationForm("rename");
$("conversation-delete").onclick = () => conversationForm("delete");
$("conversation-archive").onclick = () => editConversation(conversationSession.items[0].archived ? "restore" : "archive");
$("conversation-dismiss").onclick = () => closeConversationPanel(true);
$("conversation-form").onsubmit = event => {
  event.preventDefault();
  if (conversationSession) editConversation(conversationSession.action);
};

function batchSession(anchor) {
  const items = chats.filter(chat => picked.has(chat.id)).map(chat => ({...chat}));
  return {items, batch: true, anchor};
}
$("batch-archive").onclick = event => {
  editConversation(collection === archived ? "restore" : "archive", batchSession(event.currentTarget));
};
$("batch-delete").onclick = event => {
  if (conversationSession?.anchor === event.currentTarget) return closeConversationPanel(true);
  closeConversationPanel();
  conversationSession = batchSession(event.currentTarget);
  event.currentTarget.setAttribute("aria-expanded", "true");
  conversationForm("delete");
};

function dismissOutside(event) {
  if (!conversationSession || conversationPanel.contains(event.target) ||
      conversationSession.anchor.contains(event.target)) return;
  closeConversationPanel();
}
document.addEventListener("pointerdown", dismissOutside);
document.addEventListener("focusin", dismissOutside);
window.addEventListener("resize", positionPanel);
$("chat-list").addEventListener("scroll", positionPanel);
$("conversation-menu").onkeydown = event => {
  const buttons = [...$("conversation-menu").querySelectorAll("button:not([hidden])")];
  const index = buttons.indexOf(document.activeElement);
  const next = {ArrowDown: index + 1, ArrowUp: index - 1, Home: 0, End: buttons.length - 1}[event.key];
  if (next === undefined) return;
  event.preventDefault();
  buttons[(next + buttons.length) % buttons.length].focus();
};

function openSettingsDialog(dialog) {
  for (const section of dialog.querySelectorAll("details")) section.open = false;
  dialog.showModal();
  dialog.scrollTop = 0;
}

// Reveal the field before the browser tries to focus it for validation.
document.addEventListener("invalid", event => {
  for (let node = event.target.closest("dialog details"); node; node = node.parentElement.closest("details")) {
    node.open = true;
  }
}, true);

let activeTip;
function hideTip() {
  if (!activeTip) return;
  activeTip.hidden = true;
  activeTip = null;
}

for (const tip of document.querySelectorAll("dialog [role=tooltip]")) {
  const button = el("button", "info-button");
  button.type = "button";
  button.setAttribute("aria-label", tip.dataset.label + "说明");
  button.setAttribute("aria-describedby", tip.id);
  button.append(icon("info-icon"));
  tip.before(button);
  const show = () => {
    if (activeTip === tip) return;
    hideTip();
    activeTip = tip;
    tip.hidden = false;
    const box = button.getBoundingClientRect();
    const left = box.left + (box.width - tip.offsetWidth) / 2;
    tip.style.left = Math.max(8, Math.min(left, innerWidth - tip.offsetWidth - 8)) + "px";
    tip.style.top = (box.bottom + tip.offsetHeight + 8 <= innerHeight
      ? box.bottom : Math.max(8, box.top - tip.offsetHeight)) + "px";
  };
  button.onpointerenter = event => { if (event.pointerType === "mouse") show(); };
  button.onfocus = () => { if (button.matches(":focus-visible")) show(); };
  button.onclick = show;
  button.onblur = () => { if (activeTip === tip) hideTip(); };
  button.onpointerleave = event => {
    if (event.pointerType === "mouse" && activeTip === tip && !tip.contains(event.relatedTarget) &&
        !button.matches(":focus-visible")) hideTip();
  };
  tip.onpointerleave = event => {
    if (activeTip === tip && !button.contains(event.relatedTarget) && !button.matches(":focus-visible")) hideTip();
  };
}
document.addEventListener("keydown", event => {
  if (activeTip && event.key === "Escape") {
    event.preventDefault();
    hideTip();
  }
});
document.addEventListener("pointerdown", event => {
  if (activeTip && !event.target.closest(".info-button, [role=tooltip]")) hideTip();
});
document.addEventListener("scroll", hideTip, true);
document.addEventListener("close", hideTip, true);
window.addEventListener("resize", hideTip);

const settingsDialog = $("settings-dialog");
let settingsSession;

async function workRequest(path, body, signal) {
  const data = await consoleRequest(path, body, signal);
  if (data.mode !== mode) throw Error("工作站响应异常，请刷新后重试。");
  return data;
}

function phoneOptions(data, list, menu = false) {
  const phones = (data.devices || []).filter(p => p.state === "device" && p.serial);
  list.replaceChildren();
  if (menu) {
    const option = el("option", "", phones.length ? "请选择手机" : "暂无在线手机");
    option.value = "";
    list.append(option);
  }
  for (const phone of phones) {
    const prefix = phone.serial === data.default_serial ? "默认 · " : "";
    const name = prefix + (phone.alias || phone.model || "Android");
    const option = el("option", "", menu ? name + " · " + phone.serial : name);
    option.value = phone.serial;
    list.append(option);
  }
  return phones;
}

async function refreshChoices() {
  choiceRequest?.abort();
  const controller = choiceRequest = new AbortController();
  const menu = $("new-phone");
  if (promptBox.value && menu.value) draftSerial = menu.value;
  const active = () => controller === choiceRequest;
  choiceHint = "正在查找已授权手机…";
  renderDestination();
  controls();
  try {
    const data = await workRequest("/api/phones", null,
      AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]));
    if (!active()) return;
    updateMirrorDevices(data);
    const phones = phoneOptions(data, menu, true);
    // Never switch from an explicitly chosen device to a different one after a disconnect.
    const serial = draftSerial || data.default_serial ||
      (newTarget === "android" ? phones[0]?.serial : "");
    menu.value = phones.some(p => p.serial === serial) ? serial : "";
    choiceHint = data.error || (remoteView ? "请选择已授权的在线手机。连接设备请在电脑端操作。" :
      !phones.length ? "没有在线手机。点击「管理手机」查看连接步骤。" :
      serial ? "原手机未在线，请重新选择已授权手机。" : "请选择已授权手机，或到「管理手机」设置默认设备。");
  } catch (error) {
    if (!active()) return;
    menu.replaceChildren();
    choiceHint = error.message;
  } finally {
    if (active()) {
      choiceRequest = null;
      renderDestination();
      controls();
    }
  }
}

$("new-target").onchange = event => {
  if (current || !ready) return;
  if (pendingFiles.length && event.target.value !== "windows") {
    $("new-target").querySelector("input").checked = true;
    return message("附件只支持 Windows 任务。请先移除附件再切换设备。");
  }
  showNewest = false;
  newTarget = event.target.value;
  if (newTarget !== "windows") return refreshChoices();
  resetRoute();
  renderDestination();
  controls();
};
$("new-phone").onchange = () => {
  draftSerial = $("new-phone").value;
  choiceHint = "请选择本次会话使用的手机。";
  renderDestination();
  controls();
};
$("new-refresh").onclick = refreshChoices;
$("new-manage").onclick = () => {
  $("settings-open").click();
  if (settingsDialog.open) $("phone-settings").open = true;
};

function settingsFeedback(id, text, error = false) {
  const node = $(id + "-feedback");
  node.hidden = !text;
  node.textContent = text;
  node.classList.toggle("error", error);
}

function settingsActive(session) {
  return settingsDialog.open && session === settingsSession;
}

$("remote-logout").onclick = async () => {
  $("remote-logout").disabled = true;
  try {
    await consoleRequest("/api/logout", {}, AbortSignal.timeout(10000));
    location.replace("/");
  } catch (error) {
    $("remote-logout").disabled = false;
    message("无法确认已退出，请检查网络。也可以在电脑端更换访问码。");
    refresh();
  }
};

let tunnelPoll, codeTimeout, tunnelRequest;
let tunnelInfo = null;

function tunnelKind() {
  return $("tunnel-fixed").hidden ? "quick" : "named";
}

function tunnelEdited() {
  if (!tunnelInfo) return false;
  const kind = tunnelKind();
  return kind !== tunnelInfo.kind || (kind === "named" && (
    $("tunnel-hostname").value.trim() !== tunnelInfo.hostname ||
    !!$("tunnel-token").value || $("tunnel-auto").checked !== tunnelInfo.auto_start
  ));
}

function refreshTunnelForm() {
  if (!tunnelInfo) return;
  const data = tunnelInfo, named = tunnelKind() === "named", dirty = tunnelEdited();
  const saved = named && data.has_token && $("tunnel-hostname").value.trim().toLowerCase() === data.hostname;
  $("tunnel-quick").setAttribute("aria-pressed", String(!named));
  $("tunnel-named").setAttribute("aria-pressed", String(named));
  $("tunnel-hostname").required = named;
  $("tunnel-token").required = named && !saved;
  $("tunnel-token").placeholder = saved ? "已加密保存，留空沿用" : "粘贴 eyJ… 开头的令牌";
  $("tunnel-edit-actions").hidden = !dirty && !(named && data.has_token) && !data.invalid;
  $("clear-tunnel").hidden = !data.has_token && !data.invalid;
  $("cancel-tunnel-edit").hidden = $("save-tunnel").hidden = !dirty;
  $("tunnel-start").disabled = !data.available || dirty || data.invalid || data.installing;
  $("tunnel-policy").textContent = dirty ? "保存后可开启，保存不会自动连接"
    : !named ? "每次开启生成新网址和访问码"
    : data.auto_start ? "手动关闭后不再自动恢复" : "固定网址 · 重启后需手动开启";
}

function restoreTunnelForm() {
  if (!tunnelInfo) return;
  $("tunnel-fixed").hidden = tunnelInfo.kind !== "named";
  $("tunnel-hostname").value = tunnelInfo.hostname || "";
  $("tunnel-token").value = "";
  $("tunnel-auto").checked = !!tunnelInfo.auto_start;
  refreshTunnelForm();
}

for (const kind of ["quick", "named"]) {
  $("tunnel-" + kind).onclick = () => {
    $("tunnel-fixed").hidden = kind !== "named";
    if (kind === "quick") $("tunnel-token").value = "";
    refreshTunnelForm();
  };
}
$("tunnel-form").oninput = refreshTunnelForm;
$("cancel-tunnel-edit").onclick = restoreTunnelForm;
$("tunnel-form").onsubmit = event => {
  event.preventDefault();
  if (tunnelEdited()) updateTunnel("save");
};
$("clear-tunnel").onclick = () => {
  if (window.confirm("清除本机保存的域名、隧道令牌和固定访问码？Cloudflare 上的隧道和 DNS 记录会保留。")) {
    updateTunnel("clear");
  }
};
$("tunnel-install-button").onclick = () => updateTunnel("install");
$("copy-origin").onclick = async () => {
  try {
    await navigator.clipboard.writeText($("tunnel-origin").textContent);
    settingsFeedback("tunnel", "已复制 HTTP 服务地址。");
  } catch {
    settingsFeedback("tunnel", "请手动复制 HTTP 服务地址。", true);
  }
};

function hideCode() {
  clearTimeout(codeTimeout);
  $("tunnel-code").value = "";
  $("reveal-code").textContent = "查看";
  $("copy-code").hidden = true;
}

function resetTunnelPanel() {
  clearTimeout(tunnelPoll);
  tunnelRequest?.abort();
  tunnelRequest = null;
  tunnelInfo = null;
  $("tunnel-form").hidden = true;
  $("tunnel-token").value = $("tunnel-hostname").value = "";
  $("tunnel-fixed").hidden = true;
  hideCode();
  $("tunnel-credentials").hidden = $("tunnel-install").hidden = true;
  $("tunnel-url").value = "";
  $("tunnel-qr").removeAttribute("src");
  $("tunnel-stop").hidden = $("rotate-code").hidden = true;
  $("tunnel-start").hidden = false;
  $("tunnel-start").disabled = true;
  settingsFeedback("tunnel", "");
}

async function updateTunnel(action = "") {
  const panel = $("tunnel-settings");
  if (remoteView || !panel.open || !settingsDialog.open) return;
  clearTimeout(tunnelPoll);
  tunnelRequest?.abort();
  const controller = tunnelRequest = new AbortController();
  const buttons = panel.querySelectorAll("button");
  if (action) {
    $("tunnel-fields").disabled = true;
    for (const button of buttons) button.disabled = true;
  }
  if (["stop", "rotate"].includes(action)) hideCode();
  if (!supportsUploads) {
    settingsFeedback("tunnel", "请先重启工作站以启用远程访问。", true);
    return;
  }
  let starting = false;
  try {
    const payload = action ? {action} : null;
    if (action === "save" || action === "start") payload.kind = tunnelKind();
    if (action === "save" && payload.kind === "named") {
      payload.hostname = $("tunnel-hostname").value.trim();
      payload.token = $("tunnel-token").value.trim();
      payload.auto_start = $("tunnel-auto").checked;
    }
    const data = await workRequest("/api/tunnel", payload,
      AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]));
    if (controller !== tunnelRequest) return;
    const online = data.state === "online", off = data.state === "off";
    const editing = tunnelEdited();
    const installed = tunnelInfo?.installing && data.available && !data.installing;
    const {code, qr, ...info} = data;
    tunnelInfo = info;
    starting = data.state === "starting" || data.state === "stopping" || data.installing;
    for (const button of buttons) button.disabled = false;
    $("tunnel-indicator").hidden = off;
    $("tunnel-state").textContent = off ? "已关闭" : online ? "已开启" : "切换中";
    $("tunnel-start").hidden = !off;
    $("tunnel-stop").hidden = off;
    $("tunnel-stop").disabled = data.state === "stopping";
    $("tunnel-install").hidden = data.available && !data.installing;
    $("install-label").textContent = data.installing ? "正在安装 cloudflared…" : "远程访问需要 cloudflared";
    $("tunnel-install-button").hidden = !data.can_install;
    $("tunnel-install-button").disabled = data.installing;
    $("tunnel-form").hidden = !off || !data.kind;
    $("tunnel-fields").disabled = !off;
    $("tunnel-origin").textContent = data.origin_url || "";
    if (!editing || !off || action === "save" || action === "clear") restoreTunnelForm();
    else refreshTunnelForm();
    $("rotate-code").hidden = $("tunnel-credentials").hidden = !online;
    if (!online || $("tunnel-url").value !== data.url) hideCode();
    $("tunnel-url").value = data.url || "";
    if (online && $("tunnel-qr").getAttribute("src") !== qr) $("tunnel-qr").src = qr;
    if (!online) $("tunnel-qr").removeAttribute("src");
    if (code) {
      clearTimeout(codeTimeout);
      $("tunnel-code").value = code;
      $("reveal-code").textContent = "隐藏";
      $("copy-code").hidden = false;
      codeTimeout = setTimeout(hideCode, 60000);
    }
    const hint = !data.kind ? "请先重启工作站以启用固定域名设置。"
      : data.state === "starting" ? "正在连接 Cloudflare，请稍候…"
      : data.state === "stopping" ? "正在关闭远程访问…"
      : installed ? "cloudflared 安装完成。"
      : action === "save" ? "已保存。点击「开启远程访问」开始连接。"
      : action === "clear" ? "已清除本机固定配置。"
      : action === "rotate" ? "已更换访问码，原有远程登录已失效。"
      : online && data.kind === "named" ? "隧道已连接，请扫码确认域名路由。更换访问码会让所有远程设备退出。"
      : online ? "二维码只含网址。登录有效期为 8 小时，更换访问码会让所有远程设备退出。" : "";
    settingsFeedback("tunnel", data.error || hint, !!data.error);
  } catch (error) {
    if (controller !== tunnelRequest) return;
    hideCode();
    settingsFeedback("tunnel", error.message, true);
    for (const button of buttons) button.disabled = false;
    $("tunnel-fields").disabled = tunnelInfo?.state !== "off";
    refreshTunnelForm();
    if (!tunnelInfo) $("tunnel-start").disabled = true;
  } finally {
    if (controller === tunnelRequest) {
      tunnelRequest = null;
      tunnelPoll = setTimeout(() => updateTunnel(), starting ? 1000 : 6000);
    }
  }
}

$("tunnel-indicator").onclick = () => {
  drawer(false);
  $("settings-open").click();
  $("tunnel-settings").open = true;
};
$("tunnel-settings").ontoggle = () => {
  resetTunnelPanel();
  if ($("tunnel-settings").open) updateTunnel();
};
$("tunnel-start").onclick = () => updateTunnel("start");
$("tunnel-stop").onclick = () => updateTunnel("stop");
$("reveal-code").onclick = () => $("tunnel-code").value ? hideCode() : updateTunnel("reveal");
$("rotate-code").onclick = () => {
  if (window.confirm("更换访问码会立即退出所有远程登录。确定更换吗？")) updateTunnel("rotate");
};
for (const key of ["url", "code"]) {
  $("copy-" + key).onclick = async () => {
    const field = $("tunnel-" + key);
    if (!field.value) return;
    try {
      await navigator.clipboard.writeText(field.value);
      settingsFeedback("tunnel", key === "url" ? "已复制网址。" : "已复制访问码，请妥善保管。");
    } catch {
      field.select();
      settingsFeedback("tunnel", "已选中内容，请手动复制。", true);
    }
  };
}

const barSwitch = $("bar-enabled");
barSwitch.onclick = async () => {
  if (switchingBar || !ready) return;
  switchingBar = barSwitch.disabled = true;
  try {
    const enabled = barSwitch.getAttribute("aria-checked") !== "true";
    const data = await workRequest("/api/workstation", {bar_enabled: enabled}, AbortSignal.timeout(15000));
    barSwitch.setAttribute("aria-checked", String(data.bar_enabled));
  } catch (error) {
    message(error.message);
  } finally {
    switchingBar = false;
    barSwitch.disabled = !ready;
    refresh();
  }
};

async function updatePreview(changes) {
  const session = settingsSession, preview = $("preview-enabled");
  preview.disabled = true;
  settingsFeedback("bar", changes ? "正在应用…" : "正在读取…");
  try {
    const data = await workRequest("/api/workstation", changes,
      AbortSignal.any([session.controller.signal, AbortSignal.timeout(15000)]));
    if (!settingsActive(session)) return;
    preview.checked = session.preview = data.preview_enabled ?? true;
    settingsFeedback("bar", "");
  } catch (error) {
    if (!settingsActive(session)) return;
    preview.checked = !!session.preview;
    settingsFeedback("bar", error.message, true);
  } finally {
    if (settingsActive(session)) preview.disabled = session.preview === undefined;
  }
}

function phoneCard(phone, isDefault, session) {
  const serial = phone.serial;
  const title = el("div", "phone-heading");
  const online = phone.state === "device";
  const state = online ? "在线" : phone.state === "unauthorized" ? "未授权" : "离线";
  title.append(el("strong", "", (isDefault ? "默认 · " : "") + (phone.model || "Android")),
    el("span", online ? "completed" : "phone-state", state));
  const card = el("form", "phone-card");
  const row = el("div", "phone-edit");
  const alias = el("input");
  alias.placeholder = "备注名（可选）";
  alias.maxLength = 64;
  alias.setAttribute("aria-label", "手机备注 " + serial);
  alias.autocomplete = "off";
  alias.value = session.aliases.get(serial) ?? phone.alias ?? "";
  alias.oninput = () => session.aliases.set(serial, alias.value);
  const save = el("button", "", phone.remembered ? "保存备注" : "记住手机");
  save.type = "submit";
  row.append(alias, save);
  row.hidden = !online && !phone.remembered;
  card.onsubmit = event => {
    event.preventDefault();
    if (!row.hidden) updatePhones({action: "remember", serial, alias: alias.value.trim()});
  };
  if (online || phone.remembered) {
    const choose = el("button", "", isDefault ? "取消默认" : "设为默认");
    choose.type = "button";
    choose.onclick = () => updatePhones(isDefault ? {action: "default", serial: ""} :
      {action: "default", serial, alias: alias.value.trim()});
    row.append(choose);
  }
  if (online && /^(?:10\.|192\.168\.|172\.(?:1[6-9]|2\d|3[01])\.)[\d.]+:\d+$/.test(serial)) {
    const disconnect = el("button", "stop", "断开");
    disconnect.type = "button";
    disconnect.onclick = () => {
      if (window.confirm("断开 " + serial + " 的无线连接？本机记录和手机授权会保留。")) {
        updatePhones({action: "disconnect", serial});
      }
    };
    title.append(disconnect);
  }
  if (!online || phone.remembered) {
    const remove = el("button", "stop", online ? "删除记录" : "删除");
    remove.type = "button";
    remove.onclick = () => {
      const note = online ? "当前连接会保留。" : "设备再次上线后会重新显示。";
      if (window.confirm("删除 " + serial + " 的本机记录？" + note + "不会撤销手机上的调试授权。")) {
        updatePhones({action: "remove", serial});
      }
    };
    title.append(remove);
  }
  card.append(title, el("code", "", serial), row);
  return card;
}

async function updatePhones(body) {
  const session = settingsSession;
  if (!session || session.busy) return;
  const wireless = ["pair", "connect"].includes(body?.action);
  const view = wireless ? "wireless" : "phones";
  session.busy = $("phone-fields").disabled = true;
  settingsFeedback(view, body ? "正在提交…" : "正在读取设备…");
  try {
    const data = await workRequest("/api/phones", body,
      AbortSignal.any([session.controller.signal, AbortSignal.timeout(30000)]));
    if (!settingsActive(session)) return;
    const devices = data.devices || [];
    updateMirrorDevices(data);
    if (body?.serial) session.aliases.delete(body.serial);
    $("phone-list").replaceChildren(...devices.map(p => phoneCard(p, p.serial === data.default_serial, session)));
    const count = devices.filter(p => p.state === "device").length;
    session.loaded = true;
    const issue = data.error || (!data.adb_available ? "未找到 ADB，请检查 Platform-Tools。" : "");
    const result = {remember: "手机已记住。", default: data.default_serial ? "已设为默认手机。" : "已取消默认手机。",
      remove: "本机记录已删除。", disconnect: "已断开无线连接。", pair: "已配对。", connect: "已连接。"};
    const status = devices.length ? count + " 台在线，共 " + devices.length + " 台设备" : "未发现设备";
    settingsFeedback("phones", issue || (body && !wireless ? result[body.action] : "") + status, !!issue);
    settingsFeedback("wireless", wireless ? result[body.action] : "");
  } catch (error) {
    if (settingsActive(session)) settingsFeedback(view, error.message, true);
  } finally {
    if (settingsActive(session)) session.busy = $("phone-fields").disabled = false;
  }
}

function cancelPhoneQr(id) {
  if (id) workRequest("/api/phones", {action: "qr_cancel", session: id}, AbortSignal.timeout(5000))
    .catch(() => {}); // An unreachable workstation will expire the code itself.
}

function stopPhoneQr(text = "", error = false) {
  const qr = settingsSession?.qr;
  if (!qr) return;
  settingsSession.qr = null;
  clearTimeout(qr.timer);
  clearTimeout(qr.expiry);
  qr.controller.abort();
  cancelPhoneQr(qr.id);
  $("qr-start").hidden = false;
  $("qr-cancel").hidden = $("pair-qr").hidden = true;
  $("qr-panel").hidden = !text;
  $("pair-qr").removeAttribute("src");
  settingsFeedback("qr", text, error);
}

$("qr-start").onclick = async () => {
  const session = settingsSession;
  const qr = session.qr = {controller: new AbortController()};
  const active = () => settingsActive(session) && session.qr === qr;
  $("wireless-help").open = false;
  $("qr-panel").hidden = false;
  $("qr-start").hidden = true;
  $("qr-cancel").hidden = false;
  settingsFeedback("qr", "正在生成二维码…");
  const poll = async () => {
    if (!active()) return;
    try {
      const data = await workRequest("/api/phones", {action: "qr_poll", session: qr.id},
        AbortSignal.any([qr.controller.signal, AbortSignal.timeout(25000)]));
      if (!active()) return;
      if (!data.paired) {
        qr.timer = setTimeout(poll, 1500);
        return;
      }
      qr.id = null;
      stopPhoneQr("配对成功");
      // ADB auto-connect runs asynchronously after successful pairing.
      setTimeout(() => { if (settingsActive(session)) updatePhones(); }, 1000);
    } catch (error) {
      if (active()) stopPhoneQr(error.message, true);
    }
  };
  try {
    const data = await workRequest("/api/phones", {action: "qr_start"}, AbortSignal.timeout(8000));
    if (!active()) return cancelPhoneQr(data.session);
    qr.id = data.session;
    $("pair-qr").src = data.qr;
    $("pair-qr").hidden = false;
    settingsFeedback("qr", "等待「无线调试」扫码 · " + data.expires_in / 60 + " 分钟内有效");
    $("qr-panel").scrollIntoView({block: "nearest"});
    qr.expiry = setTimeout(() => stopPhoneQr("二维码已过期，请重新扫码。"), data.expires_in * 1000);
    qr.timer = setTimeout(poll, 1500);
  } catch (error) {
    if (active()) stopPhoneQr(error.message, true);
  }
};
$("qr-cancel").onclick = () => stopPhoneQr();
$("wireless-help").ontoggle = () => { if ($("wireless-help").open) stopPhoneQr(); };
$("phone-settings").ontoggle = () => {
  if (!$("phone-settings").open) stopPhoneQr();
  else if (settingsDialog.open && !settingsSession.loaded) updatePhones();
};
$("settings-open").onclick = () => {
  settingsSession = {controller: new AbortController(), aliases: new Map()};
  $("phone-list").replaceChildren();
  $("qr-panel").hidden = true;
  $("preview-enabled").checked = false;
  for (const view of ["phones", "wireless", "qr"]) settingsFeedback(view, "");
  openSettingsDialog(settingsDialog);
  updatePreview();
};
$("settings-dismiss").onclick = () => settingsDialog.close();
settingsDialog.onclose = () => {
  if (settingsDialog.open || !settingsSession) return;
  resetTunnelPanel();
  if (location.hash === "#settings") history.replaceState(null, "", "#new");
  stopPhoneQr();
  settingsSession.controller.abort();
  settingsSession = null;
  $("pair-form").reset();
  $("connect-form").reset();
  if (!current && ready && newTarget !== "windows") refreshChoices();
};
$("preview-enabled").onchange = () => updatePreview({preview_enabled: $("preview-enabled").checked});
$("phones-refresh").onclick = () => updatePhones();
for (const action of ["pair", "connect"]) {
  $(action + "-form").onsubmit = event => {
    event.preventDefault();
    const body = {action, address: $(action + "-address").value.trim()};
    if (action === "pair") {
      body.code = $("pair-code").value;
      $("pair-code").value = "";
    }
    updatePhones(body);
  };
}

const schedulesDialog = $("schedules-dialog");
let schedulesSession;

function schedulesActive(session) {
  return session === schedulesSession && schedulesDialog.open;
}

function scheduleStamp(value) {
  // The service uses workstation-local wall time even when the client has a different time zone.
  return value ? value.slice(0, 16).replace("T", " ") : "";
}

function scheduleCard(item, session) {
  const card = el("article", "schedule-card");
  const title = el("div", "phone-heading");
  title.append(el("strong", "", item.name), el("span", item.enabled ? "completed" : "paused",
    item.enabled ? "已启用" : "已暂停"));
  const days = (item.weekdays || []).map(d => "周" + "一二三四五六日"[d - 1]).join("、");
  const when = {once: item.date, daily: "每天", weekly: days,
    interval: "每隔 " + item.interval_minutes + " 分钟"}[item.frequency];
  const schedule = (when + " " + (item.time || "")).trim();
  card.append(title, el("div", "schedule-meta", schedule + " · " + deviceLabel(item)),
    el("p", "", item.text), el("div", "", "下次执行　" + (scheduleStamp(item.next_run) || "暂无安排")));

  function historyLink(id, time, status) {
    const link = el("a", "", scheduleStamp(time) + " · " + (labels[status] || "查看记录") + " ↗");
    link.href = "#" + id;
    link.onclick = () => schedulesDialog.close();
    return link;
  }
  const last = el("div", "", "上次执行　");
  if (item.last_task_id) last.append(historyLink(item.last_task_id, item.last_run, item.last_status));
  else last.append(scheduleStamp(item.last_run) || "暂无记录");
  card.append(last);
  if (item.history?.length > 1) {
    const history = el("details");
    history.open = session.expanded.has(item.id);
    history.ontoggle = () => history.open ? session.expanded.add(item.id) : session.expanded.delete(item.id);
    history.append(el("summary", "", "最近 " + item.history.length + " 次执行记录"));
    for (const entry of item.history) history.append(historyLink(entry.task_id, entry.run, entry.status));
    card.append(history);
  }
  const actions = el("div", "schedule-toolbar");
  const names = {edit: "编辑", pause: "暂停", resume: "恢复", run: "立即执行", delete: "删除"};
  for (const action of ["edit", item.enabled ? "pause" : "resume", "run", "delete"]) {
    const button = el("button", action === "delete" ? "stop" : "", names[action]);
    button.onclick = () => {
      if (session.sending || !schedulesActive(session)) return;
      if (action === "edit") return editSchedule(item);
      if (action === "delete" && !window.confirm("删除定时任务「" + item.name + "」？将不再自动执行。")) return;
      requestSchedules({action, id: item.id});
    };
    actions.append(button);
  }
  card.append(actions);
  return card;
}

function scheduleError(message) {
  $("schedule-error").textContent = message;
  $("schedule-error").hidden = !message;
}

async function requestSchedules(body, poll = false) {
  const session = schedulesSession;
  if (!session || !schedulesActive(session) || session.sending) return;
  clearTimeout(session.timer);
  session.controller?.abort();
  const controller = session.controller = new AbortController();
  const active = () => schedulesActive(session) && session.controller === controller;
  session.sending = !!body;
  $("schedule-fields").disabled = $("schedules-overview").inert = !!body;
  if (!poll) settingsFeedback("schedules", body ? "正在提交…" : "正在读取定时任务…");
  try {
    const data = await workRequest("/api/schedules", body,
      AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]));
    if (!active()) return;
    const items = data.schedules;
    const signature = JSON.stringify(items);
    if (session.signature !== signature) {
      $("schedule-summary").textContent = items.filter(item => item.enabled).length + " 项启用 · 共 " + items.length + " 项";
      $("schedule-list").replaceChildren(...items.map(item => scheduleCard(item, session)));
      if (!items.length) $("schedule-list").append(el("p", "", "还没有定时任务。新建任务后，可在这里查看下次时间和执行记录。"));
      session.signature = signature;
    }
    if (session.editing) {
      session.editing = false;
      $("schedule-form").hidden = true;
      $("schedules-overview").hidden = false;
      schedulesDialog.scrollTop = 0;
    }
    const result = {save: "定时任务已保存。", pause: "已暂停。", resume: "已恢复。",
      delete: "定时任务已删除。", run: "已提交执行，可打开上次执行记录查看进度。"};
    settingsFeedback("schedules", result[body?.action] || "");
    if (body?.action === "run") refresh();
  } catch (error) {
    if (!active()) return;
    if (session.editing) {
      settingsFeedback("schedules", "");
      scheduleError(error.message);
    } else settingsFeedback("schedules", error.message, true);
  } finally {
    if (active()) {
      session.sending = $("schedule-fields").disabled = $("schedules-overview").inert = false;
      if (!session.editing) session.timer = setTimeout(() => requestSchedules(null, true), 10000);
    }
  }
}

function scheduleTiming() {
  const frequency = $("schedule-frequency").value;
  const interval = frequency === "interval";
  $("schedule-date-row").hidden = $("schedule-date").disabled = frequency !== "once";
  $("schedule-time-row").hidden = $("schedule-time").disabled = interval;
  $("schedule-days").hidden = frequency !== "weekly";
  $("schedule-interval-row").hidden = $("schedule-interval-info").hidden = $("schedule-interval").disabled = !interval;
  scheduleError("");
}

async function schedulePhones() {
  const session = schedulesSession;
  session.phones?.abort();
  const phone = $("schedule-phone");
  const hidden = $("schedule-target").value === "windows";
  $("schedule-phone-row").hidden = $("schedule-phones").hidden = $("schedule-phone-info").hidden = hidden;
  $("schedule-save").disabled = false;
  phone.disabled = hidden;
  if (hidden) return;
  const controller = session.phones = new AbortController();
  const active = () => schedulesActive(session) && session.editing &&
    controller === session.phones && !controller.signal.aborted;
  $("schedule-phone-info").textContent = "正在读取已授权手机…";
  phone.disabled = $("schedule-save").disabled = true;
  try {
    const data = await workRequest("/api/phones", null,
      AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]));
    if (!active()) return;
    const phones = phoneOptions(data, phone, true);
    const serial = session.serial || data.default_serial;
    const online = phones.some(p => p.serial === serial);
    if (session.serial && !online) {
      const saved = el("option", "", "未在线 · " + session.serial);
      saved.value = session.serial;
      phone.append(saved);
    }
    phone.value = online ? serial : session.serial;
    $("schedule-phone-info").textContent = data.error || (session.serial && !online
      ? "原手机未在线，请在执行前连接并授权。" : "保存后固定使用所选手机。可到工作站设置管理设备。");
  } catch (error) {
    if (!active()) return;
    phone.replaceChildren();
    $("schedule-phone-info").textContent = error.message;
  } finally {
    if (active()) phone.disabled = $("schedule-save").disabled = false;
  }
}

function editSchedule(item = {}) {
  const session = schedulesSession;
  if (session.sending) return;
  clearTimeout(session.timer);
  session.controller?.abort();
  session.controller = null;
  session.editing = true;
  session.id = item.id;
  session.serial = item.serial || "";
  $("schedules-overview").hidden = true;
  $("schedule-form").hidden = false;
  $("schedule-editor-title").textContent = item.id ? "编辑定时任务" : "新建定时任务";
  settingsFeedback("schedules", "");
  const next = new Date(Date.now() + 3600000);
  const local = new Date(next.getTime() - next.getTimezoneOffset() * 60000).toISOString();
  $("schedule-name").value = item.name || "";
  $("schedule-frequency").value = item.frequency || "once";
  $("schedule-time").value = item.time || local.slice(11, 16);
  $("schedule-date").value = item.date || local.slice(0, 10);
  $("schedule-interval").value = item.interval_minutes || 60;
  for (const day of $("schedule-days").querySelectorAll("input")) day.checked = !!item.weekdays?.includes(+day.value);
  $("schedule-enabled").checked = item.enabled ?? true;
  $("schedule-text").value = item.text || "";
  $("schedule-target").value = item.target || "windows";
  scheduleTiming();
  schedulePhones();
  schedulesDialog.scrollTop = 0;
  $("schedule-name").focus();
}

$("schedules-mobile").onclick = $("schedules-open").onclick = () => {
  drawer(false);
  schedulesSession = {expanded: new Set()};
  $("schedule-summary").textContent = "";
  $("schedule-list").replaceChildren();
  $("schedule-form").hidden = true;
  $("schedules-overview").hidden = false;
  schedulesDialog.showModal();
  schedulesDialog.scrollTop = 0;
  requestSchedules();
};
$("schedules-dismiss").onclick = () => schedulesDialog.close();
schedulesDialog.onclose = () => {
  if (schedulesDialog.open || !schedulesSession) return;
  if (location.hash === "#schedules") history.replaceState(null, "", "#new");
  clearTimeout(schedulesSession.timer);
  schedulesSession.controller?.abort();
  schedulesSession.phones?.abort();
  schedulesSession = null;
  $("schedule-form").reset();
};
$("schedules-refresh").onclick = () => requestSchedules();
$("schedule-new").onclick = () => editSchedule();
$("schedule-cancel").onclick = () => {
  schedulesSession.phones?.abort();
  schedulesSession.editing = false;
  $("schedule-form").hidden = true;
  $("schedules-overview").hidden = false;
  schedulesDialog.scrollTop = 0;
  requestSchedules();
};
$("schedule-target").onchange = $("schedule-phones").onclick = schedulePhones;
$("schedule-phone").onchange = () => { schedulesSession.serial = $("schedule-phone").value; };
$("schedule-frequency").onchange = scheduleTiming;
$("schedule-form").onsubmit = event => {
  event.preventDefault();
  if ($("schedule-save").disabled || !schedulesSession?.editing) return;
  const frequency = $("schedule-frequency").value;
  const weekdays = frequency === "weekly"
    ? Array.from($("schedule-days").querySelectorAll("input:checked"), day => +day.value) : [];
  if (frequency === "weekly" && !weekdays.length) return scheduleError("请至少选择一个执行日。");
  const target = $("schedule-target").value;
  scheduleError("");
  requestSchedules({
    action: "save", id: schedulesSession.id, name: $("schedule-name").value.trim(),
    text: $("schedule-text").value.trim(),
    frequency, weekdays, date: frequency === "once" ? $("schedule-date").value : "",
    time: frequency === "interval" ? "" : $("schedule-time").value,
    interval_minutes: frequency === "interval" ? $("schedule-interval").valueAsNumber : undefined,
    target, serial: target === "windows" ? "" : $("schedule-phone").value, enabled: $("schedule-enabled").checked,
  });
};

const modelDialog = $("model-dialog");
let modelSession;

function modelEndpoint() {
  return $("model-url").value.trim().replace(/\/+$/, "");
}

function modelOptions() {
  const endpoint = modelEndpoint();
  let local = false;
  try {
    local = ["localhost", "127.0.0.1", "[::1]"].includes(new URL(endpoint).hostname);
  } catch {
    // The user may still be entering the URL. Validate it on test or save.
  }
  const reuse = modelSession.hasToken && endpoint === modelSession.endpoint;
  const key = $("model-token"), clear = $("model-clear");
  $("model-clear-row").hidden = !local || !reuse;
  if (!local || !reuse) clear.checked = false;
  key.disabled = clear.checked;
  if (key.disabled) key.value = "";
  key.required = !local && !reuse;
  key.placeholder = clear.checked ? "不使用密钥" : reuse ? "已保存，留空沿用" :
    local ? "本机服务可留空" : "请输入服务商提供的密钥";
  $("model-token-hint").textContent = clear.checked ? "保存后将移除此密钥。" :
    reuse ? "输入新密钥可替换现有密钥。更换接口地址后需重新填写。" :
    local ? "本机回环地址支持无密钥连接。" : "远程模型需要密钥，仅发送到上方指定的接口。";
}

function selectProfile(id) {
  const session = modelSession, select = $("model-profile");
  const data = session.profiles.find(item => item.id === id) ||
    {base_url: "", model: "", record_reasoning: true, has_token: false};
  select.replaceChildren(...session.profiles.map(item => new Option(
    (item.id === session.activeId ? "当前 · " : "") + item.model + " · " + item.base_url, item.id
  )));
  if (!id) select.add(new Option("新配置", ""));
  select.value = session.id = id;
  session.dirty = false;
  $("profile-add").disabled = !id;
  $("profile-delete").hidden = !id || id === session.activeId;
  $("model-save").textContent = !id ? "保存并启用" : id === session.activeId ? "保存配置" : "启用模型";
  modelFeedback("");
  $("model-url").value = data.base_url;
  $("model-id").value = data.model;
  $("model-token").value = "";
  $("model-clear").checked = false;
  $("model-reasoning").checked = data.record_reasoning;
  modelSession.endpoint = modelEndpoint();
  modelSession.hasToken = data.has_token;
  modelSession.loaded = true;
  $("model-state").textContent = !id ? "新增" : id === session.activeId ? "使用中" : "未启用";
  modelOptions();
}

function modelFeedback(text, error = false) {
  $("model-feedback").classList.toggle("error", error);
  $("model-feedback").textContent = text;
}

async function modelRequest(action) {
  const session = modelSession, test = action === "test", save = action === "save";
  const deleting = action === "delete";
  if (test || save) {
    modelOptions();
    if (!$("model-form").reportValidity()) return;
  }
  const controller = session.controller = new AbortController();
  const active = () => modelDialog.open && modelSession === session && session.controller === controller;
  const timeout = setTimeout(() => controller.abort(), test ? 120000 : 15000);
  $("model-fields").disabled = $("model-test").disabled = $("model-save").disabled = true;
  modelFeedback(test ? "正在测试模型…" : deleting ? "正在删除…" : save ? "正在保存…" : "正在读取模型配置…");
  try {
    const response = await fetch(test ? "/api/model/test?profiles=1" : "/api/model?profiles=1", {
      method: test || save || deleting ? "POST" : "GET",
      headers: {"X-AllRound": "1", "X-AllRound-Mode": mode, "Content-Type": "application/json"},
      body: deleting ? JSON.stringify({profile_id: session.id, delete: true}) : test || save ? JSON.stringify({
        profile_id: session.id, base_url: modelEndpoint(), model: $("model-id").value.trim(), token: $("model-token").value.trim(),
        record_reasoning: $("model-reasoning").checked, clear_token: $("model-clear").checked,
      }) : undefined,
      signal: controller.signal, cache: "no-store", redirect: "error",
    });
    const data = await response.json();
    if (!active()) return;
    if (!response.ok) {
      modelFeedback(data.error || "操作失败，请检查模型设置。", true);
    } else if (test) {
      modelFeedback(data.message + " 此次测试未保存配置。");
    } else if (data.mode !== mode) {
      modelFeedback("工作站响应异常，请重新打开配置。", true);
    } else {
      if (!Array.isArray(data.profiles)) {
        modelFeedback("请重启工作站以使用多模型配置。", true);
        return;
      }
      session.profiles = data.profiles;
      session.activeId = data.active_id;
      selectProfile(session.activeId);
      modelFeedback(data.warning || (deleting ? "已删除配置。" : save ? "已保存，模型配置已生效。" : ""), Boolean(data.warning));
      if (save) refresh();
    }
  } catch {
    if (active()) modelFeedback(save
      ? "未收到保存结果，请重新打开配置核对。"
      : "请求超时或连接中断，请稍后重试。", true);
  } finally {
    clearTimeout(timeout);
    if (active() && session.loaded) {
      $("model-fields").disabled = $("model-test").disabled = $("model-save").disabled = false;
    }
  }
}

$("configure").onclick = () => {
  modelSession = {};
  $("model-profile").replaceChildren();
  $("profile-delete").hidden = true;
  $("model-form").reset();
  $("model-state").textContent = $("model-token-hint").textContent = "";
  $("model-clear-row").hidden = true;
  openSettingsDialog(modelDialog);
  modelRequest("load");
};
$("model-dismiss").onclick = () => modelDialog.close();
modelDialog.onclose = () => {
  if (modelDialog.open || !modelSession) return;
  if (location.hash === "#model") history.replaceState(null, "", "#new");
  modelSession.controller?.abort();
  modelSession = null;
  $("model-form").reset();
};
function switchDraft(id) {
  if (modelSession.dirty && !confirm("放弃这套配置尚未保存的修改？")) {
    $("model-profile").value = modelSession.id;
    return;
  }
  selectProfile(id);
}

$("model-profile").onchange = event => switchDraft(event.target.value);
$("profile-add").onclick = () => {
  switchDraft("");
  if (!modelSession.id) $("model-url").focus();
};
$("profile-delete").onclick = () => {
  const label = $("model-profile").selectedOptions[0].text;
  if (confirm("删除配置「" + label + "」及其已保存的密钥？")) modelRequest("delete");
};
$("model-form").oninput = event => {
  if (event.target === $("model-profile")) return;
  modelSession.dirty = true;
  if (modelSession.id !== modelSession.activeId) $("model-save").textContent = "保存并启用";
  // A freshly typed key must never follow an edit to another service's URL.
  if (event.target === $("model-url")) $("model-token").value = "";
  modelFeedback("");
  modelOptions();
};
$("model-test").onclick = () => modelRequest("test");
$("model-form").onsubmit = event => {
  event.preventDefault();
  if (!$("model-save").disabled) modelRequest("save");
};

// Never put the mail credentials into the regular poll, chat drafts or storage.
const mailDialog = $("mail-dialog");
let mailSession;

function attachmentLimit(input) {
  const value = input.valueAsNumber;
  return Number.isInteger(value) && value >= Number(input.min) && value <= Number(input.max) ? value : null;
}

function mailOptions() {
  const model = $("mail-model").checked;
  const saved = mailSession.saved;
  const sameAccount = $("mail-address").value.trim().toLowerCase() === saved.address;
  const sameServer = sameAccount && $("mail-host").value.trim() === saved.host &&
    $("mail-smtp-host").value.trim() === saved.smtp_host && $("mail-port").valueAsNumber === saved.port &&
    $("mail-smtp-port").valueAsNumber === saved.smtp_port;
  $("mail-password").placeholder = saved.has_password && sameServer ? "已保存，留空沿用" : "邮箱提供的客户端授权码";
  const hasCode = sameAccount && saved.has_code;
  $("mail-phone").hidden = !model;
  $("mail-attachments").disabled = !model;
  if (!model) $("mail-attachments").checked = false;
  $("mail-file-limits").hidden = !$("mail-attachments").checked;
  const size = attachmentLimit($("mail-attachment-mb"));
  $("mail-encoded-size").textContent = size ? "满额附件编码后约 " + (size * 1.37).toFixed(1) + " MiB。" : "";
  $("mail-code").placeholder = hasCode ? "已保存，留空沿用，输入 - 清除" : "8–64 位英文字母、数字、下划线或连字符";
  const code = $("mail-code").value.trim();
  const useCode = code ? code !== "-" : hasCode;
  const prefix = useCode ? "[任务:口令]" : "[任务]";
  $("mail-subject").textContent = prefix + " 检查运行环境";
  $("mail-phone-prefix").textContent = prefix + " [手机]";
  $("mail-body-hint").textContent = (useCode
    ? "将“口令”替换为任务口令。主题只有该标记时读取纯文本正文。"
    : "也可用“任务”作为主题，将指令写在纯文本正文中。") + "请勿将邮箱授权码写入主题。";
}

function mailSettings(data) {
  mailSession.saved = data;
  $("mail-enabled").checked = data.enabled;
  $("mail-address").value = data.address;
  $("mail-password").value = $("mail-code").value = "";
  $("mail-senders").value = data.senders.join("\n");
  $("mail-model").checked = data.allow_model;
  $("mail-serial").value = data.serial || "";
  $("mail-reply").checked = data.reply;
  $("mail-attachments").checked = data.attachments;
  $("mail-attachment-mb").value = data.attachment_mb ?? 16;
  $("mail-attachment-count").value = data.attachment_count ?? 5;
  $("mail-host").value = data.host;
  $("mail-port").value = data.port || 993;
  $("mail-smtp-host").value = data.smtp_host;
  $("mail-smtp-port").value = data.smtp_port || 465;
  mailOptions();
}

function mailPayload() {
  return {
    enabled: $("mail-enabled").checked, address: $("mail-address").value.trim(),
    password: $("mail-password").value, code: $("mail-code").value,
    senders: $("mail-senders").value.split(/[\s,，;；]+/u).filter(Boolean),
    host: $("mail-host").value.trim(), port: $("mail-port").valueAsNumber,
    reply: $("mail-reply").checked, smtp_host: $("mail-smtp-host").value.trim(),
    smtp_port: $("mail-smtp-port").valueAsNumber, allow_model: $("mail-model").checked,
    attachments: $("mail-attachments").checked,
    attachment_mb: attachmentLimit($("mail-attachment-mb")) ?? mailSession.saved.attachment_mb ?? 16,
    attachment_count: attachmentLimit($("mail-attachment-count")) ?? mailSession.saved.attachment_count ?? 5,
    serial: $("mail-model").checked ? $("mail-serial").value.trim() : "",
  };
}

function mailFeedback(text, error = false) {
  $("mail-feedback").hidden = !text;
  $("mail-feedback").classList.toggle("error", error);
  $("mail-feedback").textContent = text;
}

async function mailRequest(action) {
  const session = mailSession;
  const test = action === "test", save = action === "save", poll = action === "poll";
  if ((test || save) && $("mail-attachments").checked) {
    for (const field of [$("mail-attachment-mb"), $("mail-attachment-count")]) {
      if (!field.reportValidity()) return;
    }
  }
  clearTimeout(session.timer);
  session.controller?.abort();
  const controller = session.controller = new AbortController();
  const active = () => mailDialog.open && mailSession === session && session.controller === controller;
  const timeout = setTimeout(() => controller.abort(), test || save ? 60000 : 8000);
  if (!poll) {
    $("mail-fields").disabled = $("mail-test").disabled = $("mail-save").disabled = true;
    mailFeedback(test ? "正在测试连接…" : save ? "正在保存…" : "");
  }
  try {
    const response = await fetch(test ? "/api/mail/test" : "/api/mail", {
      method: test || save ? "POST" : "GET",
      body: test || save ? JSON.stringify(mailPayload()) : undefined,
      headers: {"X-AllRound": "1", "X-AllRound-Mode": mode, "Content-Type": "application/json"},
      signal: controller.signal, cache: "no-store", redirect: "error",
    });
    const data = await response.json();
    if (!active()) return;
    if (!response.ok) {
      if (poll) $("mail-status").textContent = "暂时无法更新运行状态。";
      else mailFeedback(data.error || "请求失败，请检查设置。", true);
      return;
    }
    if (test) {
      mailFeedback(data.message + " 测试不会保存更改。");
    } else {
      // Periodic status updates must leave an in-progress edit untouched.
      $("mail-status").textContent = data.status;
      $("mail-result").textContent = data.last_result;
      if (!poll) {
        mailSettings(data);
        session.loaded = true;
        if (save) mailFeedback("邮件设置已保存。");
      }
    }
  } catch {
    if (!active()) return;
    if (poll) $("mail-status").textContent = "暂时无法更新运行状态。";
    else mailFeedback(save ? "未收到保存结果，请重新打开设置核对。" : "请求超时或连接中断，请稍后重试。", true);
  } finally {
    clearTimeout(timeout);
    if (active()) {
      if (session.loaded) {
        $("mail-fields").disabled = $("mail-test").disabled = $("mail-save").disabled = false;
        session.timer = setTimeout(() => mailRequest("poll"), 6000);
      } else {
        $("mail-status").textContent = "未加载设置，请关闭后重新打开。";
      }
    }
  }
}

$("mail-open").onclick = () => {
  mailSession = {};
  $("mail-status").textContent = "正在读取设置…";
  $("mail-result").textContent = "";
  $("mail-device-info").textContent = "";
  $("mail-default").hidden = true;
  $("mail-devices").replaceChildren();
  $("mail-refresh").disabled = false;
  openSettingsDialog(mailDialog);
  mailRequest("load");
};
$("mail-dismiss").onclick = () => mailDialog.close();
$("mail-refresh").onclick = () => refreshDevices("mail", mailSession);
async function refreshDevices(prefix, session) {
  const active = () => session === (prefix === "mail" ? mailSession : wechatSession);
  const info = $(prefix + "-device-info"), devicesList = $(prefix + "-devices");
  const button = $(prefix + "-refresh");
  const fill = $(prefix + "-default");
  fill.hidden = true;
  button.disabled = true;
  info.textContent = "正在查找 ADB 设备…";
  devicesList.replaceChildren();
  try {
    const data = await workRequest("/api/phones", null, AbortSignal.timeout(15000));
    if (!active()) return;
    const devices = phoneOptions(data, devicesList);
    const online = devices.some(p => p.serial === data.default_serial);
    fill.hidden = !online;
    fill.onclick = () => {
      if (!active() || !online) return;
      const input = $(prefix + "-serial");
      input.value = data.default_serial;
      input.dispatchEvent(new Event("input", {bubbles: true}));
      info.textContent = "已填入默认手机，保存后生效。";
    };
    const hint = data.default_serial ? "默认手机 " + data.default_serial + (online ? "。" : " 未在线。") : "";
    info.textContent = data.error || hint + (devices.length
      ? "找到 " + devices.length + " 台已授权手机，请选择并保存。"
      : "未发现已授权手机，请到「工作站设置」检查连接。");
  } catch (error) {
    if (active()) info.textContent = error.message;
  } finally {
    if (active()) button.disabled = false;
  }
}
mailDialog.onclose = () => {
  if (location.hash === "#mail") history.replaceState(null, "", "#new");
  clearTimeout(mailSession.timer);
  mailSession.controller?.abort();
  $("mail-form").reset();
  mailSession = null;
};
$("mail-address").onchange = () => {
  const saved = mailSession?.saved;
  if (!saved?.address || saved.address.split("@")[1] === $("mail-address").value.trim().toLowerCase().split("@")[1]) return;
  // Do not send a new provider's credential to the old provider's hidden endpoints.
  if ($("mail-host").value === saved.host) $("mail-host").value = "";
  if ($("mail-smtp-host").value === saved.smtp_host) $("mail-smtp-host").value = "";
  $("mail-servers").open = true;
  mailOptions();
};
$("mail-form").oninput = () => { mailFeedback(""); mailOptions(); };
$("mail-test").onclick = () => mailRequest("test");
$("mail-form").onsubmit = event => {
  event.preventDefault();
  if (!$("mail-save").disabled) mailRequest("save");
};

const wechatDialog = $("wechat-dialog");
let wechatSession;

function wechatFeedback(text, error = false) {
  $("wechat-feedback").hidden = !text;
  $("wechat-feedback").classList.toggle("error", error);
  $("wechat-feedback").textContent = text;
}

function wechatState(data, action) {
  const session = wechatSession;
  const waiting = ["wait", "scanned", "pin"].includes(data.login);
  const newOwner = data.bound !== session.bound || data.owner !== session.owner;
  const changedStep = session.login !== data.login;
  // Preserve unsaved settings while polling, but never apply a draft to another account.
  if (!session.dirty || newOwner || action === "save" || action === "unbind") {
    $("wechat-enabled").checked = data.bound && data.enabled;
    $("wechat-progress").checked = data.progress ?? true;
    $("wechat-attachments").checked = data.attachments ?? false;
    $("wechat-file-limits").hidden = !$("wechat-attachments").checked;
    session.attachmentMb = data.attachment_mb ?? 16;
    session.attachmentCount = data.attachment_count ?? 5;
    $("wechat-attachment-mb").value = session.attachmentMb;
    $("wechat-attachment-count").value = session.attachmentCount;
    $("wechat-serial").value = data.serial || "";
    session.dirty = false;
  }
  if (newOwner || changedStep) wechatFeedback("");
  session.bound = data.bound;
  session.owner = data.owner;
  session.login = data.login;
  $("wechat-status").textContent = data.status;
  $("wechat-result").textContent = data.last_result;
  $("wechat-owner").textContent = data.bound ? "已绑定 · " + data.owner : "尚未绑定微信";
  $("wechat-login-hint").textContent = ({
    wait: "请用本人微信扫码，勿将二维码转发给他人。",
    scanned: "已扫码，请在微信中确认。",
    pin: "请完成微信验证码验证。",
    expired: "二维码已过期，请重新扫码。",
  })[data.login] || "";
  $("wechat-login").hidden = waiting;
  $("wechat-login").textContent = data.bound || data.login === "expired" ? "重新扫码" : "扫码绑定";
  $("wechat-cancel").hidden = !waiting;
  $("wechat-unbind").hidden = !data.bound || waiting;
  $("wechat-pin-form").hidden = data.login !== "pin";
  if (changedStep || data.login !== "pin") $("wechat-pin").value = "";
  $("wechat-settings").hidden = $("wechat-actions").hidden = !data.bound || waiting;
  const qr = $("wechat-qr");
  qr.hidden = data.login !== "wait" || !/^data:image\/png;base64,[A-Za-z0-9+/]+={0,2}$/.test(data.qr);
  if (qr.hidden) qr.removeAttribute("src");
  else if (qr.getAttribute("src") !== data.qr) qr.src = data.qr;
  if (action === "save") wechatFeedback(data.enabled ? "已保存，开始自动执行微信任务。" : "已保存，自动执行已关闭。");
  if (action === "unbind") wechatFeedback("已解除本机绑定。");
}

async function wechatRequest(action) {
  const session = wechatSession;
  if (!session || !ready || session.sending || !wechatDialog.open) return;
  const body = action ? {action} : undefined;
  if (action === "pin") {
    body.pin = $("wechat-pin").value.trim();
    $("wechat-pin").value = "";
    if (!body.pin) return wechatFeedback("请输入微信验证码。", true);
  } else if (action === "save") {
    const mb = $("wechat-attachment-mb"), count = $("wechat-attachment-count");
    body.attachments = $("wechat-attachments").checked;
    if (body.attachments && (!mb.reportValidity() || !count.reportValidity())) return;
    body.attachment_mb = attachmentLimit(mb) ?? session.attachmentMb;
    body.attachment_count = attachmentLimit(count) ?? session.attachmentCount;
    body.enabled = $("wechat-enabled").checked;
    body.progress = $("wechat-progress").checked;
    body.serial = $("wechat-serial").value.trim();
  }
  clearTimeout(session.timer);
  session.controller?.abort();
  const controller = session.controller = new AbortController();
  const active = () => wechatDialog.open && wechatSession === session &&
    session.controller === controller;
  const timeout = session.timer = setTimeout(() => controller.abort(), action ? 30000 : 8000);
  if (action) {
    session.sending = true;
    $("wechat-fields").disabled = $("wechat-save").disabled = true;
    wechatFeedback(action === "login" ? "正在获取二维码…" : "正在提交…");
  }
  try {
    const response = await fetch("/api/wechat", {
      method: action ? "POST" : "GET", body: JSON.stringify(body),
      headers: {"X-AllRound": "1", "X-AllRound-Mode": mode, "Content-Type": "application/json"},
      cache: "no-store", redirect: "error", signal: controller.signal,
    });
    const data = await response.json();
    if (!active()) return;
    if (!response.ok || data.mode !== mode) {
      if (action) wechatFeedback(data.error || "操作失败，请检查微信状态。", true);
      else $("wechat-status").textContent = data.error || "暂时无法读取微信状态。";
      return;
    }
    if (action) wechatFeedback("");
    wechatState(data, action);
  } catch {
    if (!active()) return;
    if (action) wechatFeedback("未收到操作结果，请核对微信状态后再试。", true);
    else $("wechat-status").textContent = "暂时无法连接，正在重试…";
  } finally {
    clearTimeout(timeout);
    if (active()) {
      session.sending = false;
      $("wechat-fields").disabled = $("wechat-save").disabled = !session.login;
      session.timer = setTimeout(() => wechatRequest(), 2000);
    }
  }
}

$("wechat-open").onclick = () => {
  wechatSession = {};
  $("wechat-status").textContent = "正在读取微信状态…";
  $("wechat-fields").disabled = $("wechat-save").disabled = true;
  $("wechat-actions").hidden = $("wechat-settings").hidden = $("wechat-pin-form").hidden = true;
  $("wechat-login").hidden = $("wechat-cancel").hidden = $("wechat-unbind").hidden = true;
  $("wechat-owner").textContent = $("wechat-login-hint").textContent = $("wechat-result").textContent = "";
  $("wechat-device-info").textContent = "";
  $("wechat-default").hidden = true;
  $("wechat-devices").replaceChildren();
  $("wechat-refresh").disabled = false;
  wechatFeedback("");
  openSettingsDialog(wechatDialog);
  wechatRequest();
};
$("wechat-dismiss").onclick = () => wechatDialog.close();
wechatDialog.onclose = () => {
  if (wechatDialog.open || !wechatSession) return;
  if (location.hash === "#wechat") history.replaceState(null, "", "#new");
  clearTimeout(wechatSession.timer);
  wechatSession.controller?.abort();
  wechatSession = null;
  $("wechat-qr").hidden = true;
  $("wechat-qr").removeAttribute("src");
  $("wechat-pin").value = $("wechat-serial").value = "";
};
for (const key of ["enabled", "progress", "serial", "attachments", "attachment-mb", "attachment-count"]) {
  $("wechat-" + key).oninput = () => {
    wechatSession.dirty = true;
    $("wechat-file-limits").hidden = !$("wechat-attachments").checked;
    wechatFeedback("");
  };
}
$("wechat-refresh").onclick = () => refreshDevices("wechat", wechatSession);
$("wechat-login").onclick = () => wechatRequest("login");
$("wechat-cancel").onclick = () => wechatRequest("cancel");
$("wechat-pin-form").onsubmit = event => {
  event.preventDefault();
  wechatRequest("pin");
};
$("wechat-save").onclick = () => wechatRequest("save");
$("wechat-unbind").onclick = () => {
  if (window.confirm("解除本机微信绑定并停止接收微信任务？再次使用需要重新扫码。")) {
    wechatRequest("unbind");
  }
};

$("search").oninput = searchChanged;
for (const [button, target] of [[$("recent-chats"), recent], [$("archived-chats"), archived]]) {
  button.onclick = () => {
    if (target === collection) return;
    showNewest = alignCollection = false;
    showCollection(target);
    refresh();
  };
}
$("more-chats").onclick = () => {
  $("more-chats").disabled = true;
  collection.pages++;
  refresh();
};
$("earlier").onclick = earlier;
$("latest").onclick = bottom;
$("copy-draft").onclick = async () => {
  const text = promptBox.value, token = selection;
  if (!missing || !text) return;
  try {
    await navigator.clipboard.writeText(text);
    if (token === selection) message("草稿已复制，可粘贴到新会话。");
  } catch {
    if (token !== selection) return;
    promptBox.focus();
    promptBox.select();
    message("草稿已选中，请手动复制。");
  }
};
view.onscroll = scrolled;
$("new-chat").onclick = () => {
  resetSearch();
  history.pushState(null, "", "#new");
  fromHash();
  promptBox.focus();
};
$("open-side").onclick = () => drawer(true);
$("close-side").onclick = $("shade").onclick = () => drawer(false);
$("attach").onclick = () => {
  showNewest = false;
  filePicker.click();
};
filePicker.onchange = () => {
  addFiles(filePicker.files);
  filePicker.value = "";
};
promptBox.onpaste = event => {
  if (!event.clipboardData?.files.length) return;
  event.preventDefault();
  addFiles(event.clipboardData.files, true);
};
$("composer").ondragover = event => {
  if (!event.dataTransfer.types.includes("Files")) return;
  event.preventDefault();
  $("composer").classList.add("dropping");
};
$("composer").ondragleave = event => {
  if (!$("composer").contains(event.relatedTarget)) $("composer").classList.remove("dropping");
};
$("composer").ondrop = event => {
  $("composer").classList.remove("dropping");
  if (!event.dataTransfer.files.length) return;
  event.preventDefault();
  addFiles(event.dataTransfer.files);
};
$("composer").onsubmit = event => {
  event.preventDefault();
  const text = promptBox.value.trim();
  const route = destination();
  if (text && route) post("/api/tasks", {text, conversation_id: current || null, ...route});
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
  if (event.key !== "Escape" || document.querySelector("dialog[open]")) return;
  if (conversationSession) closeConversationPanel(true);
  else if (selecting && !changingChats) setSelecting(false);
  else { quick(false); drawer(false); }
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    clearTimeout(timer);
    hideCode();
  }
  else refresh();
});
window.addEventListener("pageshow", event => {
  if (remoteView && event.persisted) location.reload();
});
window.addEventListener("hashchange", fromHash);
window.addEventListener("pagehide", () => {
  stopPhoneQr();
  discardDetails();
  closeConversationPanel();
  if (schedulesDialog.open) schedulesDialog.close();
  if (modelDialog.open) modelDialog.close();
  if (wechatDialog.open) wechatDialog.close();
  if (settingsDialog.open) settingsDialog.close();
  choiceRequest?.abort();
});
fromHash();
