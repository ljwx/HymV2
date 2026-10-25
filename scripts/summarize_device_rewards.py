"""按业务日核对确认回执和验证期间余额变化；不把余额差当成整日收入。"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo


def summarize(events, business_date, timezone="Asia/Shanghai"):
    zone = ZoneInfo(timezone)
    unique = {event["event_id"]: event for event in events}
    selected = sorted((event for event in unique.values()
                       if datetime.fromisoformat(event["occurred_at"]).astimezone(zone).date() == business_date),
                      key=lambda event: (datetime.fromisoformat(event["occurred_at"]), event["event_id"]))
    step_names = {event.get("step_run_id"): event.get("step_id") for event in selected
                  if event["event_type"] == "step.started" and event.get("step_run_id")}
    apps = defaultdict(list)
    wallets = defaultdict(list)
    excluded_balances = []
    for event in selected:
        if not event.get("app_id"):
            continue
        apps[event["device_id"], event["app_id"]].append(event)
        if event["event_type"] != "reward.balance.recorded" or event.get("status") != "success":
            continue
        if event.get("data", {}).get("business_date") != business_date.isoformat():
            continue
        # 修复前可能把滚动后的日期/任务奖励当成数字；保留原事件，核算时明确排除。
        evidence = event.get("data", {}).get("field_evidence", {})
        invalid_fields = [key for key, value in evidence.items()
                          if event["app_id"] in {"douyin", "baidu_lite", "baidu_audio"}
                          and re.fullmatch(
                              r"\d+\.\d{2}" if event["app_id"] == "douyin" and key == "cash"
                              else r"\d[\d,]*(?:\.\d+)?",
                              str(value.get("text", "")).strip(),
                          ) is None]
        if invalid_fields:
            excluded_balances.append({"event_id": event["event_id"], "device": event["device_id"],
                                      "app": event["app_id"], "invalid_fields": invalid_fields,
                                      "reason": "余额原始文字不符合金额格式，可能含遮挡、日期或任务文案"})
        wallet = "baidu_shared" if event["app_id"] in {"baidu_lite", "baidu_audio"} else event["app_id"]
        for asset in event.get("data", {}).get("balances", ()):
            if asset.get("asset_key") in invalid_fields:
                continue  # 按字段排除坏值，仍保留同帧中有独立原文的有效资产。
            if type(asset.get("amount_minor")) is not int or type(asset.get("scale")) is not int:
                continue
            key = event["device_id"], wallet, asset["asset_key"], asset["scale"], asset["unit"]
            wallets[key].append({
                "event_id": event["event_id"], "app_id": event["app_id"],
                "at": event["occurred_at"], "amount_minor": asset["amount_minor"],
                "baseline": step_names.get(event.get("step_run_id")) == "记录运行前余额",
            })
    app_rows = []
    for (device, app), rows in sorted(apps.items()):
        receipts = [row for row in rows if row["event_type"] == "reward.claim.confirmed"]
        signin = [row for row in rows if row["event_type"] in {
            "reward.check_in.recorded", "reward.check_in.reconciled",
        }]
        signin_states = {"check_in": False}
        for row in rows:
            action = row.get("data", {}).get("action_id", "check_in")
            if row["event_type"] in {"reward.check_in.recorded", "reward.check_in.reconciled"}:
                signin_states[action] = True
            elif row["event_type"] == "reward.check_in.cache_invalidated":
                signin_states[action] = False
            elif (row["event_type"] == "action.checkpoint.changed"
                  and action in {"check_in", "regular_check_in"}):
                signin_states[action] = row["data"].get("action_status") == "confirmed"
        app_rows.append({
            "device": device, "app": app,
            "run_statuses": dict(Counter(row.get("status") for row in rows if row["event_type"] == "app.finished")),
            "runtime_seconds": round(sum(row.get("data", {}).get("duration_ms", 0)
                                         for row in rows if row["event_type"] == "app.finished") / 1000, 2),
            "signin_confirmed": signin_states["check_in"], "signin_actions": signin_states,
            "signin_evidence": signin,
            "claim_receipts": dict(Counter(row.get("data", {}).get("reward_type", "unknown") for row in receipts)),
            "claim_event_ids": [row["event_id"] for row in receipts],
        })
    wallet_rows = []
    for (device, wallet, asset, scale, unit), snapshots in sorted(wallets.items()):
        baseline = next((row for row in snapshots if row["baseline"]), None)
        end = next((row for row in reversed(snapshots) if not row["baseline"]), None)
        comparable = (baseline is not None and end is not None
                      and datetime.fromisoformat(baseline["at"]) < datetime.fromisoformat(end["at"]))
        wallet_rows.append({
            "device": device, "wallet": wallet, "asset": asset, "scale": scale, "unit": unit,
            "baseline": baseline, "latest": end, "snapshot_count": len(snapshots),
            "observed_change_minor": end["amount_minor"] - baseline["amount_minor"] if comparable else None,
            "daily_income_minor": None,
            "note": "仅为观测区间余额变化，可能包含兑换、提现、延迟入账或识别误差；不是整日收入",
        })
    return {"business_date": business_date.isoformat(), "apps": app_rows, "wallets": wallet_rows,
            "excluded_balances": excluded_balances,
            "notes": ["没有同日领取前基线时不计算差额", "百度两款 App 按设备共享钱包去重",
                      "金币与现金分别展示，不套用固定汇率，也不相加为总收益",
                      "到账回执次数不是金融交易笔数；活动展示金额不作为已得收入"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("roots", type=Path, nargs="+")
    parser.add_argument("--date", type=date.fromisoformat, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    events = [json.loads(line) for root in args.roots for path in (root / "events").glob("*.jsonl")
              for line in path.read_text().splitlines() if line.strip()]
    payload = summarize(events, args.date)
    output = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(output)
    print(output, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
