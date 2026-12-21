"""任务页直接领取操作。等待回执和不可重复的每日提交使用不同入口。"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from hym.core.models import SystemKey, WorkflowStatus
from hym.core.targets import ResolvedTarget, TargetSpec
from hym.runtime.context import AppContext, DailyActionStatus
from hym.runtime.workflow import StepOutcome


def submit_daily_once(
    context: AppContext, action_id: str, button: ResolvedTarget, **details,
) -> bool:
    """仅对尚未提交的每日动作发出一次输入。是否到账由调用方用业务证据确认。"""
    if context.daily_action_status(action_id) is not DailyActionStatus.NOT_STARTED:
        return False

    def checkpoint() -> None:
        context.mark_daily_action(action_id, DailyActionStatus.PENDING_CONFIRMATION, **details)

    if context.actions.tap_resolved(button, before_input=checkpoint):
        return True
    context.mark_daily_action(action_id, DailyActionStatus.UNCERTAIN)
    return False


def tap_and_return(context: AppContext, target: TargetSpec, *, timeout: float) -> bool:
    """仅用于点按后需返回一层的面板，返回值只代表输入已发出。"""
    if not context.actions.tap_target(target, timeout=timeout):
        return False
    context.timing.operation_delay()
    context.actions.press(SystemKey.BACK)
    context.timing.operation_delay()
    return True


@dataclass(frozen=True, slots=True)
class TimedRewardTask:
    """每次恢复任务页，再查找一个可领档位。没有入口时结束本轮搜索。"""

    task_page: Callable[[AppContext], bool]
    pending: TargetSpec
    limit: int
    label: str

    def run(self, context: AppContext) -> StepOutcome:
        submitted = 0
        for _ in range(self.limit):
            if not self.task_page(context):
                if not submitted:
                    return StepOutcome.failure(f"领取{self.label}前无法进入任务页")
                return StepOutcome(
                    WorkflowStatus.PARTIAL, f"已提交部分{self.label}，后续任务页恢复失败",
                    {"claimed_count": submitted, "reward_state": "unconfirmed"},
                )
            if not tap_and_return(context, self.pending, timeout=1.5):
                break
            submitted += 1
        if not submitted:
            return StepOutcome.skipped(f"当前没有已达标的{self.label}")
        return StepOutcome.submitted(
            f"已提交 {submitted} 次{self.label}领取，到账未核实",
            claimed_count=submitted,
        )
