"""快手极速版签到阶段与回执复核。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta

from hym.apps.app_specs.common import IMAGE, text_target
from hym.apps.specs import CheckInSpec, CheckInStageSpec, PopupDismissSpec
from hym.apps.targets import (
    coordinate_locator,
    image_locator,
    layout_locator,
    ocr_locator,
    regex_locator,
    region_text_target,
    target,
    text_locator,
)
from hym.core.models import Point, Rect, UiTreeSource, WorkflowStatus
from hym.core.targets import LocatorKind, LocatorSpec
from hym.runtime.ads import AdStateMachine
from hym.runtime.context import DailyActionStatus
from hym.runtime.rewards import CheckInTask
from hym.runtime.workflow import StepOutcome


def _video_signin_entry(*, task_row=True):
    return target(
        "快手看视频前置签到",
        regex_locator("看视频签到文字描述", r"^看视频\s*[12]\s*分钟签到$"),
        ocr_locator(
            "看视频签到OCR", r"^看视频\s*[12]\s*分钟签到$", mode="regex",
            region=Rect(0.12, 0.60, 0.88, 0.82), confidence=0.5,
        ),
        # 新版任务行用明确的今日领取前置说明；仅从该说明定位同行右侧按钮，
        # 不将其他活动或签到后的通用“去看视频”当作前置签到。
        *(LocatorSpec(
            f"签到任务行观看入口{kind.value}", LocatorKind.ANCHOR_OFFSET,
            r"^看视频\s*[12]\s*分钟领取今天奖励$",
            region=Rect(.30, .20, .78, .90), min_confidence=.65,
            options={"anchor_kind": kind.value, "anchor_options": {"mode": "regex"},
                     "offset_x": .32, "offset_y": -.014},
        ) for kind in (LocatorKind.UI_REGEX, LocatorKind.OCR_TEXT) if task_row),
        metadata={"ui_tree_source": UiTreeSource.APPLICATION},
    )


def _video_signin_countdown():
    region = Rect(0.76, 0.35, 1.0, 0.70)
    return target(
        "快手签到观看倒计时",
        regex_locator("签到观看倒计时文字", r"\b[0-2]?\d:[0-5]\d\b", region=region),
        ocr_locator("签到观看倒计时OCR", r"\b[0-2]?\d[:：][0-5]\d\b", mode="regex",
                    region=region, confidence=0.5),
    )


def _video_signin_finished():
    region = Rect(0.76, 0.35, 1.0, 0.70)
    return target(
        "快手签到观看已完成",
        text_locator("签到浮标已完成", "已完成", region=region),
        ocr_locator("签到浮标已完成OCR", "已完成", mode="exact", region=region, confidence=0.5),
    )


def _signin_success():
    return target(
        "快手签到成功",
        regex_locator("今日签到完成文本", r"^(?:今日已签到|今天已签到|签到成功|今日签到成功)(?:$|[，,！!])"),
        text_locator("旧版签到状态", "明日签到可领", priority=23),
        ocr_locator(
            "今日签到完成OCR", r"^(?:今日已签到|今天已签到|签到成功|今日签到成功|明日签到可领)(?:$|[，,！!])",
            mode="regex", region=Rect(0.0, 0.15, 1.0, 0.85), confidence=0.4,
        ),
        required=True, metadata={"ui_tree_source": UiTreeSource.APPLICATION},
    )


def _signin_close_icon():
    # 紧凑结果面板的叉号在 y=.174，文字识别常为空。限定右上角，避开下方宝箱。
    return image_locator("签到结果紧凑叉号", "kuaishou/signin_close_bkl.png",
                         region=Rect(.87, .14, .98, .21), confidence=.93, priority=69)


def _signin_receipt_popup():
    """签到凭据交给签到任务；领取其他奖励前才清理这个结果层。"""
    return PopupDismissSpec(
        marker=target(
            "快手签到结果弹层",
            text_locator("签到结果明日文案", "明日签到可领", region=Rect(.20, .28, .80, .44)),
            ocr_locator("签到结果明日文案OCR", "明日签到可领", mode="exact",
                        region=Rect(.20, .28, .80, .44), confidence=.65),
        ),
        close_target=target(
            "快手关闭签到结果",
            _signin_close_icon(),
            layout_locator("签到结果关闭结构", IMAGE, position=(.92, .195),
                           size=(.071, .031), position_tolerance=.025, size_tolerance=.6),
            ocr_locator("签到结果关闭局部OCR", r"^[×Xx✕✖]$", mode="regex",
                        region=Rect(.90, .185, .95, .205), confidence=.3),
            # 只在明日领取文案确认结果弹层存在时使用。
            coordinate_locator("签到结果右上关闭", Point(.929, .195)),
        ),
    )


def check_in_spec(tree_source: UiTreeSource) -> CheckInSpec:
    task_close = target(
        "快手任务弹窗关闭",
        _signin_close_icon(),
        image_locator("任务页关闭图片", "kuaishou/task_tab_page_close_icon.png"),
        layout_locator("任务页关闭结构", IMAGE, position=(0.92, 0.1921), size=(0.0708, 0.0314)),
        ocr_locator("签到结果关闭局部OCR", r"^[×Xx✕✖]$", mode="regex",
                    region=Rect(.90, .185, .95, .205), confidence=.3),
        metadata={"ui_tree_source": tree_source},
    )
    # 每天一次；新入口新增 stage，同一入口换 ID 则在原 target 中追加 locator
    # 365 天打卡活动没有列入这里，避免误当作每日签到
    return CheckInSpec(
        stages=(
            CheckInStageSpec(
                "领取签到奖励",
                (
                    target(
                        "快手立即签到",
                        text_locator("签到按钮文本", "立即签到"),
                        ocr_locator(
                            "签到弹窗完整按钮OCR",
                            "立即签到",
                            mode="exact",
                            # 居中按钮跨过屏幕中线，左右半屏会分别截成“立即”和“签到”。
                            region=Rect(0.20, 0.55, 0.80, 0.85),
                            confidence=0.65,
                            priority=79,
                        ),
                        ocr_locator(
                            "签到按钮OCR",
                            "立即签到",
                            mode="exact",
                            region=Rect(0.5, 0.10, 1.0, 0.75),
                            confidence=0.65,
                        ),
                        ocr_locator(
                            "签到弹窗按钮OCR",
                            "立即签到",
                            mode="exact",
                            region=Rect(0.0, 0.55, 0.50, 0.85),
                            confidence=0.65,
                            priority=81,
                        ),
                        image_locator("旧版签到图片", "kuaishou/check_in_icon.png", priority=90),
                        metadata={"ui_tree_source": tree_source},
                    ),
                ),
                wait_seconds=5.0,
            ),
            CheckInStageSpec(
                "打开签到日历核对",
                (
                    region_text_target(
                        "快手签到行查看日历", "查看日历", Rect(.75, .15, .99, .92),
                        strategy="签到行查看日历", confidence=.65,
                    ),
                ),
                state_markers=(
                    target(
                        "快手连续签到任务行",
                        regex_locator("连续签到任务标题文本", r"连续签到\d+天.*得"),
                        ocr_locator(
                            "连续签到任务标题OCR", r"连续签到\d+天.*得", mode="regex",
                            region=Rect(.08, .15, .72, .92), confidence=.45,
                        ),
                    ),
                ),
                # 日历入口和累计天数本身不构成凭据，只打开面板核对明确完成文案。
                commit_action=False,
                reopen_for_confirmation=True,
                wait_seconds=2.0,
            ),
        ),
        success_targets=(_signin_success(),),
        not_done_targets=(
            _video_signin_entry(),
            target("快手尚未签到", regex_locator("零天签到", r"已(?:连签|签到)0/\d+天")),
            text_target("快手尚可立即签到", "立即签到", ui_tree_source=tree_source),
        ),
        revalidate_cached=True,
        post_ad_target=text_target(
            "快手签到后广告",
            "去看视频",
            ui_tree_source=tree_source,
        ),
        close_target=task_close,
    )


@dataclass(frozen=True, slots=True)
class KuaishouCheckInTask(CheckInTask):
    """视频签到需要完成观看并回到任务页核对，进入视频页不算成功。"""

    def _run_states(self, context, spec, checkpoint):
        self._find_check_in_row(context, spec)
        # 日历仍可用于核实迟到回执，但观看入口不能重置已提交或历史次数未知的账本。
        if checkpoint is not DailyActionStatus.NOT_STARTED:
            record = context.action_records.read("check_in")
            if (record["submission_attempts"] or record.get("legacy_submission_count_unknown")
                    or record.get("invalid") or checkpoint is DailyActionStatus.CONFIRMED):
                return CheckInTask._run_states(self, context, spec, checkpoint)
        entry = context.actions.wait_for_any((_video_signin_entry(),), timeout=0)
        if entry is not None and entry[1].target is not None:
            # 这个入口只恢复观看；未签到反证存在时允许恢复，不重放金币领取。
            context.mark_daily("check_in_video", {"status": "watching"})
            if not context.actions.tap_resolved(entry[1].target):
                return StepOutcome.failure("签到观看入口点击失败，保留待确认状态")
            assert self.app_spec.ad is not None and self.app_spec.video is not None
            markers = (*self.app_spec.ad.start_markers, self.app_spec.video.feed_marker)
            playback = context.actions.wait_for_any(markers, timeout=30)
            if playback is None:
                return StepOutcome.failure("签到观看尚未进入可确认的视频播放页")
            if playback[0].target_id != self.app_spec.video.feed_marker.target_id:
                AdStateMachine().run(context, self.app_spec.ad)
            else:
                minutes = re.search(r"看视频\s*([12])\s*分钟", entry[1].target.evidence or "")
                required_seconds = int(minutes[1]) * 60 if minutes else 60
                if not self._watch_signin_video(context, spec, required_seconds=required_seconds):
                    return StepOutcome.failure("签到观看未确认完成，保留待确认状态")
                # 观看结束的浮标是返回签到领取的直接入口；先用明确完成态返回，
                # 避免在慢设备上经首页标签重选后丢失这个前置任务的上下文。
                completed = context.actions.wait_for_any((_video_signin_finished(),), timeout=0)
                if completed is not None and completed[1].target is not None:
                    if context.actions.tap_resolved(completed[1].target):
                        context.timing.operation_delay()
            if not self.go_task_page(context):
                return StepOutcome.failure("签到视频结束后未恢复任务页，保留待确认状态")
            # 视频是可恢复的前置导航，真正提交在随后出现的“立即签到”。
            # 迁移旧版把观看入口误标为提交的状态，不将它带入最终领取阶段。
            context.mark_daily("check_in_video", {"status": "watched"})
            context.mark_daily_action(
                "check_in", DailyActionStatus.NOT_STARTED,
                workflow_id="daily", step_id="每日签到",
                reason="前置观看完成，尚未提交签到领取",
            )
            checkpoint = DailyActionStatus.NOT_STARTED
        return CheckInTask._run_states(self, context, spec, checkpoint)

    def _watch_signin_video(self, context, spec, *, required_seconds=60):
        """低频核对实际倒计时；正常翻页观看，不能把 sleep 时长当完成。"""
        countdown = _video_signin_countdown()
        finished = _video_signin_finished()
        video = self.app_spec.video
        deadline = context.timing.clock.now() + timedelta(
            # 慢设备观察与切换会暂停计时；只按明确前置时长扩大有界等待，
            # 用户指定的上限仍优先，实际完成仍须倒计时或完成态佐证。
            seconds=max(0.0, float(context.option(
                "check_in_video_timeout_seconds", max(180, required_seconds * 2 + 60),
            )))
        )
        targets = (*spec.not_done_targets, *spec.success_targets, countdown, finished, video.feed_marker,
                   *self.app_spec.ad.start_markers)
        read_retries_remaining = 1
        while context.timing.clock.now() < deadline:
            context.enforce_runtime_limit()
            context.reach_safe_point("check_in_video")
            observation = context.actions.observe_for(targets, include_screenshot=False)
            if observation is None:
                # 无线/慢设备的一次只读超时不能证明观看中断。只补读一次，
                # 仍用原截止时间；未取得新页面前不点击、不滑动，也不认定完成。
                if not read_retries_remaining or context.timing.clock.now() >= deadline:
                    return False
                read_retries_remaining -= 1
                context.emit(
                    "reward.check_in.video.read_retry", "签到观看补读页面",
                    "签到观看页面读取失败，在原时限内补读一次",
                    workflow_id="daily", step_id="每日签到", status="recovering",
                )
                context.timing.clock.sleep(min(1.0, (deadline - context.timing.clock.now()).total_seconds()))
                continue
            state = self._match_state(context, spec, (), observation, committed=True)
            if state is not None:
                return True
            if context.actions.resolve_in(finished, observation).found:
                return True
            if any(context.actions.resolve_in(t, observation).found for t in self.app_spec.ad.start_markers):
                return AdStateMachine().run(context, self.app_spec.ad).status is WorkflowStatus.SUCCESS
            timer = context.actions.resolve_in(countdown, observation)
            if not timer.found:
                observation = context.actions.with_screenshot(observation)
                if observation is not None:
                    timer = context.actions.resolve_in(countdown, observation)
                    if self._match_state(context, spec, (), observation, committed=True) is not None:
                        return True
                    if context.actions.resolve_in(finished, observation).found:
                        return True
            if timer.found and timer.target is not None:
                evidence = timer.target.evidence or ""
                match = re.search(r"([0-2]?\d)[:：]([0-5]\d)", evidence)
                if match:
                    remaining = int(match[1]) * 60 + int(match[2])
                    context.emit(
                        "reward.check_in.video.progress", "签到观看进度", f"签到视频剩余 {remaining} 秒",
                        workflow_id="daily", step_id="每日签到", status="pending_confirmation",
                        data={"remaining_seconds": remaining, "evidence": evidence},
                    )
                    if remaining == 0:
                        return True
            if observation is None or not context.actions.resolve_in(video.feed_marker, observation).found:
                return False
            context.timing.clock.sleep(min(10.0, max(0.0, (deadline - context.timing.clock.now()).total_seconds())))
            if not context.actions.swipe_up():
                return False
        return False
