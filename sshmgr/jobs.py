"""后台任务：在线程里执行 SSH 流程，网页轮询进度并回答确认或密码提示。

同一时间只运行一个任务，与 PowerShell 版一次只执行一个菜单项一致。
"""
import threading
import time
import traceback
import uuid
from contextlib import contextmanager
from datetime import datetime

from .config import SESSION_LOG, Cancelled, Failure, Reporter

ACTIVE = ("running", "waiting")
_UNSET = object()
MAX_EVENTS = 3000


class Job(Reporter):
    def __init__(self, kind, title):
        super().__init__()
        self.id = uuid.uuid4().hex[:12]
        self.kind, self.title = kind, title
        self.state = "running"
        self.events, self.seq = [], 0
        self.progress_state, self._progress_sample = None, None
        self.prompt, self._answer = None, _UNSET
        self.result, self.error = None, None
        self.started_at, self.finished_at = datetime.now().isoformat(timespec="seconds"), None
        self._cancel = threading.Event()
        self._cond = threading.Condition()

    @property
    def cancel_requested(self):
        return self._cancel.is_set()

    def emit(self, level, text, sensitive=False):
        with self._cond:
            self.seq += 1
            self.events.append({"seq": self.seq, "time": datetime.now().strftime("%H:%M:%S"),
                                "level": level, "text": str(text)})
            del self.events[:-MAX_EVENTS]
        if not sensitive:
            SESSION_LOG.write(level, text)

    def progress(self, done, total, phase="download"):
        """记录下载进度和瞬时速度；进度只用于展示，不写入日志事件。"""
        done, total = max(0, int(done)), max(0, int(total))
        now = time.monotonic()
        speed = 0.0
        if self._progress_sample is not None:
            last_done, last_time = self._progress_sample
            elapsed = now - last_time
            if elapsed > 0 and done >= last_done:
                speed = (done - last_done) / elapsed
        self._progress_sample = (done, now)
        with self._cond:
            self.progress_state = {"done": done, "total": total,
                                   "speed": round(speed, 1), "phase": phase}

    def _ask(self, kind, text, timeout=1800):
        prompt_id = uuid.uuid4().hex[:10]
        with self._cond:
            self.prompt, self._answer, self.state = {"id": prompt_id, "type": kind, "text": text}, _UNSET, "waiting"
            deadline = time.monotonic() + timeout
            try:
                while self._answer is _UNSET:
                    if self._cancel.is_set():
                        raise Cancelled()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise Failure("等待网页输入超时，任务已停止。")
                    self._cond.wait(min(remaining, 0.5))
                return self._answer
            finally:
                self.prompt, self._answer, self.state = None, _UNSET, "running"

    def confirm(self, text):
        self.emit("ask", text)
        answer = self._ask("confirm", text) is True
        self.emit("detail", "已选择：是" if answer else "已选择：否")
        return answer

    def password(self, text):
        value = self._ask("password", text)
        return value if isinstance(value, str) and value else None

    def answer(self, prompt_id, value):
        with self._cond:
            if not self.prompt or self.prompt["id"] != prompt_id:
                return False
            self._answer = value
            self._cond.notify_all()
            return True

    def cancel(self):
        self._cancel.set()
        with self._cond:
            self._cond.notify_all()

    def snapshot(self, since=0):
        with self._cond:
            return {"id": self.id, "kind": self.kind, "title": self.title, "state": self.state,
                    "prompt": dict(self.prompt) if self.prompt else None,
                    "events": [event for event in self.events if event["seq"] > since],
                    "progress": self.progress_state,
                    "last_seq": self.seq, "result": self.result, "error": self.error,
                    "started_at": self.started_at, "finished_at": self.finished_at}

    def record_interruption(self):
        with self._cond:
            if self.state in ACTIVE:
                self.state = "interrupted"
                self.warn("服务关闭前未能确认当前 SSH 步骤已经结束。请重新启动后核对远端配置和本次启动日志。")


class JobManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._closing = False
        self._worker = None
        self.current = None

    @property
    def busy(self):
        return self._closing or self._lock.locked() or self._working()

    def _working(self):
        return ((self._worker is not None and self._worker.is_alive())
                or (self.current is not None and self.current.state in ACTIVE))

    @contextmanager
    def while_idle(self):
        """在锁内执行一次操作，可用返回的启动函数把占用交给后台任务。"""
        if not self._lock.acquire(blocking=False):
            raise Failure("其他 SSH 操作正在执行，请稍后重试。")
        try:
            if self._closing:
                raise Failure("服务正在关闭，已停止接受 SSH 操作。")
            if self._working():
                raise Failure("已有任务正在执行，请等待完成或先取消。")
            yield self._start_locked
        finally:
            self._lock.release()

    def start(self, kind, title, target, *args):
        with self.while_idle() as start_job:
            return start_job(kind, title, target, *args)

    def _start_locked(self, kind, title, target, *args):
        job = Job(kind, title)
        worker = threading.Thread(target=self._run, args=(job, target, args), name=f"ssh-job-{job.id}",
                                  daemon=True)
        previous = self.current
        self.current = job  # 新任务替换旧任务，旧任务里的一次性验证码随之丢弃
        try:
            worker.start()
        except RuntimeError:
            self.current = previous
            raise
        self._worker = worker
        return job

    def open(self):
        with self._lock:
            self._closing = False

    def shutdown(self, grace=90):
        with self._lock:
            self._closing = True
            worker, job = self._worker, self.current
            if not worker or not worker.is_alive():
                return
            job.cancel()
        job.info("服务正在关闭，已请求取消 SSH 任务。")
        worker.join(grace)
        if worker.is_alive():
            job.record_interruption()

    @staticmethod
    def _run(job, target, args):
        job.log_only(f"===== 开始任务：{job.title} =====")
        outcome = "failed"
        try:
            job.check_cancel()
            target(job, *args)
            outcome = "done"
        except Cancelled:
            job.warn("任务已取消。已经启动的隧道或已写入的配置不会回滚。")
            outcome = "cancelled"
        except Failure as error:
            job.error = str(error)
            job.fail(str(error))
            job.detail(f"日志位置：{SESSION_LOG.path}")
        except Exception as error:  # 意外错误也要结束任务，并把堆栈写入日志
            job.error = f"意外错误：{type(error).__name__}: {error}"
            job.fail(job.error)
            job.log_only(traceback.format_exc())
            job.detail(f"日志位置：{SESSION_LOG.path}")
        finally:
            with job._cond:
                job.state = outcome
                job.log_only(f"===== 结束任务：{job.title}（{outcome}）=====")
                job.finished_at = datetime.now().isoformat(timespec="seconds")


JOBS = JobManager()
