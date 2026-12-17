"""Airtest 连接与可选的 Poco 会话。设备解锁由运行器显式请求。"""
from __future__ import annotations

from contextlib import suppress
import logging
from typing import Any

from hym.core.models import DeviceDescriptor


class AirtestConnection:
    device_ready = True

    def __init__(self, device: Any) -> None:
        self.dev = device
        self.poco = None
        self._globals = None
        self._previous_device = None

    def enable_poco(self) -> None:
        from airtest.core.helper import G
        from poco.drivers.android.uiautomation import AndroidUiautomationPoco

        # Poco 的 Airtest 输入通道需要当前进程绑定到同一台设备。
        self._globals = G
        self._previous_device = G._DEVICE
        G.DEVICE = self.dev
        self.poco = AndroidUiautomationPoco(
            device=self.dev, use_airtest_input=True, screenshot_each_action=False,
        )

    def disconnect(self) -> None:
        try:
            self.dev.disconnect()
        finally:
            if self._globals is not None and self._globals._DEVICE is self.dev:
                self._globals.DEVICE = self._previous_device
            self._globals = None
            self._previous_device = None

    def get_screen_size(self) -> tuple[int, int]:
        return self.dev.get_current_resolution()

    def start_app(self, package_name: str) -> None:
        self.dev.start_app(package_name)

    def stop_app(self, package_name: str) -> None:
        self.dev.stop_app(package_name)

    def get_top_activity(self) -> tuple[str, str]:
        component = self.dev.get_top_activity_name() or ""
        package, _, activity = component.partition("/")
        return package, activity

    def swipe_up_unlock(self) -> None:
        width, height = self.get_screen_size()
        self.dev.shell(f"input swipe {width // 2} {round(height * .8)} {width // 2} {round(height * .2)} 300")


def create_airtest_connection(descriptor: DeviceDescriptor) -> AirtestConnection:
    # SDK 的调试日志含 ADB 命令，可能包含用户输入。
    for name in ("airtest", "poco"):
        logging.getLogger(name).setLevel(logging.WARNING)
    from airtest.core.android import Android

    serial = descriptor.connection or descriptor.device_id
    connection = AirtestConnection(Android(serialno=serial, cap_method="ADBCAP"))
    try:
        if descriptor.metadata.get("poco_tree_read_attempts") != 0:
            connection.enable_poco()
        return connection
    except (Exception, KeyboardInterrupt):
        with suppress(Exception):
            connection.disconnect()
        raise
    finally:
        for name in tuple(logging.Logger.manager.loggerDict):
            if name.startswith(("airtest.", "poco.")):
                logging.getLogger(name).setLevel(logging.WARNING)
