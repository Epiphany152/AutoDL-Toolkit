"use strict";

function setupInstanceSorting(list, saveMove, onSettled) {
  let drag = null, settling = false;
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)");
  const hint = document.createElement("div");
  hint.className = "group-drop-hint";
  hint.setAttribute("aria-hidden", "true");

  function markDropGroup(group) {
    if (group === drag.dropGroup) return;
    drag.dropGroup?.classList.remove("is-drop-target");
    drag.dropGroup = group;
    if (group) {
      group.classList.add("is-drop-target");
      hint.textContent = "松开移入「" + group.querySelector(".group-title").textContent + "」";
      document.body.append(hint);
    } else {
      hint.remove();
    }
  }

  // 组内预览顺序；跨组只标示归属，松手时执行一次保存。
  function paint(time) {
    const {row, rows, start, x, y, source, grabOffset} = drag;
    const bounds = list.getBoundingClientRect();
    const withinList = x >= bounds.left && x < bounds.right && y >= bounds.top && y < bounds.bottom;
    const edge = 48;
    const below = Math.max(0, y - (Math.min(bounds.bottom, innerHeight) - edge));
    const above = Math.max(0, Math.max(0, bounds.top) + edge - y);
    const speed = Math.max(-1, Math.min(1, (below - above) / edge));
    const elapsed = Math.max(0, Math.min(32, time - drag.lastTime));
    drag.lastTime = time;
    if (withinList && speed) {
      const delta = speed * elapsed * .7, previous = list.scrollTop;
      list.scrollTop += delta;
      if (list.scrollTop === previous && ((speed > 0 && bounds.bottom > innerHeight) || (speed < 0 && bounds.top < 0))) {
        window.scrollBy(0, delta);
      }
    }

    const over = withinList ? document.elementFromPoint(x, y)?.closest(".instance-group") : null;
    markDropGroup(over && over !== source && list.contains(over) ? over : null);
    let target = start;
    if (over === source) {
      const pointer = y - row.parentElement.getBoundingClientRect().top;
      const first = rows[0].offsetTop, last = rows.at(-1);
      const top = Math.max(first, Math.min(pointer - grabOffset, last.offsetTop + last.offsetHeight - row.offsetHeight));
      target = 0;
      for (const other of rows) {
        if (other === row) continue;
        if (pointer <= other.offsetTop + other.offsetHeight / 2) break;
        target++;
      }
      row.style.transform = `translateY(${top - row.offsetTop}px)`;
    } else {
      row.style.removeProperty("transform");
      if (drag.dropGroup) {
        const left = Math.max(6, Math.min(x + 12, document.documentElement.clientWidth - hint.offsetWidth - 6));
        const top = y + 16 + hint.offsetHeight < innerHeight ? y + 16 : y - hint.offsetHeight - 8;
        hint.style.transform = `translate(${left}px, ${Math.max(6, top)}px)`;
      }
    }
    if (target === drag.target) return;
    drag.target = target;
    const distance = row.offsetHeight + drag.gap;
    rows.forEach((other, i) => {
      if (other === row) return;
      let shift = 0;
      if (i > start && i <= target) shift = -distance;
      if (i < start && i >= target) shift = distance;
      other.style.transform = shift ? `translateY(${shift}px)` : "";
    });
  }

  function frame(time) {
    paint(time);
    drag.frame = requestAnimationFrame(frame);
  }

  async function settle(row, rows, start, target, group = null) {
    settling = true;
    const positions = rows.map(item => item.getBoundingClientRect().top);
    const anchor = rows[target], placement = target < start ? "before" : "after";
    const handle = row.querySelector(".sort-grip");
    const restoreFocus = document.activeElement === handle;
    list.classList.remove("is-sorting");
    row.classList.remove("is-dragging");
    rows.forEach(item => item.style.removeProperty("transform"));
    if (target !== start) {
      row.parentElement.insertBefore(row, placement === "before" ? anchor : anchor.nextElementSibling);
      if (restoreFocus) handle.focus({preventScroll: true});
    }
    const pending = [];
    if (!reduced.matches) {
      rows.forEach((item, i) => {
        const delta = positions[i] - item.getBoundingClientRect().top;
        if (Math.abs(delta) < 1) return;
        pending.push(item.animate([{transform: `translateY(${delta}px)`}, {transform: "none"}],
          {duration: 160, easing: "ease-out"}).finished);
      });
    }
    if (group) pending.push(saveMove(row, {group}));
    else if (target !== start) pending.push(saveMove(row, {anchor, placement}));
    await Promise.allSettled(pending);
    settling = false;
    onSettled();
  }

  list.addEventListener("pointerdown", event => {
    const handle = event.target.closest(".sort-grip");
    if (!handle || event.button !== 0 || !event.isPrimary || drag || settling) return;
    const row = handle.closest("li"), rows = Array.from(row.parentElement.children), start = rows.indexOf(row);
    drag = {row, rows, start, target: start, id: event.pointerId, source: row.closest(".instance-group"), dropGroup: null,
      startX: event.clientX, x: event.clientX, startY: event.clientY, y: event.clientY,
      grabOffset: event.clientY - row.getBoundingClientRect().top, gap: parseFloat(getComputedStyle(row.parentElement).rowGap),
      frame: 0, lastTime: performance.now()};
    list.setPointerCapture(event.pointerId);
  });
  list.addEventListener("pointermove", event => {
    if (!drag || event.pointerId !== drag.id) return;
    drag.x = event.clientX;
    drag.y = event.clientY;
    if (!drag.frame && Math.hypot(drag.x - drag.startX, drag.y - drag.startY) >= 3) {
      list.classList.add("is-sorting");
      drag.row.classList.add("is-dragging");
      drag.lastTime = performance.now();
      drag.frame = requestAnimationFrame(frame);
    }
  });
  function finish(commit) {
    if (!drag) return;
    const {row, rows, start, id, frame: scheduled} = drag;
    cancelAnimationFrame(scheduled);
    if (scheduled && commit) paint(performance.now());
    const target = commit ? drag.target : start;
    const group = commit ? drag.dropGroup : null;
    markDropGroup(null);
    drag = null;
    if (list.hasPointerCapture(id)) list.releasePointerCapture(id);
    settle(row, rows, start, target, group);
  }
  list.addEventListener("pointerup", event => {
    if (drag?.id !== event.pointerId) return;
    drag.x = event.clientX;
    drag.y = event.clientY;
    finish(true);
  });
  for (const type of ["pointercancel", "lostpointercapture"]) {
    list.addEventListener(type, event => { if (drag?.id === event.pointerId) finish(false); });
  }
  window.addEventListener("blur", () => finish(false));
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && drag) finish(false);
  });
  list.addEventListener("keydown", event => {
    if (!event.target.matches(".sort-grip") || !["ArrowUp", "ArrowDown"].includes(event.key)) return;
    event.preventDefault();
    if (drag || settling) return;
    const row = event.target.closest("li"), rows = Array.from(row.parentElement.children), start = rows.indexOf(row);
    const target = start + (event.key === "ArrowUp" ? -1 : 1);
    if (rows[target]) {
      settle(row, rows, start, target);
      row.scrollIntoView({block: "nearest"});
    }
  });
  return {get active() { return Boolean(drag) || settling; }};
}
