import unittest

from hym.core.config import AppRunSettings, BehaviorSettings
from hym.core.control import TaskScope
from hym.core.events import InMemoryEventSink
from hym.core.models import AppIdentity, DeviceDescriptor, StepResult, WorkflowStatus
from hym.runtime.behavior import BehaviorTiming
from hym.runtime.context import AppContext
from hym.runtime.interruption import InterruptionKind, InterruptionRequest, WorkflowYield
from hym.runtime.safety import AppRiskKind, AppRiskSignal, SafetyLimitExceeded
from hym.runtime.session import DeviceConnectionLost
from hym.runtime.workflow import StepDefinition, StepOutcome, WorkflowExecutor, _workflow_status
from hym.testing import DeterministicRandom, FakeClock, InMemoryStateStore


class StubSession:
    descriptor = DeviceDescriptor("device-1")


class StubDiagnostics:
    def __init__(self):
        self.calls = []

    def capture(self, name, observation=None, metadata=None):
        self.calls.append((name, metadata))
        return ()


class WorkflowDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.random = DeterministicRandom()
        self.state = InMemoryStateStore()
        self.events = InMemoryEventSink()
        self.diagnostics = StubDiagnostics()
        self.context = AppContext(
            app=AppIdentity("app", "com.example", "示例"),
            settings=AppRunSettings("app"),
            session=StubSession(),
            timing=BehaviorTiming(BehaviorSettings(), self.clock, self.random),
            random_source=self.random,
            state=self.state,
            events=self.events,
            diagnostics=self.diagnostics,
            diagnostic_failure_threshold=3,
        )

    def test_scoped_workflow_does_not_hide_skipped_business_step_behind_setup(self):
        now = self.clock.now()
        results = (
            StepResult("启动", WorkflowStatus.SUCCESS, now, now),
            StepResult("签到", WorkflowStatus.SKIPPED, now, now),
        )
        definitions = (
            StepDefinition(
                "启动",
                "启动",
                lambda _: StepOutcome.success(),
                task_scope=TaskScope.SETUP,
            ),
            StepDefinition(
                "签到",
                "签到",
                lambda _: StepOutcome.success(),
                task_scope=TaskScope.CHECK_IN,
            ),
        )

        self.assertEqual(WorkflowStatus.SKIPPED, _workflow_status(results, definitions))

    def test_safety_stop_during_handler_or_recovery_skips_business_but_runs_cleanup(self):
        for in_recovery in (False, True):
            with self.subTest(in_recovery=in_recovery):
                calls = []

                def stop(_):
                    calls.append("limit")
                    raise SafetyLimitExceeded("点击超限")

                def handler(_):
                    calls.append("handler")
                    return StepOutcome.failure("入口缺失")

                result = WorkflowExecutor().run(self.context, "daily", "任务", (
                    StepDefinition("领取", "领取", handler if in_recovery else stop,
                                   max_attempts=2, recovery=stop, continue_on_failure=True),
                    StepDefinition("余额", "余额", lambda _: calls.append("balance") or StepOutcome.success()),
                    StepDefinition("停止", "停止", lambda _: calls.append("stop") or StepOutcome.success(),
                                   task_scope=TaskScope.CLEANUP),
                ))
                self.assertEqual((["handler"] if in_recovery else []) + ["limit", "stop"], calls)
                self.assertEqual(WorkflowStatus.FATAL, result.status)
                self.assertTrue(result.steps[0].outputs["safety_stop"])
                self.assertEqual(["领取", "停止"], [step.step_id for step in result.steps])

    def test_risk_write_error_does_not_authorize_retry_or_more_business(self):
        calls = []
        save = self.state.set

        def fail_risk_write(namespace, key, value):
            if key == "runtime:risk_block":
                raise OSError("disk full")
            save(namespace, key, value)

        def detect(context):
            calls.append("risk")
            context.block_for_risk(AppRiskSignal(AppRiskKind.CAPTCHA_REQUIRED, "安全验证"))

        self.state.set = fail_risk_write
        result = WorkflowExecutor().run(self.context, "daily", "任务", (
            StepDefinition("启动", "启动", detect, max_attempts=2, continue_on_failure=True),
            StepDefinition("签到", "签到", lambda _: calls.append("claim") or StepOutcome.success()),
        ))
        self.assertEqual(["risk"], calls)
        self.assertEqual(WorkflowStatus.FATAL, result.status)
        self.assertTrue(result.steps[0].outputs["safety_stop"])
        event = next(event for event in self.events.events if event.event_type == "app.risk.detected")
        self.assertEqual("OSError", event.data["persistence_error"])

    def test_runtime_limit_allows_cleanup_but_connection_loss_ends_input(self):
        def lost(_):
            raise DeviceConnectionLost("连接耗尽")

        def cleanup(_):
            calls.append("stop")
            return StepOutcome.success()

        for disconnected in (True, False):
            calls = []
            self.context.start_run_budget()
            if not disconnected:
                self.clock.sleep(self.context.safety.max_runtime_seconds + 1)
            result = WorkflowExecutor().run(self.context, "daily", "任务", (
                StepDefinition("启动", "启动", lost, task_scope=TaskScope.SETUP),
                StepDefinition("余额", "余额", lambda _: StepOutcome.success()),
                StepDefinition("停止", "停止", cleanup, task_scope=TaskScope.CLEANUP),
            ))
            self.assertEqual([] if disconnected else ["stop"], calls)
            self.assertEqual(WorkflowStatus.FATAL, result.status)
            self.assertEqual("启动", result.steps[0].step_id)
            self.assertTrue(result.steps[0].outputs["connection_lost" if disconnected else "safety_stop"])

    def test_successful_business_preserves_setup_or_cleanup_failure(self):
        for scope in (TaskScope.SETUP, TaskScope.CLEANUP):
            boundary = StepDefinition("辅助", "辅助", lambda _: StepOutcome.failure("设备操作失败"),
                                      task_scope=scope)
            business = StepDefinition("签到", "签到", lambda _: StepOutcome.success())
            steps = (boundary, business) if scope is TaskScope.SETUP else (business, boundary)
            result = WorkflowExecutor().run(self.context, "daily", "任务", steps)
            self.assertEqual(WorkflowStatus.PARTIAL, result.status)

    def test_captures_only_after_three_consecutive_failures(self):
        step = StepDefinition("关键步骤", "关键步骤", lambda _: StepOutcome.failure("没有找到入口"))

        for _ in range(2):
            WorkflowExecutor().run(self.context, "daily", "每日任务", [step])
        self.assertEqual([], self.diagnostics.calls)

        WorkflowExecutor().run(self.context, "daily", "每日任务", [step])

        self.assertEqual(1, len(self.diagnostics.calls))
        self.assertEqual(3, self.diagnostics.calls[0][1]["consecutive_failure_count"])

        for _ in range(3):
            WorkflowExecutor().run(self.context, "daily", "每日任务", [step])
        self.assertEqual(1, len(self.diagnostics.calls))

    def test_partial_step_makes_workflow_partial(self):
        step = StepDefinition(
            "广告",
            "广告",
            lambda _: StepOutcome(WorkflowStatus.PARTIAL, "部分完成"),
        )

        result = WorkflowExecutor().run(self.context, "daily", "每日任务", [step])

        self.assertEqual(WorkflowStatus.PARTIAL, result.status)

    def test_success_resets_failure_counter(self):
        failure = StepDefinition("关键步骤", "关键步骤", lambda _: StepOutcome.failure("失败"))
        success = StepDefinition("关键步骤", "关键步骤", lambda _: StepOutcome.success("成功"))
        WorkflowExecutor().run(self.context, "daily", "每日任务", [failure])
        WorkflowExecutor().run(self.context, "daily", "每日任务", [success])
        WorkflowExecutor().run(self.context, "daily", "每日任务", [failure])

        value = self.state.get(self.context.namespace, "failure:daily:关键步骤")
        self.assertEqual(1, value["count"])

    def test_different_failure_reason_starts_a_new_sequence(self):
        first = StepDefinition("关键步骤", "关键步骤", lambda _: StepOutcome.failure("入口缺失"))
        second = StepDefinition("关键步骤", "关键步骤", lambda _: StepOutcome.failure("页面错误"))
        WorkflowExecutor().run(self.context, "daily", "每日任务", [first])
        WorkflowExecutor().run(self.context, "daily", "每日任务", [first])
        WorkflowExecutor().run(self.context, "daily", "每日任务", [second])

        value = self.state.get(self.context.namespace, "failure:daily:关键步骤")
        self.assertEqual(1, value["count"])
        self.assertEqual([], self.diagnostics.calls)

    def test_step_events_include_parent_child_trace_ids(self):
        context = AppContext(
            app=AppIdentity("app", "com.example", "示例"),
            settings=AppRunSettings("app"),
            session=StubSession(),
            timing=BehaviorTiming(BehaviorSettings(), self.clock, self.random),
            random_source=self.random,
            state=self.state,
            events=self.events,
            diagnostics=self.diagnostics,
            cycle_id="cycle-1",
            app_run_id="app-run-1",
        )
        WorkflowExecutor().run(
            context,
            "daily",
            "每日任务",
            [StepDefinition("步骤", "步骤", lambda _: StepOutcome.success("完成"))],
        )

        step_events = [event for event in self.events.events if event.event_type.startswith("step.")]
        self.assertTrue(step_events)
        self.assertTrue(all(event.cycle_id == "cycle-1" for event in step_events))
        self.assertTrue(all(event.app_run_id == "app-run-1" for event in step_events))
        self.assertTrue(all(event.step_run_id for event in step_events))

    def test_safe_pause_keeps_cursor_on_current_step(self):
        calls = 0

        def handler(_):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise WorkflowYield(
                    InterruptionRequest(
                        InterruptionKind.APP_SWITCH,
                        "content.item.finished",
                        {"index": 1},
                    )
                )
            return StepOutcome.success("恢复后完成")

        executor = WorkflowExecutor()
        execution = executor.create(
            "daily",
            "每日任务",
            [StepDefinition("浏览内容", "浏览内容", handler)],
        )

        with self.assertRaises(WorkflowYield) as raised:
            executor.run_next(self.context, execution)

        self.assertEqual(0, execution.next_index)
        self.assertEqual([], execution.results)
        self.assertIsNone(self.context.step_run_id)
        executor.suspend(self.context, execution, raised.exception.request)
        cursor = self.state.get(self.context.namespace, "runtime:workflow_cursor")
        self.assertEqual("suspended", cursor["status"])
        self.assertEqual("浏览内容", cursor["next_step_id"])

        executor.resume(self.context, execution)
        executor.run_next(self.context, execution)
        result = executor.finish(self.context, execution)

        self.assertEqual(WorkflowStatus.SUCCESS, result.status)
        self.assertEqual(2, calls)
        cursor = self.state.get(self.context.namespace, "runtime:workflow_cursor")
        self.assertEqual("completed", cursor["status"])
        self.assertEqual(1, cursor["next_index"])


if __name__ == "__main__":
    unittest.main()
