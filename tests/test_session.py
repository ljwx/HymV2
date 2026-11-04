import unittest
from unittest.mock import patch
from types import SimpleNamespace

from hym.core.config import RetrySettings
from hym.core.events import InMemoryEventSink
from hym.core.models import ActionResult, ActionStatus, AppIdentity, DeviceDescriptor, Point, ObservationRequest, ObservationResult
from hym.runtime.session import DeviceSession
from hym.testing import FakeClock, FakeDeviceFactory


class DeviceSessionTest(unittest.TestCase):
    def test_permanent_connection_failure_stops_without_backoff_or_later_inputs(self):
        factory = FakeDeviceFactory()
        clock = FakeClock()
        events = InMemoryEventSink()
        session = DeviceSession(DeviceDescriptor('device-1'), factory, events, clock,
                                RetrySettings(connect_attempts=3, connect_backoff_seconds=10))
        session.device.script_action('connect', ActionResult.failure(
            'connect', 'missing device dependency', retryable=False,
        ))
        started = clock.now()
        self.assertFalse(session.connect())
        self.assertTrue(session.connection_exhausted)
        self.assertFalse(session.tap(Point(.5, .5), .1).succeeded)
        self.assertEqual(started, clock.now())
        self.assertEqual(1, len(factory.created))
        self.assertEqual(['connect'], [operation.name for operation in session.device.operations])
        failures = [event for event in events.events if event.event_type == 'device.connect.failed']
        self.assertEqual(1, len(failures))
        self.assertFalse(failures[0].data['retryable'])

    def test_connection_and_reconnection_only_retry_transient_failures(self):
        for reconnect in (False, True):
            for retryable in (False, True):
                with self.subTest(reconnect=reconnect, retryable=retryable):
                    class Factory(FakeDeviceFactory):
                        def create(self, descriptor):
                            device = super().create(descriptor)
                            fail_index = 2 if reconnect else 1
                            if len(self.created) == fail_index:
                                device.script_action('connect', ActionResult.failure(
                                    'connect', 'temporary loss' if retryable else 'setting rejected',
                                    retryable=retryable,
                                ))
                            return device
                    factory = Factory()
                    clock = FakeClock()
                    session = DeviceSession(DeviceDescriptor('device-1'), factory, InMemoryEventSink(),
                                            clock, RetrySettings(connect_attempts=3, reconnect_attempts=3,
                                                                 connect_backoff_seconds=10))
                    if reconnect:
                        self.assertTrue(session.connect())
                    started = clock.now()
                    self.assertEqual(retryable, session.reconnect() if reconnect else session.connect())
                    self.assertEqual(not retryable, session.connection_exhausted)
                    self.assertEqual((2 if reconnect else 1) + int(retryable), len(factory.created))
                    self.assertEqual(10 if retryable else 0, (clock.now() - started).total_seconds())

    def test_cycle_rechecks_volume_after_apps_stop_and_locks_even_if_setting_is_rejected(self):
        from hym.runtime.cycle_support import finish_cycle
        for rejected in (False, True):
            with self.subTest(rejected=rejected):
                events = InMemoryEventSink()
                factory = FakeDeviceFactory()
                session = DeviceSession(DeviceDescriptor('device-1', metadata={'media_volume_max_percent': 25}),
                                        factory, events, FakeClock(), RetrySettings())
                self.assertTrue(session.connect())
                if rejected:
                    session.device.script_action('set_media_volume', ActionResult.failure(
                        'set_media_volume', 'setting ignored', retryable=False,
                    ))
                app = AppIdentity('app', 'com.example', '示例')
                job = SimpleNamespace(plugin=SimpleNamespace(spec=SimpleNamespace(identity=app)))
                cleanup_events = []
                issues = finish_cycle(session, [job], 'cleanup', lambda *args, **kwargs: cleanup_events.append(kwargs))
                self.assertEqual(int(rejected), issues)
                self.assertEqual(['connect', 'stop_app', 'set_media_volume', 'press'],
                                 [operation.name for operation in session.device.operations])
                volume_event = next(event for event in events.events if event.event_type == 'device.volume.checked')
                self.assertEqual('cycle_cleanup', volume_event.data['phase'])
                self.assertEqual('partial' if rejected else 'success', cleanup_events[0]['status'])
                self.assertEqual(1, len(factory.created))

    def test_launch_popup_completion_rechecks_volume_after_delayed_app_initialization(self):
        from hym.apps.catalog import kuaishou_spec
        from hym.apps.daily import DailyTaskSet, DailyWorkflowBuilder
        factory = FakeDeviceFactory()
        events = InMemoryEventSink()
        session = DeviceSession(DeviceDescriptor('device-1', metadata={'media_volume_max_percent': 25}),
                                factory, events, FakeClock(), RetrySettings())
        self.assertTrue(session.connect())
        spec = kuaishou_spec()
        self.assertTrue(session.start_app(spec.identity).succeeded)
        order = []
        def ready(context):
            order.append('app_initialized')
            return 0
        builder = DailyWorkflowBuilder(spec, SimpleNamespace(dismiss_launch=ready), DailyTaskSet())
        original = session.device.set_media_volume
        def check(percent, **kwargs):
            order.append('volume_checked')
            return original(percent, **kwargs)
        with patch.object(session.device, 'set_media_volume', side_effect=check):
            result = builder._dismiss_launch(SimpleNamespace(session=session))
        self.assertTrue(result.status.value == 'success')
        checks = [event for event in events.events if event.event_type == 'device.volume.checked']
        self.assertEqual(['launch_requested', 'launch_settled'], [event.data['phase'] for event in checks])
        self.assertEqual(['app_initialized', 'volume_checked'], order)
        self.assertEqual({'percent': 25, 'only_if_above': True}, factory.created[0].operations[-1].arguments)

    def test_each_successful_launch_limits_volume_without_raising_it(self):
        factory = FakeDeviceFactory()
        events = InMemoryEventSink()
        session = DeviceSession(DeviceDescriptor('device-1', metadata={'media_volume_max_percent': 25}),
                                factory, events, FakeClock(), RetrySettings())
        self.assertTrue(session.connect())
        for _ in range(2):
            self.assertTrue(session.start_app(AppIdentity('app', 'com.example', 'App')).succeeded)
        operations = factory.created[0].operations
        self.assertEqual(['connect', 'start_app', 'set_media_volume', 'start_app', 'set_media_volume'],
                         [op.name for op in operations])
        self.assertEqual({'percent': 25, 'only_if_above': True}, operations[-1].arguments)
        self.assertEqual(2, sum(e.event_type == 'device.volume.checked' for e in events.events))

    def test_failed_launch_does_not_report_volume_checked(self):
        factory = FakeDeviceFactory()
        events = InMemoryEventSink()
        session = DeviceSession(DeviceDescriptor('device-1', metadata={'media_volume_max_percent': 25}),
                                factory, events, FakeClock(), RetrySettings())
        self.assertTrue(session.connect())
        session.device.script_action('start_app', ActionResult.failure('start_app', 'not installed', retryable=False))
        self.assertFalse(session.start_app(AppIdentity('app', 'com.example', 'App')).succeeded)
        self.assertFalse(any(e.event_type == 'device.volume.checked' for e in events.events))

    def test_diagnostic_observation_also_gets_a_finite_default_timeout(self):
        session = DeviceSession(DeviceDescriptor('device-1'), FakeDeviceFactory(),
                                InMemoryEventSink(), FakeClock(), RetrySettings())
        self.assertTrue(session.connect())
        with patch.object(session.device, 'observe', return_value=ObservationResult(ActionStatus.TIMEOUT)) as read:
            session.observe(ObservationRequest())
        self.assertEqual(12, read.call_args.args[0].timeout_seconds)

    def test_unapplied_volume_setting_does_not_reconnect_or_report_launch_success(self):
        factory = FakeDeviceFactory()
        events = InMemoryEventSink()
        session = DeviceSession(DeviceDescriptor('device-1', metadata={'media_volume_max_percent': 25}),
                                factory, events, FakeClock(), RetrySettings())
        self.assertTrue(session.connect())
        session.device.script_action('set_media_volume', ActionResult.failure(
            'set_media_volume', 'setting ignored', retryable=False))
        self.assertFalse(session.start_app(AppIdentity('app', 'com.example', 'App')).succeeded)
        self.assertEqual(1, len(factory.created))
        self.assertFalse(any(e.event_type == 'device.reconnect.started' for e in events.events))
        self.assertFalse(any(e.event_type == 'device.volume.checked' and e.status == 'success'
                             for e in events.events))

    def test_observation_cannot_reconnect_and_get_a_new_budget_after_expiry(self):
        clock = FakeClock()
        factory = FakeDeviceFactory()
        session = DeviceSession(DeviceDescriptor('device-1'), factory, InMemoryEventSink(),
                                clock, RetrySettings())
        self.assertTrue(session.connect())
        def exhausted(request):
            clock.sleep(request.timeout_seconds)
            return ObservationResult(ActionStatus.FAILED, retryable=True)
        with patch.object(session.device, 'observe', side_effect=exhausted) as read:
            result = session.observe(ObservationRequest(timeout_seconds=1))
        self.assertEqual(ActionStatus.TIMEOUT, result.status)
        self.assertEqual(1, read.call_count)
        self.assertEqual(1, len(factory.created))

    def test_failed_input_records_cause_before_reconnect_without_replay(self):
        factory = FakeDeviceFactory()
        events = InMemoryEventSink()
        session = DeviceSession(DeviceDescriptor('device-1'), factory, events,
                                FakeClock(), RetrySettings())
        self.assertTrue(session.connect())
        factory.created[0].script_action('tap', ActionResult.failure('tap', 'input channel closed'))
        self.assertFalse(session.tap(Point(.5, .5), .1).succeeded)
        failures = [e for e in events.events if e.event_type == 'device.action.failed']
        self.assertEqual(1, len(failures))
        self.assertIn('input channel closed', failures[0].message)
        self.assertFalse(any(op.name == 'tap' for op in factory.created[1].operations))

    def test_health_check_is_not_repeated_for_every_action(self):
        factory = FakeDeviceFactory()
        clock = FakeClock()
        session = DeviceSession(
            DeviceDescriptor("device-1"),
            factory,
            InMemoryEventSink(),
            clock,
            RetrySettings(health_check_interval_seconds=60),
        )
        self.assertTrue(session.connect())

        session.tap(Point(0.5, 0.5), 0.1)
        session.tap(Point(0.5, 0.5), 0.1)

        names = [operation.name for operation in factory.created[0].operations]
        self.assertEqual(["connect", "tap", "tap"], names)

    def test_text_input_is_forwarded_without_plaintext_in_fake_record(self):
        factory = FakeDeviceFactory()
        session = DeviceSession(
            DeviceDescriptor("device-1"),
            factory,
            InMemoryEventSink(),
            FakeClock(),
            RetrySettings(health_check_interval_seconds=60),
        )
        self.assertTrue(session.connect())

        result = session.input_text("私密消息")

        self.assertTrue(result.succeeded)
        operation = factory.created[0].operations[-1]
        self.assertEqual("input_text", operation.name)
        self.assertEqual({"text_length": 4}, operation.arguments)

    def test_media_playback_state_is_forwarded(self):
        factory = FakeDeviceFactory()
        session = DeviceSession(
            DeviceDescriptor("device-1"),
            factory,
            InMemoryEventSink(),
            FakeClock(),
            RetrySettings(health_check_interval_seconds=60),
        )
        self.assertTrue(session.connect())
        factory.created[0].media_states["com.example"].append(3)

        self.assertEqual(3, session.media_playback_state("com.example"))
        self.assertEqual(
            {"package_name": "com.example"},
            factory.created[0].operations[-1].arguments,
        )

    def test_exhausted_reconnect_is_not_repeated_by_following_actions(self):
        class DisconnectingFactory(FakeDeviceFactory):
            def create(self, descriptor):
                device = super().create(descriptor)
                if self.created[:-1]:
                    device.script_action(
                        "connect",
                        ActionResult.failure(
                            "connect",
                            "设备未就绪",
                            status=ActionStatus.UNAVAILABLE,
                            retryable=True,
                        ),
                    )
                return device

        factory = DisconnectingFactory()
        clock = FakeClock()
        session = DeviceSession(
            DeviceDescriptor("device-1"),
            factory,
            InMemoryEventSink(),
            clock,
            RetrySettings(
                reconnect_attempts=2,
                connect_backoff_seconds=0,
                health_check_interval_seconds=60,
            ),
        )
        self.assertTrue(session.connect())
        factory.created[0]._connected = False
        clock.sleep(61)

        first = session.tap(Point(0.5, 0.5), 0.1)
        created_after_first = len(factory.created)
        second = session.tap(Point(0.5, 0.5), 0.1)

        self.assertEqual(ActionStatus.UNAVAILABLE, first.status)
        self.assertEqual(ActionStatus.UNAVAILABLE, second.status)
        self.assertTrue(session.connection_exhausted)
        self.assertEqual(created_after_first, len(factory.created))


if __name__ == "__main__":
    unittest.main()
