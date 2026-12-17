"""应用和步骤使用同一套分类，独立保留轮次问题数与历史上报字段。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from hym.core.events import EventLevel
from hym.core.models import WorkflowResult, WorkflowStatus


@dataclass(slots=True)
class OutcomeCounts:
    succeeded: int = 0
    already_done: int = 0
    skipped: int = 0
    partial: int = 0
    failed: int = 0

    @property
    def completed(self) -> int:
        return self.succeeded + self.already_done

    def record(self, status: WorkflowStatus) -> None:
        if status is WorkflowStatus.SUCCESS:
            self.succeeded += 1
        elif status is WorkflowStatus.ALREADY_DONE:
            self.already_done += 1
        elif status is WorkflowStatus.SKIPPED:
            self.skipped += 1
        elif status is WorkflowStatus.PARTIAL:
            self.partial += 1
        else:
            self.failed += 1

    def fields(self, prefix: str) -> dict[str, int]:
        return {
            f"{prefix}_succeeded": self.succeeded,
            f"{prefix}_already_done": self.already_done,
            f"{prefix}_skipped": self.skipped,
            f"{prefix}_partial": self.partial,
            f"{prefix}_failed": self.failed,
        }

    def describe(self) -> str:
        return (
            f"成功 {self.succeeded}、已完成 {self.already_done}、跳过 {self.skipped}、"
            f"部分完成 {self.partial}、失败 {self.failed}"
        )


@dataclass(slots=True)
class CycleSummary:
    started_at: datetime
    apps: OutcomeCounts = field(default_factory=OutcomeCounts)
    steps: OutcomeCounts = field(default_factory=OutcomeCounts)
    issues: int = 0

    def fail_app(self) -> None:
        self.apps.failed += 1
        self.issues += 1

    def skip_app(self, *, issue: bool) -> None:
        self.apps.skipped += 1
        self.issues += int(issue)

    def record_workflow(self, result: WorkflowResult) -> dict[str, int | str]:
        self.apps.record(result.status)
        if result.status not in (WorkflowStatus.SUCCESS, WorkflowStatus.ALREADY_DONE):
            self.issues += 1
        local = OutcomeCounts()
        for step in result.steps:
            local.record(step.status)
        # app.finished 的成功数包含已完成，轮次事件则分别报告。
        return {
            "workflow_id": result.workflow_id,
            "duration_ms": max(0, int((result.finished_at - result.started_at).total_seconds() * 1000)),
            "step_total": len(result.steps),
            "step_succeeded": local.completed,
            "step_skipped": local.skipped,
            "step_partial": local.partial,
            "step_failed": local.failed,
        }

    def fields(self, now: datetime) -> dict[str, int]:
        return {
            "duration_ms": max(0, int((now - self.started_at).total_seconds() * 1000)),
            **self.apps.fields("app"),
            **self.steps.fields("step"),
            "app_completed": self.apps.completed,
            "issue_count": self.issues,
        }

    def outcome(self) -> tuple[str, EventLevel]:
        if not self.issues:
            return "success", EventLevel.INFO
        if self.apps.completed or self.apps.skipped or self.apps.partial:
            return "partial", EventLevel.WARNING
        return "failed", EventLevel.ERROR
