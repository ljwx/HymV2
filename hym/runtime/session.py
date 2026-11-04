from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

from hym.core.config import RetrySettings
from hym.core.events import AutomationEvent, EventLevel
from hym.core.models import (
    ActionResult,
    ActionStatus,
    AppIdentity,
    DeviceDescriptor,
    HealthState,
    ObservationRequest,
    ObservationResult,
    Point,
    SwipeGesture,
    SystemKey,
)
from hym.core.ports import ClockPort, DeviceFactoryPort, DevicePort, EventSinkPort


class DeviceConnectionLost(RuntimeError):
    """Raised after bounded device reconnection attempts are exhausted."""


class DeviceSession:
    """维持长连接，仅在健康检查或动作失败后重连。"""

    def __init__(
        self,
        descriptor: DeviceDescriptor,
        factory: DeviceFactoryPort,
        events: EventSinkPort,
        clock: ClockPort,
        retry: RetrySettings,
    ) -> None:
        self.descriptor = descriptor
        self._factory = factory
        self._events = events
        self._clock = clock
        self._retry = retry
        self._device: DevicePort | None = None
        self._trace_id = uuid4().hex
        self._last_health_check = None
        self._connection_exhausted = False

    @property
    def connection_exhausted(self) -> bool:
        """当前进程的连接重试已耗尽，应由运行器结束本轮。"""

        return self._connection_exhausted

    @property
    def device(self) -> DevicePort:
        if self._device is None:
            self._device = self._factory.create(self.descriptor)
        return self._device

    def connect(self) -> bool:
        self._connection_exhausted = False
        for attempt in range(1, self._retry.connect_attempts + 1):
            self._emit(
                "device.connect.started",
                "设备连接开始",
                f"正在连接设备，第 {attempt} 次尝试",
                status="started",
                data={"attempt": attempt},
            )
            result = self.device.connect()
            if result.succeeded:
                self._last_health_check = self._clock.now()
                self._emit(
                    "device.connect.succeeded",
                    "设备连接成功",
                    "设备连接已建立",
                    status="success",
                    data={"attempt": attempt},
                )
                return True
            self._emit(
                "device.connect.failed",
                "设备连接失败",
                f"设备连接失败: {result.message or '未知原因'}",
                level=EventLevel.WARNING,
                status=result.status.value,
                data={"attempt": attempt, "retryable": result.retryable},
            )
            if not result.retryable:
                break
            if attempt < self._retry.connect_attempts:
                self._clock.sleep(self._retry.connect_backoff_seconds * attempt)
                self._replace_device()
        self._connection_exhausted = True
        return False

    def ensure_healthy(self) -> bool:
        if self._connection_exhausted:
            return False
        if self._device is None:
            return self.connect()
        now = self._clock.now()
        if self._last_health_check is not None:
            elapsed = (now - self._last_health_check).total_seconds()
            if self._retry.health_check_interval_seconds == 0 or elapsed < self._retry.health_check_interval_seconds:
                return True
        health = self.device.health_check()
        if health.state is HealthState.HEALTHY:
            self._last_health_check = now
            return True
        self._emit(
            "device.health.degraded",
            "设备连接异常",
            f"健康检查异常，准备重连: {health.message or health.state.value}",
            level=EventLevel.WARNING,
            status="failed",
            data={"health_state": health.state.value, **health.details},
        )
        return self.reconnect()

    def reconnect(self) -> bool:
        self._connection_exhausted = False
        for attempt in range(1, self._retry.reconnect_attempts + 1):
            self._emit(
                "device.reconnect.started",
                "设备重新连接",
                f"正在重新连接设备，第 {attempt} 次尝试",
                level=EventLevel.WARNING,
                status="started",
                data={"attempt": attempt},
            )
            self._replace_device()
            result = self.device.connect()
            if result.succeeded:
                self._last_health_check = self._clock.now()
                self._emit(
                    "device.reconnect.succeeded",
                    "设备重连成功",
                    "设备连接已经恢复",
                    status="success",
                    data={"attempt": attempt},
                )
                return True
            if not result.retryable:
                break
            if attempt < self._retry.reconnect_attempts:
                self._clock.sleep(self._retry.connect_backoff_seconds * attempt)
        self._emit(
            "device.reconnect.failed",
            "设备重连失败",
            "设备连接未能恢复，本轮任务将结束",
            level=EventLevel.ERROR,
            status="failed",
        )
        self._connection_exhausted = True
        return False

    def close(self) -> None:
        if self._device is None:
            return
        result = self._device.disconnect()
        self._emit(
            "device.disconnect.finished",
            "设备连接关闭",
            "设备连接已关闭" if result.succeeded else f"关闭连接失败: {result.message}",
            level=EventLevel.INFO if result.succeeded else EventLevel.WARNING,
            status=result.status.value,
        )
        self._device = None
        self._last_health_check = None

    def observe(self, request: ObservationRequest) -> ObservationResult:
        last_result = ObservationResult(ActionStatus.UNAVAILABLE, message="设备连接不可用", retryable=True)
        timeout = request.timeout_seconds if request.timeout_seconds is not None else 12.0
        deadline = self._clock.now() + timedelta(seconds=timeout)

        def timed_out():
            return ObservationResult(
                ActionStatus.TIMEOUT, message="设备观察及重试共用读取预算已用完", retryable=False,
                metadata={**last_result.metadata, "timeout_seconds": timeout},
            )

        for attempt in range(self._retry.observation_attempts):
            if self._clock.now() >= deadline:
                return timed_out()
            if not self.ensure_healthy():
                return last_result
            remaining = (deadline - self._clock.now()).total_seconds()
            if remaining <= 0:
                return timed_out()
            last_result = self.device.observe(replace(request, timeout_seconds=remaining))
            if self._clock.now() >= deadline and last_result.succeeded:
                return timed_out()
            if last_result.succeeded or not last_result.retryable:
                return last_result
            if self._clock.now() >= deadline:
                return timed_out()
            self._last_health_check = None
            if attempt + 1 < self._retry.observation_attempts and not self.reconnect():
                break
        return last_result

    def start_app(self, app: AppIdentity) -> ActionResult:
        result = self._perform(lambda device: device.start_app(app), retry_action=True)
        if not result.succeeded:
            return result
        volume = self.check_media_volume(app)
        return result if volume.succeeded else volume

    def check_media_volume(self, app: AppIdentity, *, phase: str = "launch_requested") -> ActionResult:
        """启动和收尾共用上限检查，保留原有更低的媒体音量。"""
        maximum = self.descriptor.metadata.get("media_volume_max_percent")
        if maximum is None:
            return ActionResult.success("check_media_volume")
        volume = self._perform(
            lambda device: device.set_media_volume(int(maximum), only_if_above=True), retry_action=True,
        )
        label = "任务收尾" if phase == "cycle_cleanup" else f"{app.display_name}启动后"
        self._emit(
            "device.volume.checked", "收尾检查音量" if phase == "cycle_cleanup" else "启动后检查音量",
            f"{label}媒体音量已限制到 {maximum}% 以内" if volume.succeeded
            else f"{label}音量检查失败: {volume.message}",
            level=EventLevel.INFO if volume.succeeded else EventLevel.WARNING,
            status=volume.status.value, data={"app_id": app.app_id, "phase": phase, **volume.data},
        )
        return volume

    def stop_app(self, app: AppIdentity) -> ActionResult:
        return self._perform(lambda device: device.stop_app(app), retry_action=False)

    def tap(self, point: Point, duration_seconds: float) -> ActionResult:
        return self._perform(lambda device: device.tap(point, duration_seconds), retry_action=False)

    def swipe(self, gesture: SwipeGesture) -> ActionResult:
        return self._perform(lambda device: device.swipe(gesture), retry_action=False)

    def press(self, key: SystemKey) -> ActionResult:
        return self._perform(lambda device: device.press(key), retry_action=False)

    def input_text(self, value: str) -> ActionResult:
        # 文本输入不是幂等动作，断线恢复后不能自动重放。
        return self._perform(lambda device: device.input_text(value), retry_action=False)

    def set_media_volume(self, percent: int) -> ActionResult:
        return self._perform(
            lambda device: device.set_media_volume(percent),
            retry_action=True,
        )

    def media_playback_state(self, package_name: str) -> int | None:
        if not self.ensure_healthy():
            return None
        try:
            return self.device.media_playback_state(package_name)
        except Exception:
            self._last_health_check = None
            return None

    def set_screen_brightness(self, percent: int) -> ActionResult:
        return self._perform(
            lambda device: device.set_screen_brightness(percent),
            retry_action=True,
        )

    def unlock(self) -> ActionResult:
        return self._perform(lambda device: device.unlock(), retry_action=True)

    def _perform(
        self,
        action: Callable[[DevicePort], ActionResult],
        *,
        retry_action: bool,
    ) -> ActionResult:
        if not self.ensure_healthy():
            return ActionResult.failure(
                "device_action",
                "设备连接不可用",
                status=ActionStatus.UNAVAILABLE,
            )
        result = action(self.device)
        if not result.succeeded:
            self._emit(
                "device.action.failed", "设备动作失败",
                f"{result.operation}执行失败: {result.message or result.status.value}",
                level=EventLevel.WARNING, status=result.status.value,
                data={"operation": result.operation, "retryable": result.retryable},
            )
        if result.succeeded or not result.retryable:
            return result

        # 点击等非幂等动作只恢复连接，不自动重放，避免重复领奖或重复跳转。
        self._last_health_check = None
        recovered = self.reconnect()
        if recovered and retry_action:
            return action(self.device)
        return result

    def _replace_device(self) -> None:
        if self._device is not None:
            try:
                self._device.disconnect()
            except Exception:
                pass
        self._device = self._factory.create(self.descriptor)
        self._last_health_check = None

    def _emit(
        self,
        event_type: str,
        event_name: str,
        message: str,
        *,
        level: EventLevel = EventLevel.INFO,
        status: str | None = None,
        data: dict | None = None,
    ) -> None:
        self._events.emit(
            AutomationEvent(
                event_type=event_type,
                event_name=event_name,
                trace_id=self._trace_id,
                device_id=self.descriptor.device_id,
                level=level,
                message=message,
                status=status,
                data=data or {},
            )
        )
