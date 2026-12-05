"use strict";

function setupInstanceGroups() {
  const list = $("instances"), editor = $("groupEditor");
  const name = $("groupName"), choice = $("groupChoice"), submit = $("groupSubmit");
  const folderIcon = $("groupFolderIcon").content.firstElementChild;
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
      const panel = element("div", "ssh-disclosure"), clip = element("div", "disclosure-clip");
      toggle.type = "button";
      toggle.dataset.groupAction = "toggle";
      panel.id = "group-rows-" + (id || "ungrouped");
      panel.inert = !SSH.groupError && collapsed.has(id);
      rows.setAttribute("aria-label", name);
      toggle.setAttribute("aria-controls", panel.id);
      toggle.setAttribute("aria-expanded", String(!panel.inert));
      const folder = folderIcon.cloneNode(true);
      folder.classList.toggle("is-empty", count === 0);
      const title = element("span", "group-title", SSH.groupError ? "全部实例" : name);
      toggle.append(folder, title, element("span", "group-count", `${count} 个实例`));
      heading.append(toggle);
      const manage = element("button", "group-manage", id ? "管理" : "移入实例");
      manage.type = "button";
      manage.dataset.groupAction = id ? "manage" : "collect";
      manage.setAttribute("aria-label", id ? "管理分组：" + name : "移入实例到未分组");
      if (id) {
        manage.setAttribute("aria-controls", editor.id);
        manage.setAttribute("aria-expanded", String(editing?.groupId === id && ["manage", "delete"].includes(editing.kind)));
      }
      manage.disabled = !id && SSH.instances.length === count;
      header.append(heading, manage);
      clip.append(rows);
      panel.append(clip);
      section.append(header, panel);
      fragment.append(section);
      groups.set(id, {header, rows, toggle, count});
    }
    return groups;
  }

  // 管理表单只有一份。轮询重建列表时，先把它移到仍连接的父节点，保留输入和焦点。
  function placeEditor(header) {
    if (header ? header.nextElementSibling === editor : editor.nextElementSibling === list) return;
    const parent = (header || list).parentElement;
    const next = header ? header.nextElementSibling : list;
    if (parent.moveBefore) parent.moveBefore(editor, next);
    else parent.insertBefore(editor, next);
  }

  function replaceList(fragment, groups) {
    // 目录暂不可读时，编辑器在列表外。恢复后按编辑中的分组 ID 找回原位置。
    const groupId = ["manage", "delete"].includes(editing?.kind)
      ? editing.groupId : editor.closest(".instance-group")?.dataset.groupId;
    const hadFocus = editor.contains(document.activeElement);
    placeEditor(null);
    list.replaceChildren(fragment);
    if (SSH.groupError || groupId === undefined) return;
    const group = groups.get(groupId);
    if (group) placeEditor(group.header);
    else if (editing) {
      closeEditor(hadFocus);
      name.value = "";
      if (!saving) showListFeedback("正在编辑的分组已被删除。", "info");
    }
  }

  function revealEditor() {
    if (!editing || !editor.contains(document.activeElement)) return;
    const available = Math.min(innerHeight, editor.closest("#instances")?.clientHeight ?? innerHeight);
    const target = editor.offsetHeight <= available ? editor : document.activeElement;
    target.scrollIntoView({block: "nearest", inline: "nearest", behavior: reducedMotion.matches ? "instant" : "smooth"});
  }
  editor.addEventListener("transitionend", event => {
    if (event.target === editor && event.propertyName === "grid-template-rows") revealEditor();
  });

  function focusOpener(target) {
    const section = list.querySelector(`[data-group-id="${CSS.escape(target.groupId)}"]`);
    const row = target.instanceId && list.querySelector(`[data-terminal-id="${CSS.escape(target.instanceId)}"]`);
    let opener = row && !row.closest("[inert]") ? row.querySelector(".group-move") : null;
    if (!opener && target.instanceId) opener = row?.closest(".instance-group").querySelector(".group-toggle");
    if (!opener && target.kind !== "create") {
      opener = section?.querySelector(".group-manage:enabled") || section?.querySelector(".group-toggle");
    }
    const fallback = $("newGroup").disabled ? $("refresh") : $("newGroup");
    (opener || fallback).focus({preventScroll: ["manage", "delete"].includes(target.kind)});
  }

  function closeEditor(restoreFocus = true) {
    if (!editing) return;
    const previous = editing;
    editor.closest(".instance-group")?.querySelector(".group-manage").setAttribute("aria-expanded", "false");
    editing = null;
    editor.inert = true;
    if (restoreFocus) focusOpener(previous);
  }

  function openEditor(kind, groupId = "", instanceId = "") {
    if (saving) return;
    if (kind === "manage" && editing?.kind === "manage" && editing.groupId === groupId) {
      closeEditor();
      return;
    }
    const groupName = SSH.groups.find(group => group.id === groupId)?.name
      ?? (editing?.groupId === groupId ? editing.groupName : ungrouped.name);
    const item = SSH.instances.find(item => item.terminal_id === instanceId);
    const header = ["manage", "delete"].includes(kind)
      ? list.querySelector(`[data-group-id="${CSS.escape(groupId)}"] > .group-header`) : null;
    const oldHeader = editor.closest(".instance-group")?.querySelector(".group-header") ?? null;
    if (header !== oldHeader) {
      oldHeader?.querySelector(".group-manage").setAttribute("aria-expanded", "false");
      resizeCard(oldHeader?.parentElement, () => {
        editor.inert = true;
        placeEditor(header);
        editor.getAnimations().forEach(animation => animation.finish());
      });
    }
    header?.querySelector(".group-manage").setAttribute("aria-expanded", "true");
    editing = {kind, groupId, groupName, instanceId};
    const naming = kind === "create" || kind === "manage";
    const choosing = kind === "move" || kind === "collect";
    const title = $("groupEditorTitle");
    title.classList.toggle("visually-hidden", kind === "manage");
    title.textContent = {create: "新建分组", manage: "管理分组", delete: "删除「" + groupName + "」",
      move: "移动「" + (item?.name || item?.host || "") + "」", collect: "移入实例到未分组"}[kind];
    $("groupNameField").hidden = name.disabled = !naming;
    name.value = kind === "manage" ? groupName : "";
    name.required = naming;
    $("groupChoiceField").hidden = choice.disabled = !choosing;
    $("groupDelete").hidden = kind !== "manage";
    choice.options.length = 0;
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
    editor.inert = false;
    const field = naming ? name : choosing ? choice : $("groupCancel");
    field.focus({preventScroll: true});
    if (naming) name.select();
    if (!editor.getAnimations().some(animation => animation.transitionProperty === "grid-template-rows")) revealEditor();
  }

  function assign(instanceId, groupId) {
    return SSH.api("/api/ssh/instances/group", {instance_id: instanceId, group_id: groupId || null});
  }

  $("newGroup").addEventListener("click", () => openEditor("create"));
  $("groupCancel").addEventListener("click", () => { if (!saving) closeEditor(); });
  $("groupDelete").addEventListener("click", () => openEditor("delete", editing.groupId));
  editor.addEventListener("keydown", event => {
    if (event.key !== "Escape" || event.defaultPrevented || saving) return;
    if (CSS.supports("selector(:open)") && choice.matches(":open")) return;
    event.preventDefault();
    closeEditor();
  });
  choice.addEventListener("change", () => { submit.disabled = editing.kind === "move" && choice.value === editing.groupId; });
  list.addEventListener("click", event => {
    const button = event.target.closest("button[data-group-action]");
    if (!button) return;
    const groupId = button.closest(".instance-group").dataset.groupId;
    const action = button.dataset.groupAction;
    if (action === "toggle") {
      const panel = $(button.getAttribute("aria-controls"));
      if (panel.contains(document.activeElement)) button.focus({preventScroll: true});
      panel.inert = !panel.inert;
      button.setAttribute("aria-expanded", String(!panel.inert));
      if (panel.inert) collapsed.add(groupId); else collapsed.delete(groupId);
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
    saving = true;
    $("groupFields").disabled = true;
    editor.setAttribute("aria-busy", "true");
    $("groupError").hidden = true;
    try {
      if (kind === "move" || kind === "collect") await assign(instanceId || choice.value, kind === "collect" ? "" : choice.value);
      else await SSH.api(path, body);
      if (kind === "delete" && collapsed.delete(groupId)) rememberCollapse();
      closeEditor();
      showListFeedback({create: "分组已创建。", manage: "分组名称已保存。", delete: "分组已删除，组内实例已移至未分组。",
        move: "实例分组已更新。", collect: "实例已移入未分组。"}[kind], "ok");
      await SSH.loadInstances();
    } catch (error) {
      if (editing) {
        $("groupError").textContent = error.message;
        $("groupError").hidden = false;
      } else {
        showListFeedback(error.message, "fail");
      }
    } finally {
      saving = false;
      $("groupFields").disabled = false;
      editor.removeAttribute("aria-busy");
      if (editing) (name.disabled ? submit : name).focus();
    }
  });
  return {build, replaceList, assign};
}
