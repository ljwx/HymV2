"""适配已有 App 导航，并统一向业务暴露结构化结果。"""
from __future__ import annotations

from collections.abc import Callable

from hym.core.navigation import NavigationResult, NavigationStatus


def record_navigation(context, result: NavigationResult) -> NavigationResult:
    context.step_progress("navigation.task")["last_result"] = result
    return result


def navigate_task_page(context, navigator: Callable) -> NavigationResult:
    progress = context.step_progress("navigation.task")
    progress.pop("last_result", None)
    returned = navigator(context)
    if isinstance(returned, NavigationResult):
        result = returned
    elif returned:
        result = NavigationResult(NavigationStatus.REACHED)
    else:
        result = progress.get("last_result")
        # App 包装可能在公共导航成功后验收失败，不能沿用内层的成功。
        if not isinstance(result, NavigationResult) or result.reached:
            result = NavigationResult(NavigationStatus.UNKNOWN, "任务页未通过最终验收")
    record_navigation(context, result)
    context.emit(
        "navigation.task.result", "任务页导航结果", result.message or "已到达任务页",
        workflow_id="daily", status="success" if result.reached else "failed",
        data={"navigation_status": result.status.value},
    )
    return result
