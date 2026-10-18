from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping


@dataclass(frozen=True, slots=True)
class FlowStepSettings:
    step: str
    enabled: bool = True
    max_attempts: int | None = None
    on_failure: str | None = None


@dataclass(frozen=True, slots=True)
class AppFlowSettings:
    # None 继承默认流程，空元组明确表示不执行任何业务步骤。
    steps: tuple[FlowStepSettings, ...] | None = None
    options: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AppFlowCatalog:
    apps: Mapping[str, AppFlowSettings] = field(default_factory=dict)
    devices: Mapping[str, Mapping[str, AppFlowSettings]] = field(default_factory=dict)

    def for_app(self, device_id: str, app_id: str) -> AppFlowSettings:
        common = self.apps.get(app_id, AppFlowSettings())
        override = self.devices.get(device_id, {}).get(app_id, AppFlowSettings())
        return AppFlowSettings(
            steps=common.steps if override.steps is None else override.steps,
            options={**common.options, **override.options},
        )


def load_app_flows(
    path: Path, configured_apps: Mapping[str, set[str]],
) -> AppFlowCatalog:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法读取 App 流程文件 {path}: {exc}") from exc
    root = _object(raw, str(path), {"apps", "devices"})
    apps_raw = _object(root.get("apps", {}), "apps")
    known_apps = set().union(*configured_apps.values())
    unknown = set(apps_raw) - known_apps
    if unknown:
        raise ValueError(f"App 流程包含未配置的应用: {'、'.join(sorted(unknown))}")
    apps = {app_id: _parse_app(value, f"apps.{app_id}") for app_id, value in apps_raw.items()}
    devices = {}
    for device_id, value in _object(root.get("devices", {}), "devices").items():
        if device_id not in configured_apps:
            raise ValueError(f"App 流程包含未配置的设备: {device_id}")
        device = _object(value, f"devices.{device_id}", {"apps"})
        overrides = _object(device.get("apps", {}), f"devices.{device_id}.apps")
        unknown = set(overrides) - configured_apps[device_id]
        if unknown:
            raise ValueError(f"设备 {device_id} 未配置应用: {'、'.join(sorted(unknown))}")
        devices[device_id] = {
            app_id: _parse_app(app, f"devices.{device_id}.apps.{app_id}")
            for app_id, app in overrides.items()
        }
    return AppFlowCatalog(apps, devices)


def _object(value: Any, location: str, allowed: set[str] | None = None) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{location} 必须是 JSON 对象")
    if allowed is not None and (unknown := set(value) - allowed):
        raise ValueError(f"{location} 包含未知字段: {'、'.join(sorted(unknown))}")
    return value


def _parse_app(value: Any, location: str) -> AppFlowSettings:
    raw = _object(value, location, {"description", "steps", "options"})
    if "description" in raw and not isinstance(raw["description"], str):
        raise ValueError(f"{location}.description 必须是文本")
    options = _object(raw.get("options", {}), f"{location}.options")
    if "steps" not in raw:
        return AppFlowSettings(options=options)
    if not isinstance(raw["steps"], list):
        raise ValueError(f"{location}.steps 必须是列表")
    steps = []
    names: set[str] = set()
    for index, value in enumerate(raw["steps"]):
        entry = f"{location}.steps[{index}]"
        step = _parse_step(value, entry)
        if step.step in names:
            raise ValueError(f"{entry} 步骤重复: {step.step}；同一步骤只能列出一次")
        names.add(step.step)
        steps.append(step)
    return AppFlowSettings(tuple(steps), options)


def _parse_step(value: Any, location: str) -> FlowStepSettings:
    if isinstance(value, str):
        raw = {"step": value}
    else:
        raw = _object(value, location, {"step", "enabled", "max_attempts", "on_failure"})
    name = raw.get("step")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{location}.step 必须是非空步骤名")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError(f"{location}.enabled 必须是 true 或 false")
    attempts = raw.get("max_attempts")
    if "max_attempts" in raw and (type(attempts) is not int or attempts < 1):
        raise ValueError(f"{location}.max_attempts 必须是大于零的整数")
    failure = raw.get("on_failure")
    if "on_failure" in raw and failure not in ("continue", "stop"):
        raise ValueError(f"{location}.on_failure 只能是 continue 或 stop")
    return FlowStepSettings(name, enabled, attempts, failure)
