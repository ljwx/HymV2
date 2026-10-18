from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from random import Random
from types import SimpleNamespace

from hym.apps.plugin import ComposedAppPlugin
from hym.apps.registry import AppPlugin, AppRegistry
from hym.core.config import AppRunSettings, DeviceRunSettings
from hym.core.control import TaskScope
from hym.runtime.workflow import WorkflowDefinition


@dataclass(frozen=True, slots=True)
class FlowPreview:
    definition: WorkflowDefinition
    available_steps: tuple[str, ...]


def preview_app_flow(plugin: AppPlugin, settings: AppRunSettings) -> FlowPreview:
    """只构建步骤，不创建会话、状态文件或调用任何步骤处理器。"""
    def context(app_settings):
        return SimpleNamespace(
            settings=app_settings,
            option=lambda key, default: app_settings.options.get(key, default),
            random=Random(0),
        )

    if settings.flow_steps is not None and not isinstance(plugin, ComposedAppPlugin):
        raise ValueError(f"应用 {settings.app_id} 使用独立流程配置，暂不支持 app-flows.steps")
    if isinstance(plugin, ComposedAppPlugin):
        # 显式流程会提供完整任务集合，包含旧概率开关关闭的可选任务。
        catalog = plugin.workflow.build(context(replace(settings, flow_steps=())))
    else:
        catalog = plugin.build_workflow(context(settings))
    available = tuple(
        step.step_id for step in catalog.steps
        if step.task_scope not in {TaskScope.SETUP, TaskScope.CLEANUP}
    )
    return FlowPreview(plugin.build_workflow(context(settings)), available)


def validate_app_flows(
    devices: Iterable[DeviceRunSettings], registry: AppRegistry, *, include_disabled: bool = False,
) -> None:
    for device in devices:
        for app in device.apps:
            if app.flow_steps is None or (not app.enabled and not include_disabled):
                continue
            plugin = registry.get(app.app_id)
            if plugin is None:
                raise ValueError(f"未注册 App 流程: {app.app_id}")
            try:
                preview_app_flow(plugin, app)
            except ValueError as exc:
                raise ValueError(f"设备 {device.descriptor.device_id} / {app.app_id}: {exc}") from exc
