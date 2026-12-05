"use strict";
// SSH 连接管理：实例列表、初始化表单、删除与日志对话框。任务进度与网页交互见 ssh-job.js。
const SSH = window.SSH = {meta: null, instances: [], groups: [], groupError: "", orphans: [], busy: false};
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

const SAVED_FEEDBACK_MS = 3000;
let listFeedbackTimer;
function showListFeedback(text, tone = "info", autoHide = tone !== "fail") {
  const notice = $("listNotice");
  clearTimeout(listFeedbackTimer);
  resizeCard($("savedCard"), () => {
    notice.dataset.tone = tone;
    notice.hidden = !text;
    $("listFeedback").textContent = text || "";
    $("dismissListFeedback").hidden = !text || autoHide;
  });
  if (text && autoHide) listFeedbackTimer = setTimeout(() => showListFeedback(""), SAVED_FEEDBACK_MS);
}

SSH.feedback = (id, text, error = false) => {
  if (id === "listFeedback") return showListFeedback(text, error ? "fail" : "info");
  const node = $(id);
  resizeCard(node.closest("#savedCard, #initCard"), () => {
    node.textContent = text || "";
    node.classList.toggle("error", Boolean(error));
  });
};
SSH.messagesText = messages => (messages || []).map(message => message.text).join("\n");
function showListMessages(messages) {
  const tone = ["fail", "warn", "ok"].find(level => messages?.some(message => message.level === level)) || "info";
  showListFeedback(SSH.messagesText(messages), tone);
}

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
    copyFeedbackTimer = setTimeout(() => feedback.classList.remove("visible"), SAVED_FEEDBACK_MS);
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
  const cleanup = $("stopOrphans");
  cleanup.disabled = busy || cleanup.getAttribute("aria-busy") === "true";
  renderOrphans();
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
let lastListError = "";
let infoScrollFrame = 0;
const instanceGroups = setupInstanceGroups();
const instanceSort = setupInstanceSorting($("instances"), async (row, {group, anchor, placement}) => {
  const id = row.dataset.terminalId;
  try {
    if (group) {
      const groupId = group.dataset.groupId;
      await instanceGroups.assign(id, groupId);
      const item = SSH.instances.find(instance => instance.terminal_id === id);
      if (item) item.group_id = groupId || null;
      showListFeedback("实例已移至「" + group.querySelector(".group-title").textContent + "」。", "ok");
    } else {
      const {order} = await SSH.api("/api/ssh/instances/move", {
        instance_id: id, anchor_id: anchor.dataset.terminalId, placement, within_group: true
      });
      const ranks = new Map(order.map((id, index) => [id, index]));
      SSH.instances.sort((a, b) => (ranks.get(a.terminal_id) ?? -1) - (ranks.get(b.terminal_id) ?? -1));
      SSH.feedback("listFeedback", "");
    }
  } catch (error) {
    lastListSignature = "";
    SSH.feedback("listFeedback", error.message, true);
  }
  // 发起刷新会立即使旧请求失效，拖拽收尾可以直接渲染已保存的本地状态。
  void SSH.loadInstances();
}, () => syncInstances());

function followInfoExpansion(panelId) {
  // 轮询可能替换列表节点，每帧按同一实例的面板 ID 定位。
  const panel = $(panelId);
  if (!panel || panel.closest("[inert]")) return;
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
  const button = row.querySelector('[data-act="terminal"]');
  button.disabled = Boolean(state?.pending);
  button.setAttribute("aria-busy", String(button.disabled));
}

// 轮询可能重建或重排列表，每次都按实例 ID 更新当前卡片。
function refreshTerminalStatus(id) {
  const row = $("instances").querySelector(`li[data-terminal-id="${CSS.escape(id)}"]`);
  if (row) renderTerminalStatus(row);
}

function showTerminalStatus(id, status) {
  terminalStatus.set(id, status);
  refreshTerminalStatus(id);
  setTimeout(() => {
    if (terminalStatus.get(id) !== status) return;
    if (status.pending) status.message = ""; // 探测尚未结束时，按钮继续禁用。
    else terminalStatus.delete(id);
    refreshTerminalStatus(id);
  }, SAVED_FEEDBACK_MS);
}

async function openInstanceTerminal(row) {
  const id = row.dataset.terminalId;
  if (terminalStatus.get(id)?.pending) return;
  showTerminalStatus(id, {pending: true, message: "正在检查实例的 SSH 连接…"});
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
  showTerminalStatus(id, feedback);
}

function renderInstances() {
  const list = $("instances"), alias = SSH.meta ? SSH.meta.alias : "autodl-current";
  const scrollTop = list.scrollTop;
  const active = document.activeElement;
  const editorFocused = $("groupEditor").contains(active);
  const focusedRow = list.contains(active) ? active.closest("li") : null;
  const groupFocus = list.contains(active) ? active.closest(".instance-group")?.dataset.groupId : undefined;
  const buttonIndex = focusedRow ? Array.from(focusedRow.querySelectorAll("button")).indexOf(active) : -1;
  const fragment = document.createDocumentFragment();
  const groups = instanceGroups.build(fragment);
  $("empty").hidden = SSH.instances.length > 0;
  $("instanceCount").textContent = String(SSH.instances.length);
  $("instanceCount").setAttribute("aria-label", `实例数量 ${SSH.instances.length}`);
  for (const item of SSH.instances) {
    const group = groups.get(item.group_id || "") || groups.get("");
    const row = element("li", "instance");
    row.dataset.terminalId = item.terminal_id;
    const head = element("div", "instance-head");
    const address = element("span", "mono instance-address");
    address.append(copyButton("主机名", `${item.user}@${item.host}`), ":", copyButton("SSH 端口", String(item.port)));
    head.append(element("strong", "", item.name || item.host), address);
    const grip = element("button", "sort-grip");
    grip.type = "button";
    grip.hidden = (group.count < 2 && groups.size === 1) || Boolean(SSH.groupError);
    grip.title = groups.size > 1 ? "拖动排序或移入其他分组，↑ ↓ 调整组内顺序" : "拖动排序，也可按 ↑ 或 ↓ 移动";
    grip.setAttribute("aria-label", `${item.name || item.host}，${grip.title}`);
    head.append(grip);
    const tags = element("div", "tags"), tunnel = item.tunnel || {};
    let status;
    if (tunnel.running === true) status = element("span", "tag on", `本机隧道进程运行中 · PID ${tunnel.pid}`);
    else if (tunnel.running === false) status = element("span", "tag off", "本机隧道进程未运行");
    else status = element("span", "tag unknown", "本机隧道进程状态未知");
    status.title = "刷新会检查本机 SSH 进程。点击「连接」可检查远端代理是否可用。";
    tags.append(status);
    if (item.alias) tags.append(element("span", "tag alias", `${alias} 指向此实例`));
    const moveGroup = element("button", "group-move", "移动分组");
    moveGroup.type = "button";
    moveGroup.dataset.groupAction = "move";
    moveGroup.disabled = Boolean(SSH.groupError);
    tags.append(moveGroup);
    const actions = element("div", "instance-actions");
    actions.append(actionButton("连接", "connect", "primary"), actionButton("终端", "terminal"), actionButton("Codex 认证", "auth"), actionButton("连接信息", "info"),
      actionButton("停止隧道", "stop"), actionButton("删除…", "delete", "quiet-danger"));
    const info = SSH.infoRows([["主机名", `${item.user}@${item.host}`], ["SSH 端口", String(item.port)],
      ["本机 Clash", `127.0.0.1:${item.proxy_port}`], ["远端代理", `127.0.0.1:${item.remote_proxy_port ?? item.proxy_port}`],
      ["身份文件", item.identity_file || SSH.meta?.key_path || "—"],
      ...(item.work_dir ? [["远程目录", item.work_dir]] : []),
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
    group.rows.append(row);
  }
  instanceGroups.replaceList(fragment, groups);
  list.scrollTop = scrollTop;
  if (editorFocused) {
    if (document.activeElement !== active) active.focus({preventScroll: true});
  } else if (buttonIndex >= 0) {
    const row = list.querySelector(`li[data-terminal-id="${CSS.escape(focusedRow.dataset.terminalId)}"]`);
    if (row && !row.closest("[inert]")) row.querySelectorAll("button")[buttonIndex]?.focus({preventScroll: true});
    else groups.get(row?.closest(".instance-group").dataset.groupId ?? groupFocus)?.toggle.focus({preventScroll: true});
  } else if (groupFocus !== undefined) {
    const group = groups.get(groupFocus);
    (group?.header.querySelector(`[data-group-action="${active.dataset.groupAction}"]`) || $("newGroup")).focus({preventScroll: true});
  }
  SSH.setBusy(SSH.busy);
}

function renderOrphans() {
  const notice = $("orphanNotice");
  const orphans = SSH.orphans || [];
  notice.hidden = SSH.busy || !orphans.length;
  if (notice.hidden) return;
  const running = orphans.filter(item => item.running);
  const unknown = orphans.filter(item => item.status_unknown).length;
  const stale = orphans.length - running.length - unknown;
  const parts = [];
  if (running.length) {
    const pids = running.filter(item => item.pid).map(item => `PID ${item.pid}`).join("、");
    parts.push(`${running.length} 条遗留隧道仍在运行${pids ? `（${pids}）` : ""}`);
  }
  if (stale) parts.push(`${stale} 条过期隧道记录待清理`);
  if (unknown) parts.push(`${unknown} 条隧道记录状态待核实`);
  const summary = parts.join("，");
  if ($("orphanText").textContent !== summary) $("orphanText").textContent = summary;
  const button = $("stopOrphans");
  button.hidden = !running.length && !stale;
  button.value = running.length ? "stop" : "clean";
  const label = running.length ? "停止并清理" : "清理记录";
  if (button.textContent !== label) button.textContent = label;
}

function syncInstances() {
  if (instanceSort.active) return;
  // 轮询在数据没有变化时不要重建列表，避免丢失展开动画、滚动位置和焦点。
  const signature = JSON.stringify([SSH.instances, SSH.groups, SSH.groupError, SSH.orphans, SSH.busy, SSH.meta?.alias]);
  if (signature !== lastListSignature) {
    if (lastListSignature) resizeCard($("savedCard"), renderInstances);
    else renderInstances();
    lastListSignature = signature;
  }
  SSH.syncResult?.();
}

SSH.loadInstances = async (manual = false) => {
  const request = ++listRequest;
  const refresh = $("refresh");
  if (manual) {
    refresh.setAttribute("aria-busy", "true");
    $("refreshLabel").textContent = "刷新中";
  }
  try {
    const data = await SSH.api("/api/ssh/instances");
    if (request !== listRequest) return;
    lastListError = "";
    SSH.instances = data.instances || [];
    SSH.groups = data.groups || [];
    SSH.groupError = data.group_error || "";
    const warning = $("groupWarning");
    warning.hidden = !SSH.groupError;
    if (SSH.groupError) warning.textContent = "分组暂不可用，仍可连接已保存实例。" + SSH.groupError;
    $("newGroup").disabled = Boolean(SSH.groupError);
    SSH.orphans = data.orphans || [];
    SSH.setBusy(Boolean(data.busy));
    syncInstances();
  } catch (error) {
    if (request === listRequest) {
      // 连续的后台轮询失败只提示一次；手动刷新时仍反馈本次结果。
      if (manual || error.message !== lastListError) showListFeedback(error.message, "fail", true);
      lastListError = error.message;
    }
  }
  finally {
    if (request === listRequest && refresh.hasAttribute("aria-busy")) {
      refresh.removeAttribute("aria-busy");
      $("refreshLabel").textContent = "刷新";
    }
  }
};

async function loadMeta() {
  const panel = $("metaInfo");
  delete panel.dataset.error;
  try {
    const meta = SSH.meta = await SSH.api("/api/ssh/meta");
    const rows = [
      ["默认密钥路径", meta.key_path],
      ["Clash 默认", `127.0.0.1:${meta.proxy_port}`],
      ["配置目录", meta.app_root],
      ["日志目录", meta.log_dir || "logs"]
    ].map(([label, value]) => {
      const button = copyButton(label, value, "environment-row");
      button.title = `${value} · 点击复制`;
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
    showListFeedback(error.message, "fail", true);
  }
}
let loadingKeys = false, savedKeyName = "", keyToDelete = "";

function renderKeys(data) {
  savedKeyName = data.selected;
  const rows = data.keys.map(name => {
    const row = element("div", "key-option"), label = element("label");
    const radio = element("input");
    radio.type = "radio";
    radio.name = "defaultSshKey";
    radio.value = name;
    radio.checked = name === data.selected;
    label.title = name;
    label.append(radio, element("span", "", name));
    const remove = element("button", "quiet-danger", "删除");
    remove.type = "button";
    remove.dataset.remove = name;
    remove.setAttribute("aria-label", `删除本地密钥 ${name}`);
    row.append(label, remove);
    return row;
  });
  $("sshKeySelect").replaceChildren(...rows);
  $("keyPicker").disabled = !rows.length;
  $("keyPickerName").textContent = !rows.length ? "尚无本地密钥" :
    data.keys.includes(data.selected) ? data.selected : "请选择可用密钥";
}

function closeKeyPrompt() {
  keyToDelete = "";
  $("keyDeletePrompt").hidden = true;
}

async function updateKeys(action = "", name) {
  if (loadingKeys) return;
  loadingKeys = true;
  $("keyControls").disabled = true;
  closeKeyPrompt();
  SSH.feedback("keyFeedback", action ? "正在更新本地密钥…" : "正在读取本地密钥…");
  try {
    const body = action ? (name ? {name} : {}) : undefined;
    const data = await SSH.api("/api/ssh/keys" + (action ? "/" + action : ""), body);
    renderKeys(data);
    if (action === "generate") $("keyName").value = "";
    SSH.feedback("keyFeedback", action === "generate" ? `已生成 ${data.selected} 并设为默认。` :
      action === "delete" ? "已移入 Windows 回收站，可在那里还原。" :
      action === "select" ? "默认密钥已更新。" : "新实例使用默认密钥。已有实例在原密钥失效时尝试使用它。");
    if (action) await loadMeta();
  } catch (error) {
    for (const radio of $("sshKeySelect").querySelectorAll("input")) radio.checked = radio.value === savedKeyName;
    SSH.feedback("keyFeedback", `${action ? "密钥操作失败" : "读取密钥失败"}：${error.message}`, true);
  } finally {
    loadingKeys = false;
    $("keyControls").disabled = false;
    if (action === "select" && $("environmentPanel").matches(":popover-open") && document.activeElement === document.body) {
      $("keyPicker").focus({preventScroll: true});
    }
  }
}
$("sshKeySelect").addEventListener("change", event => {
  $("sshKeySelect").hidePopover();
  updateKeys("select", event.target.value);
});
$("sshKeySelect").addEventListener("click", event => {
  if (event.target.matches("input:checked") && event.target.value === savedKeyName) {
    $("sshKeySelect").hidePopover();
    $("keyPicker").focus();
  }
  const name = event.target.closest("button")?.dataset.remove;
  if (!name) return;
  $("sshKeySelect").hidePopover();
  keyToDelete = name;
  $("keyDeleteText").textContent = `将本机密钥「${name}」移入 Windows 回收站？使用此文件的其他工具也会受到影响。`;
  $("keyDeletePrompt").hidden = false;
  $("cancelKeyDelete").focus();
});
$("cancelKeyDelete").addEventListener("click", () => {
  closeKeyPrompt();
  $("keyPicker").focus({preventScroll: true});
});
$("confirmKeyDelete").addEventListener("click", () => { if (keyToDelete) updateKeys("delete", keyToDelete); });
$("keyForm").addEventListener("submit", event => {
  event.preventDefault();
  updateKeys("generate", $("keyName").value.trim());
});
$("environmentPanel").addEventListener("beforetoggle", event => {
  if (event.newState !== "open") return;
  if ($("metaInfo").dataset.error) loadMeta();
  updateKeys();
});

$("instances").addEventListener("click", async event => {
  const button = event.target.closest("button[data-act]");
  if (!button) return;
  const row = button.closest("li"), item = SSH.instances.find(record => record.terminal_id === row.dataset.terminalId);
  if (!item) return;
  const target = {host: item.host, port: item.port, name: item.name, instance_id: item.terminal_id}, act = button.dataset.act;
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
      showListMessages(response.messages);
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

function updateAuthActions() {
  const usingChatgpt = $("authStatus").dataset.mode === "chatgpt" &&
    $("savedAuthForm").elements.authMode.value === "chatgpt";
  const ready = authTarget && !$("savedAuth").inert;
  const apply = $("saveAuth"), reauth = $("reauthChatgpt");
  apply.textContent = usingChatgpt ? "已在使用" : "应用到此实例";
  apply.disabled = !ready || usingChatgpt;
  apply.classList.toggle("primary", !usingChatgpt);
  reauth.hidden = !usingChatgpt;
  reauth.disabled = !ready || !usingChatgpt;
}

$("savedAuth").addEventListener("change", updateAuthActions);

async function openAuth(item) {
  const target = {instance_id: item.terminal_id};
  authTarget = target;
  $("savedAuthForm").reset();
  savedAuth.select("chatgpt");
  $("authInstanceName").textContent = item.name || item.host;
  $("authEndpoint").textContent = `${item.user}@${item.host}:${item.port}`;
  setAuthStatus("loading", "正在读取远端认证状态…");
  SSH.feedback("authFeedback", "");
  $("savedAuth").inert = true;
  updateAuthActions();
  $("authDialog").showModal();
  try {
    const state = await SSH.api("/api/ssh/instances/auth/status", target);
    if (authTarget !== target) return;
    setAuthStatus(state.mode, state.label);
    savedAuth.select(["api_key", "missing_key", "openai_key"].includes(state.mode) ? "api_key" : "chatgpt");
    savedAuth.url.value = state.base_url || "";
    $("savedAuth").inert = false;
  } catch (error) {
    if (authTarget === target) setAuthStatus("error", error.message);
  } finally {
    if (authTarget === target) updateAuthActions();
  }
}
$("closeAuth").addEventListener("click", () => $("authDialog").close());
$("authDialog").addEventListener("close", () => { authTarget = null; savedAuth.key.value = ""; });
async function submitSavedAuth(reauthenticate) {
  const target = authTarget;
  const button = reauthenticate ? $("reauthChatgpt") : $("saveAuth");
  if (!target || button.disabled) return;
  $("savedAuth").inert = true;
  updateAuthActions();
  try {
    const result = await SSH.api("/api/ssh/jobs/auth", {...target, auth: savedAuth.takeValue(), reauthenticate});
    if (authTarget === target) $("authDialog").close();
    SSH.showJob(result.job);
  } catch (error) {
    if (authTarget === target) SSH.feedback("authFeedback", error.message, true);
  } finally {
    if (authTarget === target) {
      $("savedAuth").inert = false;
      updateAuthActions();
    }
  }
}
$("reauthChatgpt").addEventListener("click", () => submitSavedAuth(true));
$("savedAuthForm").addEventListener("submit", event => {
  event.preventDefault();
  submitSavedAuth(false);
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
  $("deleteRemoteOption").hidden = true;
  $("revokeKey").disabled = true;
  $("deleteDialog").returnValue = "";
  $("deleteDialog").showModal();
}

$("deleteForm").addEventListener("change", () => {
  const full = $("deleteForm").elements.deleteMode.value === "3";
  $("deleteRemoteOption").hidden = $("revokeKey").disabled = !full;
});

$("deleteDialog").addEventListener("close", async () => {
  const item = deleting;
  deleting = null;
  if ($("deleteDialog").returnValue !== "confirm" || !item) return;
  const mode = Number(new FormData($("deleteForm")).get("deleteMode"));
  try {
    const revoke = mode === 3 && $("revokeKey").checked;
    if (revoke) SSH.feedback("listFeedback", "正在连接服务器并撤销此实例的公钥…");
    const data = await SSH.api("/api/ssh/instances/delete", {host: item.host, port: item.port, name: item.name,
      mode, instance_id: item.terminal_id, revoke_key: revoke});
    showListMessages(data.messages);
  } catch (error) { SSH.feedback("listFeedback", error.message, true); }
  await SSH.loadInstances();
});

let logRequest = 0;
$("openLog").addEventListener("click", async () => {
  const dialog = $("logDialog"), content = $("logContent");
  const request = ++logRequest;
  content.textContent = "";
  content.hidden = true;
  SSH.feedback("logPath", "正在读取本次启动日志…");
  dialog.showModal();
  try {
    const data = await SSH.api("/api/ssh/log");
    if (request !== logRequest || !dialog.open) return;
    SSH.feedback("logPath", data.path);
    content.textContent = data.content || "本次启动的日志还没有内容。";
    content.hidden = false;
    content.scrollTop = content.scrollHeight;
  } catch (error) {
    if (request === logRequest && dialog.open) SSH.feedback("logPath", `读取日志失败：${error.message}`, true);
  }
});
$("closeLog").addEventListener("click", () => $("logDialog").close());
$("refresh").addEventListener("click", () => SSH.loadInstances(true));
$("dismissListFeedback").addEventListener("click", () => {
  showListFeedback("");
  $("refresh").focus({preventScroll: true});
});
$("stopOrphans").addEventListener("click", async () => {
  const button = $("stopOrphans");
  if (button.disabled) return;
  const path = button.value === "stop" ? "/api/ssh/orphans/stop" : "/api/ssh/orphans/clean";
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  SSH.feedback("listFeedback", "");
  try {
    const data = await SSH.api(path, {});
    showListMessages(data.messages);
  } catch (error) { SSH.feedback("listFeedback", error.message, true); }
  finally {
    await SSH.loadInstances();
    button.removeAttribute("aria-busy");
    button.disabled = SSH.busy;
  }
});

loadMeta().then(() => SSH.loadInstances());
// 隧道可能在页面外断开，空闲时定期刷新状态。
setInterval(() => { if (!document.hidden && !SSH.busy) SSH.loadInstances(); }, 10000);
