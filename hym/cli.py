from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path

from hym.apps.flow_preview import preview_app_flow, validate_app_flows
from hym.apps.registry import create_configured_registry
from hym.core.config import DeviceRunSettings, load_runtime_settings
from hym.core.control import TaskScope
from hym.runtime.recorder import run_manual_flow_recording
from hym.runtime.runner import clear_app_risk_blocks, run_device_from_config
from hym.runtime.supervisor import run_supervised


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Hym Android 自动任务运行器")
    parser.add_argument("--config", default="config/automation.json", help="运行配置文件")
    parser.add_argument("--device", action="append", default=[], help="只运行指定设备，可重复传入")
    parser.add_argument("--app", action="append", default=[], help="只运行指定 App，可重复传入")
    parser.add_argument("--once", action="store_true", help="每个 App 只执行一轮")
    parser.add_argument("--direct", action="store_true", help="不启用设备进程隔离，仅用于本地调试")
    parser.add_argument(
        "--scope",
        choices=("full", "check_in", "balance", "ad_reward", "main"),
        default="full",
        help="只执行指定业务范围；非 full 时必须配合 --once",
    )
    parser.add_argument(
        "--observe-only",
        action="store_true",
        help="只启动并保存当前页面，不执行点击、滑动或业务任务；必须配合 --once",
    )
    parser.add_argument(
        "--clear-risk-block",
        action="store_true",
        help="人工复核后清除指定 App 的风险熔断；必须指定一台设备和至少一个 --app",
    )
    parser.add_argument("--check-config", action="store_true", help="只校验配置，不连接设备")
    parser.add_argument("--show-flows", action="store_true", help="预览最终步骤和预算，不连接设备")
    parser.add_argument("--list-apps", action="store_true", help="列出已注册的 App 插件")
    parser.add_argument("--record-flow", metavar="名称", help="交互式记录一次真机新流程")
    parser.add_argument("--record-app", metavar="APP", help="流程所属 App 名称或 app_id，仅作记录")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if (args.scope != "full" or args.observe_only) and not args.once:
        raise ValueError("--scope 或 --observe-only 必须配合 --once 使用")
    if args.observe_only and args.scope != "full":
        raise ValueError("--observe-only 不能与非 full 的 --scope 同时使用")
    task_scope = TaskScope(args.scope)
    config_path = Path(args.config).resolve()
    settings = load_runtime_settings(config_path)
    if args.clear_risk_block:
        if len(args.device) != 1 or not args.app:
            raise ValueError("--clear-risk-block 必须指定一台设备和至少一个 --app")
        return clear_app_risk_blocks(config_path, args.device[0], args.app)
    if args.check_config:
        registry = create_configured_registry(
            config_path, (app.app_id for device in settings.devices for app in device.apps),
        )
        validate_app_flows(settings.devices, registry, include_disabled=True)
        print(f"配置校验成功: {config_path}")
        return 0
    if args.show_flows:
        devices = _select_flow_devices(settings.devices, args.device, args.app)
        registry = create_configured_registry(
            config_path, (app.app_id for device in devices for app in device.apps),
        )
        for device in devices:
            for app in device.apps:
                plugin = registry.get(app.app_id)
                if plugin is None:
                    raise ValueError(f"未注册 App: {app.app_id}")
                preview = preview_app_flow(plugin, app)
                status = "启用" if app.enabled else "停用"
                mode = "自定义顺序" if app.flow_steps is not None else "默认流程示例（含概率分支）"
                print(f"{device.descriptor.device_id} / {app.app_id}（{status}，{mode}）")
                print("  执行: " + (" → ".join(step.step_id for step in preview.definition.steps) or "不执行任何步骤"))
                print("  可选业务步骤: " + "、".join(preview.available_steps))
                if isinstance(app.flow_steps, tuple):
                    daily_content_limit = app.options.get("daily_content_time_budget_seconds")
                    daily_content_label = (
                        "未设置" if daily_content_limit is None else f"{daily_content_limit} 秒/天"
                    )
                    print(
                        f"  浏览预算: {app.options.get('content_time_budget_seconds', 180)} 秒/轮；"
                        f"每日浏览上限: {daily_content_label}；"
                        f"额外广告预算: {app.options.get('optional_ad_time_budget_seconds', 90)} 秒/天；"
                        f"导航总时限: {app.options.get('navigation_timeout_seconds', 60)} 秒/次；"
                        f"效率控制: {'开' if app.options.get('reward_efficiency_enabled', True) else '关'}"
                    )
                for step in preview.definition.steps:
                    if step.task_scope not in {TaskScope.SETUP, TaskScope.CLEANUP}:
                        failure = "继续" if step.continue_on_failure else "停止"
                        print(f"    {step.step_id}: 最多尝试 {step.max_attempts} 次，失败后{failure}")
        return 0
    if args.list_apps:
        configured_apps = (
            app.app_id
            for device in settings.devices
            for app in device.apps
            if app.enabled
        )
        registry = create_configured_registry(config_path, configured_apps)
        print("已注册应用: " + "、".join(registry.app_ids()))
        return 0
    if args.record_flow:
        selected = args.device or [settings.devices[0].descriptor.device_id]
        if len(selected) != 1:
            raise ValueError("手动流程记录一次只能选择一台设备")
        return run_manual_flow_recording(
            settings,
            device_id=selected[0],
            flow_name=args.record_flow,
            app_label=args.record_app,
        )
    if any(app.flow_steps is not None and app.enabled for device in settings.devices for app in device.apps):
        selected_ids = args.device or ([settings.devices[0].descriptor.device_id] if args.direct else [])
        devices = _select_flow_devices(settings.devices, selected_ids, args.app)
        registry = create_configured_registry(
            config_path, (app.app_id for device in devices for app in device.apps if app.enabled),
        )
        validate_app_flows(devices, registry)
    if args.direct:
        selected = args.device or [settings.devices[0].descriptor.device_id]
        if len(selected) != 1:
            raise ValueError("直接运行模式一次只能指定一台设备")
        return run_device_from_config(
            config_path,
            selected[0],
            args.once,
            app_ids=args.app,
            task_scope=task_scope,
            observe_only=args.observe_only,
        )
    return run_supervised(
        config_path,
        once=args.once,
        device_ids=args.device,
        app_ids=args.app,
        task_scope=task_scope,
        observe_only=args.observe_only,
    )


def _select_flow_devices(
    devices: tuple[DeviceRunSettings, ...], device_ids: list[str], app_ids: list[str],
) -> tuple[DeviceRunSettings, ...]:
    selected = tuple(device for device in devices if not device_ids or device.descriptor.device_id in device_ids)
    missing = set(device_ids) - {device.descriptor.device_id for device in selected}
    if missing:
        raise ValueError(f"配置中没有设备: {'、'.join(sorted(missing))}")
    if not app_ids:
        return selected
    missing = set(app_ids) - {app.app_id for device in selected for app in device.apps}
    if missing:
        raise ValueError(f"所选设备没有配置 App: {'、'.join(sorted(missing))}")
    return tuple(replace(device, apps=tuple(app for app in device.apps if app.app_id in app_ids)) for device in selected)
