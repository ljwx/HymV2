import unittest
import sys
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock, patch


def test_poco_http_timeout_degrades_once_and_restores_the_client():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from time import monotonic
    from hrpc.transport.http import HttpTransport

    requests_seen = []
    release = threading.Event()
    class SlowHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests_seen.append(True)
            release.wait(1)
            self.close_connection = True
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), SlowHandler)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
    thread.start()
    try:
        manager = StubManager()
        client = SimpleNamespace(_timeout=15, put_response=lambda value: None)
        transport = HttpTransport(f'http://127.0.0.1:{server.server_port}', client)
        client.transport = transport
        manager.poco.agent.client = client
        manager.poco.dump = lambda: client.transport.send({'id': 'tree'})
        adapter = AirtestPocoDeviceAdapter(
            DeviceDescriptor('device-1', metadata={'poco_tree_timeout_seconds': .05}), manager=manager,
        )
        def adb_read(argv, **kwargs):
            return SimpleNamespace(stdout=manager.dev.activity_output if 'shell' in argv else b'png')
        with patch('hym.adapters.airtest_poco.subprocess.run', side_effect=adb_read), patch(
            'hym.adapters.airtest_poco._decode_png_frame', return_value=ImageFrame(1, 1, b'\0\0\0'),
        ):
            started = monotonic()
            result = adapter.observe(ObservationRequest(include_ui_tree=True, timeout_seconds=.5))
            elapsed = monotonic() - started
        assert result.succeeded and result.observation.screenshot is not None
        assert not result.observation.ui_nodes
        assert requests_seen == [True]
        assert elapsed < .5
        assert client.transport is transport and client._timeout == 15
        assert not any(call[0] == 'snapshot' for call in manager.dev.calls)
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=1)


def test_expired_adb_observation_is_not_retried_or_reported_as_empty_success():
    import subprocess
    manager = StubManager()
    adapter = AirtestPocoDeviceAdapter(DeviceDescriptor('device-1'), manager=manager)
    with patch('hym.adapters.airtest_poco.subprocess.run',
               side_effect=subprocess.TimeoutExpired('adb', .01)) as run:
        result = adapter.observe(ObservationRequest(include_screenshot=True, timeout_seconds=.01))
    assert result.status is ActionStatus.TIMEOUT
    assert not result.retryable and result.observation is None
    assert run.call_count == 1


def test_empty_visual_failure_retains_foreground_and_screenshot_cause_without_faking_a_page():
    manager = StubManager()
    adapter = AirtestPocoDeviceAdapter(DeviceDescriptor('device-1'), manager=manager)
    from hym.core.models import ActivityInfo
    activity = ActivityInfo('com.example', 'com.example.PlayerActivity')
    with patch.object(adapter, '_read_activity', return_value=activity), patch.object(
        adapter, '_dump_application_tree', return_value=[],
    ), patch.object(adapter, '_capture_screenshot', side_effect=ValueError('screencap returned zero bytes')):
        result = adapter.observe(ObservationRequest(include_ui_tree=True, include_screenshot=True,
                                                   timeout_seconds=2))
    assert result.status is ActionStatus.UNAVAILABLE and not result.retryable
    assert result.observation is None
    assert result.metadata['package_name'] == 'com.example'
    assert result.metadata['activity'] == activity.activity_name
    assert any('screencap returned zero bytes' in warning for warning in result.metadata['warnings'])
    assert not any(call[0] in {'keyevent', 'touch', 'swipe', 'disconnect'} for call in manager.dev.calls)

from hym.adapters.airtest_connection import create_airtest_connection
from hym.adapters.airtest_poco import AirtestPocoDeviceAdapter, _decode_png_frame
from hym.core.models import (
    ActionStatus,
    ActivityInfo,
    AppIdentity,
    DeviceDescriptor,
    HealthState,
    ImageFrame,
    ObservationRequest,
    Point,
    SwipeGesture,
    SystemKey,
    UiTreeSource,
)


def test_connect_missing_dependency_is_permanent_but_transport_failure_remains_retryable():
    for error in (ModuleNotFoundError("No module named 'airtest'"), RuntimeError('device offline')):
        factory = Mock(side_effect=error)
        adapter = AirtestPocoDeviceAdapter(DeviceDescriptor('device-1'), manager_factory=factory)
        with patch.object(adapter, '_prepare_poco_restart'):
            result = adapter.connect()
        assert not result.succeeded
        assert result.retryable == (not isinstance(error, ImportError))
        assert str(error) in result.message
        factory.assert_called_once()


class StubImage:
    shape = (20, 10, 3)

    def tobytes(self):
        return b"\x00" * 600


class StubDev:
    def __init__(self):
        self.calls = []
        self.current_volume = 4
        self.apply_direct_volume_set = True
        self.screen_off_timeout = "30000"
        self.touch_disable_mode = "1"
        self.activity_output = (
            "topResumedActivity=ActivityRecord{123456 u0 "
            "com.example/com.example.RealActivity t123}"
        )
        self.media_session_output = ""

    def touch(self, position, duration):
        self.calls.append(("touch", position, duration))

    def swipe(self, start, end, duration):
        self.calls.append(("swipe", start, end, duration))

    def keyevent(self, key):
        self.calls.append(("keyevent", key))
        if key == "VOLUME_UP":
            self.current_volume = min(15, self.current_volume + 1)
        elif key == "VOLUME_DOWN":
            self.current_volume = max(0, self.current_volume - 1)

    def text(self, value, enter=False):
        self.calls.append(("text", value, enter))

    def snapshot(self, max_size=None):
        self.calls.append(("snapshot", max_size))
        return StubImage()

    def wake(self):
        self.calls.append(("wake",))

    def is_locked(self):
        self.calls.append(("is_locked",))
        return False

    def is_screenon(self):
        self.calls.append(("is_screenon",))
        return True

    def unlock(self):
        self.calls.append(("unlock",))

    def shell(self, command):
        self.calls.append(("shell", command))
        if command == "cmd media_session volume --stream 3 --get":
            return f"volume is {self.current_volume} in range [0..15]"
        if command == "dumpsys media_session":
            return self.media_session_output
        if command.startswith("cmd media_session volume --stream 3 --set "):
            if self.apply_direct_volume_set:
                self.current_volume = int(command.rsplit(" ", 1)[-1])
            return ""
        if command == "settings get system screen_off_timeout":
            return self.screen_off_timeout
        if command == "settings get system touch_disable_mode":
            return self.touch_disable_mode
        if command.startswith("settings put system touch_disable_mode "):
            self.touch_disable_mode = command.rsplit(" ", 1)[-1]
            return ""
        if command.startswith("settings put system screen_off_timeout "):
            self.screen_off_timeout = command.rsplit(" ", 1)[-1]
            return ""
        if command == "settings delete system screen_off_timeout":
            self.screen_off_timeout = "null"
            return ""
        if command.startswith("uiautomator dump"):
            return """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0"><node text="任务中心" resource-id="com.example:id/task"
class="android.widget.TextView" content-desc="" clickable="false" enabled="true"
selected="false" bounds="[100,200][900,400]" /></hierarchy>"""
        return self.activity_output

    def disconnect(self):
        self.calls.append(("disconnect",))


class StubPoco:
    class Agent:
        def __init__(self):
            self.stopped = False

        def stop_running(self):
            self.stopped = True

    def __init__(self):
        self.agent = self.Agent()

    def dump(self):
        return {
            "name": "root",
            "payload": {"type": "Root", "pos": [0.5, 0.5], "size": [1, 1], "visible": True},
            "children": [
                {
                    "name": "com.example:id/task",
                    "payload": {
                        "name": "com.example:id/task",
                        "resourceId": b"com.example:id/task",
                        "type": "android.widget.TextView",
                        "text": "任务中心",
                        "pos": [0.5, 0.8],
                        "size": [0.4, 0.1],
                        "clickable": False,
                        "touchable": True,
                        "visible": True,
                    },
                }
            ],
        }


class BrokenPoco:
    def dump(self):
        raise RuntimeError("测试树失败")


class FlakyPoco:
    def __init__(self):
        self.attempts = 0
        self.healthy = StubPoco()

    def dump(self):
        self.attempts += 1
        if self.attempts == 1:
            raise RuntimeError("节点已失效")
        return self.healthy.dump()


class StubManager:
    device_ready = True

    def __init__(self):
        self.dev = StubDev()
        self.poco = StubPoco()
        self.started = []
        self.stopped = []
        self.top_activity = ("com.example", "MainActivity")

    def get_screen_size(self):
        return 1000, 2000

    def get_top_activity(self):
        return self.top_activity

    def start_app(self, package_name):
        self.started.append(package_name)

    def stop_app(self, package_name):
        self.stopped.append(package_name)

    def swipe_up_unlock(self):
        self.started.append("swipe_up_unlock")


class AirtestPocoDeviceAdapterTest(unittest.TestCase):
    def setUp(self):
        self.manager = StubManager()
        self.adapter = AirtestPocoDeviceAdapter(
            DeviceDescriptor("device-1", connection="serial-1"),
            manager=self.manager,
        )
        self.app = AppIdentity("app-1", "com.example", "示例")

    def test_disabled_application_tree_does_not_create_poco_monitor(self):
        android = Mock(return_value=self.manager.dev)
        with patch.dict(sys.modules, {"airtest.core.android": SimpleNamespace(Android=android)}):
            manager = create_airtest_connection(DeviceDescriptor(
                "device-1", connection="serial-1", metadata={"poco_tree_read_attempts": 0},
            ))

        self.assertIsNone(manager.poco)
        self.assertIs(self.manager.dev, manager.dev)
        self.assertTrue(manager.device_ready)
        android.assert_called_once_with(serialno="serial-1", cap_method="ADBCAP")

    def test_poco_connection_owns_binding_without_legacy_device_or_implicit_unlock(self):
        from airtest.core.helper import G
        device, poco = Mock(), Mock()
        previous = G._DEVICE
        modules = {
            "airtest.core.android": SimpleNamespace(Android=Mock(return_value=device)),
            "poco.drivers.android.uiautomation": SimpleNamespace(AndroidUiautomationPoco=poco),
            "device.DeviceManager": None,
        }
        with patch.dict(sys.modules, modules):
            connection = create_airtest_connection(DeviceDescriptor("device"))
            try:
                self.assertIs(G.DEVICE, device)
                poco.assert_called_once_with(device=device, use_airtest_input=True, screenshot_each_action=False)
                device.unlock.assert_not_called()
                device.swipe.assert_not_called()
            finally:
                connection.disconnect()
            self.assertIs(G._DEVICE, previous)
            device.disconnect.assert_called_once()

    def test_failed_poco_setup_releases_airtest_and_restores_binding(self):
        from airtest.core.helper import G
        device = Mock()
        previous = G._DEVICE
        with patch.dict(sys.modules, {
            "airtest.core.android": SimpleNamespace(Android=Mock(return_value=device)),
            "poco.drivers.android.uiautomation": SimpleNamespace(
                AndroidUiautomationPoco=Mock(side_effect=RuntimeError("Poco failed")),
            ),
        }), self.assertRaisesRegex(RuntimeError, "Poco failed"):
            create_airtest_connection(DeviceDescriptor("device"))
        self.assertIs(G._DEVICE, previous)
        device.disconnect.assert_called_once()

    def test_translates_normalized_touch_and_swipe_to_pixels(self):
        self.adapter.tap(Point(0.25, 0.5), duration_seconds=0.2)
        self.adapter.swipe(SwipeGesture(Point(0.5, 0.8), Point(0.5, 0.2), 0.3))

        self.assertEqual(("touch", (250, 1000), 0.2), self.manager.dev.calls[0])
        self.assertEqual(("swipe", (500, 1600), (500, 400), 0.3), self.manager.dev.calls[1])

    def test_passes_package_name_when_stopping_app(self):
        result = self.adapter.stop_app(self.app)

        self.assertTrue(result.succeeded)
        self.assertEqual(["com.example"], self.manager.stopped)

    def test_input_uses_logical_resolution_instead_of_poco_physical_size(self):
        self.manager.dev.get_current_resolution = lambda: (720, 1440)
        self.adapter.tap(Point(.7, .96), .1)
        self.adapter.swipe(SwipeGesture(Point(.5, .8), Point(.5, .2), .3))
        self.assertEqual(("touch", (504, 1382), .1), self.manager.dev.calls[0])
        self.assertEqual(("swipe", (360, 1152), (360, 288), .3), self.manager.dev.calls[1])

    def test_device_side_tap_keeps_short_and_long_contact_durations(self):
        self.manager.dev.get_current_resolution = lambda: (720, 1440)
        adapter = AirtestPocoDeviceAdapter(
            DeviceDescriptor("wireless-device", metadata={"tap_backend": "adb"}), manager=self.manager,
        )
        for duration, milliseconds in ((.09, 90), (1.2, 1200)):
            with self.subTest(duration=duration):
                self.manager.dev.calls.clear()
                result = adapter.tap(Point(.7, .96), duration)
                self.assertTrue(result.succeeded)
                self.assertEqual([("shell", f"input swipe 504 1382 504 1382 {milliseconds}")],
                                 self.manager.dev.calls)

    def test_failed_system_tap_does_not_fall_back_and_repeat_submission(self):
        self.manager.dev.shell = Mock(side_effect=RuntimeError("input acknowledgement lost"))
        adapter = AirtestPocoDeviceAdapter(
            DeviceDescriptor("wireless-device", metadata={"tap_backend": "adb"}), manager=self.manager,
        )
        result = adapter.tap(Point(.5, .5), .09)
        self.assertFalse(result.succeeded)
        self.manager.dev.shell.assert_called_once()
        self.assertFalse(any(call[0] == "touch" for call in self.manager.dev.calls))

    def test_device_can_use_system_swipe_with_logical_coordinates(self):
        self.manager.dev.get_current_resolution = lambda: (720, 1440)
        adapter = AirtestPocoDeviceAdapter(
            DeviceDescriptor("slow-device", metadata={"swipe_backend": "adb"}), manager=self.manager,
        )
        result = adapter.swipe(SwipeGesture(Point(.5, .8), Point(.5, .2), .354))
        self.assertTrue(result.succeeded)
        self.assertEqual([("shell", "input swipe 360 1152 360 288 354")], self.manager.dev.calls)

    def test_reads_package_media_playback_state(self):
        self.manager.dev.media_session_output = """
          package=com.other
          state=PlaybackState {state=2, position=10}
          package=com.example
          state=PlaybackState {state=3, position=20}
        """

        self.assertEqual(3, self.adapter.media_playback_state("com.example"))
        self.assertIsNone(self.adapter.media_playback_state("com.missing"))

    def test_observation_contains_neutral_ui_nodes_and_frame(self):
        result = self.adapter.observe(ObservationRequest(include_ui_tree=True, include_screenshot=True))

        self.assertTrue(result.succeeded)
        observation = result.observation
        self.assertEqual("com.example", observation.activity.package_name)
        self.assertEqual("com.example.RealActivity", observation.activity.activity_name)
        self.assertEqual("com.example:id/task", observation.ui_nodes[1].resource_id)
        self.assertEqual("任务中心", observation.ui_nodes[1].text)
        self.assertFalse(observation.ui_nodes[1].clickable)
        self.assertEqual("BGR", observation.screenshot.pixel_format)
        self.assertEqual(10, observation.screenshot.width)

    @patch("hym.adapters.airtest_poco._decode_png_frame")
    @patch("hym.adapters.airtest_poco.subprocess.run")
    def test_screenshot_can_use_bounded_adb_subprocess(self, run_mock, decode_mock):
        run_mock.return_value.stdout = b"png"
        decode_mock.return_value = ImageFrame(1, 1, b"\x00\x00\x00")
        adapter = AirtestPocoDeviceAdapter(
            DeviceDescriptor(
                "device-1",
                connection="serial-1",
                metadata={
                    "screenshot_via_adb_subprocess": True,
                    "screenshot_timeout_seconds": 7.0,
                },
            ),
            manager=self.manager,
        )

        result = adapter.observe(
            ObservationRequest(include_ui_tree=False, include_screenshot=True)
        )

        self.assertTrue(result.succeeded)
        run_mock.assert_called_once_with(
            ["adb", "-s", "serial-1", "exec-out", "screencap", "-p"],
            check=True,
            capture_output=True,
            timeout=7.0,
        )
        decode_mock.assert_called_once_with(b"png")

    @patch("hym.adapters.airtest_poco.subprocess.run")
    def test_healthy_airtest_screenshot_never_calls_fallback(self, run_mock):
        result = self.adapter.observe(ObservationRequest(include_ui_tree=False, include_screenshot=True))
        self.assertIsNotNone(result.observation.screenshot)
        run_mock.assert_not_called()

    @patch("hym.adapters.airtest_poco._decode_png_frame")
    @patch("hym.adapters.airtest_poco.subprocess.run")
    def test_file_screenshot_uses_current_frame_and_cleans_both_temporary_files(self, run_mock, decode_mock):
        from pathlib import Path

        paths = []
        def capture(command, **kwargs):
            if "pull" in command:
                paths.append(Path(command[-1]))
                paths[-1].write_bytes(b"current-frame")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        run_mock.side_effect = capture
        frame = ImageFrame(1, 1, b"\x00\x00\x00")
        decode_mock.return_value = frame
        adapter = AirtestPocoDeviceAdapter(
            DeviceDescriptor("device-1", connection="serial-1", metadata={
                "screenshot_via_adb_subprocess": True, "adb_screenshot_transport": "file",
            }), manager=self.manager,
        )

        result = adapter.observe(ObservationRequest(include_ui_tree=False, include_screenshot=True))

        self.assertIs(result.observation.screenshot, frame)
        decode_mock.assert_called_once_with(b"current-frame")
        self.assertFalse(paths[0].exists())
        commands = [call.args[0] for call in run_mock.call_args_list]
        remote = commands[0][-1]
        self.assertTrue(remote.startswith("/data/local/tmp/hym-screenshot-"))
        self.assertEqual(["adb", "-s", "serial-1", "shell", "rm", "-f", remote], commands[-1])
        self.assertFalse(any("exec-out" in command for command in commands))
        self.assertEqual([("shell", "dumpsys activity activities")], self.manager.dev.calls)

    @patch("hym.adapters.airtest_poco.monotonic")
    @patch("hym.adapters.airtest_poco.subprocess.run")
    def test_file_screenshot_timeout_keeps_one_budget_and_still_cleans_up(self, run_mock, clock_mock):
        clock = [100.0]
        clock_mock.side_effect = lambda: clock[0]
        def capture(command, **kwargs):
            if "screencap" in command:
                clock[0] += 2
            elif "pull" in command:
                self.assertAlmostEqual(4.5, kwargs["timeout"])
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        run_mock.side_effect = capture

        with self.assertRaises(subprocess.TimeoutExpired):
            self.adapter._capture_screenshot_file("serial-1", 7, None)

        self.assertEqual(3, run_mock.call_count)
        self.assertEqual(["shell", "rm", "-f"], run_mock.call_args.args[0][3:6])
        self.assertEqual([], self.manager.dev.calls)

    @patch("hym.adapters.airtest_poco.subprocess.run")
    def test_file_screenshot_cannot_reuse_an_empty_or_missing_capture(self, run_mock):
        from pathlib import Path

        def capture(command, **kwargs):
            if "pull" in command:
                Path(command[-1]).touch()
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        run_mock.side_effect = capture
        with self.assertRaisesRegex(RuntimeError, "空数据"):
            self.adapter._capture_screenshot_file("serial-1", 7, None)
        self.assertEqual(["shell", "rm", "-f"], run_mock.call_args.args[0][3:6])

    @patch("hym.adapters.airtest_poco.subprocess.run")
    def test_empty_adb_frame_keeps_command_stderr_without_retrying_or_reconnecting(self, run_mock):
        run_mock.return_value = SimpleNamespace(stdout=b"", stderr=b"captureScreen failed: -22", returncode=0)
        with patch.object(self.adapter, '_read_activity', return_value=ActivityInfo('com.example', 'Player')):
            result = self.adapter.observe(ObservationRequest(
                include_ui_tree=False, include_screenshot=True, timeout_seconds=2,
            ))
        self.assertEqual(ActionStatus.UNAVAILABLE, result.status)
        self.assertFalse(result.retryable)
        self.assertIsNone(result.observation)
        warning = result.metadata['warnings'][0]
        self.assertIn('stdout=0 bytes', warning)
        self.assertIn('exit=0', warning)
        self.assertIn('captureScreen failed: -22', warning)
        self.assertEqual(1, run_mock.call_count)
        self.assertEqual([], self.manager.dev.calls)

    def test_adb_screenshot_respects_requested_size_without_upscaling(self):
        try:
            import cv2
            import numpy as np
        except ImportError:
            self.skipTest('需要截图解码依赖')
        _, png = cv2.imencode('.png', np.zeros((20, 10, 3), dtype=np.uint8))
        frame = _decode_png_frame(png.tobytes(), max_size=8)
        self.assertEqual((4, 8), (frame.width, frame.height))
        frame = _decode_png_frame(png.tobytes(), max_size=40)
        self.assertEqual((10, 20), (frame.width, frame.height))

    @patch("hym.adapters.airtest_poco._decode_png_frame")
    @patch("hym.adapters.airtest_poco.subprocess.run")
    def test_broken_or_empty_airtest_screenshot_recovers_without_input_or_reconnect(self, run_mock, decode_mock):
        run_mock.return_value.stdout = b"png"
        frame = ImageFrame(1, 1, b"\x00\x00\x00")
        decode_mock.return_value = frame
        for failure in (RuntimeError("stdout[b''] stderr[b'']"), None):
            with self.subTest(failure=failure):
                self.manager.dev.snapshot = Mock(side_effect=failure) if failure else Mock(return_value=None)
                self.adapter._airtest_screenshot_unavailable_until = 0
                run_mock.reset_mock()
                result = self.adapter.observe(ObservationRequest(include_ui_tree=False, include_screenshot=True))
                self.assertIs(result.observation.screenshot, frame)
                self.assertEqual([], result.observation.metadata['warnings'])
                self.assertEqual(10.0, run_mock.call_args.kwargs['timeout'])
                self.assertEqual(['adb', '-s', 'serial-1', 'exec-out', 'screencap', '-p'],
                                 run_mock.call_args.args[0])
                self.assertFalse(self.manager.poco.agent.stopped)
                self.assertFalse(any(c[0] in {'keyevent', 'touch', 'swipe', 'disconnect'} for c in self.manager.dev.calls))

    @patch("hym.adapters.airtest_poco.subprocess.run", side_effect=RuntimeError('ADB 超时'))
    def test_both_screenshot_channels_failing_keep_tree_and_both_causes(self, run_mock):
        self.manager.dev.snapshot = Mock(side_effect=RuntimeError('Airtest 空数据'))
        result = self.adapter.observe(ObservationRequest(include_ui_tree=True, include_screenshot=True))
        self.assertTrue(result.succeeded)
        self.assertIsNone(result.observation.screenshot)
        self.assertTrue(result.observation.ui_nodes)
        self.assertIn('Airtest 空数据', result.observation.metadata['warnings'][0])
        self.assertIn('ADB 超时', result.observation.metadata['warnings'][0])

    @patch("hym.adapters.airtest_poco.monotonic", return_value=100)
    @patch("hym.adapters.airtest_poco._decode_png_frame", return_value=ImageFrame(1, 1, b'\x00\x00\x00'))
    @patch("hym.adapters.airtest_poco.subprocess.run")
    def test_bad_screenshot_channel_cools_down_and_can_recover(self, run_mock, decode_mock, now_mock):
        self.manager.dev.snapshot = Mock(side_effect=[RuntimeError('空数据'), StubImage()])
        request = ObservationRequest(include_ui_tree=False, include_screenshot=True)
        self.assertIsNotNone(self.adapter.observe(request).observation.screenshot)
        self.assertIsNotNone(self.adapter.observe(request).observation.screenshot)
        self.assertEqual(1, self.manager.dev.snapshot.call_count)
        self.assertEqual(2, run_mock.call_count)
        now_mock.return_value = 161
        self.assertIsNotNone(self.adapter.observe(request).observation.screenshot)
        self.assertEqual(2, self.manager.dev.snapshot.call_count)
        self.assertEqual(2, run_mock.call_count)

    def test_auto_tree_failure_falls_back_to_system_tree(self):
        self.manager.poco = BrokenPoco()

        result = self.adapter.observe(ObservationRequest(include_ui_tree=True))

        self.assertTrue(result.succeeded)
        self.assertIn("任务中心", [node.text for node in result.observation.ui_nodes])
        self.assertEqual("system", result.observation.metadata["ui_tree_source"])
        self.assertIn("已回退系统树", result.observation.metadata["warnings"][0])

    @patch("hym.adapters.airtest_poco.monotonic", return_value=100.0)
    def test_slow_application_tree_keeps_result_then_uses_screenshot_until_recovery(self, now):
        original = self.adapter._dump_application_tree
        def slow_tree():
            now.return_value += 7.8
            return original()
        self.adapter._dump_application_tree = Mock(side_effect=slow_tree)
        request = ObservationRequest(include_screenshot=False, ui_tree_source=UiTreeSource.APPLICATION)

        first = self.adapter.observe(request).observation
        self.assertTrue(first.ui_nodes)
        self.assertEqual(7.8, first.metadata['phase_seconds']['ui_tree'])
        self.assertIsNone(first.screenshot)
        second = self.adapter.observe(request).observation
        self.assertEqual((), second.ui_nodes)
        self.assertIsNotNone(second.screenshot)
        self.assertFalse(second.metadata['ui_tree_available'])
        self.assertEqual(1, self.adapter._dump_application_tree.call_count)
        self.assertIn('慢响应冷却', second.metadata['warnings'][0])

        # 用户进入不同 Activity 时不沿用前一页面的退避；系统树请求也不受影响。
        self.manager.dev.activity_output = self.manager.dev.activity_output.replace('RealActivity', 'OtherActivity')
        self.adapter._dump_application_tree.side_effect = original
        other = self.adapter.observe(request).observation
        self.assertTrue(other.ui_nodes)
        self.assertIsNone(other.screenshot)
        self.manager.dev.activity_output = self.manager.dev.activity_output.replace('OtherActivity', 'RealActivity')
        system = self.adapter.observe(ObservationRequest(ui_tree_source=UiTreeSource.SYSTEM)).observation
        self.assertTrue(system.ui_nodes)
        self.assertEqual('system', system.metadata['ui_tree_source'])
        now.return_value = 170
        recovered = self.adapter.observe(request).observation
        self.assertTrue(recovered.ui_nodes)
        self.assertIsNone(recovered.screenshot)
        self.assertEqual(3, self.adapter._dump_application_tree.call_count)
        self.assertFalse(self.adapter._poco_disabled)
        self.assertFalse(any(call[0] in {'touch', 'keyevent'} for call in self.manager.dev.calls))

    def test_application_tree_failure_does_not_start_system_uiautomator(self):
        self.manager.poco = BrokenPoco()

        result = self.adapter.observe(
            ObservationRequest(
                include_ui_tree=True,
                ui_tree_source=UiTreeSource.APPLICATION,
            )
        )

        self.assertFalse(result.succeeded)
        self.assertTrue(result.retryable)
        self.assertIn("测试树失败", result.message)
        self.assertFalse(
            any(
                call[0] == "shell" and str(call[1]).startswith("uiautomator dump")
                for call in self.manager.dev.calls
            )
        )

    def test_application_tree_failure_can_fallback_for_unstable_device(self):
        self.manager.poco = BrokenPoco()
        adapter = AirtestPocoDeviceAdapter(
            DeviceDescriptor(
                "device-1",
                connection="serial-1",
                metadata={"system_ui_tree_fallback_on_poco_failure": True},
            ),
            manager=self.manager,
        )

        result = adapter.observe(
            ObservationRequest(
                include_ui_tree=True,
                ui_tree_source=UiTreeSource.APPLICATION,
            )
        )

        self.assertTrue(result.succeeded)
        self.assertEqual("system", result.observation.metadata["ui_tree_source"])
        self.assertIn("已回退系统树", result.observation.metadata["warnings"][0])
        self.assertTrue(
            any(
                call[0] == "shell" and str(call[1]).startswith("uiautomator dump")
                for call in self.manager.dev.calls
            )
        )
        self.assertIn(
            ("shell", "am force-stop com.netease.open.pocoservice"),
            self.manager.dev.calls,
        )

    def test_application_tree_failure_can_degrade_to_screenshot_without_system_tree(self):
        self.manager.poco = BrokenPoco()
        adapter = AirtestPocoDeviceAdapter(
            DeviceDescriptor(
                "device-1",
                connection="serial-1",
                metadata={
                    "system_ui_tree_fallback_on_poco_failure": True,
                    "skip_system_ui_tree_after_poco_failure": True,
                    "allow_partial_observation_on_ui_tree_failure": True,
                },
            ),
            manager=self.manager,
        )

        result = adapter.observe(
            ObservationRequest(
                include_ui_tree=True,
                include_screenshot=False,
                ui_tree_source=UiTreeSource.APPLICATION,
            )
        )

        self.assertTrue(result.succeeded)
        self.assertEqual((), result.observation.ui_nodes)
        self.assertIsNotNone(result.observation.screenshot)
        self.assertFalse(result.observation.metadata["ui_tree_available"])
        self.assertIn("截图降级观察", result.observation.metadata["warnings"][0])
        self.assertFalse(
            any(
                call[0] == "shell" and str(call[1]).startswith("uiautomator dump")
                for call in self.manager.dev.calls
            )
        )

    @patch("hym.adapters.airtest_poco.sleep")
    def test_application_tree_retries_transient_poco_failure(self, sleep_mock):
        self.manager.poco = FlakyPoco()

        result = self.adapter.observe(
            ObservationRequest(
                include_ui_tree=True,
                ui_tree_source=UiTreeSource.APPLICATION,
            )
        )

        self.assertTrue(result.succeeded)
        self.assertEqual(2, self.manager.poco.attempts)
        sleep_mock.assert_called_once()
        self.assertFalse(
            any(
                call[0] == "shell" and str(call[1]).startswith("uiautomator dump")
                for call in self.manager.dev.calls
            )
        )

    @patch("hym.adapters.airtest_poco.sleep")
    def test_unstable_device_can_fallback_after_one_failed_tree_read(self, sleep_mock):
        self.manager.poco = FlakyPoco()
        adapter = AirtestPocoDeviceAdapter(
            DeviceDescriptor('device-1', metadata={
                'poco_tree_read_attempts': 1,
                'allow_partial_observation_on_ui_tree_failure': True,
            }), manager=self.manager,
        )
        result = adapter.observe(ObservationRequest(ui_tree_source=UiTreeSource.APPLICATION))
        self.assertTrue(result.succeeded)
        self.assertEqual(1, self.manager.poco.attempts)
        self.assertIsNotNone(result.observation.screenshot)
        sleep_mock.assert_not_called()

    def test_known_unavailable_application_tree_can_be_skipped_without_rpc(self):
        self.manager.poco = FlakyPoco()
        adapter = AirtestPocoDeviceAdapter(
            DeviceDescriptor('device-1', metadata={
                'poco_tree_read_attempts': 0,
                'system_ui_tree_fallback_on_poco_failure': True,
                'skip_system_ui_tree_after_poco_failure': True,
                'allow_partial_observation_on_ui_tree_failure': True,
            }), manager=self.manager,
        )
        for _ in range(2):
            result = adapter.observe(ObservationRequest(ui_tree_source=UiTreeSource.APPLICATION))
            self.assertTrue(result.succeeded)
            self.assertIsNotNone(result.observation.screenshot)
            self.assertFalse(result.observation.metadata['ui_tree_available'])
        self.assertEqual(0, self.manager.poco.attempts)

    def test_poco_service_activity_falls_back_to_real_foreground_app(self):
        self.manager.dev.activity_output = (
            "topResumedActivity=ActivityRecord{123456 u0 "
            "com.netease.open.pocoservice/.TestActivity t123}"
        )

        result = self.adapter.observe(ObservationRequest(include_ui_tree=False))

        self.assertTrue(result.succeeded)
        self.assertEqual("com.example", result.observation.activity.package_name)
        self.assertEqual("MainActivity", result.observation.activity.activity_name)

    def test_poco_service_activity_uses_recently_started_app_when_fallback_is_transient(self):
        self.adapter.start_app(self.app)
        self.manager.dev.activity_output = (
            "topResumedActivity=ActivityRecord{123456 u0 "
            "com.netease.open.pocoservice/.TestActivity t123}"
        )
        self.manager.top_activity = ("com.netease.open.pocoservice", "TestActivity")

        result = self.adapter.observe(ObservationRequest(include_ui_tree=False))

        self.assertTrue(result.succeeded)
        self.assertEqual("com.example", result.observation.activity.package_name)

    def test_system_key_is_mapped_without_exposing_airtest(self):
        self.adapter.press(SystemKey.SLEEP)

        self.assertEqual(("keyevent", "SLEEP"), self.manager.dev.calls[-1])

    def test_text_input_supports_chinese_without_pressing_enter(self):
        result = self.adapter.input_text("最近怎么样")

        self.assertTrue(result.succeeded)
        self.assertEqual(("text", "最近怎么样", False), self.manager.dev.calls[-1])

    def test_sets_media_volume_using_device_range(self):
        result = self.adapter.set_media_volume(60)

        self.assertTrue(result.succeeded)
        self.assertIn(("shell", "cmd media_session volume --stream 3 --set 9"), self.manager.dev.calls)
        self.assertNotIn(("keyevent", "VOLUME_UP"), self.manager.dev.calls)

    def test_volume_ceiling_rounds_down_and_keeps_muted_device_muted(self):
        self.manager.dev.current_volume = 10
        result = self.adapter.set_media_volume(25, only_if_above=True)
        self.assertTrue(result.succeeded)
        self.assertEqual(3, self.manager.dev.current_volume)
        self.assertEqual(10, result.data["before_level"])
        self.manager.dev.current_volume = 0
        self.manager.dev.calls.clear()
        result = self.adapter.set_media_volume(25, only_if_above=True)
        self.assertTrue(result.succeeded)
        self.assertEqual(0, self.manager.dev.current_volume)
        self.assertFalse(any("--set" in str(call) or "keyevent" in call for call in self.manager.dev.calls))

    def test_legacy_volume_command_is_used_for_read_write_and_following_checks(self):
        original = self.manager.dev.shell
        commands = []
        def legacy(command):
            commands.append(command)
            if command.startswith("cmd media_session volume"):
                return "No shell command implementation."
            return original(command.replace("media volume", "cmd media_session volume"))
        self.manager.dev.shell = legacy
        self.manager.dev.current_volume = 10
        self.assertTrue(self.adapter.set_media_volume(25, only_if_above=True).succeeded)
        self.assertEqual(3, self.manager.dev.current_volume)
        self.assertIn("media volume --stream 3 --set 3", commands)
        commands.clear()
        self.assertTrue(self.adapter.set_media_volume(25, only_if_above=True).succeeded)
        self.assertEqual(["media volume --stream 3 --get"], commands)

    @patch('hym.adapters.airtest_poco.sleep')
    def test_delayed_volume_update_waits_without_pressing_extra_keys(self, wait):
        with patch('hym.adapters.airtest_poco._read_media_volume', side_effect=[
            (4, 0, 15), (4, 0, 15), (3, 0, 15),
        ]):
            self.manager.dev._hym_media_volume_command = 'cmd media_session volume'
            result = self.adapter.set_media_volume(25, only_if_above=True)
        self.assertTrue(result.succeeded)
        self.assertEqual(3, result.data['actual_level'])
        wait.assert_called_once_with(.15)
        self.assertFalse(any(call[0] == 'keyevent' for call in self.manager.dev.calls))

    @patch('hym.adapters.airtest_poco.sleep')
    def test_ignored_volume_setting_is_bounded_and_does_not_require_reconnection(self, wait):
        self.manager.dev._hym_media_volume_command = 'cmd media_session volume'
        with patch('hym.adapters.airtest_poco._read_media_volume', return_value=(4, 0, 15)) as read:
            result = self.adapter.set_media_volume(25, only_if_above=True)
        self.assertFalse(result.succeeded)
        self.assertFalse(result.retryable)
        self.assertEqual(4, result.data['actual_level'])
        self.assertEqual(9, read.call_count)
        self.assertEqual(6, wait.call_count)
        self.assertEqual(1, self.manager.dev.calls.count(('keyevent', 'VOLUME_DOWN')))

    def test_volume_ceiling_accepts_a_concurrent_lower_volume_without_raising_it(self):
        self.manager.dev._hym_media_volume_command = 'cmd media_session volume'
        with patch('hym.adapters.airtest_poco._read_media_volume', side_effect=[(4, 0, 15), (0, 0, 15)]):
            result = self.adapter.set_media_volume(25, only_if_above=True)
        self.assertTrue(result.succeeded)
        self.assertEqual(0, result.data['actual_level'])
        self.assertFalse(any(call[0] == 'keyevent' for call in self.manager.dev.calls))

    def test_falls_back_to_volume_keys_when_direct_set_is_ignored(self):
        self.manager.dev.apply_direct_volume_set = False

        result = self.adapter.set_media_volume(60)

        self.assertTrue(result.succeeded)
        self.assertEqual(9, self.manager.dev.current_volume)
        self.assertEqual(5, self.manager.dev.calls.count(("keyevent", "VOLUME_UP")))

    def test_sets_screen_brightness_as_percent(self):
        result = self.adapter.set_screen_brightness(40)

        self.assertTrue(result.succeeded)
        self.assertIn(("shell", "settings put system screen_brightness_mode 0"), self.manager.dev.calls)
        self.assertIn(("shell", "settings put system screen_brightness 102"), self.manager.dev.calls)

    def test_disconnect_releases_airtest_helpers_without_stopping_adb(self):
        agent = self.manager.poco.agent

        result = self.adapter.disconnect()

        self.assertTrue(result.succeeded)
        self.assertTrue(agent.stopped)
        self.assertIn(("disconnect",), self.manager.dev.calls)
        self.assertIn(
            ("shell", "pkill -f '[r]otationwatcher.jar' || true"),
            self.manager.dev.calls,
        )
        self.assertIn(
            ("shell", "pkill -f '[m]axpresent.jar' || true"),
            self.manager.dev.calls,
        )
        self.assertIn(
            ("shell", "am force-stop com.netease.open.pocoservice"),
            self.manager.dev.calls,
        )

    def test_disconnect_accepts_partially_initialized_manager(self):
        adapter = AirtestPocoDeviceAdapter(
            DeviceDescriptor("device-1", connection="serial-1"),
            manager=SimpleNamespace(device_ready=False),
        )

        result = adapter.disconnect()

        self.assertTrue(result.succeeded)

    def test_disconnect_cleans_helpers_when_airtest_teardown_fails(self):
        def fail_disconnect():
            self.manager.dev.calls.append(("disconnect",))
            raise RuntimeError("截图通道退出失败")

        self.manager.dev.disconnect = fail_disconnect

        result = self.adapter.disconnect()

        self.assertFalse(result.succeeded)
        self.assertFalse(result.retryable)
        self.assertIn("释放 Airtest 通道", result.message)
        self.assertIn(
            ("shell", "am force-stop com.netease.open.pocoservice"),
            self.manager.dev.calls,
        )

    def test_ui_tree_failure_is_retryable_so_session_can_reconnect(self):
        self.manager.poco = BrokenPoco()

        def fail_tree(command):
            if command.startswith("uiautomator dump"):
                raise RuntimeError("系统树失败")
            return StubDev.shell(self.manager.dev, command)

        self.manager.dev.shell = fail_tree
        with patch("hym.adapters.airtest_poco.subprocess.run", side_effect=RuntimeError("ADB树失败")):
            result = self.adapter.observe(ObservationRequest(include_ui_tree=True))

        self.assertFalse(result.succeeded)
        self.assertTrue(result.retryable)

    def test_connect_keeps_screen_awake_and_disconnect_restores_timeout(self):
        connected = self.adapter.connect()

        self.assertTrue(connected.succeeded)
        self.assertEqual("2147483647", self.manager.dev.screen_off_timeout)
        self.assertIn(("keyevent", "WAKEUP"), self.manager.dev.calls)

        disconnected = self.adapter.disconnect()

        self.assertTrue(disconnected.succeeded)
        self.assertEqual("30000", self.manager.dev.screen_off_timeout)

    def test_connect_stops_background_restart_but_keeps_native_tree_available(self):
        thread = Mock()
        thread.is_alive.return_value = False
        self.manager.poco._keep_running_thread = thread

        connected = self.adapter.connect()
        observed = self.adapter.observe(ObservationRequest(include_ui_tree=True))

        self.assertTrue(connected.succeeded)
        thread.stop.assert_called_once_with()
        thread.join.assert_called_once_with(timeout=3.0)
        self.assertFalse(self.manager.poco.agent.stopped)
        self.assertTrue(observed.succeeded)
        self.assertTrue(any(node.text == "任务中心" for node in observed.observation.ui_nodes))

    def test_connect_cleans_up_when_background_restart_has_not_stopped(self):
        thread = Mock()
        thread.is_alive.return_value = True
        self.manager.poco._keep_running_thread = thread

        result = self.adapter.connect()

        self.assertFalse(result.succeeded)
        self.assertIn("后台重启尚未停止", result.message)
        self.assertTrue(self.manager.poco.agent.stopped)
        self.assertIn(("disconnect",), self.manager.dev.calls)
        self.assertNotIn(("keyevent", "WAKEUP"), self.manager.dev.calls)
        self.assertIsNone(self.adapter._manager)

    @patch("hym.adapters.airtest_poco.sleep")
    def test_unlock_dismisses_emui_proximity_overlay_with_bounded_swipes(self, sleep_mock):
        shell = self.manager.dev.shell
        windows = iter(["Emui:ProximityWnd", "Emui:ProximityWnd", "正常应用窗口"])
        self.manager.dev.shell = Mock(side_effect=lambda command: (
            next(windows) if command == "dumpsys window windows" else shell(command)
        ))

        result = self.adapter.unlock()

        self.assertTrue(result.succeeded)
        swipe = ("shell", "input swipe 500 1850 830 1850 450")
        self.assertEqual(2, self.manager.dev.calls.count(swipe))
        self.assertEqual(2, sleep_mock.call_count)

    @patch("hym.adapters.airtest_poco.sleep")
    def test_proximity_overlay_that_does_not_exit_cannot_report_unlock_success(self, sleep_mock):
        self.manager.dev.activity_output = "mCurrentFocus=Window{123 u0 Emui:ProximityWnd}"

        result = self.adapter.unlock()

        self.assertFalse(result.succeeded)
        self.assertFalse(result.retryable)
        self.assertIn("防误触层仍未退出", result.message)
        self.assertEqual(2, self.manager.dev.calls.count(("shell", "input swipe 500 1850 830 1850 450")))
        self.assertEqual(2, sleep_mock.call_count)

    def test_unlocked_device_does_not_read_poco_screen_size(self):
        self.manager.get_screen_size = lambda: self.fail("不应触发已失效的 Poco 通道")

        self.assertTrue(self.adapter.unlock().succeeded)

    def test_proximity_suppression_is_opt_in_and_restores_original_setting(self):
        for previous in ("1", "0", "null"):
            with self.subTest(previous=previous):
                self.manager.dev.touch_disable_mode = previous
                adapter = AirtestPocoDeviceAdapter(DeviceDescriptor("device-1", metadata={
                    "suppress_emui_proximity_during_run": True,
                }), manager=self.manager)
                wake_modes = []
                keyevent = self.manager.dev.keyevent
                self.manager.dev.keyevent = lambda key: (
                    wake_modes.append(self.manager.dev.touch_disable_mode) if key == "WAKEUP" else None,
                    keyevent(key),
                )
                self.assertTrue(adapter.connect().succeeded)
                self.assertEqual(["0" if previous == "1" else previous], wake_modes)
                self.assertEqual("0" if previous == "1" else previous, self.manager.dev.touch_disable_mode)
                self.assertTrue(adapter.disconnect().succeeded)
                self.assertEqual(previous, self.manager.dev.touch_disable_mode)
                self.manager.dev.keyevent = keyevent

        self.manager.dev.calls.clear()
        self.assertTrue(self.adapter.connect().succeeded)
        self.assertFalse(any("touch_disable_mode" in str(call) for call in self.manager.dev.calls))

    def test_connect_failure_restores_proximity_setting_before_releasing_channels(self):
        shell = self.manager.dev.shell
        reads = iter(["1", "1", "1"])
        self.manager.dev.shell = Mock(side_effect=lambda command: (
            next(reads) if command == "settings get system touch_disable_mode" else shell(command)
        ))
        adapter = AirtestPocoDeviceAdapter(DeviceDescriptor("device-1", metadata={
            "suppress_emui_proximity_during_run": True,
        }), manager=self.manager)

        result = adapter.connect()

        self.assertFalse(result.succeeded)
        self.assertIn("关闭系统防误触未生效", result.message)
        self.assertEqual("1", self.manager.dev.touch_disable_mode)
        self.assertEqual("30000", self.manager.dev.screen_off_timeout)
        self.assertIsNone(adapter._manager)

    def test_connection_and_unlock_do_not_install_helper_for_a_locked_device(self):
        # Airtest wake/unlock 可能因非安全锁屏未立即消失而安装 Yosemite；
        # 不依赖辅助 APK，初始化也不能让解锁留在安装等待中。
        self.manager.dev.wake = Mock(side_effect=AssertionError("would install Yosemite"))
        self.manager.dev.unlock = Mock(side_effect=AssertionError("would use helper"))
        self.manager.dev.is_locked = Mock(side_effect=[True, False])

        self.assertTrue(self.adapter.connect().succeeded)
        self.assertTrue(self.adapter.unlock().succeeded)

        self.manager.dev.wake.assert_not_called()
        self.manager.dev.unlock.assert_not_called()
        self.assertEqual(2, self.manager.dev.calls.count(("keyevent", "WAKEUP")))
        self.assertIn(("shell", "wm dismiss-keyguard"), self.manager.dev.calls)
        self.assertEqual(["swipe_up_unlock"], self.manager.started)

    @patch("hym.adapters.airtest_poco.sleep")
    def test_unlock_retries_if_slow_device_falls_asleep_during_unlock(self, sleep_mock):
        self.manager.dev.is_screenon = Mock(side_effect=[False, True])
        self.manager.dev.is_locked = Mock(side_effect=[True, True, False])

        result = self.adapter.unlock()

        self.assertTrue(result.succeeded)
        self.assertEqual(2, self.manager.dev.calls.count(("keyevent", "WAKEUP")))
        self.assertEqual(["swipe_up_unlock"] * 2, self.manager.started)
        sleep_mock.assert_called_once_with(.3)

    @patch("hym.adapters.airtest_poco.sleep")
    def test_unlock_does_not_report_success_when_device_stays_locked(self, sleep_mock):
        self.manager.dev.is_locked = Mock(return_value=True)
        self.manager.dev.wake = Mock(side_effect=AssertionError("would install Yosemite"))
        self.manager.dev.unlock = Mock(side_effect=AssertionError("would use helper"))

        result = self.adapter.unlock()

        self.assertFalse(result.succeeded)
        self.assertFalse(result.retryable)
        self.assertIn("仍处于息屏或锁屏", result.message)
        self.assertEqual(2, self.manager.dev.calls.count(("keyevent", "WAKEUP")))
        self.manager.dev.wake.assert_not_called()
        self.manager.dev.unlock.assert_not_called()

    def test_health_check_uses_input_resolution_when_poco_is_unavailable(self):
        original_shell = self.manager.dev.shell
        self.manager.dev.shell = lambda command: (
            "hym_health" if command == "echo hym_health" else original_shell(command)
        )
        self.manager.dev.get_current_resolution = lambda: (720, 1440)
        self.manager.get_screen_size = lambda: self.fail("不应触发已失效的 Poco 通道")

        self.assertEqual(HealthState.HEALTHY, self.adapter.health_check().state)

    @patch("hym.adapters.airtest_poco.sleep")
    @patch("hym.adapters.airtest_poco.subprocess.run")
    def test_connect_can_wait_for_stale_poco_registration_to_clear(
        self,
        run_mock,
        sleep_mock,
    ):
        manager = StubManager()
        adapter = AirtestPocoDeviceAdapter(
            DeviceDescriptor(
                "device-1",
                connection="serial-1",
                metadata={"poco_restart_settle_seconds": 2.0},
            ),
            manager_factory=lambda descriptor: manager,
        )

        result = adapter.connect()

        self.assertTrue(result.succeeded)
        run_mock.assert_called_once_with(
            [
                "adb",
                "-s",
                "serial-1",
                "shell",
                "am",
                "force-stop",
                "com.netease.open.pocoservice",
            ],
            check=False,
            capture_output=True,
            timeout=10,
        )
        sleep_mock.assert_called_once_with(2.0)

    def test_system_tree_can_be_selected_per_observation(self):
        result = self.adapter.observe(
            ObservationRequest(ui_tree_source=UiTreeSource.SYSTEM)
        )

        self.assertTrue(result.succeeded)
        node = result.observation.ui_nodes[1]
        self.assertEqual("任务中心", node.text)
        self.assertEqual("com.example:id/task", node.resource_id)
        self.assertAlmostEqual(0.1, node.bounds.left)
        self.assertEqual("system", result.observation.metadata["ui_tree_source"])

    def test_system_tree_does_not_reactivate_poco_for_coordinate_conversion(self):
        self.manager.dev.get_current_resolution = lambda: (1000, 2000)
        self.manager.get_screen_size = lambda: self.fail("系统树不可重新访问 Poco")

        result = self.adapter.observe(ObservationRequest(ui_tree_source=UiTreeSource.SYSTEM))

        self.assertTrue(result.succeeded)
        self.assertAlmostEqual(0.1, result.observation.ui_nodes[1].bounds.left)


if __name__ == "__main__":
    unittest.main()
