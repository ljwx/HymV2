"""
百度畅听版每日流程：确认自动签到、浏览短剧并记录共享百度余额。
任务独立记录运行结果；主页面底栏和现金页收益文案作为页面标记。
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from hym.apps.app_specs.common import TaskPagePopupNavigator, text_target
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
from hym.core.models import AppIdentity, Point, Rect, UiTreeSource, WorkflowStatus
from hym.core.pages import ObservationProfile, PageSpec
from hym.core.targets import TargetSpec
from hym.runtime.ads import AdStateMachine
from hym.runtime.context import AppContext
from hym.runtime.navigation import NavigationController
from hym.runtime.rewards import CheckInTask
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
            return StepOutcome.success("账号登录状态可用")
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


@dataclass(frozen=True, slots=True)
class BaiduAudioTaskPageNavigator:
    """Enter once, clear task-page campaigns, then use normal recovery if needed."""

    base: TaskPagePopupNavigator
    coin_reward_ad_target: TargetSpec | None = None
    ad_spec: AdSpec | None = None

    def __call__(self, context: AppContext) -> bool:
        navigation = self.base.navigation
        spec = navigation.spec
        task_page = spec.navigation.task_page or PageSpec(
            f"{spec.identity.app_id}.task",
            spec.identity.package_name,
            (spec.navigation.task_marker,),
        )

        if not context.actions.match_page(task_page, visual_fallback=False).matched:
            if not navigation.go_home(
                context,
                select_tab=spec.navigation.select_home_tab_before_task,
            ):
                return self.base(context)
            if not context.actions.tap_target(spec.navigation.task_entry, timeout=2.0):
                return self.base(context)
            context.wait_for_page(spec.navigation.page_wait_seconds)

        targets = tuple(
            item
            for popup in self.base.popups
            for item in (popup.marker, popup.close_target)
            if item is not None
        )
        if self.coin_reward_ad_target is not None:
            targets = (*targets, self.coin_reward_ad_target)
        for _ in range(self.base.max_dismissals):
            observation = context.actions.observe_for(
                targets,
                include_screenshot=context.actions.needs_screenshot(targets),
            )
            if observation is None:
                break
            if self._claim_coin_reward_ad(context, observation):
                return self.base(context)
            target_id = navigation.dismiss_popup_in(context, self.base.popups, observation)
            if target_id is None:
                break
            navigation.emit_popup_dismissed(context, target_id)
            context.timing.operation_delay()

        if context.actions.match_page(task_page).matched:
            return True
        return self.base(context)

    def _claim_coin_reward_ad(self, context: AppContext, observation) -> bool:
        target = self.coin_reward_ad_target
        if target is None or self.ad_spec is None:
            return False
        resolved = context.actions.resolve_in(target, observation)
        if not resolved.found or resolved.target is None:
            return False
        if context.daily_value("coin_reward_ad_attempted") is not None:
            return False

        if not context.actions.tap_resolved(resolved.target):
            return False
        context.mark_daily("coin_reward_ad_attempted", True)
        context.timing.operation_delay()
        outcome = AdStateMachine().run(context, self.ad_spec)
        if outcome.status is WorkflowStatus.SUCCESS:
            context.record_reward(
                "baidu_audio_coin_reward_ad",
                "百度畅听金币弹窗附加广告奖励已确认",
                workflow_id="daily",
                step_id="领取弹窗附加广告",
            )
        return True


@dataclass(frozen=True, slots=True)
class BaiduAudioCheckInTask(CheckInTask):
    """任务页连出奖励弹窗时，稳定后重新核对一次签到状态。"""

    def run(self, context: AppContext) -> StepOutcome:
        outcome = CheckInTask.run(self, context)
        if outcome.status is not WorkflowStatus.SKIPPED:
            return outcome
        spec = self.app_spec.check_in
        if spec is None:
            return outcome

        context.timing.wait(3.0)
        if not self.go_task_page(context):
            return outcome
        context.timing.wait(2.0)
        return self._run_states(
            context,
            spec,
            context.daily_action_status("check_in"),
        )


def baidu_audio_spec() -> AppSpec:
    package_name = "com.baidu.searchbox.tomas"
    profile = ObservationProfile(UiTreeSource.APPLICATION)
    privacy_consent = PopupDismissSpec(
        marker=target(
            "百度畅听版首次隐私协议",
            text_locator("畅听欢迎使用文本", "欢迎使用百度畅听版", contains=True),
            text_locator("畅听隐私政策文本", "隐私政策", contains=True, priority=21),
        ),
        close_target=target(
            "百度畅听版同意隐私协议",
            text_locator("畅听隐私协议同意文本", "同意"),
            ocr_locator(
                "畅听隐私协议同意OCR",
                "同意",
                mode="exact",
                region=Rect(0.16, 0.70, 0.84, 0.90),
                confidence=0.45,
            ),
        ),
    )
    bottom_bar = target(
        "百度畅听版主页面底栏",
        activity_locator(
            "畅听主页面Activity",
            r"MainActivity$",
            package_name=package_name,
        ),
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
        coordinate_locator("畅听短剧金币挂件坐标", Point(0.105, 0.185), priority=190),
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
            text_target("百度畅听版激励广告", "广告", contains=True),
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
            launch_intercepts=(privacy_consent,),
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
                        "畅听明日签到任务标题文本",
                        "明日签到",
                        contains=True,
                        region=Rect(0.03, 0.60, 0.55, 0.86),
                        priority=20,
                    ),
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
                        "畅听明日签到任务标题OCR",
                        "明日签到",
                        region=Rect(0.03, 0.60, 0.55, 0.86),
                        confidence=0.45,
                        priority=79,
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
            regex_locator("畅听金币到账数额", r"\+\d+金币", priority=30),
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
    plugin = create_daily_plugin(
        spec,
        navigation=navigation,
        tasks=tasks,
    )
    return ComposedAppPlugin(spec, BaiduAudioWorkflowBuilder(plugin.workflow))
