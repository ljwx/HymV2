"""将实跑收据与业务事件关联；进程退出码不代替步骤结果。"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path


def read_lines(path: Path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def summarize(root: Path):
    rows = []
    for manifest in sorted(root.glob("*-manifest.jsonl")):
        device = manifest.name.removesuffix("-manifest.jsonl")
        events = read_lines(root / "events" / f"{device}.jsonl")
        for receipt in read_lines(manifest):
            start, end = (datetime.fromisoformat(receipt[key]) for key in ("started_at", "finished_at"))
            runs = {
                event["app_run_id"] for event in events
                if event["event_type"] == "app.started" and event.get("app_id") == receipt["app"]
                and start <= datetime.fromisoformat(event["occurred_at"]) <= end
            }
            selected = [event for event in events if event.get("app_run_id") in runs]
            steps = [{key: event.get(key) for key in ("step_id", "status", "message", "data", "artifacts")}
                     for event in selected if event["event_type"] == "step.finished"]
            finished = [event for event in selected if event["event_type"] == "app.finished"]
            architecture_events = Counter(event["event_type"] for event in selected if event["event_type"] in {
                "observation.failed", "observation.slow", "navigation.budget.exhausted",
                "navigation.task.failed",
                "navigation.popup.dismissed", "navigation.page.back_recovery",
                "navigation.app.relaunching", "navigation.activity.stuck",
                "content.swipe.failed", "content.swipe.unchanged", "content.swipe.no_progress",
                "content.recovery.no_progress",
                "reward.effort.content.stopped", "reward.effort.ad.skipped",
            })
            navigation_statuses = Counter(event.get("data", {}).get("navigation_status", "unknown")
                                          for event in selected if event["event_type"] == "navigation.task.result")
            rows.append({
                **receipt, "app_run_ids": sorted(runs), "receipt_valid": len(runs) == len(finished) == 1,
                "app_status": finished[-1]["status"] if finished else "missing",
                "signin": next((step for step in steps if step["step_id"] == "每日签到"), None),
                "content": dict(Counter(event["event_type"] for event in selected
                                        if event["event_type"] in {"content.item.finished", "content.item.skipped"})),
                "content_progress": next((step["data"] for step in steps if step["step_id"] == "浏览内容"), {}),
                "steps": steps,
                "architecture": {"events": dict(architecture_events),
                                 "navigation_statuses": dict(navigation_statuses)},
                "rewards": [event for event in selected if event["event_type"] in {
                    "reward.check_in.recorded", "reward.check_in.reconciled", "reward.claim.confirmed",
                    "reward.effort.ad.finished",
                }],
            })
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--expected", action="append", default=[], help="设备ID=预计收据数")
    args = parser.parse_args()
    rows = summarize(args.root)
    counts = Counter(row["device"] for row in rows)
    expected = {device: int(count) for device, count in (item.split("=") for item in args.expected)}
    payload = {"generated_at": datetime.now().astimezone().isoformat(), "counts": dict(counts),
               "statuses": dict(Counter(row["app_status"] for row in rows)), "runs": rows}
    if args.output:
        args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    print("| 设备 | 轮次 | App | 流程 | 签到 | 内容进度 | 失败步骤 | 秒 |")
    print("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for row in rows:
        content, signin = row["content"], row["signin"]
        progress = row["content_progress"]
        content_summary = (f'阅读 {progress["pages"]}/{progress.get("requested_pages", "?")} 页'
                           if "pages" in progress else
                           f'{content.get("content.item.finished", 0)}/{content.get("content.item.skipped", 0)}')
        failures = ", ".join(step["step_id"] for step in row["steps"]
                             if step["status"] in {"retryable_failure", "fatal", "no_progress"}) or "—"
        print(f'| {row["device"][:3]} | {row["round"]} | {row["app"]} | {row["app_status"]} | '
              f'{signin["status"] if signin else "未执行"} | '
              f'{content_summary} | '
              f'{failures} | {row["duration_seconds"]} |')
    print(json.dumps({"counts": dict(counts), "statuses": payload["statuses"]}, ensure_ascii=False))
    return 0 if (all(counts.get(device) == count for device, count in expected.items())
                 and all(row["receipt_valid"] for row in rows)) else 2


if __name__ == "__main__":
    raise SystemExit(main())
