"""百度奖励页面共用的干扰、列表恢复与领取确认。"""
from dataclasses import dataclass, replace
from collections.abc import Callable

from hym.apps.specs import AppSpec, PopupDismissSpec
from hym.apps.targets import coordinate_locator, desc_locator, ocr_locator, regex_locator, target, text_locator
from hym.core.models import Point, Rect, SwipeGesture, SystemKey, WorkflowStatus
from hym.runtime.context import AppContext, DailyActionStatus
from hym.runtime.workflow import StepOutcome


@dataclass(frozen=True, slots=True)
class BaiduContentRewardTask:
    """只提交当前内容区已达标档位，账本与到账回执共同防止重复领取。"""

    spec: AppSpec
    task_page: Callable[[AppContext], bool]

    def run(self, context: AppContext) -> StepOutcome:
        section = target(
            "百度看文章视频红包区",
            text_locator("内容红包标题文本", "看文章视频", contains=True),
            ocr_locator("内容红包标题OCR", "看文章视频", mode="contains",
                        region=Rect(.03, .25, .72, .33), confidence=.45),
        )
        pending = tuple(target(
            f"百度第{index + 1}档内容红包待领取",
            text_locator("内容红包待领取文本", "待领取",
                         region=Rect(.065 + index * .148, .40, .205 + index * .148, .45)),
            ocr_locator("内容红包待领取OCR", "待领取", mode="exact",
                        region=Rect(.065 + index * .148, .40, .205 + index * .148, .45), confidence=.45),
        ) for index in range(6))
        visible_pending = target(
            "百度内容红包行仍有待领取",
            text_locator("整行待领取文本", "待领取", region=Rect(.03, .40, .97, .45)),
            ocr_locator("整行待领取OCR", "待领取", mode="exact",
                        region=Rect(.03, .40, .97, .45), confidence=.45),
        )
        receipt = target(
            "百度内容红包领取回执",
            regex_locator("内容红包领取回执文本", r"^(?:金币到账|领取成功|恭喜获得)(?:\s*\d+\s*金币)?$"),
            ocr_locator("内容红包领取回执OCR", r"^(?:金币到账|领取成功|恭喜获得)(?:\s*\d+\s*金币)?$",
                        mode="regex", region=Rect(.10, .15, .90, .75), confidence=.65),
        )
        claimed = 0
        carousel_restored = False
        for _ in range(min(6, max(1, int(context.option("pending_reward_claim_count", 3))))):
            if not self.task_page(context):
                if claimed:
                    return StepOutcome(WorkflowStatus.PARTIAL, "已领取部分内容红包，后续任务页恢复失败",
                                       {"claimed_count": claimed})
                return StepOutcome.failure("内容红包领取前未恢复任务页")
            preserve = self.spec.navigation.task_preserve
            observation = context.actions.observe_for((section, *pending, visible_pending, *preserve), include_screenshot=True)
            unavailable = (
                "observation_unavailable" if observation is None else
                "foreign_app" if observation.activity.package_name != self.spec.identity.package_name else
                "preserved_panel" if any(context.actions.resolve_in(t, observation).found for t in preserve) else
                "section_not_visible" if not context.actions.resolve_in(section, observation).found else None
            )
            if unavailable:
                message = "内容红包区域尚未确认，不能判断是否有可领奖励"
                artifacts = () if observation is None else context.diagnostics.capture(
                    f"{self.spec.identity.app_id}-内容红包区域未确认", observation=observation,
                    metadata={**context.diagnostic_metadata("daily", "领取内容红包", message, 0),
                              "reason_code": unavailable},
                )
                return StepOutcome(
                    WorkflowStatus.PARTIAL if claimed else WorkflowStatus.NO_PROGRESS, message,
                    {"claimed_count": claimed, "reward_state": "unconfirmed", "reason_code": unavailable}, artifacts,
                )
            candidate = next(((index, resolved.target) for index, goal in enumerate(pending)
                              if context.daily_action_status(f"content_reward:{index}") is DailyActionStatus.NOT_STARTED
                              and (resolved := context.actions.resolve_in(goal, observation)).found
                              and resolved.target is not None), None)
            if candidate is None:
                if not carousel_restored and context.actions.resolve_in(visible_pending, observation).found:
                    # 横向列表会自动对齐当前档位；先归位再使用原档位账本，不能把屏幕列号当新奖励。
                    carousel_restored = True
                    if context.actions.swipe(SwipeGesture(Point(.20, .37), Point(.80, .37), .5)):
                        context.emit("navigation.reward.carousel_restored", "恢复内容红包档位位置",
                                     "仍有待领取按钮但档位未对齐，仅将横向红包列表归位一次", status="recovering")
                        context.timing.operation_delay()
                        continue
                break
            index, button = candidate
            checkpoint = f"content_reward:{index}"
            context.mark_daily_action(checkpoint, DailyActionStatus.PENDING_CONFIRMATION,
                                      workflow_id="daily", step_id="领取内容红包")
            if not context.actions.tap_resolved(button):
                context.mark_daily_action(checkpoint, DailyActionStatus.UNCERTAIN)
                return StepOutcome.unconfirmed("内容红包点击结果不明，保留待确认记录")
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
                    f"{self.spec.identity.app_id}-内容红包未确认", observation=last,
                    metadata=context.diagnostic_metadata("daily", "领取内容红包", "未取得领取回执", 0),
                )
                if state == "ad":
                    context.actions.press(SystemKey.BACK)
                return StepOutcome(WorkflowStatus.NO_PROGRESS,
                                   "内容红包未取得领取回执，停止重复提交；广告留给独立预算处理",
                                   {"claimed_count": claimed}, artifacts)
            context.mark_daily_action(checkpoint, DailyActionStatus.CONFIRMED)
            context.record_reward(f"{self.spec.identity.app_id}_content_reward", "已达标内容红包已取得领取回执",
                                  workflow_id="daily", step_id="领取内容红包",
                                  evidence_target_id=receipt.target_id)
            claimed += 1
            context.actions.press(SystemKey.BACK)
            context.timing.operation_delay()
        return (StepOutcome.success("已达标内容红包领取完成", claimed_count=claimed)
                if claimed else StepOutcome.skipped("当前没有可提交的已达标内容红包"))


def scrolled_rewards_header(display_name: str):
    return target(
        f"{display_name}任务列表已下翻",
        ocr_locator("悬浮现金栏OCR", r"^现金\s*[:：]\s*\d+(?:\.\d+)?$",
                    mode="regex", region=Rect(.30, .059, .57, .086), confidence=.45),
    )


def restore_rewards_header(context, spec, *, scrolled_only=False):
    """在同一任务页滑回账户卡片，不把列表下翻误当成导航失败。"""
    sticky = scrolled_rewards_header(spec.display_name)
    preserve = spec.navigation.task_preserve
    header = balance_header(spec.display_name)
    task_marker = spec.navigation.task_marker
    for _ in range(3):
        observation = context.actions.observe_for((sticky, header, task_marker, *preserve), include_screenshot=True)
        if observation is None or observation.activity.package_name != spec.identity.package_name:
            return
        if any(context.actions.resolve_in(t, observation).found for t in preserve):
            return
        if context.actions.resolve_in(header, observation).found:
            return
        scrolled = context.actions.resolve_in(sticky, observation).found
        if not scrolled and (scrolled_only or not context.actions.resolve_in(task_marker, observation).found):
            return
        if not context.actions.swipe(SwipeGesture(Point(.50, .28), Point(.50, .84), .65)):
            return
        context.emit("navigation.task.scroll_top", "恢复奖励列表顶部",
                     "任务列表处于下翻位置，先恢复红包与签到所在区域",
                     workflow_id="daily", status="recovering")
        context.timing.operation_delay()


def balance_header(display_name: str):
    return target(
        f"{display_name}顶部账户卡片",
        text_locator("顶部现金收益标题文本", "现金收益", contains=True,
                     region=Rect(.02, .05, .70, .115)),
        ocr_locator("顶部现金收益标题局部OCR", "现金收益", mode="contains",
                    region=Rect(.40, .08, .60, .105), confidence=.45, priority=79),
        ocr_locator("顶部金币收益标题局部OCR", "金币收益", mode="contains",
                    region=Rect(.065, .08, .215, .105), confidence=.45, priority=79),
        ocr_locator("顶部现金收益标题OCR", "现金收益", mode="contains",
                    region=Rect(.35, .05, .70, .115), confidence=.45),
        ocr_locator("顶部金币收益标题OCR", "金币收益", mode="contains",
                    region=Rect(.02, .05, .35, .115), confidence=.45),
    )


def chest_choice_popup(display_name: str) -> PopupDismissSpec:
    return PopupDismissSpec(
        marker=target(
            f"{display_name}宝箱奖励选择弹窗",
            text_locator("宝箱奖励选择标题文本", "请选择宝箱奖励"),
            ocr_locator(
                "宝箱奖励选择标题OCR", "请选择宝箱奖励", mode="exact",
                region=Rect(.20, .23, .80, .30), confidence=.65,
            ),
        ),
        close_target=target(
            f"{display_name}关闭宝箱奖励选择",
            replace(desc_locator("宝箱奖励选择关闭描述", "关闭"), region=Rect(.78, .17, .95, .27)),
            ocr_locator(
                "宝箱奖励选择关闭OCR", r"[×Xx✕✖]", mode="regex",
                region=Rect(.78, .17, .95, .27), confidence=.3,
            ),
            coordinate_locator("宝箱奖励选择关闭坐标", Point(.882, .222), priority=210),
        ),
    )
