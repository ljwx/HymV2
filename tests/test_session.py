import unittest

from hym.core.config import RetrySettings
from hym.core.events import InMemoryEventSink
from hym.core.models import ActionResult, ActionStatus, DeviceDescriptor, Point
from hym.runtime.session import DeviceSession
from hym.testing import FakeClock, FakeDeviceFactory


class DeviceSessionTest(unittest.TestCase):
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
