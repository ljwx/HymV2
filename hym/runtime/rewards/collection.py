from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from hym.core.events import EventLevel
from hym.core.models import WorkflowStatus
from hym.runtime.context import AppContext
from hym.runtime.workflow import StepOutcome


def collection_unconfirmed(
    context: AppContext, step_id: str, message: str, *, reason_code: str,
    event_type: str = "reward.optional.unavailable",
) -> StepOutcome:
    outputs = {"collection_state": "unconfirmed", "reason_code": reason_code}
    context.emit(
        event_type,
        "信息采集未确认",
        message,
        level=EventLevel.WARNING,
        workflow_id="daily",
        step_id=step_id,
        status="no_progress", data=outputs,
    )
    return StepOutcome(WorkflowStatus.NO_PROGRESS, message, outputs)


def daily_attempt_count(recorded: object) -> int:
    if not isinstance(recorded, dict):
        return 0
    value = recorded.get("value")
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return max(0, value)
    return 0


def parse_amount_minor(value: str | None, scale: int) -> int | None:
    if not value:
        return None
    match = re.search(r"[-+]?\s*\d[\d,]*(?:\.\d+)?", value)
    if match is None:
        return None
    try:
        amount = Decimal(match.group(0).replace(" ", "").replace(",", ""))
        factor = Decimal(10) ** scale
        return int((amount * factor).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except InvalidOperation:
        return None


def format_minor(value: int, scale: int) -> str:
    if scale <= 0:
        return str(value)
    return f"{Decimal(value) / (Decimal(10) ** scale):.{scale}f}"
