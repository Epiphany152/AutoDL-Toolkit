"use strict";

function setupInstanceGroups() {
  const list = $("instances"), editor = $("groupEditor");
  const name = $("groupName"), choice = $("groupChoice"), submit = $("groupSubmit");
  const ungrouped = {id: "", name: "未分组"};
  const storageKey = "autodl.ssh.collapsedGroups";
  let collapsed = new Set(), editing = null, saving = false;
  try { collapsed = new Set(JSON.parse(localStorage.getItem(storageKey) || "[]")); } catch (_) {}

  function rememberCollapse() {
    try { localStorage.setItem(storageKey, JSON.stringify([...collapsed])); } catch (_) {}
  }

  function build(fragment) {
    const groups = new Map();
    const counts = new Map();
    for (const item of SSH.instances) {
      const key = item.group_id || "";
      counts.set(key, (counts.get(key) || 0) + 1);
    }
    for (const {id, name} of [...SSH.groups, ungrouped]) {
      const count = counts.get(id) || 0;
      const section = element("section", "instance-group");
      section.dataset.groupId = id;
      const header = element("div", "group-header"), heading = element("h3");
      const toggle = element("button", "group-toggle"), rows = element("ul", "group-rows");
      toggle.type = "button";
      toggle.dataset.groupAction = "toggle";
      rows.id = "group-rows-" + (id || "ungrouped");
      rows.hidden = !SSH.groupError && collapsed.has(id);
      rows.setAttribute("aria-label", name);
      toggle.setAttribute("aria-controls", rows.id);
      toggle.setAttribute("aria-expanded", String(!rows.hidden));
      const badge = element("span", "count-badge", String(count));
      badge.setAttribute("aria-label", count + " 个实例");
      toggle.append(element("span", "group-title", SSH.groupError ? "全部实例" : name), badge);
      heading.append(toggle);
      const manage = element("button", "group-manage", id ? "管理" : "移入实例");
      manage.type = "button";
      manage.dataset.groupAction = id ? "manage" : "collect";
      manage.setAttribute("aria-label", id ? "管理分组：" + name : "移入实例到未分组");
      manage.disabled = !id && SSH.instances.length === count;
      header.append(heading, manage);
      section.append(header, rows);
      fragment.append(section);
      groups.set(id, {header, rows, toggle, count});
    }
    return groups;
  }

  function focusOpener(target) {
    const section = list.querySelector(`[data-group-id="${CSS.escape(target.groupId)}"]`);
    const row = target.instanceId && list.querySelector(`[data-terminal-id="${CSS.escape(target.instanceId)}"]`);
    let opener = target.instanceId && row && !row.parentElement.hidden ? row.querySelector(".group-move") : null;
    if (!opener && target.instanceId) opener = row?.closest(".instance-group").querySelector(".group-toggle");
    if (!opener && target.kind !== "create") {
      opener = section?.querySelector(".group-manage:enabled") || section?.querySelector(".group-toggle");
    }
    (opener || $("newGroup")).focus();
  }

  function closeEditor() {
    const previous = editing;
    editor.hidden = true;
    editing = null;
    focusOpener(previous);
  }

  function openEditor(kind, groupId = "", instanceId = "") {
    if (saving) return;
    const group = SSH.groups.find(group => group.id === groupId) || ungrouped;
    const item = SSH.instances.find(item => item.terminal_id === instanceId);
    editing = {kind, groupId, instanceId};
    const naming = kind === "create" || kind === "manage";
    const choosing = kind === "move" || kind === "collect";
    $("groupEditorTitle").textContent = {create: "新建分组", manage: "管理分组", delete: "删除「" + group.name + "」",
      move: "移动「" + (item?.name || item?.host || "") + "」", collect: "移入实例到未分组"}[kind];
    $("groupNameField").hidden = name.disabled = !naming;
    name.value = kind === "manage" ? group.name : "";
    name.required = naming;
    $("groupChoiceField").hidden = choice.disabled = !choosing;
    $("groupDelete").hidden = kind !== "manage";
    choice.replaceChildren();
    if (kind === "move") {
      $("groupChoiceLabel").textContent = "目标分组";
      for (const dest of [...SSH.groups, ungrouped]) choice.add(new Option(dest.name, dest.id));
      choice.value = groupId;
    } else if (kind === "collect") {
      $("groupChoiceLabel").textContent = "选择实例";
      for (const other of SSH.instances.filter(item => item.group_id)) {
        choice.add(new Option(`${other.name} · ${other.user}@${other.host}:${other.port}`, other.terminal_id));
      }
    }
    const hint = $("groupHint");
    hint.textContent = kind === "delete" ? "组内实例将全部移至「未分组」。"
      : kind === "move" && !SSH.groups.length ? "可先点击「新建分组」添加目标分组。" : "";
    hint.hidden = !hint.textContent;
    $("groupError").hidden = true;
    submit.textContent = {create: "创建", manage: "保存", delete: "确认删除分组", move: "移动", collect: "移入"}[kind];
    submit.className = kind === "delete" ? "danger" : "primary";
    submit.disabled = kind === "move" || (kind === "collect" && !choice.options.length);
    editor.hidden = false;
    if (naming) { name.focus(); name.select(); }
    else if (choosing) choice.focus();
    else $("groupCancel").focus();
  }

  $("newGroup").addEventListener("click", () => openEditor("create"));
  $("groupCancel").addEventListener("click", () => { if (!saving) closeEditor(); });
  $("groupDelete").addEventListener("click", () => openEditor("delete", editing.groupId));
  editor.addEventListener("keydown", event => {
    if (event.key === "Escape" && !saving) { event.preventDefault(); closeEditor(); }
  });
  choice.addEventListener("change", () => { submit.disabled = editing.kind === "move" && choice.value === editing.groupId; });
  list.addEventListener("click", event => {
    const button = event.target.closest("button[data-group-action]");
    if (!button) return;
    const groupId = button.closest(".instance-group").dataset.groupId;
    const action = button.dataset.groupAction;
    if (action === "toggle") {
      const rows = $(button.getAttribute("aria-controls"));
      rows.hidden = !rows.hidden;
      button.setAttribute("aria-expanded", String(!rows.hidden));
      if (rows.hidden) collapsed.add(groupId); else collapsed.delete(groupId);
      rememberCollapse();
    } else {
      openEditor(action, groupId, button.closest("li")?.dataset.terminalId);
    }
  });
  editor.addEventListener("submit", async event => {
    event.preventDefault();
    if (saving || !editing || submit.disabled) return;
    const {kind, groupId, instanceId} = editing;
    let path = "/api/ssh/groups", body = {name: name.value.trim()};
    if (kind === "manage") path += "/" + groupId + "/rename";
    if (kind === "delete") { path += "/" + groupId + "/delete"; body = {}; }
    if (kind === "move" || kind === "collect") {
      path = "/api/ssh/instances/group";
      body = {instance_id: instanceId || choice.value, group_id: kind === "collect" ? null : choice.value || null};
    }
    saving = true;
    $("groupFields").disabled = true;
    editor.setAttribute("aria-busy", "true");
    $("groupError").hidden = true;
    try {
      await SSH.api(path, body);
      if (kind === "delete" && collapsed.delete(groupId)) rememberCollapse();
      closeEditor();
      showListFeedback({create: "分组已创建。", manage: "分组名称已保存。", delete: "分组已删除，组内实例已移至未分组。",
        move: "实例分组已更新。", collect: "实例已移入未分组。"}[kind], "ok");
      await SSH.loadInstances();
    } catch (error) {
      $("groupError").textContent = error.message;
      $("groupError").hidden = false;
    } finally {
      saving = false;
      $("groupFields").disabled = false;
      editor.removeAttribute("aria-busy");
      if (!editor.hidden) (name.disabled ? submit : name).focus();
    }
  });
  return {build};
}
