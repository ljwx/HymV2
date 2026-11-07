"""
百度极速版业务核对说明

每日流程：启动 -> 签到/刷视频随机先后 -> 领取任务页宝箱 -> 按概率看奖励广告 -> 记录余额和提现门槛。

任务与限制：
- 文章和视频共用时长奖励，当前选择入口稳定、连续操作更少的视频主线。
- 普通视频按配置停留；明确广告或下载推广快速划过且不互动。
- 签到、广告失败只影响各自步骤；已达标红包和任务页右下角宝箱会在任务页限量领取。

页面与状态标记：
- 视频页 Activity 为 VideoTabActivity，并显示“下一条”；主页底栏入口为“视频”。
- 任务页包含“任务系统/看文章视频”；先退出沉浸视频流，再点主页面底栏中央金币入口。
- 新版控件变化优先在本文件补标记；底栏坐标只作为当前版本末级入口。
"""

from __future__ import annotations

from hym.runtime.navigation_budget import navigation_operation

from dataclasses import dataclass, replace

from hym.apps.app_specs.common import TaskPagePopupNavigator, text_target
from hym.apps.app_specs.baidu_common import BaiduContentRewardTask, balance_header, chest_choice_popup, restore_rewards_header, scrolled_rewards_header
from hym.apps.daily import DailyWorkflowBuilder
from hym.apps.plugin import (
    ComposedAppPlugin,
    create_daily_plugin,
    create_daily_task_set,
)
from hym.apps.specs import (
    AdExitStrategy,
    AdSpec,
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
    desc_locator,
    id_locator,
    image_locator,
    ocr_locator,
    regex_locator,
    target,
    text_locator,
)
from hym.core.control import TaskScope
from hym.core.models import AppIdentity, Point, Rect, SwipeGesture, SystemKey, UiTreeSource, WorkflowStatus
from hym.core.pages import ObservationProfile, PageSpec
from hym.core.targets import LocatorKind
from hym.runtime.ads import AdStateMachine
from hym.runtime.reward_policy import run_optional_ad
from hym.runtime.context import AppContext, DailyActionStatus
from hym.runtime.navigation import NavigationController
from hym.runtime.rewards import AdRewardTask, CheckInTask
from hym.runtime.video import VideoContentTask
from hym.runtime.workflow import StepDefinition, StepOutcome


def _signin_panel() -> PopupDismissSpec:
    """签到导航保留此面板；浏览时关闭，避免背景视频被误计为新内容。"""
    return PopupDismissSpec(
        marker=target(
            "百度极速版今日签到面板",
            text_locator("签到面板领取今日奖励文本", "领取今日奖励"),
            ocr_locator(
                "签到面板领取今日奖励OCR", "领取今日奖励", mode="exact",
                region=Rect(0.15, 0.62, 0.85, 0.78), confidence=0.45,
            ),
        ),
        close_target=target(
            "百度极速版浏览前关闭签到面板",
            replace(desc_locator("签到面板关闭描述", "关闭"), region=Rect(.75, .20, .95, .35)),
            ocr_locator(
                "签到面板右上关闭OCR", r"[×Xx✕✖]", mode="regex",
                region=Rect(.76, .22, .92, .32), confidence=.3,
            ),
            # 真机白色叉号未被 Vision 输出；仅在上方完整签到按钮已确认时使用。
            coordinate_locator("签到面板右上关闭坐标", Point(.852, .275), priority=210),
        ),
    )


def _completed_signin_panel() -> PopupDismissSpec:
    """仅关闭已领取的签到结果，任务列表里的明日预告不算弹层。"""
    return PopupDismissSpec(
        marker=target(
            "百度极速版已完成签到弹层",
            regex_locator(
                "完成签到弹层标题文本", r"^明日签到\s*[+＋]\s*\d+\s*金币$",
                region=Rect(.15, .16, .86, .23),
            ),
            ocr_locator(
                "完成签到弹层标题OCR", r"^明日签到\s*[+＋]\s*\d+\s*金币$", mode="regex",
                region=Rect(.15, .16, .86, .23), confidence=.5,
            ),
        ),
        close_target=target(
            "百度极速版关闭已完成签到弹层",
            replace(desc_locator("完成签到弹层关闭描述", "关闭"), region=Rect(.79, .13, .92, .19)),
            ocr_locator(
                "完成签到弹层关闭OCR", r"[×Xx✕✖]", mode="regex",
                region=Rect(.79, .13, .92, .19), confidence=.3,
            ),
            # 2026-10-30 真机结果层：此坐标仅在上方完整标题命中后生效。
            coordinate_locator("完成签到弹层关闭坐标", Point(.857, .164), priority=210),
        ),
    )


def baidu_lite_spec() -> AppSpec:
    package_name = "com.baidu.searchbox.lite"
    profile = ObservationProfile(UiTreeSource.APPLICATION)

    video_page = target(
        "百度极速版视频页标记",
        id_locator("极速版真实视频流列表", package_name + ":id/video_flow_cmp_list"),
        activity_locator(
            "视频页Activity",
            r"VideoTabActivity$",
            package_name=package_name,
        ),
        text_locator("下一条文本", "下一条", contains=True, priority=20),
        text_locator("下一集文本", "下一集", contains=True, priority=21),
        text_locator("取消静音文本", "取消静音", priority=21),
        text_locator("全屏观看文本", "全屏观看", priority=22),
        ocr_locator(
            "沉浸视频页OCR",
            r"(?:全屏观看|下一集|下一条)",
            mode="regex",
            confidence=0.4,
            priority=80,
        ),
        required=True,
    )
    home_tab = target(
        "百度极速版视频入口",
        text_locator("视频底栏文本", "视频", region=Rect(0.10, 0.88, 0.45, 1.0)),
        ocr_locator(
            "视频底栏OCR",
            "视频",
            mode="exact",
            region=Rect(0.10, 0.88, 0.45, 1.0),
            confidence=0.45,
        ),
        coordinate_locator("视频底栏坐标", Point(0.30, 0.97)),
        required=True,
    )
    bottom_bar = target(
        "百度极速版主页面底栏",
        # 沉浸播放器也复用 MainActivity，并在树中保留可见标志错误的底栏。
        # 所有来源验收和恢复重试都要求当前画面，不能只在 go_home 入口过滤树。
        ocr_locator(
            "百度底栏OCR",
            "百度",
            mode="exact",
            region=Rect(0.0, 0.88, 0.24, 1.0),
            confidence=0.45,
        ),
        ocr_locator("我的底栏OCR", "我的", mode="exact",
                    region=Rect(.76, .88, 1., 1.), confidence=.45, priority=81),
        required=True,
    )
    task_entry = target(
        "百度极速版任务入口",
        ocr_locator(
            "任务底栏OCR", "任务", mode="exact",
            region=Rect(0.40, 0.94, 0.60, 1.0), confidence=0.45,
        ),
        # 来源底栏会在定位期间再次隐藏；入口本身也必须有当前可见证据。
        # 底部中央坐标在播放器里会打开选集，不能作为无条件兜底。
        # 已选中过任务页后文字会变成余额；只匹配金币图案，不包含可变数字。
        image_locator("底栏金币图标", "baidu_lite/wallet_entry.png", priority=90,
                      region=Rect(.42, .94, .58, .995), confidence=.96),
        # 首页未进入钱包时也可能显示红包样式，仍须匹配真实底栏图案。
        image_locator("底栏红包图标", "baidu_lite/wallet_red_packet.png", priority=91,
                      region=Rect(.42, .94, .58, .995), confidence=.96),
        # 共享钱包打开后变为带余额的钱袋，只截取不含可变数字的上半图案。
        image_locator("底栏钱袋图标", "baidu_lite/wallet_pouch.png", priority=92,
                      region=Rect(.42, .94, .58, .995), confidence=.96),
        required=True,
    )
    task_marker = target(
        "百度极速版任务页标记",
        text_locator("金币收益文本", "金币收益", contains=True),
        text_locator("现金收益文本", "现金收益", contains=True, priority=21),
        text_locator("今日签到文本", "今日签到", contains=True, priority=21),
        text_locator("精选福利文本", "精选福利", contains=True, priority=22),
        text_locator("看文章视频文本", "看文章视频", contains=True, priority=23),
        ocr_locator("金币收益OCR", "金币收益", mode="contains", confidence=0.45),
        ocr_locator("现金收益OCR", "现金收益", mode="contains", confidence=0.45, priority=81),
        ocr_locator("精选福利OCR", "精选福利", mode="contains", confidence=0.45, priority=81),
        ocr_locator("每日福利OCR", "每日福利", mode="contains", confidence=0.45, priority=82),
        *(replace(locator, priority=83) for locator in scrolled_rewards_header("百度极速版").locators),
        required=True,
    )
    ad_close = target(
        "百度极速版广告关闭",
        desc_locator("广告关闭描述", "关闭"),
        text_locator("广告关闭文本", "关闭", priority=21),
    )
    ad_close_fallback = target(
        "百度极速版广告关闭坐标兜底",
        coordinate_locator("广告右上角关闭坐标", Point(0.93, 0.085)),
    )
    ad = AdSpec(
        start_markers=(
            target(
                "百度极速版新版激励广告页",
                activity_locator(
                    "新版激励广告Activity",
                    r"NadRewardVideoActivityV2$",
                    package_name=package_name,
                ),
            ),
            text_target("百度极速版广告倒计时", "秒后可领奖励", contains=True),
            target(
                "百度极速版金币广告倒计时",
                ocr_locator(
                    "金币广告倒计时OCR",
                    r"\d+s后可领\d+金币",
                    mode="regex",
                    region=Rect(0.0, 0.03, 0.48, 0.16),
                    confidence=0.45,
                ),
            ),
        ),
        completion_markers=(
            text_target("百度极速版广告到账", "领取成功", contains=True),
            text_target("百度极速版广告奖励获得", "已获得", contains=True),
            text_target("百度极速版广告金币已领取", "已领取", contains=True),
            text_target("百度极速版广告体验提示", "打开应用并体验", contains=True),
        ),
        continue_targets=(),
        next_sequences=(),
        close_targets=(ad_close,),
        final_close_targets=(ad_close, ad_close_fallback),
        exit_targets=(
            task_marker,
            video_page,
            bottom_bar,
            text_target("百度极速版广告奖励阶段结束", "已领取", contains=True),
        ),
        exit_strategy=AdExitStrategy.CLOSE_FIRST,
        exit_prompt_markers=(
            text_target("百度极速版广告退出提示", "继续完成任务"),
            target(
                "百度极速版广告到账追加奖励弹窗",
                text_locator("百度广告恭喜获得文本", "恭喜获得", contains=True),
                text_locator("百度广告看视频再得文本", "看视频再得", contains=True, priority=21),
                ocr_locator(
                    "百度广告看视频再得OCR",
                    r"看视频再得\d+",
                    mode="regex",
                    region=Rect(0.12, 0.40, 0.88, 0.72),
                    confidence=0.4,
                    priority=81,
                ),
            ),
        ),
        exit_prompt_close_targets=(
            target(
                "百度极速版广告残忍离开",
                text_locator("极速版残忍离开文本", "残忍离开"),
                ocr_locator("极速版残忍离开OCR", "残忍离开",
                            region=Rect(.25, .58, .75, .76), confidence=.4),
            ),
        ),
        completion_wait_seconds=60.0,
    )

    tutorial = PopupDismissSpec(
        marker=text_target("百度极速版视频引导", "上滑查看下条视频", contains=True),
        close_target=text_target("百度极速版视频引导确认", "我知道了"),
    )
    continuous_watch_popup = PopupDismissSpec(
        marker=target(
            "百度极速版连续看视频奖励弹窗",
            text_locator("连续看视频奖励文本", "连续看视频奖励", contains=True),
            ocr_locator("连续看视频奖励OCR", "连续看视频奖励", confidence=0.45),
        ),
        close_target=target(
            "百度极速版连续看视频奖励弹窗关闭",
            coordinate_locator("连续看视频奖励底部关闭坐标", Point(0.50, 0.71)),
        ),
    )
    chest_choice = chest_choice_popup("百度极速版")
    boost_popup = PopupDismissSpec(
        marker=target(
            "百度极速版阅读翻倍推广面板",
            text_locator("阅读翻倍推广标题文本", "送你一个翻倍特权",
                         region=Rect(.25, .27, .77, .31)),
            ocr_locator("阅读翻倍推广标题OCR", "送你一个翻倍特权", mode="exact",
                        region=Rect(.25, .27, .77, .31), confidence=.65),
        ),
        close_target=target(
            "百度极速版关闭阅读翻倍推广",
            replace(desc_locator("阅读翻倍推广关闭描述", "关闭"), region=Rect(.79, .25, .86, .29)),
            ocr_locator("阅读翻倍推广关闭OCR", r"^[×Xx✕✖]$", mode="regex",
                        region=Rect(.79, .25, .86, .29), confidence=.3),
            coordinate_locator("阅读翻倍推广右上关闭坐标", Point(.827, .269)),
        ),
    )
    leave_prompt = PopupDismissSpec(
        marker=target(
            "百度极速版离开挽留弹窗",
            text_locator("极速版确定离开文本", "确定要离开吗", region=Rect(.33, .358, .67, .39)),
            ocr_locator("极速版确定离开局部OCR", "确定要离开吗", mode="exact",
                        region=Rect(.33, .358, .67, .39), confidence=.65),
        ),
        close_target=target(
            "百度极速版取消离开挽留",
            text_locator("极速版挽留残忍离开文本", "残忍离开", region=Rect(.39, .63, .62, .66)),
            ocr_locator("极速版挽留残忍离开局部OCR", "残忍离开", mode="exact",
                        region=Rect(.39, .63, .62, .66), confidence=.65),
        ),
    )
    update_popup = PopupDismissSpec(
        marker=target(
            "百度极速版版本更新弹窗",
            activity_locator(
                "版本更新Activity", r"com\.baidu\.searchbox\.update\.UpdateDialogActivity$",
                package_name=package_name,
            ),
            regex_locator("内嵌版本更新标题文本", r"^[Vv]?\s*\d+(?:\.\d+)+\s*升级[啦了]$",
                          region=Rect(.20, .43, .80, .51)),
            ocr_locator("内嵌版本更新标题OCR", r"^[Vv]?\s*\d+(?:\.\d+)+\s*升级[啦了]$", mode="regex",
                        region=Rect(.20, .43, .80, .51), confidence=.65),
        ),
        close_target=target(
            "百度极速版取消版本更新",
            desc_locator("版本更新关闭描述", "关闭"),
            text_locator("版本更新关闭文本", "关闭"),
            ocr_locator("版本更新底部关闭局部OCR", r"^[×Xx✕✖]$", mode="regex",
                        region=Rect(.47, .76, .53, .78), confidence=.3),
        ),
    )
    # 去任务页时广告是干扰；主动观看仍由独立广告状态机与预算管理。
    navigation_ad = PopupDismissSpec(
        marker=ad.start_markers[0],
        close_target=target("百度极速版导航退出广告", *ad_close.locators, *ad_close_fallback.locators),
    )
    navigation_ad_exit = PopupDismissSpec(
        marker=ad.start_markers[0],
        close_target=ad.exit_prompt_close_targets[0],
    )
    # 短剧页吞掉系统 BACK 时，只点本页左下实际可见的返回箭头。
    # 限于去任务页的恢复；正常浏览不退出播放器，也不借用隐藏底栏。
    collection_source_back = PopupDismissSpec(
        marker=target(
            "百度极速版短剧播放器",
            activity_locator("短剧播放器Activity", r"CollectionFlowActivity$",
                             package_name=package_name),
        ),
        close_target=target(
            "百度极速版返回短剧来源页",
            image_locator("短剧左下可见返回箭头", "baidu_lite/player_back.png",
                          region=Rect(.04, .95, .12, .995), confidence=.95),
        ),
    )
    return AppSpec(
        identity=AppIdentity(
            "baidu_lite",
            package_name,
            "百度极速版",
            "1.0.0",
            {"shared_wallet_key": "baidu_rewards"},
        ),
        display_name="百度极速版",
        navigation=NavigationSpec(
            # 主页面与沉浸视频流分开判断，任务入口只存在于带底栏的主页面。
            home_marker=bottom_bar,
            home_tab=home_tab,
            task_entry=task_entry,
            task_marker=task_marker,
            launch_intercepts=(tutorial, update_popup, leave_prompt, chest_choice, boost_popup),
            # 该弹窗也会在浏览途中出现，不能只在进入视频页时检查一次。
            home_intercepts=(tutorial, continuous_watch_popup, update_popup, leave_prompt, navigation_ad_exit, navigation_ad, chest_choice, boost_popup),
            task_intercepts=(update_popup, leave_prompt, navigation_ad_exit, navigation_ad, chest_choice, boost_popup, collection_source_back),
            task_preserve=(_signin_panel().marker,),
            reselect_home_tab=True,
            select_home_tab_before_task=False,
            task_recovery_back_attempts=4,
            home_page=PageSpec(
                "baidu_lite.main",
                package_name,
                (bottom_bar,),
                # 新版 VideoTabActivity 也保留完整底栏；仍需真实底栏证明入口存在。
                activity_patterns=(r"(?:Main|VideoTab)Activity$",),
                observation_profile=profile,
            ),
            task_page=PageSpec(
                "baidu_lite.task",
                package_name,
                (task_marker,),
                observation_profile=profile,
            ),
        ),
        check_in=CheckInSpec(
            # 新版完成面板只有右上叉号；确认后返回关闭，避免遮挡后续奖励与余额。
            close_with_back=True,
            stages=(
                CheckInStageSpec(
                    "打开签到面板",
                    (
                        target(
                            "百度极速版签到按钮",
                            text_locator("去签到文本", "去签到"),
                            text_locator("立即签到文本", "立即签到", priority=21),
                            ocr_locator("去签到OCR", "去签到", confidence=0.45),
                        ),
                    ),
                    commit_action=False,
                    reopen_for_confirmation=True,
                ),
                CheckInStageSpec(
                    "领取今日奖励",
                    (
                        target(
                            "百度极速版领取今日奖励",
                            text_locator("领取今日奖励文本", "领取今日奖励"),
                            ocr_locator(
                                "领取今日奖励OCR",
                                "领取今日奖励",
                                mode="exact",
                                region=Rect(0.15, 0.62, 0.85, 0.78),
                                confidence=0.45,
                            ),
                        ),
                    ),
                ),
                CheckInStageSpec(
                    "直接领取签到奖励",
                    (
                        target(
                            "百度极速版签到奖励直接领取",
                            text_locator("直接领取文本", "直接领取"),
                            ocr_locator(
                                "直接领取OCR",
                                "直接领取",
                                mode="exact",
                                confidence=0.45,
                            ),
                        ),
                    ),
                    state_markers=(
                        target(
                            "百度极速版签到奖励弹窗",
                            text_locator("今日签到奖励文本", "今日签到+", contains=True),
                            ocr_locator("今日签到奖励OCR", "今日签到+", confidence=0.45),
                        ),
                    ),
                ),
            ),
            success_targets=(
                target(
                    "百度极速版签到成功",
                    text_locator("已签到文本", "已签到", contains=True),
                    text_locator("明日签到文本", "明日签到", contains=True, priority=22),
                    ocr_locator(
                        "新版签到结果弹窗OCR",
                        r"(?:明日签到|今日已签到|签到成功)",
                        mode="regex",
                        region=Rect(0.08, 0.12, 0.92, 0.30),
                        confidence=0.4,
                        priority=82,
                    ),
                    ocr_locator(
                        "任务页明日签到OCR",
                        "明日签到",
                        mode="contains",
                        region=Rect(0.04, 0.62, 0.96, 0.80),
                        confidence=0.4,
                        priority=83,
                    ),
                    required=True,
                ),
            ),
            close_target=target(
                "百度极速版签到奖励直接领取",
                text_locator("直接领取文本", "直接领取"),
                text_locator("新版签到结果确认文本", "我知道了", priority=21),
                ocr_locator("直接领取OCR", "直接领取", mode="exact", confidence=0.45),
                ocr_locator(
                    "新版签到结果确认OCR",
                    "我知道了",
                    mode="exact",
                    region=Rect(0.16, 0.68, 0.84, 0.82),
                    confidence=0.45,
                    priority=81,
                ),
            ),
        ),
        balance=BalanceSpec(
            assets=(
                BalanceAssetSpec(
                    "cash",
                    "现金",
                    target(
                        "百度极速版现金余额",
                        ocr_locator(
                            "现金余额OCR",
                            r"^\d+(?:\.\d+)?$",
                            mode="regex",
                            region=Rect(0.36, 0.09, 0.68, 0.17),
                            confidence=0.4,
                        ),
                    ),
                    scale=2,
                    unit="元",
                ),
                BalanceAssetSpec(
                    "coin",
                    "金币",
                    target(
                        "百度极速版金币余额",
                        ocr_locator(
                            "金币余额OCR",
                            r"^\d+$",
                            mode="regex",
                            region=Rect(0.04, 0.09, 0.36, 0.17),
                            confidence=0.4,
                        ),
                    ),
                    unit="金币",
                ),
            ),
            page_marker=balance_header("百度极速版"),
        ),
        withdrawal=WithdrawalSpec(
            entry_sequence=(
                target(
                    "百度极速版提现入口",
                    text_locator("去提现按钮文本", "去提现"),
                    ocr_locator(
                        "去提现按钮OCR",
                        "去提现",
                        mode="exact",
                        region=Rect(0.68, 0.08, 1.0, 0.22),
                        confidence=0.45,
                    ),
                ),
            ),
            available_region=Rect(0.25, 0.12, 0.72, 0.25),
            minimum_region=Rect(0.03, 0.30, 0.95, 0.72),
            details_region=Rect(0.03, 0.27, 0.97, 0.90),
        ),
        ad=ad,
        ad_entry=target(
            "百度极速版广告奖励入口",
            text_locator(
                "广告去完成按钮文本",
                "去完成",
                region=Rect(0.65, 0.47, 0.98, 0.67),
            ),
            ocr_locator(
                "广告去完成按钮OCR",
                "去完成",
                mode="exact",
                region=Rect(0.65, 0.47, 0.98, 0.67),
                confidence=0.45,
            ),
            text_locator("看广告赚钱文本", "看广告赚钱", contains=True, priority=30),
            ocr_locator("看广告赚钱OCR", "看广告赚钱", confidence=0.45, priority=80),
        ),
        duration_reward=None,
        content=VideoContentSpec(
            feed_marker=video_page,
            item_identity_targets=(target(
                "百度极速版短剧集数身份",
                regex_locator("短剧集数身份", r"第\s*\d+\s*集.*[共全]\s*\d+\s*集",
                              region=Rect(0.0, 0.82, 0.78, 0.92)),
                ocr_locator("短剧集数身份OCR", r"第\s*\d+\s*集.*[共全]\s*\d+\s*集", mode="regex",
                            region=Rect(0.0, 0.82, 0.78, 0.92), confidence=0.4),
            ),),
            ad_markers=(
                text_target("百度极速版视频广告标记", "广告", contains=True),
                text_target("百度极速版视频下载标记", "立即下载", contains=True),
                text_target("百度极速版视频详情标记", "查看详情", contains=True),
            ),
            normal_markers=(video_page,),
            long_markers=(
                target(
                    "百度极速版长视频标记",
                    text_locator("百度选集文本", "选集", contains=True),
                    ocr_locator(
                        "百度选集OCR",
                        "选集",
                        mode="exact",
                        region=Rect(0.05, 0.88, 0.52, 1.0),
                        confidence=0.4,
                    ),
                ),
            ),
            interaction=InteractionSpec(),
        ),
        observation_profile=profile,
    )


@dataclass(frozen=True, slots=True)
class BaiduCheckInNavigator:
    """签到位于任务页下方，复用有界查找，不把一次滑动当成已找到。"""

    spec: AppSpec
    task_page: TaskPagePopupNavigator

    @navigation_operation
    def __call__(self, context: AppContext) -> bool:
        check_in = self.spec.check_in
        if check_in is None:
            return False
        targets = tuple(check_in.success_targets) + tuple(
            target for stage in check_in.stages for target in stage.action_targets
        )
        reached = self.task_page(context)
        # 签到弹窗可能完全遮住任务页标记，但可执行动作本身足以证明已到签到流程。
        if not reached and context.actions.resolve_many(
            targets,
            include_screenshot=context.actions.needs_screenshot(targets),
        ) is None:
            return False
        scoped = replace(self.spec, navigation=replace(
            self.spec.navigation,
            task_intercepts=(*self.spec.navigation.task_intercepts, *self.task_page.popups),
        ))
        # 每次滚动后重新定位，已出现的提交面板立即交给签到状态机。
        # 查找失败仍由状态机保留当前判断帧，不能伪造签到完成。
        CheckInTask(scoped, self.task_page)._find_check_in_row(context, check_in, action_max_y=.70)
        return True


@dataclass(frozen=True, slots=True)
class BaiduCoinPoolRewardTask:
    """聚财面板的免费档独立领取，不能把选择面板当成广告播放页。"""

    spec: AppSpec
    navigation: NavigationController

    @staticmethod
    def targets():
        return (
            target("百度极速版聚财金币已备好",
                   regex_locator("聚财金币标题文本", r"^\d+\s*金币已备好[!！]?$",
                                 region=Rect(.16, .215, .85, .265)),
                   ocr_locator("聚财金币标题OCR", r"^\d+\s*金币已备好[!！]?$", mode="regex",
                               region=Rect(.16, .215, .85, .265), confidence=.45)),
            target("百度极速版聚财免费领取",
                   text_locator("聚财直接领取文本", "直接领取", region=Rect(.18, .68, .83, .76)),
                   ocr_locator("聚财直接领取OCR", "直接领取", mode="exact",
                               region=Rect(.18, .68, .83, .76), confidence=.65)),
        )

    def _visible(self, context, observation):
        return (observation is not None
                and observation.activity.package_name == self.spec.identity.package_name
                and all(context.actions.resolve_in(goal, observation).found for goal in self.targets()))

    def recover_after_ad(self, context):
        observation = context.actions.observe_for(self.targets(), include_screenshot=True)
        if self._visible(context, observation):
            context.emit("navigation.reward.panel_preserved", "保留免费奖励面板",
                         "广告入口出现聚财免费档，保留给独立领取步骤", status="preserved")
            return
        self.navigation.recover_home(context)

    def run(self, context):
        action = "coin_pool_reward"
        status = context.daily_action_status(action)
        if status is DailyActionStatus.CONFIRMED:
            return StepOutcome(WorkflowStatus.ALREADY_DONE, "今天已确认聚财基础金币")
        if status is not DailyActionStatus.NOT_STARTED:
            return StepOutcome.unconfirmed("聚财基础金币已提交待确认，不重复领取")
        goals = self.targets()
        receipt = target(
            "百度极速版聚财领取回执",
            regex_locator("聚财到账文本", r"^(?:金币到账|领取成功|恭喜获得)(?:\s*\d+\s*金币)?$"),
            ocr_locator("聚财到账OCR", r"^(?:金币到账|领取成功|恭喜获得)(?:\s*\d+\s*金币)?$",
                        mode="regex", region=Rect(.10, .15, .90, .75), confidence=.65),
        )
        observation = context.actions.observe_for(goals, include_screenshot=True)
        if not self._visible(context, observation):
            return StepOutcome.skipped("当前没有已确认的聚财免费领取面板")
        resolved = context.actions.resolve_in(goals[1], observation)
        context.mark_daily_action(action, DailyActionStatus.PENDING_CONFIRMATION,
                                  evidence_target_id=goals[0].target_id)
        if not context.actions.tap_resolved(resolved.target):
            context.mark_daily_action(action, DailyActionStatus.UNCERTAIN)
            return StepOutcome.unconfirmed("聚财免费领取输入未确认，保留提交记录")
        last = observation
        def received(current):
            nonlocal last
            if current is not None:
                last = current
            return current if (current is not None
                and current.activity.package_name == self.spec.identity.package_name
                and not context.actions.resolve_in(goals[0], current).found
                and context.actions.resolve_in(receipt, current).found) else None
        confirmed = context.actions.wait_until((goals[0], receipt), received, timeout=8)
        if confirmed is None:
            context.mark_daily_action(action, DailyActionStatus.UNCERTAIN)
            artifacts = context.diagnostics.capture("百度聚财免费领取待确认", observation=last) if last else ()
            return StepOutcome.unconfirmed("聚财基础金币已提交，尚未取得到账回执", artifacts=artifacts)
        context.mark_daily_action(action, DailyActionStatus.CONFIRMED,
                                  evidence_target_id=receipt.target_id)
        context.record_reward("baidu_coin_pool", "聚财基础金币已取得到账回执",
                              workflow_id="daily", step_id="领取聚财基础金币",
                              evidence_target_id=receipt.target_id)
        return StepOutcome.success("聚财基础金币免费领取完成")


@dataclass(frozen=True, slots=True)
class BaiduLiteWorkflowBuilder:
    base: DailyWorkflowBuilder
    coin_pool: BaiduCoinPoolRewardTask

    @property
    def tasks(self):
        return self.base.tasks

    @property
    def navigation(self):
        return self.base.navigation

    def build(self, context):
        definition = self.base.build(context)
        steps = list(definition.steps)
        index = next((i for i, step in enumerate(steps) if step.step_id == "记录余额"), len(steps))
        steps.insert(index, StepDefinition(
            "领取聚财基础金币", "领取聚财基础金币", self.coin_pool.run,
            task_scope=TaskScope.FULL_ONLY,
        ))
        return replace(definition, steps=tuple(steps))


@dataclass(frozen=True, slots=True)
class BaiduChestRewardTask:
    """处理任务页右下角宝箱及当前版本的二选一奖励。"""

    spec: AppSpec
    task_page: TaskPagePopupNavigator

    @staticmethod
    def _boost_reward_target():
        return target(
            "百度极速版翻倍特权广告",
            text_locator("翻倍特权广告文本", "看广告立即领特权"),
            ocr_locator(
                "翻倍特权广告OCR",
                "看广告立即领特权",
                confidence=0.45,
            ),
        )

    def run(self, context: AppContext) -> StepOutcome:
        choice = chest_choice_popup(self.spec.display_name).marker
        if context.actions.exists(choice, timeout=0):
            return self._claim_free_choice(context, choice)
        if not self.task_page(context):
            return StepOutcome.failure("领取百度宝箱时无法进入任务页")
        chest = target(
            "百度极速版任务页右下角宝箱",
            text_locator("宝箱奖励文本", "点击宝箱领奖励"),
            ocr_locator(
                "宝箱奖励OCR",
                "点击宝箱领奖励",
                region=Rect(0.72, 0.72, 1.0, 0.92),
                confidence=0.45,
            ),
        )
        if not context.actions.tap_target(chest, timeout=1.5):
            return StepOutcome.skipped("当前没有可领取的百度宝箱")
        context.timing.operation_delay()

        if context.actions.exists(choice, timeout=3):
            return self._claim_free_choice(context, choice)

        video_choice = target(
            "百度极速版看视频宝箱",
            text_locator("选择999金币文本", "选999金币"),
            text_locator("看视频开宝箱文本", "看视频开宝箱", priority=21),
            ocr_locator("选择999金币OCR", "选999金币", confidence=0.45),
            coordinate_locator("看视频宝箱坐标", Point(0.73, 0.57)),
        )
        if self.spec.ad is None:
            return StepOutcome.failure("百度宝箱缺少广告处理规格")
        outcome = run_optional_ad(
            context, self.spec.ad, "百度任务页宝箱",
            lambda: context.actions.tap_target(video_choice, timeout=2.0),
        )
        if outcome.status is WorkflowStatus.SKIPPED:
            context.actions.press(SystemKey.BACK)
            return outcome

        # 当前版本会在首段广告退出后提供一次明确的翻倍特权广告。
        # 只有识别到按钮才继续，避免用坐标误触任务页上的其他奖励。
        boost_target = self._boost_reward_target()
        if outcome.status is WorkflowStatus.SUCCESS and context.actions.exists(boost_target, timeout=1.5):
            boost_outcome = run_optional_ad(
                context, self.spec.ad, "百度宝箱翻倍特权",
                lambda: context.actions.tap_target(boost_target, timeout=1.0),
            )
            if boost_outcome.status is WorkflowStatus.SUCCESS:
                context.record_reward(
                    "baidu_chest_boost",
                    "百度任务页宝箱翻倍特权已确认",
                    workflow_id="daily",
                    step_id="领取任务页宝箱",
                )
                return StepOutcome.success("百度任务页宝箱及翻倍特权领取完成")
            if boost_outcome.status is WorkflowStatus.SKIPPED:
                context.actions.press(SystemKey.BACK)
            else:
                return StepOutcome(
                    WorkflowStatus.PARTIAL,
                    "百度宝箱已观看，翻倍特权广告到账状态未完全确认",
                    {
                        "ad_message": outcome.message,
                        "boost_ad_message": boost_outcome.message,
                    },
                )

        if outcome.status is WorkflowStatus.SUCCESS:
            context.record_reward(
                "baidu_chest",
                "百度任务页宝箱奖励已确认",
                workflow_id="daily",
                step_id="领取任务页宝箱",
            )
            return StepOutcome.success("百度任务页宝箱领取完成")
        if outcome.status is WorkflowStatus.PARTIAL:
            return StepOutcome(
                WorkflowStatus.PARTIAL,
                "百度宝箱广告已观看，但到账状态未完全确认",
                {"ad_message": outcome.message},
            )
        return StepOutcome(
            WorkflowStatus.PARTIAL,
            "百度宝箱广告已进入播放，但退出或到账状态未完全确认",
            {"ad_message": outcome.message},
        )

    def _claim_free_choice(self, context: AppContext, choice) -> StepOutcome:
        """二选一面板优先免费档，广告待确认不影响独立免费奖励。"""
        direct = target(
            "百度极速版宝箱免费金币",
            regex_locator("宝箱免费选项文本", r"^选\s*\d+\s*金币$", region=Rect(.08, .52, .47, .61)),
            ocr_locator("宝箱免费选项OCR", r"^选\s*\d+\s*金币$", mode="regex",
                        region=Rect(.08, .52, .47, .61), confidence=.65),
        )
        receipt = target(
            "百度极速版免费宝箱到账",
            regex_locator("免费宝箱到账文本", r"(?:恭喜获得|已获得|领取成功)\s*\+?\s*\d+\s*金币"),
            ocr_locator("免费宝箱到账OCR", r"(?:恭喜获得|已获得|领取成功)\s*\+?\s*\d+\s*金币",
                        mode="regex", region=Rect(.08, .20, .92, .75), confidence=.5),
            regex_locator("免费宝箱冷却文本", r"^\d{1,2}:\d{2}(?:后(?:开|领)?|开|领)?$", region=Rect(.70, .72, 1, .94)),
            ocr_locator("免费宝箱冷却OCR", r"^\d{1,2}:\d{2}(?:后(?:开|领)?|开|领)?$", mode="regex",
                        region=Rect(.70, .72, 1, .94), confidence=.5),
        )
        record = context.daily_value("free_chest_submission")
        if isinstance(record, dict) and record.get("value", {}).get("pending"):
            return StepOutcome.unconfirmed("此前免费宝箱已提交，等待到账凭据，不重复领取")
        resolved = context.actions.resolve(direct, timeout=0)
        if not resolved.found or resolved.target is None:
            return StepOutcome.skipped("宝箱选择面板没有明确的免费领取选项")
        context.mark_daily("free_chest_submission", {"pending": True, "evidence": resolved.target.evidence})
        if not context.actions.tap_resolved(resolved.target):
            return StepOutcome.unconfirmed("免费宝箱点击结果未确认，停止重复提交")
        last_observation = None
        def received(current):
            nonlocal last_observation
            if current.screenshot is not None:
                last_observation = current
            return current if (
                not context.actions.resolve_in(choice, current).found
                and context.actions.resolve_in(receipt, current).found
            ) else None
        observation = context.actions.wait_until((choice, receipt), received, timeout=8)
        if observation is None:
            artifacts = context.diagnostics.capture(
                "百度免费宝箱待确认", observation=last_observation,
            ) if last_observation is not None else ()
            outcome = StepOutcome.unconfirmed("免费宝箱已提交，但尚未取得到账或冷却凭据")
            return StepOutcome(outcome.status, outcome.message, outcome.outputs, artifacts)
        context.mark_daily("free_chest_submission", {"pending": False})
        context.record_reward("baidu_free_chest", "百度免费宝箱到账已确认",
                              workflow_id="daily", step_id="领取任务页宝箱",
                              evidence_target_id=receipt.target_id)
        return StepOutcome.success("百度免费宝箱领取完成")


@dataclass(frozen=True, slots=True)
class BaiduPendingRewardTask:
    """只领取“看文章视频”一栏中已经达标的红包。"""

    task_page: TaskPagePopupNavigator

    def run(self, context: AppContext) -> StepOutcome:
        return BaiduContentRewardTask(self.task_page.navigation.spec, self.task_page).run(context)


@dataclass(frozen=True, slots=True)
class BaiduLiteNavigationController(NavigationController):
    """恢复视频来源页与任务列表位置，复用公共导航和预算。"""

    video_popups: tuple[PopupDismissSpec, ...] = ()

    @classmethod
    def find_popup_close_in(cls, context: AppContext, popups, observation):
        close = NavigationController.find_popup_close_in(context, popups, observation)
        if close is not None:
            return close
        close = cls._embedded_player_back_in(context, popups, observation)
        if close is not None:
            return close
        # 选集层也可能在任务入口点击后才出现；在公共等待链的当前帧处理，
        # 避免只有 go_home 开头检查一次，随后不断按被面板吞掉的返回键。
        return cls._episode_picker_close_in(context, observation)

    @staticmethod
    def _embedded_player_back_in(context: AppContext, popups, observation):
        # 新版也在 MainActivity 播放短剧。仅在去任务页的规则中，复用当前
        # 画面确认箭头和两个播放器按钮；不把主页面身份本身当作播放器。
        if (observation.activity.package_name != 'com.baidu.searchbox.lite'
                or not observation.activity.activity_name.endswith('MainActivity')):
            return None
        source = next((popup.close_target for popup in popups
                       if popup.close_target.target_id == '百度极速版返回短剧来源页'), None)
        if source is None:
            return None
        arrow = context.actions.resolve_in(source, observation)
        if not arrow.found:
            return None
        tabs = tuple(target(
            f"百度极速版内嵌播放器{word}",
            ocr_locator(f"内嵌播放器{word}OCR", word, mode="exact", region=region, confidence=.65),
        ) for word, region in (
            ("选集", Rect(.15, .95, .50, .995)),
            ("下一集", Rect(.52, .95, .93, .995)),
        ))
        return arrow.target if all(context.actions.resolve_in(tab, observation).found for tab in tabs) else None

    @navigation_operation
    def go_task_page(self, context: AppContext) -> bool:
        restore_rewards_header(context, self.spec, scrolled_only=True)
        if not NavigationController.go_task_page(self, context):
            return False
        restore_rewards_header(context, self.spec, scrolled_only=True)
        return True

    @navigation_operation
    def go_home(self, context: AppContext, *, select_tab: bool = False) -> bool:
        collection = target(
            "百度极速版全屏剧集来源页",
            activity_locator("全屏剧集Activity", r"CollectionFlowActivity$",
                             package_name=self.spec.identity.package_name),
        )
        current = context.actions.observe(include_ui_tree=False, include_screenshot=False)
        closed = self._dismiss_episode_picker(context, current)
        if closed:
            self.emit_popup_dismissed(context, closed)
            current = context.actions.observe(include_ui_tree=False, include_screenshot=False)
        blockers = (self.spec.navigation.task_marker, *self.spec.navigation.task_preserve,
                    *(p.marker for p in self.spec.navigation.home_intercepts if p.marker is not None),
                    *(() if self.spec.ad is None else self.spec.ad.start_markers))
        if (select_tab and current is not None
                and current.activity.package_name == self.spec.identity.package_name
                and self.spec.video is not None):
            # 浏览的目标就是视频流；沉浸播放时没有主页底栏也可以继续看。
            # 回任务页仍走下方来源恢复，不把播放器底部“选集”当成主页标签。
            visual = context.actions.with_screenshot(current)
            if (visual is not None
                    and visual.activity.package_name == self.spec.identity.package_name
                    and context.actions.resolve_in(self.spec.video.feed_marker, visual).found
                    and not any(context.actions.resolve_in(marker, visual).found for marker in blockers)):
                context.emit("navigation.video.resumed", "继续已有视频流",
                             "当前已在视频流，继续浏览", workflow_id="daily", status="success",
                             data={"observation_id": visual.observation_id})
                return True
        fullscreen = current is not None and context.actions.resolve_in(collection, current).found
        if (not select_tab and current is not None and not fullscreen
                and current.activity.package_name == self.spec.identity.package_name
                and current.activity.activity_name.endswith("MainActivity")):
            # 新版播放器也复用 MainActivity，原生树可能保留已经隐藏的底栏节点。
            # 返回任务页前必须用当前画面确认底栏，不能直接点底部的“选集/下一集”。
            visible_footer = replace(self.spec.navigation.home_marker, locators=tuple(
                locator for locator in self.spec.navigation.home_marker.locators
                if locator.kind is LocatorKind.OCR_TEXT
            ))
            video = self.spec.video
            visual = context.actions.with_screenshot(current)
            if (visual is not None and context.actions.resolve_in(visible_footer, visual).found
                    and not any(p.marker is not None and context.actions.resolve_in(p.marker, visual).found
                                for p in self.spec.navigation.home_intercepts)):
                return True
            fullscreen = bool(
                visual is not None and video is not None
                and context.actions.resolve_in(video.feed_marker, visual).found
                and not context.actions.resolve_in(visible_footer, visual).found
            )
            if fullscreen:
                if not context.actions.press(SystemKey.BACK):
                    return False
                restored = context.actions.wait_for_any((visible_footer,), timeout=3)
                if restored is not None:
                    # 复用刚确认的可见底栏；再读一次慢树会错过自动隐藏前的点击窗口。
                    return True
                else:
                    progress = context.step_progress("baidu_lite.player_restore")
                    if progress.get("restarted"):
                        return False
                    progress["restarted"] = True
                    context.emit(
                        "navigation.player.restart", "播放器来源恢复",
                        "播放器返回后底栏仍未显示，本轮重启一次应用恢复任务入口",
                        workflow_id="daily", status="recovering",
                    )
                    self.hard_restart_app(context)
                fullscreen = False  # 已按返回或重启，不再重复返回。
        if fullscreen:
            if not context.actions.press(SystemKey.BACK):
                return False
            context.emit(
                "navigation.player.back", "返回剧集来源页", "离开全屏剧集后恢复主页面底栏",
                workflow_id="daily", status="recovering",
                data={"observation_id": current.observation_id},
            )
            context.timing.operation_delay()
        reached = NavigationController.go_home(self, context, select_tab=select_tab)
        if not select_tab:
            return reached

        self._dismiss_video_popup(context)
        video = self.spec.video
        if video is None:
            return reached
        video_page = PageSpec(
            "baidu_lite.video",
            self.spec.identity.package_name,
            (video.feed_marker,),
        )
        def wait_video() -> bool:
            return context.actions.wait_until(
                (video.feed_marker,),
                lambda observation: observation if context.actions.match_page(
                    video_page, observation=observation, visual_fallback=False,
                ).matched and not any(context.actions.resolve_in(marker, observation).found
                                      for marker in blockers) else None,
                timeout=max(0.0, float(context.option("page_ready_timeout_seconds", 12.0))),
            ) is not None

        if wait_video():
            return True
        if not reached:
            return False

        # 仅在真实底栏仍存在时补点；播放器底部同一坐标可能是“选集”。
        home_tab = self.spec.navigation.home_tab
        visible_tab = replace(home_tab, locators=tuple(
            locator for locator in home_tab.locators if locator.kind is not LocatorKind.COORDINATE
        ))
        if not context.actions.tap_target(visible_tab, timeout=2.0):
            return False
        context.wait_for_page()
        self._dismiss_video_popup(context)
        return wait_video()

    def _dismiss_episode_picker(self, context: AppContext, current) -> str | None:
        if (current is None or current.activity.package_name != self.spec.identity.package_name
                or not current.activity.activity_name.endswith("CollectionFlowActivity")):
            return None
        # 选集面板会吞掉 BACK；先确认实际画面中的两个页签，再关闭面板。
        # 不采用播放器树里可能残留的隐藏节点，也不点击底部“选集”打开它。
        visual = current if current.screenshot is not None else context.actions.with_screenshot(current)
        if visual is None or visual.activity != current.activity:
            return None
        close = self._episode_picker_close_in(context, visual)
        if close is None or not context.actions.tap_resolved(close):
            return None
        context.timing.operation_delay()
        return close.target_id

    @staticmethod
    def _episode_picker_close_in(context: AppContext, visual):
        if (visual.activity.package_name != 'com.baidu.searchbox.lite'
                or not visual.activity.activity_name.endswith('CollectionFlowActivity')):
            return None
        tabs = tuple(target(
            f"百度极速版选集面板{word}",
            ocr_locator(f"选集面板{word}OCR", word, mode="exact", region=region, confidence=.65),
        ) for word, region in (
            ("简介", Rect(.02, .40, .14, .46)),
            ("选集", Rect(.15, .40, .30, .46)),
        ))
        if not all(context.actions.resolve_in(tab, visual).found for tab in tabs):
            return None
        close = target("百度极速版关闭选集面板",
                       coordinate_locator("选集面板右上关闭坐标", Point(.95, .32)))
        resolved = context.actions.resolve_in(close, visual)
        return resolved.target

    def _dismiss_video_popup(self, context: AppContext) -> None:
        if not self.video_popups:
            return

        targets = tuple(
            target
            for popup in self.video_popups
            for target in (popup.marker, popup.close_target)
            if target is not None
        )
        observation = context.actions.observe_for(
            targets,
            include_screenshot=context.actions.needs_screenshot(targets),
        )
        if observation is None:
            return
        target_id = self.dismiss_popup_in(context, self.video_popups, observation)
        if target_id is not None:
            self.emit_popup_dismissed(context, target_id)
            context.timing.operation_delay()


def create_plugin() -> ComposedAppPlugin:
    spec = baidu_lite_spec()
    navigation = BaiduLiteNavigationController(spec, spec.navigation.home_intercepts)
    # 浏览时清理两种签到面板；签到本身仍保留待领取面板和完成凭据。
    content_popups = (*spec.navigation.home_intercepts, _signin_panel(), _completed_signin_panel())
    content_navigation = replace(
        navigation, spec=replace(spec, navigation=replace(spec.navigation, home_intercepts=content_popups)),
        video_popups=content_popups,
    )
    automatic_reward = PopupDismissSpec(
        marker=text_target("百度极速版自动奖励弹窗", "恭喜获得", contains=True),
        close_target=target(
            "百度极速版自动奖励弹窗关闭",
            coordinate_locator("自动奖励右上角关闭坐标", Point(0.82, 0.335)),
        ),
    )
    notification_popup = PopupDismissSpec(
        marker=target(
            "百度极速版金币通知弹窗",
            text_locator("订阅金币通知文本", "订阅金币通知", contains=True),
            ocr_locator("订阅金币通知OCR", "订阅金币通知", confidence=0.45),
        ),
        close_target=target(
            "百度极速版金币通知暂不订阅",
            text_locator("我再想想文本", "我再想想"),
            ocr_locator("我再想想OCR", "我再想想", mode="exact", confidence=0.45),
        ),
    )
    treasure_popup = PopupDismissSpec(
        marker=target(
            "百度极速版寻宝弹窗",
            text_locator("寻宝得现金文本", "寻宝得现金", contains=True),
            ocr_locator("寻宝得现金OCR", "寻宝得现金", confidence=0.45),
        ),
        close_target=target(
            "百度极速版寻宝弹窗关闭",
            coordinate_locator("寻宝弹窗右上角关闭坐标", Point(0.87, 0.195)),
        ),
    )
    newcomer_popup = PopupDismissSpec(
        marker=target(
            "百度极速版七天新人奖励弹窗",
            text_locator("开心收下文本", "开心收下"),
            ocr_locator("开心收下OCR", "开心收下", mode="exact", confidence=0.45),
        ),
        close_target=target(
            "百度极速版七天新人奖励弹窗关闭",
            coordinate_locator("七天新人奖励右上角关闭坐标", Point(0.85, 0.255)),
        ),
    )
    coin_pool_popup = PopupDismissSpec(
        marker=target(
            "百度极速版瓜分金币弹窗",
            text_locator("瓜分百亿金币文本", "瓜分百亿金币", contains=True),
            ocr_locator("瓜分百亿金币OCR", "瓜分百亿金币", confidence=0.45),
        ),
        close_target=target(
            "百度极速版瓜分金币弹窗关闭",
            coordinate_locator("瓜分金币右上角关闭坐标", Point(0.89, 0.195)),
        ),
    )
    check_in_challenge_popup = PopupDismissSpec(
        marker=target(
            "百度极速版连续打卡挑战弹窗",
            text_locator("打卡白拿现金文本", "打卡白拿", contains=True),
            ocr_locator("打卡白拿现金OCR", "打卡白拿", confidence=0.45),
        ),
        close_target=target(
            "百度极速版连续打卡挑战关闭",
            coordinate_locator("连续打卡挑战右上角关闭坐标", Point(0.89, 0.14)),
        ),
    )
    task_page = TaskPagePopupNavigator(
        navigation,
        (
            automatic_reward,
            notification_popup,
            treasure_popup,
            newcomer_popup,
            coin_pool_popup,
            check_in_challenge_popup,
        ),
        max_dismissals=6,
        check_after_entry=True,
    )
    # 签到先读取完成凭据；其他步骤再关闭结果层，避免遮住已达标红包。
    reward_task_page = replace(task_page, popups=(_completed_signin_panel(), *task_page.popups))
    pending = BaiduPendingRewardTask(reward_task_page)
    chest = BaiduChestRewardTask(spec, reward_task_page)
    coin_pool = BaiduCoinPoolRewardTask(spec, navigation)
    tasks = create_daily_task_set(
        spec,
        navigation=navigation,
        task_page_navigator=reward_task_page,
        content_handler=VideoContentTask(spec.identity, spec.video, content_navigation).run,
    )
    tasks = replace(
        tasks,
        ad_reward=AdRewardTask(spec, reward_task_page, coin_pool.recover_after_ad).run,
        # 弹窗可在导航结束后才出现，签到状态循环也使用相同干扰规则。
        check_in=CheckInTask(
            replace(spec, navigation=replace(
                spec.navigation, task_intercepts=(*spec.navigation.task_intercepts, *task_page.popups),
            )),
            BaiduCheckInNavigator(spec, task_page),
        ).run,
    )
    plugin = create_daily_plugin(
        spec,
        navigation=navigation,
        tasks=tasks,
        ready_steps=lambda _: (StepDefinition(
            "领取已有内容红包", "领取已有达标内容红包", pending.run,
            recovery=navigation.recover_home, task_scope=TaskScope.FULL_ONLY,
        ),),
        extra_steps=lambda _: (
            StepDefinition(
                "领取内容红包", "领取已达标内容红包", pending.run,
                recovery=navigation.recover_home, task_scope=TaskScope.FULL_ONLY,
            ),
            StepDefinition(
                "领取任务页宝箱",
                "领取任务页右下角宝箱",
                chest.run,
                recovery=navigation.recover_home,
                task_scope=TaskScope.FULL_ONLY,
            ),
        ),
    )
    return ComposedAppPlugin(spec, BaiduLiteWorkflowBuilder(plugin.workflow, coin_pool))
