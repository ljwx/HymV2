from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from hym.apps.specs import (
    AppSpec,
    BalanceAssetSpec,
    CheckInSpec,
    CheckInStageSpec,
    WithdrawalSpec,
)
from hym.core.events import EventLevel
from hym.core.navigation import NavigationResult
from hym.core.models import Observation, Point, SwipeGesture, SystemKey, WorkflowStatus
from hym.core.targets import ResolveResult, TargetSpec
from hym.runtime.ads import AdStateMachine
from hym.runtime.reward_policy import optional_ad_reason, run_optional_ad
from hym.runtime.context import AppContext, DailyActionStatus
from hym.runtime.workflow import StepOutcome
from hym.runtime.check_in_state import CheckInExecution, CorrectionDecision
from hym.runtime.task_navigation import navigate_task_page
from hym.runtime.navigation_budget import navigation_operation


TaskPageNavigator = Callable[[AppContext], bool]
HomeRecovery = Callable[[AppContext], None]


def _confirmation_grace_elapsed(context: AppContext) -> bool:
    record = context.daily_value("action:check_in")
    if not isinstance(record, dict) or not isinstance(record.get("updated_at"), str):
        return False
    try:
        last_update = datetime.fromisoformat(record["updated_at"])
        elapsed = (context.timing.clock.now() - last_update).total_seconds()
    except (ValueError, TypeError):
        return False
    # updated_at 不早于实际提交；连最近一次确认都已过宽限时才停止重复等待。
    return elapsed >= max(0.0, float(context.option("check_in_confirmation_grace_seconds", 60)))


def _collection_unconfirmed(
    context: AppContext, step_id: str, message: str, *, reason_code: str,
    event_type: str = "reward.optional.unavailable",
) -> StepOutcome:
    outputs = {"collection_state": "unconfirmed", "reason_code": reason_code}
    context.emit(
        event_type,
        "信息采集未确认",
        message,
        level=EventLevel.WARNING,
        workflow_id="daily",
        step_id=step_id,
        status="no_progress", data=outputs,
    )
    return StepOutcome(WorkflowStatus.NO_PROGRESS, message, outputs)


@dataclass(frozen=True, slots=True)
class CheckInTask:
    """执行可复用的多阶段签到；特殊签到可由 App 换成自己的任务。"""

    app_spec: AppSpec
    go_task_page: TaskPageNavigator

    def run(self, context: AppContext) -> StepOutcome:
        spec = self.app_spec.check_in
        cached = context.daily_value("check_in") is not None
        checkpoint = context.daily_action_status("check_in")
        revalidate = spec is not None and spec.revalidate_cached
        if cached and not revalidate:
            return StepOutcome(WorkflowStatus.ALREADY_DONE, "今天已经完成签到", {"reward_state": "confirmed"})
        if checkpoint is DailyActionStatus.CONFIRMED and not revalidate:
            context.mark_daily("check_in", True)
            return StepOutcome(
                WorkflowStatus.ALREADY_DONE,
                "签到检查点显示今天已经完成",
                {"reward_state": "confirmed"},
            )
        if spec is None:
            return StepOutcome(WorkflowStatus.SKIPPED, "当前应用没有签到流程",
                               {"reward_state": "not_applicable"})
        if checkpoint in {DailyActionStatus.PENDING_CONFIRMATION, DailyActionStatus.UNCERTAIN}:
            recorded = context.daily_value("action:check_in")
            details = recorded.get("details", {}) if isinstance(recorded, dict) else {}
            if any(
                not stage.commit_action and stage.stage_id == details.get("stage_id")
                and details.get("target_id") in {target.target_id for target in stage.action_targets}
                for stage in spec.stages
            ):
                # 修正规格曾把“打开面板”错记成提交的旧检查点，真实提交仍不重放。
                context.action_records.discard_non_submission(
                    "check_in", stage_id=details["stage_id"], target_id=details["target_id"],
                )
                checkpoint = DailyActionStatus.NOT_STARTED

        # 先迁移仅打开面板的旧记录；它并未提交，不应被提交确认冷却挡住。
        recorded = context.daily_value("action:check_in")
        retry_after = recorded.get("details", {}).get("confirmation_retry_after", 0) if isinstance(recorded, dict) else 0
        if (checkpoint is DailyActionStatus.UNCERTAIN and isinstance(retry_after, (int, float))
                and context.timing.clock.now().timestamp() < retry_after):
            return StepOutcome(
                WorkflowStatus.RETRYABLE_FAILURE, "签到结果尚未确认，确认冷却期间继续其他任务",
                {"reward_state": "unconfirmed", "confirmation_retry_after": retry_after},
            )
        navigation = navigate_task_page(context, self.go_task_page)
        if not navigation:
            return StepOutcome.navigation_failed(
                "签到时无法进入任务页", navigation, reward_state="unconfirmed",
            )

        if revalidate and (cached or checkpoint is DailyActionStatus.CONFIRMED):
            contrary = context.actions.wait_until(
                spec.not_done_targets,
                lambda observation: _resolve_first_in(context, spec.not_done_targets, observation)
                if observation is not None and observation.activity.package_name == self.app_spec.identity.package_name
                else None,
                timeout=0,
            )
            if contrary is not None:
                # 只在真实页面明确显示未签到时纠正旧缓存，不重放待确认的动作。
                record = context.action_records.read("check_in")
                details = {"reason": "页面未签到证据与旧完成状态冲突",
                           "previous_status": checkpoint.value,
                           "evidence_target_id": contrary[0].target_id}
                if record["submission_attempts"]:
                    if record["correction_attempts"]:
                        context.mark_daily_action(
                            "check_in", DailyActionStatus.UNCERTAIN,
                            workflow_id="daily", step_id="每日签到", **details,
                        )
                        return StepOutcome.unconfirmed("完成记录与当前页面冲突，补交额度已用，停止重复提交")
                    context.action_records.correct("check_in", **details)
                else:
                    context.mark_daily_action(
                        "check_in", DailyActionStatus.NOT_STARTED,
                        workflow_id="daily", step_id="每日签到", **details,
                    )
                checkpoint = DailyActionStatus.NOT_STARTED
                context.emit(
                    "reward.check_in.cache_invalidated", "纠正签到完成状态",
                    "页面明确显示尚未签到，撤销旧完成缓存",
                    workflow_id="daily", step_id="每日签到", status="corrected",
                )
            elif checkpoint is DailyActionStatus.CONFIRMED:
                recorded = context.daily_value("action:check_in")
                details = recorded.get("details", {}) if isinstance(recorded, dict) else {}
                if details.get("evidence") and details.get("evidence_target_id") in {
                    target.target_id for target in spec.success_targets
                }:
                    if not cached:
                        context.mark_daily("check_in", True)
                    return StepOutcome(WorkflowStatus.ALREADY_DONE, "已有明确签到完成凭据，当前未见未签到反证",
                                       {"reward_state": "confirmed"})

        if self.app_spec.ad is not None:
            for _ in range(spec.pre_ad_attempts):
                if context.actions.resolve_many(
                    self.app_spec.ad.start_markers,
                    include_screenshot=True,
                ) is None:
                    break
                AdStateMachine().run(context, self.app_spec.ad)
            if spec.pre_ad_attempts and not self.go_task_page(context):
                return StepOutcome.failure("签到前置广告结束后无法恢复任务页")
        return self._run_states(context, spec, checkpoint)

    @navigation_operation
    def _find_check_in_row(self, context, spec, *, action_max_y=1.0):
        """有限关闭干扰并查找任务行，不执行签到领取动作。"""
        popups = self.app_spec.navigation.task_intercepts
        targets = tuple(t for p in popups for t in (p.marker, p.close_target) if t is not None) + (
            self.app_spec.navigation.task_marker,
        ) + tuple(spec.success_targets) + tuple(spec.not_done_targets) + tuple(
            target for stage in spec.stages for target in (*stage.state_markers, *stage.action_targets)
        )
        max_swipes = min(3, max(0, int(context.option("check_in_search_swipes", 2))))
        swipes = dismissed = 0
        recovered_obstruction = False
        while True:
            observation = context.actions.observe_for(targets, include_screenshot=True)
            if observation is None or observation.activity.package_name != self.app_spec.identity.package_name:
                return False
            state = self._match_state(context, spec, spec.stages, observation, committed=False)
            if state is not None:
                kind, stage, _, resolved = state
                if kind == "intercept":
                    # 弹窗关闭后目标可能仍在屏外；继续同一次有界查找，
                    # 不把“发现关闭按钮”当成“已定位到签到行”。
                    if dismissed >= 3 or resolved.target is None or not context.actions.tap_resolved(resolved.target):
                        return False
                    context.emit("navigation.popup.dismissed", "弹窗处理完成",
                                 f"已处理弹窗: {resolved.target.target_id}",
                                 workflow_id="daily", step_id="每日签到", status="success")
                    dismissed += 1
                    context.timing.operation_delay()
                    continue
                if (kind != "action" or stage.commit_action or not stage.reopen_for_confirmation
                        or resolved.target.point.y <= action_max_y):
                    return True
            if state is None and any(
                popup.marker is not None and context.actions.resolve_in(popup.marker, observation).found
                for popup in popups
            ):
                # 已确认遮挡但暂时读不到关闭控件，不能把广告当任务列表滑动。
                # 复用导航的关闭/返回恢复，最多一次，仍共享当前查找的总预算。
                if recovered_obstruction or not self.go_task_page(context):
                    return False
                recovered_obstruction = True
                context.emit("reward.check_in.search.recovered", "恢复签到任务列表",
                             "签到查找遇到已知遮挡，复用任务页导航后重新确认任务行",
                             workflow_id="daily", step_id="每日签到", status="recovering")
                continue
            if state is None and _resolve_first_in(context, spec.not_done_targets, observation) is not None:
                # App 专属前置流程可能不属于通用提交 stage（例如快手的一分钟观看）。
                # 已有明确未签到入口时留给调用者处理，不能继续滚动把它划走。
                return True
            if swipes == 0 and not context.actions.resolve_in(
                self.app_spec.navigation.task_marker, observation,
            ).found:
                return False
            if swipes == max_swipes:
                return False
            # 已定位的入口只需小幅慢拖，避免惯性把这一行甩出屏幕。
            scrolled = (context.actions.swipe(SwipeGesture(Point(.50, .60), Point(.50, .42), .70))
                        if state is not None else context.actions.swipe_up())
            if not scrolled:
                return False
            swipes += 1
            context.emit(
                "reward.check_in.search.scrolled", "查找签到任务行",
                ("当前屏未见签到状态，滚动任务列表继续查找" if state is None
                 else "签到入口靠近遮挡区域，滚动后重新定位"),
                workflow_id="daily", step_id="每日签到", status="searching",
                data={"swipes": swipes, "max_swipes": max_swipes},
            )
            context.timing.operation_delay()

    def _run_states(
        self,
        context: AppContext,
        spec: CheckInSpec,
        checkpoint: DailyActionStatus,
    ) -> StepOutcome:
        """按当前页面动态选择阶段，结构失败后才补视觉观察。"""

        execution = CheckInExecution(context, spec.stages)
        popups = self.app_spec.navigation.task_intercepts
        popup_targets = tuple(
            target for popup in popups for target in (popup.marker, popup.close_target)
            if target is not None
        )
        last_observation = None
        submission_observations = []

        def match_state(observation):
            nonlocal last_observation
            last_observation = observation
            return self._match_state(context, spec, pending_stages, observation, committed=execution.committed)

        for _ in range(spec.max_transitions + 1):
            # 已提交后允许再次打开结果面板，实际提交阶段始终禁止重放。
            pending_stages = execution.pending_stages()
            targets = popup_targets + spec.rejection_targets + tuple(spec.not_done_targets) + tuple(spec.success_targets) + tuple(spec.passive_success_targets) + tuple(
                target
                for stage in pending_stages
                for target in (*stage.state_markers, *stage.action_targets)
            )
            state = context.actions.wait_until(
                targets,
                match_state,
                timeout=max(0.0, float(context.option("check_in_state_timeout_seconds", spec.state_timeout_seconds))),
            )
            if state is None:
                break

            kind, stage, target, resolved = state
            if kind == "rejected":
                return self._rejected(context, execution, target, resolved, last_observation)
            if kind == "not_done":
                decision = execution.observe_not_done(
                    last_observation.observation_id if last_observation else None,
                    evidence_target_id=target.target_id,
                    evidence=resolved.target.evidence if resolved.target else None,
                )
                if decision is CorrectionDecision.WAIT:
                    context.timing.operation_delay()
                    continue
                if decision is CorrectionDecision.STOP:
                    execution.defer_confirmation(
                        reason="补交额度已用，宽限期后仍连续显示今日未签到",
                        evidence_target_id=target.target_id,
                        evidence=resolved.target.evidence if resolved.target else None,
                    )
                    return StepOutcome(
                        WorkflowStatus.RETRYABLE_FAILURE, "签到补交后仍未完成，停止本次无效等待",
                        outputs={"reward_state": "unconfirmed"},
                        artifacts=self._capture_unrecognized(
                            context, last_observation, committed=execution.committed,
                            submission_observations=submission_observations,
                        ),
                    )
                context.emit(
                    "reward.check_in.pending_corrected", "纠正签到待确认状态",
                    "连续确认今日仍可签到，允许本日唯一一次补交",
                    workflow_id="daily", step_id="每日签到", status="corrected",
                )
                continue
            execution.not_done_observations.clear()
            if kind == "intercept":
                if resolved.target is None or not context.actions.tap_resolved(resolved.target):
                    return StepOutcome.failure("签到前干扰弹窗关闭失败")
                execution.intercept_dismissed()
                context.emit(
                    "navigation.popup.dismissed", "弹窗处理完成", f"已处理弹窗: {target.target_id}",
                    workflow_id="daily", step_id="每日签到", status="success",
                )
                context.timing.operation_delay()
                continue
            if kind == "success":
                return self._finish(
                    context,
                    spec,
                    execution.committed and checkpoint is not DailyActionStatus.CONFIRMED,
                    target.target_id,
                    evidence_kind="explicit_success",
                    resolved=resolved,
                )
            if kind == "passive_success":
                count = execution.observe_passive(target.target_id, last_observation.observation_id)
                if count < spec.passive_confirmation_observations:
                    context.emit(
                        "reward.check_in.passive_verifying",
                        "签到状态复核",
                        "发现被动签到状态，等待再次观察确认",
                        workflow_id="daily",
                        step_id="每日签到",
                        status="pending_confirmation",
                        data={
                            "evidence_target_id": target.target_id,
                            "observation_count": count,
                            "required_observations": spec.passive_confirmation_observations,
                        },
                    )
                    context.timing.operation_delay()
                    continue
                return self._finish(
                    context,
                    spec,
                    execution.committed and checkpoint is not DailyActionStatus.CONFIRMED,
                    target.target_id,
                    evidence_kind="stable_passive_state",
                    resolved=resolved,
                )
            if stage is None or resolved.target is None:
                break
            context.emit(
                "reward.check_in.stage.matched",
                "签到状态命中",
                f"当前签到阶段: {stage.stage_id}",
                workflow_id="daily",
                step_id="每日签到",
                status="matched",
                data={
                    "stage_id": stage.stage_id,
                    "target_id": target.target_id,
                    "strategy_id": resolved.target.strategy_id,
                    "evidence": resolved.target.evidence,
                },
            )
            if stage.commit_action and not execution.prepare_submission(stage, target):
                return StepOutcome.unconfirmed("每日动作账本不允许再次提交签到")
            if not context.actions.tap_resolved(resolved.target):
                if execution.committed:
                    context.mark_daily_action(
                        "check_in",
                        DailyActionStatus.UNCERTAIN,
                        workflow_id="daily",
                        step_id="每日签到",
                        stage_id=stage.stage_id,
                        reason="点击结果失败",
                    )
                return StepOutcome.failure(f"签到阶段点击失败: {stage.stage_id}")
            execution.stage_executed(stage)
            if stage.commit_action and spec.rejection_targets:
                # 只为声明了瞬时拒绝提示的提交读取一帧；仍保留原有慢设备稳定等待。
                immediate = context.actions.observe_for(
                    popup_targets + spec.rejection_targets + spec.not_done_targets + spec.success_targets,
                    include_screenshot=True,
                )
                if immediate is not None:
                    submission_observations.append(immediate)
                result = self._match_state(context, spec, (), immediate, committed=True)
                if result is not None and result[0] in {"rejected", "success"}:
                    kind, _, target, resolved = result
                    if kind == "rejected":
                        return self._rejected(context, execution, target, resolved, immediate)
                    return self._finish(
                        context, spec, checkpoint is not DailyActionStatus.CONFIRMED,
                        target.target_id, evidence_kind="explicit_success", resolved=resolved,
                    )
            if stage.wait_seconds is None:
                context.timing.operation_delay()
            else:
                context.timing.wait(stage.wait_seconds)
            if stage.ad_after_action and self.app_spec.ad is not None:
                # 广告的退出结果不代替签到凭据，随后仍重新等待真实签到状态。
                AdStateMachine().run(context, self.app_spec.ad)

        # 未知状态也是需要排查的签到结果；普通“跳过”不会触发失败阈值采集。
        # 复用最后一次实际判断的观察，避免事后重采到已变化的页面。
        artifacts = self._capture_unrecognized(
            context, last_observation, committed=execution.committed,
            submission_observations=submission_observations,
        )
        if execution.committed:
            execution.defer_confirmation(
                reason="状态流结束后未见成功信号",
            )
            return StepOutcome(
                WorkflowStatus.RETRYABLE_FAILURE, "签到动作已执行，但没有识别到完成状态",
                outputs={"reward_state": "unconfirmed"},
                artifacts=artifacts,
            )
        return StepOutcome.unconfirmed(
            "未识别到有效签到状态，不能确认今天是否完成", artifacts=artifacts,
        )

    @staticmethod
    def _capture_unrecognized(context, observation, *, committed, submission_observations=()):
        artifacts = ()
        if observation is not None:
            artifacts = context.diagnostics.capture(
                f"{context.app.app_id}-签到状态未识别",
                observation=observation,
                metadata=context.diagnostic_metadata(
                    "daily", "每日签到", "未识别到有效签到状态", 0,
                ),
            )
        # 仅在失败时保存已读过的提交后现场；最终帧可能已经错过瞬时提示。
        saved = {observation.observation_id} if observation is not None else set()
        for submitted in submission_observations:
            if submitted.observation_id in saved:
                continue
            saved.add(submitted.observation_id)
            artifacts += context.diagnostics.capture(
                f"{context.app.app_id}-签到提交后观察", observation=submitted,
                metadata={"phase": "post_submission", "observation_id": submitted.observation_id,
                          "note": "提交后实际读取的观察，未识别为成功或拒绝；不能推断请求结果"},
            )
        context.emit(
            "reward.check_in.unrecognized", "签到状态未识别",
            "没有取得签到完成凭据，保留最后一次判断现场",
            level=EventLevel.WARNING, workflow_id="daily", step_id="每日签到",
            status="uncertain", artifacts=artifacts,
            data={"committed": committed},
        )
        return artifacts

    @staticmethod
    def _rejected(context, execution, target, resolved, observation):
        evidence = resolved.target.evidence if resolved.target else None
        retry_after = execution.defer_confirmation(
            reason="应用明确拒绝签到请求", evidence_target_id=target.target_id, evidence=evidence,
        )
        outputs = {"reward_state": "unconfirmed", "reason_code": "request_rejected",
                   "confirmation_retry_after": retry_after, "evidence": evidence}
        artifacts = context.diagnostics.capture(
            f"{context.app.app_id}-签到请求被拒绝", observation=observation,
            metadata=context.diagnostic_metadata("daily", "每日签到", "应用明确拒绝签到请求", 0),
        )
        context.emit(
            "reward.check_in.rejected", "签到请求被拒绝", "应用提示繁忙，停止重复提交并继续其他任务",
            level=EventLevel.WARNING, workflow_id="daily", step_id="每日签到",
            status="uncertain", data=outputs, artifacts=artifacts,
        )
        return StepOutcome(WorkflowStatus.RETRYABLE_FAILURE, "应用拒绝签到请求，冷却后再确认",
                           outputs=outputs, artifacts=artifacts)

    def _match_state(
        self,
        context: AppContext,
        spec: CheckInSpec,
        stages: Sequence[CheckInStageSpec],
        observation: Observation | None,
        *,
        committed: bool,
    ) -> tuple[str, CheckInStageSpec | None, TargetSpec, ResolveResult] | None:
        if observation is None or observation.activity.package_name != self.app_spec.identity.package_name:
            return None
        if committed:
            rejection = _resolve_first_in(context, spec.rejection_targets, observation)
            if rejection is not None:
                return "rejected", None, rejection[0], rejection[1]
        popups = self.app_spec.navigation.task_intercepts
        obstructed = False
        for popup in popups:
            if popup.marker is None or not context.actions.resolve_in(popup.marker, observation).found:
                continue
            obstructed = True
            close = context.actions.resolve_in(popup.close_target, observation)
            if close.found:
                return "intercept", None, popup.close_target, close
        # 同一广告 Activity 可声明“残忍离开”和叉号两个关闭方式。
        # 第一条暂不可用时仍检查后续规则；全部缺失才保留遮挡，禁止点背景签到。
        if obstructed:
            return None
        popup_markers = tuple(popup.marker for popup in popups if popup.marker is not None)
        if (popup_markers and observation.screenshot is None and not observation.ocr_texts
                and context.actions.needs_screenshot(popup_markers)):
            # 不能点击画布遮罩后的原生签到控件；等待同轮视觉检查。
            return None
        not_done = _resolve_first_in(context, spec.not_done_targets, observation)
        if (committed and spec.retry_pending_once_if_not_done and not_done is not None
                and (context.daily_value("check_in_pending_retried") is None
                     or _confirmation_grace_elapsed(context))
                and observation.activity.package_name == self.app_spec.identity.package_name):
            return "not_done", None, not_done[0], not_done[1]
        success_targets = tuple(
            target
            for target in spec.success_targets
            if committed or not bool(target.metadata.get("requires_committed", False))
        )
        success = None if not_done else _resolve_first_in(context, success_targets, observation)
        if success is not None:
            return "success", None, success[0], success[1]
        for stage in stages:
            if stage.state_markers and _resolve_first_in(
                context,
                stage.state_markers,
                observation,
            ) is None:
                continue
            action = _resolve_first_in(context, stage.action_targets, observation)
            if action is not None:
                return "action", stage, action[0], action[1]
        passive = None if not_done else _resolve_first_in(context, spec.passive_success_targets, observation)
        if passive is not None:
            return "passive_success", None, passive[0], passive[1]
        return None

    def _finish(
        self,
        context: AppContext,
        spec: CheckInSpec,
        committed: bool,
        evidence_target_id: str,
        *,
        evidence_kind: str,
        resolved: ResolveResult | None = None,
    ) -> StepOutcome:
        context.mark_daily_action(
            "check_in",
            DailyActionStatus.CONFIRMED,
            workflow_id="daily",
            step_id="每日签到",
            evidence_target_id=evidence_target_id,
            evidence_kind=evidence_kind,
            evidence=resolved.target.evidence if resolved and resolved.target else None,
            strategy_id=resolved.target.strategy_id if resolved and resolved.target else None,
        )
        context.mark_daily("check_in", True)
        context.emit(
            "reward.check_in.recorded",
            "签到结果记录",
            "今日签到成功",
            workflow_id="daily",
            step_id="每日签到",
            status="success",
            data={
                "evidence_target_id": evidence_target_id,
                "evidence_kind": evidence_kind,
                "evidence": resolved.target.evidence if resolved and resolved.target else None,
                "strategy_id": resolved.target.strategy_id if resolved and resolved.target else None,
            },
        )
        if (spec.post_ad_target is not None and self.app_spec.ad is not None
                and bool(context.option("check_in_extra_ad_enabled", False))):
            if context.actions.exists(spec.post_ad_target, timeout=1.0):
                run_optional_ad(
                    context, self.app_spec.ad, "签到附加广告",
                    lambda: context.actions.tap_target(spec.post_ad_target, timeout=1.0),
                )
        if spec.close_with_back:
            context.actions.press(SystemKey.BACK)
        elif spec.close_target is not None:
            context.actions.tap_target(spec.close_target, timeout=1.0)
        if committed:
            return StepOutcome.success("签到完成", evidence_kind=evidence_kind, reward_state="confirmed")
        return StepOutcome(
            WorkflowStatus.ALREADY_DONE,
            "页面显示今天已经签到",
            {"evidence_kind": evidence_kind, "reward_state": "confirmed"},
        )


@dataclass(frozen=True, slots=True)
class BalanceTask:
    """记录单个 App 当天的余额证据。"""

    app_spec: AppSpec
    go_task_page: TaskPageNavigator

    def run(self, context: AppContext) -> StepOutcome:
        recorded = context.daily_value("balance")
        option = getattr(context, "option", lambda _key, default: default)
        record_each_run = bool(option("record_balance_each_run", False))
        if not record_each_run and _has_recorded_balance(recorded):
            return StepOutcome(WorkflowStatus.ALREADY_DONE, "今天已经记录过余额")
        spec = self.app_spec.balance
        if spec is None:
            return StepOutcome.skipped("当前应用没有余额流程")
        attempted = context.daily_value("balance_observation_attempted")
        attempt_count = _daily_attempt_count(attempted)
        max_attempts = max(1, int(option("balance_observation_attempts_per_day", 1)))
        if not record_each_run and attempt_count >= max_attempts:
            return StepOutcome.skipped("今日余额采集次数已达上限，尚无有效记录")
        navigation_failures = _daily_attempt_count(
            context.daily_value("balance_navigation_failed")
        )
        navigation_limit = max(1, int(option("balance_navigation_attempts_per_day", 3)))
        # 其他任务在本轮重新验收了任务页时，允许余额走正常导航复核。
        # 不清空累计失败；复核再次失败会写入失败结果，后续仍受上限约束。
        previous_navigation = context.step_progress("navigation.task").get("last_result")
        recovered = isinstance(previous_navigation, NavigationResult) and previous_navigation.reached
        if navigation_failures >= navigation_limit and not recovered:
            return StepOutcome.skipped("今日余额页面导航失败次数已达上限，保留采集额度")
        navigation = navigate_task_page(context, self.go_task_page)
        if not navigation:
            context.mark_daily("balance_navigation_failed", navigation_failures + 1)
            return StepOutcome.navigation_failed("记录余额时无法进入任务页", navigation)
        if not record_each_run:
            context.mark_daily("balance_observation_attempted", attempt_count + 1)
        if spec.enter_target is not None:
            if not context.actions.tap_target(spec.enter_target, timeout=2.0):
                return _collection_unconfirmed(context, "记录余额", "没有找到余额页面入口",
                                               reason_code="entry_not_found")
            if spec.enter_wait_seconds is None:
                context.wait_for_page()
            else:
                context.wait_for_page(spec.enter_wait_seconds)
        if spec.assets:
            return self._record_assets(context, spec.assets, spec.close_with_back, spec.page_marker)
        if spec.page_marker is not None and not context.actions.exists(
            spec.page_marker,
            timeout=3.0,
        ):
            return _collection_unconfirmed(
                context,
                "记录余额",
                "进入余额页面后没有找到页面标记",
                reason_code="page_not_recognized",
            )

        assert spec.balance_target is not None
        result = context.actions.resolve(spec.balance_target, timeout=3.0)
        if not result.found or result.target is None:
            return _collection_unconfirmed(context, "记录余额", "没有识别到余额区域",
                                           reason_code="fields_not_recognized")
        artifacts = ()
        value = result.target.evidence or ""
        if spec.screenshot_only or re.search(r"\d", value) is None:
            artifacts = context.diagnostics.capture(f"{self.app_spec.identity.app_id}-balance")
            if not artifacts:
                return StepOutcome.failure("余额需要截图留证，但未能保存证据")
            value = "页面截图"
        amount_minor = _amount_minor(value, spec.scale)
        balances = [] if amount_minor is None else [
            {
                "asset_key": spec.asset_key,
                "asset_label": spec.asset_label,
                "amount_minor": amount_minor,
                "scale": spec.scale,
                "unit": spec.unit,
            }
        ]
        data = {
            "business_date": context.business_date.isoformat(),
            "value": value,
            "balances": balances,
        }
        context.mark_daily(
            "balance",
            {**data, "artifacts": [artifact.uri for artifact in artifacts]},
        )
        context.emit(
            "reward.balance.recorded",
            "余额记录完成",
            f"今日余额已记录: {value}",
            workflow_id="daily",
            step_id="记录余额",
            status="success",
            data=data,
            artifacts=artifacts,
        )
        if spec.close_with_back:
            context.actions.press(SystemKey.BACK)
        return StepOutcome(
            WorkflowStatus.SUCCESS,
            "余额记录完成",
            {"value": value, "balances": balances},
            artifacts,
        )

    def _record_assets(
        self,
        context: AppContext,
        assets: tuple[BalanceAssetSpec, ...],
        close_with_back: bool,
        page_marker: TargetSpec | None = None,
    ) -> StepOutcome:
        targets = (*(asset.target for asset in assets), *((page_marker,) if page_marker else ()))
        observation = context.actions.observe_for(
            targets,
            include_screenshot=True,
        )
        if observation is None or observation.screenshot is None:
            return _collection_unconfirmed(context, "记录余额", "余额页面截图失败",
                                           reason_code="screenshot_unavailable")
        if page_marker is not None and not context.actions.resolve_in(page_marker, observation).found:
            last_observation = observation
            def ready(current):
                nonlocal last_observation
                if current.screenshot is not None:
                    last_observation = current
                return current if context.actions.resolve_in(page_marker, current).found else None
            observation = context.actions.wait_until(targets, ready, timeout=3.0)
            if observation is not None and observation.screenshot is None:
                observation = context.actions.observe_for(targets, include_screenshot=True)
                if observation is not None and observation.screenshot is not None:
                    last_observation = observation
            if (observation is None or observation.screenshot is None
                    or not context.actions.resolve_in(page_marker, observation).found):
                artifacts = ()
                if bool(getattr(context, "option", lambda _key, default: default)("record_balance_each_run", False)):
                    artifacts = context.diagnostics.capture(
                        f"{self.app_spec.identity.app_id}-余额页面未确认", observation=last_observation,
                        metadata={"reason_code": "page_not_recognized"},
                    )
                outcome = _collection_unconfirmed(
                    context, "记录余额", "进入余额页面后没有找到页面标记",
                    reason_code="page_not_recognized",
                )
                return StepOutcome(outcome.status, outcome.message, outcome.outputs, artifacts)

        def read_fields(current):
            values, field_evidence, missing = [], {}, []
            for asset in assets:
                result = context.actions.resolve_in(asset.target, current)
                evidence = result.target.evidence if result.found and result.target is not None else None
                amount_minor = _amount_minor(evidence, asset.scale)
                if amount_minor is None:
                    missing.append(asset.asset_label)
                    continue
                values.append({
                    "asset_key": asset.asset_key, "asset_label": asset.asset_label,
                    "amount_minor": amount_minor, "scale": asset.scale, "unit": asset.unit,
                })
                field_evidence[asset.asset_key] = {
                    "text": evidence, "strategy_id": result.target.strategy_id,
                }
            return values, field_evidence, missing

        values, field_evidence, missing = read_fields(observation)
        if missing:
            # 金额翻动动画可能暂时叠字；仅缺字段时复用控件等待，正常命中不多读。
            # 每次整帧重读全部字段，不能把不同帧的金币与现金拼成一次余额。
            last_observation = observation
            def fields_ready(current):
                nonlocal last_observation, values, field_evidence, missing
                if current.activity.package_name != self.app_spec.identity.package_name:
                    return False  # 已离开本 App，停止等待，不把另一页面金额记入余额。
                if (current.screenshot is None
                        or page_marker is not None and not context.actions.resolve_in(page_marker, current).found):
                    return None
                last_observation = current
                values, field_evidence, missing = read_fields(current)
                return current if not missing else None
            context.actions.wait_until(targets, fields_ready, timeout=3.0, visual_interval=.5)
            observation = last_observation
        data = {
            "business_date": context.business_date.isoformat(),
            "balances": values,
            "field_evidence": field_evidence,
        }
        artifacts = ()
        if bool(getattr(context, "option", lambda _key, default: default)("record_balance_each_run", False)):
            # 连续余额用于收益核对，保存实际读取帧，避免仅剩无法复查的 OCR 数字。
            # 复用已有观察，不额外请求手机截图。
            artifacts = context.diagnostics.capture(
                f"{self.app_spec.identity.app_id}-余额核对", observation=observation, metadata=data,
            )
        if missing:
            outcome = _collection_unconfirmed(
                context, "记录余额", f"没有识别到余额字段: {'、'.join(missing)}",
                reason_code="fields_not_recognized",
            )
            return StepOutcome(outcome.status, outcome.message, outcome.outputs, artifacts)
        context.mark_daily("balance", data)
        summary = "，".join(
            f"{item['asset_label']} {_format_minor(int(item['amount_minor']), int(item['scale']))}{item['unit']}"
            for item in values
        )
        context.emit(
            "reward.balance.recorded",
            "余额记录完成",
            f"今日余额已记录: {summary}",
            workflow_id="daily",
            step_id="记录余额",
            status="success",
            data=data,
            artifacts=artifacts,
        )
        if close_with_back:
            context.actions.press(SystemKey.BACK)
        return StepOutcome(WorkflowStatus.SUCCESS, "余额记录完成", {"balances": values}, artifacts)


def _has_recorded_balance(recorded: object) -> bool:
    if not isinstance(recorded, dict):
        return False
    value = recorded.get("value")
    if not isinstance(value, dict):
        return False
    return bool(value.get("balances") or value.get("value"))


def _daily_attempt_count(recorded: object) -> int:
    if not isinstance(recorded, dict):
        return 0
    value = recorded.get("value")
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return max(0, value)
    return 0


def _has_daily_boolean(recorded: object) -> bool:
    return (
        isinstance(recorded, dict)
        and isinstance(recorded.get("value"), bool)
    )


def _amount_minor(value: str | None, scale: int) -> int | None:
    if not value:
        return None
    match = re.search(r"[-+]?\s*\d[\d,]*(?:\.\d+)?", value)
    if match is None:
        return None
    try:
        amount = Decimal(match.group(0).replace(" ", "").replace(",", ""))
        factor = Decimal(10) ** scale
        return int((amount * factor).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except InvalidOperation:
        return None


def _format_minor(value: int, scale: int) -> str:
    if scale <= 0:
        return str(value)
    return f"{Decimal(value) / (Decimal(10) ** scale):.{scale}f}"


@dataclass(frozen=True, slots=True)
class WithdrawalTask:
    """低频读取提现页，记录余额、提现档位及页面声明的要求。"""

    app_spec: AppSpec
    go_task_page: TaskPageNavigator

    def run(self, context: AppContext) -> StepOutcome:
        spec = self.app_spec.withdrawal
        if spec is None:
            return StepOutcome.skipped("当前应用没有提现信息流程")
        if self._is_fresh(context, spec):
            return StepOutcome(WorkflowStatus.ALREADY_DONE, "提现信息仍在刷新周期内")
        decision = context.daily_value("withdrawal_refresh_decision")
        if _has_daily_boolean(decision):
            selected = decision["value"]
        else:
            probability = max(
                0.0,
                min(1.0, float(context.option("withdrawal_refresh_probability", 0.5))),
            )
            selected = context.random.random() < probability
            context.mark_daily("withdrawal_refresh_decision", selected)
        if not selected:
            return StepOutcome.skipped("今天未抽中提现信息更新")
        attempts = _daily_attempt_count(
            context.daily_value("withdrawal_observation_attempted")
        )
        max_attempts = max(
            1, int(context.option("withdrawal_observation_attempts_per_day", 2))
        )
        if attempts >= max_attempts:
            return StepOutcome.skipped("今日提现信息采集次数已达上限，尚无有效快照")
        if context.ocr is None:
            return self._unavailable(context, "提现信息需要 OCR，但当前没有可用 OCR 引擎",
                                     reason_code="ocr_unavailable")
        context.mark_daily("withdrawal_observation_attempted", attempts + 1)
        navigation = navigate_task_page(context, self.go_task_page)
        if not navigation:
            return StepOutcome.navigation_failed("更新提现信息时无法进入任务页", navigation)

        opened = 0
        for entry in spec.entry_sequence:
            if not context.actions.tap_target(entry, timeout=2.0):
                self._close(context, opened)
                return self._unavailable(context, f"没有找到提现页面入口: {entry.target_id}",
                                         reason_code="entry_not_found")
            opened += 1
            context.wait_for_page(
                context.sample_seconds(
                    "withdrawal_page_wait_seconds",
                    max(1.0, spec.page_wait_seconds * 0.6),
                    max(1.0, spec.page_wait_seconds * 1.4),
                    default_center=spec.page_wait_seconds,
                )
            )

        for popup in spec.dismiss_popups:
            if popup.marker is not None and not context.actions.exists(popup.marker, timeout=1.0):
                continue
            if context.actions.tap_target(popup.close_target, timeout=1.0):
                context.timing.operation_delay()
        observation = context.actions.observe(include_ui_tree=False, include_screenshot=True)
        if observation is None or observation.screenshot is None:
            self._close(context, spec.close_back_count)
            return self._unavailable(context, "提现页面截图失败", reason_code="screenshot_unavailable")
        try:
            texts = context.ocr.recognize(observation.screenshot)
        except Exception as error:
            self._close(context, spec.close_back_count)
            return self._unavailable(context, f"提现页面 OCR 失败: {error}", reason_code="ocr_failed")

        amount_pattern = spec.available_amount_pattern or _default_available_amount_pattern(
            spec.unit
        )
        available = _first_amount_in_region(
            texts,
            spec.available_region,
            spec.scale,
            pattern=amount_pattern,
        )
        tiers, notes = _withdrawal_details(
            texts,
            spec.details_region or spec.minimum_region,
            spec.available_region,
            available,
            spec.scale,
            spec.max_tiers,
        )
        minimum = spec.minimum_amount_minor
        if spec.minimum_region is not None:
            detected = _minimum_amount_in_region(texts, spec.minimum_region, spec.scale)
            if detected is not None:
                minimum = detected
        if tiers:
            minimum = min(item["amount_minor"] for item in tiers)
        if available is None:
            self._close(context, spec.close_back_count)
            return self._unavailable(context, "没有识别到可提现余额", reason_code="fields_not_recognized")

        eligible = minimum is not None and available >= minimum
        data = {
            "business_date": context.business_date.isoformat(),
            "available_amount_minor": available,
            "minimum_amount_minor": minimum,
            "scale": spec.scale,
            "unit": spec.unit,
            "eligible": eligible,
            "tiers": tiers,
            "notes": notes,
        }
        context.state.set(
            context.namespace,
            "withdrawal:last",
            {**data, "captured_at": context.timing.clock.now().isoformat()},
        )
        summary = f"可提现 {_format_minor(available, spec.scale)}{spec.unit}"
        if minimum is not None:
            summary += f"，门槛 {_format_minor(minimum, spec.scale)}{spec.unit}"
        if tiers:
            summary += f"，已识别 {len(tiers)} 个档位"
        context.emit(
            "reward.withdrawal.snapshot",
            "提现信息更新",
            summary,
            workflow_id="daily",
            step_id="更新提现信息",
            status="success",
            data=data,
        )
        self._close(context, spec.close_back_count)
        return StepOutcome.success("提现信息更新完成", **data)

    @staticmethod
    def _unavailable(context: AppContext, message: str, *, reason_code: str) -> StepOutcome:
        return _collection_unconfirmed(
            context, "更新提现信息", message, reason_code=reason_code,
            event_type="reward.withdrawal.unavailable",
        )

    @staticmethod
    def _is_fresh(context: AppContext, spec: WithdrawalSpec) -> bool:
        value = context.state.get(context.namespace, "withdrawal:last", {})
        if not isinstance(value, dict):
            return False
        try:
            captured_date = date.fromisoformat(str(value["business_date"]))
        except (KeyError, TypeError, ValueError):
            return False
        age = (context.business_date - captured_date).days
        return 0 <= age < spec.refresh_days and "tiers" in value and "notes" in value

    @staticmethod
    def _close(context: AppContext, count: int) -> None:
        for _ in range(count):
            context.actions.press(SystemKey.BACK)
            context.timing.operation_delay()


def _first_amount_in_region(
    texts,
    region,
    scale: int,
    *,
    pattern: str | None = None,
) -> int | None:
    items = sorted(
        (item for item in texts if _point_in_region(item.bounds.center, region)),
        key=lambda item: (item.bounds.top, item.bounds.left),
    )
    if pattern is None:
        return None
    matcher = re.compile(pattern)
    candidates = [_clean_ocr_text(item.text) for item in items]
    if len(candidates) > 1:
        candidates.append(" ".join(candidates))
    for candidate in candidates:
        match = matcher.search(candidate)
        if match is None:
            continue
        value = match.group(1) if match.lastindex else match.group(0)
        amount = _amount_minor(value, scale)
        if amount is not None:
            return amount
    return None


def _default_available_amount_pattern(unit: str) -> str:
    amount = r"(\d[\d,]*(?:\.\d+)?)"
    if unit:
        return rf"(?:可提现|现金余额|现金|余额)?\s*[¥￥]?\s*{amount}\s*{re.escape(unit)}"
    return rf"(?:可提现|现金余额|现金|余额)\s*[¥￥]?\s*{amount}"


def _minimum_amount_in_region(texts, region, scale: int) -> int | None:
    amounts = {
        amount
        for item in texts
        if _point_in_region(item.bounds.center, region)
        for amount in (_amount_minor(item.text, scale),)
        if amount is not None and amount >= 0
    }
    return min(amounts) if amounts else None


_TIER_AMOUNT = re.compile(r"(?:[¥￥]\s*)?(\d[\d,]*(?:\.\d+)?)\s*元")
_REQUIREMENT_WORDS = re.compile(
    r"需|须|满|连续|签到|天|次|新人|新用户|限|邀请|审核|到账|实名|银行卡|条件|要求"
)
_GENERIC_WITHDRAWAL_TEXT = re.compile(r"^(?:立即)?(?:去)?提现$|^选择$|^可提现$")


def _withdrawal_details(
    texts,
    region,
    available_region,
    available: int | None,
    scale: int,
    max_tiers: int,
) -> tuple[list[dict[str, object]], list[str]]:
    if region is None:
        return [], []
    items = sorted(
        (
            item
            for item in texts
            if _point_in_region(item.bounds.center, region)
            and not _point_in_region(item.bounds.center, available_region)
        ),
        key=lambda item: (item.bounds.top, item.bounds.left),
    )
    amount_items: list[tuple[object, int]] = []
    seen_amounts: set[int] = set()
    for item in items:
        match = _TIER_AMOUNT.search(_clean_ocr_text(item.text))
        amount = _amount_minor(match.group(1), scale) if match is not None else None
        if amount is None or amount < 0 or amount in seen_amounts:
            continue
        seen_amounts.add(amount)
        amount_items.append((item, amount))
    amount_items = sorted(amount_items, key=lambda pair: pair[1])[:max_tiers]

    assigned_ids: set[int] = set()
    tiers: list[dict[str, object]] = []
    amount_item_ids = {id(item) for item, _ in amount_items}
    for amount_item, amount in amount_items:
        requirement_parts: list[str] = []
        for item in items:
            if id(item) in amount_item_ids:
                continue
            text = _clean_ocr_text(item.text)
            if not text or _GENERIC_WITHDRAWAL_TEXT.fullmatch(text):
                continue
            center = item.bounds.center
            amount_center = amount_item.bounds.center
            nearest = min(
                amount_items,
                key=lambda pair: abs(pair[0].bounds.center.x - center.x),
            )[0]
            if nearest is not amount_item:
                continue
            if not amount_item.bounds.top - 0.03 <= center.y <= amount_item.bounds.bottom + 0.20:
                continue
            requirement_parts.append(text)
            assigned_ids.add(id(item))
        requirement = _join_detail_text(requirement_parts)
        tiers.append(
            {
                "amount_minor": amount,
                "balance_eligible": available is not None and available >= amount,
                "requirement": requirement,
            }
        )

    notes = []
    for item in items:
        if id(item) in amount_item_ids or id(item) in assigned_ids:
            continue
        text = _clean_ocr_text(item.text)
        if text and _REQUIREMENT_WORDS.search(text):
            notes.append(text)
    return tiers, _unique_texts(notes, limit=3)


def _clean_ocr_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()[:120]


def _join_detail_text(values: Sequence[str]) -> str:
    return " · ".join(_unique_texts(values, limit=3))[:240]


def _unique_texts(values: Sequence[str], *, limit: int) -> list[str]:
    result: list[str] = []
    for value in values:
        if value and value not in result:
            result.append(value)
        if len(result) >= limit:
            break
    return result


def _point_in_region(point, region) -> bool:
    return region.left <= point.x <= region.right and region.top <= point.y <= region.bottom


@dataclass(frozen=True, slots=True)
class DurationRewardTask:
    """领取当前 App 声明的时段奖励。"""

    app_spec: AppSpec
    go_task_page: TaskPageNavigator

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
            return StepOutcome.failure("已点击时段奖励，但没有识别到到账提示")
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
            if context.actions.exists(spec.ad_target, timeout=1.0):
                ad_outcome = run_optional_ad(
                    context, self.app_spec.ad, "时段奖励附加广告",
                    lambda: context.actions.tap_target(spec.ad_target, timeout=1.0),
                )
        if spec.close_target is not None:
            context.actions.tap_target(spec.close_target, timeout=1.0)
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
            return StepOutcome.success(
                "时段奖励已领取，附加广告未完整结束",
                ad_status=ad_outcome.status.value,
                ad_message=ad_outcome.message,
            )
        return StepOutcome.success("时段奖励领取完成")


@dataclass(frozen=True, slots=True)
class AdRewardTask:
    """执行独立广告奖励；失败只影响当前广告任务。"""

    app_spec: AppSpec
    go_task_page: TaskPageNavigator
    recover_home: HomeRecovery

    def run(self, context: AppContext) -> StepOutcome:
        if self.app_spec.ad is None or self.app_spec.ad_entry is None:
            return StepOutcome.skipped("当前应用没有广告奖励")
        total = context.sample_count("ad_task_count", 1, 3)
        completed = 0
        uncertain = 0
        failed = 0
        unavailable = 0
        attempted = 0
        for index in range(1, total + 1):
            reason = optional_ad_reason(context, self.app_spec.ad, "广告奖励")
            if reason is not None:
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
            outcome = run_optional_ad(
                context, self.app_spec.ad, "广告奖励",
                lambda: context.actions.tap_resolved(entry),
                evidence=entry.evidence, started_at=started_at,
            )
            if outcome.status is WorkflowStatus.SUCCESS:
                completed += 1
            elif outcome.status is WorkflowStatus.PARTIAL:
                uncertain += 1
            elif outcome.status is WorkflowStatus.SKIPPED:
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
        return StepOutcome(summary.status, summary.message,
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
            return StepOutcome.success("可用广告奖励领取完成", **outputs)
        if completed > 0 or uncertain > 0:
            return StepOutcome(
                WorkflowStatus.PARTIAL,
                "广告任务结果未能完全确认",
                outputs,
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


def _resolve_first_in(
    context: AppContext,
    targets: Sequence[TargetSpec],
    observation: Observation,
) -> tuple[TargetSpec, ResolveResult] | None:
    for target in targets:
        result = context.actions.resolve_in(target, observation)
        if result.found:
            return target, result
    return None
