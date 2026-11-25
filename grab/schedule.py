"""Local wall-clock schedules. No timezone is stored or hard-coded."""
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator


class WindowClosed(Exception):
    """A guard refused a request before it was sent; retrying later is safe."""


class Schedule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["immediate", "daily", "once"] = "immediate"
    start: str | None = None
    end: str | None = None

    @model_validator(mode="after")
    def valid_window(self):
        if self.mode == "immediate":
            if self.start is not None or self.end is not None:
                raise ValueError("立即抢卡无需设置时间。")
            return self
        fmt = "%H:%M" if self.mode == "daily" else "%Y-%m-%dT%H:%M"
        try:
            start = datetime.strptime(self.start or "", fmt)
            end = datetime.strptime(self.end or "", fmt)
            if start.strftime(fmt) != self.start or end.strftime(fmt) != self.end:
                raise ValueError()
        except ValueError:
            raise ValueError("请填写完整、有效的本地开始和停止时间。") from None
        if self.mode == "daily" and start == end:
            raise ValueError("每日开始和结束时间不能相同。")
        if self.mode == "once" and end <= start:
            raise ValueError("自动停止时间必须晚于预约开始时间。")
        return self


@dataclass(frozen=True)
class Window:
    phase: str
    start: float | None = None
    end: float | None = None


def window_at(schedule: Schedule, timestamp: float) -> Window:
    """Return the current/next window, with an inclusive start and exclusive end."""
    if schedule.mode == "immediate":
        return Window("active")
    now = datetime.fromtimestamp(timestamp)  # Windows system local timezone, including DST.
    if schedule.mode == "once":
        start, end = (datetime.fromisoformat(value) for value in (schedule.start, schedule.end))
        phase = "scheduled" if now < start else "expired" if now >= end else "active"
    else:
        start = datetime.combine(now.date(), time.fromisoformat(schedule.start))
        end = datetime.combine(now.date(), time.fromisoformat(schedule.end))
        if end <= start:
            end += timedelta(days=1)
            if now < start and now < end - timedelta(days=1):
                start -= timedelta(days=1)
                end -= timedelta(days=1)
        if now >= end:
            start += timedelta(days=1)
            end += timedelta(days=1)
        phase = "active" if start <= now < end else "standby"
    return Window(phase, start.timestamp(), end.timestamp())
