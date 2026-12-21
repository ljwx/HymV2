"""奖励的时间取舍；不把金币猜算成现金，也不缩短已开始的奖励等待。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import math
import re
from typing import TYPE_CHECKING

from hym.core.models import WorkflowStatus
from hym.runtime.context import DailyActionStatus
from hym.runtime.workflow import StepOutcome

if TYPE_CHECKING:
    from hym.apps.specs import AdSpec
    from hym.core.targets import ResolvedTarget
    from hym.runtime.context import AppContext


def efficiency_enabled(context: AppContext) -> bool:
    return bool(context.option("reward_efficiency_enabled", True))


def _active_seconds(context: AppContext) -> float:
    # 正常调度已启动运行计时；单独调用任务时使用时钟，便于离线验证。
    if getattr(context, "_run_budget_started", False):
        return context.active_runtime_seconds()
    return context.timing.clock.now().timestamp()


@dataclass
class ContentBudget:
    context: AppContext
    started: float
    seconds: float
    reported: bool = False
    daily_limit: float | None = None
    charged_seconds: float = 0.0

    def settle(self) -> None:
        """安全点及任务退出时计入实际耗时，重试与新进程共用当天额度。"""
        if self.daily_limit is None or not efficiency_enabled(self.context):
            return
        elapsed = max(0.0, _active_seconds(self.context) - self.started)
        extra = elapsed - self.charged_seconds
        if extra <= 0:
            return
        spent = self._daily_spent()
        if spent is None:
            return  # 损坏的记录保留，不能覆盖成零后重新放行。
        self.context.mark_daily("content_effort_seconds", spent + extra)
        self.charged_seconds = elapsed

    def _daily_spent(self) -> float | None:
        record = self.context.daily_value("content_effort_seconds")
        if record is None:
            return 0.0
        value = record.get("value") if isinstance(record, dict) else None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value) if math.isfinite(value) and value >= 0 else None

    @property
    def remaining(self) -> float:
        remaining = max(0.0, self.seconds - max(0.0, _active_seconds(self.context) - self.started))
        if self.daily_limit is not None and efficiency_enabled(self.context):
            self.settle()
            spent = self._daily_spent()
            remaining = min(remaining, 0.0 if spent is None else max(0.0, self.daily_limit - spent))
        return remaining

    def allows(self, next_seconds: float = 0.0) -> bool:
        if not efficiency_enabled(self.context):
            return True
        allowed = self.remaining > 0 and self.remaining >= next_seconds
        if not allowed and not self.reported:
            self.reported = True
            self.context.emit(
                "reward.effort.content.stopped", "浏览时间止损",
                "本轮或当天浏览预算不足以继续，转去领取已获得的奖励",
                workflow_id="daily", step_id="浏览内容", status="skipped",
                data={"budget_seconds": self.seconds, "daily_budget_seconds": self.daily_limit,
                      "remaining_seconds": round(self.remaining, 2)},
            )
        return allowed


def content_budget(context: AppContext) -> ContentBudget:
    budget = context.__dict__.get("_reward_content_budget")
    if budget is None:
        if not getattr(context, "_run_budget_started", False) and callable(getattr(context, "start_run_budget", None)):
            context.start_run_budget()
        daily_limit = context.option("daily_content_time_budget_seconds", None)
        budget = ContentBudget(context, _active_seconds(context),
                               float(context.option("content_time_budget_seconds", 180.0)),
                               daily_limit=None if daily_limit is None else float(daily_limit))
        context._reward_content_budget = budget
    return budget


def _spent(context: AppContext) -> float:
    cached = context.daily_value("optional_ad_effort_seconds")
    return float(cached["value"]) if cached is not None else 0.0


def _ad_estimate(context: AppContext, spec: AdSpec) -> float:
    wait = float(context.option("ad_fallback_wait_seconds", spec.completion_wait_seconds))
    return context.timing.baseline_seconds(wait, reward_wait=True) + 10.0


def optional_ad_reason(context: AppContext, spec: AdSpec, source: str,
                       evidence: str | None = None) -> str | None:
    checkpoint = context.daily_action_status(f"optional_ad:{source}")
    if checkpoint in {DailyActionStatus.PENDING_CONFIRMATION, DailyActionStatus.UNCERTAIN}:
        return "此前广告结果未确认，今天不再重复提交这个入口"
    if not efficiency_enabled(context):
        return None
    estimated = _ad_estimate(context, spec)
    if estimated > float(context.option("optional_ad_max_seconds", 75.0)):
        return "预计广告耗时超过单次预算"
    if _spent(context) + estimated > float(context.option("optional_ad_time_budget_seconds", 90.0)):
        return "今天的额外广告时间预算不足"
    # 仅使用按钮中唯一且明确的金币数；“最高/随机”等营销数额不能当作确定收益。
    amounts = re.findall(r"(?<![\d.])(\d[\d,]*)\s*金币", evidence or "")
    minimum_rate = float(context.option("minimum_optional_ad_coins_per_minute", 0.0))
    if len(amounts) == 1 and not re.search(r"最高|至多|随机|瓜分|万|亿", evidence or ""):
        rate = int(amounts[0].replace(",", "")) * 60.0 / max(estimated, 1.0)
        if rate < minimum_rate:
            return "按钮显示的金币收益低于本 App 配置的每分钟下限"
    return None


def run_optional_ad(context: AppContext, spec: AdSpec, source: str,
                    entry: ResolvedTarget, *, attempt_key: str | None = None,
                    started_at: datetime | None = None) -> StepOutcome:
    """点击前决策并留检查点；崩溃仍保留预算和待确认状态，避免再次花时间。"""
    from hym.runtime.ads import AdStateMachine

    spent_before_search = _spent(context)
    started = context.timing.clock.now() if started_at is None else started_at
    search_seconds = max(0.0, (context.timing.clock.now() - started).total_seconds())
    if search_seconds:
        context.mark_daily("optional_ad_effort_seconds", spent_before_search + search_seconds)
    evidence = entry.evidence
    reason = optional_ad_reason(context, spec, source, evidence)
    if reason is not None:
        context.emit("reward.effort.ad.skipped", "额外广告止损", reason,
                     workflow_id="daily", step_id=source, status="skipped")
        return StepOutcome.skipped(reason)
    context.emit("reward.effort.ad.accepted", "额外广告时间取舍",
                 "在有限预算内尝试奖励；未提供金币数时不估算现金收益",
                 workflow_id="daily", step_id=source, status="running",
                 data={"estimated_seconds": _ad_estimate(context, spec),
                       "reward_evidence": (evidence or "")[:200]})

    def reserve() -> None:
        context.mark_daily("optional_ad_effort_seconds", _spent(context) + _ad_estimate(context, spec))
        if attempt_key is not None:
            context.mark_daily(attempt_key, True)
        context.mark_daily_action(f"optional_ad:{source}", DailyActionStatus.PENDING_CONFIRMATION,
                                  workflow_id="daily", step_id=source, target_id=entry.target_id)

    entered = context.actions.tap_resolved(entry, before_input=reserve)
    if not entered:
        outcome = StepOutcome.failure("广告入口点击结果未确认")
    else:
        outcome = AdStateMachine().run(context, spec)
    actual = max(0.0, (context.timing.clock.now() - started).total_seconds())
    context.mark_daily("optional_ad_effort_seconds", spent_before_search + actual)
    context.mark_daily_action(
        f"optional_ad:{source}",
        DailyActionStatus.CONFIRMED if outcome.status is WorkflowStatus.SUCCESS else DailyActionStatus.UNCERTAIN,
        workflow_id="daily", step_id=source,
        ad_status=outcome.status.value, elapsed_seconds=round(actual, 2),
    )
    context.emit("reward.effort.ad.finished", "额外广告耗时记录", outcome.message,
                 workflow_id="daily", step_id=source, status=outcome.status.value,
                 data={"elapsed_seconds": round(actual, 2), "daily_seconds": round(spent_before_search + actual, 2)})
    return StepOutcome(outcome.status, outcome.message,
                       {**outcome.outputs, "entry_confirmed": entered}, outcome.artifacts)
