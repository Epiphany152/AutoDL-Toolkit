"""Single event-loop worker. State transitions commit before any paid request."""
import asyncio
import json
import logging
import sqlite3
import time
from datetime import datetime
from uuid import uuid4

from .market import Pause, SoldOut, SubmissionRejected, request_guard
from .schedule import Schedule, WindowClosed, window_at

logger = logging.getLogger(__name__)
TERMINAL_PHASES = frozenset(("idle", "stopped", "success", "expired"))


class Engine:
    def __init__(self, market, database, on_success=None, *, clock=None):
        self.market = market
        self.db = sqlite3.connect(database)
        self.on_success = on_success
        self.clock = clock or time.time
        self.db.execute("CREATE TABLE IF NOT EXISTS current (id INTEGER PRIMARY KEY, state TEXT NOT NULL)")
        row = self.db.execute("SELECT state FROM current WHERE id=1").fetchone()
        self.state = json.loads(row[0]) if row else {"phase": "idle", "attempts": 0, "message": "等待开始",
                                                       "due": None, "instance": None, "settings": None}
        self.worker = None
        self.monitor = None
        self._schedule = None
        self.changed = asyncio.Event()

    def schedule(self):
        if self._schedule is None:
            self._schedule = Schedule.model_validate((self.state.get("settings") or {}).get("schedule", {}))
        return self._schedule

    def window(self):
        return window_at(self.schedule(), self.clock())

    def schedule_status(self):
        now = self.clock()
        schedule = self.schedule()
        window = window_at(schedule, now)
        live = self.state["phase"] in ("checking", "waiting", "scheduled", "standby")
        target = (window.end if window.phase == "active" else window.start) if live else None
        # Strings are server-local wall time: the browser must not reinterpret the timezone.
        return {"mode": schedule.mode, "window": window.phase,
                "start": datetime.fromtimestamp(window.start).isoformat(timespec="minutes") if window.start else None,
                "end": datetime.fromtimestamp(window.end).isoformat(timespec="minutes") if window.end else None,
                "remaining": max(0, target - now) if target is not None else None,
                "countdown": ("end" if window.phase == "active" else "start") if target is not None else None,
                "now": now}

    def expire(self, **changes):
        self.save(phase="expired", due=None, message="预约已过期，任务结束。", **changes)

    def set_window_state(self, window=None, **changes):
        if window is None:
            window = self.window()
        if window.phase == "expired":
            self.expire(**changes)
        elif window.phase == "active":
            self.save(phase="checking", due=None, message="正在查询市场。", **changes)
        elif changes or self.state["phase"] != window.phase or self.state["due"] != window.start:
            self.save(phase=window.phase, due=window.start, **changes,
                      message="等待预约开始。" if window.phase == "scheduled" else "当前不在每日时间窗口内，定时待机。")
        return window

    async def wake(self, seconds):
        self.changed.clear()
        try:
            # Re-read wall time after sleep/resume or clock adjustments; never replay missed checks.
            await asyncio.wait_for(self.changed.wait(), max(0, min(seconds, 1)))
        except asyncio.TimeoutError:
            pass

    async def guarded(self, operation, window, *args):
        def guard():
            current = self.window()
            if self.state.get("stop_requested") or current.phase != "active" or current != window:
                raise WindowClosed()
        token = request_guard.set(guard)
        try:
            guard()
            return await operation(*args)
        finally:
            request_guard.reset(token)

    def pause(self, message):
        if self.state.get("stop_requested"):
            self.save(phase="stopped", due=None, message="已停止。")
        elif self.window().phase == "expired":
            self.expire()
        else:
            self.save(phase="paused", due=None, message=message)
            self.watch_expiry()

    def watch_expiry(self):
        if self.schedule().mode == "once" and (self.monitor is None or self.monitor.done()):
            self.monitor = asyncio.create_task(self.expire_paused())

    async def expire_paused(self):
        while self.state["phase"] == "paused":
            window = self.window()
            if window.phase == "expired":
                self.expire()
                return
            await self.wake(window.end - self.clock())

    def save(self, **changes):
        updated = {**self.state, **changes}
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO current VALUES (1, ?)", (json.dumps(updated),))
        self.state = updated
        if "settings" in changes:
            self._schedule = None

    def recover(self):
        if self.busy:
            return
        if self.state["phase"] in ("submitting", "review"):
            self.save(phase="review", due=None, message="提交可能已到达平台，正在核对实例。")
            self.worker = asyncio.create_task(self.check_order())
        elif self.state["phase"] in ("checking", "waiting", "scheduled", "standby"):
            if self.state.get("stop_requested"):
                self.save(phase="stopped", due=None, message="已停止。")
            elif self.schedule().mode == "immediate":
                self.save(phase="paused", due=None, message="服务已重启，登录后可继续。")
            elif self.set_window_state().phase != "expired":
                self.worker = asyncio.create_task(self.run())
        elif self.state["phase"] == "paused":
            self.pause(self.state["message"])

    def start(self, settings):
        if self.state["phase"] not in TERMINAL_PHASES or self.busy:
            raise Pause("请先处理当前任务。")
        try:
            schedule = Schedule.model_validate(settings.get("schedule", {}))
        except ValueError:
            raise Pause("调度配置无效，请检查开始和停止时间。") from None
        settings = {**settings, "schedule": schedule.model_dump()}
        window = window_at(schedule, self.clock())
        self.set_window_state(window, attempts=0, instance=None, settings=settings, matched_gpu=None,
                              machine=None, price=None, submit_error=None, stop_requested=False, name="grab-" + uuid4().hex[:16])
        if window.phase != "expired":
            self.worker = asyncio.create_task(self.run())

    @property
    def busy(self):
        return self.worker is not None and not self.worker.done()

    def interval(self, seconds):
        if self.state["phase"] not in ("checking", "waiting", "paused", "scheduled", "standby"):
            raise Pause("当前没有可修改间隔的任务。")
        settings = {**self.state["settings"], "interval": seconds}
        due = self.clock() + seconds if self.state["phase"] == "waiting" else self.state["due"]
        self.save(settings=settings, due=due)
        self.changed.set()

    async def stop(self):
        if self.state["phase"] in ("submitting", "review"):
            if self.schedule().mode != "immediate":
                # Cancel future work, but never cancel an uncertain paid request/reconciliation.
                self.save(stop_requested=True, due=None, message="已取消后续调度，已提交订单仍须核对。")
                return
            raise Pause("订单已进入核对阶段。请先核对实例结果。")
        if self.state["phase"] not in ("checking", "waiting", "paused", "scheduled", "standby"):
            return
        self.save(phase="stopped", stop_requested=True, due=None, message="已停止。")
        if self.monitor and not self.monitor.done():
            self.monitor.cancel()
            self.monitor = None
        if self.busy:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)

    def resume(self):
        if self.busy:
            raise Pause("当前操作仍在进行。")
        if self.state["phase"] == "review":
            self.worker = asyncio.create_task(self.check_order())
        elif self.state["phase"] == "paused":
            if self.monitor and not self.monitor.done():
                self.monitor.cancel()
                self.monitor = None
            if self.set_window_state().phase != "expired":
                self.worker = asyncio.create_task(self.run())
        else:
            raise Pause("当前任务无需恢复。")

    def clear_review(self, name):
        if self.state["phase"] != "review" or self.busy or name != self.state["name"]:
            raise Pause("任务状态已变化或核对仍在进行，请刷新后重试。")
        self.save(phase="stopped", message="已手动结束本地任务，请在 AutoDL 查看最终订单状态。")

    async def check_order(self):
        settings = self.state["settings"]
        clone = settings.get("mode") == "clone"
        try:
            for delay in ((0, 3) if clone else (0,)):
                if delay:
                    self.save(message="正在等待新实例出现在列表中，稍后自动核对。")
                    await asyncio.sleep(delay)
                uuid = await self.market.reconcile(settings, self.state["name"])
                if uuid:
                    self.success(uuid)
                    return
            reason = ("尚未找到与本次订单标记匹配的克隆目标实例。请到「我的实例」查看新实例，或稍后再次核对。"
                      if clone else "尚未找到同名实例；可稍后再次核对。")
        except Exception as error:
            reason = safe_reason(error)
        self.save(phase="review", due=None, message="订单待核对：" + reason)

    def success(self, uuid):
        gpu = self.state.get("matched_gpu")
        message = f"已创建 {gpu} 实例，抢卡结束。" if gpu else "已取得实例 ID，抢卡结束。"
        if (self.state.get("settings") or {}).get("mode") == "clone":
            message = "克隆订单已创建，复制进度请到 AutoDL 查看。"
        self.save(phase="success", instance=uuid, due=None,
                  message=message)
        if self.on_success:
            try:
                self.on_success()
            except Exception:
                logger.exception("Success notification failed for instance %s", uuid)

    async def run(self):
        try:
            while True:
                if self.state.get("stop_requested"):
                    self.save(phase="stopped", due=None, message="已停止。")
                    return
                window = self.window()
                if window.phase != "active":
                    self.set_window_state(window)
                    if window.phase == "expired":
                        return
                    await self.wake(window.start - self.clock())
                    continue
                self.save(phase="checking", attempts=self.state["attempts"] + 1, due=None,
                          message="正在检查主机、镜像和报价。")
                try:
                    candidate = await self.guarded(self.market.candidate, window, self.state["settings"])
                except WindowClosed:
                    continue
                reason = "没有符合条件的空闲主机。"
                # A candidate from yesterday's window must not be reused after system sleep.
                if self.window() != window:
                    continue
                if candidate:
                    self.save(phase="submitting", machine=candidate["machine"], price=candidate["price"], matched_gpu=candidate["gpu"],
                              message="已记录订单，正在创建实例。")
                    try:
                        uuid = await self.guarded(self.market.submit, window,
                                                  self.state["settings"], candidate, self.state["name"])
                    except WindowClosed:
                        # The adapter guarantees this exception precedes the paid request.
                        self.save(phase="checking")
                        continue
                    except SoldOut:
                        reason = "提交时该主机库存已变化。"
                    except SubmissionRejected as error:
                        self.pause(str(error))
                        return
                    else:
                        self.success(uuid)
                        return
                if self.state.get("stop_requested") or self.window() != window:
                    continue
                self.save(phase="waiting", message=reason, due=self.clock() + self.state["settings"]["interval"])
                while self.state["due"] > self.clock():
                    if self.window() != window:
                        break
                    boundary = window.end if window.end is not None else self.state["due"]
                    await self.wake(min(self.state["due"], boundary) - self.clock())
        except Exception as error:
            if self.state["phase"] == "submitting":
                reason = safe_reason(error)
                self.save(phase="review", due=None, submit_error=reason, message="正在核对提交结果：" + reason)
                await self.check_order()
            else:
                self.pause(safe_reason(error))

    async def close(self):
        if self.monitor and not self.monitor.done():
            self.monitor.cancel()
            await asyncio.gather(self.monitor, return_exceptions=True)
        if self.busy:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        self.db.close()


def safe_reason(error):
    if isinstance(error, Pause):
        return str(error)
    for message in ("请在专用窗口完成 AutoDL 登录", "账号发生变化", "请打开 AutoDL 窗口", "请在专用窗口完成人机验证"):
        if message in str(error):
            return message
    return "市场请求失败或响应格式已变化。请检查浏览器登录状态和网络，然后重试。"
