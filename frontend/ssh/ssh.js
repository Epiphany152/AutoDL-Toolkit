"use strict";
// SSH 连接管理：实例列表、初始化表单、删除与日志对话框。任务进度与网页交互见 ssh-job.js。
const SSH = window.SSH = {meta: null, instances: [], orphans: [], busy: false};
SSH.$ = id => document.getElementById(id);
const $ = SSH.$;

function setOnline(online) {
  if (online) $("local").removeAttribute("data-mode"); else $("local").dataset.mode = "offline";
  $("connection").textContent = online ? "本地控制台" : "本地服务未连接";
}

SSH.api = async function api(path, body) {
  const init = body === undefined ? {cache: "no-store"} : {
    method: "POST", cache: "no-store", redirect: "error", body: JSON.stringify(body),
    headers: {"content-type": "application/json", "x-grab-panel": "1"}
  };
  let response;
  try { response = await fetch(path, init); }
  catch (_) { setOnline(false); throw new Error("无法连接本地服务，请确认启动窗口仍在运行。"); }
  setOnline(true);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : `请求失败（HTTP ${response.status}）`);
  return data;
};

// 展开区由 CSS 连续改变高度。列表刷新、反馈文字等离散变化则从卡片当前可见高度过渡。
const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
reducedMotion.addEventListener("change", event => {
  if (event.matches) {
    document.getAnimations().filter(animation => animation.id === "card-height").forEach(animation => animation.cancel());
  }
});

function resizeCard(card, update) {
  if (!card?.isConnected || reducedMotion.matches) {
    update();
    return;
  }
  const before = card.getBoundingClientRect().height;
  card.getAnimations().find(animation => animation.id === "card-height")?.cancel();
  update();
  const after = card.getBoundingClientRect().height;
  if (Math.abs(before - after) > 1) {
    card.animate([{height: before + "px"}, {height: after + "px"}],
      {id: "card-height", duration: 220, easing: "ease-out"});
  }
}

SSH.feedback = (id, text, error = false) => {
  const node = $(id);
  resizeCard(node.closest("#savedCard, #initCard"), () => {
    node.textContent = text || "";
    node.classList.toggle("error", Boolean(error));
  });
};
SSH.messagesText = messages => (messages || []).map(message => message.text).join("\n");

let copyFeedbackTimer;
function copyButton(label, value, className = "copy-value") {
  const button = element("button", className, value);
  button.type = "button";
  button.title = "点击复制" + label;
  button.setAttribute("aria-label", `复制${label}：${value}`);
  button.addEventListener("click", async () => {
    const feedback = $("copyFeedback");
    try {
      await navigator.clipboard.writeText(value);
      feedback.textContent = "已复制" + label;
    } catch {
      feedback.textContent = "复制失败，请检查浏览器的剪贴板权限。";
    }
    feedback.classList.add("visible");
    clearTimeout(copyFeedbackTimer);
    copyFeedbackTimer = setTimeout(() => feedback.classList.remove("visible"), 1800);
  });
  return button;
}

SSH.infoRows = rows => {
  const list = document.createElement("dl");
  list.className = "details";
  for (const [label, value] of rows) {
    const term = document.createElement("dt"), detail = document.createElement("dd");
    term.textContent = label;
    if (label === "主机名" || label === "SSH 端口") detail.append(copyButton(label, value));
    else detail.textContent = value;
    detail.className = "mono";
    list.append(term, detail);
  }
  return list;
};

SSH.setBusy = busy => {
  SSH.busy = busy;
  updateInitAction();
  $("stopOrphans").disabled = busy;
  document.querySelectorAll("#instances button:is([data-act=connect], [data-act=auth], [data-act=stop], [data-act=delete])")
    .forEach(button => { button.disabled = busy; });
};

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function actionButton(text, act, className) {
  const button = element("button", className, text);
  button.type = "button";
  button.dataset.act = act;
  return button;
}

const expanded = new Set();
const terminalStatus = new Map();
let lastListSignature = "";
let listRequest = 0;
let infoScrollFrame = 0;
const instanceSort = setupInstanceSorting($("instances"), async (row, anchor, placement) => {
  try {
    const {order} = await SSH.api("/api/ssh/instances/move", {
      instance_id: row.dataset.terminalId, anchor_id: anchor.dataset.terminalId, placement
    });
    const ranks = new Map(order.map((id, index) => [id, index]));
    SSH.instances.sort((a, b) => (ranks.get(a.terminal_id) ?? -1) - (ranks.get(b.terminal_id) ?? -1));
    SSH.feedback("listFeedback", "");
  } catch (error) {
    lastListSignature = "";
    SSH.feedback("listFeedback", error.message, true);
  }
  // 新请求同时作废排序前尚未返回的列表快照。
  SSH.loadInstances();
}, () => syncInstances());

function followInfoExpansion(panelId) {
  // 轮询可能替换列表节点，每帧按同一实例的面板 ID 定位。
  const panel = $(panelId);
  if (!panel || panel.inert) return;
  panel.scrollIntoView({block: "nearest", inline: "nearest", behavior: "instant"});
  if (panel.getAnimations().length) {
    infoScrollFrame = requestAnimationFrame(() => followInfoExpansion(panelId));
  }
}

function renderTerminalStatus(row) {
  const state = terminalStatus.get(row.dataset.terminalId);
  const feedback = row.querySelector(".terminal-feedback");
  resizeCard(row.closest("#savedCard"), () => {
    feedback.textContent = state?.message || "";
    feedback.classList.toggle("error", Boolean(state?.error));
  });
  row.querySelector('[data-act="terminal"]').disabled = Boolean(state?.pending);
}

// 轮询可能重建或重排列表，每次都按实例 ID 更新当前卡片。
function refreshTerminalStatus(id) {
  const row = $("instances").querySelector(`li[data-terminal-id="${CSS.escape(id)}"]`);
  if (row) renderTerminalStatus(row);
  else terminalStatus.delete(id);
}

async function openInstanceTerminal(row) {
  const id = row.dataset.terminalId;
  if (terminalStatus.get(id)?.pending) return;
  terminalStatus.set(id, {pending: true, message: "正在检查实例的 SSH 连接…"});
  renderTerminalStatus(row);
  let feedback;
  try {
    const shell = $("terminalShell").querySelector("input:checked").value;
    const result = await SSH.api("/api/ssh/instances/terminal", {instance_id: id, shell});
    feedback = {message: result.key_verified
      ? "SSH 连接检查通过，终端正在连接该实例。"
      : "SSH 服务已响应，请在终端中完成身份验证。"};
  } catch (error) {
    feedback = {message: error.message, error: true};
  }
  terminalStatus.set(id, feedback);
  refreshTerminalStatus(id);
  setTimeout(() => {
    if (terminalStatus.get(id) !== feedback) return;
    terminalStatus.delete(id);
    refreshTerminalStatus(id);
  }, feedback.error ? 6000 : 3000);
}

function renderInstances() {
  const list = $("instances"), alias = SSH.meta ? SSH.meta.alias : "autodl-current";
  const scrollTop = list.scrollTop;
  const active = document.activeElement;
  const focusedRow = list.contains(active) ? active.closest("li") : null;
  const buttonIndex = focusedRow ? Array.from(focusedRow.querySelectorAll("button")).indexOf(active) : -1;
  const fragment = document.createDocumentFragment();
  list.hidden = SSH.instances.length === 0;
  $("empty").hidden = SSH.instances.length > 0;
  $("instanceCount").textContent = String(SSH.instances.length);
  $("instanceCount").setAttribute("aria-label", `实例数量 ${SSH.instances.length}`);
  for (const item of SSH.instances) {
    const row = element("li", "instance");
    row.dataset.terminalId = item.terminal_id;
    const head = element("div", "instance-head");
    const address = element("span", "mono instance-address");
    address.append(copyButton("主机名", `${item.user}@${item.host}`), ":", copyButton("SSH 端口", String(item.port)));
    head.append(element("strong", "", item.name || item.host), address);
    const grip = element("button", "sort-grip");
    grip.type = "button";
    grip.hidden = SSH.instances.length < 2;
    grip.title = "拖动排序，也可按 ↑ 或 ↓ 移动";
    grip.setAttribute("aria-label", `调整 ${item.name || item.host} 的顺序，上下方向键移动`);
    head.append(grip);
    const tags = element("div", "tags"), tunnel = item.tunnel || {};
    if (tunnel.running === null || tunnel.running === undefined) tags.append(element("span", "tag unknown", "隧道进程状态未知"));
    else {
      const status = tunnel.running
        ? element("span", "tag on", `SSH 隧道进程运行中 · PID ${tunnel.pid}`)
        : element("span", "tag off", "SSH 隧道进程未运行");
      status.title = "此状态仅表示本地 SSH 进程是否存在；远程代理可用性以连接任务中的 ChatGPT HTTP 健康检查为准。";
      tags.append(status);
    }
    if (item.alias) tags.append(element("span", "tag alias", `${alias} 指向此实例`));
    const actions = element("div", "instance-actions");
    actions.append(actionButton("连接", "connect", "primary"), actionButton("终端", "terminal"), actionButton("Codex 认证", "auth"), actionButton("连接信息", "info"),
      actionButton("停止隧道", "stop"), actionButton("删除…", "delete", "quiet-danger"));
    const info = SSH.infoRows([["主机名", `${item.user}@${item.host}`], ["SSH 端口", String(item.port)],
      ["代理端口", `127.0.0.1:${item.proxy_port}`], ["身份文件", SSH.meta ? SSH.meta.key_path : "—"],
      ["远程目录", item.work_dir],
      ["SSH 别名", item.alias ? `${alias}（当前指向此实例）` : `${alias} 未指向此实例`]]);
    info.classList.add("instance-info");
    const panel = element("div", "ssh-disclosure");
    panel.id = "connection-info-" + item.terminal_id;
    panel.inert = !expanded.has(item.terminal_id);
    const clip = element("div", "disclosure-clip");
    clip.append(info);
    panel.append(clip);
    const infoButton = actions.querySelector("[data-act=info]");
    infoButton.setAttribute("aria-controls", panel.id);
    infoButton.setAttribute("aria-expanded", String(!panel.inert));
    if (!panel.inert) infoButton.textContent = "收起信息";
    const terminalFeedback = element("p", "feedback terminal-feedback");
    terminalFeedback.setAttribute("role", "status");
    row.append(head, tags, actions, terminalFeedback, panel);
    renderTerminalStatus(row);
    fragment.append(row);
  }
  list.replaceChildren(fragment);
  list.scrollTop = scrollTop;
  if (buttonIndex >= 0) {
    const row = list.querySelector(`li[data-terminal-id="${CSS.escape(focusedRow.dataset.terminalId)}"]`);
    row?.querySelectorAll("button")[buttonIndex]?.focus({preventScroll: true});
  }
  renderOrphans();
  SSH.setBusy(SSH.busy);
}

function renderOrphans() {
  const notice = $("orphanNotice");
  const orphans = SSH.busy ? [] : (SSH.orphans || []);
  const running = orphans.filter(item => item.running).length;
  notice.hidden = orphans.length === 0;
  if (!orphans.length) {
    $("orphanText").textContent = "";
    return;
  }
  const pids = orphans.filter(item => item.pid).map(item => `PID ${item.pid}`).join("、");
  $("orphanText").textContent = running
    ? `发现 ${running} 个仍在运行、但没有实例记录的隧道${pids ? `（${pids}）` : ""}，另有 ${orphans.length - running} 个过期记录。`
    : `发现 ${orphans.length} 个过期的隧道记录。`;
}

function syncInstances() {
  if (instanceSort.active) return;
  // 轮询在数据没有变化时不要重建列表，避免丢失展开动画、滚动位置和焦点。
  const signature = JSON.stringify([SSH.instances, SSH.orphans, SSH.busy, SSH.meta?.alias]);
  if (signature !== lastListSignature) {
    if (lastListSignature) resizeCard($("savedCard"), renderInstances);
    else renderInstances();
    lastListSignature = signature;
  }
  SSH.syncResult?.();
}

SSH.loadInstances = async (manual = false) => {
  const request = ++listRequest;
  if (manual) $("refresh").classList.add("is-loading");
  try {
    const data = await SSH.api("/api/ssh/instances");
    if (request !== listRequest) return;
    SSH.instances = data.instances || [];
    SSH.orphans = data.orphans || [];
    SSH.setBusy(Boolean(data.busy));
    syncInstances();
  } catch (error) {
    if (request === listRequest) SSH.feedback("listFeedback", error.message, true);
  }
  finally {
    if (request === listRequest) $("refresh").classList.remove("is-loading");
  }
};

async function loadMeta() {
  const panel = $("metaInfo");
  delete panel.dataset.error;
  try {
    const meta = SSH.meta = await SSH.api("/api/ssh/meta");
    const rows = [
      ["密钥路径", meta.key_path],
      ["Clash 默认", `127.0.0.1:${meta.proxy_port}`],
      ["配置目录", meta.app_root],
      ["日志目录", meta.log_dir || "logs"]
    ].map(([label, value]) => {
      const button = copyButton(label, value, "environment-row");
      button.replaceChildren(element("span", "", label), element("code", "", value));
      return button;
    });
    panel.replaceChildren(...rows);
    $("toolsNotice").hidden = meta.tools_ready;
    $("toolsNotice").textContent = meta.tools_ready ? "" :
      `未找到 ${meta.missing_tools.join("、")}。请在 Windows 设置 → 系统 → 可选功能中安装 OpenSSH Client，并确认 curl.exe 可用。`;
  } catch (error) {
    panel.textContent = error.message;
    panel.dataset.error = "true";
    SSH.feedback("listFeedback", error.message, true);
  }
}
$("environmentPanel").addEventListener("beforetoggle", event => {
  if (event.newState === "open" && $("metaInfo").dataset.error) loadMeta();
});

$("instances").addEventListener("click", async event => {
  const button = event.target.closest("button[data-act]");
  if (!button) return;
  const row = button.closest("li"), item = SSH.instances.find(record => record.terminal_id === row.dataset.terminalId);
  if (!item) return;
  const target = {host: item.host, port: item.port, name: item.name}, act = button.dataset.act;
  if (act === "info") {
    cancelAnimationFrame(infoScrollFrame);
    const panel = $(button.getAttribute("aria-controls"));
    const open = panel.inert;
    panel.inert = !open;
    if (open) expanded.add(item.terminal_id); else expanded.delete(item.terminal_id);
    button.setAttribute("aria-expanded", String(open));
    button.textContent = open ? "收起信息" : "连接信息";
    if (open) followInfoExpansion(panel.id);
    return;
  }
  if (act === "delete") { openDelete(item); return; }
  if (act === "auth") { await openAuth(item); return; }
  if (act === "terminal") { await openInstanceTerminal(row); return; }
  SSH.feedback("listFeedback", "");
  button.disabled = true;
  try {
    if (act === "connect") SSH.showJob((await SSH.api("/api/ssh/jobs/connect", target)).job);
    if (act === "stop") {
      const response = await SSH.api("/api/ssh/tunnel/stop", target);
      if (response.stopped) {
        const current = SSH.instances.find(instance => instance.terminal_id === item.terminal_id);
        if (current) current.tunnel = {running: false, pid: null};
        syncInstances();
      }
      SSH.feedback("listFeedback", SSH.messagesText(response.messages));
      await SSH.loadInstances();
    }
  } catch (error) { SSH.feedback("listFeedback", error.message, true); }
  finally { button.disabled = SSH.busy; }
});

const INIT_MODES = {
  new: {action: "初始化实例", running: "正在初始化", hint: "首次连接会检查公钥、建立隧道、配置代理并检查 Codex。"},
  clone: {action: "更新克隆实例连接", running: "正在更新连接", hint: "用于克隆实例或地址、端口变更。保留系统盘时会复用已有公钥、Codex 和登录状态，缺项再补齐。"}
};
const selectedMode = () => document.querySelector('input[name="mode"]:checked').value;
let submittingInit = false;

function updateInitAction() {
  const job = SSH.activeJob?.();
  const mode = INIT_MODES[job?.kind];
  let label = INIT_MODES[selectedMode()].action;
  if (submittingInit) label = "正在提交…";
  else if (mode) label = job.state === "waiting" ? "等待操作" : mode.running;
  const button = $("startInit");
  button.disabled = submittingInit || SSH.busy || Boolean(job);
  button.setAttribute("aria-busy", String(submittingInit || Boolean(mode && job.state === "running")));
  if ($("initActionLabel").textContent !== label) $("initActionLabel").textContent = label;
}

function updateInitMode() {
  $("modeHint").textContent = INIT_MODES[selectedMode()].hint;
  updateInitAction();
}
$("initForm").addEventListener("change", event => {
  if (event.target.matches('input[name="mode"]')) resizeCard($("initCard"), updateInitMode);
});
updateInitMode();

function mountAuthFields(id, allowAuto) {
  const container = $(id);
  container.append($("authFields").content.cloneNode(true));
  const choices = container.querySelector(".choice-list"), fields = container.querySelector(".api-fields");
  if (!allowAuto) {
    choices.querySelector('[value="auto"]').closest("label").remove();
    choices.querySelector("legend").textContent = "选择认证方式";
  }
  const mode = choices.form.elements.namedItem("authMode");
  const url = fields.querySelector('[name="baseUrl"]'), key = fields.querySelector("[data-api-key]");
  function select(value) {
    mode.value = value;
    fields.closest(".ssh-disclosure").inert = fields.disabled = value !== "api_key";
    if (fields.disabled) key.value = "";
  }
  choices.addEventListener("change", () => select(mode.value));
  function takeValue() {
    if (mode.value !== "api_key") return {mode: mode.value};
    const auth = {mode: mode.value, base_url: url.value.trim(), api_key: key.value};
    key.value = "";
    return auth;
  }
  return {select, url, key, takeValue};
}
const initAuth = mountAuthFields("initAuth", true), savedAuth = mountAuthFields("savedAuth", false);
window.addEventListener("pagehide", () => { initAuth.key.value = savedAuth.key.value = ""; });
let authTarget = null;

function setAuthStatus(mode, message) {
  const status = $("authStatus");
  status.dataset.mode = mode;
  status.textContent = message;
}

async function openAuth(item) {
  const target = {instance_id: item.terminal_id};
  authTarget = target;
  $("savedAuthForm").reset();
  savedAuth.select("chatgpt");
  $("authInstanceName").textContent = item.name || item.host;
  $("authEndpoint").textContent = `${item.user}@${item.host}:${item.port}`;
  setAuthStatus("loading", "正在读取远端认证状态…");
  SSH.feedback("authFeedback", "");
  $("saveAuth").disabled = true;
  $("savedAuth").inert = true;
  $("authDialog").showModal();
  try {
    const state = await SSH.api("/api/ssh/instances/auth/status", target);
    if (authTarget !== target) return;
    setAuthStatus(state.mode, state.label);
    savedAuth.select(["api_key", "missing_key", "openai_key"].includes(state.mode) ? "api_key" : "chatgpt");
    savedAuth.url.value = state.base_url || "";
    $("saveAuth").disabled = false;
  } catch (error) {
    if (authTarget === target) setAuthStatus("error", error.message);
  } finally {
    if (authTarget === target) $("savedAuth").inert = false;
  }
}
$("closeAuth").addEventListener("click", () => $("authDialog").close());
$("authDialog").addEventListener("close", () => { authTarget = null; savedAuth.key.value = ""; });
$("savedAuthForm").addEventListener("submit", async event => {
  event.preventDefault();
  const target = authTarget;
  if (!target || $("saveAuth").disabled) return;
  $("saveAuth").disabled = true;
  try {
    const result = await SSH.api("/api/ssh/jobs/auth", {...target, auth: savedAuth.takeValue()});
    if (authTarget === target) $("authDialog").close();
    SSH.showJob(result.job);
  } catch (error) {
    if (authTarget === target) SSH.feedback("authFeedback", error.message, true);
  } finally {
    if (authTarget === target) $("saveAuth").disabled = false;
  }
});

$("initForm").addEventListener("submit", async event => {
  event.preventDefault();
  if ($("startInit").disabled) return;
  submittingInit = true;
  updateInitAction();
  SSH.feedback("initFeedback", "");
  try {
    const body = {mode: selectedMode(), command: $("command").value.trim(), name: $("instanceName").value.trim(), auth: initAuth.takeValue()};
    const result = await SSH.api("/api/ssh/jobs/init", body);
    SSH.showJob(result.job);
  } catch (error) { SSH.feedback("initFeedback", error.message, true); }
  finally {
    submittingInit = false;
    updateInitAction();
  }
});

let deleting = null;
function openDelete(item) {
  if (!item) return;
  deleting = item;
  $("deleteTarget").textContent = `${item.name}　${item.user}@${item.host}:${item.port}`;
  $("deleteForm").reset();
  $("deleteDialog").returnValue = "";
  $("deleteDialog").showModal();
}

$("deleteDialog").addEventListener("close", async () => {
  const item = deleting;
  deleting = null;
  if ($("deleteDialog").returnValue !== "confirm" || !item) return;
  const mode = Number(new FormData($("deleteForm")).get("deleteMode"));
  try {
    const data = await SSH.api("/api/ssh/instances/delete", {host: item.host, port: item.port, name: item.name, mode});
    SSH.feedback("listFeedback", SSH.messagesText(data.messages));
  } catch (error) { SSH.feedback("listFeedback", error.message, true); }
  await SSH.loadInstances();
});

$("openLog").addEventListener("click", async () => {
  try {
    const data = await SSH.api("/api/ssh/log");
    $("logPath").textContent = data.path;
    $("logContent").textContent = data.content || "本次启动的日志还没有内容。";
    $("logDialog").showModal();
    $("logContent").scrollTop = $("logContent").scrollHeight;
  } catch (error) { SSH.feedback("listFeedback", error.message, true); }
});
$("closeLog").addEventListener("click", () => $("logDialog").close());
$("refresh").addEventListener("click", () => SSH.loadInstances(true));
$("stopOrphans").addEventListener("click", async () => {
  const button = $("stopOrphans");
  button.disabled = true;
  SSH.feedback("listFeedback", "");
  try {
    const data = await SSH.api("/api/ssh/orphans/stop", {});
    SSH.feedback("listFeedback", SSH.messagesText(data.messages));
  } catch (error) { SSH.feedback("listFeedback", error.message, true); }
  finally {
    await SSH.loadInstances();
    button.disabled = SSH.busy;
  }
});

loadMeta().then(() => SSH.loadInstances());
// 隧道可能在页面外断开，空闲时定期刷新状态。
setInterval(() => { if (!document.hidden && !SSH.busy) SSH.loadInstances(); }, 10000);
