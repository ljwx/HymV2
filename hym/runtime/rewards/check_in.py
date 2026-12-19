from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from hym.apps.specs import AppSpec, CheckInSpec, CheckInStageSpec
from hym.core.events import EventLevel
from hym.core.models import Observation, Point, SwipeGesture, SystemKey, WorkflowStatus
from hym.core.navigation import NavigationResult
from hym.core.targets import ResolveResult, TargetSpec
from hym.runtime.ads import AdStateMachine
from hym.runtime.check_in_state import CheckInExecution, CorrectionDecision
from hym.runtime.context import AppContext, DailyActionStatus
from hym.runtime.navigation_budget import navigation_operation
from hym.runtime.reward_policy import run_optional_ad
from hym.runtime.task_navigation import navigate_task_page
from hym.runtime.workflow import StepOutcome


def confirmation_grace_elapsed(context: AppContext) -> bool:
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


@dataclass(frozen=True, slots=True)
class CheckInTask:
    """执行可复用的多阶段签到；特殊签到可由 App 换成自己的任务。"""

    app_spec: AppSpec
    go_task_page: Callable[[AppContext], bool | NavigationResult]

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

            # 动态面板可能在 OCR 期间重排。写账本之前只复核原阶段，
            # 接受新位置、已完成或遮挡，绝不沿用失效坐标。
            if state[0] == "action" and state[1].recheck_before_submit:
                pending_stages = (state[1],)
                state = context.actions.wait_until(targets, match_state, timeout=0)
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
            moved = (context.actions.swipe(stage.swipe) if stage.swipe is not None
                     else context.actions.tap_resolved(resolved.target))
            if not moved:
                if stage.swipe is not None:
                    return StepOutcome.failure(f"签到阶段滑动失败: {stage.stage_id}")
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
                     or confirmation_grace_elapsed(context))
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
