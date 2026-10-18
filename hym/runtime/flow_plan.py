from __future__ import annotations

from dataclasses import replace

from hym.core.app_flow import FlowStepSettings
from hym.core.control import TaskScope
from hym.runtime.workflow import WorkflowDefinition


def apply_app_flow(
    definition: WorkflowDefinition, plan: tuple[FlowStepSettings, ...] | None,
) -> WorkflowDefinition:
    """只编排业务步骤，沿用原处理器、任务范围和每日领取检查点。"""
    if plan is None:
        return definition
    fixed = {TaskScope.SETUP, TaskScope.CLEANUP}
    available = {step.step_id: step for step in definition.steps if step.task_scope not in fixed}
    selected = []
    seen = set()
    for item in plan:
        if item.step in seen:
            raise ValueError(f"步骤重复: {item.step}")
        seen.add(item.step)
        if item.step not in available:
            raise ValueError(
                f"{definition.display_name} 不支持业务步骤: {item.step}；"
                f"可用步骤: {'、'.join(available)}"
            )
        if not item.enabled:
            continue
        step = available[item.step]
        overrides = {}
        if item.max_attempts is not None:
            overrides["max_attempts"] = item.max_attempts
        if item.on_failure is not None:
            overrides["continue_on_failure"] = item.on_failure == "continue"
            if item.on_failure == "stop":
                overrides["required"] = True
        selected.append(replace(step, **overrides))
    # 没有业务时不启动 App，也就不需要运行清理步骤。
    steps = () if not selected else (
        *(step for step in definition.steps if step.task_scope is TaskScope.SETUP),
        *selected,
        *(step for step in definition.steps if step.task_scope is TaskScope.CLEANUP),
    )
    return replace(definition, steps=steps)
