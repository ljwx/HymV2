from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from hym.apps.specs import AppSpec
from hym.core.events import EventLevel
from hym.core.models import WorkflowStatus
from hym.core.navigation import NavigationResult
from hym.runtime.context import AppContext
from hym.runtime.reward_policy import optional_ad_reason, run_optional_ad
from hym.runtime.task_navigation import navigate_task_page
from hym.runtime.workflow import StepOutcome


@dataclass(frozen=True, slots=True)
class DurationRewardTask:
    """领取当前 App 声明的时段奖励。"""

    app_spec: AppSpec
    go_task_page: Callable[[AppContext], bool | NavigationResult]

    def run(self, context: AppContext) -> StepOutcome:
        spec = self.app_spec.duration_reward
        if spec is None:
            return StepOutcome.skipped("当前应用没有时段奖励")
        navigation = navigate_task_page(context, self.go_task_page)
        if not navigation:
            return StepOutcome.navigation_failed("领取时段奖励时无法进入任务页", navigation)
        if not context.actions.tap_target(spec.reward_target, timeout=2.0):
            return StepOutcome.skipped("当前没有可领取的时段奖励")
        if spec.result_wait_seconds is None:
            context.timing.operation_delay()
        else:
            context.timing.wait(spec.result_wait_seconds)
        if spec.success_target is not None and not context.actions.exists(
            spec.success_target,
            timeout=5.0,
        ):
            # 结果识别失败也要清理弹窗，避免遮挡后续独立任务。
            if spec.close_target is not None:
                context.actions.tap_target(spec.close_target, timeout=1.0)
            return StepOutcome(WorkflowStatus.RETRYABLE_FAILURE, "已点击时段奖励，但没有识别到到账提示",
                               {"reward_state": "unconfirmed"})
        if spec.success_target is not None:
            context.record_reward(
                "duration_reward",
                "时段奖励已确认到账",
                workflow_id="daily",
                step_id="领取时段奖励",
                evidence_target_id=spec.success_target.target_id,
            )
        ad_outcome: StepOutcome | None = None
        if (spec.ad_target is not None and self.app_spec.ad is not None
                and bool(context.option("duration_extra_ad_enabled", False))):
            entry = context.actions.resolve(spec.ad_target, timeout=1.0)
            if entry.found and entry.target is not None:
                ad_outcome = run_optional_ad(context, self.app_spec.ad, "时段奖励附加广告", entry.target)
        if spec.close_target is not None:
            context.actions.tap_target(spec.close_target, timeout=1.0)
        outputs = {}
        if ad_outcome is not None and ad_outcome.status not in {WorkflowStatus.SUCCESS, WorkflowStatus.SKIPPED}:
            context.emit(
                "reward.duration.extra_ad.unavailable",
                "附加广告暂不可用",
                ad_outcome.message,
                level=EventLevel.WARNING,
                workflow_id="daily",
                step_id="领取时段奖励",
                status="skipped",
            )
            outputs = {"ad_status": ad_outcome.status.value, "ad_message": ad_outcome.message}
        if spec.success_target is None:
            return StepOutcome.submitted("已提交时段奖励领取，到账未核实", **outputs)
        message = "时段奖励已领取，附加广告未完整结束" if outputs else "时段奖励领取完成"
        return StepOutcome.confirmed(message, evidence_target_id=spec.success_target.target_id, **outputs)


@dataclass(frozen=True, slots=True)
class AdRewardTask:
    """执行独立广告奖励；失败只影响当前广告任务。"""

    app_spec: AppSpec
    go_task_page: Callable[[AppContext], bool | NavigationResult]
    recover_home: Callable[[AppContext], None]

    def run(self, context: AppContext) -> StepOutcome:
        if self.app_spec.ad is None or self.app_spec.ad_entry is None:
            return StepOutcome.skipped("当前应用没有广告奖励")
        total = context.sample_count("ad_task_count", 1, 3)
        completed = 0
        uncertain = 0
        failed = 0
        unavailable = 0
        skip_reason = None
        attempted = 0
        for index in range(1, total + 1):
            reason = optional_ad_reason(context, self.app_spec.ad, "广告奖励")
            if reason is not None:
                skip_reason = reason
                self._emit_finished(context, index, total, reason, "skipped")
                break
            started_at = context.timing.clock.now()
            attempted += 1
            context.emit(
                "reward.ad.item.started",
                "广告任务开始",
                f"开始执行第 {index}/{total} 个广告任务",
                workflow_id="daily",
                step_id="广告奖励",
                status="running",
                data={"index": index, "total": total},
            )
            if not navigate_task_page(context, self.go_task_page):
                self._record_search_time(context, started_at)
                failed += 1
                self._emit_finished(context, index, total, "无法进入任务页", "failed")
                break
            entry = None
            search_swipes = int(context.option("ad_entry_search_swipes", 2))
            for attempt in range(search_swipes + 1):
                resolved = context.actions.resolve(self.app_spec.ad_entry, timeout=1.0)
                if resolved.found and resolved.target is not None:
                    entry = resolved.target
                    break
                if attempt >= search_swipes:
                    break
                context.actions.swipe_up()
                context.timing.operation_delay()
            if entry is None:
                self._record_search_time(context, started_at)
                unavailable += 1
                self._emit_finished(context, index, total, "没有找到入口", "skipped")
                # 同一轮入口缺失不重新导航、滑动和搜索多次。
                break
            outcome = run_optional_ad(context, self.app_spec.ad, "广告奖励", entry, started_at=started_at)
            if outcome.status is WorkflowStatus.SUCCESS:
                completed += 1
            elif outcome.status is WorkflowStatus.PARTIAL:
                uncertain += 1
            elif outcome.status is WorkflowStatus.SKIPPED:
                skip_reason = outcome.message
                unavailable += 1
            else:
                failed += 1
                self.recover_home(context)
            context.emit(
                "reward.ad.item.finished",
                "广告任务结束",
                f"第 {index}/{total} 个广告任务执行结果: {outcome.message}",
                level=(
                    EventLevel.INFO
                    if outcome.status is WorkflowStatus.SUCCESS
                    else EventLevel.WARNING
                ),
                workflow_id="daily",
                step_id="广告奖励",
                status=outcome.status.value,
                data={"index": index, "total": total, "result": outcome.status.value},
            )
            if outcome.status is not WorkflowStatus.SUCCESS:
                break
        summary = self._summarize(completed, uncertain, failed, total, unavailable=unavailable)
        message = skip_reason if skip_reason and summary.status is WorkflowStatus.SKIPPED else summary.message
        return StepOutcome(summary.status, message,
                           {**summary.outputs, "attempted": attempted, "not_attempted": total - attempted})

    @staticmethod
    def _record_search_time(context: AppContext, started_at) -> None:
        cached = context.daily_value("optional_ad_effort_seconds")
        spent = float(cached["value"]) if cached is not None else 0.0
        elapsed = max(0.0, (context.timing.clock.now() - started_at).total_seconds())
        context.mark_daily("optional_ad_effort_seconds", spent + elapsed)

    @staticmethod
    def _summarize(completed: int, uncertain: int, failed: int, total: int, *, unavailable: int = 0) -> StepOutcome:
        outputs = {
            "completed": completed,
            "uncertain": uncertain,
            "failed": failed,
            "total": total,
            "unavailable": unavailable,
        }
        if completed > 0 and not uncertain and not failed:
            return StepOutcome.success("可用广告奖励领取完成", reward_state="confirmed", **outputs)
        if completed > 0 or uncertain > 0:
            return StepOutcome(
                WorkflowStatus.PARTIAL,
                "广告任务结果未能完全确认",
                {**outputs, "reward_state": "unconfirmed"},
            )
        if failed > 0:
            return StepOutcome(WorkflowStatus.RETRYABLE_FAILURE, "广告任务未能完成", outputs)
        return StepOutcome(WorkflowStatus.SKIPPED, "当前没有可领取的广告奖励", outputs)

    @staticmethod
    def _emit_finished(
        context: AppContext,
        index: int,
        total: int,
        reason: str,
        status: str,
    ) -> None:
        context.emit(
            "reward.ad.item.finished",
            "广告任务结束",
            f"第 {index}/{total} 个广告任务{reason}",
            level=EventLevel.WARNING,
            workflow_id="daily",
            step_id="广告奖励",
            status=status,
            data={"index": index, "total": total},
        )
