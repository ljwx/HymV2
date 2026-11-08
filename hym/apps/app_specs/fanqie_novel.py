"""
番茄免费小说业务核对说明

每日流程：启动 -> 签到/阅读随机先后 -> 按概率看广告 -> 记录余额和提现门槛。

任务与限制：
- 主线选择小说阅读，不用短视频替代；进入书籍后横向翻页，页数和停留时间均由配置控制。
- 签到每天只提交一次，广告退出后仍需明确签到完成文案；入口消失不代表到账。
- 广告失败只结束当前广告任务，不阻断阅读和余额记录。

页面与状态标记：
- 首页底栏“书城”，书籍卡片 ID 为 gb1；阅读页优先识别 ReaderActivity，再用文字兜底。
- 任务入口为底栏“赚钱”，任务页包含“福利中心/签到领金币”。
- 签到弹窗的“看视频签到”按钮可能由画布渲染，需用 OCR 识别；宝箱和已完成阅读奖励优先免费领取。
- 广告只匹配“看视频赚金币”；通用“立即领取”可能是新人礼，不能当广告入口。
- 同一状态出现新 ID 或文案时，在原 target 内追加 locator，不要改 target_id。
"""

from __future__ import annotations

from collections.abc import Callable

from dataclasses import dataclass, replace

from hym.apps.app_specs.common import TaskPagePopupNavigator, text_target
from hym.apps.plugin import ComposedAppPlugin, create_daily_plugin, create_daily_task_set
from hym.apps.specs import (
    AdExitStrategy,
    AdSpec,
    AppSpec,
    BalanceAssetSpec,
    BalanceSpec,
    CheckInSpec,
    CheckInStageSpec,
    NavigationSpec,
    NewsContentSpec,
    PopupDismissSpec,
    WithdrawalSpec,
)
from hym.apps.targets import (
    activity_locator,
    coordinate_locator,
    id_locator,
    ocr_locator,
    query_locator,
    regex_locator,
    target,
    text_locator,
)
from hym.core.control import TaskScope
from hym.core.models import AppIdentity, Point, Rect, SwipeGesture, SystemKey, UiTreeSource, WorkflowStatus
from hym.core.pages import ObservationProfile, PageSpec
from hym.core.targets import TargetSpec
from hym.runtime.ads import AdStateMachine
from hym.runtime.reward_policy import content_budget, run_optional_ad
from hym.runtime.context import AppContext, DailyActionStatus
from hym.runtime.navigation import NavigationController
from hym.runtime.navigation_budget import navigation_operation
from hym.runtime.rewards import BalanceTask, CheckInTask
from hym.runtime.workflow import StepDefinition, StepOutcome


def _audio_reader_marker() -> TargetSpec:
    return target(
        "番茄小说真人讲书页标记",
        activity_locator(
            "真人讲书Activity",
            r"component\.audio\.impl\.ui\.page\.AudioPlayActivity$",
            package_name="com.dragon.read",
            priority=5,
        ),
        text_locator("边听边读文本", "边听边读", priority=21),
    )


def _reading_reward_panel() -> TargetSpec:
    return target(
        "番茄小说阅读奖励选择面板",
        text_locator("阅读奖励选择标题文本", "恭喜你获得阅读奖励"),
        ocr_locator("阅读奖励选择标题OCR", "恭喜你获得阅读奖励", mode="exact",
                    region=Rect(.20, .26, .82, .34), confidence=.4),
    )


def _chest_choice_panel() -> TargetSpec:
    return target(
        "番茄小说宝箱基础奖励选择面板",
        text_locator("宝箱基础选择标题文本", "请选择宝箱奖励"),
        ocr_locator("宝箱基础选择标题窄区OCR", "请选择宝箱奖励", mode="exact",
                    region=Rect(.20, .28, .80, .33), confidence=.4, priority=79),
        ocr_locator("宝箱基础选择标题OCR", "请选择宝箱奖励", mode="exact",
                    region=Rect(.15, .20, .85, .40), confidence=.35),
    )


def _reservation_popup() -> PopupDismissSpec:
    return PopupDismissSpec(
        marker=target(
            "番茄小说预约礼包弹窗",
            text_locator("预约礼包按钮文本", "预约最高领", contains=True),
            ocr_locator("预约礼包标题OCR", "今日预约明日领取", mode="exact",
                        region=Rect(.14, .26, .86, .31), confidence=.4),
            ocr_locator("预约礼包提示OCR", "恭喜获得预约礼包", mode="exact",
                        region=Rect(.20, .22, .80, .26), confidence=.4),
            ocr_locator("十个红包推广标题OCR", r"^送你\s*\d+\s*个红包$", mode="regex",
                        region=Rect(.20, .23, .80, .29), confidence=.4),
        ),
        close_target=target(
            "番茄小说预约礼包弹窗关闭",
            ocr_locator("预约礼包底部关闭OCR", r"^[×Xx✕✖]$", mode="regex",
                        region=Rect(.40, .70, .60, .78), confidence=.3),
            coordinate_locator("预约礼包底部关闭坐标", Point(.50, .74)),
        ),
    )


def _jump_game_popup() -> PopupDismissSpec:
    return PopupDismissSpec(
        marker=target(
            "番茄小说跳一跳活动弹窗",
            text_locator("跳一跳活动文本", "玩跳一跳", contains=True),
            ocr_locator(
                "跳一跳活动OCR", r"玩跳一跳|跳一跳赢大额金币",
                mode="regex", region=Rect(0.15, 0.14, 0.85, 0.36), confidence=0.4,
            ),
        ),
        close_target=target(
            "番茄小说跳一跳活动弹窗关闭",
            query_locator("跳一跳关闭描述", options={"contains_desc": "close button", "clickable": True}),
            ocr_locator(
                "跳一跳底部关闭OCR", r"[×Xx✕✖]", mode="regex",
                region=Rect(0.40, 0.64, 0.60, 0.86), confidence=0.3,
            ),
        ),
    )


def _weekly_sign_in_panel() -> TargetSpec:
    return target(
        "番茄小说七日金币签到面板",
        regex_locator("七日金币签到标题文本", r"^7天签到得\s*\d+\s*金币$",
                      region=Rect(.18, .24, .80, .28)),
        ocr_locator("七日金币签到标题OCR", r"^7天签到得\s*\d+\s*金币$", mode="regex",
                    region=Rect(.18, .24, .80, .28), confidence=.65),
    )


def _sign_in_panel() -> PopupDismissSpec:
    """任务页保留签到面板；离开福利中心阅读时才关闭。"""
    return PopupDismissSpec(
        marker=target(
            "番茄小说今日签到面板",
            text_locator("今日签到可领面板文本", "今日签到可领"),
            ocr_locator("今日签到可领面板OCR", "今日签到可领", mode="exact",
                        region=Rect(.08, .28, .42, .38), confidence=.4),
            *_weekly_sign_in_panel().locators,
        ),
        close_target=target(
            "番茄小说离开签到面板",
            replace(query_locator("签到面板关闭描述", options={"contains_desc": "close button", "clickable": True}),
                    region=Rect(.38, .72, .62, .83)),
            ocr_locator("签到面板底部关闭OCR", r"[×Xx✕✖]", mode="regex",
                        region=Rect(.40, .73, .60, .82), confidence=.3),
            coordinate_locator("签到面板底部关闭坐标", Point(.50, .767)),
        ),
    )


def _shopping_coupon_popup() -> PopupDismissSpec:
    return PopupDismissSpec(
        marker=target(
            "番茄小说惊喜电商券弹窗",
            text_locator("惊喜电商券标题文本", "番茄送你惊喜电商券",
                         region=Rect(.22, .32, .80, .37)),
            ocr_locator("惊喜电商券标题OCR", "番茄送你惊喜电商券", mode="exact",
                        region=Rect(.22, .32, .80, .37), confidence=.5),
        ),
        close_target=target(
            "番茄小说关闭惊喜电商券",
            ocr_locator("惊喜电商券底部关闭OCR", r"^[×Xx✕✖]$", mode="regex",
                        region=Rect(.43, .72, .57, .78), confidence=.3),
            coordinate_locator("惊喜电商券底部关闭坐标", Point(.50, .75)),
        ),
    )


def fanqie_novel_spec() -> AppSpec:
    package_name = "com.dragon.read"
    prefix = f"{package_name}:id/"
    profile = ObservationProfile(UiTreeSource.APPLICATION)
    meal_promotion = PopupDismissSpec(
        marker=target(
            "番茄小说限时加餐活动弹窗",
            regex_locator("限时加餐标题文本", r"吃饭还能赚金币|限时加餐\s*\d+\s*金币|午休一下金币拿下"),
            ocr_locator("限时加餐标题OCR", r"吃饭还能赚金币|限时加餐\s*\d+\s*金币|午休一下金币拿下",
                        mode="regex", region=Rect(.10, .15, .90, .32), confidence=.4),
        ),
        close_target=target(
            "番茄小说关闭限时加餐活动",
            ocr_locator("限时加餐底部关闭OCR", r"[×Xx✕✖]", mode="regex",
                        region=Rect(.40, .79, .60, .90), confidence=.3),
            coordinate_locator("限时加餐底部关闭坐标", Point(.50, .855)),
        ),
    )
    sign_in_panel = _sign_in_panel()

    home_tab = target(
        "番茄小说书城标签",
        id_locator("书城底栏ID", prefix + "aro"),
        text_locator("书城底栏文本", "书城", region=Rect(0.0, 0.90, 0.25, 1.0)),
        ocr_locator("书城底栏OCR", "书城", mode="exact",
                    region=Rect(0.0, 0.90, 0.25, 1.0), confidence=.45),
        required=True,
    )
    # 底栏在其他页面也存在，必须同时看到书城内容；坐标只能用于点击，不能证明页面。
    home_marker = target(
        "番茄小说书城内容标记",
        query_locator("书城书籍卡片ID", priority=10,
                      options={"resource_id": prefix + "gb1", "clickable": True}),
        regex_locator("书城榜单文本", r"^(?:推荐榜|完本榜|热搜榜|完整榜单)$",
                      region=Rect(.02, .14, .98, .36)),
        ocr_locator("书城榜单OCR", r"^(?:推荐榜|完本榜|热搜榜|完整榜单)$", mode="regex",
                    region=Rect(.02, .14, .98, .36), confidence=.45),
        required=True,
    )
    book_item = target(
        "番茄小说书籍卡片",
        query_locator(
            "书籍卡片ID",
            priority=10,
            options={"resource_id": prefix + "gb1", "clickable": True, "pick": "random"},
        ),
        # 仅在 go_home 已同时确认底栏和书城内容后使用；第一本榜单书封面。
        coordinate_locator("书城首本书封面", Point(.15, .27)),
        required=True,
    )
    task_entry = target(
        "番茄小说赚钱入口",
        id_locator("赚钱底栏ID", prefix + "arw"),
        text_locator("赚钱底栏文本", "赚钱", region=Rect(0.35, 0.90, 0.65, 1.0)),
        ocr_locator(
            "赚钱底栏OCR",
            "赚钱",
            mode="exact",
            region=Rect(0.35, 0.90, 0.65, 1.0),
            confidence=0.45,
            priority=20,
        ),
        # 金币角标会干扰整块底栏 OCR，并覆盖旧坐标；先点下方可见文字。
        ocr_locator("赚钱底栏标签窄区OCR", "赚钱", mode="exact",
                    region=Rect(.42, .963, .56, .989), confidence=.45, priority=21),
        coordinate_locator("赚钱底栏坐标", Point(0.50, 0.96), priority=22),
        required=True,
    )
    task_marker = target(
        "番茄小说任务页标记",
        text_locator("福利中心文本", "福利中心"),
        text_locator("签到领金币文本", "签到领金币", priority=21),
        text_locator("加倍视频奖励文本", "看视频领", contains=True, priority=22),
        ocr_locator("福利中心OCR", "福利中心", confidence=0.45),
        ocr_locator(
            "加倍视频奖励OCR",
            r"看视频领\s*\d+\s*金币",
            mode="regex",
            confidence=0.35,
            priority=81,
        ),
        required=True,
    )
    balance_page_marker = target(
        "番茄小说余额页标记",
        text_locator("金币收益文本", "金币收益", contains=True),
        text_locator("现金收益文本", "现金收益", contains=True, priority=21),
        ocr_locator("金币收益OCR", "金币收益", confidence=0.45, priority=80),
        ocr_locator("现金收益OCR", "现金收益", confidence=0.45, priority=81),
        ocr_locator("现金收益标题局部OCR", "现金收益", mode="contains",
                    region=Rect(.36, .12, .62, .16), confidence=.45, priority=79),
        ocr_locator("现金收益标题排除箭头OCR", "现金收益", mode="contains",
                    region=Rect(.38, .13, .56, .15), confidence=.45, priority=79),
        required=True,
    )
    reader_marker = target(
        "番茄小说阅读页标记",
        activity_locator(
            "阅读Activity",
            r"(?:^|\.)reader\.ui\.ReaderActivity$",
            package_name=package_name,
            priority=5,
        ),
        *_audio_reader_marker().locators,
        text_locator("评论入口文本", "开启评论"),
        regex_locator("阅读页码", r"[1-9]\d*/[1-9]\d*", priority=21),
        required=True,
    )
    ad_close = target(
        "番茄小说广告关闭",
        text_locator("广告关闭文本", "关闭"),
        ocr_locator("广告实际关闭符号OCR", r"^[×Xx✕✖]$", mode="regex",
                    region=Rect(0.85, 0.02, 0.98, 0.14), confidence=0.3),
    )
    ad_close_fallback = target(
        "番茄小说广告关闭坐标兜底",
        coordinate_locator("广告右上角关闭坐标", Point(0.91, 0.081)),
    )
    ad_exit_prompt = target(
        "番茄小说广告追加奖励弹窗",
        text_locator("再看视频额外奖励文本", "再看一个视频额外获得", contains=True),
        ocr_locator("再看视频额外奖励OCR", "再看一个视频额外获得", confidence=0.4),
    )
    ad_continue = text_target("番茄小说继续领取广告奖励", "领取奖励")
    ad_exit = text_target("番茄小说广告坚持退出", "坚持退出")
    ad = AdSpec(
        start_markers=(
            target(
                "番茄小说激励广告Activity",
                activity_locator(
                    "番茄激励广告Activity",
                    r"ExcitingVideoActivity$",
                    package_name=package_name,
                    priority=5,
                ),
            ),
            target(
                "番茄小说广告倒计时",
                text_locator("广告倒计时文本", "秒后可领奖励", contains=True),
                ocr_locator(
                    "广告倒计时OCR",
                    r"\d+秒后可领奖励",
                    mode="regex",
                    region=Rect(0.55, 0.02, 0.98, 0.14),
                    confidence=0.4,
                ),
            ),
        ),
        completion_markers=(
            target(
                "番茄小说广告奖励到账",
                text_locator("广告领取成功文本", "领取成功", contains=True),
                ocr_locator(
                    "广告领取成功OCR",
                    "领取成功",
                    # 排除右侧 X，避免局部 OCR 将“领取成功X”合并并降至低置信度。
                    region=Rect(0.68, 0.05, 0.88, 0.11),
                    confidence=0.4,
                ),
            ),
            text_target("番茄小说广告奖励获得", "已获得", contains=True),
        ),
        continue_targets=(),
        next_sequences=(),
        close_targets=(ad_close,),
        exit_prompt_markers=(ad_exit_prompt,),
        exit_prompt_continue_targets=(ad_continue,),
        exit_prompt_close_targets=(ad_exit,),
        final_close_targets=(ad_exit, ad_close, ad_close_fallback),
        exit_targets=(task_marker, home_tab),
        exit_strategy=AdExitStrategy.CLOSE_FIRST,
        completion_wait_seconds=50.0,
        extra_rounds_min=1,
        extra_rounds_max=2,
    )

    update_popup = PopupDismissSpec(
        marker=target(
            "番茄小说抢先体验更新提示",
            text_locator("抢先体验更新标题文本", "新版本邀请你来抢先体验"),
            ocr_locator("抢先体验更新标题OCR", "新版本邀请你来抢先体验", mode="exact",
                        region=Rect(.22, .52, .78, .55), confidence=.45),
        ),
        close_target=target(
            "番茄小说暂不更新",
            text_locator("更新以后再说文本", "以后再说", region=Rect(.18, .69, .43, .75)),
            ocr_locator("更新以后再说OCR", "以后再说", mode="exact",
                        region=Rect(.18, .69, .43, .75), confidence=.45),
        ),
    )
    return AppSpec(
        identity=AppIdentity("fanqie_novel", package_name, "番茄免费小说", "1.0.0"),
        display_name="番茄免费小说",
        navigation=NavigationSpec(
            home_marker=home_marker,
            home_tab=home_tab,
            task_entry=task_entry,
            task_marker=task_marker,
            launch_intercepts=(update_popup, meal_promotion, _reservation_popup(), _shopping_coupon_popup()),
            home_intercepts=(update_popup, sign_in_panel, meal_promotion, _reservation_popup(), _shopping_coupon_popup()),
            task_intercepts=(update_popup, _jump_game_popup(), meal_promotion, _reservation_popup(), _shopping_coupon_popup()),
            task_preserve=(sign_in_panel.marker, _reading_reward_panel(), _chest_choice_panel()),
            reselect_home_tab=False,
            home_page=PageSpec(
                "fanqie_novel.home",
                package_name,
                (home_tab, home_marker),
                minimum_markers=2,
                observation_profile=profile,
            ),
            task_page=PageSpec(
                "fanqie_novel.task",
                package_name,
                (task_marker,),
                observation_profile=profile,
            ),
        ),
        check_in=CheckInSpec(
            rejection_targets=(target(
                "番茄小说签到请求繁忙",
                regex_locator("签到繁忙文本", r"^活动繁忙[，,]?请稍后再试$",
                              region=Rect(.24, .14, .77, .21)),
                ocr_locator("签到繁忙局部OCR", r"^活动繁忙[，,]?请稍后再试$", mode="regex",
                            region=Rect(.24, .14, .77, .21), confidence=.45),
            ),),
            # 真实页面仍显示今日可领时，旧广告提交失败不能冻结整日签到。
            retry_pending_once_if_not_done=True,
            max_transitions=7,
            not_done_targets=(target(
                "番茄小说今日仍可签到",
                ocr_locator("今日签到可领OCR", "今日签到可领", mode="exact",
                            region=Rect(0.08, 0.28, 0.42, 0.38), confidence=0.4),
            ),),
            stages=(
                CheckInStageSpec(
                    "领取七日签到金币",
                    (target(
                        "番茄小说七日签到直接领取",
                        text_locator("七日签到立即领取文本", "立即领取",
                                     region=Rect(.35, .62, .66, .655)),
                        ocr_locator("七日签到立即领取OCR", "立即领取", mode="exact",
                                    region=Rect(.35, .62, .66, .655), confidence=.65),
                    ),),
                    state_markers=(_weekly_sign_in_panel(),), wait_seconds=2.0,
                ),
                CheckInStageSpec(
                    "领取免费签到金币",
                    (target(
                        "番茄小说签到免费基础金币",
                        regex_locator("签到免费基础金币文本", r"^领\s*\d+\s*金币$",
                                      region=Rect(.10, .60, .45, .68)),
                        ocr_locator("签到免费基础金币局部OCR", r"^领\s*\d+\s*金币$", mode="regex",
                                    # 真机橙色文字稳定返回 .3；标题已独立确认，只放宽左侧免费档。
                                    region=Rect(.14, .62, .43, .655), confidence=.3, priority=79),
                        ocr_locator("签到免费基础金币OCR", r"^领\s*\d+\s*金币$", mode="regex",
                                    region=Rect(.10, .60, .45, .68), confidence=.65),
                    ),),
                    state_markers=(sign_in_panel.marker,), wait_seconds=2.0,
                ),
                CheckInStageSpec(
                    "打开每日签到面板",
                    (
                        target(
                            "番茄小说签到按钮",
                            # “去签到”也属于 188 元现金活动，不能单凭通用按钮认领普通签到。
                            # 点击明确的普通签到行标题；自动弹出的今日签到面板仍由上一阶段领取。
                            regex_locator("普通金币签到行文本", r"^(?:每日签到|签到领金币)$",
                                          region=Rect(.02, .10, .70, .88)),
                            ocr_locator(
                                "签到入口OCR",
                                r"^(?:每日签到|签到领金币)$",
                                mode="regex",
                                region=Rect(.02, .10, .70, .88),
                                confidence=.45,
                            ),
                        ),
                    ),
                    commit_action=False,
                    reopen_for_confirmation=True,
                ),
                CheckInStageSpec(
                    "观看视频完成签到",
                    (
                        target(
                            "番茄小说看视频签到按钮",
                            text_locator("看视频签到文本", "看视频签到", contains=True),
                            text_locator(
                                "看视频领签到奖励文本",
                                "看视频领",
                                contains=True,
                                priority=21,
                            ),
                            ocr_locator(
                                "看视频签到OCR",
                                r"看视频签到\s*\+?\d+\s*金币",
                                mode="regex",
                                region=Rect(0.18, 0.55, 0.82, 0.72),
                                confidence=0.3,
                            ),
                            ocr_locator(
                                "看视频领签到奖励OCR",
                                r"看视频(?:签到|领|再得).*\d+\s*金币",
                                mode="regex",
                                region=Rect(0.12, 0.48, 0.88, 0.82),
                                confidence=0.3,
                                priority=81,
                            ),
                        ),
                    ),
                    ad_after_action=True,
                ),
            ),
            success_targets=(
                target(
                    "番茄小说签到成功",
                    text_locator("现金红包到账文本", "送你现金红包", contains=True),
                    text_locator("已签到文本", "已签到", contains=True),
                    text_locator("明日再来文本", "明日再来", priority=21),
                    text_locator("明天再来文本", "明天再来", priority=22),
                    text_locator("明日可领文本", "明日可领", contains=True, priority=23),
                    ocr_locator(
                        "签到完成状态OCR",
                        r"(?:今日已签到|签到成功|已签到|明[日天]再来|明日可领)",
                        mode="regex",
                        region=Rect(0.08, 0.12, 0.88, 0.38),
                        confidence=0.4,
                        priority=24,
                    ),
                    required=True,
                ),
            ),
            close_target=target(
                "番茄小说签到结果关闭",
                coordinate_locator("签到结果底部关闭坐标", Point(0.50, 0.73)),
            ),
        ),
        balance=BalanceSpec(
            assets=(
                BalanceAssetSpec(
                    "coin",
                    "金币",
                    target(
                        "番茄小说金币余额",
                        ocr_locator(
                            "金币余额OCR",
                            r"\d+(?:\.\d+)?",
                            mode="regex",
                            region=Rect(0.06, 0.15, 0.27, 0.21),
                            confidence=0.4,
                        ),
                    ),
                    unit="金币",
                ),
                BalanceAssetSpec(
                    "cash",
                    "现金",
                    target(
                        "番茄小说现金余额",
                        ocr_locator(
                            "现金余额OCR",
                            r"\d+(?:\.\d+)?",
                            mode="regex",
                            region=Rect(0.35, 0.15, 0.61, 0.21),
                            confidence=0.4,
                        ),
                    ),
                    scale=2,
                    unit="元",
                ),
            ),
            page_marker=balance_page_marker,
        ),
        withdrawal=WithdrawalSpec(
            entry_sequence=(
                target(
                    "番茄小说提现入口",
                    text_locator("现金收益文本", "现金收益", contains=True),
                    coordinate_locator("顶部现金区域坐标", Point(0.48, 0.17)),
                ),
            ),
            available_region=Rect(0.05, 0.12, 0.55, 0.28),
            minimum_region=Rect(0.05, 0.30, 0.95, 0.47),
            details_region=Rect(0.03, 0.28, 0.97, 0.88),
            available_amount_pattern=r"(?:可提现|现金|余额)?\s*[¥￥]?\s*(\d[\d,]*(?:\.\d+)?)\s*元",
        ),
        ad=ad,
        ad_entry=target(
            "番茄小说广告奖励入口",
            text_locator("看视频赚金币文本", "看视频赚金币", contains=True),
        ),
        duration_reward=None,
        # 规格声明为文字内容，实际翻页由本 App 的专用任务完成。
        content=NewsContentSpec(book_item, reader_marker),
        observation_profile=profile,
        metadata={"content_mode": "novel"},
    )


@dataclass(frozen=True, slots=True)
class FanqieNovelContentTask:
    """番茄阅读器使用横向翻页，不能复用新闻纵向滚动。"""

    spec: AppSpec
    navigation: NavigationController

    def run(self, context: AppContext) -> StepOutcome:
        content = self.spec.news
        if content is None:
            return StepOutcome.failure("番茄小说缺少阅读规格")
        progress = context.step_progress("浏览内容")
        budget = content_budget(context)
        audio_reader = _audio_reader_marker()
        resumed_reader = bool(progress) and context.actions.exists(
            content.detail_marker,
            timeout=2.0,
        )
        if not resumed_reader and not self.navigation.go_home(context, select_tab=True):
            return StepOutcome.failure("无法进入番茄小说书城")
        if not resumed_reader:
            for entry_attempt in range(2):
                if not context.actions.tap_target(content.feed_item, timeout=2.0):
                    return StepOutcome.failure("没有找到可阅读的书籍")
                context.timing.operation_delay()
                start_reading = text_target("番茄小说开始阅读提示", "左滑开始阅读", contains=True)
                if context.actions.exists(start_reading, timeout=1.5):
                    if not self._turn_page(context):
                        return StepOutcome.failure("阅读引导横滑失败")
                    context.timing.operation_delay()
                if context.actions.exists(content.detail_marker, timeout=3.0):
                    break
                # 已知推广可能在书城验收后才出现；只有明确关闭遮挡才重进一次。
                if entry_attempt or not self._dismiss_late_home_popup(context):
                    return StepOutcome.failure("进入书籍后没有识别到阅读页")
                if not self.navigation.go_home(context, select_tab=True):
                    return StepOutcome.failure("关闭阅读入口遮挡后未恢复书城")

        audio_mode = context.actions.exists(audio_reader, timeout=1.0)

        if "target_pages" not in progress:
            progress.update(
                {
                    "content_kind": "audio_reader" if audio_mode else "novel",
                    "target_pages": context.sample_count("novel_page_count", 4, 7),
                    "next_page": 1,
                }
            )
        else:
            audio_mode = progress.get("content_kind") == "audio_reader"
        pages = int(progress["target_pages"])
        completed = int(progress.get("next_page", 1)) - 1
        incomplete_reason = "阅读达到本轮时间预算，转去领取奖励"
        for index in range(int(progress.get("next_page", 1)), pages + 1):
            seconds = context.sample_seconds("novel_page_seconds", 8.0, 14.0, default_center=10.0)
            if not budget.allows(seconds):
                break
            context.timing.clock.sleep(seconds)
            completed = index
            if index < pages and not audio_mode:
                if not self._turn_page(context):
                    incomplete_reason = "横向翻页失败，已结束本轮阅读"
                    break
            progress["next_page"] = index + 1
            context.reach_safe_point("content.novel.page", page_index=index, target_pages=pages)
        context.actions.press(SystemKey.BACK)
        context.clear_step_progress("浏览内容")
        message = "真人讲书收听完成" if audio_mode else "小说阅读完成"
        return StepOutcome(
            WorkflowStatus.SUCCESS if completed >= pages else WorkflowStatus.PARTIAL,
            message if completed >= pages else incomplete_reason,
            {"pages": completed, "requested_pages": pages, "audio_mode": audio_mode},
        )

    def _dismiss_late_home_popup(self, context: AppContext) -> bool:
        popups = self.spec.navigation.home_intercepts
        markers = tuple(p.marker for p in popups if p.marker is not None)
        observation = context.actions.observe_for(markers, include_screenshot=True)
        if observation is None or observation.activity.package_name != self.spec.identity.package_name:
            return False
        closed = self.navigation.dismiss_popup_in(context, popups, observation)
        if not closed:
            return False
        self.navigation.emit_popup_dismissed(context, closed)
        context.timing.operation_delay()
        return True

    @staticmethod
    def _turn_page(context: AppContext) -> bool:
        return context.actions.swipe(
            SwipeGesture(Point(0.82, 0.56), Point(0.18, 0.56), context.timing.swipe_duration())
        )


@dataclass(frozen=True, slots=True)
class FanqieNovelCheckInTask(CheckInTask):
    """签到前避让自动宝箱，复用公共签到状态等待与回执核对。"""

    def run(self, context: AppContext) -> StepOutcome:
        # 宝箱可以在进入任务页时自动弹出；对签到而言它是遮挡，不能点击背后的入口。
        # 只在签到观察中关闭它，独立宝箱任务仍保留选择面板并领取免费档。
        obstruction = PopupDismissSpec(
            marker=_chest_choice_panel(),
            close_target=target(
                "番茄小说签到前关闭宝箱选择",
                ocr_locator("宝箱选择底部关闭OCR", r"^[×Xx✕✖]$", mode="regex",
                            region=Rect(.40, .64, .60, .76), confidence=.3),
                coordinate_locator("宝箱选择底部关闭坐标", Point(.50, .69)),
            ),
        )
        scoped_spec = replace(self.app_spec, navigation=replace(
            self.app_spec.navigation,
            task_intercepts=(*self.app_spec.navigation.task_intercepts, obstruction),
        ))
        outcome = CheckInTask.run(replace(self, app_spec=scoped_spec), context)
        if context.daily_action_status("check_in") is DailyActionStatus.UNCERTAIN:
            # 确认已结束，未成功的签到面板不应继续遮住饭点补贴等独立任务。
            # 保留提交检查点和失败凭据；关闭面板不代表签到成功，也不补交。
            panel = _sign_in_panel()
            observation = context.actions.observe_for(
                (panel.marker, panel.close_target), include_screenshot=True,
            )
            if observation is not None and observation.activity.package_name == context.app.package_name:
                closed = NavigationController.dismiss_popup_in(context, (panel,), observation)
                if closed:
                    NavigationController(self.app_spec).emit_popup_dismissed(context, closed)
                    context.timing.operation_delay()
        return outcome

    def _run_states(self, context, spec, checkpoint):
        # 只有明确看见福利列表下部、且没有签到状态/预期面板时才恢复起点。
        # 空白加载页和待确认回执不能触发盲目回顶，更不能绕过公共提交状态机。
        lower_list = target(
            "番茄小说福利列表下部",
            regex_locator("福利列表下部任务文本", r"支付宝庄园逛逛|添加我的爱车|红包10连开"),
            ocr_locator("福利列表下部任务OCR", r"支付宝庄园逛逛|添加我的爱车|红包10连开",
                        mode="regex", region=Rect(.05, .20, .65, .92), confidence=.65),
        )
        goals = (lower_list, self.app_spec.navigation.task_marker,
                 self.app_spec.balance.page_marker, *self.app_spec.navigation.task_preserve)
        goals += tuple(spec.success_targets) + tuple(spec.not_done_targets) + tuple(
            goal for stage in spec.stages for goal in (*stage.state_markers, *stage.action_targets)
        )
        observation = context.actions.observe_for(goals, include_screenshot=True)
        if (observation is not None
                and observation.activity.package_name == self.app_spec.identity.package_name
                and self._match_state(context, spec, spec.stages, observation, committed=False) is None
                and not any(context.actions.resolve_in(goal, observation).found
                            for goal in self.app_spec.navigation.task_preserve)
                and context.actions.resolve_in(self.app_spec.navigation.task_marker, observation).found
                and context.actions.resolve_in(lower_list, observation).found
                and not context.actions.resolve_in(self.app_spec.balance.page_marker, observation).found):
            FanqieNovelBalancePageNavigator(self.app_spec, self.go_task_page).restore_header(context)
        # 福利中心首屏被阅读卡片占满，签到行可能在屏外；复用有限查找，
        # 查找只定位/滚动，真实提交与待确认动作仍由公共状态机限制。
        self._find_check_in_row(context, spec, action_max_y=.70)
        return CheckInTask._run_states(self, context, spec, checkpoint)


@dataclass(frozen=True, slots=True)
class FanqieNovelBalancePageNavigator:
    """福利中心标题始终可见；读金额前只恢复账户卡，不误读列表奖励。"""

    spec: AppSpec
    task_page: Callable[[AppContext], bool]

    @navigation_operation
    def __call__(self, context: AppContext) -> bool:
        if not self.task_page(context):
            return False
        return self.restore_header(context)

    @navigation_operation
    def restore_header(self, context: AppContext) -> bool:
        marker = self.spec.balance.page_marker
        preserve = self.spec.navigation.task_preserve
        for attempt in range(6):
            observation = context.actions.observe_for(
                (marker, self.spec.navigation.task_marker, *preserve), include_screenshot=True,
            )
            if observation is None or observation.activity.package_name != self.spec.identity.package_name:
                return False
            if context.actions.resolve_in(marker, observation).found:
                return True
            if any(context.actions.resolve_in(goal, observation).found for goal in preserve):
                return True
            if not context.actions.resolve_in(self.spec.navigation.task_marker, observation).found:
                return False
            if attempt == 5:
                return True  # 由余额读取保留缺失标题的原始帧，不将导航成功视为余额成功。
            if not context.actions.swipe(SwipeGesture(Point(.50, .28), Point(.50, .84), .65)):
                return False
            context.emit("navigation.task.scroll_top", "恢复福利中心账户卡",
                         "滚动回到福利中心账户区域", status="recovering",
                         data={"attempt": attempt + 1})
            context.timing.operation_delay()
        return True


@dataclass(frozen=True, slots=True)
class FanqieNovelReadingRewardTask:
    """只领取读书挑战中已成熟的基础奖励，广告加码由独立预算处理。"""

    go_task_page: Callable[[AppContext], bool]

    def run(self, context: AppContext) -> StepOutcome:
        progress = context.step_progress("fanqie_novel.reading_reward")
        if progress.get("submitted"):
            return StepOutcome.skipped("本轮已提交阅读奖励，等待后续页面核对")
        if not self.go_task_page(context):
            return StepOutcome.failure("领取阅读奖励时无法进入任务页")
        panel = _reading_reward_panel()
        title = text_target("番茄小说读书挑战标题", "读书挑战赛")
        claim = target(
            "番茄小说已成熟阅读奖励",
            text_locator("阅读挑战立即领取文本", "立即领取", region=Rect(.72, .55, .94, .66)),
            ocr_locator("阅读挑战立即领取OCR", "立即领取", mode="exact",
                        region=Rect(.72, .55, .94, .66), confidence=.4),
        )
        observation = context.actions.observe_for((panel, title, claim), include_screenshot=True)
        if observation is None:
            return StepOutcome.failure("没有取得阅读奖励页面")
        if not context.actions.resolve_in(panel, observation).found:
            button = context.actions.resolve_in(claim, observation)
            if not context.actions.resolve_in(title, observation).found or not button.found:
                return StepOutcome.skipped("读书挑战当前没有成熟奖励")
            if not context.actions.tap_resolved(button.target):
                return StepOutcome.failure("无法打开阅读奖励")
            if not context.actions.exists(panel, timeout=8):
                return StepOutcome.failure("阅读奖励选择面板尚未出现")
        direct = target(
            "番茄小说阅读奖励直接领取",
            regex_locator("阅读奖励直接领取文本", r"^直接领取\s*\d+\s*金币$",
                          region=Rect(.22, .58, .80, .68)),
            ocr_locator("阅读奖励直接领取OCR", r"^直接领取\s*\d+\s*金币$", mode="regex",
                        region=Rect(.22, .58, .80, .68), confidence=.4),
        )
        if not context.actions.tap_target(direct, timeout=2):
            return StepOutcome.skipped("阅读奖励没有无广告的直接领取选项")
        progress["submitted"] = True
        next_task = target(
            "番茄小说阅读奖励后续任务",
            text_locator("阅读挑战去阅读文本", "去阅读", region=Rect(.72, .55, .94, .66)),
            ocr_locator("阅读挑战去阅读OCR", "去阅读", mode="exact",
                        region=Rect(.72, .55, .94, .66), confidence=.4),
        )
        confirmed = context.actions.wait_until(
            (panel, title, next_task),
            lambda current: current if (
                not context.actions.resolve_in(panel, current).found
                and context.actions.resolve_in(title, current).found
                and context.actions.resolve_in(next_task, current).found
            ) else None,
            timeout=12,
        )
        if confirmed is None:
            return StepOutcome.unconfirmed("已提交阅读基础奖励，任务状态尚未刷新")
        context.record_reward("fanqie_reading_reward", "阅读基础奖励已领取，挑战进入下一任务",
                              workflow_id="daily", step_id="领取阅读奖励")
        return StepOutcome.success("阅读基础奖励领取完成")


@dataclass(frozen=True, slots=True)
class FanqieNovelChestRewardTask:
    """优先领取免费宝箱；没有基础档时才使用独立广告预算。"""

    spec: AppSpec
    go_task_page: TaskPagePopupNavigator

    def run(self, context: AppContext) -> StepOutcome:
        pending = context.daily_value("fanqie_novel.chest_direct_pending") or {}
        if (pending.get("value")
                or context.step_progress("fanqie_novel.chest_direct").get("submitted")):
            # 先核对迟到回执；不能先重开入口，或把待确认的免费领取转成广告。
            return self._claim_direct(context)
        if not self.go_task_page(context):
            return StepOutcome.skipped("领取宝箱时无法进入任务页")
        chest = target(
            "番茄小说任务页宝箱",
            text_locator("点击领金币文本", "点击领", contains=True),
            ocr_locator(
                "点击领金币OCR",
                r"点击领\s*\d+",
                mode="regex",
                region=Rect(0.68, 0.72, 0.98, 0.96),
                confidence=0.35,
            ),
        )
        if (not context.actions.exists(_chest_choice_panel(), timeout=0)
                and not context.actions.tap_target(chest, timeout=1.5)):
            return StepOutcome.skipped("当前没有可领取的任务页宝箱")
        context.timing.operation_delay()
        direct_result = self._claim_direct(context)
        if direct_result is not None:
            return direct_result
        high_reward = target(
            "番茄小说宝箱视频高奖励",
            regex_locator(
                "直接看视频领金币文本",
                r"看视频领\s*\d+\s*金币",
                region=Rect(0.18, 0.62, 0.82, 0.86),
                priority=20,
            ),
            ocr_locator(
                "选择视频金币OCR",
                r"选\s*\d+\s*金币",
                mode="regex",
                region=Rect(0.50, 0.42, 0.95, 0.68),
                confidence=0.35,
            ),
            ocr_locator(
                "直接看视频领金币OCR",
                r"看视频领\s*\d+\s*金币",
                mode="regex",
                region=Rect(0.18, 0.62, 0.82, 0.86),
                confidence=0.35,
                priority=81,
            ),
        )
        def activate():
            if context.actions.tap_target(high_reward, timeout=2.0):
                return True
            selection_popup = target(
                "番茄小说宝箱奖励选择弹窗",
                text_locator("选择宝箱奖励文本", "请选择宝箱奖励", contains=True),
                ocr_locator(
                    "选择宝箱奖励OCR",
                    "请选择宝箱奖励",
                    region=Rect(0.15, 0.20, 0.85, 0.40),
                    confidence=0.35,
                ),
            )
            if context.actions.resolve_many(
                (selection_popup,),
                include_screenshot=True,
            ) is not None:
                # 该弹窗由画布渲染，按钮 OCR 偶发漏字；确认弹窗后再点右侧高档。
                return context.actions.tap_target(
                    target(
                        "番茄小说宝箱视频高奖励坐标",
                        coordinate_locator("宝箱右侧高奖励坐标", Point(0.71, 0.60)),
                    ),
                    timeout=1.0,
                )
            return False

        assert self.spec.ad is not None
        result = run_optional_ad(context, self.spec.ad, "番茄任务页宝箱", activate)
        if result.status is WorkflowStatus.SKIPPED:
            context.actions.press(SystemKey.BACK)
            return result
        if result.outputs.get("entry_confirmed") is False:
            jump_game = target(
                "番茄小说宝箱跳一跳推广",
                ocr_locator(
                    "宝箱跳一跳推广OCR",
                    r"(?:玩跳一跳|跳一跳赢大额金币)",
                    mode="regex",
                    region=Rect(0.15, 0.14, 0.85, 0.68),
                    confidence=0.4,
                ),
            )
            if context.actions.resolve_many(
                (jump_game,),
                include_screenshot=True,
            ) is not None:
                context.actions.tap_target(
                    target(
                        "番茄小说宝箱跳一跳关闭",
                        coordinate_locator("宝箱跳一跳底部关闭坐标", Point(0.50, 0.69)),
                    ),
                    timeout=1.0,
                )
                return StepOutcome.skipped("宝箱打开的是跳一跳推广，已关闭并跳过")
            context.actions.press(SystemKey.BACK)
            context.timing.operation_delay()
            return StepOutcome.skipped("宝箱弹窗没有视频高奖励选项，已关闭并跳过")
        received = target(
            "番茄小说宝箱奖励到账弹窗",
            text_locator("宝箱奖励到账文本", "恭喜获得开宝箱奖励", contains=True),
            ocr_locator(
                "宝箱奖励到账OCR",
                "恭喜获得开宝箱奖励",
                region=Rect(0.18, 0.22, 0.82, 0.42),
                confidence=0.35,
            ),
        )
        reward_popup_confirmed = (
            context.actions.resolve_many((received,), include_screenshot=True) is not None
        )
        if reward_popup_confirmed:
            context.actions.tap_target(
                target(
                    "番茄小说宝箱奖励到账关闭",
                    coordinate_locator("宝箱奖励到账底部关闭坐标", Point(0.50, 0.72)),
                ),
                timeout=1.0,
            )
            context.timing.operation_delay()
        elif result.status not in {WorkflowStatus.SUCCESS, WorkflowStatus.PARTIAL}:
            context.actions.press(SystemKey.BACK)
            context.timing.operation_delay()
            self.go_task_page(context)

        cooldown = target(
            "番茄小说宝箱冷却状态",
            ocr_locator(
                "宝箱冷却倒计时OCR",
                r"\d{1,2}:\d{2}\s*后(?:开|开启)",
                mode="regex",
                region=Rect(0.68, 0.72, 0.98, 0.96),
                confidence=0.35,
            ),
        )
        cooldown_confirmed = (
            context.actions.resolve_many((cooldown,), include_screenshot=True) is not None
        )
        if reward_popup_confirmed or cooldown_confirmed:
            context.record_reward(
                "fanqie_novel_chest",
                "番茄小说任务页宝箱高奖励已领取",
                workflow_id="daily",
                step_id="领取任务页宝箱",
                ad_status=result.status.value,
                reward_popup_confirmed=reward_popup_confirmed,
                cooldown_confirmed=cooldown_confirmed,
            )
            return StepOutcome.success(
                "任务页宝箱高奖励领取完成",
                **dict(result.outputs),
                reward_popup_confirmed=reward_popup_confirmed,
                cooldown_confirmed=cooldown_confirmed,
            )
        if result.status in {WorkflowStatus.SUCCESS, WorkflowStatus.PARTIAL}:
            return StepOutcome(
                WorkflowStatus.PARTIAL,
                "宝箱广告已观看，但没有识别到到账弹窗或冷却状态",
                {"ad_status": result.status.value},
            )
        return StepOutcome(
            WorkflowStatus.RETRYABLE_FAILURE,
            "任务页宝箱高奖励未能确认到账",
            {"ad_status": result.status.value, "ad_message": result.message},
        )

    def _claim_direct(self, context: AppContext) -> StepOutcome | None:
        progress = context.step_progress("fanqie_novel.chest_direct")
        pending = context.daily_value("fanqie_novel.chest_direct_pending") or {}
        submitted = bool(progress.get("submitted") or pending.get("value"))
        if submitted and progress.get("confirmation_checked"):
            return StepOutcome.unconfirmed("本轮已提交宝箱基础奖励，不重复点击")
        if not submitted and not context.actions.exists(_chest_choice_panel(), timeout=4):
            return None
        direct = target(
            "番茄小说宝箱无广告基础奖励",
            regex_locator("宝箱基础金币文本", r"^选\s*\d+\s*金币$", region=Rect(.10, .45, .49, .68)),
            ocr_locator("宝箱基础金币OCR", r"^选\s*\d+\s*金币$", mode="regex",
                        region=Rect(.10, .45, .49, .68), confidence=.3),
        )
        if not submitted:
            resolved = context.actions.resolve(direct, timeout=2)
            if not resolved.found:
                return None
            # 在输入前落盘：即使进程中断或输入返回失败，下一轮也只核对，不重放。
            context.mark_daily("fanqie_novel.chest_direct_pending", True)
            progress["submitted"] = True
            if not context.actions.tap_resolved(resolved.target):
                return StepOutcome.unconfirmed("宝箱基础奖励点击未确认，不重复提交")
        progress["submitted"] = True
        progress["confirmation_checked"] = True
        receipt = target(
            "番茄小说基础宝箱到账",
            text_locator("基础宝箱到账文本", "恭喜获得开宝箱奖励", contains=True),
            ocr_locator("基础宝箱到账OCR", "恭喜获得开宝箱奖励",
                        region=Rect(.18, .22, .82, .42), confidence=.35),
        )
        cooldown = target(
            "番茄小说基础宝箱冷却",
            ocr_locator("基础宝箱冷却OCR", r"\d{1,2}:\d{2}\s*后(?:开|开启)", mode="regex",
                        region=Rect(.68, .72, .98, .96), confidence=.35),
        )
        def confirm(observation):
            if observation.activity.package_name != self.spec.identity.package_name:
                return None
            for goal in (receipt, cooldown):
                resolved = context.actions.resolve_in(goal, observation)
                if resolved.found:
                    return goal, resolved.target
            return None

        result = context.actions.wait_until((receipt, cooldown), confirm, timeout=4 if submitted else 12)
        if result is None:
            # 请求已提交却仍停在选择层，不能让该面板继续遮住余额等任务。
            # 先留证，再只关闭自己的可见叉号；保留 submitted，不补交或转广告。
            popup = PopupDismissSpec(
                marker=_chest_choice_panel(),
                close_target=target(
                    "番茄小说关闭未确认宝箱选择",
                    # 圆形边框会使宽裁剪返回空；窄区仍要求真实可见叉号。
                    ocr_locator("未确认宝箱选择关闭窄区OCR", r"^[×Xx✕✖]$", mode="regex",
                                region=Rect(.475, .68, .525, .70), confidence=.3, priority=79),
                    ocr_locator("未确认宝箱选择关闭OCR", r"^[×Xx✕✖]$", mode="regex",
                                region=Rect(.45, .67, .55, .72), confidence=.3),
                ),
            )
            observation = context.actions.observe_for(
                (popup.marker, popup.close_target), include_screenshot=True,
            )
            artifacts = ()
            if observation is not None:
                artifacts = context.diagnostics.capture(
                    "fanqie_novel-基础宝箱提交未确认", observation=observation,
                    metadata={"submitted": True, "reward_state": "unconfirmed"},
                )
                if observation.activity.package_name == self.spec.identity.package_name:
                    closed = NavigationController.dismiss_popup_in(context, (popup,), observation)
                    if closed:
                        NavigationController(self.spec).emit_popup_dismissed(context, closed)
            return StepOutcome.unconfirmed("已提交宝箱基础奖励，到账状态尚未确认", artifacts=artifacts)
        progress.pop("submitted", None)
        progress.pop("confirmation_checked", None)
        context.mark_daily("fanqie_novel.chest_direct_pending", False)
        context.record_reward("fanqie_novel_chest", "番茄小说宝箱基础奖励已确认",
                              workflow_id="daily", step_id="领取任务页宝箱",
                              evidence_target_id=result[0].target_id)
        if result[0].target_id == receipt.target_id:
            context.actions.tap_target(target(
                "番茄小说关闭基础宝箱到账", coordinate_locator("基础宝箱到账关闭坐标", Point(.5, .72)),
            ), timeout=0)
        return StepOutcome.success("任务页宝箱基础奖励领取完成")


@dataclass(frozen=True, slots=True)
class FanqieNovelMealSubsidyTask:
    """领取当前饭点的直接金币，不追加观看低额补领广告。"""

    app_spec: AppSpec
    go_task_page: Callable[[AppContext], bool]

    def run(self, context: AppContext) -> StepOutcome:
        if not self.go_task_page(context):
            return StepOutcome.skipped("领取饭点补贴时无法进入任务页")
        row = target(
            "番茄小说饭点补贴任务行",
            regex_locator("饭点补贴标题文本", r"饭点补贴|吃饭补贴|三餐补贴",
                          region=Rect(.03, .20, .65, .90)),
            ocr_locator("饭点补贴标题OCR", r"饭点补贴|吃饭补贴|三餐补贴", mode="regex",
                        region=Rect(.03, .20, .65, .90), confidence=.45),
        )
        entry = target(
            "番茄小说饭点补贴入口",
            text_locator(
                "饭点补贴去领取文本",
                "去领取",
                region=Rect(0.65, 0.58, 0.98, 0.75),
            ),
            ocr_locator(
                "饭点补贴去领取OCR",
                "去领取",
                mode="exact",
                region=Rect(0.65, 0.58, 0.98, 0.75),
                confidence=0.4,
            ),
        )
        preserved = self.app_spec.navigation.task_preserve
        observation = context.actions.observe_for((row, entry, *preserved), include_screenshot=True)
        if (observation is None or observation.activity.package_name != context.app.package_name
                or any(context.actions.resolve_in(marker, observation).found for marker in preserved)):
            return StepOutcome.skipped("饭点补贴入口仍有业务面板遮挡，未提交领取")
        title = context.actions.resolve_in(row, observation)
        button = context.actions.resolve_in(entry, observation)
        if (title.target is None or button.target is None
                or abs(title.target.point.y - button.target.point.y) > .05):
            return StepOutcome.skipped("当前没有可领取的饭点补贴")
        if not context.actions.tap_resolved(button.target):
            return StepOutcome.failure("饭点补贴入口点击失败")
        context.timing.operation_delay()

        claim = target(
            "番茄小说当前饭点补贴",
            ocr_locator(
                "当前饭点补贴OCR",
                r"领(?:早餐|午餐|晚餐|夜宵)补贴\s*\d+\s*金币",
                mode="regex",
                region=Rect(0.08, 0.52, 0.92, 0.76),
                confidence=0.35,
            ),
        )
        resolved = context.actions.resolve_many((claim,), include_screenshot=True)
        if resolved is None or resolved[1].target is None:
            context.actions.press(SystemKey.BACK)
            return StepOutcome.skipped("当前饭点补贴已经领取或尚未开放")
        if not context.actions.tap_resolved(resolved[1].target):
            return StepOutcome.failure("点击当前饭点补贴失败")
        context.timing.operation_delay()

        received = target(
            "番茄小说饭点补贴到账",
            text_locator("饭点补贴恭喜获得文本", "恭喜获得"),
            ocr_locator(
                "饭点补贴恭喜获得OCR",
                "恭喜获得",
                mode="exact",
                region=Rect(0.20, 0.28, 0.80, 0.48),
                confidence=0.4,
            ),
        )
        if context.actions.resolve_many((received,), include_screenshot=True) is None:
            return StepOutcome.failure("领取饭点补贴后没有确认到账")
        context.actions.tap_target(
            target(
                "番茄小说饭点补贴到账关闭",
                coordinate_locator("饭点补贴到账关闭坐标", Point(0.50, 0.70)),
            ),
            timeout=1.0,
        )
        context.timing.operation_delay()
        context.record_reward(
            "fanqie_meal_subsidy",
            "番茄饭点补贴已直接领取",
            workflow_id="daily",
            step_id="领取饭点补贴",
        )
        context.actions.press(SystemKey.BACK)
        return StepOutcome.success("饭点补贴直接金币领取完成")


@dataclass(frozen=True, slots=True)
class FanqieNovelTaskPageNavigator:
    """导航只关闭遮挡；加倍视频作为独立的可选奖励处理。"""

    base: TaskPagePopupNavigator
    bonus_action: TargetSpec
    bonus_close: TargetSpec
    ad: AdSpec

    @property
    def check_after_entry(self) -> bool:
        return self.base.check_after_entry

    @property
    def max_dismissals(self) -> int:
        return self.base.max_dismissals

    @property
    def popups(self) -> tuple[PopupDismissSpec, ...]:
        return self.base.popups

    @navigation_operation
    def __call__(self, context: AppContext) -> bool:
        if not self.base(context):
            return False
        resolved = context.actions.resolve_many(
            (self.bonus_action,),
            include_screenshot=True,
        )
        if resolved is None or resolved[1].target is None:
            return True

        context.actions.tap_target(self.bonus_close, timeout=1.0)
        context.timing.operation_delay()
        return self.base(context)

    def claim_bonus(self, context: AppContext) -> StepOutcome:
        if not self.base(context):
            return StepOutcome.skipped("加倍奖励入口暂不可用")
        resolved = context.actions.resolve_many((self.bonus_action,), include_screenshot=True)
        if resolved is None or resolved[1].target is None:
            return StepOutcome.skipped("当前没有任务页加倍视频奖励")
        attempt_key = "task_bonus_video_attempted"
        if context.daily_value(attempt_key) is not None:
            context.actions.tap_target(self.bonus_close, timeout=1.0)
            return StepOutcome.skipped("今天已经尝试过任务页加倍奖励")

        def activate():
            context.mark_daily(attempt_key, True)
            return context.actions.tap_resolved(resolved[1].target)

        result = run_optional_ad(context, self.ad, "任务页加倍视频奖励", activate,
                                 evidence=resolved[1].target.evidence)
        if result.status is WorkflowStatus.SUCCESS:
            context.record_reward(
                "fanqie_task_bonus_video",
                "番茄任务页加倍视频奖励已领取",
                workflow_id="daily",
                step_id="任务页加倍视频奖励",
            )
        elif result.status is not WorkflowStatus.PARTIAL:
            context.actions.tap_target(self.bonus_close, timeout=1.0)
            context.timing.operation_delay()
        return result


def create_plugin() -> ComposedAppPlugin:
    spec = fanqie_novel_spec()
    navigation = NavigationController(spec)
    bonus_action = target(
        "番茄小说任务页加倍视频奖励",
        text_locator("加倍视频奖励按钮文本", "看视频领", contains=True),
        ocr_locator(
            "加倍视频奖励按钮OCR",
            r"看视频领\s*\d+\s*金币",
            mode="regex",
            region=Rect(0.20, 0.68, 0.80, 0.86),
            confidence=0.35,
        ),
    )
    bonus_close = target(
        "番茄小说任务页加倍视频奖励关闭",
        query_locator(
            "加倍视频奖励关闭描述",
            options={"contains_desc": "close button", "clickable": True},
        ),
        coordinate_locator("加倍视频奖励底部关闭坐标", Point(0.50, 0.86)),
    )
    jump_game_popup = _jump_game_popup()
    reservation_popup = _reservation_popup()
    raffle_popup = PopupDismissSpec(
        marker=target(
            "番茄小说抽奖赢好礼弹窗",
            text_locator("抽奖赢好礼文本", "抽奖赢好礼", contains=True),
            ocr_locator(
                "抽奖赢好礼OCR",
                r"抽奖\s*赢好礼|前往抽奖",
                mode="regex",
                region=Rect(0.15, 0.28, 0.85, 0.70),
                confidence=0.4,
            ),
        ),
        close_target=target(
            "番茄小说抽奖赢好礼关闭",
            coordinate_locator("抽奖赢好礼底部关闭坐标", Point(0.50, 0.74)),
        ),
    )
    task_page = FanqieNovelTaskPageNavigator(
        TaskPagePopupNavigator(
            navigation,
            (raffle_popup, jump_game_popup, reservation_popup),
            max_dismissals=5,
            check_after_entry=True,
        ),
        bonus_action,
        bonus_close,
        spec.ad,
    )
    tasks = create_daily_task_set(
        spec,
        navigation=navigation,
        task_page_navigator=task_page,
        content_handler=FanqieNovelContentTask(spec, navigation).run,
    )
    tasks = replace(tasks, check_in=FanqieNovelCheckInTask(spec, task_page).run,
                    balance=BalanceTask(spec, FanqieNovelBalancePageNavigator(spec, task_page)).run)

    def extra_steps(context: AppContext):
        return (
            StepDefinition(
                "领取阅读奖励", "领取已完成阅读挑战的基础金币",
                FanqieNovelReadingRewardTask(task_page).run,
                recovery=navigation.recover_home, task_scope=TaskScope.FULL_ONLY,
            ),
            StepDefinition(
                "领取任务页宝箱",
                "领取任务页宝箱",
                FanqieNovelChestRewardTask(spec, task_page).run,
                recovery=navigation.recover_home,
                task_scope=TaskScope.FULL_ONLY,
            ),
            StepDefinition(
                "任务页加倍视频奖励", "任务页加倍视频奖励", task_page.claim_bonus,
                recovery=navigation.recover_home, task_scope=TaskScope.FULL_ONLY,
            ),
        )

    return create_daily_plugin(
        spec,
        navigation=navigation,
        tasks=tasks,
        extra_steps=extra_steps,
        ready_steps=lambda _: (StepDefinition(
            "领取饭点补贴", "领取当前饭点直接金币", FanqieNovelMealSubsidyTask(spec, task_page).run,
            recovery=navigation.recover_home, task_scope=TaskScope.FULL_ONLY,
        ),),
    )
