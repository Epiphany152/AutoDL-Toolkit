"use strict";
// 任务进度：轮询 /api/ssh/job，渲染执行日志、确认或密码提示，以及完成后的连接信息。
(() => {
  const $ = SSH.$;
  const STATES = {idle: "空闲", running: "运行中", waiting: "等待操作", done: "成功", failed: "失败",
    cancelled: "已取消", interrupted: "关闭中断，结果待核对"};
  const PREFIX = {step: "[执行]", ok: "[成功]", warn: "[提示]", fail: "[失败]", ask: "[确认]"};
  const isActive = state => state === "running" || state === "waiting";
  let job = null, lastSeq = 0, promptId = null, timer = null;
  let expectingDeviceCode = false;
  const deviceCodes = new Set();
  SSH.activeJob = () => job && isActive(job.state) ? job : null;
  let follow = true;  // 用户是否停留在日志底部；往上翻后暂停自动跟随

  function atBottom(log) {
    return log.scrollHeight - log.scrollTop - log.clientHeight <= 16;
  }

  function formatBytes(value) {
    if (!Number.isFinite(value) || value <= 0) return "0 MB";
    const mb = value / (1024 * 1024);
    return mb >= 100 ? `${mb.toFixed(0)} MB` : `${mb.toFixed(1)} MB`;
  }

  function formatDuration(seconds) {
    if (!Number.isFinite(seconds) || seconds <= 0) return "";
    const total = Math.round(seconds);
    const minutes = Math.floor(total / 60), rest = total % 60;
    return minutes > 0 ? `${minutes} 分 ${String(rest).padStart(2, "0")} 秒` : `${rest} 秒`;
  }

  function renderProgress(progress, state) {
    const box = $("codexProgress");
    if (!progress || !isActive(state)) {
      box.hidden = true;
      return;
    }
    box.hidden = false;
    const done = Math.max(0, Number(progress.done) || 0);
    const total = Math.max(0, Number(progress.total) || 0);
    const speed = Math.max(0, Number(progress.speed) || 0);
    const pct = total > 0 ? Math.min(100, done / total * 100) : null;
    const finished = total > 0 && done >= total;
    $("codexProgressLabel").textContent = finished
      ? "下载完成，正在校验/解压/安装…"
      : "正在下载 Codex CLI";
    $("codexProgressPct").textContent = pct === null ? "—" : `${pct.toFixed(0)}%`;
    const bar = $("codexProgressBar");
    bar.classList.toggle("indeterminate", pct === null);
    bar.style.width = pct === null ? "" : `${pct.toFixed(1)}%`;
    $("codexProgressBytes").textContent = pct === null
      ? `已下载 ${formatBytes(done)}`
      : `${formatBytes(done)} / ${formatBytes(total)}`;
    let extra = "";
    if (!finished && speed > 0) {
      extra = `${formatBytes(speed)}/s`;
      if (total > 0) {
        const eta = formatDuration((total - done) / speed);
        if (eta) extra += ` · 剩余 ${eta}`;
      }
    }
    $("codexProgressSpeed").textContent = extra;
    const track = bar.parentElement;
    if (pct === null) track.removeAttribute("aria-valuenow");
    else track.setAttribute("aria-valuenow", String(Math.round(pct)));
  }

  function renderLoginLine(text, node) {
    const waiting = expectingDeviceCode;
    expectingDeviceCode = false;
    // 先分出完整授权链接。链接中的参数即使形似验证码，也要保持可点击。
    text.split(/(https:\/\/[^\s"'<>]*[^\s"'<>.,;:!?)\]）。，])/g).forEach((part, index) => {
      if (index % 2 === 0) {
        if (part) appendLoginText(part, node, waiting);
        return;
      }
      const link = document.createElement("a");
      link.href = part;
      link.target = "_blank";
      link.rel = "noreferrer";
      link.textContent = part;
      node.append(link);
    });
  }

  function appendLoginText(text, body, waiting) {
    const prompt = /(?:\b(?:one[- ]time|device|verification|login|user) code\b|\benter (?:this |the |your )?code\b|\bcode(?=\s*:)|验证码)/i.exec(text);
    const afterPrompt = prompt ? prompt.index + prompt[0].length : 0;
    const tail = text.slice(afterPrompt);
    // 有明确分隔符时支持混合大小写。普通提示词（如 "into your browser"）不充当验证码。
    const inline = prompt && (/^\s*(?:is\b\s*[:：]?|[是为:：=])\s*["'“「\x60]?([a-z0-9-]{4,32})(?![a-z0-9-])/i.exec(tail)
      || /^\s+([A-Z0-9-]{4,32})(?![A-Za-z0-9-])/.exec(tail));
    const grouped = /\b[A-Z0-9]{3,8}(?:-[A-Z0-9]{3,8})+\b/.exec(text);
    const standalone = waiting && /^[A-Za-z0-9-]{4,32}$/.test(text.trim());
    const value = inline?.[1] || grouped?.[0] || (standalone ? text.trim() : "");
    if (!value) {
      if (prompt) expectingDeviceCode = true;
      body.append(text);
      return;
    }
    const index = text.indexOf(value, inline ? afterPrompt : 0);
    expectingDeviceCode = false;
    body.append(text.slice(0, index));
    deviceCodes.add(value);
    const action = $("deviceCodeAction").content.cloneNode(true);
    const button = action.querySelector("button"), code = button.querySelector("code");
    const status = action.querySelector('[role="status"]');
    code.textContent = value;
    body.append(button, status);
    body.append(text.slice(index + value.length));
    let reset;
    button.addEventListener("click", async () => {
      clearTimeout(reset);
      try {
        await navigator.clipboard.writeText(value);
        status.textContent = "已复制";
        reset = setTimeout(() => { status.textContent = ""; }, 2000);
      } catch {
        if (!button.isConnected) return;
        window.getSelection().selectAllChildren(code);
        status.textContent = "已选中，按 Ctrl+C 复制";
      }
    });
  }

  function appendEvents(events) {
    const log = $("log");
    if (events.length) delete log.dataset.cleared;
    const fragment = document.createDocumentFragment();
    for (const event of events) {
      if (event.seq <= lastSeq) continue;  // 两次轮询重叠时避免重复显示
      lastSeq = event.seq;
      const row = document.createElement("li"), time = document.createElement("time"), body = document.createElement("span");
      row.className = "lv-" + event.level;
      const tagged = event.level === "remote" && /^\[(OK|WARN|ERROR|INFO)\]/.exec(event.text);
      if (tagged) row.classList.add("remote-" + tagged[1].toLowerCase());
      time.textContent = event.time;
      if (PREFIX[event.level]) body.append(Object.assign(document.createElement("b"), {textContent: PREFIX[event.level] + " "}));
      if (event.level === "secret") {
        renderLoginLine(event.text, body);
      } else {
        expectingDeviceCode = false;
        body.append(event.text);
      }
      row.append(time, body);
      fragment.append(row);
    }
    if (fragment.childNodes.length) log.append(fragment);
    if ($("autoScroll").checked && follow) log.scrollTop = log.scrollHeight;
  }

  function setLogCollapsed(collapsed) {
    $("sshLayout").dataset.logCollapsed = String(collapsed);
    $("jobCard").dataset.collapsed = String(collapsed);
    $("log").hidden = collapsed;
    $("toggleLog").setAttribute("aria-expanded", String(!collapsed));
    $("toggleLog").textContent = collapsed ? "展开" : "折叠";
    if (!collapsed && $("autoScroll").checked && follow) {
      requestAnimationFrame(() => { $("log").scrollTop = $("log").scrollHeight; });
    }
  }

  function logText() {
    const log = $("log");
    let text = Array.from(log.children, row => {
      const time = row.querySelector("time")?.textContent || "";
      // 设备登录的整段输出都由后端标记为 secret，包括未识别格式和带参数的授权链接。
      const message = row.classList.contains("lv-secret") ? "「已隐藏」" : row.lastElementChild.textContent;
      return [time && `[${time}]`, message].filter(Boolean).join(" ");
    }).join("\n");
    // 即使用户清空过显示区，后续提示也可能再次引用本任务的验证码。
    for (const code of deviceCodes) text = text.replaceAll(code, "「已隐藏」");
    return text;
  }

  function setPromptDisabled(disabled) {
    for (const id of ["yes", "no", "password", "sendPassword", "cancelPassword"]) $(id).disabled = disabled;
  }

  function renderPrompt(prompt) {
    if (!prompt) {
      $("prompt").hidden = true;
      $("password").value = "";
      promptId = null;
      return;
    }
    if (prompt.id === promptId) return;  // 同一个提示不重绘，避免清掉正在输入的密码
    promptId = prompt.id;
    const password = prompt.type === "password";
    $("promptText").textContent = prompt.text;
    $("confirmButtons").hidden = password;
    $("passwordForm").hidden = !password;
    $("password").value = "";
    $("prompt").hidden = false;
    setPromptDisabled(false);
    (password ? $("password") : $("yes")).focus();
  }

  let resultSignature = "";
  SSH.syncResult = () => {
    const result = job?.state === "done" && job.result;
    const item = SSH.instances.find(i => i.alias && i.tunnel?.running === true) ||
      (result?.proxy_source === "external" && SSH.instances.find(i => i.alias && i.tunnel?.running === false &&
        i.name === result.name && `${i.user}@${i.host}` === result.target && i.port === result.port));
    if (!item || !SSH.meta) {
      $("result").hidden = true;
      resultSignature = "";
      return;
    }
    const rows = [["显示名称", item.name], ["主机名", `${item.user}@${item.host}`], ["SSH 端口", String(item.port)],
      ["身份文件", item.identity_file || SSH.meta.key_path], ["SSH 配置别名", SSH.meta.alias]];
    if (item.work_dir) rows.push(["远程目录", item.work_dir]);
    if (!item.tunnel.running) rows.push(["代理来源", "连接时复用的远端代理（非本地受管隧道）"]);
    const signature = JSON.stringify(rows);
    if (signature !== resultSignature) {
      $("resultInfo").replaceChildren(SSH.infoRows(rows));
      resultSignature = signature;
    }
    $("result").hidden = false;
  };

  function renderJob(data) {
    if (!data) {
      job = null;
      SSH.syncResult();
      $("jobCard").dataset.state = "idle";
      $("jobState").textContent = STATES.idle;
      renderProgress(null, "idle");
      SSH.setBusy(false);
      return;
    }
    if (!job || job.id !== data.id) {
      $("log").replaceChildren();
      delete $("log").dataset.cleared;
      lastSeq = 0;
      expectingDeviceCode = false;
      deviceCodes.clear();
      promptId = null;
      follow = true;
      SSH.feedback("jobFeedback", "");
      if ($("jobCard").dataset.collapsed === "true") setLogCollapsed(false);
    }
    const finished = job && job.id === data.id && isActive(job.state) && !isActive(data.state);
    job = data;
    $("jobTitleText").textContent = data.title;
    appendEvents(data.events);
    $("jobCard").dataset.state = data.state;
    $("jobState").textContent = STATES[data.state] || data.state;
    renderPrompt(data.state === "waiting" ? data.prompt : null);
    SSH.syncResult();
    renderProgress(data.progress, data.state);
    $("cancelJob").hidden = !isActive(data.state);
    SSH.setBusy(isActive(data.state));
    // 提示、结果或取消按钮出现后日志高度会变化，等布局稳定后再贴底一次。
    if ($("autoScroll").checked && follow) {
      requestAnimationFrame(() => { $("log").scrollTop = $("log").scrollHeight; });
    }
    if (finished) SSH.loadInstances();
  }

  let pollToken = 0;
  async function poll() {
    clearTimeout(timer);
    const token = ++pollToken;  // 只采用最新一次轮询的结果，避免旧响应把已回答的提示重新显示出来
    try {
      const query = new URLSearchParams({job_id: job ? job.id : "", since: String(lastSeq)});
      const data = await SSH.api("/api/ssh/job?" + query);
      if (token !== pollToken) return;
      renderJob(data.job);
    } catch (_) {
      if (token !== pollToken) return;  // 顶栏已显示本地服务未连接
    }
    timer = setTimeout(poll, job && isActive(job.state) ? 700 : 4000);
  }

  async function answer(value) {
    if (!job || !promptId) return;
    setPromptDisabled(true);
    SSH.feedback("jobFeedback", "");
    try {
      await SSH.api("/api/ssh/job/answer", {job_id: job.id, prompt_id: promptId, value});
    } catch (error) {
      SSH.feedback("jobFeedback", error.message, true);
      setPromptDisabled(false);
    } finally {
      $("password").value = "";
    }
    poll();
  }

  $("yes").addEventListener("click", () => answer(true));
  $("no").addEventListener("click", () => answer(false));
  $("cancelPassword").addEventListener("click", () => answer(null));
  $("passwordForm").addEventListener("submit", event => {
    event.preventDefault();
    const value = $("password").value;
    if (value) answer(value); else $("password").focus();
  });
  $("cancelJob").addEventListener("click", async () => {
    if (!job || !confirm("确定取消当前任务？已经启动的隧道或已写入的配置不会回滚。")) return;
    try { await SSH.api("/api/ssh/job/cancel", {job_id: job.id}); }
    catch (error) { SSH.feedback("jobFeedback", error.message, true); }
    poll();
  });

  $("clearLog").addEventListener("click", () => {
    $("log").replaceChildren();
    $("log").dataset.cleared = "true";
    follow = true;
    $("logToolsFeedback").textContent = "已清空当前显示的日志";
  });
  $("copyLog").addEventListener("click", async () => {
    const content = logText();
    if (!content) {
      $("logToolsFeedback").textContent = "当前没有可复制的日志";
      return;
    }
    try {
      if (!navigator.clipboard?.writeText) throw new Error("当前浏览器不支持剪贴板访问");
      await navigator.clipboard.writeText(content);
      $("logToolsFeedback").textContent = "日志已复制";
    } catch (error) {
      $("logToolsFeedback").textContent = error.message || "复制失败，请检查浏览器剪贴板权限";
    }
  });
  $("autoScroll").addEventListener("change", event => {
    if (event.target.checked) {
      follow = true;
      $("log").scrollTop = $("log").scrollHeight;
    }
  });
  $("log").addEventListener("scroll", () => { follow = atBottom($("log")); });
  $("toggleLog").addEventListener("click", () => {
    setLogCollapsed($("jobCard").dataset.collapsed !== "true");
  });

  SSH.showJob = data => { renderJob(data); poll(); };
  poll();
})();
