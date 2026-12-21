from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
import re
from typing import Callable, Sequence, TypeVar

from hym.core.events import EventLevel
from hym.core.models import Observation, ObservationRequest, Point, SwipeGesture, SystemKey, UiTreeSource
from hym.core.ports import LocatorPort
from hym.core.pages import PageMatchResult, PageMatchStatus, PageSpec
from hym.core.targets import LocatorKind, ResolveResult, ResolveStatus, ResolvedTarget, TargetSpec
from hym.runtime.context import AppContext
from hym.runtime.safety import detect_app_risk
from hym.runtime.session import DeviceConnectionLost

_VISION_KINDS = {LocatorKind.OCR_TEXT, LocatorKind.IMAGE}
_UI_KINDS = {
    LocatorKind.UI_ID,
    LocatorKind.UI_TEXT,
    LocatorKind.UI_DESC,
    LocatorKind.UI_REGEX,
    LocatorKind.UI_QUERY,
}
_WaitResult = TypeVar("_WaitResult")


class ActionController:
    """把观察、定位、点击和必要日志收敛到一个入口。"""

    def __init__(self, context: AppContext, locator: LocatorPort) -> None:
        self.context = context
        self.locator = locator
        self._visual_read_failed = False

    def resolve(self, target: TargetSpec, timeout: float = 2.0) -> ResolveResult:
        if timeout > 0:
            timeout = max(timeout, float(self.context.option("locator_timeout_seconds", 0.0)))
        latest = ResolveResult(ResolveStatus.NOT_FOUND, message="尚未观察页面")
        primary, fallback = _locator_stages(target, self.locator)

        def evaluate(observation: Observation) -> ResolveResult | None:
            nonlocal latest
            # 原生优先；视觉轮才允许 OCR/图片及其后的坐标兜底。
            candidates = (primary, fallback) if observation.screenshot is not None or observation.ocr_texts else (primary,)
            for candidate in candidates:
                if candidate is None:
                    continue
                result = self.locator.resolve(candidate, observation)
                latest = _combine_results(latest, result)
                self.context.record_locator_result(target.target_id, latest, observation_id=observation.observation_id)
                if latest.found:
                    self._log_resolution(target, latest)
                    return latest
            return None

        self.wait_until((target,), evaluate, timeout=timeout, poll_interval=0.4)
        return latest

    def resolve_many(
        self,
        targets: Sequence[TargetSpec],
        *,
        include_screenshot: bool = False,
        include_ui_tree: bool | None = None,
        screenshot_max_size: int | None = None,
    ) -> tuple[TargetSpec, ResolveResult] | None:
        observation = self.observe(
            include_ui_tree=(
                _needs_ui_tree(targets)
                if include_ui_tree is None
                else include_ui_tree
            ),
            include_screenshot=include_screenshot,
            ui_tree_source=_tree_source(targets, self.context.observation_profile.ui_tree_source),
            screenshot_max_size=screenshot_max_size,
        )
        if observation is None:
            return None
        for target in targets:
            result = self.locator.resolve(target, observation)
            self.context.record_locator_result(target.target_id, result, observation_id=observation.observation_id)
            if result.found:
                self._log_resolution(target, result)
                return target, result
        return None

    def resolve_in(self, target: TargetSpec, observation: Observation) -> ResolveResult:
        result = self.locator.resolve(target, observation)
        self.context.record_locator_result(target.target_id, result, observation_id=observation.observation_id)
        if result.found:
            self._log_resolution(target, result)
        return result

    def wait_until(
        self,
        targets: Sequence[TargetSpec],
        evaluate: Callable[[Observation], _WaitResult | None],
        *,
        timeout: float,
        poll_interval: float = 1.0,
        visual_interval: float = 3.0,
    ) -> _WaitResult | None:
        previous_deadline = getattr(self, "_round_deadline", None)
        try:
            return self._wait_until(targets, evaluate, timeout=timeout, poll_interval=poll_interval,
                                    visual_interval=visual_interval)
        finally:
            self._round_deadline = previous_deadline

    def _wait_until(
        self, targets, evaluate, *, timeout, poll_interval, visual_interval,
    ):
        """等待控件/业务状态出现，命中即返回；一轮共用观察，视觉降频兜底。

        evaluate 只判断状态，不执行动作；None 表示继续等待。
        超时为零也观察一次，慢设备不增加正常命中的等待。
        """
        clock = self.context.timing.clock
        deadline = clock.now() + timedelta(seconds=max(0.0, timeout))
        next_visual = clock.now()
        visual_needed = self.needs_screenshot(targets)
        parent_deadline = getattr(self, "_round_deadline", None)
        first = True
        while True:
            if not first and clock.now() >= deadline:
                return None
            first = False
            # 控件轮询时长决定是否再读；一次采集使用独立、有上限的 I/O 预算。
            # 2 秒的控件等待不能取消慢设备正常耗时 3 秒的首次截图。
            self._round_deadline = clock.now() + timedelta(seconds=max(
                .1, float(self.context.option("observation_timeout_seconds", 12.0)),
            ))
            if parent_deadline is not None:
                self._round_deadline = min(self._round_deadline, parent_deadline)
            self.context.enforce_runtime_limit()
            observation = self.observe_for(targets, include_screenshot=False)
            if observation is not None:
                result = evaluate(observation)
                if result is not None:
                    return result
            if (visual_needed and (observation is None or observation.screenshot is None)
                    and not self._visual_read_failed
                    and (clock.now() >= next_visual or clock.now() >= deadline)):
                observation = self.with_screenshot(observation)
                if observation is not None:
                    result = evaluate(observation)
                    if result is not None:
                        return result
                next_visual = clock.now() + timedelta(seconds=max(0.1, visual_interval))
            remaining = (deadline - clock.now()).total_seconds()
            if remaining <= 0:
                return None
            self.context.timing.sleep(min(max(0.1, poll_interval), remaining))

    def wait_for_any(
        self, targets: Sequence[TargetSpec], *, timeout: float,
    ) -> tuple[TargetSpec, ResolveResult] | None:
        """共享一份页面观察，等待任意一个目标出现。"""
        def evaluate(observation: Observation):
            for target in targets:
                result = self.resolve_in(target, observation)
                if result.found:
                    return target, result
            return None

        return self.wait_until(targets, evaluate, timeout=timeout)

    def with_screenshot(self, observation: Observation | None) -> Observation | None:
        """同一判断轮补截图，不再重复读取界面树；页面已变时不复用旧节点。"""
        visual = self.observe(include_ui_tree=False, include_screenshot=True)
        if visual is not None and observation is not None and visual.activity == observation.activity:
            return replace(visual, ui_nodes=observation.ui_nodes)
        return visual

    def match_page(
        self,
        page: PageSpec,
        *,
        observation: Observation | None = None,
        extra_targets: Sequence[TargetSpec] = (),
        visual_fallback: bool = True,
    ) -> PageMatchResult:
        """先用包名、Activity 和 UI 信号判断，必要时再补一次视觉观察。"""

        targets = (*page.markers, *page.forbidden_markers, *extra_targets)
        profile = page.observation_profile or self.context.observation_profile
        current = observation or self.observe(
            include_ui_tree=_needs_ui_tree(targets),
            include_screenshot=False,
            ui_tree_source=profile.ui_tree_source,
            screenshot_max_size=profile.screenshot_max_size,
        )
        if current is None and visual_fallback and self.needs_screenshot(
            (*page.markers, *page.forbidden_markers)
        ):
            # 树读取失败也允许已声明的视觉信号降级，不能把“没有树”当成“没有页面”。
            current = self.observe(
                include_ui_tree=False,
                include_screenshot=True,
                ui_tree_source=profile.ui_tree_source,
                screenshot_max_size=profile.screenshot_max_size,
            )
        if current is None:
            return PageMatchResult(
                page.page_id,
                PageMatchStatus.OBSERVATION_FAILED,
                message="页面观察失败",
            )

        result = self._match_page_in(page, current)
        if (
            result.matched
            or result.message.startswith("前台包名不符")
            or result.message.startswith("Activity 不符")
            or not visual_fallback
            or current.screenshot is not None
            or not self.needs_screenshot((*page.markers, *page.forbidden_markers))
        ):
            return result

        visual = self.observe(
            include_ui_tree=False,
            include_screenshot=True,
            ui_tree_source=profile.ui_tree_source,
            screenshot_max_size=profile.screenshot_max_size,
        )
        if visual is None:
            return result
        if visual.activity == current.activity:
            # 同一判断只补视觉，复用已读结构；不让 OCR 降级再次支付树读取成本。
            visual = replace(visual, ui_nodes=current.ui_nodes)
        return self._match_page_in(page, visual)

    def _match_page_in(self, page: PageSpec, observation: Observation) -> PageMatchResult:
        activity = observation.activity
        if activity.package_name != page.package_name:
            return PageMatchResult(
                page.page_id,
                PageMatchStatus.NOT_MATCHED,
                observation,
                message=f"前台包名不符: {activity.package_name or '未知'}",
            )
        if page.activity_patterns and not any(
            re.search(pattern, activity.activity_name or "") for pattern in page.activity_patterns
        ):
            return PageMatchResult(
                page.page_id,
                PageMatchStatus.NOT_MATCHED,
                observation,
                message=f"Activity 不符: {activity.activity_name or '未知'}",
            )

        forbidden = tuple(
            target.target_id
            for target in page.forbidden_markers
            if self._page_marker_found(target, observation)
        )
        if forbidden:
            return PageMatchResult(
                page.page_id,
                PageMatchStatus.NOT_MATCHED,
                observation,
                forbidden_markers=forbidden,
                message="命中页面排除信号",
            )
        matched = tuple(
            target.target_id for target in page.markers if self._page_marker_found(target, observation)
        )
        status = (
            PageMatchStatus.MATCHED
            if len(matched) >= page.minimum_markers
            else PageMatchStatus.NOT_MATCHED
        )
        return PageMatchResult(
            page.page_id,
            status,
            observation,
            matched_markers=matched,
            message=(
                "页面识别成功"
                if status is PageMatchStatus.MATCHED
                else f"页面信号不足: {len(matched)}/{page.minimum_markers}"
            ),
        )

    def _page_marker_found(self, target: TargetSpec, observation: Observation) -> bool:
        # 坐标只是点击兜底。混合 target 也不能靠“坐标永远存在”证明页面身份。
        locators = tuple(locator for locator in target.locators if locator.kind is not LocatorKind.COORDINATE)
        return bool(locators) and self.resolve_in(replace(target, locators=locators), observation).found

    def needs_screenshot(self, targets: Sequence[TargetSpec]) -> bool:
        """仅在定位链确实启用了视觉能力时采集截图。"""

        return any(
            locator.kind in _VISION_KINDS and _locator_supported(self.locator, locator.kind)
            for target in targets
            for locator in target.locators
        )

    def tap_first(self, targets: Sequence[TargetSpec], *, timeout: float = 1.0) -> str | None:
        if not targets:
            return None
        resolved = self.wait_for_any(targets, timeout=timeout)
        if resolved is not None:
            target, result = resolved
            if result.target is not None and self.tap_resolved(result.target):
                return target.target_id
        return None

    def tap_resolved(
        self, target: ResolvedTarget, *, before_input: Callable[[], None] | None = None,
    ) -> bool:
        """额度检查通过后才写提交检查点，写入失败时不发送输入。"""
        self.context.enforce_action_limit("tap")
        point = self._touch_point(target)
        duration = self.context.timing.touch_duration()
        if before_input is not None:
            before_input()
        action = self.context.session.tap(point, duration)
        details = {
            "operation": "tap", "target_id": target.target_id,
            "strategy_id": target.strategy_id, "confidence": target.confidence,
            "observation_id": target.observation_id,
            "point": {"x": point.x, "y": point.y}, "duration_seconds": duration,
            "status": action.status.value, "message": action.message,
            "occurred_at": self.context.timing.clock.now().isoformat(),
        }
        self.context.recent_input_actions.append(details)
        self.context.emit(
            "action.tap.finished", "点击动作完成", f"点击目标: {target.target_id}",
            level=EventLevel.DEBUG, status=action.status.value, data=details,
        )
        return action.succeeded

    def exists(self, target: TargetSpec, timeout: float = 1.0) -> bool:
        return self.resolve(target, timeout).found

    def tap_target(self, target: TargetSpec, timeout: float = 2.0) -> bool:
        result = self.resolve(target, timeout)
        if not result.found or result.target is None:
            if target.required:
                self.context.emit(
                    "locator.not_found",
                    "目标定位失败",
                    f"未找到必要目标: {target.target_id}",
                    level=EventLevel.WARNING,
                    status="failed",
                    data={
                        "target_id": target.target_id,
                        "attempts": [
                            {
                                "strategy_id": attempt.strategy_id,
                                "status": attempt.status.value,
                                "elapsed_seconds": round(attempt.elapsed_seconds, 4),
                                "message": attempt.message,
                            }
                            for attempt in result.attempts
                        ],
                    },
                )
            return False
        return self.tap_resolved(result.target)

    def observe_for(
        self,
        targets: Sequence[TargetSpec],
        *,
        include_screenshot: bool,
    ) -> Observation | None:
        return self.observe(
            include_ui_tree=_needs_ui_tree(targets),
            include_screenshot=include_screenshot,
            ui_tree_source=_tree_source(targets, self.context.observation_profile.ui_tree_source),
        )

    def observe(
        self,
        *,
        include_ui_tree: bool,
        include_screenshot: bool,
        ui_tree_source: UiTreeSource = UiTreeSource.AUTO,
        screenshot_max_size: int | None = None,
    ) -> Observation | None:
        self.context.navigation_budget.check()
        if ui_tree_source is UiTreeSource.AUTO:
            ui_tree_source = self.context.observation_profile.ui_tree_source
        if screenshot_max_size is None:
            screenshot_max_size = self.context.observation_profile.screenshot_max_size
        started = self.context.timing.clock.now()
        read_timeout = max(0.1, float(self.context.option("observation_timeout_seconds", 12.0)))
        round_deadline = getattr(self, "_round_deadline", None)
        if round_deadline is not None:
            round_remaining = (round_deadline - started).total_seconds()
            if round_remaining <= 0:
                return None
            read_timeout = min(read_timeout, round_remaining)
        remaining = self.context.navigation_budget.remaining_seconds()
        if remaining is not None:
            read_timeout = min(read_timeout, remaining)
        result = self.context.session.observe(
            ObservationRequest(
                include_ui_tree=include_ui_tree,
                include_screenshot=include_screenshot,
                screenshot_max_size=screenshot_max_size,
                ui_tree_source=ui_tree_source,
                timeout_seconds=read_timeout,
            )
        )
        # 原生观察可能已经因空树降级截图；同一轮不要立即重做已失败的截图。
        # 下一个轮询仍会重新读，Activity 单独观察也不会沿用本次失败。
        self._visual_read_failed = (
            not result.succeeded
            and result.metadata.get("failure_kind") == "empty_visual_observation"
        )
        if result.succeeded:
            observation = result.observation
            self.context.navigation_budget.record_observation(observation)
            if self.context.safety.enabled and self.context.safety.risk_detection_enabled:
                # 常规流程只复用已经取得的 UI/OCR 文本，不为风控检测新增全屏 OCR。
                signal = detect_app_risk(observation)
                if signal is not None:
                    self.context.block_for_risk(signal)
            elapsed = (self.context.timing.clock.now() - started).total_seconds()
            if elapsed >= max(0.1, float(self.context.option("slow_observation_seconds", 3.0))):
                self.context.emit(
                    "observation.slow", "页面观察耗时较长",
                    "本次设备观察较慢，保留通道和耗时以定位等待成本",
                    level=EventLevel.WARNING, status="slow",
                    data={"duration_seconds": round(elapsed, 3),
                          "include_ui_tree": include_ui_tree, "include_screenshot": include_screenshot,
                          "ui_tree_source": ui_tree_source.value,
                          "activity": observation.activity.activity_name,
                          "warnings": observation.metadata.get("warnings", ()),
                          "phase_seconds": observation.metadata.get("phase_seconds", {})},
                )
            self.context.navigation_budget.check()
            return observation
        self.context.emit(
            "observation.failed",
            "页面观察失败",
            f"页面观察失败: {result.message or '未知原因'}",
            level=EventLevel.WARNING,
            status=result.status.value,
            data={"duration_seconds": round((self.context.timing.clock.now() - started).total_seconds(), 3),
                  "include_ui_tree": include_ui_tree, "include_screenshot": include_screenshot,
                  "failure_kind": result.metadata.get("failure_kind"),
                  "package_name": result.metadata.get("package_name"),
                  "activity": result.metadata.get("activity"),
                  "warnings": result.metadata.get("warnings", ()),
                  "phase_seconds": result.metadata.get("phase_seconds", {}),
                  "timeout_seconds": result.metadata.get("timeout_seconds")},
        )
        if getattr(self.context.session, "connection_exhausted", False):
            raise DeviceConnectionLost(result.message or "设备连接不可用")
        self.context.navigation_budget.check()
        return None

    def press(self, key: SystemKey) -> bool:
        self.context.enforce_action_limit("press")
        return self.context.session.press(key).succeeded

    def input_text(self, value: str) -> bool:
        if not value:
            return False
        self.context.enforce_action_limit("text")
        action = self.context.session.input_text(value)
        self.context.emit(
            "action.text_input.finished",
            "文本输入完成",
            "文本已写入当前输入框" if action.succeeded else "文本输入失败",
            level=EventLevel.DEBUG if action.succeeded else EventLevel.WARNING,
            status=action.status.value,
            # 只记录长度，避免好友消息进入日志或后续上报数据。
            data={"text_length": len(value)},
        )
        return action.succeeded

    def swipe_up(self) -> bool:
        settings = self.context.timing.settings
        x = self.context.random.uniform(settings.swipe_x_min, settings.swipe_x_max)
        gesture = SwipeGesture(
            Point(x, self.context.random.uniform(settings.swipe_up_start_min, settings.swipe_up_start_max)),
            Point(x, self.context.random.uniform(settings.swipe_up_end_min, settings.swipe_up_end_max)),
            self.context.timing.swipe_duration(),
        )
        return self.swipe(gesture)

    def swipe_down(self) -> bool:
        settings = self.context.timing.settings
        x = self.context.random.uniform(settings.swipe_x_min, settings.swipe_x_max)
        gesture = SwipeGesture(
            Point(x, self.context.random.uniform(settings.swipe_up_end_min, settings.swipe_up_end_max)),
            Point(x, self.context.random.uniform(settings.swipe_up_start_min, settings.swipe_up_start_max)),
            self.context.timing.swipe_duration(),
        )
        return self.swipe(gesture)

    def swipe(self, gesture: SwipeGesture) -> bool:
        """自定义方向也经过同一动作额度和设备输入通道。"""
        self.context.enforce_action_limit("swipe")
        return self.context.session.swipe(gesture).succeeded

    def _touch_point(self, target: ResolvedTarget) -> Point:
        offset = self.context.timing.settings.touch_offset_ratio
        if offset <= 0:
            return target.point
        if target.bounds is not None:
            offset = min(
                offset,
                (target.bounds.right - target.bounds.left) * 0.2,
                (target.bounds.bottom - target.bounds.top) * 0.2,
            )
        return Point(
            min(1.0, max(0.0, target.point.x + self.context.random.uniform(-offset, offset))),
            min(1.0, max(0.0, target.point.y + self.context.random.uniform(-offset, offset))),
        )

    def _log_resolution(self, target: TargetSpec, result: ResolveResult) -> None:
        if result.target is None:
            return
        first_strategy = min(target.locators, key=lambda item: item.priority).strategy_id
        if result.target.strategy_id != first_strategy:
            self.context.emit(
                "locator.fallback.succeeded",
                "降级定位成功",
                f"目标 {target.target_id} 使用备用策略定位成功",
                level=EventLevel.DEBUG,
                workflow_id=None,
                status="success",
                data={
                    "target_id": target.target_id,
                    "strategy_id": result.target.strategy_id,
                    "confidence": result.target.confidence,
                },
            )


def _locator_stages(target: TargetSpec, resolver: LocatorPort) -> tuple[TargetSpec | None, TargetSpec | None]:
    supported_vision = tuple(
        locator
        for locator in target.locators
        if locator.kind in _VISION_KINDS and _locator_supported(resolver, locator.kind)
    )
    if not supported_vision:
        locators = tuple(locator for locator in target.locators if locator.kind not in _VISION_KINDS)
        return (replace(target, locators=locators) if locators else None), None

    primary_locators = tuple(
        locator
        for locator in target.locators
        if locator.kind not in _VISION_KINDS and locator.kind is not LocatorKind.COORDINATE
    )
    fallback_locators = tuple(
        locator
        for locator in target.locators
        if (
            locator.kind in _VISION_KINDS
            and _locator_supported(resolver, locator.kind)
            or locator.kind is LocatorKind.COORDINATE
        )
    )
    primary = replace(target, locators=primary_locators) if primary_locators else None
    fallback = replace(target, locators=fallback_locators) if fallback_locators else None
    return primary, fallback


def _combine_results(first: ResolveResult, second: ResolveResult) -> ResolveResult:
    if second.found:
        return ResolveResult(second.status, second.target, first.attempts + second.attempts, second.message)
    return ResolveResult(ResolveStatus.NOT_FOUND, attempts=first.attempts + second.attempts, message=second.message)


def _locator_supported(resolver: LocatorPort, kind: LocatorKind) -> bool:
    supports = getattr(resolver, "supports", None)
    return bool(supports(kind)) if callable(supports) else True


def _tree_source(
    targets: Sequence[TargetSpec],
    default: UiTreeSource = UiTreeSource.AUTO,
) -> UiTreeSource:
    requested: set[UiTreeSource] = set()
    for target in targets:
        value = target.metadata.get("ui_tree_source")
        if value is None:
            continue
        requested.add(value if isinstance(value, UiTreeSource) else UiTreeSource(str(value)))
    if UiTreeSource.SYSTEM in requested:
        return UiTreeSource.SYSTEM
    if UiTreeSource.APPLICATION in requested:
        return UiTreeSource.APPLICATION
    return default


def _needs_ui_tree(targets: Sequence[TargetSpec]) -> bool:
    return any(locator.kind in _UI_KINDS for target in targets for locator in target.locators)
