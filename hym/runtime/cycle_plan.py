"""筛选本轮可运行的插件并生成工作流。只有实际启动才占用每日额度。"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import date
from functools import partial
from typing import TYPE_CHECKING

from hym.core.config import AppRunSettings, SafetySettings
from hym.core.control import TaskScope
from hym.core.events import EventLevel
from hym.core.ports import ClockPort, StateStorePort
from hym.runtime.context import AppContext
from hym.runtime.control import DeviceControlRuntime
from hym.runtime.cycle_summary import CycleSummary
from hym.runtime.interruption import InterruptionPolicy
from hym.runtime.safety import risk_block_is_active
from hym.runtime.schedule import DailyAppScheduler
from hym.runtime.workflow import WorkflowExecution

if TYPE_CHECKING:
    from hym.apps.registry import AppPlugin, AppRegistry


@dataclass(slots=True)
class AppJob:
    settings: AppRunSettings
    plugin: AppPlugin
    context: AppContext
    execution: WorkflowExecution
    started: bool = False
    suspended: bool = False
    completed: bool = False

    def start(self, safety: SafetySettings, scheduler: DailyAppScheduler | None) -> None:
        context = self.context
        context.start_run_budget()
        if safety.enabled:
            key = _run_key(context.business_date)
            count = _run_count(context.state, context.namespace, key)
            context.state.set(
                context.namespace, key,
                {"count": count + 1, "last_started_at": context.timing.clock.now().isoformat()},
            )
        if scheduler is not None:
            scheduler.mark_started(self.settings.app_id, self.settings.options)
        self.started = True
        context.emit(
            "app.started", "应用任务开始", f"开始执行{self.plugin.spec.display_name}",
            status="started", data={"business_date": context.business_date.isoformat()},
        )


def _run_key(business_date: date) -> str:
    return f"safety:{business_date.isoformat()}:run_count"


def _run_count(state: StateStorePort, namespace: str, key: str) -> int:
    record = state.get(namespace, key, {})
    return int(record.get("count", 0)) if isinstance(record, dict) else 0


@dataclass(slots=True)
class CyclePlanner:
    device_id: str
    registry: AppRegistry
    state: StateStorePort
    clock: ClockPort
    safety: SafetySettings
    scheduler: DailyAppScheduler | None
    remote: DeviceControlRuntime | None
    create_context: Callable[[str, AppRunSettings, AppPlugin], AppContext]
    emit: Callable[..., None]
    pending_risk_blocks: dict[str, dict]

    def build(
        self, trace_id: str, apps: Iterable[AppRunSettings], summary: CycleSummary,
        interruptions: InterruptionPolicy, *, app_ids: set[str] | None,
        task_scope: TaskScope, force: bool, sequential: bool,
    ) -> list[AppJob]:
        jobs = []
        for settings in apps:
            if not settings.enabled or (app_ids is not None and settings.app_id not in app_ids):
                continue
            try:
                if not self._eligible(trace_id, settings, summary, force):
                    continue
                job = self._build_job(trace_id, settings, summary, interruptions, task_scope, sequential)
            except Exception as error:
                self.emit(
                    trace_id, "app.prepare.failed", "应用准备失败",
                    f"{settings.app_id} 无法准备工作流: {error}",
                    level=EventLevel.ERROR, status="failed", app_id=settings.app_id,
                )
                summary.fail_app()
                continue
            if job is not None:
                jobs.append(job)

        if force and not jobs and not summary.issues:
            summary.issues += 1
            self.emit(
                trace_id, "runtime.command.empty", "控制任务无法执行",
                "没有找到支持该任务范围的已启用应用",
                level=EventLevel.ERROR, status="failed",
            )
        return jobs

    def _eligible(
        self, trace_id: str, app_settings: AppRunSettings, summary: CycleSummary, force: bool,
    ) -> bool:
        if app_settings.flow_steps is not None and not any(step.enabled for step in app_settings.flow_steps):
            self.emit(
                trace_id, "app.flow.disabled", "应用流程已停用",
                f"{app_settings.app_id} 没有启用的业务步骤，跳过本轮",
                status="skipped", app_id=app_settings.app_id,
            )
            summary.skip_app(issue=False)
            return False
        namespace = f"{self.device_id}:{app_settings.app_id}"
        # 上轮写盘失败的记录归设备进程持有。补写失败仍由 build 阻止本轮启动。
        if namespace in self.pending_risk_blocks:
            self.state.set(namespace, "runtime:risk_block", self.pending_risk_blocks[namespace])
            del self.pending_risk_blocks[namespace]
        risk_block = self.state.get(namespace, "runtime:risk_block", None)
        if self.safety.enabled and risk_block_is_active(risk_block, self.clock.now()):
            self.emit(
                trace_id,
                "app.risk.blocked",
                "应用已被风险熔断",
                (f"{app_settings.app_id} 服务繁忙冷却尚未结束"
                 if risk_block.get("requires_manual_clear") is False
                 else f"{app_settings.app_id} 已冻结，需人工确认后清除风险块"),
                level=EventLevel.ERROR,
                status="blocked",
                app_id=app_settings.app_id,
                data=risk_block,
            )
            summary.fail_app()
            return False
        run_key = _run_key(summary.started_at.astimezone().date())
        run_count = _run_count(self.state, namespace, run_key)
        configured_run_limit = int(
            app_settings.options.get("daily_run_limit", self.safety.daily_run_limit)
        )
        run_limit = min(max(1, configured_run_limit), self.safety.daily_run_limit)
        if self.safety.enabled and run_count >= run_limit:
            self.emit(
                trace_id,
                "app.safety.daily_limit_reached",
                "应用每日运行上限",
                f"{app_settings.app_id} 今天已运行 {run_count} 次，跳过本轮",
                level=EventLevel.WARNING,
                status="skipped",
                app_id=app_settings.app_id,
                data={"run_count": run_count, "run_limit": run_limit},
            )
            summary.skip_app(issue=True)
            return False
        return force or self.scheduler is None or self.scheduler.is_due(
            app_settings.app_id, app_settings.options
        )

    def _build_job(
        self, trace_id: str, app_settings: AppRunSettings, summary: CycleSummary,
        interruptions: InterruptionPolicy, task_scope: TaskScope, sequential: bool,
    ) -> AppJob | None:
        plugin = self.registry.get(app_settings.app_id)
        if plugin is None:
            self.emit(
                trace_id,
                "app.plugin.missing",
                "应用插件缺失",
                f"没有注册应用插件: {app_settings.app_id}",
                level=EventLevel.ERROR,
                status="failed",
                app_id=app_settings.app_id,
            )
            summary.fail_app()
            return None
        if task_scope is TaskScope.AD_REWARD:
            app_settings = replace(
                app_settings,
                options={**app_settings.options, "execute_ad_probability": 1.0},
            )
        context = self.create_context(trace_id, app_settings, plugin)
        context.pending_risk_blocks = self.pending_risk_blocks
        allow_random = not sequential and bool(context.option("allow_interruptions", True))
        if self.remote is not None:
            context.safe_point_handler = partial(
                self.remote.yield_at_safe_point, context, interruptions, allow_random=allow_random,
            )
        elif allow_random:
            context.safe_point_handler = interruptions.yield_if_requested

        workflow = plugin.build_workflow(context)
        try:
            definition = workflow.for_scope(task_scope)
        except ValueError as error:
            context.emit(
                "app.task.unsupported", "任务类型不支持", str(error),
                level=EventLevel.WARNING, status="skipped",
            )
            summary.skip_app(issue=True)
            return None
        return AppJob(app_settings, plugin, context, WorkflowExecution(definition))
