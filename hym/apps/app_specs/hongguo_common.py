from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
import re

from hym.apps.app_specs.common import TaskPagePopupNavigator
from hym.apps.plugin import ComposedAppPlugin, create_daily_plugin, create_daily_task_set
from hym.apps.specs import (
    AppSpec,
    BalanceAssetSpec,
    BalanceSpec,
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
from hym.core.control import TaskScope
from hym.core.models import AppIdentity, Point, Rect, SystemKey, UiTreeSource, WorkflowStatus
from hym.core.pages import ObservationProfile, PageSpec
from hym.runtime.context import AppContext, DailyActionStatus
from hym.runtime.navigation import NavigationController
from hym.runtime.workflow import StepDefinition, StepOutcome


@dataclass(frozen=True, slots=True)
class HongguoVariant:
    app_id: str
    package_name: str
    display_name: str
    version: str
    home_point: Point
    task_point: Point
    home_channels: tuple[str, ...]


def build_hongguo_spec(variant: HongguoVariant) -> AppSpec:
    name = variant.display_name
    profile = ObservationProfile(UiTreeSource.APPLICATION)
    referral_popup = PopupDismissSpec(
        marker=target(
            f"{name}推荐官弹窗",
            text_locator(f"{name}推荐官文本", "红果推荐官", contains=True),
            text_locator(f"{name}查看权益文本", "查看权益", priority=21),
            text_locator(
                f"{name}赠送好友会员文本",
                "赠送好友VIP会员",
                contains=True,
                priority=22,
            ),
            ocr_locator(
                f"{name}推荐官OCR",
                r"红果推荐官|查看权益|赠送好友\s*VIP会员",
                mode="regex",
                region=Rect(0.12, 0.18, 0.88, 0.70),
                confidence=0.4,
            ),
        ),
        close_target=target(
            f"{name}推荐官弹窗关闭",
            coordinate_locator(f"{name}推荐官关闭坐标", Point(0.50, 0.75)),
        ),
    )
    home_tab = target(
        f"{name}首页入口",
        text_locator(f"{name}首页底栏文本", "首页", region=Rect(0.0, 0.90, 0.28, 1.0)),
        text_locator(f"{name}刷刷底栏文本", "刷刷", region=Rect(0.0, 0.90, 0.28, 1.0), priority=21),
        ocr_locator(
            f"{name}首页底栏OCR",
            r"(?:首页|刷刷)",
            mode="regex",
            region=Rect(0.0, 0.90, 0.28, 1.0),
            confidence=0.45,
            priority=80,
        ),
        coordinate_locator(f"{name}首页底栏坐标", variant.home_point),
        required=True,
    )
    feed_marker = target(
        f"{name}内容流标记",
        activity_locator(
            f"{name}沉浸短剧Activity",
            r"ShortSeriesActivity$",
            package_name=variant.package_name,
        ),
        text_locator(f"{name}全屏观看文本", "全屏观看", contains=True),
        text_locator(f"{name}观看完整剧情文本", "观看完整", contains=True, priority=21),
        text_locator(f"{name}剧集文本", "第", contains=True, priority=22),
        *(ocr_locator(
            f"{name}{channel}频道OCR",
            channel,
            mode="exact",
            region=Rect(0.18, 0.04, 0.82, 0.14),
            confidence=0.45,
            priority=80 + index,
        ) for index, channel in enumerate(variant.home_channels)),
        required=True,
    )
    task_entry = target(
        f"{name}赚钱入口",
        text_locator(f"{name}赚钱底栏文本", "赚钱", region=Rect(0.45, 0.90, 0.85, 1.0)),
        text_locator(f"{name}福利底栏文本", "福利", region=Rect(0.45, 0.90, 0.85, 1.0), priority=21),
        ocr_locator(
            f"{name}赚钱底栏OCR",
            r"(?:赚钱|福利)",
            mode="regex",
            region=Rect(0.45, 0.90, 0.85, 1.0),
            confidence=0.45,
            priority=80,
        ),
        coordinate_locator(f"{name}赚钱底栏坐标", variant.task_point),
        required=True,
    )
    task_marker = target(
        f"{name}赚钱页标记",
        text_locator(f"{name}金币收益文本", "金币收益", contains=True),
        text_locator(f"{name}现金收益文本", "现金收益", contains=True, priority=21),
        text_locator(f"{name}新人福利文本", "新人", contains=True, priority=22),
        ocr_locator(f"{name}金币收益OCR", "金币收益", confidence=0.45, priority=80),
        ocr_locator(
            f"{name}新人福利OCR",
            "新人福利",
            mode="exact",
            region=Rect(0.02, 0.18, 0.55, 0.32),
            confidence=0.4,
            priority=81,
        ),
        ocr_locator(
            f"{name}连续看短剧福利OCR",
            r"连续看短剧福利|看短剧得福利|[1-9]\d*金币待领取",
            mode="regex",
            region=Rect(0.02, 0.22, 0.95, 0.92),
            confidence=0.4,
            priority=82,
        ),
        required=True,
    )
    return AppSpec(
        identity=AppIdentity(
            variant.app_id,
            variant.package_name,
            variant.display_name,
            variant.version,
        ),
        display_name=name,
        navigation=NavigationSpec(
            home_marker=feed_marker,
            home_tab=home_tab,
            task_entry=task_entry,
            task_marker=task_marker,
            reselect_home_tab=True,
            select_home_tab_before_task=False,
            launch_intercepts=(referral_popup,),
            home_intercepts=(referral_popup,),
            home_page=PageSpec(
                f"{variant.app_id}.home",
                variant.package_name,
                (feed_marker, home_tab),
                activity_patterns=(r"MainFragmentActivity$",),
                minimum_markers=2,
                observation_profile=profile,
            ),
            task_page=PageSpec(
                f"{variant.app_id}.task",
                variant.package_name,
                (task_marker,),
                observation_profile=profile,
            ),
        ),
        check_in=None,
        balance=BalanceSpec(
            assets=(
                BalanceAssetSpec(
                    "coin",
                    "金币",
                    target(
                        f"{name}金币余额",
                        ocr_locator(
                            f"{name}金币余额OCR",
                            r"\d+(?:\.\d+)?",
                            mode="regex",
                            region=Rect(0.03, 0.09, 0.36, 0.20),
                            confidence=0.4,
                        ),
                    ),
                    unit="金币",
                ),
                BalanceAssetSpec(
                    "cash",
                    "现金",
                    target(
                        f"{name}现金余额",
                        ocr_locator(
                            f"{name}现金余额OCR",
                            r"\d+(?:\.\d+)?",
                            mode="regex",
                            region=Rect(0.37, 0.09, 0.70, 0.20),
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
                    f"{name}现金收益入口",
                    text_locator(f"{name}现金收益入口文本", "现金收益", contains=True),
                    coordinate_locator(f"{name}现金收益入口坐标", Point(0.49, 0.14)),
                ),
            ),
            available_region=Rect(0.22, 0.12, 0.75, 0.27),
            minimum_region=Rect(0.03, 0.28, 0.97, 0.62),
            details_region=Rect(0.03, 0.25, 0.97, 0.90),
        ),
        ad=None,
        ad_entry=None,
        duration_reward=None,
        content=VideoContentSpec(
            feed_marker=feed_marker,
            ad_markers=(
                target(
                    f"{name}内容广告标记",
                    text_locator(f"{name}广告文本", "广告", contains=True),
                    text_locator(f"{name}立即下载文本", "立即下载", contains=True, priority=21),
                    text_locator(f"{name}查看详情文本", "查看详情", contains=True, priority=22),
                ),
            ),
            normal_markers=(feed_marker,),
            long_markers=(
                target(
                    f"{name}长内容标记",
                    text_locator(f"{name}完整剧情文本", "观看完整", contains=True),
                    text_locator(f"{name}选集文本", "选集", contains=True, priority=21),
                ),
            ),
            interaction=InteractionSpec(),
        ),
        observation_profile=profile,
        metadata={"reward_family": "hongguo"},
    )


@dataclass(frozen=True, slots=True)
class HongguoPendingRewardTask:
    spec: AppSpec
    task_page: TaskPagePopupNavigator

    def run(self, context: AppContext) -> StepOutcome:
        if not self.task_page(context):
            return StepOutcome.failure(f"无法进入{self.spec.display_name}赚钱页")
        pending = target(
            f"{self.spec.display_name}已达标待领取金币",
            ocr_locator(
                f"{self.spec.display_name}待领取金币OCR",
                r"[1-9]\d*金币待领取",
                mode="regex",
                region=Rect(0.02, 0.65, 0.70, 0.92),
                confidence=0.4,
            ),
        )
        claim = target(
            f"{self.spec.display_name}已达标奖励领取按钮",
            text_locator(
                f"{self.spec.display_name}立即领取文本",
                "立即领取",
                region=Rect(0.68, 0.65, 0.98, 0.92),
            ),
            ocr_locator(
                f"{self.spec.display_name}立即领取OCR",
                "立即领取",
                mode="exact",
                region=Rect(0.68, 0.65, 0.98, 0.92),
                confidence=0.45,
            ),
        )
        if context.actions.resolve_many((pending,), include_screenshot=True) is None:
            return StepOutcome.skipped("当前没有已达标待领取金币")
        if not context.actions.tap_target(claim, timeout=1.5):
            return StepOutcome.failure("发现待领取金币但没有点击到领取按钮")
        context.timing.operation_delay()
        direct = target(
            f"{self.spec.display_name}待领取奖励直接领取",
            text_locator(f"{self.spec.display_name}直接领取文本", "直接领取"),
            ocr_locator(
                f"{self.spec.display_name}直接领取OCR",
                "直接领取",
                mode="exact",
                region=Rect(0.05, 0.48, 0.50, 0.68),
                confidence=0.45,
            ),
        )
        context.actions.tap_target(direct, timeout=1.5)
        context.timing.operation_delay()
        success = target(
            f"{self.spec.display_name}待领取奖励到账",
            text_locator(f"{self.spec.display_name}领取成功结果", "领取成功", contains=True),
            text_locator(f"{self.spec.display_name}恭喜获得结果", "恭喜获得", contains=True, priority=21),
        )
        confirmed = context.actions.resolve_many((success,), include_screenshot=True) is not None
        if not confirmed:
            confirmed = context.actions.resolve_many((pending,), include_screenshot=True) is None
        if not confirmed:
            return StepOutcome.failure("奖励点击后没有到账或入口消失证据")
        context.record_reward(
            f"{self.spec.identity.app_id}_pending_coin",
            f"{self.spec.display_name}已达标金币已领取",
            workflow_id="daily",
            step_id="领取已达标奖励",
        )
        context.actions.press(SystemKey.BACK)
        return StepOutcome.success("已达标金币领取完成", claimed_count=1)


@dataclass(frozen=True, slots=True)
class HongguoDailyCoinRewardTask:
    spec: AppSpec
    task_page: TaskPagePopupNavigator

    def run(self, context: AppContext) -> StepOutcome:
        if not self.task_page(context):
            return StepOutcome.failure(f"无法进入{self.spec.display_name}赚钱页")
        popup = target(
            f"{self.spec.display_name}天天领金币弹窗",
            text_locator(f"{self.spec.display_name}天天领金币文本", "天天领金币"),
            ocr_locator(
                f"{self.spec.display_name}天天领金币OCR",
                "天天领金币",
                mode="exact",
                confidence=0.45,
            ),
        )
        if context.actions.resolve_many((popup,), include_screenshot=True) is None:
            entry = target(
                f"{self.spec.display_name}天天领金币入口",
                ocr_locator(
                    f"{self.spec.display_name}顶部领金币OCR",
                    r"领[1-9]\d*金币",
                    mode="regex",
                    region=Rect(0.68, 0.08, 0.98, 0.23),
                    confidence=0.4,
                ),
            )
            if not context.actions.tap_target(entry, timeout=1.5):
                return StepOutcome.skipped("当前没有天天领金币入口")
            context.timing.operation_delay()
        go_claim = target(
            f"{self.spec.display_name}天天领金币去领取",
            text_locator(f"{self.spec.display_name}去领取文本", "去领取"),
            ocr_locator(
                f"{self.spec.display_name}去领取OCR",
                "去领取",
                mode="exact",
                region=Rect(0.18, 0.48, 0.82, 0.68),
                confidence=0.45,
            ),
        )
        if not context.actions.tap_target(go_claim, timeout=2.0):
            return StepOutcome.skipped("天天领金币弹窗没有可执行入口")
        context.timing.operation_delay()

        available = target(
            f"{self.spec.display_name}今日可领金币",
            ocr_locator(
                f"{self.spec.display_name}今日可领金币OCR",
                r"今日可领\s*[1-9]\d*",
                mode="regex",
                region=Rect(0.05, 0.28, 0.65, 0.45),
                confidence=0.4,
            ),
        )
        available_match = context.actions.resolve_many((available,), include_screenshot=True)
        available_result = available_match[1] if available_match is not None else None
        amount = _number(
            available_result.target.evidence
            if available_result is not None and available_result.target is not None
            else None
        )
        claim = target(
            f"{self.spec.display_name}今日金币领取按钮",
            text_locator(
                f"{self.spec.display_name}今日领取文本",
                "领取",
                region=Rect(0.65, 0.28, 0.95, 0.45),
            ),
            ocr_locator(
                f"{self.spec.display_name}今日领取OCR",
                "领取",
                mode="exact",
                region=Rect(0.65, 0.28, 0.95, 0.45),
                confidence=0.45,
            ),
        )
        if (
            available_result is None
            or available_result.target is None
            or not context.actions.tap_target(claim, timeout=1.5)
        ):
            return StepOutcome.skipped("今天没有可领取的天天金币")
        context.timing.operation_delay()
        success = target(
            f"{self.spec.display_name}天天金币领取成功",
            text_locator(f"{self.spec.display_name}今日已领文本", "今日已领"),
            text_locator(f"{self.spec.display_name}领取成功文本", "领取成功", contains=True, priority=21),
            ocr_locator(
                f"{self.spec.display_name}今日已领OCR",
                "今日已领",
                mode="exact",
                region=Rect(0.65, 0.28, 0.95, 0.45),
                confidence=0.45,
            ),
        )
        if context.actions.resolve_many((success,), include_screenshot=True) is None:
            return StepOutcome.failure("天天金币点击后没有领取成功证据")
        reward_data = {}
        if amount is not None:
            reward_data = {"amount_minor": int(amount), "scale": 0, "unit": "金币"}
        context.record_reward(
            f"{self.spec.identity.app_id}_daily_coin",
            f"{self.spec.display_name}天天金币已领取",
            workflow_id="daily",
            step_id="领取天天金币",
            **reward_data,
        )
        context.actions.press(SystemKey.BACK)
        return StepOutcome.success(
            "天天金币领取完成",
            gained_coin=int(amount) if amount is not None else None,
        )


@dataclass(frozen=True, slots=True)
class HongguoCheckInTask:
    spec: AppSpec
    task_page: TaskPagePopupNavigator

    def run(self, context: AppContext) -> StepOutcome:
        if context.daily_value("check_in") is not None:
            return StepOutcome(WorkflowStatus.ALREADY_DONE, "今天已经完成签到")
        if context.daily_action_status("check_in") is DailyActionStatus.CONFIRMED:
            context.mark_daily("check_in", True)
            return StepOutcome(WorkflowStatus.ALREADY_DONE, "签到检查点显示今天已经完成")
        if not self.task_page(context):
            return StepOutcome.skipped(f"无法进入{self.spec.display_name}赚钱页签到")

        action = target(
            f"{self.spec.display_name}立即签到金币",
            text_locator(f"{self.spec.display_name}立即签到文本", "立即签到", contains=True),
            ocr_locator(
                f"{self.spec.display_name}立即签到OCR",
                r"立即签到(?:\s*\+?\s*[1-9]\d*\s*金币)?",
                mode="regex",
                region=Rect(0.12, 0.42, 0.88, 0.78),
                confidence=0.4,
            ),
        )
        already_done = target(
            f"{self.spec.display_name}明日签到可领",
            text_locator(f"{self.spec.display_name}明日签到可领文本", "明日签到可领", contains=True),
            text_locator(f"{self.spec.display_name}明天签到可领文本", "明天签到可领", contains=True, priority=21),
            text_locator(f"{self.spec.display_name}已签到文本", "已签到", contains=True, priority=22),
            ocr_locator(
                f"{self.spec.display_name}明日签到可领OCR",
                r"明[日天]签到可领|已签到",
                mode="regex",
                region=Rect(0.12, 0.18, 0.88, 0.72),
                confidence=0.4,
                priority=80,
            ),
        )
        resolved_match = context.actions.resolve_many((action,), include_screenshot=True)
        resolved = resolved_match[1] if resolved_match is not None else None
        if resolved is None or not resolved.found or resolved.target is None:
            context.timing.wait(1.8)
            resolved_match = context.actions.resolve_many((action,), include_screenshot=True)
            resolved = resolved_match[1] if resolved_match is not None else None
        if resolved is None or not resolved.found or resolved.target is None:
            if context.actions.resolve_many((already_done,), include_screenshot=True) is not None:
                context.mark_daily_action(
                    "check_in",
                    DailyActionStatus.CONFIRMED,
                    workflow_id="daily",
                    step_id="每日签到",
                    evidence_target_id=already_done.target_id,
                )
                context.mark_daily("check_in", True)
                return StepOutcome(WorkflowStatus.ALREADY_DONE, "页面显示今天已经签到")
            entry = target(
                f"{self.spec.display_name}签到任务入口",
                text_locator(
                    f"{self.spec.display_name}每日签到文本",
                    "每日签到",
                    contains=True,
                    region=Rect(0.02, 0.16, 0.70, 0.62),
                ),
                text_locator(
                    f"{self.spec.display_name}签到领金币入口",
                    "签到领金币",
                    contains=True,
                    region=Rect(0.02, 0.16, 0.70, 0.62),
                    priority=21,
                ),
                ocr_locator(
                    f"{self.spec.display_name}签到任务入口OCR",
                    r"每日签到|签到领金币|去签到",
                    mode="regex",
                    region=Rect(0.02, 0.16, 0.72, 0.65),
                    confidence=0.4,
                    priority=80,
                ),
            )
            if context.actions.tap_target(entry, timeout=1.5):
                context.timing.operation_delay()
                resolved_match = context.actions.resolve_many((action,), include_screenshot=True)
                resolved = resolved_match[1] if resolved_match is not None else None
            if resolved is None or not resolved.found or resolved.target is None:
                return StepOutcome.skipped("当前没有可领取的签到弹窗")
        amount = _number(resolved.target.evidence)
        context.mark_daily_action(
            "check_in",
            DailyActionStatus.PENDING_CONFIRMATION,
            workflow_id="daily",
            step_id="每日签到",
            target_id=action.target_id,
        )
        if not context.actions.tap_resolved(resolved.target):
            context.mark_daily_action(
                "check_in",
                DailyActionStatus.UNCERTAIN,
                workflow_id="daily",
                step_id="每日签到",
                reason="签到按钮点击失败",
            )
            return StepOutcome.failure("签到按钮点击失败")
        context.timing.operation_delay()
        action_gone = not context.actions.exists(action, timeout=1.0)
        task_visible = context.actions.exists(self.spec.navigation.task_marker, timeout=1.5)
        if not action_gone or not task_visible:
            context.mark_daily_action(
                "check_in",
                DailyActionStatus.UNCERTAIN,
                workflow_id="daily",
                step_id="每日签到",
                reason="签到后没有返回赚钱页",
            )
            return StepOutcome.failure("签到已点击，但没有确认到账")
        context.mark_daily_action(
            "check_in",
            DailyActionStatus.CONFIRMED,
            workflow_id="daily",
            step_id="每日签到",
            evidence_target_id=self.spec.navigation.task_marker.target_id,
        )
        context.mark_daily("check_in", True)
        reward_data = {}
        if amount is not None:
            reward_data = {"amount_minor": int(amount), "scale": 0, "unit": "金币"}
        context.record_reward(
            f"{self.spec.identity.app_id}_check_in",
            f"{self.spec.display_name}签到金币已领取",
            workflow_id="daily",
            step_id="每日签到",
            **reward_data,
        )
        return StepOutcome.success(
            "签到金币领取完成",
            gained_coin=int(amount) if amount is not None else None,
        )


def _number(value: str | None) -> Decimal | None:
    if not value:
        return None
    match = re.search(r"\d[\d,]*(?:\.\d+)?", value)
    if match is None:
        return None
    try:
        return Decimal(match.group(0).replace(",", ""))
    except InvalidOperation:
        return None


def create_hongguo_plugin(spec: AppSpec) -> ComposedAppPlugin:
    navigation = NavigationController(spec)
    task_page = TaskPagePopupNavigator(
        navigation,
        spec.navigation.home_intercepts,
        check_after_entry=True,
    )
    tasks = create_daily_task_set(
        spec,
        navigation=navigation,
        task_page_navigator=task_page,
    )
    tasks = replace(tasks, check_in=HongguoCheckInTask(spec, task_page).run)
    daily_coin = HongguoDailyCoinRewardTask(spec, task_page)
    pending = HongguoPendingRewardTask(spec, task_page)
    return create_daily_plugin(
        spec,
        navigation=navigation,
        tasks=tasks,
        extra_steps=lambda _: (
            StepDefinition(
                "领取天天金币",
                "领取每日钱包金币",
                daily_coin.run,
                recovery=navigation.recover_home,
                task_scope=TaskScope.FULL_ONLY,
            ),
            StepDefinition(
                "领取已达标奖励",
                "领取已达标直接金币",
                pending.run,
                recovery=navigation.recover_home,
                task_scope=TaskScope.FULL_ONLY,
            ),
        ),
    )
