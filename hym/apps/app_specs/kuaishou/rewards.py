"""快手极速版宝箱与已达标视频奖励。"""

from __future__ import annotations

from dataclasses import dataclass

from hym.apps.app_specs.common import IMAGE
from hym.apps.specs import AppSpec, DurationRewardSpec, PopupDismissSpec
from hym.apps.targets import (
    coordinate_locator,
    layout_locator,
    ocr_locator,
    regex_locator,
    region_text_target,
    target,
    text_locator,
)
from hym.core.models import Point, Rect, UiTreeSource, WorkflowStatus
from hym.core.targets import LocatorKind, LocatorSpec
from hym.runtime.context import AppContext
from hym.runtime.navigation import NavigationController
from hym.runtime.workflow import StepOutcome

from .check_in import _signin_receipt_popup


def _chest_choice_marker():
    return target(
        "快手宝箱奖励选择面板",
        text_locator("宝箱选择标题文本", "请选择宝箱奖励"),
        ocr_locator("宝箱选择标题OCR", "请选择宝箱奖励", mode="exact",
                    region=Rect(.12, .25, .88, .42), confidence=.4),
    )


def _chest_receipt_popup():
    return PopupDismissSpec(
        marker=target(
            "快手宝箱已到账结果弹窗",
            text_locator("开宝箱奖励已到账文本", "开宝箱奖励已到账"),
            ocr_locator("开宝箱到账标题局部OCR", "开宝箱奖励已到账", mode="exact",
                        region=Rect(.20, .27, .80, .32), confidence=.4, priority=79),
            ocr_locator("开宝箱奖励已到账OCR", "开宝箱奖励已到账", mode="exact",
                        region=Rect(.15, .22, .90, .35), confidence=.4),
        ),
        close_target=target(
            "快手关闭宝箱已到账结果",
            layout_locator("宝箱结果关闭结构", IMAGE, position=(.917, .195),
                           size=(.071, .031), position_tolerance=.025, size_tolerance=.6),
            ocr_locator("宝箱结果关闭OCR", r"[×Xx✕✖]", mode="regex",
                        region=Rect(.85, .15, .97, .25), confidence=.3),
            # 两台画布关闭圆钮的共同可点击区域；仅在到账标题已确认后使用。
            coordinate_locator("宝箱结果关闭坐标", Point(.917, .195)),
        ),
    )


def duration_reward_spec(tree_source: UiTreeSource) -> DurationRewardSpec:
    # 任务页右下角宝箱领取后原位变成倒计时，不会稳定出现到账弹窗。
    # 新版浮动宝箱也会移到上半部；只认其明确领取提示及回执，不用坐标兜底。
    return DurationRewardSpec(
        reward_target=target(
            "快手任务页右下角宝箱",
            regex_locator(
                "右下角宝箱可领取描述",
                r"^(?:点可领|点击领)\s*\d+(?:\s*金币)?$",
                region=Rect(0.70, 0.70, 1.0, 1.0),
            ),
            LocatorSpec(
                "宝箱领取提示上方图标OCR", LocatorKind.ANCHOR_OFFSET,
                r"^点击领\s*\d+(?:\s*金币)?$", priority=19,
                region=Rect(.70, .70, 1, 1), min_confidence=.65,
                options={"anchor_kind": LocatorKind.OCR_TEXT.value,
                         "anchor_options": {"mode": "regex"},
                         "offset_x": 0, "offset_y": -.04},
            ),
            ocr_locator(
                "右下角宝箱可领取OCR",
                # 新版“点击领”只是一行提示，实际点击其上方宝箱图标。
                r"^点可领\s*\d+(?:\s*金币)?$",
                mode="regex",
                region=Rect(0.70, 0.70, 1.0, 1.0),
                confidence=0.45,
                priority=20,
            ),
            regex_locator(
                "上半部浮动宝箱可领取描述", r"^(?:点可领|点击领)\s*\d+(?:\s*金币)?$",
                region=Rect(.72, .35, 1, .50),
            ),
            LocatorSpec(
                "上半部宝箱领取提示上方图标OCR", LocatorKind.ANCHOR_OFFSET,
                r"^点击领\s*\d+(?:\s*金币)?$", priority=19,
                region=Rect(.72, .35, 1, .50), min_confidence=.65,
                options={"anchor_kind": LocatorKind.OCR_TEXT.value,
                         "anchor_options": {"mode": "regex"},
                         "offset_x": 0, "offset_y": -.04},
            ),
            metadata={"ui_tree_source": tree_source},
        ),
        success_target=target(
            "快手宝箱进入冷却",
            regex_locator(
                "右下角宝箱倒计时结构",
                r"^\d{1,2}[:：]\d{2}\s*(?:领)?\s*\d+(?:\s*金币)?$",
                region=Rect(0.70, 0.70, 1.0, 1.0),
            ),
            ocr_locator(
                "右下角宝箱倒计时OCR",
                r"^\d{1,2}[:：]\d{2}\s*(?:领)?\s*\d+(?:\s*金币)?$",
                mode="regex",
                region=Rect(0.70, 0.70, 1.0, 1.0),
                confidence=0.45,
                priority=20,
            ),
            regex_locator(
                "上半部浮动宝箱倒计时结构",
                r"^\d{1,2}[:：]\d{2}\s*(?:领)?\s*\d+(?:\s*金币)?$",
                region=Rect(.72, .35, 1, .50),
            ),
            ocr_locator(
                "上半部浮动宝箱倒计时OCR",
                r"^\d{1,2}[:：]\d{2}\s*(?:领)?\s*\d+(?:\s*金币)?$",
                mode="regex", region=Rect(.72, .35, 1, .50), confidence=.45, priority=20,
            ),
            *_chest_receipt_popup().marker.locators,
            metadata={"ui_tree_source": tree_source},
        ),
        result_wait_seconds=3.0,
    )


@dataclass(frozen=True, slots=True)
class KuaishouPendingWatchRewardTask:
    """部分进度也可领；只有待领取文案与按钮同在才提交一次。"""

    navigation: NavigationController

    def run(self, context: AppContext) -> StepOutcome:
        if not self.navigation.go_task_page(context):
            return StepOutcome.failure("领取快手已获得金币时无法进入任务页")
        pending = region_text_target(
            "快手看视频待领取金币", r"\d+金币待领取", Rect(.04, .38, .74, .49),
            strategy="待领取金币", confidence=.4, mode="regex",
        )
        if not context.actions.exists(pending, timeout=0):
            return StepOutcome.skipped("当前没有可领取的快手看视频金币")
        progress = context.step_progress("kuaishou.pending_watch_reward")
        if progress.get("submitted") and not progress.get("confirmed"):
            return StepOutcome.unconfirmed("本轮已提交看视频金币领取，不重复点击")
        claim = region_text_target(
            "快手看视频金币领取按钮", "领金币", Rect(.73, .38, .97, .49),
            strategy="领金币按钮", confidence=.4,
        )
        if not context.actions.tap_target(claim, timeout=1):
            return StepOutcome.skipped("待领取金币按钮当前不可用")
        progress["submitted"] = True
        progress["confirmed"] = False
        receipt = region_text_target(
            "快手看视频金币领取回执", "任务完成奖励", Rect(.15, .28, .85, .38),
            strategy="任务完成奖励", confidence=.4,
        )
        if not context.actions.exists(receipt, timeout=8):
            return StepOutcome.unconfirmed("已提交快手看视频金币领取，未取得完成回执")
        progress["confirmed"] = True
        close = region_text_target(
            "快手关闭看视频领取回执", "继续赚钱", Rect(.20, .61, .80, .74),
            strategy="继续赚钱", confidence=.4,
        )
        context.actions.tap_target(close, timeout=1)
        context.record_reward("kuaishou_watch_reward", "快手看视频金币已取得领取回执，到账可能延迟",
                              workflow_id="daily", step_id="领取看视频金币",
                              evidence_target_id=receipt.target_id)
        return StepOutcome.confirmed("快手看视频金币领取完成，应用提示到账可能延迟",
                                     evidence_target_id=receipt.target_id)


@dataclass(frozen=True, slots=True)
class KuaishouChestRewardTask:
    """旧版宝箱直接冷却；新版先领无广告奖励，再等待真实冷却回执。"""

    spec: AppSpec
    navigation: NavigationController

    def run(self, context: AppContext) -> StepOutcome:
        chest = self.spec.duration_reward
        if chest is None or chest.success_target is None:
            return StepOutcome.skipped("当前版本没有宝箱规格")
        if not self.navigation.go_task_page(context):
            return StepOutcome.failure("领取快手宝箱时无法进入任务页")
        # 前后两个领奖步骤共享本轮状态；未知结果不能被下一步骤当成新请求。
        progress = context.step_progress("kuaishou.chest")
        choice = _chest_choice_marker()
        # 通用任务导航保留签到结果供签到核验；宝箱不能穿透这个保留层。
        popups = (_signin_receipt_popup(), *(
            popup for popup in self.spec.navigation.task_intercepts if popup.marker is not None
        ))
        expected = (choice, chest.success_target)
        last_observation = None
        def wait_state(timeout, *, closing=None):
            def evaluate(observation):
                nonlocal last_observation
                last_observation = observation
                if observation.activity.package_name != self.spec.identity.package_name:
                    return None
                close = self.navigation.find_popup_close_in(context, popups, observation)
                if close is not None:
                    if close.target_id == closing:
                        return None  # 关闭动作已经发出，等待旧遮罩消失，不能再点一次。
                    return "popup", close
                if (observation.screenshot is None and not observation.ocr_texts
                        and context.actions.needs_screenshot(tuple(p.marker for p in popups))):
                    return None
                for goal in expected:
                    resolved = context.actions.resolve_in(goal, observation)
                    if resolved.found:
                        return goal.target_id, resolved.target
                if closing and context.actions.resolve_in(self.spec.navigation.task_marker, observation).found:
                    return "task_ready", None
                return None
            return context.actions.wait_until(
                (*expected, *(p.marker for p in popups), *(p.close_target for p in popups),
                 self.spec.navigation.task_marker),
                evaluate, timeout=timeout,
            )
        def unconfirmed(message):
            artifacts = () if last_observation is None else context.diagnostics.capture(
                "kuaishou-宝箱领取未确认", observation=last_observation,
                metadata=context.diagnostic_metadata("daily", "领取时段奖励", message, 0),
            )
            return StepOutcome(WorkflowStatus.RETRYABLE_FAILURE, message, artifacts=artifacts)
        # 推广可能在导航验收后才出现；只有确认并关闭了干扰才允许补点一次。
        # 每次补点前先重新检查选择面板/冷却，不能重放已经领取的宝箱。
        result = wait_state(0)
        submitted = bool(progress.get("entry_submitted") or progress.get("direct_submitted"))
        retry_after_obstruction = False
        for _ in range(2):
            if result is not None and result[0] == "popup":
                if not context.actions.tap_resolved(result[1]):
                    return StepOutcome.failure("快手宝箱被推广遮挡，关闭失败")
                self.navigation.emit_popup_dismissed(context, result[1].target_id)
                result = wait_state(4, closing=result[1].target_id)
                if result is None:
                    return unconfirmed("关闭宝箱推广后未确认页面恢复，停止重复点击")
                if result[0] == "task_ready":
                    result = None
                    retry_after_obstruction = not progress.get("direct_submitted")
            if result is not None:
                break
            if submitted and not retry_after_obstruction:
                return StepOutcome.unconfirmed("本轮宝箱点击已提交但未确认，不重复点击")
            retry_after_obstruction = False
            if not context.actions.tap_target(chest.reward_target, timeout=2):
                return StepOutcome.skipped("当前没有可领取的快手宝箱")
            submitted = True
            progress["entry_submitted"] = True
            result = wait_state(8)
            if result is None:
                return unconfirmed("点击宝箱后没有识别到选择面板或冷却回执")
            if result[0] != "popup":
                break
        if result is None or result[0] == "popup":
            return unconfirmed("快手宝箱仍被推广遮挡，停止重复点击")
        choose_direct = result[0] == choice.target_id
        if not choose_direct and not submitted:
            return StepOutcome.skipped("快手宝箱仍在冷却，当前没有新领取")
        if choose_direct:
            if progress.get("direct_submitted"):
                return StepOutcome.unconfirmed("本轮宝箱直接领取已提交，等待回执，不重复领取")
            direct = region_text_target(
                "快手宝箱直接领取", "直接领", Rect(.08, .50, .49, .80),
                strategy="宝箱直接领", confidence=.4,
            )
            resolved = context.actions.resolve(direct, timeout=2)
            if not resolved.found:
                return StepOutcome.failure("已识别宝箱选择面板，但没有找到直接领按钮")
            progress["direct_submitted"] = True
            if not context.actions.tap_resolved(resolved.target):
                return StepOutcome.failure("宝箱直接领取点击未确认，不重复提交")
            def cooldown(observation):
                nonlocal last_observation
                last_observation = observation
                return True if context.actions.resolve_in(chest.success_target, observation).found else None
            if not context.actions.wait_until((chest.success_target,), cooldown, timeout=8):
                return unconfirmed("已直接领取宝箱，但冷却回执尚未确认")
        context.clear_step_progress("kuaishou.chest")
        context.record_reward("kuaishou_chest", "快手宝箱直接奖励已确认",
                              workflow_id="daily", step_id="领取时段奖励",
                              evidence_target_id=chest.success_target.target_id)
        popup = _chest_receipt_popup()
        observation = context.actions.wait_until(
            (popup.marker,),
            lambda current: current if context.actions.resolve_in(popup.marker, current).found else None,
            timeout=0,
        )
        if observation is not None:
            closed = self.navigation.dismiss_popup_in(context, (popup,), observation)
            if closed:
                self.navigation.emit_popup_dismissed(context, closed)
        return StepOutcome.confirmed("快手宝箱直接奖励领取完成", evidence_target_id=chest.success_target.target_id)
