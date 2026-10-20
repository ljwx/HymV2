"""实跑期间只读截取失败后的屏幕；旁证与任务自己的判断现场分开保存。"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import shutil
import subprocess
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--adb", default=shutil.which("adb"))
    parser.add_argument("--expected", action="append", required=True, help="设备ID=预计收据数")
    parser.add_argument("--config", type=Path, help="读取设备的无线连接地址，业务 ID 保持不变")
    parser.add_argument("--task-pages", action="store_true", help="每个 App 每轮保留一张到达任务页后的旁证")
    args = parser.parse_args()
    expected = {device: int(count) for device, count in (item.split("=") for item in args.expected)}
    connections = {device: device for device in expected}
    if args.config:
        configured = json.loads(args.config.read_text())
        connections.update({item["device_id"]: item.get("connection") or item["device_id"]
                            for item in configured.get("devices", ()) if item["device_id"] in expected})
    if not args.adb:
        parser.error("未找到 adb")
    root = args.output / "failure-screens"
    root.mkdir(exist_ok=True)
    offsets = {}
    seen = set()
    # 只取启动之后的新事件；不能把现在的画面冒充已过去的失败现场。
    for device in expected:
        path = args.output / "events" / f"{device}.jsonl"
        offsets[device] = path.stat().st_size if path.exists() else 0
    deadline = time.monotonic() + 3 * 3600
    while time.monotonic() < deadline:
        done = True
        for device, count in expected.items():
            manifest = args.output / f"{device}-manifest.jsonl"
            done &= manifest.exists() and len(manifest.read_text().splitlines()) >= count
            path = args.output / "events" / f"{device}.jsonl"
            if not path.exists():
                continue
            with path.open() as source:
                source.seek(offsets[device])
                while line := source.readline():
                    if not line.endswith("\n"):
                        break
                    offsets[device] = source.tell()
                    event = json.loads(line)
                    kind = event["event_type"]
                    failed = kind == "step.finished" and (
                        event.get("status") in {"retryable_failure", "fatal", "no_progress"}
                        or event.get("step_id") == "每日签到" and event.get("status") == "skipped"
                    )
                    task_page = args.task_pages and kind == "navigation.task.result" and event.get("status") == "success"
                    if not failed and not task_page and kind not in {
                        "content.item.skipped", "navigation.budget.exhausted", "ad.recovery.required",
                    }:
                        continue
                    key = (device, event.get("app_run_id"), kind, None if task_page else event.get("step_id"))
                    if key in seen:
                        continue
                    seen.add(key)
                    label = re.sub(r"[^\w.-]", "_", f"{kind}-{event.get('step_id') or 'navigation'}")
                    stem = f"{device}-{event.get('app_id')}-{event.get('app_run_id', '')[:8]}-{label}"
                    receipt = {"trigger": event, "captured_at": datetime.now().astimezone().isoformat(),
                               "note": "触发事件之后的只读截图，不是任务实际判断的观察"}
                    try:
                        result = subprocess.run(
                            [args.adb, "-s", connections[device], "exec-out", "screencap", "-p"],
                            capture_output=True, timeout=12,
                        )
                        receipt["exit_code"] = result.returncode
                        if result.returncode == 0 and result.stdout.startswith(b"\x89PNG"):
                            (root / f"{stem}.png").write_bytes(result.stdout)
                    except (OSError, subprocess.TimeoutExpired) as error:
                        receipt.update(exit_code=-1, error=str(error))
                    receipt["captured_at"] = datetime.now().astimezone().isoformat()
                    (root / f"{stem}.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2))
                    print(json.dumps({"captured": stem, "exit_code": receipt["exit_code"]}, ensure_ascii=False), flush=True)
        if done:
            return 0
        time.sleep(.5)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
