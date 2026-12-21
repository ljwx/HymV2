"""抖音极速版宝箱与已达标视频奖励。"""

from __future__ import annotations

from dataclasses import dataclass

from hym.apps.app_specs.common import GROUP, IMAGE
from hym.apps.specs import DurationRewardSpec
from hym.apps.targets import (
    desc_locator,
    image_locator,
    layout_locator,
    ocr_locator,
    regex_locator,
    region_text_target,
    target,
    text_locator,
)
from hym.core.models import Rect
from hym.runtime.context import AppContext
from hym.runtime.workflow import StepOutcome

from .pages import DouyinTaskPageNavigator, _restore_task_list_top


def duration_reward_spec() -> DurationRewardSpec:
    return DurationRewardSpec(
        reward_target=target(
            "抖音时段奖励",
            desc_locator("开宝箱描述", "开宝箱得金币"),
            regex_locator(
                "当前宝箱领取描述",
                r"领\d+",
                priority=21,
                region=Rect(0.72, 0.85, 1.0, 1.0),
            ),
        ),
        success_target=target(
            "抖音奖励到账",
            text_locator("到账提示文本", "开宝箱奖励已到账"),
            text_locator("奖励弹窗标题", "获得开宝箱奖励"),
            ocr_locator("到账提示OCR", "开宝箱奖励已到账", mode="exact"),
            ocr_locator("奖励弹窗标题OCR", "获得开宝箱奖励", mode="contains"),
        ),
        ad_target=target(
            "抖音奖励广告",
            image_locator("奖励广告图片", "douyin/go_video_ad_icon.png"),
            layout_locator("奖励广告结构", GROUP, position=(0.5, 0.5535), size=(0.5866, 0.0625)),
        ),
        close_target=target(
            "抖音奖励关闭",
            image_locator("奖励关闭图片", "douyin/duration_reward_close_icon.png"),
            layout_locator("奖励关闭结构", IMAGE, position=(0.8041, 0.3164), size=(0.075, 0.0333)),
        ),
    )


@dataclass(frozen=True, slots=True)
class DouyinPendingWatchRewardTask:
    """领取新人看视频任务中已经达标的档位，不主动补未达标时长。"""

    go_task_page: DouyinTaskPageNavigator

    def run(self, context: AppContext) -> StepOutcome:
        if not self.go_task_page(context):
            return StepOutcome.failure("领取看视频奖励时无法进入任务页")
        _restore_task_list_top(context, getattr(self.go_task_page, "spec", None))
        claim = region_text_target(
            "抖音新人看视频待领奖励", "立即领取", Rect(0.65, 0.23, 0.98, 0.38),
            strategy="新人看视频立即领取", confidence=0.45,
        )
        if not context.actions.tap_target(claim, timeout=2.0):
            return StepOutcome.skipped("当前没有已达标的新人看视频奖励")
        received = target(
            "抖音新人看视频奖励到账",
            text_locator("看视频奖励弹窗标题", "恭喜获得看视频奖励", contains=True),
            ocr_locator(
                "看视频奖励弹窗标题局部OCR",
                "恭喜获得看视频奖励",
                mode="exact",
                # 大区域混入金币图案与宣传文案时，Vision 会把标题误认成下方文字。
                region=Rect(0.18, 0.32, 0.82, 0.39),
                confidence=0.45,
                priority=79,
            ),
            ocr_locator(
                "看视频奖励弹窗标题OCR",
                "恭喜获得看视频奖励",
                mode="contains",
                region=Rect(0.15, 0.28, 0.85, 0.58),
                confidence=0.40,
            ),
        )
        if context.actions.wait_for_any(
            (received,), timeout=float(context.option("reward_confirmation_timeout_seconds", 8.0)),
        ) is None:
            return StepOutcome.failure("点击立即领取后没有确认奖励到账")
        collect = target(
            "抖音收下看视频奖励",
            text_locator("开心收下文本", "开心收下"),
            ocr_locator(
                "开心收下OCR",
                "开心收下",
                mode="exact",
                region=Rect(0.18, 0.55, 0.82, 0.72),
                confidence=0.45,
            ),
        )
        if not context.actions.tap_target(collect, timeout=3.0):
            return StepOutcome.failure("已看到看视频奖励到账提示，但未收下奖励面板")
        context.record_reward(
            "watch_reward", "已达标看视频奖励已确认",
            workflow_id="daily", step_id="领取看视频奖励",
            evidence_target_id=received.target_id,
        )
        return StepOutcome.confirmed("已达标新人看视频奖励领取完成", evidence_target_id=received.target_id)
