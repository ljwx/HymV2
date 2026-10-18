"""页面导航的结果契约；业务不需要猜测一个 False 的含义。"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class NavigationStatus(str, Enum):
    REACHED = "reached"
    UNSUPPORTED = "unsupported"
    OBSERVATION_FAILED = "observation_failed"
    NOT_READY = "not_ready"
    OBSTRUCTED = "obstructed"
    COOLDOWN = "cooldown"
    EXHAUSTED = "exhausted"
    TIMEOUT = "timeout"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class NavigationResult:
    status: NavigationStatus
    message: str = ""

    @property
    def reached(self) -> bool:
        return self.status is NavigationStatus.REACHED

    def __bool__(self) -> bool:
        return self.reached
