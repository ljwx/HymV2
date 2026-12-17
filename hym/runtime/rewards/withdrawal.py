from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date

from hym.apps.specs import AppSpec, WithdrawalSpec
from hym.core.models import SystemKey, WorkflowStatus
from hym.core.navigation import NavigationResult
from hym.runtime.context import AppContext
from hym.runtime.rewards.collection import (
    collection_unconfirmed, daily_attempt_count, format_minor, parse_amount_minor,
)
from hym.runtime.task_navigation import navigate_task_page
from hym.runtime.workflow import StepOutcome


def _has_daily_boolean(recorded: object) -> bool:
    return (
        isinstance(recorded, dict)
        and isinstance(recorded.get("value"), bool)
    )


@dataclass(frozen=True, slots=True)
class WithdrawalTask:
    """低频读取提现页，记录余额、提现档位及页面声明的要求。"""

    app_spec: AppSpec
    go_task_page: Callable[[AppContext], bool | NavigationResult]

    def run(self, context: AppContext) -> StepOutcome:
        spec = self.app_spec.withdrawal
        if spec is None:
            return StepOutcome.skipped("当前应用没有提现信息流程")
        if self._is_fresh(context, spec):
            return StepOutcome(WorkflowStatus.ALREADY_DONE, "提现信息仍在刷新周期内")
        decision = context.daily_value("withdrawal_refresh_decision")
        if _has_daily_boolean(decision):
            selected = decision["value"]
        else:
            probability = max(
                0.0,
                min(1.0, float(context.option("withdrawal_refresh_probability", 0.5))),
            )
            selected = context.random.random() < probability
            context.mark_daily("withdrawal_refresh_decision", selected)
        if not selected:
            return StepOutcome.skipped("今天未抽中提现信息更新")
        attempts = daily_attempt_count(
            context.daily_value("withdrawal_observation_attempted")
        )
        max_attempts = max(
            1, int(context.option("withdrawal_observation_attempts_per_day", 2))
        )
        if attempts >= max_attempts:
            return StepOutcome.skipped("今日提现信息采集次数已达上限，尚无有效快照")
        if context.ocr is None:
            return self._unavailable(context, "提现信息需要 OCR，但当前没有可用 OCR 引擎",
                                     reason_code="ocr_unavailable")
        context.mark_daily("withdrawal_observation_attempted", attempts + 1)
        navigation = navigate_task_page(context, self.go_task_page)
        if not navigation:
            return StepOutcome.navigation_failed("更新提现信息时无法进入任务页", navigation)

        opened = 0
        for entry in spec.entry_sequence:
            if not context.actions.tap_target(entry, timeout=2.0):
                self._close(context, opened)
                return self._unavailable(context, f"没有找到提现页面入口: {entry.target_id}",
                                         reason_code="entry_not_found")
            opened += 1
            context.wait_for_page(
                context.sample_seconds(
                    "withdrawal_page_wait_seconds",
                    max(1.0, spec.page_wait_seconds * 0.6),
                    max(1.0, spec.page_wait_seconds * 1.4),
                    default_center=spec.page_wait_seconds,
                )
            )

        for popup in spec.dismiss_popups:
            if popup.marker is not None and not context.actions.exists(popup.marker, timeout=1.0):
                continue
            if context.actions.tap_target(popup.close_target, timeout=1.0):
                context.timing.operation_delay()
        observation = context.actions.observe(include_ui_tree=False, include_screenshot=True)
        if observation is None or observation.screenshot is None:
            self._close(context, spec.close_back_count)
            return self._unavailable(context, "提现页面截图失败", reason_code="screenshot_unavailable")
        try:
            texts = context.ocr.recognize(observation.screenshot)
        except Exception as error:
            self._close(context, spec.close_back_count)
            return self._unavailable(context, f"提现页面 OCR 失败: {error}", reason_code="ocr_failed")

        amount_pattern = spec.available_amount_pattern or _default_available_amount_pattern(
            spec.unit
        )
        available = _first_amount_in_region(
            texts,
            spec.available_region,
            spec.scale,
            pattern=amount_pattern,
        )
        tiers, notes = _withdrawal_details(
            texts,
            spec.details_region or spec.minimum_region,
            spec.available_region,
            available,
            spec.scale,
            spec.max_tiers,
        )
        minimum = spec.minimum_amount_minor
        if spec.minimum_region is not None:
            detected = _minimum_amount_in_region(texts, spec.minimum_region, spec.scale)
            if detected is not None:
                minimum = detected
        if tiers:
            minimum = min(item["amount_minor"] for item in tiers)
        if available is None:
            self._close(context, spec.close_back_count)
            return self._unavailable(context, "没有识别到可提现余额", reason_code="fields_not_recognized")

        eligible = minimum is not None and available >= minimum
        data = {
            "business_date": context.business_date.isoformat(),
            "available_amount_minor": available,
            "minimum_amount_minor": minimum,
            "scale": spec.scale,
            "unit": spec.unit,
            "eligible": eligible,
            "tiers": tiers,
            "notes": notes,
        }
        context.state.set(
            context.namespace,
            "withdrawal:last",
            {**data, "captured_at": context.timing.clock.now().isoformat()},
        )
        summary = f"可提现 {format_minor(available, spec.scale)}{spec.unit}"
        if minimum is not None:
            summary += f"，门槛 {format_minor(minimum, spec.scale)}{spec.unit}"
        if tiers:
            summary += f"，已识别 {len(tiers)} 个档位"
        context.emit(
            "reward.withdrawal.snapshot",
            "提现信息更新",
            summary,
            workflow_id="daily",
            step_id="更新提现信息",
            status="success",
            data=data,
        )
        self._close(context, spec.close_back_count)
        return StepOutcome.success("提现信息更新完成", **data)

    @staticmethod
    def _unavailable(context: AppContext, message: str, *, reason_code: str) -> StepOutcome:
        return collection_unconfirmed(
            context, "更新提现信息", message, reason_code=reason_code,
            event_type="reward.withdrawal.unavailable",
        )

    @staticmethod
    def _is_fresh(context: AppContext, spec: WithdrawalSpec) -> bool:
        value = context.state.get(context.namespace, "withdrawal:last", {})
        if not isinstance(value, dict):
            return False
        try:
            captured_date = date.fromisoformat(str(value["business_date"]))
        except (KeyError, TypeError, ValueError):
            return False
        age = (context.business_date - captured_date).days
        return 0 <= age < spec.refresh_days and "tiers" in value and "notes" in value

    @staticmethod
    def _close(context: AppContext, count: int) -> None:
        for _ in range(count):
            context.actions.press(SystemKey.BACK)
            context.timing.operation_delay()


def _first_amount_in_region(
    texts,
    region,
    scale: int,
    *,
    pattern: str | None = None,
) -> int | None:
    items = sorted(
        (item for item in texts if _point_in_region(item.bounds.center, region)),
        key=lambda item: (item.bounds.top, item.bounds.left),
    )
    if pattern is None:
        return None
    matcher = re.compile(pattern)
    candidates = [_clean_ocr_text(item.text) for item in items]
    if len(candidates) > 1:
        candidates.append(" ".join(candidates))
    for candidate in candidates:
        match = matcher.search(candidate)
        if match is None:
            continue
        value = match.group(1) if match.lastindex else match.group(0)
        amount = parse_amount_minor(value, scale)
        if amount is not None:
            return amount
    return None


def _default_available_amount_pattern(unit: str) -> str:
    amount = r"(\d[\d,]*(?:\.\d+)?)"
    if unit:
        return rf"(?:可提现|现金余额|现金|余额)?\s*[¥￥]?\s*{amount}\s*{re.escape(unit)}"
    return rf"(?:可提现|现金余额|现金|余额)\s*[¥￥]?\s*{amount}"


def _minimum_amount_in_region(texts, region, scale: int) -> int | None:
    amounts = {
        amount
        for item in texts
        if _point_in_region(item.bounds.center, region)
        for amount in (parse_amount_minor(item.text, scale),)
        if amount is not None and amount >= 0
    }
    return min(amounts) if amounts else None


_TIER_AMOUNT = re.compile(r"(?:[¥￥]\s*)?(\d[\d,]*(?:\.\d+)?)\s*元")
_REQUIREMENT_WORDS = re.compile(
    r"需|须|满|连续|签到|天|次|新人|新用户|限|邀请|审核|到账|实名|银行卡|条件|要求"
)
_GENERIC_WITHDRAWAL_TEXT = re.compile(r"^(?:立即)?(?:去)?提现$|^选择$|^可提现$")


def _withdrawal_details(
    texts,
    region,
    available_region,
    available: int | None,
    scale: int,
    max_tiers: int,
) -> tuple[list[dict[str, object]], list[str]]:
    if region is None:
        return [], []
    items = sorted(
        (
            item
            for item in texts
            if _point_in_region(item.bounds.center, region)
            and not _point_in_region(item.bounds.center, available_region)
        ),
        key=lambda item: (item.bounds.top, item.bounds.left),
    )
    amount_items: list[tuple[object, int]] = []
    seen_amounts: set[int] = set()
    for item in items:
        match = _TIER_AMOUNT.search(_clean_ocr_text(item.text))
        amount = parse_amount_minor(match.group(1), scale) if match is not None else None
        if amount is None or amount < 0 or amount in seen_amounts:
            continue
        seen_amounts.add(amount)
        amount_items.append((item, amount))
    amount_items = sorted(amount_items, key=lambda pair: pair[1])[:max_tiers]

    assigned_ids: set[int] = set()
    tiers: list[dict[str, object]] = []
    amount_item_ids = {id(item) for item, _ in amount_items}
    for amount_item, amount in amount_items:
        requirement_parts: list[str] = []
        for item in items:
            if id(item) in amount_item_ids:
                continue
            text = _clean_ocr_text(item.text)
            if not text or _GENERIC_WITHDRAWAL_TEXT.fullmatch(text):
                continue
            center = item.bounds.center
            amount_center = amount_item.bounds.center
            nearest = min(
                amount_items,
                key=lambda pair: abs(pair[0].bounds.center.x - center.x),
            )[0]
            if nearest is not amount_item:
                continue
            if not amount_item.bounds.top - 0.03 <= center.y <= amount_item.bounds.bottom + 0.20:
                continue
            requirement_parts.append(text)
            assigned_ids.add(id(item))
        requirement = _join_detail_text(requirement_parts)
        tiers.append(
            {
                "amount_minor": amount,
                "balance_eligible": available is not None and available >= amount,
                "requirement": requirement,
            }
        )

    notes = []
    for item in items:
        if id(item) in amount_item_ids or id(item) in assigned_ids:
            continue
        text = _clean_ocr_text(item.text)
        if text and _REQUIREMENT_WORDS.search(text):
            notes.append(text)
    return tiers, _unique_texts(notes, limit=3)


def _clean_ocr_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()[:120]


def _join_detail_text(values: Sequence[str]) -> str:
    return " · ".join(_unique_texts(values, limit=3))[:240]


def _unique_texts(values: Sequence[str], *, limit: int) -> list[str]:
    result: list[str] = []
    for value in values:
        if value and value not in result:
            result.append(value)
        if len(result) >= limit:
            break
    return result


def _point_in_region(point, region) -> bool:
    return region.left <= point.x <= region.right and region.top <= point.y <= region.bottom
