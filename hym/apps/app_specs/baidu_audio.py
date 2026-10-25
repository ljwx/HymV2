"""
百度畅听版每日流程：确认自动签到、浏览短剧并记录共享百度余额。
任务独立记录运行结果；主页面底栏和现金页收益文案作为页面标记。
"""

from __future__ import annotations

from hym.runtime.navigation_budget import navigation_operation

from dataclasses import dataclass, replace

from hym.apps.app_specs.common import TaskPagePopupNavigator, text_target
from hym.apps.app_specs.baidu_common import balance_header, chest_choice_popup
from hym.apps.daily import DailyWorkflowBuilder
from hym.apps.plugin import ComposedAppPlugin, create_daily_plugin, create_daily_task_set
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
    WithdrawalSpec,
)
from hym.apps.targets import (
    activity_locator,
    coordinate_locator,
    desc_locator,
    ocr_locator,
    regex_locator,
    target,
    text_locator,
)
from hym.core.control import TaskScope
from hym.core.events import EventLevel
from hym.core.models import AppIdentity, Point, Rect, SwipeGesture, SystemKey, UiTreeSource, WorkflowStatus
from hym.core.pages import ObservationProfile, PageSpec
from hym.core.targets import TargetSpec
from hym.runtime.ads import AdStateMachine
from hym.runtime.context import AppContext, DailyActionStatus
from hym.runtime.navigation import NavigationController
from hym.runtime.rewards import CheckInTask
from hym.runtime.reward_policy import run_optional_ad
from hym.runtime.workflow import StepDefinition, StepOutcome, WorkflowDefinition


_LOGIN_REQUIRED = target(
    "百度畅听版账号未登录",
    text_locator("畅听点击登录文本", "点击登录"),
    ocr_locator(
        "畅听点击登录OCR",
        "点击登录",
        mode="exact",
        region=Rect(0.0, 0.18, 0.25, 0.38),
        confidence=0.45,
    ),
    text_locator("畅听微信登录领取文本", "微信登录领取", region=Rect(.15, .56, .85, .68)),
    ocr_locator("畅听微信登录领取OCR", "微信登录领取", mode="exact",
                region=Rect(.15, .56, .85, .68), confidence=.4),
    text_locator("畅听登录秒提现文本", "登录秒提现", region=Rect(.15, .10, .85, .20)),
    ocr_locator("畅听登录秒提现OCR", "登录秒提现", mode="exact",
                region=Rect(.15, .10, .85, .20), confidence=.4),
)


@dataclass(frozen=True, slots=True)
class BaiduAudioWorkflowBuilder:
    """账号未登录时在业务任务前快速结束，避免逐项导航重试。"""

    base: DailyWorkflowBuilder

    @property
    def tasks(self):
        return self.base.tasks

    def build(self, context: AppContext) -> WorkflowDefinition:
        definition = self.base.build(context)
        login_check = StepDefinition(
            "检查登录状态",
            "检查登录状态",
            self._check_login,
            required=True,
            continue_on_failure=False,
            capture_on_failure=False,
            allow_interruption_after=False,
            task_scope=TaskScope.SETUP,
        )
        return WorkflowDefinition(
            definition.workflow_id,
            definition.display_name,
            (*definition.steps[:2], login_check, *definition.steps[2:]),
        )

    @staticmethod
    def _check_login(context: AppContext) -> StepOutcome:
        if not context.actions.exists(_LOGIN_REQUIRED, timeout=1.5):
            return StepOutcome.success("当前未发现登录拦截")
        context.emit(
            "app.account.login_required",
            "应用账号未登录",
            "百度畅听版账号未登录，本轮不执行奖励任务",
            level=EventLevel.WARNING,
            workflow_id="daily",
            step_id="检查登录状态",
            status="blocked",
        )
        return StepOutcome.failure("账号未登录，已停止百度畅听版本轮任务", retryable=False)


def _scrolled_rewards_header() -> TargetSpec:
    return target(
        "百度畅听任务列表已下翻",
        ocr_locator("畅听悬浮现金栏OCR", r"^现金\s*[:：]\s*\d+(?:\.\d+)?$",
                    mode="regex", region=Rect(.30, .059, .57, .086), confidence=.45),
    )


@dataclass(frozen=True, slots=True)
class BaiduAudioTaskPageNavigator:
    """Enter once, clear task-page campaigns, then use normal recovery if needed."""

    base: TaskPagePopupNavigator
    coin_reward_ad_target: TargetSpec | None = None
    ad_spec: AdSpec | None = None

    @navigation_operation
    def __call__(self, context: AppContext) -> bool:
        self._restore_player_source(context)
        # 下翻后的任务页先恢复顶部，防止底栏兜底坐标误点任务活动。
        self._restore_rewards_header(context)
        if not self.base(context):
            return False
        self._restore_rewards_header(context)
        return True

    def _restore_rewards_header(self, context: AppContext) -> None:
        """固定区域红包定位前，先退出任务列表的悬浮收益栏状态。"""
        sticky = _scrolled_rewards_header()
        preserve = self.base.navigation.spec.navigation.task_preserve
        header = balance_header("百度畅听版")
        task_marker = self.base.navigation.spec.navigation.task_marker
        for _ in range(3):
            observation = context.actions.observe_for((sticky, header, task_marker, *preserve), include_screenshot=True)
            if (observation is None
                    or observation.activity.package_name != self.base.navigation.spec.identity.package_name):
                return
            if any(context.actions.resolve_in(t, observation).found for t in preserve):
                return
            if context.actions.resolve_in(header, observation).found:
                return
            if not (context.actions.resolve_in(sticky, observation).found
                    or context.actions.resolve_in(task_marker, observation).found):
                return
            if not context.actions.swipe(SwipeGesture(Point(.50, .28), Point(.50, .84), .65)):
                return
            context.emit("navigation.task.scroll_top", "恢复奖励列表顶部",
                         "任务列表处于下翻位置，先恢复红包与签到所在区域",
                         workflow_id="daily", status="recovering")
            context.timing.operation_delay()

    def _restore_player_source(self, context: AppContext) -> None:
        navigation = self.base.navigation
        spec = navigation.spec
        progress = context.step_progress("baidu_audio.player_restore")
        retry_after = context.step_progress("navigation.task").get("retry_after", 0)
        if (spec.video is None
                or context.timing.clock.now().timestamp() < retry_after):
            return
        protected = (spec.navigation.home_marker, spec.navigation.task_marker, *spec.navigation.task_preserve) + tuple(
            p.marker for p in (*self.base.popups, *spec.navigation.home_intercepts) if p.marker is not None
        ) + (() if spec.ad is None else spec.ad.start_markers)
        observation = context.actions.observe_for((*protected, spec.video.feed_marker), include_screenshot=True)
        if observation is None or observation.activity.package_name != spec.identity.package_name:
            return
        if spec.ad is not None and any(
            context.actions.resolve_in(t, observation).found for t in spec.ad.start_markers
        ):
            # 此处正要恢复任务页；广告播放由独立状态机负责。明确广告页先返回，
            # 随后的挽留交给已声明弹窗处理，避免把广告当成任务页继续等待。
            close = navigation.find_popup_close_in(context, spec.navigation.task_intercepts, observation)
            dismissed = (context.actions.tap_resolved(close) if close is not None
                         else context.actions.press(SystemKey.BACK))
            if dismissed:
                context.emit("navigation.ad.back", "退出任务页前的广告干扰",
                             "已确认广告页面，关闭或返回后继续恢复任务页", status="recovering")
                context.timing.operation_delay()
            return
        if any(context.actions.resolve_in(t, observation).found for t in protected):
            return
        if not context.actions.resolve_in(spec.video.feed_marker, observation).found:
            return
        # 只在明确的无底栏播放器中恢复来源页，奖励弹层和广告不进入重启分支。
        if not context.actions.press(SystemKey.BACK):
            return
        if context.actions.wait_for_any(
            (spec.navigation.home_marker, spec.navigation.task_marker), timeout=2.0,
        ) is not None:
            return
        if progress.get("restarted"):
            return  # 一次重启额度只限制重启；后续已识别播放器仍允许正常返回。
        progress["restarted"] = True
        context.emit(
            "navigation.player.restart", "播放器返回恢复",
            "播放器返回后仍未恢复底栏，本轮仅重启一次应用再进入任务页",
            workflow_id="daily", status="recovering",
        )
        navigation.hard_restart_app(context)

    def claim_coin_reward_ad(self, context: AppContext) -> StepOutcome:
        target = self.coin_reward_ad_target
        if target is None or self.ad_spec is None:
            return StepOutcome.skipped("当前没有金币弹窗广告奖励")
        if not self.base.navigation.go_task_page(context):
            return StepOutcome.skipped("金币弹窗奖励入口暂不可用")
        resolved = context.actions.resolve(target, timeout=1.0)
        if not resolved.found or resolved.target is None:
            return StepOutcome.skipped("当前没有金币弹窗广告奖励")
        if context.daily_value("coin_reward_ad_attempted") is not None:
            return StepOutcome.skipped("今天已经尝试过金币弹窗广告奖励")

        def activate():
            context.mark_daily("coin_reward_ad_attempted", True)
            return context.actions.tap_resolved(resolved.target)

        outcome = run_optional_ad(context, self.ad_spec, "领取弹窗附加广告", activate,
                                  evidence=resolved.target.evidence)
        if outcome.status is WorkflowStatus.SUCCESS:
            context.record_reward(
                "baidu_audio_coin_reward_ad",
                "百度畅听金币弹窗附加广告奖励已确认",
                workflow_id="daily",
                step_id="领取弹窗附加广告",
            )
        if outcome.status is not WorkflowStatus.SUCCESS:
            self.base(context)
        return outcome


@dataclass(frozen=True, slots=True)
class BaiduAudioCheckInTask(CheckInTask):
    """签到行可能在任务列表下方；只在确认任务页后有限查找。"""

    def _run_states(self, context, spec, checkpoint):
        self._find_check_in_row(context, spec, action_max_y=.70)
        return CheckInTask._run_states(self, context, spec, checkpoint)


@dataclass(frozen=True, slots=True)
class BaiduAudioPendingRewardTask:
    """领取已达标的文章/视频红包，提交后必须取得回执。"""

    spec: AppSpec
    task_page: BaiduAudioTaskPageNavigator

    def run(self, context: AppContext) -> StepOutcome:
        section = target(
            "畅听看文章视频红包区",
            text_locator("畅听内容红包标题文本", "看文章视频", contains=True),
            ocr_locator("畅听内容红包标题OCR", "看文章视频", mode="contains",
                        region=Rect(.03, .25, .72, .33), confidence=.45),
        )
        pending = tuple(target(
            f"畅听第{index + 1}档内容红包待领取",
            text_locator("内容红包待领取文本", "待领取",
                         region=Rect(.065 + index * .148, .40, .205 + index * .148, .45)),
            ocr_locator("内容红包待领取OCR", "待领取", mode="exact",
                        region=Rect(.065 + index * .148, .40, .205 + index * .148, .45), confidence=.45),
        ) for index in range(6))
        receipt = target(
            "畅听内容红包领取回执",
            regex_locator("内容红包领取回执文本", r"^(?:金币到账|领取成功|恭喜获得)(?:\s*\d+\s*金币)?$"),
            ocr_locator("内容红包领取回执OCR", r"^(?:金币到账|领取成功|恭喜获得)(?:\s*\d+\s*金币)?$",
                        mode="regex", region=Rect(.10, .15, .90, .75), confidence=.65),
        )
        claimed = 0
        for _ in range(min(6, max(1, int(context.option("pending_reward_claim_count", 3))))):
            if not self.task_page(context):
                return StepOutcome.failure("畅听内容红包领取前未恢复任务页")
            preserve = self.spec.navigation.task_preserve
            observation = context.actions.observe_for((section, *pending, *preserve), include_screenshot=True)
            if (observation is None or observation.activity.package_name != self.spec.identity.package_name
                    or any(context.actions.resolve_in(t, observation).found for t in preserve)
                    or not context.actions.resolve_in(section, observation).found):
                break
            candidate = next(((index, resolved.target) for index, goal in enumerate(pending)
                              if context.daily_action_status(f"content_reward:{index}") is DailyActionStatus.NOT_STARTED
                              and (resolved := context.actions.resolve_in(goal, observation)).found
                              and resolved.target is not None), None)
            if candidate is None:
                break
            index, button = candidate
            checkpoint = f"content_reward:{index}"
            context.mark_daily_action(checkpoint, DailyActionStatus.PENDING_CONFIRMATION,
                                      workflow_id="daily", step_id="领取内容红包")
            if not context.actions.tap_resolved(button):
                context.mark_daily_action(checkpoint, DailyActionStatus.UNCERTAIN)
                return StepOutcome.unconfirmed("畅听内容红包点击结果不明，保留待确认记录")
            last = None
            def confirmed(current):
                nonlocal last
                last = current
                if current.activity.package_name != self.spec.identity.package_name:
                    return None
                if self.spec.ad and any(context.actions.resolve_in(t, current).found for t in self.spec.ad.start_markers):
                    return "ad"
                return "receipt" if context.actions.resolve_in(receipt, current).found else None
            state = context.actions.wait_until(
                (receipt, *(() if self.spec.ad is None else self.spec.ad.start_markers)), confirmed, timeout=8,
            )
            if state != "receipt":
                context.mark_daily_action(checkpoint, DailyActionStatus.UNCERTAIN)
                artifacts = () if last is None else context.diagnostics.capture(
                    "baidu_audio-内容红包未确认", observation=last,
                    metadata=context.diagnostic_metadata("daily", "领取内容红包", "未取得领取回执", 0),
                )
                if state == "ad":
                    context.actions.press(SystemKey.BACK)
                return StepOutcome(WorkflowStatus.NO_PROGRESS,
                                   "内容红包未取得领取回执，停止重复提交；广告留给独立预算处理",
                                   {"claimed_count": claimed}, artifacts)
            context.mark_daily_action(checkpoint, DailyActionStatus.CONFIRMED)
            context.record_reward("baidu_audio_content_reward", "已达标内容红包已取得领取回执",
                                  workflow_id="daily", step_id="领取内容红包",
                                  evidence_target_id=receipt.target_id)
            claimed += 1
            context.actions.press(SystemKey.BACK)
            context.timing.operation_delay()
        return (StepOutcome.success("畅听已达标内容红包领取完成", claimed_count=claimed)
                if claimed else StepOutcome.skipped("当前没有可提交的已达标内容红包"))


def baidu_audio_spec() -> AppSpec:
    package_name = "com.baidu.searchbox.tomas"
    profile = ObservationProfile(UiTreeSource.APPLICATION)
    chest_choice = chest_choice_popup("百度畅听版")
    treasure_campaign = PopupDismissSpec(
        marker=target(
            "百度畅听版寻宝活动弹窗",
            text_locator("畅听寻宝活动标题文本", "寻宝得现金"),
            ocr_locator("畅听寻宝活动标题OCR", "寻宝得现金", mode="exact",
                        region=Rect(.15, .14, .85, .24), confidence=.4),
        ),
        close_target=target(
            "百度畅听版关闭寻宝活动",
            ocr_locator("畅听寻宝活动右上关闭OCR", r"^[×Xx✕✖]$", mode="regex",
                        region=Rect(.82, .16, .92, .23), confidence=.3),
            coordinate_locator("畅听寻宝活动右上关闭坐标", Point(.87, .195)),
        ),
    )
    update_popup = PopupDismissSpec(
        marker=target(
            "百度畅听版版本更新弹窗",
            activity_locator(
                "畅听版本更新Activity", r"com\.baidu\.searchbox\.update\.UpdateDialogActivity$",
                package_name=package_name,
            ),
        ),
        close_target=target(
            "百度畅听版取消版本更新",
            desc_locator("畅听版本更新关闭描述", "关闭"),
            text_locator("畅听版本更新关闭文本", "关闭"),
        ),
    )
    leave_prompt = PopupDismissSpec(
        marker=target(
            "百度畅听版离开挽留弹窗",
            text_locator("畅听确定离开文本", "确定要离开吗"),
            ocr_locator("畅听确定离开OCR", "确定要离开吗", region=Rect(0.15, 0.32, 0.85, 0.43), confidence=0.3),
        ),
        close_target=target(
            "百度畅听版取消离开挽留",
            text_locator("畅听挽留残忍离开文本", "残忍离开"),
            ocr_locator("畅听挽留残忍离开OCR", "残忍离开", region=Rect(0.25, 0.58, 0.75, 0.72), confidence=0.4),
        ),
    )
    boost_prompt = PopupDismissSpec(
        marker=target(
            "百度畅听版翻倍特权弹窗",
            text_locator("畅听翻倍特权标题", "送你一个翻倍特权", contains=True),
            ocr_locator("畅听翻倍特权标题OCR", "送你一个翻倍特权",
                        region=Rect(0.18, 0.25, 0.82, 0.37), confidence=0.3),
        ),
        close_target=target(
            "百度畅听版关闭翻倍特权",
            desc_locator("畅听翻倍特权关闭描述", "关闭"),
            ocr_locator("畅听翻倍特权关闭OCR", r"[×Xx✕✖]", mode="regex",
                        region=Rect(0.77, 0.24, 0.87, 0.30), confidence=0.3),
        ),
    )
    challenge_prompt = PopupDismissSpec(
        marker=target(
            "百度畅听版连续打卡挑战弹窗",
            text_locator("畅听打卡挑战标题", "打卡白拿20元", contains=True),
            ocr_locator(
                "畅听打卡挑战标题OCR", r"打卡白拿\s*20\s*元|连续签到\s*30\s*天",
                mode="regex", region=Rect(0.10, 0.14, 0.90, 0.28), confidence=0.4,
            ),
        ),
        close_target=target(
            "百度畅听版关闭连续打卡挑战",
            replace(desc_locator("畅听打卡挑战关闭描述", "关闭"), region=Rect(0.82, 0.10, 0.96, 0.17)),
            ocr_locator("畅听打卡挑战关闭OCR", r"[×Xx✕✖]", mode="regex",
                        region=Rect(0.82, 0.10, 0.96, 0.17), confidence=0.3),
            # 仅在挑战标题命中后使用现场右上角关闭点，不把活动的“开启挑战”当每日签到。
            coordinate_locator("畅听打卡挑战关闭坐标", Point(0.89, 0.135)),
        ),
    )
    helper_prompt = PopupDismissSpec(
        marker=target(
            "百度畅听版添加赚钱助手弹窗",
            text_locator("赚钱助手标题文本", "添加赚钱助手", contains=True,
                         region=Rect(.10, .45, .95, .53)),
            ocr_locator("赚钱助手标题OCR", "添加赚钱助手",
                        region=Rect(.10, .45, .95, .53), confidence=.4),
        ),
        close_target=target(
            "百度畅听版关闭赚钱助手推广",
            coordinate_locator("赚钱助手面板右上关闭", Point(.924, .408)),
        ),
    )
    bottom_bar = target(
        "百度畅听版主页面底栏",
        text_locator("畅听百度底栏文本", "百度", region=Rect(0.0, 0.90, 0.20, 1.0)),
        text_locator("畅听我的底栏文本", "我的", region=Rect(0.78, 0.90, 1.0, 1.0), priority=21),
        ocr_locator("畅听主页面底栏OCR", r"百度|短剧|领现金|我的", mode="regex",
                    region=Rect(0.0, 0.90, 1.0, 1.0), confidence=0.4),
        required=True,
    )
    home_tab = target(
        "百度畅听版短剧入口",
        text_locator("畅听短剧底栏文本", "短剧", region=Rect(0.15, 0.90, 0.42, 1.0)),
        ocr_locator("畅听短剧底栏OCR", "短剧", mode="exact", region=Rect(0.15, 0.90, 0.42, 1.0), confidence=0.4),
        coordinate_locator("畅听短剧底栏坐标", Point(0.30, 0.96)),
        required=True,
    )
    feed_marker = target(
        "百度畅听版短剧流标记",
        ocr_locator("畅听推荐流找剧页头OCR", "找剧", mode="exact",
                    region=Rect(.13, .065, .32, .11), confidence=.45),
        regex_locator("畅听短剧集数文字", r"第\s*\d+\s*集.*[共全]\s*\d+\s*集"),
        ocr_locator("畅听短剧集数OCR", r"第\s*\d+\s*集.*[共全]\s*\d+\s*集",
                    mode="regex", region=Rect(0.0, 0.82, 0.78, 0.94), confidence=0.4),
        text_locator("畅听全屏观看文本", "全屏观看", contains=True),
        text_locator("畅听下一集文本", "下一集", contains=True, priority=21),
        text_locator("畅听选集文本", "选集", contains=True, priority=22),
        ocr_locator("畅听全屏观看OCR", "全屏观看", confidence=0.45, priority=80),
        ocr_locator("畅听选集下一集OCR", r"选集|下一集", mode="regex", region=Rect(0.0, 0.80, 0.85, 0.94), confidence=0.4),
        required=True,
    )
    task_entry = target(
        "百度畅听版领现金入口",
        text_locator("畅听领现金底栏文本", "领现金", region=Rect(0.37, 0.90, 0.63, 1.0)),
        text_locator("畅听任务底栏文本", "任务", region=Rect(0.37, 0.90, 0.63, 1.0), priority=21),
        ocr_locator("畅听领现金底栏OCR", "领现金", mode="exact", region=Rect(0.37, 0.90, 0.63, 1.0), confidence=0.4),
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
        # 列表滚动后，收益卡变成顶部悬浮栏；仍在同一任务页，无需返回重进。
        *(replace(locator, priority=83) for locator in _scrolled_rewards_header().locators),
        required=True,
    )
    signin_panel = target(
        "百度畅听版直接领取签到面板",
        regex_locator("畅听今日签到金币标题文本", r"^今日签到\s*\+\s*\d+金币$"),
        ocr_locator(
            "畅听今日签到金币标题OCR", r"^今日签到\s*\+\s*\d+金币$",
            mode="regex", region=Rect(.16, .15, .84, .23), confidence=.65,
        ),
    )
    ad_close = target(
        "百度畅听版广告关闭",
        desc_locator("畅听广告关闭描述", "关闭"),
        text_locator("畅听广告关闭文本", "关闭", priority=21),
    )
    ad_close_fallback = target(
        "百度畅听版广告关闭坐标兜底",
        coordinate_locator("畅听广告右上角关闭坐标", Point(0.93, 0.085)),
    )
    ad = AdSpec(
        start_markers=(
            target(
                "百度畅听版新版激励广告页",
                activity_locator(
                    "畅听新版激励广告Activity",
                    r"NadRewardVideoActivityV2$",
                    package_name=package_name,
                ),
            ),
            text_target("百度畅听版广告倒计时", "秒后可领奖励", contains=True),
            target(
                "百度畅听版金币广告倒计时",
                ocr_locator(
                    "畅听金币广告倒计时OCR",
                    r"\d+s后可领\d+金币",
                    mode="regex",
                    region=Rect(0.0, 0.03, 0.48, 0.16),
                    confidence=0.45,
                ),
            ),
        ),
        completion_markers=(
            text_target("百度畅听版广告到账", "领取成功", contains=True),
            text_target("百度畅听版广告奖励获得", "已获得", contains=True),
            text_target("百度畅听版广告金币已领取", "已领取", contains=True),
            target(
                "百度畅听版广告金币到账OCR",
                ocr_locator(
                    "畅听广告已领取金币OCR",
                    r"已领取\d+金币",
                    mode="regex",
                    region=Rect(0.0, 0.03, 0.48, 0.16),
                    confidence=0.4,
                ),
            ),
        ),
        continue_targets=(),
        next_sequences=(),
        close_targets=(ad_close,),
        final_close_targets=(ad_close, ad_close_fallback),
        exit_targets=(task_marker, feed_marker, bottom_bar),
        exit_after_wait_with_back=True,
        exit_prompt_markers=(
            text_target("百度畅听版广告退出提示", "继续完成任务"),
            target(
                "百度畅听版广告追加奖励提示",
                text_locator("畅听再看一个广告文本", "再看一个", contains=True),
                ocr_locator(
                    "畅听再看一个广告OCR",
                    r"再看一个.*\d+金币",
                    mode="regex",
                    region=Rect(0.10, 0.45, 0.90, 0.68),
                    confidence=0.4,
                ),
                ocr_locator(
                    "畅听残忍离开提示OCR",
                    "残忍离开",
                    region=Rect(0.25, 0.58, 0.75, 0.76),
                    confidence=0.4,
                    priority=81,
                ),
            ),
        ),
        exit_prompt_close_targets=(
            target(
                "百度畅听版广告残忍离开",
                text_locator("畅听残忍离开文本", "残忍离开"),
                ocr_locator(
                    "畅听残忍离开OCR",
                    "残忍离开",
                    region=Rect(0.25, 0.58, 0.75, 0.76),
                    confidence=0.4,
                ),
            ),
        ),
        completion_wait_seconds=35.0,
    )
    navigation_ad = PopupDismissSpec(
        marker=ad.start_markers[0],  # 当前应用的明确激励广告 Activity。
        close_target=target(
            "百度畅听任务导航关闭可见广告",
            *ad_close.locators,
            regex_locator("畅听导航广告关闭叉号文本", r"^[×Xx✕✖]$", region=Rect(.88, .06, .97, .11)),
            ocr_locator("畅听导航广告关闭叉号OCR", r"^[×Xx✕✖]$", mode="regex",
                        region=Rect(.88, .06, .97, .11), confidence=.3),
            # 黑底广告的孤立叉号在较宽裁剪下 Vision 可能返回空；保留可见符号证据。
            ocr_locator("畅听导航广告关闭叉号局部OCR", r"^[×Xx✕✖]$", mode="regex",
                        region=Rect(.90, .07, .96, .10), confidence=.3),
        ),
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
            # 首次协议留给人工；营销挽留只能点取消，不点领取或同意。
            launch_intercepts=(update_popup, chest_choice, helper_prompt, treasure_campaign),
            home_intercepts=(update_popup, chest_choice, leave_prompt, boost_prompt, challenge_prompt, helper_prompt, treasure_campaign),
            task_intercepts=(navigation_ad, update_popup, chest_choice, leave_prompt, boost_prompt, challenge_prompt, helper_prompt, treasure_campaign),
            task_preserve=(signin_panel,),
            home_page=PageSpec(
                "baidu_audio.main",
                package_name,
                (bottom_bar,),
                activity_patterns=(r"MainActivity$", r"CollectionFlowActivity$"),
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
                                region=Rect(0.68, 0.10, 0.98, 0.90),
                            ),
                            ocr_locator(
                                "畅听去签到完整OCR", "去签到", mode="exact",
                                region=Rect(0.65, 0.10, 0.98, 0.90), confidence=0.45,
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
                                region=Rect(0.03, 0.10, 0.55, 0.90),
                                confidence=0.45,
                            ),
                        ),
                    ),
                    # “去签到”打开领取面板，不能占用真正提交的检查点。
                    commit_action=False,
                    reopen_for_confirmation=True,
                    wait_seconds=5.0,
                ),
                CheckInStageSpec(
                    "直接领取今日签到",
                    (
                        target(
                            "百度畅听版直接领取签到",
                            text_locator("畅听签到直接领取文本", "直接领取", region=Rect(.10, .70, .43, .79)),
                            ocr_locator(
                                "畅听签到直接领取OCR", "直接领取", mode="exact",
                                region=Rect(.10, .70, .43, .79), confidence=.65,
                            ),
                        ),
                    ),
                    state_markers=(signin_panel,),
                    wait_seconds=2.0,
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
                            ocr_locator("畅听恭喜获得OCR", "恭喜获得", confidence=0.45, priority=80),
                        ),
                    ),
                    # 这里只关闭结果/金币弹窗，没有执行每日签到提交。
                    commit_action=False,
                ),
            ),
            success_targets=(
                target(
                    "百度畅听版签到结果弹窗",
                    text_locator("畅听签到成功文本", "签到成功", contains=True),
                    ocr_locator("畅听签到成功OCR", "签到成功", confidence=0.45, priority=80),
                    required=True,
                ),
                target(
                    "百度畅听版今日签到完成",
                    text_locator(
                        "畅听明日签到任务标题文本",
                        "明日签到",
                        contains=True,
                        region=Rect(0.03, 0.10, 0.55, 0.90),
                        priority=20,
                    ),
                    text_locator(
                        "畅听明日签到完成文本",
                        "明日签到",
                        contains=True,
                        region=Rect(0.65, 0.10, 0.98, 0.90),
                    ),
                    ocr_locator(
                        "畅听明日签到任务标题OCR",
                        "明日签到",
                        region=Rect(0.03, 0.10, 0.55, 0.90),
                        confidence=0.45,
                        priority=79,
                    ),
                    ocr_locator(
                        "畅听明日签到完成OCR",
                        "明日签到",
                        region=Rect(0.65, 0.10, 0.98, 0.90),
                        confidence=0.45,
                        priority=80,
                    ),
                    required=True,
                ),
            ),
            close_target=target(
                "百度畅听版签到结果关闭",
                text_locator("畅听签到开心收下文本", "开心收下"),
                ocr_locator(
                    "畅听签到开心收下OCR", "开心收下", mode="exact",
                    region=Rect(0.15, 0.55, 0.85, 0.85), confidence=0.45,
                ),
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
                            r"^\d+$",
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
                            r"^\d+(?:\.\d+)?$",
                            mode="regex",
                            region=Rect(0.37, 0.09, 0.68, 0.19),
                            confidence=0.4,
                        ),
                    ),
                    scale=2,
                    unit="元",
                ),
            ),
            page_marker=balance_header("百度畅听版"),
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
        ad=ad,
        ad_entry=target(
            "百度畅听版广告赚钱入口",
            text_locator(
                "畅听广告去完成文本",
                "去完成",
                region=Rect(0.65, 0.52, 0.98, 0.68),
            ),
            ocr_locator(
                "畅听广告去完成OCR",
                "去完成",
                mode="exact",
                region=Rect(0.65, 0.52, 0.98, 0.68),
                confidence=0.45,
            ),
            text_locator("畅听看广告赚钱文本", "看广告赚钱", contains=True, priority=30),
            ocr_locator("畅听看广告赚钱OCR", "看广告赚钱", confidence=0.45, priority=80),
        ),
        duration_reward=DurationRewardSpec(
            reward_target=target(
                "百度畅听版已成熟内容红包",
                text_locator(
                    "畅听待领取红包文本",
                    "待领取",
                    region=Rect(0.03, 0.25, 0.30, 0.48),
                ),
                ocr_locator(
                    "畅听待领取红包OCR",
                    "待领取",
                    mode="exact",
                    region=Rect(0.03, 0.25, 0.30, 0.48),
                    confidence=0.45,
                ),
            ),
            success_target=target(
                "百度畅听版内容红包到账",
                text_locator("畅听红包恭喜获得文本", "恭喜获得", contains=True),
                regex_locator("畅听红包金币到账数额", r"\+\d+金币", priority=30),
                ocr_locator("畅听红包恭喜获得OCR", "恭喜获得", confidence=0.45, priority=80),
            ),
            ad_target=target(
                "百度畅听版内容红包附加广告",
                text_locator("畅听红包看视频再得文本", "看视频再得", contains=True),
                regex_locator("畅听红包看视频再得正则", r"看视频再得\d+", priority=30),
                ocr_locator(
                    "畅听红包看视频再得OCR",
                    r"看视频再得\d+",
                    mode="regex",
                    region=Rect(0.15, 0.52, 0.85, 0.69),
                    confidence=0.45,
                ),
            ),
            close_target=target(
                "百度畅听版内容红包弹窗关闭",
                coordinate_locator("畅听内容红包弹窗关闭坐标", Point(0.825, 0.338)),
            ),
            result_wait_seconds=2.0,
        ),
        content=VideoContentSpec(
            feed_marker=feed_marker,
            item_identity_targets=(target(
                "百度畅听版当前短剧集数",
                regex_locator("畅听当前集数文字", r"第\s*\d+\s*集.*[共全]\s*\d+\s*集"),
                ocr_locator("畅听当前集数OCR", r"第\s*\d+\s*集.*[共全]\s*\d+\s*集",
                            mode="regex", region=Rect(0.0, 0.82, 0.78, 0.94), confidence=0.4),
            ),),
            ad_markers=(
                target(
                    "百度畅听版短剧广告标记",
                    text_locator("畅听广告文本", "广告", contains=True),
                    text_locator("畅听立即下载文本", "立即下载", contains=True, priority=21),
                    text_locator("畅听查看详情文本", "查看详情", contains=True, priority=22),
                    ocr_locator("畅听短剧流广告标签OCR", "广告", mode="exact",
                                region=Rect(.63, .81, .73, .845), confidence=.45),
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
    coin_pool_offer = PopupDismissSpec(
        marker=target(
            "百度畅听版首次投币赠送弹层",
            text_locator("首次投币赠送标题文本", "首次投币 免费送您", region=Rect(.15, .19, .82, .25)),
            ocr_locator("首次投币赠送标题OCR", r"首次投币\s*免费送您", mode="regex",
                        region=Rect(.15, .19, .82, .25), confidence=.4),
        ),
        close_target=target(
            "百度畅听版关闭首次投币赠送",
            ocr_locator("首次投币赠送关闭OCR", r"[×Xx✕✖]", mode="regex",
                        region=Rect(.81, .19, .92, .25), confidence=.3),
            coordinate_locator("首次投币赠送关闭坐标", Point(.87, .22)),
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
    treasure_choice = PopupDismissSpec(
        marker=target(
            "百度畅听版开宝箱奖励选择弹窗",
            text_locator("畅听开宝箱奖励文本", "开宝箱奖励", contains=True),
            text_locator("畅听看视频奖励文本", "看视频奖励", contains=True, priority=21),
        ),
        close_target=target(
            "百度畅听版开宝箱奖励选择关闭",
            desc_locator("畅听宝箱关闭按钮描述", "关闭按钮"),
        ),
    )
    coin_reward = PopupDismissSpec(
        marker=target(
            "百度畅听版金币到账弹窗",
            text_locator("畅听恭喜获得金币文本", "恭喜获得", contains=True),
            ocr_locator("畅听金币到账OCR", "恭喜获得", confidence=0.45, priority=80),
        ),
        close_target=target(
            "百度畅听版金币到账弹窗关闭",
            coordinate_locator("畅听金币到账右上角关闭坐标", Point(0.825, 0.338)),
        ),
    )
    coin_reward_ad = target(
        "百度畅听版金币弹窗附加广告",
        text_locator("畅听看视频再得金币文本", "看视频再得", contains=True),
        regex_locator("畅听看视频再得金币正则", r"看视频再得\d+", priority=30),
        ocr_locator(
            "畅听看视频再得金币OCR",
            r"看视频再得\d+",
            mode="regex",
            region=Rect(0.15, 0.52, 0.85, 0.69),
            confidence=0.45,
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
    task_page = BaiduAudioTaskPageNavigator(
        TaskPagePopupNavigator(
            navigation,
            (
                notification,
                coin_pool_offer,
                coin_pool,
                treasure_choice,
                coin_reward,
                cash_check_in_reward,
                challenge,
            ),
            max_dismissals=5,
            check_after_entry=True,
        ),
        coin_reward_ad,
        spec.ad,
    )
    tasks = create_daily_task_set(
        spec,
        navigation=navigation,
        task_page_navigator=task_page,
    )
    tasks = replace(
        tasks,
        check_in=BaiduAudioCheckInTask(spec, task_page).run,
    )
    pending = BaiduAudioPendingRewardTask(spec, task_page)
    plugin = create_daily_plugin(
        spec,
        navigation=navigation,
        tasks=tasks,
        ready_steps=lambda _: (StepDefinition(
            "领取已有内容红包", "领取已有达标内容红包", pending.run,
            task_scope=TaskScope.FULL_ONLY,
        ),),
        extra_steps=lambda _: (StepDefinition(
            "领取内容红包", "领取已达标内容红包", pending.run,
            task_scope=TaskScope.FULL_ONLY,
        ), StepDefinition(
            "领取弹窗附加广告", "领取弹窗附加广告", task_page.claim_coin_reward_ad,
            recovery=navigation.recover_home, task_scope=TaskScope.FULL_ONLY,
        ),),
    )
    return ComposedAppPlugin(spec, BaiduAudioWorkflowBuilder(plugin.workflow))
