import unittest
from types import SimpleNamespace
from unittest.mock import patch

from hym.adapters.airtest_poco import AirtestPocoDeviceAdapter
from hym.core.models import (
    ActionStatus,
    AppIdentity,
    DeviceDescriptor,
    ImageFrame,
    ObservationRequest,
    Point,
    SwipeGesture,
    SystemKey,
    UiTreeSource,
)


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

    def test_translates_normalized_touch_and_swipe_to_pixels(self):
        self.adapter.tap(Point(0.25, 0.5), duration_seconds=0.2)
        self.adapter.swipe(SwipeGesture(Point(0.5, 0.8), Point(0.5, 0.2), 0.3))

        self.assertEqual(("touch", (250, 1000), 0.2), self.manager.dev.calls[0])
        self.assertEqual(("swipe", (500, 1600), (500, 400), 0.3), self.manager.dev.calls[1])

    def test_passes_package_name_when_stopping_app(self):
        result = self.adapter.stop_app(self.app)

        self.assertTrue(result.succeeded)
        self.assertEqual(["com.example"], self.manager.stopped)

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

    def test_auto_tree_failure_falls_back_to_system_tree(self):
        self.manager.poco = BrokenPoco()

        result = self.adapter.observe(ObservationRequest(include_ui_tree=True))

        self.assertTrue(result.succeeded)
        self.assertIn("任务中心", [node.text for node in result.observation.ui_nodes])
        self.assertEqual("system", result.observation.metadata["ui_tree_source"])
        self.assertIn("已回退系统树", result.observation.metadata["warnings"][0])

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
        self.assertIn(("wake",), self.manager.dev.calls)

        disconnected = self.adapter.disconnect()

        self.assertTrue(disconnected.succeeded)
        self.assertEqual("30000", self.manager.dev.screen_off_timeout)

    @patch("hym.adapters.airtest_poco.sleep")
    def test_unlock_dismisses_emui_proximity_overlay_with_bounded_swipes(self, sleep_mock):
        self.manager.dev.activity_output = "mCurrentFocus=Window{123 u0 Emui:ProximityWnd}"

        result = self.adapter.unlock()

        self.assertTrue(result.succeeded)
        swipe = ("shell", "input swipe 500 1760 830 1760 450")
        self.assertEqual(2, self.manager.dev.calls.count(swipe))
        self.assertEqual(2, sleep_mock.call_count)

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


if __name__ == "__main__":
    unittest.main()
