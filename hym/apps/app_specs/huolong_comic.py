"""
火龙免费漫剧每日流程：领取七日签到、浏览漫剧并记录火龙币。
任务不碰邀请或复杂活动；刷刷内容流和福利中心文案作为页面标记。
"""

from __future__ import annotations

from hym.apps.app_specs.common import TaskPagePopupNavigator
from hym.apps.plugin import ComposedAppPlugin, create_daily_plugin
from hym.apps.specs import (
    AppSpec,
    BalanceAssetSpec,
    BalanceSpec,
    CheckInSpec,
    CheckInStageSpec,
    InteractionSpec,
    NavigationSpec,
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


def huolong_comic_spec() -> AppSpec:
    package_name = "com.tencent.kairos"
    profile = ObservationProfile(UiTreeSource.APPLICATION)
    home_tab = target(
        "火龙免费漫剧刷刷入口",
        text_locator("刷刷底栏文本", "刷刷", region=Rect(0.0, 0.90, 0.25, 1.0)),
        coordinate_locator("刷刷底栏坐标", Point(0.125, 0.96)),
        required=True,
    )
    feed_marker = target(
        "火龙免费漫剧内容流标记",
        activity_locator(
            "火龙主内容Activity",
            r"KairosMainJumpActivity$",
            package_name=package_name,
        ),
        text_locator("火龙全屏观看文本", "全屏观看", contains=True),
        text_locator("火龙下一集文本", "下一集", contains=True, priority=21),
        text_locator("火龙选集文本", "选集", contains=True, priority=22),
        ocr_locator("火龙全屏观看OCR", "全屏观看", confidence=0.45, priority=80),
        ocr_locator(
            "火龙推荐频道OCR",
            "推荐",
            mode="exact",
            region=Rect(0.20, 0.04, 0.58, 0.16),
            confidence=0.45,
            priority=81,
        ),
        required=True,
    )
    task_entry = target(
        "火龙免费漫剧福利入口",
        text_locator("福利底栏文本", "福利", region=Rect(0.50, 0.90, 0.78, 1.0)),
        coordinate_locator("福利底栏坐标", Point(0.625, 0.96)),
        required=True,
    )
    task_marker = target(
        "火龙免费漫剧福利中心标记",
        text_locator("福利中心标题", "福利中心"),
        text_locator("我的火龙币文本", "我的火龙币", contains=True, priority=21),
        text_locator("签到七天文本", "签到7天", contains=True, priority=22),
        ocr_locator("福利中心OCR", "福利中心", mode="exact", confidence=0.45, priority=80),
        required=True,
    )
    return AppSpec(
        identity=AppIdentity(
            "huolong_comic",
            package_name,
            "火龙免费漫剧",
            "1.0.0",
        ),
        display_name="火龙免费漫剧",
        navigation=NavigationSpec(
            home_marker=feed_marker,
            home_tab=home_tab,
            task_entry=task_entry,
            task_marker=task_marker,
            reselect_home_tab=True,
            select_home_tab_before_task=False,
            page_wait_seconds=6.0,
            home_page=PageSpec(
                "huolong_comic.home",
                package_name,
                (feed_marker, home_tab),
                minimum_markers=2,
                observation_profile=profile,
            ),
            task_page=PageSpec(
                "huolong_comic.task",
                package_name,
                (task_marker,),
                observation_profile=profile,
            ),
        ),
        check_in=CheckInSpec(
            stages=(
                CheckInStageSpec(
                    "打开七日签到红包",
                    (
                        target(
                            "火龙免费漫剧签到待领取",
                            text_locator(
                                "待领取文本",
                                "待领取",
                                region=Rect(0.02, 0.28, 0.48, 0.70),
                            ),
                            ocr_locator(
                                "待领取OCR",
                                "待领取",
                                mode="exact",
                                region=Rect(0.02, 0.28, 0.48, 0.70),
                                confidence=0.45,
                            ),
                            text_locator(
                                "签到领取文本",
                                "领取",
                                region=Rect(0.02, 0.28, 0.30, 0.70),
                                priority=22,
                            ),
                        ),
                    ),
                    commit_action=False,
                ),
                CheckInStageSpec(
                    "领取今日签到金币",
                    (
                        target(
                            "火龙免费漫剧立即领取签到金币",
                            text_locator("立即领取签到文本", "立即领取", contains=True),
                            ocr_locator(
                                "立即领取签到OCR",
                                r"立即领取\s*\+?\s*[1-9]\d*\s*火龙币",
                                mode="regex",
                                region=Rect(0.18, 0.54, 0.82, 0.72),
                                confidence=0.4,
                            ),
                        ),
                    ),
                    state_markers=(
                        target(
                            "火龙免费漫剧签到红包弹窗",
                            text_locator("签到七天必得文本", "签到7天必得", contains=True),
                            ocr_locator(
                                "签到七天必得OCR",
                                "签到7天必得",
                                confidence=0.4,
                            ),
                        ),
                    ),
                ),
            ),
            success_targets=(
                target(
                    "火龙免费漫剧签到成功",
                    text_locator("火龙已领取文本", "已领取", contains=True),
                    text_locator("火龙签到成功文本", "签到成功", contains=True, priority=21),
                    ocr_locator("火龙已领取OCR", "已领取", confidence=0.45, priority=80),
                    required=True,
                ),
            ),
            passive_success_targets=(
                target(
                    "火龙免费漫剧今日签到已完成",
                    text_locator("火龙已领取文本", "已领取", contains=True),
                    text_locator("火龙明日领取文本", "明日领取", contains=True, priority=21),
                    regex_locator("火龙第几天文本", r"第[2-7]天", priority=22),
                ),
            ),
        ),
        balance=BalanceSpec(
            assets=(
                BalanceAssetSpec(
                    "coin",
                    "火龙币",
                    target(
                        "火龙免费漫剧火龙币余额",
                        ocr_locator(
                            "火龙币余额OCR",
                            r"\d+",
                            mode="regex",
                            region=Rect(0.10, 0.16, 0.55, 0.27),
                            confidence=0.4,
                        ),
                    ),
                    unit="火龙币",
                ),
            ),
        ),
        withdrawal=WithdrawalSpec(
            entry_sequence=(
                target(
                    "火龙免费漫剧提现入口",
                    text_locator("火龙去提现文本", "去提现"),
                    ocr_locator(
                        "火龙去提现OCR",
                        "去提现",
                        mode="exact",
                        region=Rect(0.67, 0.15, 0.97, 0.27),
                        confidence=0.45,
                    ),
                ),
            ),
            available_region=Rect(0.08, 0.12, 0.62, 0.29),
            minimum_region=Rect(0.03, 0.30, 0.97, 0.63),
            details_region=Rect(0.03, 0.27, 0.97, 0.90),
            available_amount_pattern=r"(?:[¥￥]\s*)?(\d[\d,]*(?:\.\d+)?)\s*元",
        ),
        ad=None,
        ad_entry=None,
        duration_reward=None,
        content=VideoContentSpec(
            feed_marker=feed_marker,
            ad_markers=(
                target(
                    "火龙免费漫剧广告标记",
                    text_locator("火龙广告文本", "广告", contains=True),
                    text_locator("火龙立即下载文本", "立即下载", contains=True, priority=21),
                    text_locator("火龙查看详情文本", "查看详情", contains=True, priority=22),
                ),
            ),
            normal_markers=(feed_marker,),
            long_markers=(
                target(
                    "火龙免费漫剧长内容标记",
                    text_locator("火龙选集长内容文本", "选集", contains=True),
                    text_locator("火龙下一集长内容文本", "下一集", contains=True, priority=21),
                ),
            ),
            interaction=InteractionSpec(),
        ),
        observation_profile=profile,
    )


def create_plugin() -> ComposedAppPlugin:
    spec = huolong_comic_spec()
    navigation = NavigationController(spec)
    task_page = TaskPagePopupNavigator(navigation, (), check_after_entry=True)
    return create_daily_plugin(
        spec,
        navigation=navigation,
        task_page_navigator=task_page,
    )
