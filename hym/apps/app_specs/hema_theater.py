"""
河马剧场业务核对说明

每日流程：启动 -> 签到/刷短剧随机先后 -> 主动领取右下角宝箱 -> 记录余额。

任务与限制：
- 主线只浏览竖屏短剧；广告或下载推广只短暂停留，不执行点赞、评论和关注。
- 福利中心是 Web 内容，Poco 只能稳定读取页头和底栏，因此签到与余额保留 OCR 后备。
- 只领取签到和已到时宝箱，不点击提现、兑换、邀请好友或付费入口。

页面与状态标记：
- 首页 Activity 为 MainActivity，书架页包含 iv_search/rv_tabs；进入剧集后，短剧容器 ID 为
  container/root_textureview。书架页和播放器必须分开判断。
- 底栏中央“赚钱”进入福利中心，页头包含“福利中心/福利商城”。
- 宝箱只有显示“点击领金币”时才可领取；签到到账弹层包含“恭喜你获得”。
"""

from __future__ import annotations

from dataclasses import dataclass, replace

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
    DurationRewardSpec,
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
    ocr_locator,
    regex_locator,
    target,
    text_locator,
)
from hym.core.models import AppIdentity, Point, Rect, UiTreeSource
from hym.core.pages import ObservationProfile, PageSpec
from hym.core.targets import TargetSpec
from hym.runtime.context import AppContext
from hym.runtime.navigation import NavigationController
from hym.runtime.rewards import BalanceTask, CheckInTask, DurationRewardTask, WithdrawalTask
from hym.runtime.video import VideoContentTask


@dataclass(frozen=True, slots=True)
class HemaTheaterContentNavigation:
    """从剧场书架进入播放器，再复用通用视频浏览任务。"""

    base: NavigationController
    player_entry: TargetSpec
    feed_marker: TargetSpec

    @property
    def spec(self) -> AppSpec:
        return self.base.spec

    def go_home(self, context: AppContext, *, select_tab: bool = False) -> bool:
        if context.actions.exists(self.feed_marker, timeout=1.0):
            return True
        if not self.base.go_home(context, select_tab=True):
            context.timing.wait(
                max(0.0, float(context.option("theater_home_settle_seconds", 5.0)))
            )
            if not self.base.go_home(context, select_tab=True):
                return False
        if not context.actions.tap_target(self.player_entry, timeout=2.0):
            return False
        context.wait_for_page()
        return context.actions.exists(self.feed_marker, timeout=3.0)

    def recover_home(self, context: AppContext) -> None:
        if self.go_home(context, select_tab=True):
            return
        self.base.hard_restart_app(context)
        self.go_home(context, select_tab=True)

    def dismiss_popup_in(self, context: AppContext, popups, observation):
        return self.base.dismiss_popup_in(context, popups, observation)

    def emit_popup_dismissed(self, context: AppContext, target_id: str) -> None:
        self.base.emit_popup_dismissed(context, target_id)


def hema_theater_spec() -> AppSpec:
    package_name = "com.dz.hmjc"
    prefix = f"{package_name}:id/"
    profile = ObservationProfile(UiTreeSource.APPLICATION)

    home_tab = target(
        "河马剧场首页标签",
        text_locator("首页底栏文本", "首页", region=Rect(0.0, 0.90, 0.20, 1.0)),
        coordinate_locator("首页底栏坐标", Point(0.10, 0.96)),
        required=True,
    )
    home_marker = target(
        "河马剧场首页标记",
        id_locator("首页搜索ID", prefix + "iv_search"),
        id_locator("首页分类栏ID", prefix + "rv_tabs", priority=11),
        text_locator("首页热播文本", "热播", priority=20),
        ocr_locator(
            "首页热播OCR",
            "热播",
            mode="exact",
            region=Rect(0.0, 0.08, 0.20, 0.18),
            confidence=0.4,
            priority=80,
        ),
        required=True,
    )
    feed_marker = target(
        "河马剧场短剧流标记",
        id_locator("短剧容器ID", prefix + "container"),
        id_locator("视频画面ID", prefix + "root_textureview", priority=11),
        id_locator("剧名ID", prefix + "tv_name_new", priority=12),
        activity_locator(
            "新版短剧播放Activity",
            r"NewPlayDetailActivity$",
            package_name=package_name,
            priority=20,
        ),
        required=True,
    )
    task_entry = target(
        "河马剧场赚钱入口",
        id_locator("赚钱图标ID", prefix + "iv_welfare_bottom"),
        ocr_locator(
            "赚钱底栏OCR",
            "赚钱",
            mode="exact",
            region=Rect(0.40, 0.90, 0.60, 1.0),
            confidence=0.45,
        ),
        coordinate_locator("赚钱底栏坐标", Point(0.50, 0.96)),
        required=True,
    )
    task_marker = target(
        "河马剧场福利中心标记",
        text_locator("福利中心页头文本", "福利中心"),
        text_locator("福利商城页头文本", "福利商城", priority=21),
        ocr_locator(
            "福利中心页头OCR",
            "福利中心",
            mode="exact",
            region=Rect(0.0, 0.04, 0.55, 0.15),
            confidence=0.45,
        ),
        required=True,
    )
    ad_close = target(
        "河马剧场广告关闭",
        desc_locator("广告关闭描述", "关闭"),
        text_locator("广告关闭文本", "关闭"),
    )
    ad_close_fallback = target(
        "河马剧场广告关闭坐标兜底",
        coordinate_locator("广告右上角关闭坐标", Point(0.93, 0.085)),
    )
    ad = AdSpec(
        start_markers=(
            target(
                "河马剧场激励广告页",
                activity_locator(
                    "激励广告Activity",
                    r"(?:Reward|reward|Exciting|exciting).*Activity$",
                    package_name=package_name,
                ),
            ),
            target(
                "河马剧场广告倒计时",
                text_locator("广告倒计时文本", "秒后可领取", contains=True),
                ocr_locator(
                    "广告倒计时OCR",
                    r"\d+秒后可领取",
                    mode="regex",
                    region=Rect(0.52, 0.02, 0.98, 0.16),
                    confidence=0.4,
                ),
            ),
        ),
        completion_markers=(
            target(
                "河马剧场广告奖励到账",
                text_locator("广告奖励已领取文本", "已领取", contains=True),
                text_locator("广告领取成功文本", "领取成功", contains=True, priority=21),
                ocr_locator("广告奖励到账OCR", "奖励已到账", confidence=0.4),
            ),
        ),
        continue_targets=(),
        next_sequences=(),
        close_targets=(ad_close,),
        final_close_targets=(ad_close, ad_close_fallback),
        exit_targets=(task_marker, feed_marker),
        exit_strategy=AdExitStrategy.CLOSE_FIRST,
        completion_wait_seconds=60.0,
        max_cycles=5,
        max_back_attempts=2,
    )
    youth_mode = PopupDismissSpec(
        marker=target(
            "河马剧场青少年模式弹层",
            ocr_locator("青少年模式OCR", "青少年模式", confidence=0.45),
        ),
        close_target=target(
            "河马剧场青少年模式确认",
            coordinate_locator("我知道了坐标", Point(0.50, 0.91)),
        ),
    )
    pending_reward = PopupDismissSpec(
        marker=target(
            "河马剧场待领取奖励弹层",
            ocr_locator("待领取奖励OCR", "看短剧奖励待领取", confidence=0.45),
        ),
        close_target=target(
            "河马剧场待领取奖励关闭",
            coordinate_locator("待领取奖励关闭坐标", Point(0.855, 0.235)),
        ),
    )
    leave_player = PopupDismissSpec(
        marker=feed_marker,
        close_target=target(
            "河马剧场退出沉浸播放器",
            coordinate_locator("播放器左上角返回坐标", Point(0.055, 0.077)),
        ),
    )
    return AppSpec(
        identity=AppIdentity("hema_theater", package_name, "河马剧场", "3.11.1"),
        display_name="河马剧场",
        navigation=NavigationSpec(
            home_marker=home_marker,
            home_tab=home_tab,
            task_entry=task_entry,
            task_marker=task_marker,
            launch_intercepts=(youth_mode, pending_reward),
            home_intercepts=(youth_mode, pending_reward, leave_player),
            reselect_home_tab=False,
            select_home_tab_before_task=False,
            home_page=PageSpec(
                "hema_theater.home",
                package_name,
                (home_marker, home_tab),
                minimum_markers=2,
                observation_profile=profile,
            ),
            task_page=PageSpec(
                "hema_theater.task",
                package_name,
                (task_marker,),
                activity_patterns=(r"MainActivity$",),
                observation_profile=profile,
            ),
        ),
        check_in=CheckInSpec(
            stages=(
                CheckInStageSpec(
                    "领取新人签到",
                    (
                        target(
                            "河马剧场签到领取按钮",
                            text_locator(
                                "河马去签到文本",
                                "去签到",
                                region=Rect(0.70, 0.32, 0.98, 0.50),
                            ),
                            ocr_locator(
                                "河马去签到OCR",
                                "去签到",
                                mode="exact",
                                region=Rect(0.70, 0.32, 0.98, 0.50),
                                confidence=0.4,
                                priority=80,
                            ),
                            ocr_locator(
                                "签到领取OCR",
                                "领取",
                                mode="exact",
                                region=Rect(0.72, 0.46, 0.98, 0.62),
                                confidence=0.45,
                            ),
                        ),
                    ),
                ),
            ),
            success_targets=(
                target(
                    "河马剧场签到到账",
                    ocr_locator("签到到账OCR", "恭喜你获得", confidence=0.45),
                    regex_locator("签到金币结果", r"\d+金币", priority=81),
                    required=True,
                ),
            ),
            passive_success_targets=(
                target(
                    "河马剧场今日签到完成",
                    text_locator(
                        "河马已签到文本",
                        "已签到",
                        contains=True,
                        region=Rect(0.68, 0.32, 0.98, 0.50),
                    ),
                    text_locator(
                        "河马明日签到文本",
                        "明日签到",
                        contains=True,
                        region=Rect(0.68, 0.32, 0.98, 0.50),
                        priority=21,
                    ),
                    ocr_locator(
                        "河马签到完成状态OCR",
                        r"已签到|明日签到",
                        mode="regex",
                        region=Rect(0.68, 0.32, 0.98, 0.50),
                        confidence=0.45,
                    ),
                ),
            ),
            # 不声明无条件关闭坐标：页面已签到时没有弹层，坐标点击会误入提现任务。
            close_target=None,
        ),
        balance=BalanceSpec(
            assets=(
                BalanceAssetSpec(
                    "coin",
                    "金币",
                    target(
                        "河马剧场金币余额",
                        ocr_locator(
                            "金币余额OCR",
                            r"\d+",
                            mode="regex",
                            region=Rect(0.03, 0.12, 0.40, 0.23),
                            confidence=0.4,
                        ),
                    ),
                    unit="金币",
                ),
                BalanceAssetSpec(
                    "cash",
                    "现金",
                    target(
                        "河马剧场现金余额",
                        ocr_locator(
                            "现金余额OCR",
                            r"\d+(?:\.\d+)?",
                            mode="regex",
                            region=Rect(0.48, 0.12, 0.82, 0.23),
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
                    "河马剧场提现入口",
                    text_locator(
                        "顶部去提现文本",
                        "去提现",
                        region=Rect(0.65, 0.08, 0.98, 0.23),
                    ),
                    ocr_locator(
                        "顶部去提现OCR",
                        "去提现",
                        mode="exact",
                        region=Rect(0.65, 0.08, 0.98, 0.23),
                        confidence=0.4,
                    ),
                ),
            ),
            available_region=Rect(0.48, 0.11, 0.86, 0.23),
            minimum_region=Rect(0.04, 0.29, 0.96, 0.49),
            details_region=Rect(0.03, 0.26, 0.97, 0.88),
        ),
        ad=ad,
        ad_entry=None,
        duration_reward=DurationRewardSpec(
            reward_target=target(
                "河马剧场宝箱奖励",
                regex_locator("宝箱领取文本", r"点击领\d+金币", priority=20),
                ocr_locator(
                    "宝箱领取OCR",
                    r"点击领\s*\d+\s*金币",
                    mode="regex",
                    region=Rect(0.62, 0.62, 0.98, 0.96),
                    confidence=0.4,
                ),
            ),
            success_target=target(
                "河马剧场宝箱到账",
                ocr_locator("开宝箱奖励OCR", "开宝箱奖励", confidence=0.45),
                ocr_locator("宝箱恭喜获得OCR", "恭喜获得开宝箱奖励", confidence=0.45),
            ),
            ad_target=target(
                "河马剧场宝箱附加广告奖励",
                text_locator("看视频再领金币文本", "看视频最高再领", contains=True),
                ocr_locator(
                    "看视频再领金币OCR",
                    r"看视频最高再领\d+金币",
                    mode="regex",
                    confidence=0.4,
                ),
            ),
            close_target=target(
                "河马剧场宝箱弹层关闭",
                coordinate_locator("宝箱弹层关闭坐标", Point(0.86, 0.18)),
            ),
            result_wait_seconds=2.0,
        ),
        content=VideoContentSpec(
            feed_marker=feed_marker,
            ad_markers=(
                target(
                    "河马剧场短剧广告标记",
                    text_locator("广告文本", "广告", contains=True),
                    text_locator("立即下载文本", "立即下载", contains=True, priority=21),
                    text_locator("查看详情文本", "查看详情", contains=True, priority=22),
                ),
            ),
            normal_markers=(feed_marker,),
            long_markers=(
                target(
                    "河马剧场长内容标记",
                    text_locator("全剧集文本", "全", contains=True),
                    id_locator("选集按钮ID", prefix + "episode_enter_bar", priority=11),
                ),
            ),
            interaction=InteractionSpec(),
        ),
        observation_profile=profile,
    )


def create_plugin() -> ComposedAppPlugin:
    spec = hema_theater_spec()
    navigation = NavigationController(spec)
    video = spec.video
    if video is None:
        raise ValueError("河马剧场缺少短剧内容规格")
    player_entry = target(
        "河马剧场短剧播放入口",
        text_locator("继续观看文本", "继续观看"),
        id_locator("短剧卡片播放ID", "com.dz.hmjc:id/iv_play", priority=11),
        coordinate_locator("首个短剧卡片坐标", Point(0.25, 0.40), priority=90),
    )
    content_navigation = HemaTheaterContentNavigation(
        navigation,
        player_entry,
        video.feed_marker,
    )
    content = VideoContentTask(spec.identity, video, content_navigation)

    def go_fresh_task_page(context: AppContext) -> bool:
        navigation.hard_restart_app(context)
        return navigation.go_task_page(context)

    tasks = create_daily_task_set(
        spec,
        navigation=navigation,
        content_handler=content.run,
    )
    tasks = replace(
        tasks,
        check_in=CheckInTask(spec, go_fresh_task_page).run,
        balance=BalanceTask(spec, go_fresh_task_page).run,
        withdrawal=WithdrawalTask(spec, go_fresh_task_page).run,
        duration_reward=DurationRewardTask(spec, go_fresh_task_page).run,
    )
    return create_daily_plugin(spec, navigation=navigation, tasks=tasks)
