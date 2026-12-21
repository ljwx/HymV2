"""快手极速版激励广告入口、回执与退出条件。"""

from __future__ import annotations

from hym.apps.app_specs.common import IMAGE, text_target
from hym.apps.specs import AdSpec, NavigationSpec
from hym.apps.targets import (
    activity_locator,
    desc_locator,
    id_locator,
    layout_locator,
    ocr_locator,
    regex_locator,
    target,
    text_locator,
)
from hym.core.models import Rect, UiTreeSource
from hym.core.targets import TargetSpec


def ad_spec(package_name: str, navigation: NavigationSpec) -> AdSpec:
    ad_prefix = "com.kuaishou.nebula.commercial_neo:id/"
    # 每轮奖励到账后按返回；只在奖励挽留弹窗内随机续看，达到上限后点右上角关闭
    ad_exit_targets = (navigation.task_marker, navigation.home_marker)
    ad_exit_prompt = target(
        "快手广告退出弹窗",
        text_locator("继续观看按钮文本", "继续观看"),
        text_locator("换广告按钮文本", "换一个广告", priority=21),
        regex_locator("追加奖励标题", r"再看\s*1\s*个", priority=22),
        regex_locator("下载加码奖励标题", r"本次有额外\s*\d+\s*金币", priority=23),
        ocr_locator("下载加码奖励标题OCR", r"本次有额外\s*\d+\s*金币", mode="regex",
                    region=Rect(.12, .42, .88, .54), confidence=.4),
    )
    ad_exit_prompt_close = target(
        "快手广告退出弹窗关闭",
        desc_locator("退出弹窗关闭描述", "close_view"),
        ocr_locator("退出弹窗右上关闭OCR", r"^[×Xx✕✖]$", mode="regex",
                    region=Rect(.74, .32, .87, .42), confidence=.3),
        layout_locator(
            "退出弹窗关闭结构",
            IMAGE,
            position=(0.805, 0.38),
            size=(0.05, 0.022),
            position_tolerance=0.08,
            size_tolerance=0.6,
            priority=65,
        ),
    )
    ad_completion = target(
        "快手广告奖励完成",
        regex_locator("广告奖励到账文本", r"已成功领取\s*\d+\s*金币", priority=20),
        ocr_locator("广告奖励到账OCR", r"已成功领取\s*\d+\s*金币", mode="regex",
                    region=Rect(.01, .04, .60, .15), confidence=.4),
    )
    return AdSpec(
        start_markers=(
            target(
                "快手激励广告页面",
                activity_locator(
                    "激励广告Activity",
                    r"AwardVideoPlayActivity$",
                    package_name=package_name,
                ),
            ),
            target("快手广告倒计时", id_locator("广告倒计时ID", ad_prefix + "video_countdown")),
            target(
                "快手直播广告",
                id_locator(
                    "直播广告ID",
                    "com.kuaishou.nebula.live_audience_plugin:id/live_audience_bottom_mask_view",
                ),
            ),
        ),
        completion_markers=(ad_completion,),
        exit_ready_markers=(
            target("快手广告倒计时结束", id_locator("倒计时结束ID", ad_prefix + "video_countdown_end_icon")),
        ),
        continue_targets=(),
        next_sequences=(),
        close_targets=(ad_exit_prompt_close,),
        final_close_targets=(
            target(
                "快手直播关闭",
                id_locator(
                    "直播关闭ID",
                    "com.kuaishou.nebula.live_audience_plugin:id/live_close_place_holder",
                ),
            ),
            target("快手最终关闭", desc_locator("最终描述关闭", "close_view")),
        ),
        exit_targets=ad_exit_targets,
        exit_after_wait_with_back=True,
        exit_prompt_markers=(ad_exit_prompt,),
        exit_prompt_continue_targets=(text_target("快手追加广告奖励", "领取奖励"),),
        exit_prompt_close_targets=(ad_exit_prompt_close,),
        extra_rounds_min=0,
        extra_rounds_max=2,
    )


def ad_entry(tree_source: UiTreeSource) -> TargetSpec:
    return target(
        "快手广告任务入口",
        # “看广告得金币”是任务标题，真机上的可点击按钮是“领福利”。
        text_locator("广告福利按钮文本", "领福利", region=Rect(0.65, 0.20, 1.0, 0.95)),
        ocr_locator(
            "广告福利按钮OCR",
            "领福利",
            mode="exact",
            region=Rect(0.65, 0.20, 1.0, 0.95),
            priority=80,
        ),
        metadata={"ui_tree_source": tree_source},
    )
