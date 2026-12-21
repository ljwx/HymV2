"""每日动作的唯一记录：提交、确认与纠正次数一起原子保存。"""
from __future__ import annotations

from enum import Enum

_MISSING = object()


class DailyActionStatus(str, Enum):
    NOT_STARTED = "not_started"
    PENDING_CONFIRMATION = "pending_confirmation"
    CONFIRMED = "confirmed"
    UNCERTAIN = "uncertain"


class ActionRecordError(RuntimeError):
    pass


class DailyActionRecords:
    VERSION = 1

    def __init__(self, context):
        self.context = context

    def read(self, action_id: str) -> dict:
        context = self.context
        raw = context.state.get(context.namespace, context.daily_key(f"action:{action_id}"), _MISSING)
        migrate_check_in = action_id == "check_in" and (
            raw is _MISSING or isinstance(raw, dict) and "schema_version" not in raw
        )
        completed = context.state.get(context.namespace, context.daily_key("check_in")) if migrate_check_in else None
        retried = context.state.get(context.namespace, context.daily_key("check_in_pending_retried")) if migrate_check_in else None
        if raw is _MISSING:
            record = self._new()
            if completed is not None:
                if isinstance(completed, dict) and completed.get("value") is True:
                    record.update(status=DailyActionStatus.CONFIRMED.value,
                                  completed_at=completed.get("recorded_at"),
                                  updated_at=completed.get("recorded_at"),
                                  details={"legacy_confirmation": dict(completed)})
                else:
                    record.update(status=DailyActionStatus.UNCERTAIN.value,
                                  details={"reason": "旧签到记录无法证明已完成", "legacy_confirmation": completed})
            if retried is not None:
                record["correction_attempts"] = 1
            if completed is not None or retried is not None:
                self._save(action_id, record)
            return record
        if not self._valid(raw):
            return {**self._new(), "status": DailyActionStatus.UNCERTAIN.value,
                    "invalid": True, "details": {"reason": "动作记录损坏或版本不受支持"}}
        record = {**self._new(), **raw, "details": dict(raw.get("details", {}))}
        # 旧版在补交前先重置状态，若此时进程中断，只能继续核实原提交。
        if (action_id == "check_in" and record["status"] == DailyActionStatus.NOT_STARTED.value
                and record["submission_attempts"]):
            record["status"] = DailyActionStatus.UNCERTAIN.value
        if "schema_version" not in raw:
            record["schema_version"] = self.VERSION
            if retried is not None:
                record["correction_attempts"] = max(1, record["correction_attempts"])
            if record["status"] == DailyActionStatus.CONFIRMED.value:
                record["completed_at"] = record.get("completed_at") or raw.get("updated_at")
            if record["status"] in {DailyActionStatus.PENDING_CONFIRMATION.value, DailyActionStatus.UNCERTAIN.value}:
                record["legacy_submission_count_unknown"] = True
            self._save(action_id, record)
        return record

    def update(self, action_id: str, status: DailyActionStatus, *, correction: dict | None = None, **details) -> dict:
        previous = self.read(action_id)
        if previous.get("invalid"):
            raise ActionRecordError("动作记录损坏或版本不受支持，已保留原记录并阻止覆盖")
        now = self.context.timing.clock.now().isoformat()
        record = {**previous, "status": status.value, "updated_at": now,
                  "details": {**previous["details"], **details} if status is DailyActionStatus.UNCERTAIN else details}
        if status is DailyActionStatus.PENDING_CONFIRMATION:
            record["submission_attempts"] += 1
            if correction is not None:
                # 补交与提交共用一次写入，不留下可在下一轮直接重放的未开始状态。
                record["correction_attempts"] += 1
                record["last_correction"] = {"at": now, **correction}
        record["completed_at"] = now if status is DailyActionStatus.CONFIRMED else None
        self._save(action_id, record)
        return record

    def correct(self, action_id: str, *, invalidate: bool = True, **details) -> dict:
        record = self.read(action_id)
        if record.get("invalid"):
            raise ActionRecordError("动作记录损坏，不能纠正提交状态")
        record = {**record, "updated_at": self.context.timing.clock.now().isoformat(),
                  "correction_attempts": record["correction_attempts"] + 1,
                  "last_correction": {"at": self.context.timing.clock.now().isoformat(), **details}}
        if invalidate:
            record.update(status=DailyActionStatus.NOT_STARTED.value, completed_at=None, details=details)
        self._save(action_id, record)
        return record

    def discard_non_submission(self, action_id, *, stage_id, target_id):
        """仅迁移能核对到非提交阶段的旧误记，不清空真实提交历史。"""
        record = self.read(action_id)
        details = record["details"]
        if (record.get("invalid") or details.get("stage_id") != stage_id
                or details.get("target_id") != target_id
                or record["status"] not in {DailyActionStatus.PENDING_CONFIRMATION.value,
                                             DailyActionStatus.UNCERTAIN.value}):
            raise ActionRecordError("旧检查点无法核对为非提交动作，保留原记录")
        record = {**record, "status": DailyActionStatus.NOT_STARTED.value,
                  "completed_at": None,
                  "submission_attempts": max(0, record["submission_attempts"] - 1),
                  "updated_at": self.context.timing.clock.now().isoformat(),
                  "details": {"reason": "旧检查点仅执行了非提交阶段",
                              "discarded_non_submission": dict(details)}}
        self._save(action_id, record)
        return record

    def _save(self, action_id, record):
        context = self.context
        context.state.set(context.namespace, context.daily_key(f"action:{action_id}"), record)

    @classmethod
    def _valid(cls, raw):
        if (not isinstance(raw, dict) or not isinstance(raw.get("status"), str)
                or raw["status"] not in DailyActionStatus._value2member_map_):
            return False
        if "schema_version" in raw and (type(raw["schema_version"]) is not int or raw["schema_version"] != cls.VERSION):
            return False
        return isinstance(raw.get("details", {}), dict) and all(
            type(raw.get(key, 0)) is int and raw.get(key, 0) >= 0
            for key in ("correction_attempts", "submission_attempts")
        )

    @classmethod
    def _new(cls):
        return {"schema_version": cls.VERSION, "status": DailyActionStatus.NOT_STARTED.value,
                "details": {}, "correction_attempts": 0, "submission_attempts": 0,
                "updated_at": None, "completed_at": None, "last_correction": None}
