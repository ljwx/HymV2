from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

from hym.apps.specs import AppSpec
from hym.core.control import TaskScope
from hym.core.models import WorkflowStatus
from hym.runtime.context import AppContext, DailyActionStatus
from hym.runtime.navigation import NavigationController
from hym.runtime.reward_policy import efficiency_enabled
from hym.runtime.workflow import StepDefinition, StepOutcome, WorkflowDefinition


TaskHandler = Callable[[AppContext], StepOutcome]
ExtraStepFactory = Callable[[AppContext], Sequence[StepDefinition]]


@dataclass(frozen=True, slots=True)
class DailyTaskSet:
    """一个 App 选择使用的任务集合，不要求所有 App 实现同样的流程。"""

    content: TaskHandler | None = None
    check_in: TaskHandler | None = None
    balance: TaskHandler | None = None
    withdrawal: TaskHandler | None = None
    duration_reward: TaskHandler | None = None
    ad_reward: TaskHandler | None = None


@dataclass(frozen=True, slots=True)
class StepInsertion:
    """在默认流程中的指定步骤附近插入任务，显式配置仍可重排业务步骤。"""

    anchor: str
    step: StepDefinition
    after: bool = False


@dataclass(frozen=True, slots=True)
class DailyWorkflowBuilder:
    """组合当前奖励类 App 的默认步骤；其他 App 可以提供自己的构建器。"""

    spec: AppSpec
    navigation: NavigationController
    tasks: DailyTaskSet
    extra_steps: ExtraStepFactory | None = None
    cleanup_steps: ExtraStepFactory | None = None
    ready_steps: ExtraStepFactory | None = None
    insertions: tuple[StepInsertion, ...] = ()

    def build(self, context: AppContext) -> WorkflowDefinition:
        steps = [
            StepDefinition(
                "启动应用",
                "启动应用",
                self._start_app,
                required=True,
                max_attempts=2,
                continue_on_failure=False,
                recovery=self.navigation.restart_app,
                allow_interruption_after=False,
                task_scope=TaskScope.SETUP,
            ),
            StepDefinition(
                "处理启动弹窗",
                "处理启动弹窗",
                self._dismiss_launch,
                capture_on_failure=False,
                allow_interruption_after=False,
                task_scope=TaskScope.SETUP,
            ),
        ]
        steps.extend(self.build_business_steps(context))
        if self.cleanup_steps is not None:
            # 清理步骤必须位于余额、提现等业务之后，例如停止后台音频。
            steps.extend(self.cleanup_steps(context))
        if self.insertions:
            steps = _insert_steps(steps, self.insertions)
        return WorkflowDefinition(
            "daily",
            f"{self.spec.display_name}每日任务",
            tuple(steps),
        )

    def build_business_steps(self, context: AppContext) -> list[StepDefinition]:
        efficient = efficiency_enabled(context)
        planned = getattr(getattr(context, "settings", None), "flow_steps", None) is not None
        items: list[StepDefinition] = []
        if self.tasks.content is not None:
            items.append(
                StepDefinition(
                    "浏览内容",
                    "浏览内容",
                    self.tasks.content,
                    required=True,
                    max_attempts=1 if efficient else 2,
                    recovery=self.navigation.recover_home if efficient else self.navigation.hard_restart_app,
                    task_scope=TaskScope.MAIN,
                )
            )

        if self.tasks.check_in is not None:
            check_in = StepDefinition(
                "每日签到",
                "每日签到",
                self._run_check_in,
                recovery=self.navigation.recover_home,
                task_scope=TaskScope.CHECK_IN,
            )
            first_probability = float(context.option("first_check_in_probability", 0.5))
            insert_at = 0 if efficient or context.random.random() < first_probability else len(items)
            items.insert(insert_at, check_in)
        if self.tasks.duration_reward is not None:
            duration = StepDefinition(
                "领取时段奖励",
                "领取时段奖励",
                self.tasks.duration_reward,
                recovery=self.navigation.recover_home,
                task_scope=TaskScope.FULL_ONLY,
            )
            if efficient:
                items.insert(1 if self.tasks.check_in is not None else 0, duration)
            else:
                items.append(duration)
        if self.ready_steps is not None:
            ready = list(self.ready_steps(context))
            insert_at = next((index for index, item in enumerate(items) if item.step_id == "浏览内容"), len(items))
            items[insert_at:insert_at] = ready
        # 浏览结束后重新领取已达标奖励；与额外广告分开，避免广告失败丢掉直接奖励。
        if self.tasks.duration_reward is not None and (efficient or planned):
            items.append(StepDefinition(
                "领取浏览后时段奖励", "领取浏览后时段奖励", self.tasks.duration_reward,
                recovery=self.navigation.recover_home, task_scope=TaskScope.FULL_ONLY,
            ))
        if self.extra_steps is not None:
            items.extend(self.extra_steps(context))
        if self.tasks.ad_reward is not None:
            probability = float(context.option("execute_ad_probability", 0.8))
            if planned or (probability > 0 and (efficient or context.random.random() < probability)):
                items.append(
                    StepDefinition(
                        "广告奖励",
                        "广告奖励",
                        self.tasks.ad_reward,
                        recovery=self.navigation.recover_home,
                        task_scope=TaskScope.AD_REWARD,
                    )
                )

        if self.tasks.balance is not None:
            items.append(
                StepDefinition(
                    "记录余额",
                    "记录余额",
                    self.tasks.balance,
                    recovery=self.navigation.recover_home,
                    task_scope=TaskScope.BALANCE,
                )
            )
        if self.tasks.withdrawal is not None:
            items.append(
                StepDefinition(
                    "更新提现信息",
                    "更新提现信息",
                    self.tasks.withdrawal,
                    recovery=self.navigation.recover_home,
                    task_scope=TaskScope.BALANCE,
                )
            )
        return items

    def _run_check_in(self, context: AppContext) -> StepOutcome:
        outcome = self.tasks.check_in(context)
        if outcome.outputs.get("reward_state") == "not_applicable":
            return outcome
        confirmed = context.daily_action_status("check_in") is DailyActionStatus.CONFIRMED
        if not confirmed and outcome.status in {
            WorkflowStatus.SUCCESS, WorkflowStatus.ALREADY_DONE, WorkflowStatus.SKIPPED,
        }:
            return StepOutcome.unconfirmed(
                outcome.message or "未取得签到完成凭据", artifacts=outcome.artifacts,
                **outcome.outputs,
            )
        return replace(outcome, outputs={**outcome.outputs,
                                        "reward_state": "confirmed" if confirmed else "unconfirmed"})

    def _start_app(self, context: AppContext) -> StepOutcome:
        result = context.session.start_app(self.spec.identity)
        if not result.succeeded:
            return StepOutcome.failure(f"启动应用失败: {result.message}")
        context.timing.wait(float(context.option("launch_wait_seconds", 6.0)))
        return StepOutcome.success("应用启动完成")

    def _dismiss_launch(self, context: AppContext) -> StepOutcome:
        closed = self.navigation.dismiss_launch(context)
        if check := getattr(context.session, "check_media_volume", None):
            result = check(self.spec.identity, phase="launch_settled")
            if not result.succeeded:
                return StepOutcome.failure(f"启动完成后音量检查失败: {result.message}")
        return StepOutcome.success("启动弹窗处理完成", closed_count=closed)


def _insert_steps(steps: list[StepDefinition], insertions: tuple[StepInsertion, ...]) -> list[StepDefinition]:
    """按声明顺序插入，锚点只允许引用原始步骤，避免隐式依赖。"""
    anchors = {step.step_id for step in steps}
    if len(anchors) != len(steps):
        raise ValueError("默认流程存在重复步骤，无法确定插入位置")
    ids = set(anchors)
    for item in insertions:
        if item.anchor not in anchors:
            raise ValueError(f"{item.step.step_id} 的定位步骤不存在: {item.anchor}")
        if item.step.step_id in ids:
            raise ValueError(f"步骤重复: {item.step.step_id}")
        ids.add(item.step.step_id)
    ordered = []
    for step in steps:
        matching = [item for item in insertions if item.anchor == step.step_id]
        ordered.extend(item.step for item in matching if not item.after)
        ordered.append(step)
        ordered.extend(item.step for item in matching if item.after)
    return ordered
