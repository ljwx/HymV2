from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
import logging
from math import floor
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from typing import Any
from uuid import uuid4
from xml.etree import ElementTree

from hym.adapters.observation_io import ReadDeadline, ObservationReadTimeout, bounded_poco_read

from hym.core.models import (
    ActionResult,
    ActionStatus,
    ActivityInfo,
    AppIdentity,
    DeviceDescriptor,
    HealthReport,
    HealthState,
    ImageFrame,
    Observation,
    ObservationRequest,
    ObservationResult,
    Point,
    Rect,
    SwipeGesture,
    SystemKey,
    UiTreeSource,
    UiNode,
    utc_now,
)

ManagerFactory = Callable[[DeviceDescriptor], Any]
_ACTIVITY_COMPONENT = re.compile(
    r"(?P<package>[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+)/(?P<activity>\.?[A-Za-z0-9_.$]+)"
)
_POCO_SERVICE_PACKAGE = "com.netease.open.pocoservice"
_PIXEL_BOUNDS = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
_UI_DUMP_PATH = "/sdcard/hym-window.xml"
_MEDIA_VOLUME_RANGE = re.compile(r"range\s*\[\s*(\d+)\s*\.\.\s*(\d+)\s*\]", re.IGNORECASE)
_MEDIA_VOLUME_LEVEL = re.compile(r"volume\s+is\s+(\d+)", re.IGNORECASE)
_MEDIA_PLAYBACK_STATE = re.compile(r"state=PlaybackState\s*\{state=(\d+)")
_POCO_TREE_RETRY_COOLDOWN_SECONDS = 60.0
_POCO_TREE_READ_ATTEMPTS = 3
_POCO_TREE_RETRY_DELAY_SECONDS = 0.15
_SCREENSHOT_RETRY_COOLDOWN_SECONDS = 60.0


class DeviceSettingNotApplied(RuntimeError):
    """设备仍可读，但设置未生效；重建输入和观察通道无法解决它。"""


def _read_media_volume(device: Any) -> tuple[int, int, int]:
    command = getattr(device, "_hym_media_volume_command", "cmd media_session volume")
    output = str(device.shell(f"{command} --stream 3 --get"))
    if _MEDIA_VOLUME_LEVEL.search(output) is None and command != "media volume":
        command = "media volume"
        output = str(device.shell(f"{command} --stream 3 --get"))
    range_match = _MEDIA_VOLUME_RANGE.search(output)
    level_match = _MEDIA_VOLUME_LEVEL.search(output)
    if level_match is None:
        raise RuntimeError("无法读取媒体音量")
    minimum, maximum = (
        (0, 15)
        if range_match is None
        else (int(range_match.group(1)), int(range_match.group(2)))
    )
    device._hym_media_volume_command = command
    return int(level_match.group(1)), minimum, maximum


def _decode_png_frame(raw: bytes, max_size: int | None = None) -> ImageFrame:
    import cv2
    import numpy as np

    image = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise RuntimeError("ADB 截图解码失败")
    if max_size is not None and max_size > 0 and max(image.shape[:2]) > max_size:
        scale = max_size / max(image.shape[:2])
        image = cv2.resize(image, (max(1, round(image.shape[1] * scale)),
                                   max(1, round(image.shape[0] * scale))), interpolation=cv2.INTER_AREA)
    return _to_image_frame(image)


def create_legacy_device_manager(descriptor: DeviceDescriptor):
    """按需加载旧设备实现，导入模块时不会连接手机。"""

    # Airtest 默认输出每条 ADB 命令，文本输入时可能泄露内容且日志噪声很大。
    logging.getLogger("airtest").setLevel(logging.WARNING)
    logging.getLogger("poco").setLevel(logging.WARNING)
    serial = descriptor.connection or descriptor.device_id
    if descriptor.metadata.get("poco_tree_read_attempts") == 0:
        from airtest.core.android import Android

        for logger_name in tuple(logging.Logger.manager.loggerDict):
            if logger_name.startswith(("airtest.", "poco.")):
                logging.getLogger(logger_name).setLevel(logging.WARNING)
        # 不创建随后又停用的 Poco；它的保活线程可能继续重启 TestActivity。
        return _AirtestOnlyManager(Android(serialno=serial, cap_method="ADBCAP"))
    from device.DeviceInfo import DeviceInfo
    from device.DeviceManager import DeviceManager

    manager = DeviceManager(DeviceInfo(serial))
    # 旧模块导入时会给子 logger 重新设置 DEBUG，构造后再收敛一次。
    for logger_name in tuple(logging.Logger.manager.loggerDict):
        if logger_name.startswith(("airtest.", "poco.")):
            logging.getLogger(logger_name).setLevel(logging.WARNING)
    return manager


class _AirtestOnlyManager:
    """已停用应用树的设备只保留输入、系统观察所需能力。"""

    device_ready = True
    poco = None

    def __init__(self, device: Any) -> None:
        self.dev = device

    def get_screen_size(self):
        return self.dev.get_current_resolution()

    def start_app(self, package_name: str) -> None:
        self.dev.start_app(package_name)

    def stop_app(self, package_name: str) -> None:
        self.dev.stop_app(package_name)

    def get_top_activity(self):
        component = self.dev.get_top_activity_name() or ""
        package, _, activity = component.partition("/")
        return package, activity

    def swipe_up_unlock(self) -> None:
        width, height = self.get_screen_size()
        self.dev.shell(f"input swipe {width // 2} {round(height * .8)} {width // 2} {round(height * .2)} 300")


class AirtestPocoDeviceFactory:
    def __init__(self, manager_factory: ManagerFactory = create_legacy_device_manager) -> None:
        self._manager_factory = manager_factory

    def create(self, descriptor: DeviceDescriptor) -> AirtestPocoDeviceAdapter:
        return AirtestPocoDeviceAdapter(descriptor, manager_factory=self._manager_factory)


class AirtestPocoDeviceAdapter:
    """把现有 DeviceManager 转换成平台无关接口。"""

    def __init__(
        self,
        descriptor: DeviceDescriptor,
        *,
        manager_factory: ManagerFactory = create_legacy_device_manager,
        manager: Any | None = None,
    ) -> None:
        self._descriptor = descriptor
        self._manager_factory = manager_factory
        self._manager = manager
        self._last_activity = ActivityInfo()
        self._screen_off_timeout: str | None = None
        self._screen_timeout_saved = False
        self._emui_proximity_mode: str | None = None
        self._poco_tree_unavailable_until = 0.0
        self._poco_disabled = False
        self._airtest_screenshot_unavailable_until = 0.0
        self._slow_tree_activity = None
        self._slow_tree_until = 0.0

    @property
    def descriptor(self) -> DeviceDescriptor:
        return self._descriptor

    def connect(self) -> ActionResult:
        started = utc_now()
        try:
            if self._manager is None:
                self._prepare_poco_restart()
                self._manager = self._manager_factory(self.descriptor)
            if isinstance(self._manager, _AirtestOnlyManager):
                self._poco_disabled = True
            if not getattr(self._manager, "device_ready", False):
                return ActionResult.failure(
                    "connect",
                    "设备未就绪",
                    started_at=started,
                    retryable=True,
                    status=ActionStatus.UNAVAILABLE,
                )
            self._stop_poco_background_restart()
            self._suppress_emui_proximity(self._manager)
            # EMUI 在亮屏时读取防误触开关；先设置，再唤醒，避免旧遮罩已创建。
            self._enable_keep_awake(self._manager)
            return ActionResult.success("connect", started_at=started)
        except Exception as error:
            # 初始化中途失败也要释放已经建立的线程、转发及输入通道。
            manager = self._manager
            if manager is not None:
                for cleanup in (
                    lambda: self._restore_emui_proximity(manager),
                    lambda: self._restore_screen_timeout(manager),
                    self._stop_poco,
                    lambda: self._disconnect_airtest(manager),
                    lambda: self._cleanup_airtest_helpers(manager),
                ):
                    try:
                        cleanup()
                    except Exception:
                        pass  # 保留导致连接失败的原始异常。
            self._manager = None
            return ActionResult.failure(
                "connect", str(error), started_at=started,
                retryable=not isinstance(error, (ImportError, DeviceSettingNotApplied)),
            )

    def _prepare_poco_restart(self) -> None:
        settle_seconds = max(
            0.0,
            float(self.descriptor.metadata.get("poco_restart_settle_seconds", 0.0)),
        )
        serial = self.descriptor.connection or self.descriptor.device_id
        subprocess.run(
            [
                "adb",
                "-s",
                serial,
                "shell",
                "am",
                "force-stop",
                _POCO_SERVICE_PACKAGE,
            ],
            check=False,
            capture_output=True,
            timeout=10,
        )
        # 部分旧系统在进程结束后仍会短暂保留 UiAutomation 注册。
        sleep(settle_seconds)

    def disconnect(self) -> ActionResult:
        started = utc_now()
        manager = self._manager
        errors: list[str] = []
        if manager is not None:
            operations = (
                ("恢复防误触设置", lambda: self._restore_emui_proximity(manager)),
                ("恢复息屏设置", lambda: self._restore_screen_timeout(manager)),
                ("停止 Poco", self._stop_poco),
                ("释放 Airtest 通道", lambda: self._disconnect_airtest(manager)),
                ("清理设备辅助进程", lambda: self._cleanup_airtest_helpers(manager)),
            )
            for label, operation in operations:
                try:
                    operation()
                except Exception as error:
                    errors.append(f"{label}: {error or type(error).__name__}")
        self._manager = None
        if errors:
            return ActionResult.failure(
                "disconnect",
                "; ".join(errors),
                started_at=started,
                retryable=False,
            )
        return ActionResult.success("disconnect", started_at=started)

    @staticmethod
    def _disconnect_airtest(manager: Any) -> None:
        disconnect = getattr(getattr(manager, "dev", None), "disconnect", None)
        if callable(disconnect):
            # Airtest 这里只回收截图、触摸和方向监听辅助进程，不会断开 ADB transport。
            disconnect()

    def _stop_poco(self) -> None:
        poco = getattr(self._manager, "poco", None)
        stop_running = getattr(poco, "stop_running", None)
        if not callable(stop_running):
            stop_running = getattr(getattr(poco, "agent", None), "stop_running", None)
        if callable(stop_running):
            stop_running()

    def _stop_poco_background_restart(self) -> None:
        # Poco 的保活线程会自行拉起 TestActivity，破坏设备内串行操作。
        # 只停止并等待该线程，保留当前 RPC 服务；故障恢复统一交给会话层。
        poco = getattr(self._manager, "poco", None)
        thread = getattr(poco, "_keep_running_thread", None)
        if thread is None:
            return
        thread.stop()
        thread.join(timeout=3.0)
        if thread.is_alive():
            raise RuntimeError("Poco 后台重启尚未停止，暂不开始业务操作")

    @staticmethod
    def _cleanup_airtest_helpers(manager: Any) -> None:
        shell = getattr(getattr(manager, "dev", None), "shell", None)
        if not callable(shell):
            return
        errors: list[str] = []
        for command in (
            "pkill -f '[r]otationwatcher.jar' || true",
            "pkill -f '[m]axpresent.jar' || true",
            f"am force-stop {_POCO_SERVICE_PACKAGE}",
        ):
            try:
                shell(command)
            except Exception as error:
                errors.append(str(error) or type(error).__name__)
        if errors:
            raise RuntimeError("; ".join(errors))

    def _disable_poco_for_system_fallback(self) -> None:
        if self._poco_disabled:
            return
        try:
            self._stop_poco()
        finally:
            shell = getattr(self._manager.dev, "shell", None)
            if callable(shell):
                shell(f"am force-stop {_POCO_SERVICE_PACKAGE}")
            self._poco_disabled = True
            settle_seconds = max(
                0.0,
                float(self.descriptor.metadata.get("poco_restart_settle_seconds", 0.0)),
            )
            if settle_seconds > 0:
                sleep(settle_seconds)

    def _enable_keep_awake(self, manager: Any) -> None:
        shell = getattr(manager.dev, "shell", None)
        if not callable(shell):
            return
        previous = str(shell("settings get system screen_off_timeout")).strip()
        self._screen_off_timeout = previous if previous and previous != "null" else None
        self._screen_timeout_saved = True
        # Airtest wake() 会在锁屏未立即消失时安装 Yosemite；系统唤醒键即可亮屏，
        # 解锁留给 unlock，避免慢设备连接被无关的辅助 APK 安装阻塞。
        manager.dev.keyevent("WAKEUP")
        shell("settings put system screen_off_timeout 2147483647")

    def _suppress_emui_proximity(self, manager: Any) -> None:
        if not self.descriptor.metadata.get("suppress_emui_proximity_during_run", False):
            return
        shell = manager.dev.shell
        previous = str(shell("settings get system touch_disable_mode")).strip()
        # 仅处理设备实际提供的 EMUI 开关，不在其他系统创建设置项。
        if previous not in {"0", "1"}:
            return
        self._emui_proximity_mode = previous
        if previous == "1":
            shell("settings put system touch_disable_mode 0")
            if str(shell("settings get system touch_disable_mode")).strip() != "0":
                raise DeviceSettingNotApplied("运行期间关闭系统防误触未生效")

    def _restore_emui_proximity(self, manager: Any) -> None:
        if self._emui_proximity_mode is not None:
            manager.dev.shell(f"settings put system touch_disable_mode {self._emui_proximity_mode}")
            actual = str(manager.dev.shell("settings get system touch_disable_mode")).strip()
            if actual != self._emui_proximity_mode:
                raise DeviceSettingNotApplied("恢复系统防误触设置未生效")
            self._emui_proximity_mode = None

    def _restore_screen_timeout(self, manager: Any) -> None:
        if not self._screen_timeout_saved:
            return
        shell = getattr(getattr(manager, "dev", None), "shell", None)
        if not callable(shell):
            return
        if self._screen_off_timeout is None:
            shell("settings delete system screen_off_timeout")
        else:
            shell(f"settings put system screen_off_timeout {self._screen_off_timeout}")
        self._screen_timeout_saved = False
        self._screen_off_timeout = None

    def health_check(self) -> HealthReport:
        if self._manager is None or not getattr(self._manager, "device_ready", False):
            return HealthReport(HealthState.DISCONNECTED, message="设备未连接")
        try:
            activity = self._read_activity()
            self._input_size(self._manager)
            shell = getattr(self._manager.dev, "shell", None)
            if callable(shell):
                response = shell("echo hym_health")
                if "hym_health" not in str(response):
                    return HealthReport(HealthState.DEGRADED, message="ADB 健康检查没有返回预期结果")
            return HealthReport(
                HealthState.HEALTHY,
                details={
                    "package_name": activity.package_name,
                    "activity_name": activity.activity_name,
                },
            )
        except Exception as error:
            return HealthReport(HealthState.DEGRADED, message=str(error))

    def start_app(self, app: AppIdentity) -> ActionResult:
        result = self._run_action("start_app", lambda manager: manager.start_app(app.package_name))
        if result.succeeded:
            # 启动后的首次观察可能仍看到 Poco 的 TestActivity，先记住所需前台包名。
            self._last_activity = ActivityInfo(package_name=app.package_name)
        return result

    def stop_app(self, app: AppIdentity) -> ActionResult:
        return self._run_action("stop_app", lambda manager: manager.stop_app(app.package_name))

    def tap(self, point: Point, duration_seconds: float = 0.1) -> ActionResult:
        def execute(manager) -> None:
            width, height = self._input_size(manager)
            position = (round(point.x * width), round(point.y * height))
            if self.descriptor.metadata.get("tap_backend") == "adb":
                # 按下/抬起在设备内完成，避免无线触摸通道将短点击拖成长按选中文本。
                duration_ms = max(1, round(duration_seconds * 1000))
                x, y = position
                manager.dev.shell(f"input swipe {x} {y} {x} {y} {duration_ms}")
            else:
                manager.dev.touch(position, duration=duration_seconds)

        return self._run_action("tap", execute)

    def swipe(self, gesture: SwipeGesture) -> ActionResult:
        def execute(manager) -> None:
            width, height = self._input_size(manager)
            start = (round(gesture.start.x * width), round(gesture.start.y * height))
            end = (round(gesture.end.x * width), round(gesture.end.y * height))
            if self.descriptor.metadata.get("swipe_backend") == "adb":
                # 部分旧系统接受触摸通道命令却不翻页；设备级选择系统输入，业务层无需特判。
                duration_ms = max(1, round(gesture.duration_seconds * 1000))
                manager.dev.shell(f"input swipe {start[0]} {start[1]} {end[0]} {end[1]} {duration_ms}")
            else:
                manager.dev.swipe(start, end, duration=gesture.duration_seconds)

        return self._run_action("swipe", execute)

    @staticmethod
    def _input_size(manager) -> tuple[int, int]:
        # 使用输入后端当前的逻辑尺寸，避免 Poco 缓存尺寸在改分辨率或旋转后失效。
        resolution = getattr(manager.dev, "get_current_resolution", None)
        return resolution() if callable(resolution) else manager.get_screen_size()

    def press(self, key: SystemKey) -> ActionResult:
        key_events = {
            SystemKey.BACK: "BACK",
            SystemKey.HOME: "HOME",
            SystemKey.APP_SWITCH: "APP_SWITCH",
            SystemKey.VOLUME_UP: "VOLUME_UP",
            SystemKey.VOLUME_DOWN: "VOLUME_DOWN",
            SystemKey.POWER: "POWER",
            SystemKey.SLEEP: "SLEEP",
        }
        return self._run_action("press", lambda manager: manager.dev.keyevent(key_events[key]))

    def input_text(self, value: str) -> ActionResult:
        """使用 Airtest 输入法写入文本，支持中文且不暴露给上层流程。"""

        return self._run_action("input_text", lambda manager: manager.dev.text(value, enter=False))

    def set_media_volume(self, percent: int, *, only_if_above: bool = False) -> ActionResult:
        percent = _bounded_percent(percent)
        details = {"requested_percent": percent, "only_if_above": only_if_above}

        def execute(manager) -> None:
            before, minimum, maximum = _read_media_volume(manager.dev)
            target = minimum + (maximum - minimum) * percent / 100
            level = min(before, floor(target)) if only_if_above else round(target)
            details.update(before_level=before, target_level=level, minimum=minimum, maximum=maximum)
            if before == level:
                details.update(actual_level=before, changed=False)
                return
            command = manager.dev._hym_media_volume_command
            manager.dev.shell(f"{command} --stream 3 --set {level}")
            def settled_level():
                actual, _, _ = _read_media_volume(manager.dev)
                for _ in range(3):
                    if actual == level or only_if_above and actual <= level:
                        break
                    sleep(.15)
                    actual, _, _ = _read_media_volume(manager.dev)
                return actual

            actual = settled_level()
            if actual != level and not (only_if_above and actual <= level):
                key = "VOLUME_UP" if level > actual else "VOLUME_DOWN"
                for _ in range(abs(level - actual)):
                    manager.dev.keyevent(key)
                actual = settled_level()
            details.update(actual_level=actual, changed=actual != before)
            if actual != level and not (only_if_above and actual <= level):
                raise DeviceSettingNotApplied(f"媒体音量设置未生效: 当前 {actual}，目标 {level}")

        result = self._run_action("set_media_volume", execute)
        return replace(result, data=details)

    def media_playback_state(self, package_name: str) -> int | None:
        if self._manager is None:
            return None
        output = str(self._manager.dev.shell("dumpsys media_session"))
        package_marker = f"package={package_name}"
        marker_index = output.find(package_marker)
        if marker_index < 0:
            return None
        following = output[marker_index : marker_index + 2_000]
        match = _MEDIA_PLAYBACK_STATE.search(following)
        return int(match.group(1)) if match is not None else None

    def set_screen_brightness(self, percent: int) -> ActionResult:
        percent = _bounded_percent(percent)
        brightness = round(255 * percent / 100)

        def execute(manager) -> None:
            manager.dev.shell("settings put system screen_brightness_mode 0")
            manager.dev.shell(f"settings put system screen_brightness {brightness}")

        return self._run_action("set_screen_brightness", execute)

    def unlock(self) -> ActionResult:
        def execute(manager) -> None:
            for attempt in range(2):
                manager.dev.keyevent("WAKEUP")
                self._dismiss_emui_proximity_overlay(manager)
                if manager.dev.is_locked():
                    # 只请求系统取消非安全锁屏，不进入 Airtest 的辅助 APK 兜底。
                    manager.dev.shell("wm dismiss-keyguard")
                    manager.swipe_up_unlock()
                # 慢设备可能在检查锁屏或滑动期间再次息屏；命令完成不代表已就绪。
                if manager.dev.is_screenon() and not manager.dev.is_locked():
                    return
                if attempt == 0:
                    sleep(.3)
            raise DeviceSettingNotApplied("解锁后设备仍处于息屏或锁屏状态，停止启动应用")

        return self._run_action("unlock", execute)

    @staticmethod
    def _dismiss_emui_proximity_overlay(manager: Any) -> None:
        shell = getattr(manager.dev, "shell", None)
        if not callable(shell):
            return
        for _ in range(2):
            window_state = str(shell("dumpsys window windows"))
            if "Emui:ProximityWnd" not in window_state:
                return
            width, height = AirtestPocoDeviceAdapter._input_size(manager)
            # EMUI 的退出滑块在最下方圆点区域；.88 落在提示文字，手势不会生效。
            shell(
                "input swipe "
                f"{round(width * 0.50)} {round(height * 0.925)} "
                f"{round(width * 0.83)} {round(height * 0.925)} 450"
            )
            sleep(0.5)
        if "Emui:ProximityWnd" in str(shell("dumpsys window windows")):
            raise DeviceSettingNotApplied("系统防误触层仍未退出，停止向被遮挡的应用发送操作")

    def observe(self, request: ObservationRequest) -> ObservationResult:
        if self._manager is None:
            return ObservationResult(ActionStatus.UNAVAILABLE, message="设备未连接", retryable=True)

        previous_deadline = getattr(self, "_observation_deadline", None)
        self._observation_deadline = (ReadDeadline(request.timeout_seconds)
                                      if request.timeout_seconds is not None else None)
        phase_seconds = {}
        active_phase = "activity"
        phase_started = monotonic()
        try:
            phase_started = monotonic()
            activity = self._read_activity()
            phase_seconds = {"activity": round(monotonic() - phase_started, 4)}
            activity_key = (activity.package_name, activity.activity_name)
            slow_tree_cooling = (
                request.ui_tree_source is not UiTreeSource.SYSTEM
                and activity_key == self._slow_tree_activity
                and monotonic() < self._slow_tree_until
            )
            ui_nodes: tuple[UiNode, ...] = ()
            screenshot: ImageFrame | None = None
            warnings: list[str] = []
            ui_tree_available = True

            # 一轮观察只采集一次 UI 树和截图，后续定位器共享结果。
            if request.include_ui_tree:
                actual_tree_source = request.ui_tree_source
                application_fallback_enabled = bool(
                    self.descriptor.metadata.get(
                        "system_ui_tree_fallback_on_poco_failure",
                        False,
                    )
                )
                can_fallback_to_system = (
                    request.ui_tree_source is UiTreeSource.AUTO
                    or (
                        request.ui_tree_source is UiTreeSource.APPLICATION
                        and application_fallback_enabled
                    )
                )
                allow_partial_tree = self._observation_deadline is not None or slow_tree_cooling or bool(
                    self.descriptor.metadata.get(
                        "allow_partial_observation_on_ui_tree_failure",
                        False,
                    )
                )
                skip_system_after_poco_failure = bool(
                    self.descriptor.metadata.get(
                        "skip_system_ui_tree_after_poco_failure",
                        False,
                    )
                )
                phase_started = monotonic()
                active_phase = "ui_tree"
                try:
                    if request.ui_tree_source is UiTreeSource.SYSTEM:
                        ui_nodes = tuple(self._dump_accessibility_tree())
                    elif slow_tree_cooling:
                        ui_tree_available = False
                        warnings.append("应用 UI 树慢响应冷却，使用截图降级观察")
                    elif (
                        can_fallback_to_system
                        and (
                            self._poco_disabled
                            or monotonic() < self._poco_tree_unavailable_until
                        )
                    ):
                        if skip_system_after_poco_failure:
                            ui_tree_available = False
                            warnings.append("应用 UI 树暂不可用，使用截图降级观察")
                        else:
                            ui_nodes = tuple(self._dump_accessibility_tree())
                            actual_tree_source = UiTreeSource.SYSTEM
                            warnings.append("应用 UI 树暂不可用，使用系统 UI 树")
                    else:
                        ui_nodes = tuple(self._dump_application_tree())
                        tree_seconds = monotonic() - phase_started
                        slow_limit = float(self.descriptor.metadata.get("poco_tree_slow_seconds", 5.0))
                        if slow_limit > 0 and tree_seconds >= slow_limit:
                            self._slow_tree_activity = activity_key
                            self._slow_tree_until = monotonic() + max(0.0, float(
                                self.descriptor.metadata.get("poco_tree_slow_cooldown_seconds", 60.0)
                            ))
                            warnings.append(f"应用 UI 树读取耗时 {tree_seconds:.2f} 秒，暂缓重复读取")
                except Exception as error:
                    if isinstance(error, ObservationReadTimeout):
                        ui_tree_available = False
                        self._slow_tree_activity = activity_key
                        self._slow_tree_until = monotonic() + _POCO_TREE_RETRY_COOLDOWN_SECONDS
                        warnings.append(f"应用 UI 树读取止损，使用截图降级观察: {error}")
                    elif not can_fallback_to_system:
                        if not allow_partial_tree:
                            return ObservationResult(
                                ActionStatus.FAILED,
                                message=f"UI 树获取失败: {error}",
                                retryable=True,
                            )
                        ui_tree_available = False
                        warnings.append(f"UI 树不可用，使用截图降级观察: {error}")
                    else:
                        self._poco_tree_unavailable_until = (
                            monotonic() + _POCO_TREE_RETRY_COOLDOWN_SECONDS
                        )
                        try:
                            if request.ui_tree_source is UiTreeSource.APPLICATION:
                                self._disable_poco_for_system_fallback()
                            if skip_system_after_poco_failure:
                                ui_tree_available = False
                                warnings.append(
                                    f"应用 UI 树不可用，使用截图降级观察: {error}"
                                )
                            else:
                                ui_nodes = tuple(self._dump_accessibility_tree())
                                actual_tree_source = UiTreeSource.SYSTEM
                                warnings.append(f"应用 UI 树不可用，已回退系统树: {error}")
                        except Exception as fallback_error:
                            if not allow_partial_tree:
                                return ObservationResult(
                                    ActionStatus.FAILED,
                                    message=f"UI 树获取失败: {error}; 系统树回退失败: {fallback_error}",
                                    retryable=True,
                                )
                            ui_tree_available = False
                            warnings.append(
                                "UI 树及系统树不可用，使用截图降级观察: "
                                f"{error}; {fallback_error}"
                            )
                phase_seconds["ui_tree"] = round(monotonic() - phase_started, 4)
                if not ui_nodes:
                    if not allow_partial_tree:
                        return ObservationResult(
                            ActionStatus.FAILED,
                            message="UI 树为空",
                            retryable=True,
                        )
                    ui_tree_available = False
                    if not warnings:
                        warnings.append("UI 树为空，使用截图降级观察")

            if request.include_screenshot or (
                request.include_ui_tree
                and not ui_tree_available
                and (self._observation_deadline is not None or slow_tree_cooling or bool(
                    self.descriptor.metadata.get(
                        "allow_partial_observation_on_ui_tree_failure",
                        False,
                    )
                ))
            ):
                phase_started = monotonic()
                active_phase = "screenshot"
                try:
                    screenshot = self._capture_screenshot(request.screenshot_max_size)
                except Exception as error:
                    warnings.append(f"截图失败: {error}")
                phase_seconds["screenshot"] = round(monotonic() - phase_started, 4)

            if self._observation_deadline is not None:
                self._observation_deadline.remaining()
                if (request.include_ui_tree or request.include_screenshot) and not ui_nodes and screenshot is None:
                    return ObservationResult(
                        ActionStatus.UNAVAILABLE, message="本次观察没有取得可用 UI 树或截图", retryable=False,
                        metadata={"failure_kind": "empty_visual_observation",
                                  "package_name": activity.package_name,
                                  "activity": activity.activity_name,
                                  "warnings": tuple(warnings), "phase_seconds": phase_seconds},
                    )
            observation = Observation(
                device_id=self.descriptor.device_id,
                activity=activity,
                ui_nodes=ui_nodes,
                screenshot=screenshot,
                metadata={
                    "warnings": warnings,
                    "ui_tree_source": actual_tree_source.value if request.include_ui_tree else request.ui_tree_source.value,
                    "ui_tree_available": ui_tree_available,
                    "phase_seconds": phase_seconds,
                },
            )
            return ObservationResult(ActionStatus.SUCCESS, observation=observation)
        except (ObservationReadTimeout, subprocess.TimeoutExpired) as error:
            phase_seconds[active_phase] = round(monotonic() - phase_started, 4)
            return ObservationResult(
                ActionStatus.TIMEOUT, message=f"设备观察读取超时: {error}", retryable=False,
                metadata={"phase_seconds": phase_seconds, "timeout_seconds": request.timeout_seconds},
            )
        except Exception as error:
            return ObservationResult(ActionStatus.FAILED, message=str(error), retryable=True)
        finally:
            self._observation_deadline = previous_deadline

    def _capture_screenshot(self, max_size: int | None) -> ImageFrame:
        primary_error = None
        deadline = getattr(self, "_observation_deadline", None)
        if (deadline is None and not bool(self.descriptor.metadata.get("screenshot_via_adb_subprocess", False))
                and monotonic() >= self._airtest_screenshot_unavailable_until):
            try:
                frame = _to_image_frame(self._manager.dev.snapshot(max_size=max_size))
                if frame is None:
                    raise RuntimeError("Airtest 未返回有效截图")
                self._airtest_screenshot_unavailable_until = 0.0
                return frame
            except Exception as error:
                primary_error = error
                self._airtest_screenshot_unavailable_until = monotonic() + _SCREENSHOT_RETRY_COOLDOWN_SECONDS
                logging.getLogger(__name__).warning(
                    "Airtest 截图失败，回退独立 ADB 截图: %s", error,
                )
        serial = self.descriptor.connection or self.descriptor.device_id
        timeout = max(
            1.0,
            float(self.descriptor.metadata.get("screenshot_timeout_seconds", 10.0)),
        )
        if deadline is not None:
            timeout = deadline.remaining(timeout)
        try:
            if self.descriptor.metadata.get("adb_screenshot_transport") == "file":
                return self._capture_screenshot_file(serial, timeout, max_size)
            completed = subprocess.run(
                ["adb", "-s", serial, "exec-out", "screencap", "-p"],
                check=True,
                capture_output=True,
                timeout=timeout,
            )
            if not completed.stdout:
                raw_stderr = getattr(completed, "stderr", b"") or b""
                stderr = (raw_stderr.decode("utf-8", errors="replace")
                          if isinstance(raw_stderr, bytes) else str(raw_stderr))
                raise RuntimeError(
                    f"ADB screencap 返回空数据 (exit={completed.returncode}, stdout=0 bytes, "
                    f"stderr={stderr[:800]!r})"
                )
            return (_decode_png_frame(completed.stdout) if max_size is None
                    else _decode_png_frame(completed.stdout, max_size=max_size))
        except Exception as error:
            if primary_error is not None:
                raise RuntimeError(f"Airtest 截图失败: {primary_error}; 独立 ADB 截图失败: {error}") from error
            raise

    @staticmethod
    def _capture_screenshot_file(serial: str, timeout: float, max_size: int | None) -> ImageFrame:
        """文件通道避开 exec-out 大帧传输卡住；所有读取共用本次剩余预算。"""
        cleanup_expires = monotonic() + timeout
        expires = cleanup_expires - min(.5, timeout / 10)
        remote = f"/data/local/tmp/hym-screenshot-{uuid4().hex}.png"
        command = ["adb", "-s", serial]

        def run(arguments):
            remaining = expires - monotonic()
            if remaining <= 0:
                raise ObservationReadTimeout("文件截图读取预算已用完")
            return subprocess.run([*command, *arguments], check=True, capture_output=True,
                                  stdin=subprocess.DEVNULL, timeout=remaining)

        try:
            with TemporaryDirectory(prefix="hym-screenshot-") as directory:
                local = Path(directory) / "frame.png"
                run(["shell", "screencap", "-p", remote])
                run(["pull", remote, str(local)])
                raw = local.read_bytes()
                if not raw:
                    raise RuntimeError("ADB 文件截图返回空数据")
                return _decode_png_frame(raw, max_size=max_size) if max_size is not None else _decode_png_frame(raw)
        finally:
            # 只删除本次随机生成的文件。清理失败不能覆盖原始读取错误或触发重连。
            try:
                remaining = cleanup_expires - monotonic()
                if remaining > 0:
                    subprocess.run([*command, "shell", "rm", "-f", remote], check=True,
                                   capture_output=True, stdin=subprocess.DEVNULL, timeout=min(1.0, remaining))
            except Exception:
                logging.getLogger(__name__).warning("清理临时截图失败: %s", remote)

    def _run_action(self, operation: str, callback: Callable[[Any], None]) -> ActionResult:
        started = utc_now()
        if self._manager is None:
            return ActionResult.failure(
                operation,
                "设备未连接",
                started_at=started,
                retryable=True,
                status=ActionStatus.UNAVAILABLE,
            )
        try:
            callback(self._manager)
            return ActionResult.success(operation, started_at=started)
        except DeviceSettingNotApplied as error:
            return ActionResult.failure(operation, str(error), started_at=started, retryable=False)
        except Exception as error:
            return ActionResult.failure(operation, str(error), started_at=started, retryable=True)

    def _read_activity(self) -> ActivityInfo:
        if getattr(self, "_observation_deadline", None) is not None:
            raw = self._bounded_adb_shell("dumpsys activity activities", 3.0)
            parsed = _parse_resumed_activity(raw)
            if parsed is not None:
                self._last_activity = parsed
                return parsed
            return ActivityInfo()
        shell = getattr(self._manager.dev, "shell", None)
        if callable(shell):
            try:
                output = shell("dumpsys activity activities")
                parsed = _parse_resumed_activity(output)
                if parsed is not None:
                    self._last_activity = parsed
                    return parsed
            except Exception:
                pass
        package_name, activity_name = self._manager.get_top_activity()
        current = ActivityInfo(package_name=package_name, activity_name=activity_name)
        # Poco 采集树时会短暂拉起 TestActivity，它不是用户真正离开的前台应用。
        if current.package_name == _POCO_SERVICE_PACKAGE and self._last_activity.package_name:
            return self._last_activity
        if current.package_name:
            self._last_activity = current
        return current

    def _dump_accessibility_tree(self) -> list[UiNode]:
        if getattr(self, "_observation_deadline", None) is not None:
            raw = self._bounded_adb_shell(
                f"uiautomator dump {_UI_DUMP_PATH} >/dev/null && cat {_UI_DUMP_PATH}", 8.0,
            )
            nodes = _flatten_accessibility_hierarchy(raw, self._input_size(self._manager))
            if not nodes:
                raise RuntimeError("原生 UI 树为空")
            return nodes
        shell = getattr(self._manager.dev, "shell", None)
        if not callable(shell):
            raise RuntimeError("当前设备不支持原生 UI 树")
        command = f"uiautomator dump {_UI_DUMP_PATH} >/dev/null && cat {_UI_DUMP_PATH}"
        try:
            raw = shell(command)
            nodes = _flatten_accessibility_hierarchy(raw, self._input_size(self._manager))
            if nodes:
                return nodes
            raise RuntimeError("原生 UI 树为空")
        except Exception as shell_error:
            # Poco 的 shell 通道在服务重启后可能被系统杀掉；此时 ADB 仍可独立采集树。
            serial = self.descriptor.connection or self.descriptor.device_id
            try:
                completed = subprocess.run(
                    ["adb", "-s", serial, "shell", command],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                nodes = _flatten_accessibility_hierarchy(
                    completed.stdout,
                    self._input_size(self._manager),
                )
                if nodes:
                    return nodes
                raise RuntimeError("ADB 原生 UI 树为空")
            except Exception as adb_error:
                raise RuntimeError(
                    f"设备通道失败: {shell_error}; ADB 回退失败: {adb_error}"
                ) from adb_error

    def _dump_application_tree(self) -> list[UiNode]:
        last_error: Exception | None = None
        attempts = max(0, min(_POCO_TREE_READ_ATTEMPTS, int(
            self.descriptor.metadata.get("poco_tree_read_attempts", _POCO_TREE_READ_ATTEMPTS)
        )))
        if attempts == 0:
            # 已实测该设备的应用树通道不可用时，直接走其声明的降级能力。
            raise RuntimeError("设备配置停用应用 UI 树")
        observation_deadline = getattr(self, "_observation_deadline", None)
        tree_deadline = None if observation_deadline is None else ReadDeadline(
            observation_deadline.remaining(max(0.1, float(
                self.descriptor.metadata.get("poco_tree_timeout_seconds", 8.0)
            )))
        )
        for attempt in range(attempts):
            try:
                if tree_deadline is None:
                    raw = self._manager.poco.dump()
                else:
                    tree_deadline.remaining()
                    with bounded_poco_read(self._manager.poco, tree_deadline):
                        raw = self._manager.poco.dump()
                    tree_deadline.remaining()
                nodes = _flatten_hierarchy(raw)
                if nodes:
                    return nodes
                raise RuntimeError("应用 UI 树为空")
            except ObservationReadTimeout:
                raise
            except Exception as error:
                last_error = error
                if attempt + 1 < attempts:
                    sleep(_POCO_TREE_RETRY_DELAY_SECONDS if tree_deadline is None
                          else min(_POCO_TREE_RETRY_DELAY_SECONDS, tree_deadline.remaining()))
        raise RuntimeError(
            f"应用 UI 树连续 {attempts} 次获取失败: {last_error}"
        ) from last_error

    def _bounded_adb_shell(self, command, timeout):
        deadline = self._observation_deadline
        return subprocess.run(
            ["adb", "-s", self.descriptor.connection or self.descriptor.device_id, "shell", command],
            check=True, capture_output=True, text=True, timeout=deadline.remaining(timeout),
        ).stdout


def _parse_resumed_activity(raw: Any) -> ActivityInfo | None:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    for line in str(raw).splitlines():
        if "topResumedActivity" not in line and "mResumedActivity" not in line:
            continue
        match = _ACTIVITY_COMPONENT.search(line)
        if match is None:
            continue
        package_name = match.group("package")
        if package_name == _POCO_SERVICE_PACKAGE:
            continue
        activity_name = match.group("activity")
        if activity_name.startswith("."):
            activity_name = activity_name[1:]
        return ActivityInfo(package_name, activity_name)
    return None


def _flatten_hierarchy(root: Any) -> list[UiNode]:
    """把 Poco 树转换为可序列化的扁平节点。"""

    if not isinstance(root, Mapping):
        return []

    nodes: list[UiNode] = []

    def visit(raw_node: Mapping[str, Any], path: str, parent_id: str | None) -> None:
        payload = raw_node.get("payload")
        attributes = _json_safe(payload if isinstance(payload, Mapping) else {})
        position = _pair(attributes.get("pos"))
        size = _pair(attributes.get("size"))
        bounds = _bounds_from_center(position, size)
        name = _text(attributes.get("name") or raw_node.get("name"))
        resource_id = _text(attributes.get("resourceId"))
        if resource_id is None and name and ":id/" in name:
            resource_id = name

        # 节点路径同时充当稳定的父子关系标识。
        nodes.append(
            UiNode(
                node_id=path,
                parent_id=parent_id,
                class_name=_text(attributes.get("type")),
                resource_id=resource_id,
                text=_text(attributes.get("text")),
                description=_text(attributes.get("desc")),
                bounds=bounds,
                clickable=_first_bool(attributes.get("clickable"), attributes.get("touchable")),
                enabled=_optional_bool(attributes.get("enabled")),
                selected=_optional_bool(attributes.get("selected")),
                visible=_optional_bool(attributes.get("visible")),
                attributes=attributes,
            )
        )

        children = raw_node.get("children")
        if not isinstance(children, list):
            return
        for index, child in enumerate(children):
            if isinstance(child, Mapping):
                visit(child, f"{path}/{index}", path)

    visit(root, "0", None)
    return nodes


def _flatten_accessibility_hierarchy(
    raw: Any,
    screen_size: tuple[int, int],
) -> list[UiNode]:
    """转换 Android 原生 UIAutomator XML，供 WebView 等页面按需使用。"""

    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    xml = str(raw)
    start = xml.find("<?xml")
    if start < 0:
        raise ValueError("原生 UI 树没有返回 XML")
    root = ElementTree.fromstring(xml[start:])
    width, height = screen_size
    nodes: list[UiNode] = []

    def visit(element: ElementTree.Element, path: str, parent_id: str | None) -> None:
        attributes = dict(element.attrib)
        nodes.append(
            UiNode(
                node_id=path,
                parent_id=parent_id,
                class_name=_empty_to_none(attributes.get("class")),
                resource_id=_empty_to_none(attributes.get("resource-id")),
                text=_empty_to_none(attributes.get("text")),
                description=_empty_to_none(attributes.get("content-desc")),
                bounds=_bounds_from_pixels(attributes.get("bounds"), width, height),
                clickable=_xml_bool(attributes.get("clickable")),
                enabled=_xml_bool(attributes.get("enabled")),
                selected=_xml_bool(attributes.get("selected")),
                visible=_xml_bool(attributes.get("visible-to-user")),
                attributes=attributes,
            )
        )
        for index, child in enumerate(element):
            visit(child, f"{path}/{index}", path)

    visit(root, "0", None)
    return nodes


def _bounds_from_pixels(value: str | None, width: int, height: int) -> Rect | None:
    if not value or width <= 0 or height <= 0:
        return None
    match = _PIXEL_BOUNDS.fullmatch(value)
    if match is None:
        return None
    left, top, right, bottom = (int(item) for item in match.groups())
    left = min(width, max(0, left)) / width
    right = min(width, max(0, right)) / width
    top = min(height, max(0, top)) / height
    bottom = min(height, max(0, bottom)) / height
    if left >= right or top >= bottom:
        return None
    return Rect(left, top, right, bottom)


def _empty_to_none(value: str | None) -> str | None:
    return value if value else None


def _xml_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    return value.lower() == "true"


def _to_image_frame(raw: Any) -> ImageFrame | None:
    """只保留尺寸、像素格式和字节，不泄漏 NumPy 类型。"""

    if raw is None or not hasattr(raw, "shape") or not hasattr(raw, "tobytes"):
        return None
    shape = raw.shape
    if len(shape) < 2:
        return None
    height, width = int(shape[0]), int(shape[1])
    channels = int(shape[2]) if len(shape) > 2 else 1
    pixel_format = {1: "GRAY", 3: "BGR", 4: "BGRA"}.get(channels, f"CHANNELS_{channels}")
    return ImageFrame(width=width, height=height, data=raw.tobytes(), pixel_format=pixel_format)


def _bounds_from_center(position: tuple[float, float] | None, size: tuple[float, float] | None) -> Rect | None:
    if position is None or size is None:
        return None
    x, y = position
    width, height = size
    left = max(0.0, x - width / 2)
    top = max(0.0, y - height / 2)
    right = min(1.0, x + width / 2)
    bottom = min(1.0, y + height / 2)
    if left >= right or top >= bottom:
        return None
    return Rect(left, top, right, bottom)


def _pair(value: Any) -> tuple[float, float] | None:
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        return None
    try:
        return float(value[0]), float(value[1])
    except (TypeError, ValueError):
        return None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _optional_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _bounded_percent(value: int) -> int:
    value = int(value)
    if not 0 <= value <= 100:
        raise ValueError("设备设置百分比必须位于 0 到 100 之间")
    return value


def _first_bool(*values: Any) -> bool | None:
    """保留明确的 False，避免布尔值被 or 表达式吞掉。"""

    for value in values:
        if isinstance(value, bool):
            return value
    return None


def _json_safe(value: Any) -> Any:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_safe(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)
