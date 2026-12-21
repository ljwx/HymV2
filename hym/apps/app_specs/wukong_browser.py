"""
悟空浏览器业务核对说明

每日流程：启动 -> 签到/刷短剧随机先后 -> 领取宝箱 -> 按概率看广告 -> 记录余额。

任务与限制：
- 新闻、小说、视频共用在线时长，当前“看剧”入口最稳定，主线使用连续短剧/视频。
- 明确广告或下载推广只短暂停留，不点赞、不进入主页。
- 宝箱和广告失败不阻断主线；签到只有出现领取弹窗或明确完成标记才记为成功。
- 任务页已达标的“待领取”计时红包会限量领取，不能把普通“今日”文案当成成功。
- 累计金币与追加广告共用入口，回执分别核对。任一未确认时当日不重复提交。

页面与状态标记：
- 主页面底栏包含“首页/赚钱”，“看剧”进入竖屏内容流。
- 内容流包含“观看完整漫剧/系列剧”；进入任务页前先退出沉浸流，再点底栏“赚钱”。
- 无障碍树为空是当前 App 特性，规格选用原生树，不需要修改设备驱动。
"""

from __future__ import annotations

from dataclasses import dataclass

from hym.apps.app_specs.common import TaskPagePopupNavigator, ad_reward_receipt, text_target
from hym.apps.plugin import ComposedAppPlugin, create_daily_plugin
from hym.apps.specs import (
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
)
from hym.apps.targets import (
    region_text_target,
    coordinate_locator,
    desc_locator,
    ocr_locator,
    regex_locator,
    target,
    text_locator,
)
from hym.core.control import TaskScope
from hym.core.models import AppIdentity, Point, Rect, UiTreeSource, WorkflowStatus
from hym.core.pages import ObservationProfile, PageSpec
from hym.runtime.ads import AdStateMachine
from hym.runtime.context import AppContext, DailyActionStatus
from hym.runtime.navigation import NavigationController
from hym.runtime.rewards import TimedRewardTask
from hym.runtime.workflow import StepDefinition, StepOutcome


def wukong_browser_spec() -> AppSpec:
    package_name = "com.cat.readall"
    prefix = f"{package_name}:id/"
    profile = ObservationProfile(UiTreeSource.APPLICATION)

    home_tab = target(
        "悟空浏览器看剧入口",
        text_locator("看剧底栏文本", "看剧", region=Rect(0.10, 0.88, 0.45, 1.0)),
        ocr_locator(
            "看剧底栏OCR",
            "看剧",
            mode="exact",
            region=Rect(0.10, 0.88, 0.45, 1.0),
            confidence=0.45,
        ),
        required=True,
    )
    bottom_bar = target(
        "悟空浏览器主页面底栏",
        text_locator("首页底栏文本", "首页", region=Rect(0.0, 0.88, 0.24, 1.0)),
        text_locator("赚钱底栏标记", "赚钱", region=Rect(0.35, 0.88, 0.72, 1.0), priority=21),
        ocr_locator(
            "首页底栏OCR",
            "首页",
            mode="exact",
            region=Rect(0.0, 0.88, 0.24, 1.0),
            confidence=0.45,
        ),
        required=True,
    )
    feed_marker = target(
        "悟空浏览器短剧流标记",
        text_locator("完整漫剧文本", "观看完整漫剧", contains=True),
        text_locator("系列剧文本", "系列剧", contains=True, priority=21),
        text_locator("推荐顶部文本", "推荐", region=Rect(0.30, 0.02, 0.70, 0.16), priority=22),
        required=True,
    )
    task_entry = target(
        "悟空浏览器赚钱入口",
        text_locator("赚钱底栏文本", "赚钱", region=Rect(0.35, 0.88, 0.72, 1.0)),
        ocr_locator(
            "赚钱底栏OCR",
            "赚钱",
            mode="exact",
            region=Rect(0.35, 0.88, 0.72, 1.0),
            confidence=0.45,
        ),
        coordinate_locator("底栏赚钱入口坐标", Point(0.54, 0.96)),
        required=True,
    )
    task_marker = target(
        "悟空浏览器任务页标记",
        text_locator("今日已赚文本", "今日已赚", contains=True),
        text_locator("开宝箱文本", "开宝箱得金币", contains=True, priority=21),
        text_locator("签到文本", "签到", priority=22),
        ocr_locator("今日已赚OCR", "今日已赚", mode="contains", confidence=0.45),
        ocr_locator("日常任务OCR", "日常任务", mode="contains", confidence=0.45, priority=81),
        ocr_locator("开宝箱OCR", "开宝箱得金币", confidence=0.45, priority=82),
        required=True,
    )
    ad_close = target(
        "悟空浏览器广告关闭",
        desc_locator("广告关闭描述", "关闭"),
        text_locator("广告关闭文本", "关闭", priority=21),
        coordinate_locator("广告右上角关闭坐标", Point(0.94, 0.06)),
    )
    ad = AdSpec(
        start_markers=(
            text_target("悟空浏览器广告倒计时", "秒后可领奖励", contains=True),
            text_target("悟空浏览器激励广告", "广告", contains=True),
        ),
        completion_markers=(
            text_target("悟空浏览器广告到账", "领取成功", contains=True),
            ad_reward_receipt("悟空浏览器广告奖励回执"),
        ),
        exit_ready_markers=(
            text_target("悟空浏览器广告奖励获得", "已获得", contains=True),
        ),
        continue_targets=(),
        next_sequences=(),
        close_targets=(ad_close,),
        exit_prompt_markers=(text_target("悟空浏览器追加金币提示", "看视频再得", contains=True),),
        exit_prompt_continue_targets=(
            text_target("悟空浏览器追加金币继续", "看视频再得", contains=True),
        ),
        exit_prompt_close_targets=(text_target("悟空浏览器追加金币退出", "坚持退出"),),
        final_close_targets=(ad_close,),
        exit_targets=(task_marker, feed_marker),
        exit_after_wait_with_back=True,
        completion_wait_seconds=50.0,
        extra_rounds_min=1,
        extra_rounds_max=1,
    )
    restore_widget = PopupDismissSpec(
        marker=text_target("悟空浏览器金币挂件提示", "恢复金币挂件", contains=True),
        close_target=text_target("悟空浏览器金币挂件确认", "我知道了"),
    )

    return AppSpec(
        identity=AppIdentity("wukong_browser", package_name, "悟空浏览器", "1.0.0"),
        display_name="悟空浏览器",
        navigation=NavigationSpec(
            home_marker=bottom_bar,
            home_tab=home_tab,
            task_entry=task_entry,
            task_marker=task_marker,
            launch_intercepts=(restore_widget,),
            home_intercepts=(restore_widget,),
            reselect_home_tab=True,
            select_home_tab_before_task=False,
            home_page=PageSpec(
                "wukong_browser.main",
                package_name,
                (bottom_bar,),
                activity_patterns=(r"BrowserMainActivity$",),
                observation_profile=profile,
            ),
            task_page=PageSpec(
                "wukong_browser.task",
                package_name,
                (task_marker,),
                observation_profile=profile,
            ),
        ),
        check_in=CheckInSpec(
            stages=(
                CheckInStageSpec(
                    "领取每日签到",
                    (
                        target(
                            "悟空浏览器签到按钮",
                            text_locator("去签到文本", "去签到"),
                            text_locator("立即签到文本", "立即签到", priority=21),
                            ocr_locator("去签到OCR", "去签到", mode="exact", confidence=0.45),
                        ),
                    ),
                ),
            ),
            success_targets=(
                target(
                    "悟空浏览器签到成功",
                    text_locator("今日签到奖励文本", "今日签到领", contains=True),
                    text_locator("连续签到结果文本", "已连续签到", contains=True, priority=21),
                    text_locator("已签到文本", "已签到", contains=True),
                    text_locator("明日再来文本", "明日再来", priority=22),
                    regex_locator("连续签到天数", r"连续签到\d+天", priority=23),
                    ocr_locator(
                        "今日签到奖励OCR",
                        "今日签到领",
                        mode="contains",
                        confidence=0.45,
                    ),
                    required=True,
                ),
            ),
            close_target=target(
                "悟空浏览器签到奖励立即领取",
                text_locator("立即领取文本", "立即领取"),
                ocr_locator("立即领取OCR", "立即领取", mode="exact", confidence=0.45),
            ),
        ),
        balance=BalanceSpec(
            assets=(
                BalanceAssetSpec(
                    "coin",
                    "金币",
                    target(
                        "悟空浏览器金币余额",
                        ocr_locator(
                            "金币余额OCR",
                            r"金币\s*\d+(?:\.\d+)?",
                            mode="regex",
                            region=Rect(0.03, 0.05, 0.24, 0.11),
                            confidence=0.4,
                        ),
                    ),
                    unit="金币",
                ),
            ),
        ),
        ad=ad,
        ad_entry=target(
            "悟空浏览器广告奖励入口",
            text_locator("看广告文本", "看广告", contains=True),
            ocr_locator("看广告OCR", "看广告", confidence=0.45),
        ),
        duration_reward=DurationRewardSpec(
            reward_target=target(
                "悟空浏览器宝箱奖励",
                text_locator("开宝箱文本", "开宝箱得金币", contains=True),
                ocr_locator("开宝箱OCR", "开宝箱得金币", confidence=0.45),
            ),
            success_target=target(
                "悟空浏览器宝箱到账",
                text_locator("恭喜获得文本", "恭喜获得", contains=True),
                regex_locator("宝箱冷却时间", r"\d+分\d+秒", priority=21),
                ocr_locator(
                    "宝箱冷却时间OCR",
                    r"\d+分\d+秒",
                    mode="regex",
                    region=Rect(0.70, 0.68, 1.0, 0.92),
                    confidence=0.4,
                ),
            ),
            close_target=target(
                "悟空浏览器宝箱弹窗关闭",
                coordinate_locator("宝箱弹窗底部关闭坐标", Point(0.50, 0.80)),
            ),
        ),
        content=VideoContentSpec(
            feed_marker=feed_marker,
            ad_markers=(
                text_target("悟空浏览器视频广告标记", "广告", contains=True),
                text_target("悟空浏览器视频下载标记", "立即下载", contains=True),
                text_target("悟空浏览器视频详情标记", "查看详情", contains=True),
            ),
            normal_markers=(feed_marker,),
            long_markers=(text_target("悟空浏览器长视频标记", "选集", contains=True),),
            interaction=InteractionSpec(),
        ),
        observation_profile=profile,
    )


@dataclass(frozen=True, slots=True)
class WukongAccumulatedRewardTask:
    """每轮领取一组累计金币，并只追加一次高额广告奖励。"""

    spec: AppSpec
    task_page: TaskPagePopupNavigator

    def run(self, context: AppContext) -> StepOutcome:
        action = "wukong_accumulated"
        if context.daily_action_status(action) in {
            DailyActionStatus.PENDING_CONFIRMATION, DailyActionStatus.UNCERTAIN,
        }:
            return StepOutcome.unconfirmed("此前累计金币领取结果不明，今天不再重复点击")
        if not self.task_page(context):
            return StepOutcome.failure("累计金币奖励前无法进入任务页")
        region = Rect(0.30, 0.14, 0.70, 0.26)
        claim = region_text_target(
            "悟空浏览器累计金币领取", "领取金币", region,
            strategy="累计金币领取", confidence=0.45,
        )
        receipt = region_text_target(
            "悟空浏览器累计金币回执", r"^(?:已领取|领取成功)(?:\s*\d+\s*金币)?$",
            region, strategy="累计金币回执", confidence=0.55, mode="regex",
        )
        entry = context.actions.resolve(claim, timeout=1.5)
        if not entry.found or entry.target is None:
            return StepOutcome.skipped("当前没有可领取的累计金币")

        def checkpoint() -> None:
            context.mark_daily_action(action, DailyActionStatus.PENDING_CONFIRMATION, target_id=claim.target_id)

        if not context.actions.tap_resolved(entry.target, before_input=checkpoint):
            context.mark_daily_action(action, DailyActionStatus.UNCERTAIN)
            return StepOutcome.unconfirmed("累计金币点击结果不明，停止重复提交")
        context.timing.operation_delay()
        page = self.spec.navigation.task_page

        def claimed(observation):
            if not context.actions.match_page(page, observation=observation, visual_fallback=False).matched:
                return None
            if context.actions.resolve_in(claim, observation).found:
                return None
            return True if context.actions.resolve_in(receipt, observation).found else None

        # 同一次输入可直接进入广告，先看原按钮是否变成已领取，返回后再复核一次。
        goals = (*page.markers, claim, receipt)
        confirmed = context.actions.wait_until(goals, claimed, timeout=0)
        ad = AdStateMachine().run(context, self.spec.ad) if self.spec.ad else None
        ad_confirmed = ad is not None and ad.status is WorkflowStatus.SUCCESS
        if ad_confirmed:
            context.timing.clock.sleep(context.sample_seconds(
                "wukong_reward_settle_seconds", 7.0, 10.0, default_center=8.0, reward_wait=True,
            ))
            context.record_reward("wukong_accumulated_ad", "悟空累计金币追加广告奖励已完成",
                                  workflow_id="daily", step_id="领取累计金币")
        if not confirmed:
            confirmed = context.actions.wait_until(goals, claimed, timeout=2)
        outputs = {"additional_ad_completed": ad_confirmed, "ad_status": ad.status.value if ad else None}
        if not confirmed:
            context.mark_daily_action(action, DailyActionStatus.UNCERTAIN, **outputs)
            return StepOutcome.unconfirmed("累计金币已提交，未取得基础奖励回执", **outputs)
        # 基础奖励与追加广告共用同一个入口，后者不明时不能再点原按钮。
        partial = ad is not None and not ad_confirmed
        status = DailyActionStatus.UNCERTAIN if partial else DailyActionStatus.CONFIRMED
        context.mark_daily_action(action, status, evidence_target_id=receipt.target_id, **outputs)
        context.record_reward("wukong_accumulated_coin", "悟空累计金币已领取",
                              workflow_id="daily", step_id="领取累计金币", evidence_target_id=receipt.target_id)
        if partial:
            return StepOutcome(WorkflowStatus.PARTIAL, "累计金币已领取，追加广告奖励未确认",
                               {**outputs, "reward_state": "unconfirmed", "evidence_target_id": receipt.target_id})
        return StepOutcome.confirmed("累计金币已领取", evidence_target_id=receipt.target_id, **outputs)


def create_plugin() -> ComposedAppPlugin:
    spec = wukong_browser_spec()
    navigation = NavigationController(spec)
    surprise = PopupDismissSpec(
        marker=target(
            "悟空浏览器惊喜奖励弹窗",
            text_locator("惊喜奖励文本", "惊喜奖励", contains=True),
            text_locator("恭喜获得文本", "恭喜获得", contains=True, priority=21),
            ocr_locator("惊喜奖励OCR", "惊喜奖励", confidence=0.45),
        ),
        close_target=target(
            "悟空浏览器惊喜奖励弹窗关闭",
            coordinate_locator("惊喜奖励底部关闭坐标", Point(0.50, 0.80)),
        ),
    )
    task_page = TaskPagePopupNavigator(
        navigation,
        (surprise,),
        max_dismissals=2,
    )
    pending = TimedRewardTask(
        task_page=task_page,
        limit=4,
        label="计时红包",
        pending=region_text_target(
            "悟空浏览器已达标计时红包", "待领取", Rect(0.03, 0.68, 0.70, 0.81),
            strategy="计时红包待领取", confidence=0.45,
        ),
    )
    accumulated = WukongAccumulatedRewardTask(spec, task_page)
    return create_daily_plugin(
        spec,
        navigation=navigation,
        task_page_navigator=task_page,
        extra_steps=lambda _: (
            StepDefinition(
                "领取计时红包",
                "领取已达标计时红包",
                pending.run,
                recovery=navigation.recover_home,
                task_scope=TaskScope.FULL_ONLY,
            ),
            StepDefinition(
                "领取累计金币",
                "领取累计金币及一次追加广告奖励",
                accumulated.run,
                recovery=navigation.recover_home,
                task_scope=TaskScope.FULL_ONLY,
            ),
        ),
    )
