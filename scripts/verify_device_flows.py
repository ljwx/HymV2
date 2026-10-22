"""顺序运行设备已启用的奖励流程，保存独立日志，不清空每日业务状态。"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from datetime import datetime
import json
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hym.adapters.local import AtomicJsonStateStore
from hym.apps.plugin import ComposedAppPlugin
from hym.apps.registry import AppRegistry, create_configured_registry
from hym.core.config import load_runtime_settings
from hym.core.app_flow import FlowStepSettings
from hym.core.control import TaskScope
from hym.runtime.runner import DeviceWorker


class VerificationWorker(DeviceWorker):
    def _run_cycle(self, **kwargs):
        # 单个 App 一次执行，不经过日程到期筛选和随机 App 切换。
        return super()._run_cycle(**{**kwargs, "force": True, "sequential": True})


@dataclass(frozen=True, slots=True)
class BalanceTrackingPlugin(ComposedAppPlugin):
    capture_baseline: bool = False

    def build_workflow(self, context):
        definition = ComposedAppPlugin.build_workflow(self, context)
        if not self.capture_baseline:
            return definition
        balance = next((step for step in definition.steps if step.step_id == "记录余额"), None)
        if balance is None:
            return definition
        # 在用户流程编排之后插入，只增加首轮基线；登录检查仍先执行。
        first_business = next((index for index, step in enumerate(definition.steps)
                               if step.task_scope not in {TaskScope.SETUP, TaskScope.CLEANUP}),
                              len(definition.steps))
        baseline = replace(balance, step_id="记录运行前余额", display_name="记录运行前余额",
                           required=False, max_attempts=1)
        return replace(definition, steps=(
            *definition.steps[:first_business], baseline, *definition.steps[first_business:],
        ))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=str(ROOT / "config/automation.json"))
    parser.add_argument("--device", required=True)
    parser.add_argument("--connection", help="本次复验使用的 ADB 地址；保留原设备 ID 和每日记录")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--app", action="append", default=[])
    parser.add_argument("--step", action="append", default=[], help="仅复验指定业务步骤，不修改流程文件；必须选择单个 App")
    parser.add_argument("--scope", choices=("full", "check_in", "balance", "ad_reward", "main"), default="full")
    parser.add_argument("--record-balances", action="store_true", help="首轮业务前记录余额，各轮结束刷新余额；不重置每日领取记录")
    parser.add_argument("--balance-baseline", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--one", help=argparse.SUPPRESS)
    parser.add_argument("--run-limit", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not 1 <= args.rounds <= 3:
        parser.error("验证轮次必须是 1–3")
    settings = load_runtime_settings(args.config)
    device = next(d for d in settings.devices if d.descriptor.device_id == args.device)
    if args.connection:
        device = replace(device, descriptor=replace(device.descriptor, connection=args.connection))
    apps = tuple(a for a in device.apps if a.enabled and a.app_id != "wechat"
                 and (not args.app or a.app_id in args.app))
    if not apps:
        parser.error("没有匹配到已启用奖励 App")
    if args.step and not args.one and len(apps) != 1:
        parser.error("指定业务步骤时必须通过 --app 选择单个 App")
    if args.one:
        app = next(a for a in apps if a.app_id == args.one)
        app = replace(app, options={**app.options, "daily_run_limit": args.run_limit})
        if args.record_balances:
            app = replace(app, options={**app.options, "record_balance_each_run": True})
        if args.step:
            app = replace(app, flow_steps=tuple(FlowStepSettings(step) for step in args.step))
        settings = replace(
            settings,
            safety=replace(settings.safety, daily_run_limit=args.run_limit),
            reporting=replace(settings.reporting, control_enabled=False),
            log_dir=args.output / "events",
        )
        registry = create_configured_registry(args.config, (app.app_id,))
        if args.record_balances:
            plugin = registry.get(app.app_id)
            if not isinstance(plugin, ComposedAppPlugin):
                parser.error("余额跟踪只适用于奖励 App 组合流程")
            registry = AppRegistry()
            registry.register(BalanceTrackingPlugin(plugin.spec, plugin.workflow, args.balance_baseline))
        return VerificationWorker(settings, replace(device, apps=(app,)), registry).run(
            once=True, task_scope=TaskScope(args.scope),
        )

    args.output.mkdir(parents=True, exist_ok=True)
    manifest = args.output / f"{args.device}-manifest.jsonl"
    if manifest.exists():
        parser.error(f"验证记录已存在，请使用新的输出目录: {manifest}")
    state = AtomicJsonStateStore(settings.state_dir / f"{args.device}.json")
    business_date = datetime.now().astimezone().date().isoformat()
    # 只为用户要求的额外验证冻结本次启动额度；不修改正式配置和已有领取记录。
    limits = {a.app_id: max(settings.safety.daily_run_limit, int(state.get(
        f"{args.device}:{a.app_id}", f"safety:{business_date}:run_count", {},
    ).get("count", 0)) + args.rounds) for a in apps}
    overall_status = 0
    for round_number in range(1, args.rounds + 1):
        for app in apps:
            log = args.output / f"{args.device}-r{round_number}-{app.app_id}.log"
            receipt = {
                "device": args.device, "round": round_number, "app": app.app_id,
                "connection": device.descriptor.connection,
                "scope": args.scope,
                "steps": args.step or None,
                "started_at": datetime.now().astimezone().isoformat(),
                "log": str(log), "run_limit": limits[app.app_id],
                "content_budget_seconds": app.options.get("content_time_budget_seconds", 180),
                "optional_ad_budget_seconds": app.options.get("optional_ad_time_budget_seconds", 90),
                "record_balances": args.record_balances,
                "balance_baseline": args.record_balances and round_number == 1,
            }
            print(json.dumps({**receipt, "event": "started"}, ensure_ascii=False), flush=True)
            started = time.monotonic()
            with log.open("x") as stream:
                result = subprocess.run([
                    sys.executable, str(Path(__file__).resolve()), "--config", args.config,
                    "--device", args.device, "--output", str(args.output),
                    "--one", app.app_id, "--run-limit", str(limits[app.app_id]),
                    "--scope", args.scope,
                    *(("--connection", args.connection) if args.connection else ()),
                    *(("--record-balances",) if args.record_balances else ()),
                    *(("--balance-baseline",) if args.record_balances and round_number == 1 else ()),
                    *(argument for step in args.step for argument in ("--step", step)),
                ], cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT)
            receipt.update(exit_code=result.returncode, duration_seconds=round(time.monotonic() - started, 2),
                           finished_at=datetime.now().astimezone().isoformat())
            with manifest.open("a") as stream:
                stream.write(json.dumps(receipt, ensure_ascii=False) + "\n")
            print(json.dumps({**receipt, "event": "finished"}, ensure_ascii=False), flush=True)
            if result.returncode == 2:
                overall_status = 2
            if result.returncode not in (0, 2):
                print("进程异常，停止此设备后续队列，先核对基础设施。", flush=True)
                return result.returncode
    return overall_status


if __name__ == "__main__":
    raise SystemExit(main())
