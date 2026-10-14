from __future__ import annotations

from collections.abc import Callable, Mapping
import logging
import re
import subprocess
from time import monotonic, sleep
from typing import Any
from xml.etree import ElementTree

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


def _read_media_volume(device: Any) -> tuple[int, int, int]:
    output = str(device.shell("cmd media_session volume --stream 3 --get"))
    range_match = _MEDIA_VOLUME_RANGE.search(output)
    level_match = _MEDIA_VOLUME_LEVEL.search(output)
    if level_match is None:
        raise RuntimeError("无法读取媒体音量")
    minimum, maximum = (
        (0, 15)
        if range_match is None
        else (int(range_match.group(1)), int(range_match.group(2)))
    )
    return int(level_match.group(1)), minimum, maximum


def _decode_png_frame(raw: bytes) -> ImageFrame:
    import cv2
    import numpy as np

    image = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise RuntimeError("ADB 截图解码失败")
    return _to_image_frame(image)


def create_legacy_device_manager(descriptor: DeviceDescriptor):
    """按需加载旧设备实现，导入模块时不会连接手机。"""

    from device.DeviceInfo import DeviceInfo
    from device.DeviceManager import DeviceManager

    # Airtest 默认输出每条 ADB 命令，文本输入时可能泄露内容且日志噪声很大。
    logging.getLogger("airtest").setLevel(logging.WARNING)
    logging.getLogger("poco").setLevel(logging.WARNING)
    serial = descriptor.connection or descriptor.device_id
    return DeviceManager(DeviceInfo(serial))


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
        self._poco_tree_unavailable_until = 0.0
        self._poco_disabled = False

    @property
    def descriptor(self) -> DeviceDescriptor:
        return self._descriptor

    def connect(self) -> ActionResult:
        started = utc_now()
        try:
            if self._manager is None:
                self._prepare_poco_restart()
                self._manager = self._manager_factory(self.descriptor)
            if not getattr(self._manager, "device_ready", False):
                return ActionResult.failure(
                    "connect",
                    "设备未就绪",
                    started_at=started,
                    retryable=True,
                    status=ActionStatus.UNAVAILABLE,
                )
            self._enable_keep_awake(self._manager)
            return ActionResult.success("connect", started_at=started)
        except Exception as error:
            self._manager = None
            return ActionResult.failure("connect", str(error), started_at=started, retryable=True)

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
        manager.dev.wake()
        shell("settings put system screen_off_timeout 2147483647")

    def _restore_screen_timeout(self, manager: Any) -> None:
        shell = getattr(getattr(manager, "dev", None), "shell", None)
        if not callable(shell):
            return
        if self._screen_off_timeout is None:
            shell("settings delete system screen_off_timeout")
        else:
            shell(f"settings put system screen_off_timeout {self._screen_off_timeout}")
        self._screen_off_timeout = None

    def health_check(self) -> HealthReport:
        if self._manager is None or not getattr(self._manager, "device_ready", False):
            return HealthReport(HealthState.DISCONNECTED, message="设备未连接")
        try:
            activity = self._read_activity()
            self._manager.get_screen_size()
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
            width, height = manager.get_screen_size()
            position = (round(point.x * width), round(point.y * height))
            manager.dev.touch(position, duration=duration_seconds)

        return self._run_action("tap", execute)

    def swipe(self, gesture: SwipeGesture) -> ActionResult:
        def execute(manager) -> None:
            width, height = manager.get_screen_size()
            start = (round(gesture.start.x * width), round(gesture.start.y * height))
            end = (round(gesture.end.x * width), round(gesture.end.y * height))
            manager.dev.swipe(start, end, duration=gesture.duration_seconds)

        return self._run_action("swipe", execute)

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

    def set_media_volume(self, percent: int) -> ActionResult:
        percent = _bounded_percent(percent)

        def execute(manager) -> None:
            _, minimum, maximum = _read_media_volume(manager.dev)
            level = round(minimum + (maximum - minimum) * percent / 100)
            manager.dev.shell(f"cmd media_session volume --stream 3 --set {level}")
            actual, _, _ = _read_media_volume(manager.dev)
            if actual != level:
                key = "VOLUME_UP" if level > actual else "VOLUME_DOWN"
                for _ in range(abs(level - actual)):
                    manager.dev.keyevent(key)
                actual, _, _ = _read_media_volume(manager.dev)
            if actual != level:
                raise RuntimeError(f"媒体音量设置未生效: 当前 {actual}，目标 {level}")

        return self._run_action("set_media_volume", execute)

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
            manager.dev.wake()
            self._dismiss_emui_proximity_overlay(manager)
            if manager.dev.is_locked():
                manager.dev.unlock()
                manager.swipe_up_unlock()

        return self._run_action("unlock", execute)

    @staticmethod
    def _dismiss_emui_proximity_overlay(manager: Any) -> None:
        shell = getattr(manager.dev, "shell", None)
        if not callable(shell):
            return
        width, height = manager.get_screen_size()
        for _ in range(2):
            window_state = str(shell("dumpsys window windows"))
            if "Emui:ProximityWnd" not in window_state:
                return
            shell(
                "input swipe "
                f"{round(width * 0.50)} {round(height * 0.88)} "
                f"{round(width * 0.83)} {round(height * 0.88)} 450"
            )
            sleep(0.5)

    def observe(self, request: ObservationRequest) -> ObservationResult:
        if self._manager is None:
            return ObservationResult(ActionStatus.UNAVAILABLE, message="设备未连接", retryable=True)

        try:
            activity = self._read_activity()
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
                allow_partial_tree = bool(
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
                try:
                    if request.ui_tree_source is UiTreeSource.SYSTEM:
                        ui_nodes = tuple(self._dump_accessibility_tree())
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
                except Exception as error:
                    if not can_fallback_to_system:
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
                and bool(
                    self.descriptor.metadata.get(
                        "allow_partial_observation_on_ui_tree_failure",
                        False,
                    )
                )
            ):
                try:
                    screenshot = self._capture_screenshot(request.screenshot_max_size)
                except Exception as error:
                    warnings.append(f"截图失败: {error}")

            observation = Observation(
                device_id=self.descriptor.device_id,
                activity=activity,
                ui_nodes=ui_nodes,
                screenshot=screenshot,
                metadata={
                    "warnings": warnings,
                    "ui_tree_source": actual_tree_source.value if request.include_ui_tree else request.ui_tree_source.value,
                    "ui_tree_available": ui_tree_available,
                },
            )
            return ObservationResult(ActionStatus.SUCCESS, observation=observation)
        except Exception as error:
            return ObservationResult(ActionStatus.FAILED, message=str(error), retryable=True)

    def _capture_screenshot(self, max_size: int | None) -> ImageFrame:
        if not bool(self.descriptor.metadata.get("screenshot_via_adb_subprocess", False)):
            return _to_image_frame(self._manager.dev.snapshot(max_size=max_size))
        serial = self.descriptor.connection or self.descriptor.device_id
        timeout = max(
            1.0,
            float(self.descriptor.metadata.get("screenshot_timeout_seconds", 10.0)),
        )
        completed = subprocess.run(
            ["adb", "-s", serial, "exec-out", "screencap", "-p"],
            check=True,
            capture_output=True,
            timeout=timeout,
        )
        return _decode_png_frame(completed.stdout)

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
        except Exception as error:
            return ActionResult.failure(operation, str(error), started_at=started, retryable=True)

    def _read_activity(self) -> ActivityInfo:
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
        shell = getattr(self._manager.dev, "shell", None)
        if not callable(shell):
            raise RuntimeError("当前设备不支持原生 UI 树")
        command = f"uiautomator dump {_UI_DUMP_PATH} >/dev/null && cat {_UI_DUMP_PATH}"
        try:
            raw = shell(command)
            nodes = _flatten_accessibility_hierarchy(raw, self._manager.get_screen_size())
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
                    self._manager.get_screen_size(),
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
        for attempt in range(_POCO_TREE_READ_ATTEMPTS):
            try:
                nodes = _flatten_hierarchy(self._manager.poco.dump())
                if nodes:
                    return nodes
                raise RuntimeError("应用 UI 树为空")
            except Exception as error:
                last_error = error
                if attempt + 1 < _POCO_TREE_READ_ATTEMPTS:
                    sleep(_POCO_TREE_RETRY_DELAY_SECONDS)
        raise RuntimeError(
            f"应用 UI 树连续 {_POCO_TREE_READ_ATTEMPTS} 次获取失败: {last_error}"
        ) from last_error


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
