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
    passive_observations: dict[str, set[str]] = field(default_factory=dict)
    last_stage_id: str | None = None
    intercept_retries: set[str] = field(default_factory=set)

    @property
    def committed(self) -> bool:
        return self.context.daily_action_status("check_in") is not DailyActionStatus.NOT_STARTED

    def pending_stages(self):
        committed = self.committed
        return tuple(stage for stage in self.stages if stage.stage_id not in self.executed
                     and (not committed or stage.reopen_for_confirmation and not stage.commit_action))

    def prepare_submission(self, stage, target) -> bool:
        record = self.context.action_records.read("check_in")
        if (self.committed or record.get("invalid")
                or record["submission_attempts"] >= 1 + min(1, record["correction_attempts"])):
            return False
        # 落盘成功后才能触碰设备；进程中断后仍由账本阻止重放。
        self.context.mark_daily_action(
            "check_in", DailyActionStatus.PENDING_CONFIRMATION,
            workflow_id="daily", step_id="每日签到",
            stage_id=stage.stage_id, target_id=target.target_id,
        )
        return True

    def observe_not_done(self, observation_id, **evidence) -> CorrectionDecision:
        if observation_id is not None:
            self.not_done_observations.add(observation_id)
        if len(self.not_done_observations) < 2:
            return CorrectionDecision.WAIT
        record = self.context.action_records.read("check_in")
        if record["correction_attempts"] >= 1 or record.get("invalid"):
            return CorrectionDecision.STOP
        self.context.action_records.correct(
            "check_in", reason="连续新观察明确显示今日仍未签到",
            previous_status=record["status"], **evidence,
        )
        # 持久化补交与本轮阶段释放由同一处负责，非提交阶段不重放。
        self.executed.difference_update(stage.stage_id for stage in self.stages if stage.commit_action)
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
