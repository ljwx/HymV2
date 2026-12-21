import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

from hym.core.config import AppRunSettings, BehaviorSettings, InterruptionSettings, SafetySettings
from hym.core.events import InMemoryEventSink
from hym.core.control import TaskScope
from hym.core.models import ActionResult, AppIdentity, DeviceDescriptor, SystemKey
from hym.runtime.behavior import BehaviorTiming
from hym.runtime.context import AppContext, DailyActionStatus
from hym.runtime.interruption import (
    InterruptionKind,
    InterruptionPolicy,
    InterruptionRequest,
)
from hym.runtime.cycle_plan import AppJob
from hym.runtime.runner import DeviceWorker
from hym.runtime.safety import AppRiskKind, AppRiskSignal
from hym.runtime.workflow import StepDefinition, StepOutcome, WorkflowDefinition, WorkflowExecutor
from hym.testing import FakeClock, InMemoryStateStore


class ScriptedRandom:
    def __init__(self, values):
        self.values = list(values)

    def random(self):
        return self.values.pop(0)

    def uniform(self, start, end):
        return (start + end) / 2

    def normalvariate(self, center, stddev):
        return center

    def randint(self, start, end):
        return start

    def choice(self, items):
        return items[0]


class StubActions:
    def __init__(self):
        self.pressed = []

    def press(self, key):
        self.pressed.append(key)
        return True


class StubSession:
    descriptor = DeviceDescriptor("device-1")

    def unlock(self):
        return ActionResult.success("unlock")


class StubDiagnostics:
    def capture(self, name, observation=None, metadata=None):
        return ()


def _job(app_id):
    events = []
    context = SimpleNamespace(
        actions=StubActions(),
        emit=lambda *args, **kwargs: events.append((args, kwargs)),
    )
    plugin = SimpleNamespace(
        app_id=app_id,
        spec=SimpleNamespace(
            display_name=app_id,
            identity=AppIdentity(app_id, f"com.example.{app_id}", app_id),
        ),
    )
    execution = WorkflowExecutor().create("daily", "每日任务", ())
    return AppJob(AppRunSettings(app_id), plugin, context, execution), events


class InterruptionPolicyTest(unittest.TestCase):
    def test_policy_respects_interval_and_cycle_limit(self):
        clock = FakeClock()
        policy = InterruptionPolicy(
            InterruptionSettings(
                enabled=True,
                checkpoint_probability=1,
                desktop_pause_probability=0.5,
                min_interval_seconds=60,
                max_per_cycle=2,
            ),
            clock,
            ScriptedRandom([0.0, 0.9, 0.0, 0.1]),
        )

        first = policy.request("step.finished")
        self.assertEqual(InterruptionKind.APP_SWITCH, first.kind)
        self.assertIsNone(policy.request("step.finished"))

        clock.sleep(60)
        second = policy.request("content.item.finished")
        self.assertEqual(InterruptionKind.DESKTOP_PAUSE, second.kind)
        clock.sleep(60)
        self.assertIsNone(policy.request("step.finished"))

    def test_disabled_policy_never_interrupts(self):
        policy = InterruptionPolicy(
            InterruptionSettings(enabled=False),
            FakeClock(),
            ScriptedRandom([]),
        )

        self.assertIsNone(policy.request("step.finished"))


class InterruptionHandlingTest(unittest.TestCase):
    def _worker(self, *, desktop_min=20, desktop_max=60):
        worker = object.__new__(DeviceWorker)
        worker.clock = FakeClock()
        worker.random = ScriptedRandom([])
        worker.settings = SimpleNamespace(
            interruptions=InterruptionSettings(
                desktop_wait_seconds_min=desktop_min,
                desktop_wait_seconds_center=(desktop_min + desktop_max) / 2,
                desktop_wait_seconds_max=desktop_max,
                desktop_wait_seconds_stddev=max((desktop_max - desktop_min) / 6, 0.001),
            )
        )
        return worker

    def test_app_switch_selects_another_pending_job(self):
        worker = self._worker()
        current, events = _job("kuaishou")
        target, _ = _job("douyin")

        selected = worker._handle_interruption(
            [current, target],
            0,
            InterruptionRequest(InterruptionKind.APP_SWITCH, "step.finished"),
        )

        self.assertEqual(1, selected)
        self.assertEqual("runtime.interruption.app_switch", events[0][0][0])

    def test_app_switch_falls_back_to_desktop_when_no_other_job(self):
        worker = self._worker(desktop_min=30, desktop_max=30)
        current, events = _job("kuaishou")

        selected = worker._handle_interruption(
            [current],
            0,
            InterruptionRequest(InterruptionKind.APP_SWITCH, "content.item.finished"),
        )

        self.assertEqual(0, selected)
        self.assertEqual([SystemKey.HOME], current.context.actions.pressed)
        self.assertEqual([30], worker.clock.sleeps)
        self.assertEqual(
            [
                "runtime.interruption.desktop.started",
                "runtime.interruption.desktop.finished",
            ],
            [event[0][0] for event in events],
        )


class CycleCleanupTest(unittest.TestCase):
    def test_stops_cycle_apps_before_locking_screen(self):
        operations = []
        session = SimpleNamespace(
            stop_app=lambda app: (
                operations.append(("stop_app", app.app_id))
                or ActionResult.success("stop_app")
            ),
            press=lambda key: (
                operations.append(("press", key))
                or ActionResult.success("press")
            ),
        )
        worker = object.__new__(DeviceWorker)
        worker.session = session
        events = []
        worker._emit_worker_event = lambda *args, **kwargs: events.append((args, kwargs))
        first, _ = _job("kuaishou")
        second, _ = _job("douyin")

        issues = worker._finish_cycle([first, second], "cycle-1")

        self.assertEqual(0, issues)
        self.assertEqual(
            [
                ("stop_app", "kuaishou"),
                ("stop_app", "douyin"),
                ("press", SystemKey.SLEEP),
            ],
            operations,
        )
        self.assertEqual("runtime.cycle.cleanup.finished", events[0][0][1])
        self.assertEqual("success", events[0][1]["status"])

    def test_app_rest_can_be_interrupted_by_stop_control(self):
        worker = object.__new__(DeviceWorker)
        worker.clock = FakeClock()
        worker._cycle_stopped = False
        worker.remote_runtime = SimpleNamespace(
            poll_control=lambda **kwargs: SimpleNamespace(desired_state="stopped"),
            report_state=lambda *args, **kwargs: None,
        )
        first, events = _job("kuaishou")
        second, _ = _job("douyin")
        for job in (first, second):
            job.context.timing = BehaviorTiming(
                BehaviorSettings(
                    app_rest_seconds_min=240,
                    app_rest_seconds_center=360,
                    app_rest_seconds_max=480,
                    app_rest_seconds_stddev=40,
                ),
                worker.clock,
                ScriptedRandom([]),
            )

        next_index = worker._rest_before_next_app([first, second], 0)

        self.assertIsNone(next_index)
        self.assertTrue(worker._cycle_stopped)
        self.assertTrue(first.completed)
        self.assertTrue(second.completed)
        self.assertEqual([], worker.clock.sleeps)
        self.assertEqual("runtime.app_rest.interrupted", events[-1][0][0])


class DeviceWorkerSchedulingTest(unittest.TestCase):
    def test_sigint_stops_app_checks_volume_and_locks_before_closing_session(self):
        operations, cycle_events = [], []
        clock, random = FakeClock(), ScriptedRandom([])
        state, events = InMemoryStateStore(), InMemoryEventSink()
        identity = AppIdentity('interrupted', 'com.example.interrupted', '中断测试')
        settings = AppRunSettings(identity.app_id)
        session = SimpleNamespace(
            descriptor=DeviceDescriptor('device-1'),
            connect=lambda: True,
            unlock=lambda: ActionResult.success('unlock'),
            stop_app=lambda app: operations.append(('stop', app.package_name)) or ActionResult.success('stop'),
            check_media_volume=lambda app, **kw: operations.append(('volume', kw['phase'])) or ActionResult.success('volume'),
            press=lambda key: operations.append(('press', key)) or ActionResult.success('press'),
            close=lambda: operations.append(('close', None)),
        )
        context = AppContext(
            app=identity, settings=settings, session=session,
            timing=BehaviorTiming(BehaviorSettings(), clock, random), random_source=random,
            state=state, events=events, diagnostics=StubDiagnostics(),
        )
        context.actions = StubActions()
        def interrupted(ctx):
            ctx.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION)
            raise KeyboardInterrupt
        plugin = SimpleNamespace(
            app_id=identity.app_id, spec=SimpleNamespace(identity=identity, display_name=identity.display_name),
            build_workflow=lambda _: WorkflowDefinition('daily', '中断测试', (
                StepDefinition('提交', '提交', interrupted),
                StepDefinition('后续', '后续', lambda _: self.fail('中断后不能继续任务')),
            )),
        )
        worker = object.__new__(DeviceWorker)
        worker.settings = SimpleNamespace(interruptions=InterruptionSettings(enabled=False), safety=SafetySettings(enabled=False))
        worker.device_settings = SimpleNamespace(apps=(settings,))
        worker.registry = SimpleNamespace(get=lambda _: plugin)
        worker.clock, worker.random, worker.state, worker.session = clock, random, state, session
        worker._pending_risk_blocks = {}
        worker.lease = nullcontext()
        worker._create_context = lambda *args: context
        worker._emit_worker_event = lambda *a, **kw: cycle_events.append((a, kw))
        with self.assertRaises(KeyboardInterrupt):
            worker.run(once=True)
        self.assertEqual([
            ('stop', identity.package_name), ('volume', 'cycle_cleanup'),
            ('press', SystemKey.SLEEP), ('close', None),
        ], operations)
        self.assertEqual(DailyActionStatus.PENDING_CONFIRMATION, context.daily_action_status('check_in'))
        self.assertFalse(any(e.event_type == 'app.finished' for e in events.events))
        self.assertEqual('runtime.cycle.stopped', cycle_events[-1][0][1])
        self.assertEqual('cancelled', cycle_events[-1][1]['status'])

    def test_cycle_unlocks_device_before_running_apps(self):
        operations = []
        worker = object.__new__(DeviceWorker)
        worker.clock = FakeClock()
        worker.random = ScriptedRandom([])
        worker.settings = SimpleNamespace(interruptions=InterruptionSettings(enabled=False))
        worker.device_settings = SimpleNamespace(apps=())
        worker.registry = SimpleNamespace(get=lambda app_id: None)
        worker.session = SimpleNamespace(
            descriptor=DeviceDescriptor("device-1"),
            unlock=lambda: operations.append("unlock") or ActionResult.success("unlock")
        )
        worker.state = InMemoryStateStore()
        worker._pending_risk_blocks = {}
        worker._finish_cycle = lambda jobs, trace_id: operations.append("finish") or 0
        worker._emit_worker_event = lambda *args, **kwargs: None

        status = worker._run_cycle()

        self.assertEqual("success", status)
        self.assertEqual(["unlock", "finish"], operations)

    def test_cycle_stops_immediately_when_unlock_fails(self):
        events = []
        worker = object.__new__(DeviceWorker)
        worker.clock = FakeClock()
        worker.random = ScriptedRandom([])
        worker.settings = SimpleNamespace(interruptions=InterruptionSettings(enabled=False))
        worker.device_settings = SimpleNamespace(apps=())
        worker.registry = SimpleNamespace(get=lambda app_id: None)
        worker.session = SimpleNamespace(
            unlock=lambda: ActionResult.failure("unlock", "screen stayed locked")
        )
        worker._finish_cycle = lambda jobs, trace_id: self.fail("locked cycle must not run cleanup")
        worker._emit_worker_event = lambda *args, **kwargs: events.append((args, kwargs))

        status = worker._run_cycle()

        self.assertEqual("failed", status)
        self.assertEqual("runtime.cycle.prepare.failed", events[-2][0][1])
        self.assertEqual("runtime.cycle.finished", events[-1][0][1])
        self.assertEqual(1, events[-1][1]["data"]["issue_count"])

    def _two_app_worker(self):
        operations = []
        app_settings = (AppRunSettings("a1"), AppRunSettings("a2"))
        plugins = {
            app_id: self._plugin(app_id, operations)
            for app_id in ("a1", "a2")
        }
        clock = FakeClock()
        random_source = ScriptedRandom([0.0, 0.9])
        state = InMemoryStateStore()
        events = InMemoryEventSink()
        contexts = {
            setting.app_id: AppContext(
                app=plugins[setting.app_id].spec.identity,
                settings=setting,
                session=StubSession(),
                timing=BehaviorTiming(BehaviorSettings(), clock, random_source),
                random_source=random_source,
                state=state,
                events=events,
                diagnostics=StubDiagnostics(),
            )
            for setting in app_settings
        }
        for context in contexts.values():
            context.actions = StubActions()
        worker = object.__new__(DeviceWorker)
        worker.settings = SimpleNamespace(
            interruptions=InterruptionSettings(
                enabled=True,
                checkpoint_probability=1,
                desktop_pause_probability=0,
                min_interval_seconds=0,
                max_per_cycle=1,
            )
        )
        worker.device_settings = SimpleNamespace(apps=app_settings)
        worker.registry = SimpleNamespace(get=plugins.get)
        worker.session = StubSession()
        worker.state = state
        worker._pending_risk_blocks = {}
        worker.clock = clock
        worker.random = random_source
        worker._create_context = (
            lambda trace_id, setting, plugin: contexts[setting.app_id]
        )
        worker._finish_app = lambda context, app: None
        worker._finish_cycle = lambda jobs, trace_id: 0
        cycle_events = []
        worker._emit_worker_event = (
            lambda *args, **kwargs: cycle_events.append((args, kwargs))
        )

        return worker, operations, contexts, cycle_events

    def test_risk_on_launch_freezes_only_that_app_and_survives_cycle_summary(self):
        worker, operations, contexts, events = self._two_app_worker()

        def risk(context):
            context.block_for_risk(AppRiskSignal(AppRiskKind.ACTIVITY_BUSY, "操作过于频繁"))

        def record(name):
            def handler(_):
                operations.append(("a1", name))
                return StepOutcome.success()
            return handler

        worker.registry.get("a1").build_workflow = lambda _: WorkflowDefinition("daily", "任务", (
            StepDefinition("弹窗", "弹窗", risk, task_scope=TaskScope.SETUP, max_attempts=2),
            StepDefinition("签到", "签到", record("签到")),
            StepDefinition("停止", "停止", record("停止"), task_scope=TaskScope.CLEANUP),
        ))
        self.assertEqual("partial", worker._run_cycle(sequential=True))
        self.assertEqual([("a1", "停止"), ("a2", "步骤1"), ("a2", "步骤2")], operations)
        summary = events[-1][1]["data"]
        self.assertEqual((1, 1, 1), (summary["app_failed"], summary["step_failed"], summary["issue_count"]))
        self.assertTrue(worker.state.get(contexts["a1"].namespace, "runtime:risk_block"))
        operations.clear()
        self.assertEqual("partial", worker._run_cycle(sequential=True))
        self.assertEqual([("a2", "步骤1"), ("a2", "步骤2")], operations)

    def test_unwritten_risk_survives_cycles_and_is_persisted_before_retry(self):
        worker, operations, contexts, events = self._two_app_worker()
        context = contexts["a1"]
        save = worker.state.set

        def read_risk(current):
            operations.append("risk")
            worker.state.set = fail_writes
            current.block_for_risk(AppRiskSignal(AppRiskKind.CAPTCHA_REQUIRED, "安全验证"))

        def fail_writes(namespace, key, value):
            if namespace == context.namespace:
                raise OSError("disk full")
            save(namespace, key, value)

        worker.registry.get("a1").build_workflow = lambda _: WorkflowDefinition("daily", "任务", (
            StepDefinition("启动", "启动", read_risk, task_scope=TaskScope.SETUP),
            StepDefinition("签到", "签到", lambda _: operations.append("claim") or StepOutcome.success()),
            StepDefinition("停止", "停止", lambda _: operations.append("stop") or StepOutcome.success(),
                           task_scope=TaskScope.CLEANUP),
        ))
        self.assertEqual("partial", worker._run_cycle(sequential=True))
        self.assertEqual(["risk", "stop", ("a2", "步骤1"), ("a2", "步骤2")], operations)
        self.assertEqual(1, events[-1][1]["data"]["step_failed"])
        self.assertIsNone(worker.state.get(context.namespace, "runtime:risk_block"))
        for recovered in (False, True):
            if recovered:
                worker.state.set = save
            operations.clear()
            self.assertEqual("partial", worker._run_cycle(sequential=True, force=True))
            self.assertEqual([("a2", "步骤1"), ("a2", "步骤2")], operations)
        block = worker.state.get(context.namespace, "runtime:risk_block")
        self.assertEqual("captcha_required", block["kind"])
        self.assertNotIn("persistence_error", block)

    def test_stop_after_last_step_never_starts_next_app(self):
        worker, operations, contexts, events = self._two_app_worker()
        worker.remote_runtime = Mock()
        stop = InterruptionRequest(InterruptionKind.USER_STOP, "step.finished", {})
        worker.remote_runtime.pause_request.side_effect = [None, stop, None, None]
        self.assertEqual("cancelled", worker._run_cycle(sequential=True))
        self.assertEqual([("a1", "步骤1"), ("a1", "步骤2")], operations)
        worker.remote_runtime.wait.assert_not_called()
        self.assertEqual("runtime.cycle.stopped", events[-1][0][1])

    def test_connection_loss_retains_earlier_issues_and_completed_steps(self):
        worker, operations, contexts, events = self._two_app_worker()
        worker.device_settings.apps = (AppRunSettings("missing"), *worker.device_settings.apps)
        def disconnect(context, app):
            worker.session.connection_exhausted = True
        worker._finish_app = disconnect
        self.assertEqual("failed", worker._run_cycle(sequential=True))
        data = events[-1][1]["data"]
        self.assertEqual(2, data["issue_count"])
        self.assertEqual(1, data["app_succeeded"])
        self.assertEqual(2, data["app_failed"])
        self.assertEqual(2, data["step_succeeded"])
        self.assertEqual("a2", data["failed_app_id"])
        self.assertEqual([("a1", "步骤1"), ("a1", "步骤2")], operations)

    def test_disconnect_inside_app_preserves_steps_without_marking_app_complete(self):
        worker, operations, contexts, events = self._two_app_worker()
        def first_step(context):
            worker.session.connection_exhausted = True
            return StepOutcome.success("第一步已完成")
        worker.registry.get("a1").build_workflow = lambda _: WorkflowDefinition("daily", "任务", (
            StepDefinition("first", "第一步", first_step),
            StepDefinition("next", "第二步", lambda _: self.fail("断连后禁止继续")),
        ))
        self.assertEqual("failed", worker._run_cycle(sequential=True))
        data = events[-1][1]["data"]
        self.assertEqual(1, data["step_succeeded"])
        self.assertEqual(0, data["app_completed"])
        self.assertEqual(1, data["app_failed"])
        self.assertEqual("a1", data["failed_app_id"])
        self.assertEqual([], operations)

    def test_broken_plugin_isolated_from_other_apps(self):
        worker, operations, contexts, events = self._two_app_worker()
        worker.registry.get("a1").build_workflow = Mock(side_effect=ValueError("broken builder"))
        self.assertEqual("partial", worker._run_cycle(sequential=True))
        self.assertEqual([("a2", "步骤1"), ("a2", "步骤2")], operations)
        self.assertEqual(1, events[-1][1]["data"]["app_failed"])
        self.assertEqual(0, events[-1][1]["data"]["app_skipped"])

    def test_worker_switches_apps_and_resumes_original_cursor(self):
        worker, operations, contexts, cycle_events = self._two_app_worker()
        clock, state = worker.clock, worker.state
        events = contexts["a1"].events
        worker._run_cycle()

        self.assertEqual(
            [("a1", "步骤1"), ("a2", "步骤1"), ("a2", "步骤2"), ("a1", "步骤2")],
            operations,
        )
        self.assertEqual(360.0, sum(clock.sleeps))
        self.assertTrue(all(seconds <= 10.0 for seconds in clock.sleeps))
        rest_events = [
            event.event_type
            for event in events.events
            if event.event_type.startswith("runtime.app_rest.")
        ]
        self.assertEqual(
            ["runtime.app_rest.started", "runtime.app_rest.finished"],
            rest_events,
        )
        for context in contexts.values():
            cursor = state.get(context.namespace, "runtime:workflow_cursor")
            self.assertEqual("completed", cursor["status"])
            self.assertEqual(2, cursor["next_index"])
        self.assertEqual("success", cycle_events[-1][1]["status"])

    @staticmethod
    def _plugin(app_id, operations):
        identity = AppIdentity(app_id, f"com.example.{app_id}", app_id)

        def step(step_id):
            def run(_):
                operations.append((app_id, step_id))
                return StepOutcome.success("完成")

            return StepDefinition(step_id, step_id, run)

        return SimpleNamespace(
            app_id=app_id,
            spec=SimpleNamespace(identity=identity, display_name=app_id),
            build_workflow=lambda context: WorkflowDefinition(
                "daily",
                "每日任务",
                (step("步骤1"), step("步骤2")),
            ),
        )


if __name__ == "__main__":
    unittest.main()
