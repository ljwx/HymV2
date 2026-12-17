from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from hym.apps.specs import AppSpec, BalanceAssetSpec
from hym.core.models import SystemKey, WorkflowStatus
from hym.core.navigation import NavigationResult
from hym.core.targets import TargetSpec
from hym.runtime.context import AppContext
from hym.runtime.rewards.collection import (
    collection_unconfirmed, daily_attempt_count, format_minor, parse_amount_minor,
)
from hym.runtime.task_navigation import navigate_task_page
from hym.runtime.workflow import StepOutcome


@dataclass(frozen=True, slots=True)
class BalanceTask:
    """记录单个 App 当天的余额证据。"""

    app_spec: AppSpec
    go_task_page: Callable[[AppContext], bool | NavigationResult]

    def run(self, context: AppContext) -> StepOutcome:
        recorded = context.daily_value("balance")
        option = getattr(context, "option", lambda _key, default: default)
        record_each_run = bool(option("record_balance_each_run", False))
        if not record_each_run and _has_recorded_balance(recorded):
            return StepOutcome(WorkflowStatus.ALREADY_DONE, "今天已经记录过余额")
        spec = self.app_spec.balance
        if spec is None:
            return StepOutcome.skipped("当前应用没有余额流程")
        attempted = context.daily_value("balance_observation_attempted")
        attempt_count = daily_attempt_count(attempted)
        max_attempts = max(1, int(option("balance_observation_attempts_per_day", 1)))
        if not record_each_run and attempt_count >= max_attempts:
            return StepOutcome.skipped("今日余额采集次数已达上限，尚无有效记录")
        navigation_failures = daily_attempt_count(
            context.daily_value("balance_navigation_failed")
        )
        navigation_limit = max(1, int(option("balance_navigation_attempts_per_day", 3)))
        # 其他任务在本轮重新验收了任务页时，允许余额走正常导航复核。
        # 不清空累计失败；复核再次失败会写入失败结果，后续仍受上限约束。
        previous_navigation = context.step_progress("navigation.task").get("last_result")
        recovered = isinstance(previous_navigation, NavigationResult) and previous_navigation.reached
        if navigation_failures >= navigation_limit and not recovered:
            return StepOutcome.skipped("今日余额页面导航失败次数已达上限，保留采集额度")
        navigation = navigate_task_page(context, self.go_task_page)
        if not navigation:
            context.mark_daily("balance_navigation_failed", navigation_failures + 1)
            return StepOutcome.navigation_failed("记录余额时无法进入任务页", navigation)
        if not record_each_run:
            context.mark_daily("balance_observation_attempted", attempt_count + 1)
        if spec.enter_target is not None:
            if not context.actions.tap_target(spec.enter_target, timeout=2.0):
                return collection_unconfirmed(context, "记录余额", "没有找到余额页面入口",
                                               reason_code="entry_not_found")
            if spec.enter_wait_seconds is None:
                context.wait_for_page()
            else:
                context.wait_for_page(spec.enter_wait_seconds)
        if spec.assets:
            return self._record_assets(context, spec.assets, spec.close_with_back, spec.page_marker)
        if spec.page_marker is not None and not context.actions.exists(
            spec.page_marker,
            timeout=3.0,
        ):
            return collection_unconfirmed(
                context,
                "记录余额",
                "进入余额页面后没有找到页面标记",
                reason_code="page_not_recognized",
            )

        assert spec.balance_target is not None
        result = context.actions.resolve(spec.balance_target, timeout=3.0)
        if not result.found or result.target is None:
            return collection_unconfirmed(context, "记录余额", "没有识别到余额区域",
                                           reason_code="fields_not_recognized")
        artifacts = ()
        value = result.target.evidence or ""
        if spec.screenshot_only or re.search(r"\d", value) is None:
            artifacts = context.diagnostics.capture(f"{self.app_spec.identity.app_id}-balance")
            if not artifacts:
                return StepOutcome.failure("余额需要截图留证，但未能保存证据")
            value = "页面截图"
        amount_minor = parse_amount_minor(value, spec.scale)
        balances = [] if amount_minor is None else [
            {
                "asset_key": spec.asset_key,
                "asset_label": spec.asset_label,
                "amount_minor": amount_minor,
                "scale": spec.scale,
                "unit": spec.unit,
            }
        ]
        data = {
            "business_date": context.business_date.isoformat(),
            "value": value,
            "balances": balances,
        }
        context.mark_daily(
            "balance",
            {**data, "artifacts": [artifact.uri for artifact in artifacts]},
        )
        context.emit(
            "reward.balance.recorded",
            "余额记录完成",
            f"今日余额已记录: {value}",
            workflow_id="daily",
            step_id="记录余额",
            status="success",
            data=data,
            artifacts=artifacts,
        )
        if spec.close_with_back:
            context.actions.press(SystemKey.BACK)
        return StepOutcome(
            WorkflowStatus.SUCCESS,
            "余额记录完成",
            {"value": value, "balances": balances},
            artifacts,
        )

    def _record_assets(
        self,
        context: AppContext,
        assets: tuple[BalanceAssetSpec, ...],
        close_with_back: bool,
        page_marker: TargetSpec | None = None,
    ) -> StepOutcome:
        targets = (*(asset.target for asset in assets), *((page_marker,) if page_marker else ()))
        observation = context.actions.observe_for(
            targets,
            include_screenshot=True,
        )
        if observation is None or observation.screenshot is None:
            return collection_unconfirmed(context, "记录余额", "余额页面截图失败",
                                           reason_code="screenshot_unavailable")
        if page_marker is not None and not context.actions.resolve_in(page_marker, observation).found:
            last_observation = observation
            def ready(current):
                nonlocal last_observation
                if current.screenshot is not None:
                    last_observation = current
                return current if context.actions.resolve_in(page_marker, current).found else None
            observation = context.actions.wait_until(targets, ready, timeout=3.0)
            if observation is not None and observation.screenshot is None:
                observation = context.actions.observe_for(targets, include_screenshot=True)
                if observation is not None and observation.screenshot is not None:
                    last_observation = observation
            if (observation is None or observation.screenshot is None
                    or not context.actions.resolve_in(page_marker, observation).found):
                artifacts = ()
                if bool(getattr(context, "option", lambda _key, default: default)("record_balance_each_run", False)):
                    artifacts = context.diagnostics.capture(
                        f"{self.app_spec.identity.app_id}-余额页面未确认", observation=last_observation,
                        metadata={"reason_code": "page_not_recognized"},
                    )
                outcome = collection_unconfirmed(
                    context, "记录余额", "进入余额页面后没有找到页面标记",
                    reason_code="page_not_recognized",
                )
                return StepOutcome(outcome.status, outcome.message, outcome.outputs, artifacts)

        def read_fields(current):
            values, field_evidence, missing = [], {}, []
            for asset in assets:
                result = context.actions.resolve_in(asset.target, current)
                evidence = result.target.evidence if result.found and result.target is not None else None
                amount_minor = parse_amount_minor(evidence, asset.scale)
                if amount_minor is None:
                    missing.append(asset.asset_label)
                    continue
                values.append({
                    "asset_key": asset.asset_key, "asset_label": asset.asset_label,
                    "amount_minor": amount_minor, "scale": asset.scale, "unit": asset.unit,
                })
                field_evidence[asset.asset_key] = {
                    "text": evidence, "strategy_id": result.target.strategy_id,
                }
            return values, field_evidence, missing

        values, field_evidence, missing = read_fields(observation)
        if missing:
            # 金额翻动动画可能暂时叠字；仅缺字段时复用控件等待，正常命中不多读。
            # 每次整帧重读全部字段，不能把不同帧的金币与现金拼成一次余额。
            last_observation = observation
            def fields_ready(current):
                nonlocal last_observation, values, field_evidence, missing
                if current.activity.package_name != self.app_spec.identity.package_name:
                    return False  # 已离开本 App，停止等待，不把另一页面金额记入余额。
                if (current.screenshot is None
                        or page_marker is not None and not context.actions.resolve_in(page_marker, current).found):
                    return None
                last_observation = current
                values, field_evidence, missing = read_fields(current)
                return current if not missing else None
            context.actions.wait_until(targets, fields_ready, timeout=3.0, visual_interval=.5)
            observation = last_observation
        data = {
            "business_date": context.business_date.isoformat(),
            "balances": values,
            "field_evidence": field_evidence,
        }
        artifacts = ()
        if bool(getattr(context, "option", lambda _key, default: default)("record_balance_each_run", False)):
            # 连续余额用于收益核对，保存实际读取帧，避免仅剩无法复查的 OCR 数字。
            # 复用已有观察，不额外请求手机截图。
            artifacts = context.diagnostics.capture(
                f"{self.app_spec.identity.app_id}-余额核对", observation=observation, metadata=data,
            )
        if missing:
            outcome = collection_unconfirmed(
                context, "记录余额", f"没有识别到余额字段: {'、'.join(missing)}",
                reason_code="fields_not_recognized",
            )
            return StepOutcome(outcome.status, outcome.message, outcome.outputs, artifacts)
        context.mark_daily("balance", data)
        summary = "，".join(
            f"{item['asset_label']} {format_minor(int(item['amount_minor']), int(item['scale']))}{item['unit']}"
            for item in values
        )
        context.emit(
            "reward.balance.recorded",
            "余额记录完成",
            f"今日余额已记录: {summary}",
            workflow_id="daily",
            step_id="记录余额",
            status="success",
            data=data,
            artifacts=artifacts,
        )
        if close_with_back:
            context.actions.press(SystemKey.BACK)
        return StepOutcome(WorkflowStatus.SUCCESS, "余额记录完成", {"balances": values}, artifacts)


def _has_recorded_balance(recorded: object) -> bool:
    if not isinstance(recorded, dict):
        return False
    value = recorded.get("value")
    if not isinstance(value, dict):
        return False
    return bool(value.get("balances") or value.get("value"))
