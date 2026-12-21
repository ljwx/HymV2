from __future__ import annotations

from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import replace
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
from hym.core.models import StepResult, SystemKey
from hym.core.pages import ObservationProfile
from hym.core.ports import DeviceFactoryPort, LocatorPort, RemoteControlPort
from hym.core.randomness import bounded_normal
from hym.locators.hybrid import HybridLocator
from hym.locators.vision import OpenCvTemplateMatcher, create_ocr_engine
from hym.runtime.actions import ActionController
from hym.runtime.behavior import BehaviorTiming
from hym.runtime.context import AppContext
from hym.runtime.control import DeviceControlRuntime, RemoteControlCoordinator
from hym.runtime.cycle_plan import AppJob, CyclePlanner
from hym.runtime.cycle_summary import CycleSummary
from hym.runtime.cycle_support import (
    finish_cycle,
    next_pending_index,
    record_unhandled_app_error,
    rest_before_next_app,
)
from hym.runtime.diagnostics import DiagnosticsService
from hym.runtime.event_setup import create_worker_event_sink
from hym.runtime.interruption import (
    InterruptionKind,
    InterruptionPolicy,
    InterruptionRequest,
    WorkflowYield,
)
from hym.runtime.lease import DeviceBusyError, DeviceLease, safe_id
from hym.runtime.schedule import DailyAppScheduler
from hym.runtime.session import DeviceSession
from hym.runtime.safety import AppRiskDetected, detect_app_risk, risk_block_is_active
from hym.runtime.workflow import WorkflowExecutor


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
    # 同一设备的风险块和提交账本共用一个 JSON 文件，整个读改写过程需要同一把锁。
    try:
        with DeviceLease.for_device(settings.state_dir, device_id):
            state = AtomicJsonStateStore(settings.state_dir / f"{safe_id(device_id)}.json")
            for app_id in sorted(selected):
                state.set(f"{device_id}:{app_id}", "runtime:risk_block", None)
                print(f"已清除风险熔断: {app_id}", flush=True)
    except DeviceBusyError as error:
        print(f"{error}，请在运行器退出后再清除风险熔断", flush=True)
        return 3
    return 0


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
        self._pending_risk_blocks: dict[str, dict] = {}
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
        self.lease = DeviceLease.for_device(settings.state_dir, device.descriptor.device_id)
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

                if self.remote_runtime is not None:
                    self.remote_runtime.serve(
                        session=self.session, run_cycle=self._run_cycle,
                        loop_interval_seconds=self.settings.loop_interval_seconds,
                    )
                    return 0
                while True:
                    if not self.session.connect():
                        return 2
                    try:
                        self._run_cycle()
                    finally:
                        self.session.close()
                    self.clock.sleep(self.settings.loop_interval_seconds)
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
        summary = CycleSummary(self.clock.now())
        self._cycle_stopped = False
        self._cycle_business_date = summary.started_at.astimezone().date()
        self._emit_worker_event(
            trace_id, "runtime.cycle.started", "执行轮次开始", "开始新一轮设备任务", status="started",
        )
        unlock = self.session.unlock()
        if not unlock.succeeded:
            self._emit_worker_event(
                trace_id, "runtime.cycle.prepare.failed", "轮次准备失败",
                f"设备解锁失败，取消本轮任务: {unlock.message or '未知原因'}",
                level=EventLevel.ERROR, status="failed",
            )
            summary.issues += 1
            self._emit_worker_event(
                trace_id, "runtime.cycle.finished", "执行轮次结束", "本轮设备任务未开始，设备解锁失败",
                level=EventLevel.ERROR, status="failed", data=summary.fields(self.clock.now()),
            )
            return "failed"

        jobs: list[AppJob] = []
        try:
            self._emit_worker_event(
                trace_id, "runtime.cycle.prepare.finished", "轮次准备完成",
                "设备已解锁，准备执行应用任务", status="success",
            )
            interruptions = InterruptionPolicy(self.settings.interruptions, self.clock, self.random)
            planner = CyclePlanner(
                device_id=self.session.descriptor.device_id, registry=self.registry,
                state=self.state, clock=self.clock, safety=getattr(self.settings, "safety", SafetySettings()),
                scheduler=getattr(self, "scheduler", None), remote=getattr(self, "remote_runtime", None),
                create_context=self._create_context, emit=self._emit_worker_event,
                pending_risk_blocks=self._pending_risk_blocks,
            )
            jobs = planner.build(
                trace_id, self.device_settings.apps, summary, interruptions,
                app_ids=app_ids, task_scope=task_scope, force=force, sequential=sequential,
            )
            disconnected = self._run_jobs(jobs, summary, interruptions, sequential=sequential)
        except (KeyboardInterrupt, Exception) as error:
            # 保留原始异常与待确认记录，在会话关闭前尽力锁屏。
            try:
                self._finish_cycle(jobs, trace_id)
            except Exception as cleanup_error:
                self._emit_worker_event(
                    trace_id, "runtime.cycle.cleanup.failed", "中断收尾失败", str(cleanup_error),
                    level=EventLevel.ERROR, status="failed",
                )
            if isinstance(error, KeyboardInterrupt):
                self._emit_worker_event(
                    trace_id, "runtime.cycle.stopped", "执行轮次已停止",
                    "收到中断信号，已结束业务并执行收尾", status="cancelled",
                    data={"reason": "keyboard_interrupt"},
                )
            raise

        if disconnected is not None:
            summary.fail_app()
            self._emit_worker_event(
                trace_id, "runtime.cycle.finished", "执行轮次结束",
                f"设备连接重试已耗尽，本轮在 {disconnected} 处终止",
                level=EventLevel.ERROR, status="failed",
                data={**summary.fields(self.clock.now()), "failed_app_id": disconnected,
                      "reason": "device_connection_exhausted"},
            )
            return "failed"
        if self._cycle_stopped:
            self._emit_worker_event(
                trace_id, "runtime.cycle.stopped", "执行轮次已停止",
                "设备已在安全点停止所有任务", status="cancelled",
            )
            return "cancelled"
        summary.issues += self._finish_cycle(jobs, trace_id)
        status, level = summary.outcome()
        self._emit_worker_event(
            trace_id, "runtime.cycle.finished", "执行轮次结束",
            f"本轮结束：{summary.apps.describe()}；步骤{summary.steps.describe()}",
            level=level, status=status, data=summary.fields(self.clock.now()),
        )
        return status

    def _run_jobs(
        self, jobs: list[AppJob], summary: CycleSummary, interruptions: InterruptionPolicy,
        *, sequential: bool,
    ) -> str | None:
        """推进工作流至完成或停止。连接耗尽时返回中断处的应用 ID。"""
        executor = WorkflowExecutor()
        index = next_pending_index(jobs, -1)
        while index is not None:
            job = jobs[index]
            context = job.context
            if getattr(self.session, "connection_exhausted", False):
                return job.settings.app_id
            request = None
            try:
                if not job.started:
                    job.start(getattr(self.settings, "safety", SafetySettings()), getattr(self, "scheduler", None))
                elif job.suspended:
                    context.resume_run_budget()
                    executor.resume(context, job.execution)
                    job.suspended = False
                result = executor.run_next(context, job.execution)
            except WorkflowYield as interruption:
                request = interruption.request
            except Exception as error:
                context.pause_run_budget()
                if getattr(self.session, "connection_exhausted", False):
                    return job.settings.app_id
                record_unhandled_app_error(job, error)
                summary.fail_app()
                job.completed = True
            else:
                # 已返回的步骤立即计数，即使稍后断连或该工作流被挂起。
                if result is not None:
                    summary.steps.record(result.status)
                if getattr(self.session, "connection_exhausted", False) or (
                    result is not None and result.outputs.get("connection_lost")
                ):
                    context.pause_run_budget()
                    return job.settings.app_id
                request = self._step_interruption(job, result, interruptions, sequential)
                if job.execution.done:
                    workflow = executor.finish(context, job.execution)
                    context.pause_run_budget()
                    context.emit(
                        "app.finished", "应用任务结束", f"{job.plugin.spec.display_name}本轮执行结束",
                        status=workflow.status.value, data=summary.record_workflow(workflow),
                    )
                    job.completed = True

            if job.completed:
                if request is not None:
                    self._handle_interruption(jobs, index, request)
                    if self._cycle_stopped:
                        break
                self._finish_app(context, job.plugin.spec.identity)
                index = self._rest_before_next_app(jobs, index)
            elif request is not None:
                executor.suspend(context, job.execution, request)
                job.suspended = True
                context.pause_run_budget()
                index = self._handle_interruption(jobs, index, request)
        return None

    def _step_interruption(
        self, job: AppJob, result: StepResult | None, policy: InterruptionPolicy, sequential: bool,
    ) -> InterruptionRequest | None:
        execution = job.execution
        if execution.stopped and not execution.done:
            return None
        data = {"step_id": result.step_id if result else None, "next_step_id": execution.next_step_id}
        remote = getattr(self, "remote_runtime", None)
        if remote is not None:
            request = remote.pause_request("step.finished", data, context=job.context)
            if request is not None:
                return request
        if execution.done or result is None or sequential:
            return None
        step = execution.definition.steps[execution.next_index - 1]
        if step.allow_interruption_after and job.context.option("allow_interruptions", True):
            return policy.request("step.finished", data)
        return None

    def _finish_cycle(self, jobs: list[AppJob], trace_id: str) -> int:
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
        jobs: list[AppJob],
        current_index: int,
        request: InterruptionRequest,
    ) -> int | None:
        job = jobs[current_index]
        context = job.context
        if request.kind is InterruptionKind.USER_PAUSE:
            remote_runtime = getattr(self, "remote_runtime", None)
            if remote_runtime is not None:
                reason = remote_runtime.wait(remote_runtime.state_from(request), context=context)
                if reason == "stopped":
                    self._stop_jobs(jobs)
                    return None
            return current_index
        if request.kind is InterruptionKind.USER_STOP:
            context.actions.press(SystemKey.HOME)
            context.emit(
                "runtime.control.stop.finished",
                "设备任务停止",
                "已在安全点停止当前轮次并返回桌面",
                status="cancelled",
            )
            self._stop_jobs(jobs)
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
        jobs: list[AppJob],
        current_index: int,
    ) -> int | None:
        return rest_before_next_app(
            self.clock,
            jobs,
            current_index,
            on_tick=lambda: self._continue_app_rest(jobs),
        )

    def _continue_app_rest(self, jobs: list[AppJob]) -> bool:
        remote_runtime = getattr(self, "remote_runtime", None)
        if remote_runtime is None:
            return True
        state = remote_runtime.poll_control()
        if state is None or state.desired_state == "running":
            return True
        if state.desired_state == "paused":
            if remote_runtime.wait(state) == "stopped":
                self._stop_jobs(jobs)
                return False
            state = remote_runtime.poll_control(force=True)
            if state is None or state.desired_state == "running":
                return True
        if state.desired_state == "stopped":
            self._stop_jobs(jobs)
            return False
        return True

    def _stop_jobs(self, jobs: list[AppJob]) -> None:
        for job in jobs:
            job.completed = True
        self._cycle_stopped = True
        if self.remote_runtime is not None:
            self.remote_runtime.report_state("stopped", force=True)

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
