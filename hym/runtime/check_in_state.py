"""签到的执行状态：提交资格来自每日账本，界面循环只负责观察和动作。"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hym.apps.specs import CheckInStageSpec
    from hym.runtime.context import AppContext

from hym.runtime.action_records import DailyActionStatus


class CorrectionDecision(str, Enum):
    WAIT = "wait"
    RETRY = "retry"
    STOP = "stop"


@dataclass
class CheckInExecution:
    context: AppContext
    stages: tuple[CheckInStageSpec, ...]
    executed: set[str] = field(default_factory=set)
    not_done_observations: set[str] = field(default_factory=set)
    correction: dict | None = None
    passive_observations: dict[str, set[str]] = field(default_factory=dict)
    last_stage_id: str | None = None
    intercept_retries: set[str] = field(default_factory=set)

    @property
    def committed(self) -> bool:
        return self.context.daily_action_status("check_in") is not DailyActionStatus.NOT_STARTED

    def pending_stages(self):
        if self.correction is not None:
            return tuple(stage for stage in self.stages if stage.commit_action)
        committed = self.committed
        return tuple(stage for stage in self.stages if stage.stage_id not in self.executed
                     and (not committed or stage.reopen_for_confirmation and not stage.commit_action))

    def submit(self, stage, button) -> bool | None:
        """账本不允许提交时返回 None，实际尝试后返回设备输入结果。"""
        record = self.context.action_records.read("check_in")
        if self.correction is not None:
            # 同一 App 的不同签到入口可能都显示“领取”，反证只适用于原提交。
            previous = record["details"]
            if (not self._can_correct(record)
                    or previous.get("stage_id", stage.stage_id) != stage.stage_id
                    or previous.get("target_id", button.target_id) != button.target_id):
                return None
        elif record["status"] != DailyActionStatus.NOT_STARTED.value or record["submission_attempts"]:
            return None

        def checkpoint() -> None:
            self.context.mark_daily_action(
                "check_in", DailyActionStatus.PENDING_CONFIRMATION,
                workflow_id="daily", step_id="每日签到",
                stage_id=stage.stage_id, target_id=button.target_id, correction=self.correction,
            )
            self.correction = None

        return self.context.actions.tap_resolved(button, before_input=checkpoint)

    @staticmethod
    def _can_correct(record):
        return (record["status"] in {DailyActionStatus.PENDING_CONFIRMATION.value, DailyActionStatus.UNCERTAIN.value}
                and not record.get("invalid") and not record.get("legacy_submission_count_unknown")
                and record["correction_attempts"] == 0
                and record["submission_attempts"] < 2)

    def observe_not_done(self, observation_id, **evidence) -> CorrectionDecision:
        if observation_id is not None:
            self.not_done_observations.add(observation_id)
        if len(self.not_done_observations) < 2:
            return CorrectionDecision.WAIT
        record = self.context.action_records.read("check_in")
        if not self._can_correct(record):
            return CorrectionDecision.STOP
        # 反证只允许本次重新定位提交按钮，按钮消失或额度耗尽时授权自然失效。
        self.correction = {
            "reason": "连续新观察明确显示今日仍未签到", "previous_status": record["status"],
            "observation_ids": sorted(self.not_done_observations), **evidence,
        }
        self.not_done_observations.clear()
        self.passive_observations.clear()
        return CorrectionDecision.RETRY

    def observe_passive(self, target_id, observation_id) -> int:
        observations = self.passive_observations.setdefault(target_id, set())
        if observation_id is not None:
            observations.add(observation_id)
        return len(observations)

    def defer_confirmation(self, *, reason: str, **evidence) -> float:
        cooldown = max(0.0, float(self.context.option("check_in_confirmation_cooldown_seconds", 1800)))
        retry_after = self.context.timing.clock.now().timestamp() + cooldown
        self.context.mark_daily_action(
            "check_in", DailyActionStatus.UNCERTAIN, workflow_id="daily", step_id="每日签到",
            reason=reason, confirmation_retry_after=retry_after, **evidence,
        )
        return retry_after

    def stage_executed(self, stage):
        self.executed.add(stage.stage_id)
        self.last_stage_id = stage.stage_id
        self.passive_observations.clear()

    def intercept_dismissed(self):
        """干扰可能截走打开面板的点击；仅给可重开的导航阶段一次恢复机会。"""
        stage_id, self.last_stage_id = self.last_stage_id, None
        stage = next((stage for stage in self.stages if stage.stage_id == stage_id), None)
        if (stage is not None and not stage.commit_action and stage.reopen_for_confirmation
                and stage_id not in self.intercept_retries):
            self.intercept_retries.add(stage_id)
            self.executed.discard(stage_id)
