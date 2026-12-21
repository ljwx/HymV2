"""抖音极速版激励广告入口、回执与退出条件。"""

from __future__ import annotations

from hym.apps.app_specs.common import GROUP, IMAGE
from hym.apps.specs import AdSpec, NavigationSpec
from hym.apps.targets import (
    activity_locator,
    desc_locator,
    id_locator,
    layout_locator,
    ocr_locator,
    target,
    text_locator,
)
from hym.core.models import Rect
from hym.core.targets import TargetSpec


def ad_spec(package_name: str, navigation: NavigationSpec) -> AdSpec:
    prefix = package_name + ":id/"
    # 激励广告可能连续出现，依次处理关闭提示和“下一个广告”入口
    close_ad = target(
        "抖音广告关闭",
        desc_locator("关闭描述", "领取成功，关闭，按钮"),
        ocr_locator(
            "领取成功OCR",
            "领取成功",
            mode="exact",
            region=Rect(0.68, 0.04, 0.98, 0.16),
            confidence=0.45,
        ),
    )
    ad_landing = target(
        "抖音广告落地页",
        activity_locator(
            "广告落地页Activity",
            r"SifContainerActivity$",
            package_name=package_name,
        ),
    )
    app_detail_landing = target(
        "抖音广告应用详情页",
        text_locator("应用权限文本", "应用权限"),
        ocr_locator(
            "应用权限OCR",
            "应用权限",
            mode="exact",
            region=Rect(0.25, 0.10, 0.75, 0.22),
            confidence=0.45,
        ),
    )
    ad_exit_prompt_close = target(
        "抖音广告退出弹窗关闭",
        layout_locator(
            "退出弹窗右上角关闭结构",
            IMAGE,
            position=(0.8033, 0.3741),
            size=(0.065, 0.0292),
            position_tolerance=0.04,
            size_tolerance=0.04,
        ),
    )
    persist_exit = target(
        "抖音广告坚持退出",
        text_locator("坚持退出文本", "坚持退出"),
        ocr_locator(
            "坚持退出OCR",
            "坚持退出",
            mode="exact",
            region=Rect(0.15, 0.35, 0.85, 0.80),
            confidence=0.45,
        ),
    )
    return AdSpec(
        start_markers=(
            target(
                "抖音激励广告页面",
                activity_locator(
                    "激励广告Activity",
                    r"ExcitingVideoActivity$",
                    package_name=package_name,
                ),
            ),
            target(
                "抖音广告倒计时",
                text_locator("倒计时文本", "秒后可领奖励", contains=True),
                ocr_locator("倒计时OCR", "秒后可领奖励"),
            ),
        ),
        completion_markers=(close_ad,),
        exit_ready_markers=(ad_landing, app_detail_landing),
        continue_targets=(target("抖音广告返回", id_locator("广告返回ID", prefix + "iv_back")),),
        next_sequences=((
            close_ad,
            target(
                "抖音下一个广告",
                desc_locator("下一个广告描述", "下一个广告"),
                layout_locator("下一个广告结构", GROUP, position=(0.5, 0.4632), size=(0.7583, 0.3928)),
            ),
        ),),
        close_targets=(close_ad, persist_exit, ad_exit_prompt_close),
        final_close_targets=(close_ad, persist_exit, ad_exit_prompt_close),
        exit_targets=(navigation.task_marker, navigation.home_marker, navigation.home_tab),
        exit_after_wait_with_back=True,
        exit_prompt_markers=(persist_exit, ad_exit_prompt_close),
        exit_prompt_close_targets=(persist_exit, ad_exit_prompt_close),
    )


def ad_entry() -> TargetSpec:
    return target(
        "抖音广告任务入口",
        ocr_locator(
            "广告去观看OCR",
            "去观看",
            mode="exact",
            region=Rect(0.72, 0.12, 1.0, 0.90),
            confidence=0.45,
            priority=10,
        ),
        desc_locator("广告任务描述", "分钟完成一次"),
        text_locator("广告任务文本", "分钟完成一次", contains=True),
        ocr_locator("广告任务OCR", "分钟完成一次"),
    )
