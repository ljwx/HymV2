"""一次页面导航共用预算；嵌套恢复不能重新获取整段时间。"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
from functools import wraps

from hym.core.events import EventLevel
from hym.core.navigation import NavigationResult, NavigationStatus
from hym.runtime.task_navigation import record_navigation


class NavigationDeadlineExceeded(RuntimeError):
    pass


class NavigationBudget:
    def __init__(self, clock):
        self.clock = clock
        self.deadline = None
        self.operation = None
        self.last_observation = None
        self.failure_evidence = None

    @contextmanager
    def scope(self, operation: str, timeout: float):
        owner = self.deadline is None
        if owner:
            self.operation = operation
            self.deadline = self.clock.now() + timedelta(seconds=max(0.0, timeout))
            self.last_observation = None
            self.failure_evidence = None
        try:
            self.check()
            yield
        finally:
            if owner:
                self.deadline = None
                self.operation = None

    def check(self):
        if self.deadline is not None and self.clock.now() >= self.deadline:
            raise NavigationDeadlineExceeded(f"{self.operation}导航总预算已用完")

    def record_observation(self, observation):
        if self.deadline is not None:
            # 只保留当前恢复链的一份现场；失败留证不再向设备补读。
            self.last_observation = observation

    def remaining_seconds(self):
        self.check()
        if self.deadline is None:
            return None
        return max(0.0, (self.deadline - self.clock.now()).total_seconds())

    def sleep(self, seconds: float):
        self.check()
        if self.deadline is None:
            self.clock.sleep(seconds)
            return
        remaining = max(0.0, (self.deadline - self.clock.now()).total_seconds())
        self.clock.sleep(min(max(0.0, seconds), remaining))
        self.check()


def capture_navigation_failure(context, *, operation: str):
    budget = getattr(context, "navigation_budget", None)
    if budget is None:
        return (), {}
    if budget.failure_evidence is not None:
        return budget.failure_evidence
    observation = budget.last_observation
    artifacts, data = (), {}
    diagnostics = getattr(context, "diagnostics", None)
    if observation is not None and diagnostics is not None:
        data["observation_id"] = observation.observation_id
        try:
            metadata = context.diagnostic_metadata("daily", "navigation", "页面恢复失败", 0)
            metadata.update(operation=operation, observation_id=observation.observation_id)
            artifacts = diagnostics.capture(
                f"{context.app.app_id}-导航失败", observation=observation,
                metadata=metadata,
            )
        except Exception as error:
            data["diagnostic_error"] = str(error)
    budget.failure_evidence = (artifacts, data)
    return artifacts, data


def navigation_operation(handler):
    """只有最外层把超时转为失败；内部必须立即退出，不能继续恢复。"""
    @wraps(handler)
    def run(self, context, *args, **kwargs):
        budget = getattr(context, "navigation_budget", None)
        if not isinstance(budget, NavigationBudget):
            return handler(self, context, *args, **kwargs)
        owner = budget.deadline is None
        timeout = max(0.0, float(context.option("navigation_timeout_seconds", 60.0)))
        try:
            with budget.scope(handler.__qualname__, timeout):
                result = handler(self, context, *args, **kwargs)
                budget.check()
                return result
        except NavigationDeadlineExceeded:
            if not owner:
                raise
            record_navigation(context, NavigationResult(NavigationStatus.TIMEOUT, "导航总预算已用完"))
            cooldown = max(0.0, float(context.option("task_navigation_retry_cooldown_seconds", 45.0)))
            context.step_progress("navigation.task")["retry_after"] = (
                context.timing.clock.now().timestamp() + cooldown
            )
            artifacts, evidence = capture_navigation_failure(context, operation=handler.__qualname__)
            context.emit(
                "navigation.budget.exhausted", "导航时间止损", "导航总预算用完，停止本次页面恢复",
                level=EventLevel.WARNING, workflow_id="daily", status="failed",
                data={"operation": handler.__qualname__, "timeout_seconds": timeout,
                      **evidence},
                artifacts=artifacts,
            )
            return False
    return run
