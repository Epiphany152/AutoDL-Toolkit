"use strict";
const el = id => document.getElementById(id);
const labels = {idle:"等待开始", checking:"正在检查", waiting:"等待重试", paused:"已暂停",
  submitting:"正在创建", review:"待核对", stopped:"已停止", success:"已抢到",
  scheduled:"等待预约", standby:"定时待机", expired:"已过期"};
const scheduleLabels = {immediate:"立即抢卡", daily:"每日定时", once:"单次预约"};
const terminal = ["idle","success","stopped","expired"];
let receivedAt = 0;
let taskRequest, serviceOnline = false;
let lastFeedback, reviewTarget;
let state, account, lastTask, optionsRevision = 0, pending = false, imageTimer = null;
let sources = [], sourcesAccount;
const sourceStatuses = {shutdown:"已关机", shutdown_by_starting_error:"开机异常",
  shutdown_by_running_error:"意外宕机", re_init_failed:"重置失败", create_failed:"创建失败",
  running:"运行中", starting:"开机中", shutting_down:"关机中", shutdown_cloning:"克隆锁定中"};

async function api(path, body) {
  const opts = body === undefined ? {} : {method:"POST", headers:{"Content-Type":"application/json",
    "X-Grab-Panel":"1"}, body:JSON.stringify(body)};
  if (path === "task") opts.signal = AbortSignal.timeout(8000);
  const res = await fetch("/api/" + path, {...opts, cache:"no-store"});
  const data = await res.json();
  if (!res.ok) throw Error(typeof data.detail === "string" ? data.detail : t("输入有误，请检查数量、间隔、价格和调度时间。"));
  return data;
}
function feedback(text, tone="success") {
  lastFeedback = {text, tone};
  el("feedback").textContent = t(text);
  el("feedback").dataset.tone = tone;
}
function setText(id, text) {
  const node = el(id);
  if (node.textContent !== text) node.textContent = text;
}
function action(id, callback, busyId=id) {
  el(id).addEventListener("click", async event => {
    event.preventDefault();
    if (pending) return;
    pending = true;
    const button = el(busyId);
    button.disabled = true;
    button.classList.add("is-loading");
    button.setAttribute("aria-busy", "true");
    try {
      const operation = callback();
      if (state) render(state);
      await operation;
    }
    catch (error) { feedback(t(error.message), "error"); }
    finally {
      pending = false;
      button.disabled = false;
      button.classList.remove("is-loading");
      button.removeAttribute("aria-busy");
      if (state) render(state);
      void poll();
    }
  });
}
function select(id, items, hint, value="") {
  el(id).replaceChildren(new Option(hint,""), ...items.map(i => {
    const option = new Option(t(i.label), i.id);
    option.disabled = Boolean(i.disabled);
    return option;
  }));
  el(id).value = value;
}
function updateMode() {
  const clone = el("mode").value === "clone";
  const locked = pending || Boolean(state && !terminal.includes(state.phase));
  el("cloneFields").hidden = !clone;
  el("regionField").hidden = clone;
  el("imageField").hidden = clone;
  el("image").required = !clone;
  el("source").required = clone;
  el("image").disabled = locked || clone;
  el("region").disabled = locked || clone;
  el("source").disabled = locked || !clone;
  sourceDetails();
}
function updateSchedule(locked=pending || Boolean(state && !terminal.includes(state.phase))) {
  const mode = el("scheduleMode").value;
  el("dailyFields").hidden = mode !== "daily";
  el("onceFields").hidden = mode !== "once";
  el("scheduleNote").hidden = mode === "immediate";
  el("scheduleMode").disabled = locked;
  for (const [group, ids] of [["daily", ["dailyStart","dailyEnd"]],
    ["once", ["onceDate","onceTime","endDate","endTime"]]]) {
    for (const id of ids) {
      el(id).disabled = locked || mode !== group;
      el(id).required = mode === group;
    }
  }
}
el("scheduleMode").onchange = () => updateSchedule();
function scheduleConfig() {
  const mode = el("scheduleMode").value;
  if (mode === "daily") {
    if (el("dailyStart").value === el("dailyEnd").value) throw Error(t("每日开始和结束时间不能相同。"));
    return {mode, start:el("dailyStart").value, end:el("dailyEnd").value};
  }
  if (mode === "once") {
    const start = el("onceDate").value + "T" + el("onceTime").value;
    const end = el("endDate").value + "T" + el("endTime").value;
    if (end <= start) throw Error(t("自动停止时间必须晚于预约开始时间。"));
    return {mode, start, end};
  }
  return {mode};
}
function sourceDetails() {
  const source = sources.find(s => s.uuid === el("source").value);
  el("sourceInfo").textContent = source ? t("{region} · {status} · 数据盘 {size} GB，已扩容 {expand} GB", {
    region:source.region_name || source.region, status:sourceStatuses[source.status] || source.status,
    size:source.data_disk_bytes == null ? t("未知") : source.data_disk_bytes / 1024 ** 3,
    expand:source.expand_data_disk_bytes / 1024 ** 3
  }) : "";
}
function showSources(value=el("source").value) {
  const items = sources.map(source => ({id:source.uuid, disabled:Boolean(source.reason),
    label:t("{name} / {uuid} · {region} · {status} {reason}", {
      name:source.name, uuid:source.uuid, region:source.region_name || source.region,
      status:sourceStatuses[source.status] || source.status, reason:source.reason
    })}));
  // An active task may refer to an instance that has since disappeared or become locked.
  if (value && !sources.some(source => source.uuid === value)) items.push({id:value,label:value});
  select("source", items, t("请选择源实例"), value);
  sourceDetails();
}
async function loadSources(expectedAccount=account) {
  const revision = ++optionsRevision;
  const result = await api("instances");
  if (revision !== optionsRevision || el("mode").value !== "clone") return;
  if (result.account !== expectedAccount) throw Error(t("账号发生变化，请重新读取选项。"));
  const previous = sourcesAccount === result.account ? el("source").value : "";
  sources = result.sources;
  sourcesAccount = result.account;
  showSources(previous);
}
function selectedModels() {
  return [...el("models").querySelectorAll("input:checked")].map(input => input.value);
}
function regionOption(region) {
  const option = new Option(region.region_name, region.region_sign[0]);
  option.region = region;
  return option;
}
function selectRegion(region) {
  const field = el("region");
  if (region && !Array.from(field.options).some(option => option.value === region.region_sign[0])) {
    field.add(regionOption(region));
  }
  field.value = region?.region_sign[0] || "";
}
async function loadRegions() {
  const owner = account;
  let regions;
  try {
    regions = await api("regions?" + new URLSearchParams({account:owner}));
  } catch (error) {
    if (owner === account && el("mode").value === "create") throw Error(t("地区列表读取失败，请重新读取选项。"));
    return;
  }
  if (owner !== account || el("mode").value !== "create" || (state && !terminal.includes(state.phase))) return;
  const field = el("region");
  const previous = field.selectedOptions[0]?.region;
  field.length = 1;
  for (const region of regions) field.add(regionOption(region));
  selectRegion(previous);
}
function showModels(names, selected=[]) {
  if (!names.length) {
    const hint = document.createElement("span");
    hint.dataset.i18n = "当前账号暂无可选显卡型号。";
    hint.textContent = t(hint.dataset.i18n);
    el("models").replaceChildren(hint);
    return;
  }
  el("models").replaceChildren(...names.map(name => {
    const label = document.createElement("label");
    const check = document.createElement("input");
    check.type = "checkbox";
    check.value = name;
    check.checked = selected.includes(name);
    label.append(check, document.createTextNode(name));
    return label;
  }));
}
async function images() {
  if (el("mode").value === "clone") return;
  const revision = ++optionsRevision;
  const gpus = selectedModels();
  const previous = el("image").value;
  select("image", [], t("正在读取镜像"));
  if (!gpus.length) return select("image", [], t("请先选择显卡"));
  const query = new URLSearchParams(gpus.map(name => ["gpu",name]));
  const result = await api("options?" + query);
  if (revision !== optionsRevision) return;
  if (result.account !== account) throw Error(t("账号发生变化，请重新读取选项。"));
  select("image", result.images, t("请选择镜像"), result.images.some(i => i.id === previous) ? previous : "");
}
function cancelImageRefresh() {
  if (imageTimer !== null) clearTimeout(imageTimer);
  imageTimer = null;
  ++optionsRevision;
}
function scheduleImages() {
  if (imageTimer !== null) clearTimeout(imageTimer);
  ++optionsRevision;
  select("image", [], t("正在读取镜像"));
  imageTimer = setTimeout(() => {
    imageTimer = null;
    images().catch(e => feedback(t(e.message), "error"));
  }, 250);
}
el("gpu").onchange = scheduleImages;
el("source").onchange = sourceDetails;
el("mode").onchange = async () => {
  cancelImageRefresh();
  updateMode();
  try {
    if (el("mode").value === "clone" && account) await loadSources();
    if (el("mode").value === "create") await Promise.all([images(), account && loadRegions()]);
  } catch (error) { feedback(t(error.message), "error"); }
};
action("login", async () => { cancelImageRefresh(); await api("login", {}); feedback(t("在专用窗口登录后，点击「读取选项」。"), "info"); });
action("load", async () => {
  cancelImageRefresh();
  const result = await api("options");
  if (account !== result.account) {
    el("region").length = 1;
    sources = [];
    sourcesAccount = undefined;
    showSources("");
  }
  account = result.account;
  ++optionsRevision;
  showModels(result.gpus);
  select("image", [], t("请先选择显卡"));
  if (el("mode").value === "clone") await loadSources();
  else await loadRegions();
  if (result.gpus.length) feedback(t("已读取当前账号的显卡型号。"));
  else feedback(t("未找到型号，可稍后重新读取选项。"), "info");
});
function config() {
  const gpu = selectedModels();
  if (!gpu.length) throw Error(t("请至少选择一种候选显卡。"));
  if (!el("form").reportValidity()) throw Error(t("请填写完整配置。"));
  const mode = el("mode").value;
  return {account,gpu,mode,schedule:scheduleConfig(),image:mode === "create" ? el("image").value : null,
    region:mode === "create" ? el("region").selectedOptions[0]?.region ?? null : null,
    source_instance_uuid:mode === "clone" ? el("source").value : null,
    copy_data_disk:el("copyDisk").checked,count:el("count").valueAsNumber,
    interval:el("interval").valueAsNumber,limit:el("limit").value === "" ? null : el("limit").valueAsNumber,
    disk:el("disk").value === "" ? null : el("disk").valueAsNumber};
}
action("preview", async () => {
  const {match} = await api("preview", config());
  if (!match) return feedback(t("当前没有符合条件的主机。"), "info");
  if (el("mode").value === "create" && el("region").value) {
    return feedback(t("匹配到 {gpu}，主机 {machine}，地区 {region}，整机报价 ¥{price}/小时。", match));
  }
  feedback(el("mode").value === "clone"
    ? t("匹配到 {gpu}，主机 {machine}，地区 {region}，扩容 {expand_gb} GB，整机报价 ¥{price}/小时（含磁盘日费 ¥{disk_daily_price}/日的折算）。", match)
    : t("匹配到 {gpu}，主机 {machine}，整机报价 ¥{price}/小时。", match));
});
async function changeTask(path, payload) {
  // Apply the acknowledged task before unlocking its buttons. A periodic read
  // already in flight may still describe the task before this action.
  const result = await api(path, payload);
  taskRequest = null;
  render({...result, browser_mode:state?.browser_mode, review_busy:result.phase === "review"});
  return result;
}
action("start", async () => { await changeTask("start", config()); feedback(t("任务已启动。")); });
el("form").onsubmit = event => {event.preventDefault(); if (!el("start").disabled) el("start").click();};
action("save", async () => {
  if (!el("interval").reportValidity()) return;
  await changeTask("interval", {interval:el("interval").valueAsNumber});
  feedback(t("重试间隔已保存。"));
});
action("stop", async () => {
  const result = await changeTask("stop", {});
  feedback(t(["submitting","review"].includes(result.phase) ? "已取消后续调度，已提交订单仍须核对。" : "任务已停止。"));
});
action("resume", async () => { await changeTask("resume", {}); });
const reviewDialog = el("reviewDialog");
el("resolve").addEventListener("click", () => {
  if (pending || !serviceOnline || state?.phase !== "review" || !state.name || state.review_busy || reviewDialog.open) return;
  reviewTarget = state.name;
  setText("reviewOrder", reviewTarget);
  reviewDialog.showModal();
});
action("confirmReview", async () => {
  const name = reviewTarget;
  if (!reviewDialog.open) return;
  reviewDialog.close();
  if (!serviceOnline || state?.phase !== "review" || state.review_busy || state.name !== name) return;
  await changeTask("resolve", {name});
  feedback(t("本地任务已结束。"));
}, "resolve");
function render(data) {
  if (reviewDialog.open && (data.phase !== "review" || data.name !== reviewTarget || data.review_busy)) reviewDialog.close();
  const live = !terminal.includes(data.phase);
  if (live && lastTask !== data.name) {
    const cfg = data.settings;
    const selected = Array.isArray(cfg.gpu) ? cfg.gpu : [cfg.gpu];
    const available = [...el("models").querySelectorAll("input")].map(input => input.value);
    showModels([...new Set([...available, ...selected])], selected);
    el("mode").value = cfg.mode || "create";
    if (account !== cfg.account) el("region").length = 1;
    selectRegion(cfg.region);
    const schedule = cfg.schedule || {mode:"immediate"};
    el("scheduleMode").value = schedule.mode;
    if (schedule.mode === "daily") {
      el("dailyStart").value = schedule.start;
      el("dailyEnd").value = schedule.end;
    } else if (schedule.mode === "once") {
      [el("onceDate").value, el("onceTime").value] = schedule.start.split("T");
      [el("endDate").value, el("endTime").value] = schedule.end.split("T");
    }
    el("copyDisk").checked = cfg.copy_data_disk ?? true;
    ++optionsRevision;
    if (el("mode").value === "clone") {
      sourcesAccount = cfg.account;
      showSources(cfg.source_instance_uuid);
      loadSources(cfg.account).catch(error => feedback(t(error.message), "error"));
    } else if (el("image").value !== cfg.image) {
      select("image", [{id:cfg.image,label:cfg.image}], "", cfg.image);
    }
    updateMode();
    account = cfg.account;
    el("interval").value = cfg.interval;
    el("count").value = cfg.count;
    el("limit").value = cfg.limit ?? "";
    el("disk").value = cfg.disk ?? "";
  }
  lastTask = data.name;
  for (const id of ["mode","source","copyDisk","gpu","image","count","limit","disk","load","preview","start"]) el(id).disabled = live || pending;
  updateSchedule(live || pending);
  for (const id of ["save","stop","resume","resolve","login"]) el(id).disabled = pending;
  if (data.review_busy) el("resolve").disabled = el("resume").disabled = true;
  renderConnection(data.browser_mode);
  el("image").disabled = live || pending || el("mode").value === "clone";
  el("region").disabled = el("image").disabled;
  el("source").disabled = live || pending || el("mode").value !== "clone";
  el("statusCard").dataset.phase = data.phase;
  setText("phase", t(labels[data.phase]));
  setText("attempts", t("{count} 次", {count:data.attempts}));
  setText("message", t(data.message));
  el("submitErrorDetails").hidden = data.phase !== "review" || !data.submit_error;
  setText("submitError", t(data.submit_error || ""));
  const showName = ["submitting","review","success"].includes(data.phase);
  el("orderDetails").hidden = !showName && !data.instance;
  el("orderLabel").hidden = !showName;
  setText("order", showName ? data.name : "");
  el("idLabel").hidden = !data.instance;
  setText("instance", data.instance || "");
  el("save").hidden = !["checking","waiting","paused","scheduled","standby"].includes(data.phase);
  el("stop").hidden = el("save").hidden && !(data.settings?.schedule?.mode !== "immediate" &&
    data.settings?.schedule && ["submitting","review"].includes(data.phase));
  el("resume").hidden = !["paused","review"].includes(data.phase);
  setText("resume", data.phase === "review" ? t("再次核对") : t("继续任务"));
  el("resolve").hidden = data.phase !== "review";
  setText("due", data.due ? t("{time} 检查", {time:new Date(data.due*1000).toLocaleTimeString(i18n.language)}) : t("尚未安排"));
  const schedule = data.schedule_status;
  const mode = schedule?.mode || data.settings?.schedule?.mode || "immediate";
  el("scheduleDetails").hidden = mode === "immediate";
  setText("scheduleLabel", t(scheduleLabels[mode]));
  setText("plannedStart", schedule?.start?.replace("T", " ") || "—");
  setText("plannedEnd", schedule?.end?.replace("T", " ") || "—");
  setText("remainingLabel", t(schedule?.countdown === "start" ? "距离开始" : schedule?.countdown === "end" ? "距离结束" : "调度倒计时"));
  state = data;
  tick();
}
function renderConnection(mode) {
  el("connection").parentElement.dataset.mode = serviceOnline ? mode : "offline";
  if (!serviceOnline || mode === "readonly" || mode === "offline") el("start").disabled = true;
  const messages = {readonly:"浏览器扩展已连接 · 只读", offline:"浏览器扩展已断开"};
  const message = serviceOnline ? messages[mode] || "本地控制台" : "本地服务已断开";
  el("connection").title = serviceOnline ? "" : t("无法连接本地服务，请检查启动窗口。");
  setText("connection", t(message));
}
function tick() {
  const elapsed = (performance.now() - receivedAt) / 1000;
  const now = state?.schedule_status?.now != null ? state.schedule_status.now + elapsed : Date.now()/1000;
  setText("timer", state?.due ? Math.max(0, Math.ceil(state.due - now)) + " s" : "—");
  const remaining = state?.schedule_status?.remaining;
  setText("scheduleRemaining", remaining == null ? "—" : Math.max(0, Math.ceil(remaining - elapsed)) + " s");
}
async function poll() {
  // An action requests a fresh snapshot even when an older periodic read is in flight.
  const request = api("task");
  taskRequest = request;
  let data;
  try {
    data = await request;
  } catch (error) {
    if (taskRequest !== request) return;
    taskRequest = null;
    serviceOnline = false;
    if (reviewDialog.open) reviewDialog.close();
    renderConnection();
    return;
  }
  if (taskRequest !== request) return;
  taskRequest = null;
  serviceOnline = true;
  receivedAt = performance.now();
  render(data);
}
async function refresh() {
  if (!taskRequest) await poll();
  setTimeout(refresh, 1000);
}
setInterval(tick, 250);
i18n.ready.then(refresh);

window.addEventListener("languagechange", () => {
  if (state) render(state);
  else if (!serviceOnline && el("connection").parentElement.dataset.mode === "offline") renderConnection();
  if (lastFeedback) feedback(lastFeedback.text, lastFeedback.tone);
  for (const option of el("image").options) option.textContent = t(option.textContent);
  showSources();
});
