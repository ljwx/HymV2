"""
百度畅听版每日流程：确认自动签到、浏览短剧并记录共享百度余额。
任务独立记录运行结果；主页面底栏和现金页收益文案作为页面标记。
"""

from __future__ import annotations

from hym.apps.app_specs.common import TaskPagePopupNavigator, text_target
from hym.apps.plugin import ComposedAppPlugin, create_daily_plugin
from hym.apps.specs import (
    AppSpec,
    BalanceAssetSpec,
    BalanceSpec,
    CheckInSpec,
    CheckInStageSpec,
    InteractionSpec,
    NavigationSpec,
    PopupDismissSpec,
    VideoContentSpec,
    WithdrawalSpec,
)
from hym.apps.targets import (
    activity_locator,
    coordinate_locator,
    ocr_locator,
    regex_locator,
    target,
    text_locator,
)
from hym.core.models import AppIdentity, Point, Rect, UiTreeSource
from hym.core.pages import ObservationProfile, PageSpec
from hym.runtime.navigation import NavigationController


def baidu_audio_spec() -> AppSpec:
    package_name = "com.baidu.searchbox.tomas"
    profile = ObservationProfile(UiTreeSource.APPLICATION)
    bottom_bar = target(
        "百度畅听版主页面底栏",
        text_locator("畅听百度底栏文本", "百度", region=Rect(0.0, 0.90, 0.20, 1.0)),
        text_locator("畅听我的底栏文本", "我的", region=Rect(0.78, 0.90, 1.0, 1.0), priority=21),
        required=True,
    )
    home_tab = target(
        "百度畅听版短剧入口",
        text_locator("畅听短剧底栏文本", "短剧", region=Rect(0.15, 0.90, 0.42, 1.0)),
        coordinate_locator("畅听短剧底栏坐标", Point(0.30, 0.96)),
        required=True,
    )
    feed_marker = target(
        "百度畅听版短剧流标记",
        activity_locator(
            "畅听短剧播放Activity",
            r"CollectionFlowActivity$",
            package_name=package_name,
        ),
        text_locator("畅听全屏观看文本", "全屏观看", contains=True),
        text_locator("畅听下一集文本", "下一集", contains=True, priority=21),
        text_locator("畅听选集文本", "选集", contains=True, priority=22),
        ocr_locator("畅听全屏观看OCR", "全屏观看", confidence=0.45, priority=80),
        required=True,
    )
    task_entry = target(
        "百度畅听版领现金入口",
        text_locator("畅听领现金底栏文本", "领现金", region=Rect(0.37, 0.90, 0.63, 1.0)),
        text_locator("畅听任务底栏文本", "任务", region=Rect(0.37, 0.90, 0.63, 1.0), priority=21),
        coordinate_locator("畅听领现金底栏坐标", Point(0.50, 0.96)),
        required=True,
    )
    task_marker = target(
        "百度畅听版现金页标记",
        text_locator("畅听金币收益文本", "金币收益", contains=True),
        text_locator("畅听精选福利文本", "精选福利", contains=True, priority=21),
        text_locator("畅听明日签到文本", "明日签到", contains=True, priority=22),
        ocr_locator("畅听金币收益OCR", "金币收益", confidence=0.45, priority=80),
        ocr_locator("畅听精选福利OCR", "精选福利", confidence=0.45, priority=81),
        ocr_locator("畅听明日签到OCR", "明日签到", confidence=0.45, priority=82),
        required=True,
    )
    return AppSpec(
        identity=AppIdentity(
            "baidu_audio",
            package_name,
            "百度畅听版",
            "7.20.0.90",
            {"shared_wallet_key": "baidu_rewards"},
        ),
        display_name="百度畅听版",
        navigation=NavigationSpec(
            home_marker=bottom_bar,
            home_tab=home_tab,
            task_entry=task_entry,
            task_marker=task_marker,
            reselect_home_tab=True,
            select_home_tab_before_task=False,
            home_page=PageSpec(
                "baidu_audio.main",
                package_name,
                (bottom_bar,),
                activity_patterns=(r"MainActivity$",),
                observation_profile=profile,
            ),
            task_page=PageSpec(
                "baidu_audio.task",
                package_name,
                (task_marker,),
                observation_profile=profile,
            ),
        ),
        check_in=CheckInSpec(
            stages=(
                CheckInStageSpec(
                    "执行今日签到",
                    (
                        target(
                            "百度畅听版去签到",
                            text_locator(
                                "畅听去签到文本",
                                "去签到",
                                region=Rect(0.68, 0.60, 0.98, 0.86),
                            ),
                            ocr_locator(
                                "畅听去签到左侧OCR",
                                "去",
                                mode="exact",
                                region=Rect(0.72, 0.76, 0.84, 0.85),
                                confidence=0.45,
                            ),
                        ),
                    ),
                    state_markers=(
                        target(
                            "百度畅听版今日签到任务行",
                            text_locator("畅听今日签到文本", "今日签到", contains=True),
                            ocr_locator(
                                "畅听今日签到OCR",
                                "今日签到",
                                region=Rect(0.03, 0.68, 0.50, 0.87),
                                confidence=0.45,
                            ),
                        ),
                    ),
                    wait_seconds=5.0,
                ),
                CheckInStageSpec(
                    "领取自动签到奖励",
                    (
                        target(
                            "百度畅听版签到奖励关闭",
                            coordinate_locator("畅听签到奖励关闭坐标", Point(0.825, 0.338)),
                        ),
                    ),
                    state_markers=(
                        target(
                            "百度畅听版签到奖励弹窗",
                            text_locator("畅听恭喜获得文本", "恭喜获得", contains=True),
                            regex_locator("畅听签到金币结果", r"\+\d+金币", priority=30),
                            ocr_locator("畅听恭喜获得OCR", "恭喜获得", confidence=0.45, priority=80),
                        ),
                    ),
                ),
            ),
            success_targets=(
                target(
                    "百度畅听版签到结果弹窗",
                    text_locator("畅听连续看视频奖励文本", "连续看视频奖励", contains=True),
                    regex_locator("畅听明日金币已备好", r"明日\d+金币已备好", priority=30),
                    ocr_locator("畅听连续看视频奖励OCR", "连续看视频奖励", confidence=0.45, priority=80),
                    required=True,
                ),
                target(
                    "百度畅听版今日签到完成",
                    text_locator(
                        "畅听明日签到完成文本",
                        "明日签到",
                        contains=True,
                        region=Rect(0.65, 0.60, 0.98, 0.88),
                    ),
                    text_locator(
                        "畅听已领取文本",
                        "已领取",
                        contains=True,
                        region=Rect(0.65, 0.60, 0.98, 0.88),
                        priority=21,
                    ),
                    ocr_locator(
                        "畅听明日签到完成OCR",
                        "明日签到",
                        region=Rect(0.65, 0.60, 0.98, 0.88),
                        confidence=0.45,
                        priority=80,
                    ),
                    ocr_locator(
                        "畅听明日签到左侧OCR",
                        "明日",
                        mode="contains",
                        region=Rect(0.72, 0.76, 0.90, 0.85),
                        confidence=0.45,
                        priority=81,
                    ),
                    ocr_locator(
                        "畅听已领取OCR",
                        "已领取",
                        region=Rect(0.65, 0.60, 0.98, 0.88),
                        confidence=0.45,
                        priority=82,
                    ),
                    required=True,
                ),
            ),
            close_target=target(
                "百度畅听版签到结果关闭",
                coordinate_locator("畅听签到结果关闭坐标", Point(0.50, 0.737)),
            ),
        ),
        balance=BalanceSpec(
            assets=(
                BalanceAssetSpec(
                    "coin",
                    "共享金币",
                    target(
                        "百度畅听版共享金币余额",
                        ocr_locator(
                            "畅听金币余额OCR",
                            r"\d+(?:\.\d+)?",
                            mode="regex",
                            region=Rect(0.03, 0.09, 0.37, 0.19),
                            confidence=0.4,
                        ),
                    ),
                    unit="金币",
                ),
                BalanceAssetSpec(
                    "cash",
                    "共享现金",
                    target(
                        "百度畅听版共享现金余额",
                        ocr_locator(
                            "畅听现金余额OCR",
                            r"\d+(?:\.\d+)?",
                            mode="regex",
                            region=Rect(0.37, 0.09, 0.68, 0.19),
                            confidence=0.4,
                        ),
                    ),
                    scale=2,
                    unit="元",
                ),
            ),
        ),
        withdrawal=WithdrawalSpec(
            entry_sequence=(
                target(
                    "百度畅听版提现入口",
                    text_locator("畅听去提现文本", "去提现"),
                    ocr_locator(
                        "畅听去提现OCR",
                        "去提现",
                        mode="exact",
                        region=Rect(0.68, 0.08, 0.98, 0.20),
                        confidence=0.45,
                    ),
                ),
            ),
            available_region=Rect(0.25, 0.12, 0.72, 0.25),
            minimum_region=Rect(0.03, 0.30, 0.95, 0.72),
            details_region=Rect(0.03, 0.27, 0.97, 0.90),
        ),
        ad=None,
        ad_entry=None,
        duration_reward=None,
        content=VideoContentSpec(
            feed_marker=feed_marker,
            ad_markers=(
                target(
                    "百度畅听版短剧广告标记",
                    text_locator("畅听广告文本", "广告", contains=True),
                    text_locator("畅听立即下载文本", "立即下载", contains=True, priority=21),
                    text_locator("畅听查看详情文本", "查看详情", contains=True, priority=22),
                ),
            ),
            normal_markers=(feed_marker,),
            long_markers=(
                target(
                    "百度畅听版长短剧标记",
                    text_locator("畅听选集长内容文本", "选集", contains=True),
                    text_locator("畅听下一集长内容文本", "下一集", contains=True, priority=21),
                ),
            ),
            interaction=InteractionSpec(),
        ),
        observation_profile=profile,
    )


def create_plugin() -> ComposedAppPlugin:
    spec = baidu_audio_spec()
    navigation = NavigationController(spec)
    challenge = PopupDismissSpec(
        marker=text_target("百度畅听版连续签到挑战", "连续签到30天", contains=True),
        close_target=target(
            "百度畅听版连续签到挑战关闭",
            coordinate_locator("畅听连续签到挑战关闭坐标", Point(0.89, 0.14)),
        ),
    )
    notification = PopupDismissSpec(
        marker=target(
            "百度畅听版金币通知弹窗",
            text_locator("畅听订阅金币通知文本", "订阅金币通知", contains=True),
            ocr_locator("畅听订阅金币通知OCR", "订阅金币通知", confidence=0.45),
        ),
        close_target=target(
            "百度畅听版金币通知暂不订阅",
            text_locator("畅听我再想想文本", "我再想想"),
            ocr_locator(
                "畅听我再想想OCR",
                "我再想想",
                mode="exact",
                region=Rect(0.12, 0.54, 0.50, 0.68),
                confidence=0.45,
            ),
        ),
    )
    coin_pool = PopupDismissSpec(
        marker=target(
            "百度畅听版瓜分金币弹窗",
            text_locator("畅听瓜分百亿金币文本", "瓜分百亿金币", contains=True),
            ocr_locator("畅听瓜分百亿金币OCR", "瓜分百亿金币", confidence=0.45),
        ),
        close_target=target(
            "百度畅听版瓜分金币弹窗关闭",
            coordinate_locator("畅听瓜分金币右上角关闭坐标", Point(0.89, 0.19)),
        ),
    )
    coin_reward = PopupDismissSpec(
        marker=target(
            "百度畅听版金币到账弹窗",
            text_locator("畅听恭喜获得金币文本", "恭喜获得", contains=True),
            regex_locator("畅听金币到账数额", r"\+\d+金币", priority=30),
            ocr_locator("畅听金币到账OCR", "恭喜获得", confidence=0.45, priority=80),
        ),
        close_target=target(
            "百度畅听版金币到账弹窗关闭",
            coordinate_locator("畅听金币到账右上角关闭坐标", Point(0.825, 0.338)),
        ),
    )
    cash_check_in_reward = PopupDismissSpec(
        marker=target(
            "百度畅听版七日现金签到弹窗",
            text_locator("畅听七天必得文本", "7天必得", contains=True),
            ocr_locator("畅听七天必得OCR", "7天必得", confidence=0.45),
        ),
        close_target=target(
            "百度畅听版开心收下签到现金",
            text_locator("畅听开心收下文本", "开心收下"),
            ocr_locator(
                "畅听开心收下OCR",
                "开心收下",
                mode="exact",
                region=Rect(0.15, 0.55, 0.85, 0.78),
                confidence=0.45,
            ),
        ),
    )
    task_page = TaskPagePopupNavigator(
        navigation,
        (notification, coin_pool, coin_reward, cash_check_in_reward, challenge),
        max_dismissals=5,
        check_after_entry=True,
    )
    return create_daily_plugin(
        spec,
        navigation=navigation,
        task_page_navigator=task_page,
    )
