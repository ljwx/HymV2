from __future__ import annotations

from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from hym.adapters.airtest_poco import AirtestPocoDeviceFactory
from hym.adapters.control import HttpRemoteControlClient
from hym.adapters.local import AtomicJsonStateStore, LocalArtifactStore, SystemClock, SystemRandomSource
from hym.apps.registry import AppPlugin, AppRegistry, create_configured_registry
from hym.apps.flow_preview import validate_app_flows
from hym.core.config import (
    AppRunSettings,
    DeviceRunSettings,
    RuntimeSettings,
    SafetySettings,
    load_runtime_settings,
)
from hym.core.control import TaskScope
from hym.core.events import (
    AutomationEvent,
    EventLevel,
)
from hym.core.models import SystemKey, WorkflowStatus
from hym.core.pages import ObservationProfile
from hym.core.ports import DeviceFactoryPort, LocatorPort, RemoteControlPort
from hym.core.randomness import bounded_normal
from hym.locators.hybrid import HybridLocator
from hym.locators.vision import OpenCvTemplateMatcher, create_ocr_engine
from hym.runtime.actions import ActionController
from hym.runtime.behavior import BehaviorTiming
from hym.runtime.context import AppContext
from hym.runtime.control import DeviceControlRuntime, RemoteControlCoordinator
from hym.runtime.cycle_support import (
    finish_cycle,
    next_pending_index,
    record_unhandled_app_error,
    rest_before_next_app,
)
from hym.runtime.diagnostics import DiagnosticsService
from hym.runtime.event_setup import create_worker_event_sink, safe_id
from hym.runtime.interruption import (
    InterruptionKind,
    InterruptionPolicy,
    InterruptionRequest,
    WorkflowYield,
)
from hym.runtime.lease import DeviceBusyError, DeviceLease
from hym.runtime.schedule import DailyAppScheduler
from hym.runtime.session import DeviceSession
from hym.runtime.safety import AppRiskDetected, detect_app_risk, risk_block_is_active
from hym.runtime.workflow import WorkflowExecution, WorkflowExecutor


def run_device_from_config(
    config_path: str | Path,
    device_id: str,
    once: bool,
    app_ids: Iterable[str] | None = None,
    task_scope: TaskScope = TaskScope.FULL,
    observe_only: bool = False,
) -> int:
    settings = load_runtime_settings(config_path)
    device = next((item for item in settings.devices if item.descriptor.device_id == device_id), None)
    if device is None:
        raise ValueError(f"配置中没有设备: {device_id}")
    selected = set(app_ids or ())
    if selected:
        apps = tuple(app for app in device.apps if app.enabled and app.app_id in selected)
        if not apps:
            names = "、".join(sorted(selected))
            raise ValueError(f"设备 {device_id} 没有匹配到已启用 App: {names}")
        device = replace(device, apps=apps)
    registry = create_configured_registry(
        config_path,
        (app.app_id for app in device.apps if app.enabled),
    )
    return DeviceWorker(settings, device, registry).run(
        once=once,
        task_scope=task_scope,
        observe_only=observe_only,
    )


def clear_app_risk_blocks(
    config_path: str | Path,
    device_id: str,
    app_ids: Iterable[str],
) -> int:
    settings = load_runtime_settings(config_path)
    device = next((item for item in settings.devices if item.descriptor.device_id == device_id), None)
    if device is None:
        raise ValueError(f"配置中没有设备: {device_id}")
    selected = set(app_ids)
    configured = {app.app_id for app in device.apps}
    missing = selected - configured
    if not selected or missing:
        names = "、".join(sorted(missing or selected))
        raise ValueError(f"设备 {device_id} 没有配置 App: {names}")
    state = AtomicJsonStateStore(settings.state_dir / f"{safe_id(device_id)}.json")
    for app_id in sorted(selected):
        state.set(f"{device_id}:{app_id}", "runtime:risk_block", None)
        print(f"已清除风险熔断: {app_id}", flush=True)
    return 0


@dataclass(slots=True)
class _AppJob:
    settings: AppRunSettings
    plugin: AppPlugin
    context: AppContext
    execution: WorkflowExecution
    started: bool = False
    suspended: bool = False
    completed: bool = False


class DeviceWorker:
    """单设备执行可恢复 App 切片；多设备仍通过进程隔离并行。"""

    def __init__(
        self,
        settings: RuntimeSettings,
        device: DeviceRunSettings,
        registry: AppRegistry,
        *,
        device_factory: DeviceFactoryPort | None = None,
        locator: LocatorPort | None = None,
        remote_control: RemoteControlPort | None = None,
    ) -> None:
        validate_app_flows((device,), registry)
        self.settings = settings
        self.device_settings = device
        self.registry = registry
        self.clock = SystemClock()
        self.random = SystemRandomSource()
        self.events = create_worker_event_sink(settings, device, registry)
        self.session = DeviceSession(
            device.descriptor,
            device_factory or AirtestPocoDeviceFactory(),
            self.events,
            self.clock,
            settings.retry,
        )
        self.state = AtomicJsonStateStore(settings.state_dir / f"{safe_id(device.descriptor.device_id)}.json")
        self.artifacts = LocalArtifactStore(settings.artifact_dir / safe_id(device.descriptor.device_id))
        self.scheduler = DailyAppScheduler(
            device.descriptor.device_id,
            self.state,
            self.clock,
            self.random,
        )
        image_matcher = OpenCvTemplateMatcher(settings.resource_dir) if settings.vision.enable_image_matching else None
        self.ocr = (
            create_ocr_engine(settings.vision.ocr_engine, settings.vision.ocr_language)
            if settings.vision.enable_ocr
            else None
        )
        self.locator = locator or HybridLocator(
            self.random,
            ocr_engine=self.ocr,
            image_matcher=image_matcher,
        )
        self.lease = DeviceLease(
            settings.state_dir / ".locks" / f"{safe_id(device.descriptor.device_id)}.lock"
        )
        control_port = remote_control
        if control_port is None and settings.reporting.enabled and settings.reporting.control_enabled:
            control_port = HttpRemoteControlClient(settings.reporting)
        self.remote_control = (
            RemoteControlCoordinator(
                control_port,
                device.descriptor.device_id,
                self.clock,
                settings.reporting.control_poll_interval_seconds,
                settings.reporting.retry_interval_seconds,
            )
            if control_port is not None
            else None
        )
        self.remote_runtime = (
            DeviceControlRuntime(self.remote_control, self._emit_worker_event)
            if self.remote_control is not None
            else None
        )

    def run(
        self,
        *,
        once: bool,
        task_scope: TaskScope = TaskScope.FULL,
        observe_only: bool = False,
    ) -> int:
        try:
            with self.lease, self._event_sink_lifecycle():
                if once:
                    if not self.session.connect():
                        return 2
                    try:
                        status = (
                            self._run_observation_cycle()
                            if observe_only
                            else self._run_cycle(
                                task_scope=task_scope,
                                force=task_scope is not TaskScope.FULL,
                                sequential=task_scope is not TaskScope.FULL,
                            )
                        )
                        # 一次性验证已经真实执行过时不由 supervisor 自动重放；
                        # partial 的细节由结构化事件呈现，只有整轮失败才返回非零。
                        return 0 if status in {"success", "skipped", "partial"} else 2
                    finally:
                        self.session.close()

                next_cycle_at = self.clock.now().timestamp()
                if self.remote_runtime:
                    self.remote_runtime.report_state("idle", force=True)
                while True:
                    trace_id = uuid4().hex
                    control = self.remote_runtime.poll_control() if self.remote_runtime else None
                    if control is not None:
                        if control.desired_state == "stopped":
                            self.remote_runtime.report_state("stopped")
                            command = self.remote_runtime.claim_command()
                            if command is not None:
                                if command.scope in {
                                    TaskScope.DEVICE_VOLUME,
                                    TaskScope.SCREEN_BRIGHTNESS,
                                    TaskScope.DEVICE_HOME,
                                    TaskScope.DEVICE_LOCK,
                                    TaskScope.DEVICE_UNLOCK,
                                }:
                                    self.remote_runtime.run_command(
                                        command,
                                        session=self.session,
                                        run_cycle=self._run_cycle,
                                        loop_interval_seconds=self.settings.loop_interval_seconds,
                                    )
                                else:
                                    self.remote_control.complete_command(
                                        command,
                                        succeeded=False,
                                        message="设备已停止，请先恢复后再执行任务",
                                    )
                                self.remote_runtime.report_state("stopped", force=True)
                                continue
                            self.clock.sleep(self.settings.reporting.control_poll_interval_seconds)
                            continue
                        if control.desired_state == "paused":
                            self.remote_runtime.wait(control, trace_id=trace_id)
                            self.remote_runtime.report_state("idle")
                            continue
                        self.remote_runtime.report_state("idle")

                    command = self.remote_runtime.claim_command() if self.remote_runtime else None
                    if command is not None:
                        self.remote_runtime.report_state("running")
                        self.remote_runtime.run_command(
                            command,
                            session=self.session,
                            run_cycle=self._run_cycle,
                            loop_interval_seconds=self.settings.loop_interval_seconds,
                        )
                        after = self.remote_runtime.poll_control(force=True)
                        self.remote_runtime.report_state(
                            "stopped" if after is not None and after.desired_state == "stopped" else "idle"
                        )
                        next_cycle_at = self.clock.now().timestamp() + self.settings.loop_interval_seconds
                        continue

                    # 启用远程控制时，running 表示设备可接单；具体任务必须由命令队列触发。
                    if self.remote_runtime is not None:
                        self.clock.sleep(self.settings.reporting.control_poll_interval_seconds)
                        continue

                    now = self.clock.now().timestamp()
                    if now >= next_cycle_at:
                        if not self.session.connect():
                            return 2
                        try:
                            if self.remote_runtime:
                                self.remote_runtime.report_state("running")
                            self._run_cycle()
                        finally:
                            self.session.close()
                            if self.remote_runtime:
                                after = self.remote_runtime.poll_control(force=True)
                                self.remote_runtime.report_state(
                                    "stopped" if after is not None and after.desired_state == "stopped" else "idle"
                                )
                        next_cycle_at = self.clock.now().timestamp() + self.settings.loop_interval_seconds
                        continue

                    poll_seconds = (
                        self.settings.reporting.control_poll_interval_seconds
                        if self.remote_runtime is not None
                        else self.settings.loop_interval_seconds
                    )
                    self.clock.sleep(min(poll_seconds, max(0.0, next_cycle_at - now)))
        except DeviceBusyError as error:
            trace_id = uuid4().hex
            self._emit_worker_event(
                trace_id,
                "runtime.device.busy",
                "设备任务冲突",
                str(error),
                level=EventLevel.ERROR,
                status="failed",
            )
            return 3

    @contextmanager
    def _event_sink_lifecycle(self):
        try:
            yield
        finally:
            # 设备收尾事件也需入库；先有界等待上报，再释放设备租约。
            # 网络超时仍保留持久化队列，交给后续运行续传。
            close = getattr(getattr(self, "events", None), "close", None)
            if callable(close):
                close()

    def _run_observation_cycle(self) -> str:
        """只启动、观察和留存现场，不执行任何点击、滑动或业务状态写入。"""

        trace_id = uuid4().hex
        self._cycle_business_date = self.clock.now().astimezone().date()
        self._emit_worker_event(
            trace_id,
            "runtime.observe.started",
            "只读观察开始",
            "开始只读观察应用页面",
            status="started",
        )
        unlock = self.session.unlock()
        if not unlock.succeeded:
            self._emit_worker_event(
                trace_id,
                "runtime.observe.finished",
                "只读观察结束",
                f"设备解锁失败: {unlock.message}",
                level=EventLevel.ERROR,
                status="failed",
            )
            return "failed"

        observed = 0
        issues = 0
        safety = getattr(self.settings, "safety", SafetySettings())
        for app_settings in self.device_settings.apps:
            if not app_settings.enabled:
                continue
            namespace = f"{self.session.descriptor.device_id}:{app_settings.app_id}"
            risk_block = self.state.get(namespace, "runtime:risk_block", None)
            if safety.enabled and risk_block_is_active(risk_block, self.clock.now()):
                self._emit_worker_event(
                    trace_id,
                    "app.risk.blocked",
                    "应用已被风险熔断",
                    f"{app_settings.app_id} 已冻结，本次仅允许只读复核",
                    level=EventLevel.WARNING,
                    status="blocked",
                    app_id=app_settings.app_id,
                    data=risk_block,
                )
                issues += 1
            plugin = self.registry.get(app_settings.app_id)
            if plugin is None:
                issues += 1
                continue
            context = self._create_context(trace_id, app_settings, plugin)
            started = self.session.start_app(plugin.spec.identity)
            if not started.succeeded:
                issues += 1
                continue
            context.timing.wait(float(context.option("launch_wait_seconds", 6.0)))
            try:
                observation = context.actions.observe(
                    include_ui_tree=True,
                    include_screenshot=True,
                )
                if observation is None:
                    issues += 1
                    continue
                artifacts = context.diagnostics.capture(
                    f"{app_settings.app_id}-observe-only",
                    observation,
                    metadata={"mode": "observe_only"},
                )
                context.emit(
                    "app.observe.finished",
                    "应用只读观察完成",
                    "已保存当前页面，不执行任何点击或滑动",
                    status="success",
                    data={
                        "activity": observation.activity.activity_name,
                        "node_count": len(observation.ui_nodes),
                    },
                    artifacts=artifacts,
                )
                observed += 1
                if safety.enabled and safety.risk_detection_enabled:
                    signal = detect_app_risk(observation, self.ocr)
                    if signal is not None:
                        context.block_for_risk(signal)
            except AppRiskDetected:
                issues += 1
            finally:
                self.session.stop_app(plugin.spec.identity)

        locked = self.session.press(SystemKey.SLEEP)
        if not locked.succeeded:
            issues += 1
        status = "success" if not issues else ("partial" if observed else "failed")
        self._emit_worker_event(
            trace_id,
            "runtime.observe.finished",
            "只读观察结束",
            f"只读观察完成：成功 {observed}、问题 {issues}",
            level=EventLevel.INFO if not issues else EventLevel.WARNING,
            status=status,
            data={"app_observed": observed, "issue_count": issues},
        )
        return status

    def _run_cycle(
        self,
        *,
        app_ids: set[str] | None = None,
        task_scope: TaskScope = TaskScope.FULL,
        force: bool = False,
        sequential: bool = False,
    ) -> str:
        trace_id = uuid4().hex
        jobs: list[_AppJob] = []
        try:
            return self._execute_cycle(
                trace_id, jobs, app_ids=app_ids, task_scope=task_scope,
                force=force, sequential=sequential,
            )
        except KeyboardInterrupt:
            # SIGINT 仍向上退出；先在会话与设备租约关闭前执行同一收尾。
            # 不完成中断的 App，也不清空已经落盘的业务提交记录。
            try:
                self._finish_cycle(jobs, trace_id)
            except Exception as error:
                self._emit_worker_event(
                    trace_id, "runtime.cycle.cleanup.failed", "中断收尾失败", str(error),
                    level=EventLevel.ERROR, status="failed",
                )
            self._emit_worker_event(
                trace_id, "runtime.cycle.stopped", "执行轮次已停止",
                "收到中断信号，已结束业务并执行收尾", status="cancelled",
                data={"reason": "keyboard_interrupt"},
            )
            raise

    def _execute_cycle(
        self, trace_id: str, jobs: list[_AppJob], *, app_ids: set[str] | None,
        task_scope: TaskScope, force: bool, sequential: bool,
    ) -> str:
        cycle_started = self.clock.now()
        self._cycle_stopped = False
        self._cycle_business_date = self.clock.now().astimezone().date()
        self._emit_worker_event(
            trace_id,
            "runtime.cycle.started",
            "执行轮次开始",
            "开始新一轮设备任务",
            status="started",
        )
        unlock_result = self.session.unlock()
        if not unlock_result.succeeded:
            message = unlock_result.message or "未知原因"
            self._emit_worker_event(
                trace_id,
                "runtime.cycle.prepare.failed",
                "轮次准备失败",
                f"设备解锁失败，取消本轮任务: {message}",
                level=EventLevel.ERROR,
                status="failed",
            )
            self._emit_worker_event(
                trace_id,
                "runtime.cycle.finished",
                "执行轮次结束",
                "本轮设备任务未开始，设备解锁失败",
                level=EventLevel.ERROR,
                status="failed",
                data={
                    "duration_ms": max(0, int((self.clock.now() - cycle_started).total_seconds() * 1000)),
                    "app_succeeded": 0,
                    "issue_count": 1,
                },
            )
            return "failed"
        self._emit_worker_event(
            trace_id,
            "runtime.cycle.prepare.finished",
            "轮次准备完成",
            "设备已解锁，准备执行应用任务",
            status="success",
        )
        executor = WorkflowExecutor()
        interruption_policy = InterruptionPolicy(
            self.settings.interruptions,
            self.clock,
            self.random,
        )
        issue_count = 0
        successful_app_count = 0
        already_done_app_count = 0
        skipped_app_count = 0
        partial_app_count = 0
        failed_app_count = 0
        step_success_count = 0
        step_already_done_count = 0
        step_skipped_count = 0
        step_partial_count = 0
        step_failed_count = 0
        safety = getattr(self.settings, "safety", SafetySettings())
        for app_settings in self.device_settings.apps:
            if not app_settings.enabled:
                continue
            if app_ids is not None and app_settings.app_id not in app_ids:
                continue
            if app_settings.flow_steps is not None and not any(step.enabled for step in app_settings.flow_steps):
                self._emit_worker_event(
                    trace_id, "app.flow.disabled", "应用流程已停用",
                    f"{app_settings.app_id} 没有启用的业务步骤，跳过本轮",
                    status="skipped", app_id=app_settings.app_id,
                )
                skipped_app_count += 1
                continue
            namespace = f"{self.session.descriptor.device_id}:{app_settings.app_id}"
            risk_block = self.state.get(namespace, "runtime:risk_block", None)
            if safety.enabled and risk_block_is_active(risk_block, self.clock.now()):
                self._emit_worker_event(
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
                issue_count += 1
                failed_app_count += 1
                continue
            run_key = f"safety:{self._cycle_business_date.isoformat()}:run_count"
            run_record = self.state.get(namespace, run_key, {})
            run_count = int(run_record.get("count", 0)) if isinstance(run_record, dict) else 0
            configured_run_limit = int(
                app_settings.options.get("daily_run_limit", safety.daily_run_limit)
            )
            run_limit = min(max(1, configured_run_limit), safety.daily_run_limit)
            if safety.enabled and run_count >= run_limit:
                self._emit_worker_event(
                    trace_id,
                    "app.safety.daily_limit_reached",
                    "应用每日运行上限",
                    f"{app_settings.app_id} 今天已运行 {run_count} 次，跳过本轮",
                    level=EventLevel.WARNING,
                    status="skipped",
                    app_id=app_settings.app_id,
                    data={"run_count": run_count, "run_limit": run_limit},
                )
                issue_count += 1
                skipped_app_count += 1
                continue
            scheduler = getattr(self, "scheduler", None)
            if (
                not force
                and scheduler is not None
                and not scheduler.is_due(app_settings.app_id, app_settings.options)
            ):
                continue
            plugin = self.registry.get(app_settings.app_id)
            if plugin is None:
                self._emit_worker_event(
                    trace_id,
                    "app.plugin.missing",
                    "应用插件缺失",
                    f"没有注册应用插件: {app_settings.app_id}",
                    level=EventLevel.ERROR,
                    status="failed",
                    app_id=app_settings.app_id,
                )
                issue_count += 1
                failed_app_count += 1
                continue
            if task_scope is TaskScope.AD_REWARD:
                app_settings = replace(
                    app_settings,
                    options={**app_settings.options, "execute_ad_probability": 1.0},
                )
            context = self._create_context(trace_id, app_settings, plugin)
            allow_random_interruption = (
                not sequential and bool(context.option("allow_interruptions", True))
            )
            remote_runtime = getattr(self, "remote_runtime", None)
            if remote_runtime is not None or allow_random_interruption:
                context.safe_point_handler = (
                    lambda checkpoint, data, current=context, allow_random=allow_random_interruption:
                    remote_runtime.yield_at_safe_point(
                        current, interruption_policy, checkpoint, data, allow_random=allow_random
                    ) if remote_runtime is not None else interruption_policy.yield_if_requested(checkpoint, data)
                )
            try:
                definition = plugin.build_workflow(context).for_scope(task_scope)
            except ValueError as error:
                context.emit(
                    "app.task.unsupported",
                    "任务类型不支持",
                    str(error),
                    level=EventLevel.WARNING,
                    status="skipped",
                )
                issue_count += 1
                skipped_app_count += 1
                continue
            jobs.append(
                _AppJob(
                    app_settings,
                    plugin,
                    context,
                    executor.create(
                        definition.workflow_id,
                        definition.display_name,
                        definition.steps,
                    ),
                )
            )

        if force and not jobs and not issue_count:
            issue_count += 1
            self._emit_worker_event(
                trace_id,
                "runtime.command.empty",
                "控制任务无法执行",
                "没有找到支持该任务范围的已启用应用",
                level=EventLevel.ERROR,
                status="failed",
            )
        current_index = self._next_pending_index(jobs, -1)
        while current_index is not None:
            job = jobs[current_index]
            context = job.context
            if not job.started:
                job.started = True
                context.start_run_budget()
                if safety.enabled:
                    namespace = context.namespace
                    key = f"safety:{context.business_date.isoformat()}:run_count"
                    record = self.state.get(namespace, key, {})
                    count = int(record.get("count", 0)) if isinstance(record, dict) else 0
                    self.state.set(
                        namespace,
                        key,
                        {"count": count + 1, "last_started_at": self.clock.now().isoformat()},
                    )
                scheduler = getattr(self, "scheduler", None)
                if scheduler is not None:
                    scheduler.mark_started(job.settings.app_id, job.settings.options)
                context.emit(
                    "app.started",
                    "应用任务开始",
                    f"开始执行{job.plugin.spec.display_name}",
                    status="started",
                    data={"business_date": context.business_date.isoformat()},
                )
            elif job.suspended:
                context.resume_run_budget()
                executor.resume(context, job.execution)
                job.suspended = False

            try:
                result = executor.run_next(context, job.execution)
            except WorkflowYield as interruption:
                executor.suspend(context, job.execution, interruption.request)
                job.suspended = True
                context.pause_run_budget()
                current_index = self._handle_interruption(
                    jobs,
                    current_index,
                    interruption.request,
                )
                continue
            except Exception as error:
                context.pause_run_budget()
                if getattr(self.session, "connection_exhausted", False):
                    return self._finish_connection_lost_cycle(
                        trace_id,
                        cycle_started,
                        job.settings.app_id,
                        successful_app_count=successful_app_count,
                        already_done_app_count=already_done_app_count,
                        skipped_app_count=skipped_app_count,
                        failed_app_count=failed_app_count,
                    )
                self._record_unhandled_app_error(job, error)
                issue_count += 1
                failed_app_count += 1
                job.completed = True
                self._finish_app(context, job.plugin.spec.identity)
                current_index = self._rest_before_next_app(jobs, current_index)
                continue

            if getattr(self.session, "connection_exhausted", False):
                context.pause_run_budget()
                return self._finish_connection_lost_cycle(
                    trace_id,
                    cycle_started,
                    job.settings.app_id,
                    successful_app_count=successful_app_count,
                    already_done_app_count=already_done_app_count,
                    skipped_app_count=skipped_app_count,
                    failed_app_count=failed_app_count,
                )

            remote_runtime = getattr(self, "remote_runtime", None)
            pause_request = remote_runtime.pause_request(
                "step.finished",
                {
                    "step_id": result.step_id if result is not None else None,
                    "next_step_id": job.execution.next_step_id,
                },
                context=context,
            ) if remote_runtime is not None else None
            if pause_request is not None:
                if job.execution.done:
                    remote_runtime.wait(remote_runtime.state_from(pause_request), context=context)
                else:
                    executor.suspend(context, job.execution, pause_request)
                    job.suspended = True
                    context.pause_run_budget()
                    current_index = self._handle_interruption(jobs, current_index, pause_request)
                    continue

            if job.execution.done:
                workflow_result = executor.finish(context, job.execution)
                context.pause_run_budget()
                step_success_count += sum(
                    step.status is WorkflowStatus.SUCCESS for step in workflow_result.steps
                )
                step_already_done_count += sum(
                    step.status is WorkflowStatus.ALREADY_DONE for step in workflow_result.steps
                )
                step_skipped_count += sum(
                    step.status is WorkflowStatus.SKIPPED for step in workflow_result.steps
                )
                step_partial_count += sum(
                    step.status is WorkflowStatus.PARTIAL for step in workflow_result.steps
                )
                step_failed_count += sum(
                    step.status not in {
                        WorkflowStatus.SUCCESS,
                        WorkflowStatus.ALREADY_DONE,
                        WorkflowStatus.SKIPPED,
                        WorkflowStatus.PARTIAL,
                    }
                    for step in workflow_result.steps
                )
                context.emit(
                    "app.finished",
                    "应用任务结束",
                    f"{job.plugin.spec.display_name}本轮执行结束",
                    status=workflow_result.status.value,
                    data={
                        "workflow_id": workflow_result.workflow_id,
                        "duration_ms": max(
                            0,
                            int((workflow_result.finished_at - workflow_result.started_at).total_seconds() * 1000),
                        ),
                        "step_total": len(workflow_result.steps),
                        "step_succeeded": sum(
                            step.status in {WorkflowStatus.SUCCESS, WorkflowStatus.ALREADY_DONE}
                            for step in workflow_result.steps
                        ),
                        "step_skipped": sum(
                            step.status is WorkflowStatus.SKIPPED for step in workflow_result.steps
                        ),
                        "step_failed": sum(
                            step.status not in {
                                WorkflowStatus.SUCCESS,
                                WorkflowStatus.ALREADY_DONE,
                                WorkflowStatus.SKIPPED,
                                WorkflowStatus.PARTIAL,
                            }
                            for step in workflow_result.steps
                        ),
                        "step_partial": sum(
                            step.status is WorkflowStatus.PARTIAL for step in workflow_result.steps
                        ),
                    },
                )
                if workflow_result.status in {
                    WorkflowStatus.SUCCESS,
                }:
                    successful_app_count += 1
                elif workflow_result.status is WorkflowStatus.ALREADY_DONE:
                    already_done_app_count += 1
                elif workflow_result.status is WorkflowStatus.SKIPPED:
                    skipped_app_count += 1
                    issue_count += 1
                elif workflow_result.status is WorkflowStatus.PARTIAL:
                    partial_app_count += 1
                    issue_count += 1
                else:
                    failed_app_count += 1
                    issue_count += 1
                job.completed = True
                self._finish_app(context, job.plugin.spec.identity)
                current_index = self._rest_before_next_app(jobs, current_index)
                continue

            definition = job.execution.definition.steps[job.execution.next_index - 1]
            request = None
            if (
                result is not None
                and not sequential
                and definition.allow_interruption_after
                and bool(context.option("allow_interruptions", True))
            ):
                request = interruption_policy.request(
                    "step.finished",
                    {
                        "step_id": result.step_id,
                        "next_step_id": job.execution.next_step_id,
                    },
                )
            if request is not None:
                executor.suspend(context, job.execution, request)
                job.suspended = True
                context.pause_run_budget()
                current_index = self._handle_interruption(jobs, current_index, request)

        if self._cycle_stopped:
            self._emit_worker_event(
                trace_id,
                "runtime.cycle.stopped",
                "执行轮次已停止",
                "设备已在安全点停止所有任务",
                status="cancelled",
            )
            return "cancelled"
        issue_count += self._finish_cycle(jobs, trace_id)
        cycle_status = "success"
        cycle_level = EventLevel.INFO
        if issue_count:
            completed = successful_app_count + already_done_app_count
            cycle_status = "partial" if completed or skipped_app_count or partial_app_count else "failed"
            cycle_level = EventLevel.WARNING if cycle_status == "partial" else EventLevel.ERROR
        completed = successful_app_count + already_done_app_count
        self._emit_worker_event(
            trace_id,
            "runtime.cycle.finished",
            "执行轮次结束",
            (
                f"本轮结束：成功 {successful_app_count}、已完成 {already_done_app_count}、"
                f"跳过 {skipped_app_count}、部分完成 {partial_app_count}、失败 {failed_app_count}；"
                f"步骤成功 {step_success_count}、已完成 {step_already_done_count}、"
                f"跳过 {step_skipped_count}、部分完成 {step_partial_count}、失败 {step_failed_count}"
            ),
            level=cycle_level,
            status=cycle_status,
            data={
                "duration_ms": max(0, int((self.clock.now() - cycle_started).total_seconds() * 1000)),
                "app_succeeded": successful_app_count,
                "app_already_done": already_done_app_count,
                "app_completed": completed,
                "app_skipped": skipped_app_count,
                "app_partial": partial_app_count,
                "app_failed": failed_app_count,
                "step_succeeded": step_success_count,
                "step_already_done": step_already_done_count,
                "step_skipped": step_skipped_count,
                "step_partial": step_partial_count,
                "step_failed": step_failed_count,
                "issue_count": issue_count,
            },
        )
        return cycle_status

    def _finish_connection_lost_cycle(
        self,
        trace_id: str,
        cycle_started,
        app_id: str,
        *,
        successful_app_count: int,
        already_done_app_count: int,
        skipped_app_count: int,
        failed_app_count: int,
    ) -> str:
        self._emit_worker_event(
            trace_id,
            "runtime.cycle.finished",
            "执行轮次结束",
            f"设备连接重试已耗尽，本轮在 {app_id} 处终止",
            level=EventLevel.ERROR,
            status="failed",
            data={
                "duration_ms": max(0, int((self.clock.now() - cycle_started).total_seconds() * 1000)),
                "app_succeeded": successful_app_count,
                "app_already_done": already_done_app_count,
                "app_completed": successful_app_count + already_done_app_count,
                "app_skipped": skipped_app_count,
                "app_failed": failed_app_count + 1,
                "issue_count": 1,
                "failed_app_id": app_id,
                "reason": "device_connection_exhausted",
            },
        )
        return "failed"

    def _finish_cycle(self, jobs: list[_AppJob], trace_id: str) -> int:
        return finish_cycle(self.session, jobs, trace_id, self._emit_worker_event)

    def _create_context(
        self,
        trace_id: str,
        app_settings: AppRunSettings,
        plugin: AppPlugin,
    ) -> AppContext:
        behavior = self.settings.behavior_for(self.device_settings, app_settings)
        timing = BehaviorTiming(behavior, self.clock, self.random)
        diagnostics = DiagnosticsService(self.session, self.artifacts)
        context = AppContext(
            app=plugin.spec.identity,
            settings=app_settings,
            session=self.session,
            timing=timing,
            random_source=self.random,
            state=self.state,
            events=self.events,
            diagnostics=diagnostics,
            diagnostic_failure_threshold=self.settings.diagnostics.consecutive_failure_threshold,
            cycle_id=trace_id,
            app_run_id=uuid4().hex,
            business_date=getattr(self, "_cycle_business_date", None),
            observation_profile=getattr(
                plugin.spec,
                "observation_profile",
                ObservationProfile(),
            ),
            ocr=self.ocr,
            safety=getattr(self.settings, "safety", SafetySettings()),
        )
        context.actions = ActionController(context, self.locator)
        return context

    def _handle_interruption(
        self,
        jobs: list[_AppJob],
        current_index: int,
        request: InterruptionRequest,
    ) -> int | None:
        job = jobs[current_index]
        context = job.context
        if request.kind is InterruptionKind.USER_PAUSE:
            remote_runtime = getattr(self, "remote_runtime", None)
            if remote_runtime is not None:
                remote_runtime.wait(remote_runtime.state_from(request), context=context)
            return current_index
        if request.kind is InterruptionKind.USER_STOP:
            context.actions.press(SystemKey.HOME)
            context.emit(
                "runtime.control.stop.finished",
                "设备任务停止",
                "已在安全点停止当前轮次并返回桌面",
                status="cancelled",
            )
            for candidate in jobs:
                candidate.completed = True
            self._cycle_stopped = True
            remote_runtime = getattr(self, "remote_runtime", None)
            if remote_runtime is not None:
                remote_runtime.report_state("stopped", force=True)
            return None
        candidates = [
            index
            for index, candidate in enumerate(jobs)
            if index != current_index and not candidate.completed
        ]
        if request.kind is InterruptionKind.APP_SWITCH and candidates:
            target_index = self.random.choice(candidates)
            target = jobs[target_index]
            context.emit(
                "runtime.interruption.app_switch",
                "随机切换应用",
                f"暂停{job.plugin.spec.display_name}，切换到{target.plugin.spec.display_name}",
                workflow_id=job.execution.definition.workflow_id,
                step_id=job.execution.next_step_id,
                status="suspended",
                data={
                    "checkpoint": request.checkpoint,
                    "from_app_id": job.plugin.app_id,
                    "to_app_id": target.plugin.app_id,
                    "next_step_id": job.execution.next_step_id,
                },
            )
            return target_index

        wait_seconds = bounded_normal(
            self.random,
            self.settings.interruptions.desktop_wait_seconds_min,
            self.settings.interruptions.desktop_wait_seconds_max,
            center=self.settings.interruptions.desktop_wait_seconds_center,
            stddev=self.settings.interruptions.desktop_wait_seconds_stddev,
        )
        context.emit(
            "runtime.interruption.desktop.started",
            "随机返回桌面",
            f"返回桌面停留约 {wait_seconds:.1f} 秒",
            workflow_id=job.execution.definition.workflow_id,
            step_id=job.execution.next_step_id,
            status="waiting",
            data={
                "checkpoint": request.checkpoint,
                "wait_seconds": round(wait_seconds, 2),
                "next_step_id": job.execution.next_step_id,
            },
        )
        context.actions.press(SystemKey.HOME)
        self.clock.sleep(wait_seconds)
        context.emit(
            "runtime.interruption.desktop.finished",
            "桌面停留结束",
            "桌面随机停留结束，准备恢复任务",
            workflow_id=job.execution.definition.workflow_id,
            step_id=job.execution.next_step_id,
            status="success",
            data={"wait_seconds": round(wait_seconds, 2)},
        )
        return current_index

    @staticmethod
    def _next_pending_index(jobs: list[_AppJob], current_index: int) -> int | None:
        return next_pending_index(jobs, current_index)

    def _record_unhandled_app_error(self, job: _AppJob, error: Exception) -> None:
        record_unhandled_app_error(job, error)

    def _finish_app(self, context: AppContext, app) -> None:
        stop_probability = float(context.option("stop_app_probability", 0.5))
        if context.random.random() >= stop_probability:
            return
        # Cleanup must remain available after an action or runtime budget is exhausted.
        context.session.press(SystemKey.HOME)
        context.timing.operation_delay()
        context.session.stop_app(app)

    def _rest_before_next_app(
        self,
        jobs: list[_AppJob],
        current_index: int,
    ) -> int | None:
        return rest_before_next_app(
            self.clock,
            jobs,
            current_index,
            on_tick=lambda: self._continue_app_rest(jobs),
        )

    def _continue_app_rest(self, jobs: list[_AppJob]) -> bool:
        remote_runtime = getattr(self, "remote_runtime", None)
        if remote_runtime is None:
            return True
        state = remote_runtime.poll_control()
        if state is None or state.desired_state == "running":
            return True
        if state.desired_state == "paused":
            remote_runtime.wait(state)
            state = remote_runtime.poll_control(force=True)
            if state is None or state.desired_state == "running":
                return True
        if state.desired_state == "stopped":
            for job in jobs:
                job.completed = True
            self._cycle_stopped = True
            remote_runtime.report_state("stopped", force=True)
            return False
        return True

    def _emit_worker_event(
        self,
        trace_id: str,
        event_type: str,
        event_name: str,
        message: str,
        *,
        level: EventLevel = EventLevel.INFO,
        status: str | None = None,
        app_id: str | None = None,
        data: Mapping[str, Any] | None = None,
    ) -> None:
        self.events.emit(
            AutomationEvent(
                event_type=event_type,
                event_name=event_name,
                trace_id=trace_id,
                device_id=self.device_settings.descriptor.device_id,
                cycle_id=trace_id,
                level=level,
                status=status,
                message=message,
                app_id=app_id,
                data=data or {},
            )
        )
