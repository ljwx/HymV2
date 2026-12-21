"""抖音极速版签到阶段与回执复核。"""

from __future__ import annotations

from dataclasses import dataclass, replace

from hym.apps.specs import AppSpec, CheckInSpec, CheckInStageSpec
from hym.apps.targets import ocr_locator, regex_locator, region_text_target, target, text_locator
from hym.core.models import Point, Rect, SwipeGesture, SystemKey, WorkflowStatus
from hym.core.targets import LocatorKind, LocatorSpec
from hym.runtime.context import AppContext, DailyActionStatus
from hym.runtime.rewards import CheckInTask
from hym.runtime.rewards.check_in import confirmation_grace_elapsed
from hym.runtime.rewards.direct import submit_daily_once
from hym.runtime.workflow import StepOutcome

from .pages import DouyinTaskPageNavigator, _regular_signin_panel, _restore_task_list_top, _return_to_top


def _wallet_target(name, text, region, *, crops=()):
    # 宽裁剪有时把“去实名”和箭头合并进标题，优先尝试两个已验证布局的局部区域。
    return target(name, text_locator(name + "文本", text, region=region),
                  *(ocr_locator(name + f"局部OCR{index}", text, mode="exact", region=crop,
                                confidence=.65, priority=79)
                    for index, crop in enumerate(crops)),
                  ocr_locator(name + "OCR", text, mode="exact", region=region, confidence=.65))


_WALLET_PAGE = (
    _wallet_target("抖音钱包标题", "我的钱包", Rect(.05, .03, .55, .12),
                   crops=(Rect(.10, .045, .32, .085),)),
    _wallet_target("抖音钱包累计收益", "累计金币收益", Rect(.05, .15, .50, .32),
                   crops=(Rect(.08, .21, .37, .29), Rect(.08, .175, .37, .215))),
)
_WALLET_AMOUNT = region_text_target(
    "抖音钱包今日正数金币", r"^[1-9]\d*$", Rect(.28, .20, .46, .43),
    strategy="今日正数金币", confidence=.65, mode="regex",
)
_WALLET_PENDING = _wallet_target("抖音钱包今日仍可领", "今日可领", Rect(.05, .20, .46, .43))
_WALLET_CLAIM = _wallet_target("抖音钱包仍可领取按钮", "领取", Rect(.65, .20, .95, .43),
                               crops=(Rect(.68, .29, .91, .35),))
_WALLET_RECEIPT_ID = "抖音签到成功"
_WALLET_CLAIM_ID = "抖音钱包今日领取"
_WALLET_STAGE = "领取今日签到金币"
_NEWCOMER_RECEIPT_ID = "抖音新人签到成功"
_NEWCOMER_CLAIM_ID = "抖音新人签到弹窗提交"
_NEWCOMER_STAGE = "提交新人签到"
_NEWCOMER_PANEL = target(
    "抖音新人签到领取弹窗",
    regex_locator("新人签到弹窗标题文本", r"新人签到.*领大额金币"),
    ocr_locator("新人签到弹窗标题OCR", r"新人签到\s*领大额金币",
                mode="regex", region=Rect(0.18, 0.25, 0.82, 0.36), confidence=0.30),
)


def _regular_signin_claim():
    return region_text_target(
        "抖音常规签到领取按钮", r"^签到领(?:\s*\d+)?$", Rect(.18, .58, .82, .65),
        strategy="常规签到领取", confidence=.65, mode="regex",
    )


def check_in_spec() -> CheckInSpec:
    # 任务页重新打开后可能恢复到中间位置，沿用相同的行标题与按钮偏移。
    wallet_title_regions = (Rect(.12, .45, .41, .92), Rect(.12, .12, .41, .48))
    # 每天一次；新页面层级新增 stage，同一按钮换 ID 则在原 target 中追加 locator
    # 中间阶段只负责导航，确认领取阶段才写入待确认检查点
    return CheckInSpec(
        stages=(
            CheckInStageSpec(
                _NEWCOMER_STAGE,
                (
                    target(
                        _NEWCOMER_CLAIM_ID,
                        regex_locator(
                            "新人立即签到文本", r"^立即签到\s*\+\s*\d+金币$",
                            region=Rect(0.18, 0.55, 0.82, 0.75),
                        ),
                        ocr_locator(
                            "新人立即签到完整按钮OCR", r"^立即签到\s*\+\s*\d+金币$",
                            mode="regex", region=Rect(0.18, 0.55, 0.82, 0.75),
                            confidence=0.65,
                        ),
                        ocr_locator(
                            "新人立即签到按钮局部OCR", r"^立即签到\s*\+\s*\d+金币$",
                            # 奖励日历与提醒开关会降低整块 OCR 置信度；只裁剪完整按钮文字。
                            mode="regex", region=Rect(.22, .64, .76, .685),
                            confidence=.65, priority=79,
                        ),
                    ),
                ),
                state_markers=(_NEWCOMER_PANEL,),
                wait_seconds=2.0,
            ),
            CheckInStageSpec(
                "领取新人签到金币",
                (
                    target(
                        "抖音新人签到直接领取",
                        text_locator("新人签到去签到文本", "去签到"),
                        ocr_locator(
                            "新人签到去签到OCR",
                            "去签到",
                            mode="exact",
                            region=Rect(0.70, 0.50, 0.98, 0.75),
                            confidence=0.25,
                        ),
                    ),
                ),
                state_markers=(
                    target(
                        "抖音新人签到直接领取任务",
                        ocr_locator(
                            "新人签到直接领取任务OCR",
                            r"新人签到领",
                            mode="regex",
                            region=Rect(0.05, 0.48, 0.65, 0.72),
                            confidence=0.25,
                        ),
                    ),
                ),
                # 保留阶段 ID 以识别旧检查点；“去签到”只打开领取弹窗。
                commit_action=False,
                reopen_for_confirmation=True,
                wait_seconds=2.0,
            ),
            CheckInStageSpec(
                "打开钱包签到页",
                (
                    target(
                        "抖音去签到",
                        text_locator("新人签到去查看文本", "去查看", priority=22),
                        ocr_locator(
                            "新人签到去查看OCR",
                            "去查看",
                            mode="exact",
                            region=Rect(0.70, 0.50, 0.98, 0.75),
                            confidence=0.35,
                        ),
                        LocatorSpec(
                            "天天金币签到行按钮", LocatorKind.ANCHOR_OFFSET,
                            r"^(?:今日|明日)签到立即领\d+金币", region=Rect(0.05, 0.12, 0.72, 0.92),
                            min_confidence=0.8, priority=90,
                            options={"anchor_kind": LocatorKind.UI_REGEX.value,
                                     "offset_x": 0.42, "offset_y": -0.02},
                        ),
                        *(LocatorSpec(
                            "天天金币签到行按钮OCR" if i == 0 else "上半屏天天金币签到行按钮OCR",
                            LocatorKind.ANCHOR_OFFSET, "天天领金币", region=region,
                            min_confidence=0.4, priority=91 + i,
                            options={"anchor_kind": LocatorKind.OCR_TEXT.value,
                                     "anchor_options": {"mode": "exact"},
                                     "offset_x": 0.57, "offset_y": 0.025},
                        ) for i, region in enumerate(wallet_title_regions)),
                    ),
                ),
                state_markers=(
                    target(
                        "抖音新人签到任务",
                        text_locator("新人签到领金币文本", "新人签到领金币"),
                        ocr_locator(
                            "新人签到领金币OCR",
                            "新人签到领金币",
                            mode="exact",
                            region=Rect(0.05, 0.48, 0.65, 0.68),
                            confidence=0.45,
                        ),
                        ocr_locator(
                            "新人签到领金币模糊OCR",
                            r"新人签到领",
                            mode="regex",
                            region=Rect(0.05, 0.48, 0.65, 0.72),
                            confidence=0.25,
                            priority=22,
                        ),
                        text_locator(
                            "天天领金币文本",
                            "天天领金币",
                            contains=True,
                            priority=21,
                        ),
                        regex_locator(
                            "天天金币签到任务描述",
                            r"(?:今日|明日)签到立即领\d+金币",
                            region=Rect(0.05, 0.12, 0.70, 0.92),
                        ),
                        ocr_locator(
                            "天天金币签到任务说明OCR",
                            r"(?:今日|明日)签到立即领\d+金币",
                            mode="regex",
                            region=Rect(0.05, 0.12, 0.70, 0.92),
                            confidence=0.6,
                        ),
                        *(ocr_locator(
                            "天天领金币OCR" if i == 0 else "上半屏天天领金币OCR",
                            "天天领金币", region=region, mode="exact", confidence=.4,
                        ) for i, region in enumerate(wallet_title_regions)),
                    ),
                ),
                commit_action=False,
                reopen_for_confirmation=True,
                wait_seconds=5.0,
            ),
            CheckInStageSpec(
                _WALLET_STAGE,
                (
                    target(
                        _WALLET_CLAIM_ID,
                        text_locator(
                            "钱包今日领取文本",
                            "领取",
                            region=Rect(0.58, 0.20, 0.98, 0.45),
                        ),
                        ocr_locator("钱包今日领取局部OCR", "领取", mode="exact",
                                    region=Rect(.68, .29, .91, .35), confidence=.65, priority=79),
                        ocr_locator(
                            "钱包今日领取OCR",
                            "领取",
                            mode="exact",
                            region=Rect(0.58, 0.20, 0.98, 0.45),
                            confidence=0.45,
                        ),
                    ),
                ),
                state_markers=(region_text_target(
                    "抖音钱包今日可领", "今日可领", Rect(.05, .20, .46, .43),
                    strategy="钱包今日可领", confidence=.6,
                ),),
                recheck_before_submit=True,
            ),
            # 回顶和上滑仅在本屏没有可处理的签到入口时使用。
            CheckInStageSpec(
                "回到任务页顶部",
                (_return_to_top(),),
                commit_action=False,
                reopen_for_confirmation=True,
                wait_seconds=2.0,
            ),
            CheckInStageSpec(
                "展开日常任务列表",
                (region_text_target(
                    "抖音屏底日常任务", "日常任务", Rect(.02, .76, .37, .96),
                    strategy="屏底日常任务", confidence=.9,
                ),),
                state_markers=(region_text_target(
                    "抖音赚钱任务页标题", "赚钱任务", Rect(.25, .03, .80, .14),
                    strategy="赚钱任务页标题", confidence=.9,
                ),),
                commit_action=False,
                reopen_for_confirmation=True,
                swipe=SwipeGesture(Point(.50, .80), Point(.50, .40), .75),
                wait_seconds=2.0,
            ),
        ),
        success_targets=(
            target(
                _WALLET_RECEIPT_ID,
                text_locator(
                    "钱包今日已领文本",
                    "今日已领",
                    region=Rect(0.58, 0.20, 0.98, 0.45),
                ),
                ocr_locator(
                    "钱包今日已领局部OCR", "今日已领", mode="exact",
                    region=Rect(0.68, 0.29, 0.91, 0.35), confidence=0.45, priority=78,
                ),
                ocr_locator(
                    "钱包明日再领局部OCR", "明日再领", mode="exact",
                    region=Rect(0.04, 0.28, 0.40, 0.37), confidence=0.45, priority=79,
                ),
                ocr_locator(
                    "钱包今日已领OCR",
                    "今日已领",
                    mode="exact",
                    region=Rect(0.58, 0.20, 0.98, 0.45),
                    confidence=0.45,
                ),
                ocr_locator(
                    "钱包明日再领OCR",
                    "明日再领",
                    mode="exact",
                    region=Rect(0.04, 0.20, 0.65, 0.45),
                    confidence=0.45,
                ),
            ),
            target(
                _NEWCOMER_RECEIPT_ID,
                ocr_locator(
                    "新人签到明天领OCR",
                    "明天领",
                    mode="exact",
                    region=Rect(0.30, 0.58, 0.62, 0.78),
                    confidence=0.35,
                ),
                ocr_locator(
                    "新人签到明日金币OCR",
                    r"明日签到\s*\+?\s*\d+金币",
                    mode="regex",
                    region=Rect(0.15, 0.20, 0.85, 0.40),
                    confidence=0.40,
                ),
                required=True,
            ),
        ),
        close_with_back=True,
        # 回顶、上滑、打开钱包、两次反证、唯一补交、到账，另留一次干扰处置。
        max_transitions=7,
        # 冷启动可能先展示昨日缓存的“明天领”；只用当前明确的去签到按钮反证。
        revalidate_cached=True,
        not_done_targets=(region_text_target(
            "抖音新人签到仍可领取", "去签到", Rect(.70, .50, .98, .75),
            strategy="新人任务去签到反证", confidence=.65,
        ),),
    )


@dataclass(frozen=True, slots=True)
class DouyinCheckInTask(CheckInTask):
    """使用公共状态等待，不为同一次签到额外睡眠、导航和重放状态流。"""

    def _match_state(self, context, spec, stages, observation, *, committed):
        # 共享每日签到次数，但已有的提交只能由对应奖励的回执和反证解释。
        details = context.action_records.read("check_in")["details"] if committed else {}
        wallet = details.get("target_id") == _WALLET_CLAIM_ID or details.get("stage_id") == _WALLET_STAGE
        newcomer = details.get("target_id") == _NEWCOMER_CLAIM_ID or details.get("stage_id") == _NEWCOMER_STAGE
        state = CheckInTask._match_state(self, context, spec, stages, observation, committed=committed)
        if state is not None:
            target_id = state[2].target_id
            if target_id == _NEWCOMER_RECEIPT_ID:
                if wallet:
                    return None
                # “明天领”本身不能区分新人签到和其他活动。
                if (state[3].target.evidence == "明天领"
                        and not context.actions.resolve_in(_NEWCOMER_PANEL, observation).found):
                    return None
                return state
            if target_id not in {_WALLET_CLAIM_ID, _WALLET_RECEIPT_ID}:
                return state
            if newcomer or not all(context.actions.resolve_in(marker, observation).found for marker in _WALLET_PAGE):
                return None
            if target_id == _WALLET_CLAIM_ID and not context.actions.resolve_in(_WALLET_AMOUNT, observation).found:
                return None
            return state
        if (not committed or newcomer or observation is None
                or observation.activity.package_name != self.app_spec.identity.package_name
                or not confirmation_grace_elapsed(context)):
            return None
        if any(p.marker is not None and context.actions.resolve_in(p.marker, observation).found
               for p in self.app_spec.navigation.task_intercepts):
            return None
        # 补交必须再次确认完整钱包卡片，且“领取”比首次提交要求更高的置信度。
        markers = (*_WALLET_PAGE, _WALLET_PENDING, _WALLET_AMOUNT, _WALLET_CLAIM)
        if not all(context.actions.resolve_in(marker, observation).found for marker in markers):
            return None
        retry_spec = replace(spec, not_done_targets=(_WALLET_PENDING,), retry_pending_once_if_not_done=True)
        return CheckInTask._match_state(self, context, retry_spec, (), observation, committed=True)


@dataclass(frozen=True, slots=True)
class DouyinRegularCheckInTask:
    """常规签到与钱包天天金币是不同奖励，独立保存提交与回执。"""

    spec: AppSpec
    go_task_page: DouyinTaskPageNavigator

    def run(self, context: AppContext) -> StepOutcome:
        action = "regular_check_in"
        status = context.daily_action_status(action)
        if status is DailyActionStatus.CONFIRMED:
            return StepOutcome(WorkflowStatus.ALREADY_DONE, "常规签到已有独立完成回执",
                               {"reward_state": "confirmed"})
        if not self.go_task_page(context):
            return StepOutcome.failure("常规签到前无法进入任务页")
        if status is not DailyActionStatus.NOT_STARTED:
            # 已提交只读核对回执，不能因下一轮启动就再次点击领取。
            return self._confirm(context)
        # 完整翻找未见入口后，短时间内的新运行仍核对当前可见入口，
        # 不再次回顶并遍历同一列表。未找到不是已签到，也不影响钱包签到。
        previous = context.daily_value("regular_check_in_absent_search") or {}
        searched_at = previous.get("value")
        now = context.timing.clock.now().timestamp()
        interval = max(0.0, float(context.option("regular_check_in_search_interval_seconds", 3600)))
        recent_search = (isinstance(searched_at, (int, float)) and not isinstance(searched_at, bool)
                         and 0 <= now - searched_at < interval)
        if not recent_search:
            _restore_task_list_top(context, self.spec)
        panel, claim = _regular_signin_panel(), _regular_signin_claim()
        row = region_text_target(
            "抖音常规签到任务行", "签到", Rect(.12, .12, .41, .92),
            strategy="常规签到行标题", confidence=.65,
        )
        entry = region_text_target(
            "抖音常规签到行去签到", "去签到", Rect(.70, .12, .98, .92),
            strategy="常规签到行去签到", confidence=.65,
        )
        observation = None
        search_swipes = max(0, min(3, int(context.option("regular_check_in_search_swipes", 3))))
        if recent_search:
            search_swipes = 0
        for attempt in range(search_swipes + 1):
            observation = context.actions.observe_for((panel, claim, row, entry), include_screenshot=True)
            if observation is None or observation.activity.package_name != self.spec.identity.package_name:
                break
            if (context.actions.resolve_in(panel, observation).found
                    or context.actions.resolve_in(row, observation).found):
                break
            if attempt == search_swipes or not context.actions.swipe_up():
                break
            context.timing.operation_delay()
        if observation is None or observation.activity.package_name != self.spec.identity.package_name:
            return StepOutcome.unconfirmed("常规签到页面尚未确认")
        if not context.actions.resolve_in(panel, observation).found:
            if not context.actions.resolve_in(row, observation).found:
                if not recent_search and attempt == search_swipes:
                    context.mark_daily("regular_check_in_absent_search", context.timing.clock.now().timestamp())
                artifacts = context.diagnostics.capture(
                    "douyin-常规签到入口未找到", observation=observation,
                    metadata=context.diagnostic_metadata("daily", "领取常规签到", "有限查找未找到签到任务行", 0),
                )
                return StepOutcome(WorkflowStatus.SKIPPED,
                                   "常规签到完整查找冷却中，当前可见区域未见入口" if recent_search
                                   else "当前没有常规签到入口", artifacts=artifacts)
            button = context.actions.resolve_in(entry, observation)
            row_result = context.actions.resolve_in(row, observation)
            if (not button.found or button.target is None or row_result.target is None
                    or abs(button.target.point.y - row_result.target.point.y) > .04):
                return StepOutcome.skipped("当前常规签到行没有去签到按钮")
            if not context.actions.tap_resolved(button.target):
                return StepOutcome.failure("常规签到面板打开失败")
            observation = context.actions.wait_until(
                (panel, claim), lambda current: current if context.actions.resolve_in(panel, current).found else None,
                timeout=8,
            )
        if observation is None or observation.activity.package_name != self.spec.identity.package_name:
            return StepOutcome.unconfirmed("未确认常规签到面板，未提交领取")
        button = context.actions.resolve_in(claim, observation)
        if not button.found or button.target is None:
            return StepOutcome.unconfirmed("常规签到面板没有明确领取按钮")
        artifacts = context.diagnostics.capture(
            "douyin-常规签到提交前", observation=observation,
            metadata={**context.diagnostic_metadata("daily", "领取常规签到", "领取按钮已定位", 0),
                      "strategy_id": button.target.strategy_id,
                      "point": {"x": button.target.point.x, "y": button.target.point.y},
                      "evidence": button.target.evidence},
        )
        context.emit("reward.check_in.submitting", "提交常规签到", "常规签到按钮已定位，提交一次后核对回执",
                     workflow_id="daily", step_id="领取常规签到", status="pending_confirmation",
                     data={"action_id": action, "strategy_id": button.target.strategy_id,
                           "point": {"x": button.target.point.x, "y": button.target.point.y},
                           "evidence": button.target.evidence}, artifacts=artifacts)
        if not submit_daily_once(
            context, action, button.target, workflow_id="daily", step_id="领取常规签到",
        ):
            return StepOutcome.unconfirmed("常规签到领取结果不明")
        return self._confirm(context)

    def _confirm(self, context: AppContext) -> StepOutcome:
        action = "regular_check_in"
        receipt = target(
            "抖音常规签到独立回执",
            regex_locator("常规签到成功文本", r"^(?:今日已签到|签到成功|今日签到成功|已签到|明天再来|明日再来)$"),
            ocr_locator("常规签到成功OCR", r"^(?:今日已签到|签到成功|今日签到成功|已签到|明天再来|明日再来)$",
                        mode="regex", region=Rect(.10, .20, .90, .80), confidence=.65),
        )
        panel = _regular_signin_panel()
        last = resolved_receipt = None

        def confirmed(current):
            nonlocal last, resolved_receipt
            last = current
            if current.activity.package_name != self.spec.identity.package_name:
                return None
            resolved_receipt = context.actions.resolve_in(receipt, current)
            if not resolved_receipt.found or resolved_receipt.target is None:
                return None
            if (resolved_receipt.target.evidence in {"明天再来", "明日再来"}
                    and not context.actions.resolve_in(panel, current).found):
                return None
            return True

        if not context.actions.wait_until((receipt, panel), confirmed, timeout=8):
            context.mark_daily_action(action, DailyActionStatus.UNCERTAIN)
            artifacts = () if last is None else context.diagnostics.capture(
                "douyin-常规签到待确认", observation=last,
                metadata=context.diagnostic_metadata("daily", "领取常规签到", "未取得独立回执", 0),
            )
            return StepOutcome.unconfirmed("常规签到已提交，尚未取得独立回执", artifacts=artifacts)
        evidence = {"action_id": action, "evidence_target_id": receipt.target_id,
                    "evidence_kind": "explicit_success",
                    "evidence": resolved_receipt.target.evidence if resolved_receipt.target else None}
        context.mark_daily_action(action, DailyActionStatus.CONFIRMED, **{k: v for k, v in evidence.items() if k != "action_id"})
        context.emit("reward.check_in.recorded", "常规签到结果记录", "常规签到已取得独立回执",
                     workflow_id="daily", step_id="领取常规签到", status="success", data=evidence)
        context.actions.press(SystemKey.BACK)
        return StepOutcome.confirmed("常规签到完成，钱包天天金币记录独立保留",
                                     evidence_target_id=receipt.target_id)
