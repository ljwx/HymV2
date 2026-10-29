import unittest
from contextlib import nullcontext
from types import SimpleNamespace

from hym.core.config import AppRunSettings, BehaviorSettings, InterruptionSettings, SafetySettings
from hym.core.events import InMemoryEventSink
from hym.core.models import ActionResult, AppIdentity, DeviceDescriptor, SystemKey
from hym.runtime.behavior import BehaviorTiming
from hym.runtime.context import AppContext, DailyActionStatus
from hym.runtime.interruption import (
    InterruptionKind,
    InterruptionPolicy,
    InterruptionRequest,
)
from hym.runtime.runner import DeviceWorker, _AppJob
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
    return _AppJob(AppRunSettings(app_id), plugin, context, execution), events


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
            unlock=lambda: operations.append("unlock") or ActionResult.success("unlock")
        )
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

    def test_worker_switches_apps_and_resumes_original_cursor(self):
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
