from __future__ import annotations

from hym.runtime.navigation_budget import capture_navigation_failure, navigation_operation

import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import timedelta

from hym.apps.specs import AppSpec, PopupDismissSpec
from hym.core.events import EventLevel
from hym.core.navigation import NavigationResult, NavigationStatus
from hym.core.models import Observation, Rect, SystemKey
from hym.core.pages import PageMatchResult, PageMatchStatus, PageSpec
from hym.core.targets import LocatorKind, LocatorSpec, ResolvedTarget, TargetSpec
from hym.runtime.context import AppContext
from hym.runtime.permissions import PERMISSION_TARGETS, dismiss_optional_permission
from hym.runtime.task_navigation import record_navigation


_DIALOG_CLOSE = TargetSpec(
    "通用弹窗关闭",
    (
        LocatorSpec("关闭弹窗描述", LocatorKind.UI_DESC, "关闭弹窗"),
        LocatorSpec("关闭弹窗文本", LocatorKind.UI_TEXT, "关闭弹窗"),
        LocatorSpec(
            "弹窗关闭ID", LocatorKind.UI_REGEX,
            r"(?:dialog|popup)[\w_]*close|close[\w_]*(?:dialog|popup)",
            region=Rect(0.05, 0.10, 0.98, 0.95),
        ),
    ),
)
_LAUNCHER_PACKAGES = frozenset((
    "com.huawei.android.launcher", "com.android.launcher", "com.android.launcher3",
    "com.google.android.apps.nexuslauncher",
))
_SHORTCUT_PROMPT = PopupDismissSpec(
    marker=TargetSpec("添加主屏幕提示", (
        LocatorSpec("添加主屏幕文字", LocatorKind.UI_REGEX, r"添加到主屏幕|添加至主屏幕|创建快捷方式"),
        LocatorSpec("添加主屏幕OCR", LocatorKind.OCR_TEXT, r"添加到主屏幕|添加至主屏幕|创建快捷方式",
                    region=Rect(.02, .25, .98, .95), min_confidence=.4, options={"mode": "regex"}),
    )),
    close_target=TargetSpec("取消添加主屏幕", (
        LocatorSpec("取消添加文字", LocatorKind.UI_TEXT, "取消"),
        LocatorSpec("取消添加OCR", LocatorKind.OCR_TEXT, "取消", region=Rect(.02, .5, .65, 1),
                    min_confidence=.4, options={"mode": "exact"}),
    )),
)


@dataclass(frozen=True, slots=True)
class NavigationController:
    """根据 App 导航规格完成页面进入和有限恢复。"""

    spec: AppSpec
    task_popup_limit: int | None = field(default=None, kw_only=True)

    def with_task_popups(self, popups, limit):
        navigation = self.spec.navigation
        additional = tuple(popup for popup in popups if popup not in navigation.task_intercepts)
        return replace(self, spec=replace(self.spec, navigation=replace(
            navigation, task_intercepts=(*navigation.task_intercepts, *additional),
        )), task_popup_limit=limit)

    def dismiss_launch(self, context: AppContext) -> int:
        navigation = self.spec.navigation
        launch_intercepts = (_SHORTCUT_PROMPT, *navigation.launch_intercepts)
        visual_popups = tuple(p for p in launch_intercepts if p.visual_on_launch and p.marker is not None)
        targets = [
            *navigation.launch_dismiss,
            *PERMISSION_TARGETS,
        ]
        for popup in launch_intercepts:
            targets.append(popup.close_target)
            if popup.marker is not None:
                targets.append(popup.marker)

        closed = 0
        # 最多处理两层连续弹窗，每层只读取一次应用控件树。
        for attempt in range(2):
            used_activity_fallback = False
            observation = context.actions.observe_for(targets, include_screenshot=False)
            if observation is None:
                # 系统权限页可能不允许 Poco 读取，失败后只补一次 Activity 观察。
                used_activity_fallback = True
                observation = context.actions.observe(
                    include_ui_tree=False,
                    include_screenshot=False,
                )
            if observation is None:
                break
            initial_activity = observation.activity
            observation = self._with_popup_close_evidence(context, launch_intercepts, observation)
            if observation.activity != initial_activity:
                break
            target_id = dismiss_optional_permission(context, observation, app_package=self.spec.identity.package_name)
            if target_id is None and initial_activity.package_name == self.spec.identity.package_name:
                target_id = self.tap_first_in(context, navigation.launch_dismiss, observation)
            if target_id is None:
                close = self._foreground_popup_close(context, launch_intercepts, observation)
                if (close is None and visual_popups and observation.screenshot is None
                        and not observation.ocr_texts
                        and observation.activity.package_name == self.spec.identity.package_name):
                    visual = context.actions.with_screenshot(observation)
                    if visual is not None and visual.activity == initial_activity:
                        close = self.find_popup_close_in(context, visual_popups, visual)
                if close is not None and context.actions.tap_resolved(close):
                    target_id = close.target_id
            if target_id is None:
                if used_activity_fallback and attempt == 0:
                    context.timing.operation_delay()
                    continue
                break
            closed += 1
            self.emit_popup_dismissed(context, target_id)
            context.timing.operation_delay()
        return closed

    @navigation_operation
    def go_home(self, context: AppContext, *, select_tab: bool = False) -> bool:
        navigation = self.spec.navigation
        home_intercepts = (_SHORTCUT_PROMPT, *navigation.home_intercepts)
        home_page = navigation.home_page or PageSpec(
            f"{self.spec.identity.app_id}.home",
            self.spec.identity.package_name,
            (navigation.home_marker,),
        )
        home_targets = [navigation.home_marker, navigation.home_tab]
        for popup in home_intercepts:
            home_targets.append(popup.close_target)
            if popup.marker is not None:
                home_targets.append(popup.marker)
        canvas_markers = tuple(
            popup.marker for popup in navigation.home_intercepts if popup.marker is not None
        )
        next_visual = context.timing.clock.now()

        relaunched = False
        hard_restarted = False
        home_tab_attempted = False
        unexpected_activity = ""
        unexpected_activity_count = 0
        logged_transient_activities: set[str] = set()
        attempts = popup_rechecks = 0

        def after_popup(target_id):
            nonlocal attempts, popup_rechecks
            self.emit_popup_dismissed(context, target_id)
            # 关闭干扰后要再看实际来源页；最多三次，不重置导航总预算。
            if popup_rechecks < 3:
                attempts -= 1
                popup_rechecks += 1
            context.timing.operation_delay()

        while attempts < navigation.home_attempts:
            attempts += 1
            page_result = context.actions.match_page(
                home_page,
                extra_targets=home_targets,
                visual_fallback=False,
            )
            observation = page_result.observation
            if observation is None:
                # 树不可用时直接补已声明目标所需的画面，仍走相同页面和弹窗判断。
                observation = context.actions.observe(
                    include_ui_tree=False,
                    include_screenshot=context.actions.needs_screenshot(home_targets),
                )
                if observation is not None:
                    page_result = context.actions.match_page(
                        home_page, observation=observation, visual_fallback=False,
                    )
            if observation is not None:
                permission_id = dismiss_optional_permission(context, observation, app_package=self.spec.identity.package_name)
                if permission_id is not None:
                    after_popup(permission_id)
                    continue
                if observation.activity.package_name in _LAUNCHER_PACKAGES and observation.screenshot is None:
                    observation = context.actions.with_screenshot(observation) or observation
                enriched = self._with_popup_close_evidence(context, home_intercepts, observation)
                if enriched is not observation:
                    observation = enriched
                    page_result = context.actions.match_page(
                        home_page, observation=observation, visual_fallback=False,
                    )
                closed = self._dismiss_foreground_popup(
                    context, tuple(p for p in home_intercepts if p.marker is not None), observation,
                )
                if (closed is None and observation.screenshot is None
                        and not self._foreground_left_app(observation)
                        and canvas_markers and context.actions.needs_screenshot(canvas_markers)
                        and context.timing.clock.now() >= next_visual):
                    # 首页标记可能只有原生定位；它不能决定已声明画布遮挡是否需要补图。
                    visual = context.actions.with_screenshot(observation)
                    next_visual = context.timing.clock.now() + timedelta(seconds=3)
                    if visual is not None:
                        observation = visual
                        page_result = context.actions.match_page(
                            home_page, observation=visual, visual_fallback=False,
                        )
                        closed = self._dismiss_foreground_popup(
                            context, tuple(p for p in home_intercepts if p.marker is not None), observation,
                        )
                if closed is not None:
                    after_popup(closed)
                    continue
            if self._foreground_left_app(observation):
                if relaunched:
                    return False
                context.emit(
                    "navigation.app.relaunching",
                    "应用导航恢复",
                    f"前台已离开{self.spec.display_name}，重新拉起应用",
                    workflow_id="daily",
                    status="recovering",
                    data={"foreground_package": observation.activity.package_name},
                )
                self.restart_app(context)
                relaunched = True
                continue

            if page_result.message.startswith("Activity 不符") and observation is not None:
                activity_name = observation.activity.activity_name or "未知"
                if any(
                    re.search(pattern, activity_name)
                    for pattern in navigation.transient_activity_patterns
                ):
                    if activity_name not in logged_transient_activities:
                        context.emit(
                            "navigation.activity.waiting",
                            "等待启动页面",
                            f"{self.spec.display_name}仍在启动，等待进入主页面",
                            workflow_id="daily",
                            status="waiting",
                            data={"activity_name": activity_name},
                        )
                        logged_transient_activities.add(activity_name)
                    context.timing.operation_delay()
                    continue
                if activity_name == unexpected_activity:
                    unexpected_activity_count += 1
                else:
                    unexpected_activity = activity_name
                    unexpected_activity_count = 1
                if unexpected_activity_count >= 2:
                    if hard_restarted:
                        return False
                    context.emit(
                        "navigation.activity.stuck",
                        "页面返回受阻",
                        "连续返回仍停留在异常页面，强制重启应用",
                        level=EventLevel.WARNING,
                        workflow_id="daily",
                        status="recovering",
                        data={"activity_name": activity_name},
                    )
                    self.hard_restart_app(context)
                    unexpected_activity_count = 0
                    relaunched = True
                    hard_restarted = True
                    continue
            else:
                unexpected_activity = ""
                unexpected_activity_count = 0

            if (
                not page_result.matched and observation is not None
                and observation.screenshot is None
                and context.actions.needs_screenshot(home_page.markers)
            ):
                # 原生树降级时仍须识别首页；只补截图，不再重复读取失败的树。
                visual = context.actions.with_screenshot(observation)
                if visual is not None:
                    page_result = context.actions.match_page(
                        home_page, observation=visual, visual_fallback=False,
                    )
                    observation = page_result.observation
                    closed = self._dismiss_foreground_popup(
                        context, tuple(p for p in home_intercepts if p.marker is not None), observation,
                    )
                    if closed is not None:
                        after_popup(closed)
                        continue
                    if self._foreground_left_app(observation):
                        continue

            if page_result.matched and observation is not None:
                # 某些 App 重复点击已选中的首页会切换展示模式。
                if not select_tab or not navigation.reselect_home_tab:
                    return True
                result = context.actions.resolve_in(navigation.home_tab, observation)
                if result.found and result.target is not None:
                    context.actions.tap_resolved(result.target)
                    context.wait_for_page()
                    return True
                # 沉浸页可能只保留底栏容器，下一次观察再找标签。
                if context.actions.tap_target(navigation.home_tab, timeout=1.0):
                    context.wait_for_page()
                    return True

            if observation is not None:
                target_id = self._dismiss_foreground_popup(
                    context,
                    home_intercepts,
                    observation,
                )
                if target_id is not None:
                    after_popup(target_id)
                    continue
                if self.recover_home_in(context, observation):
                    context.timing.operation_delay()
                    continue
                # 任务页常与首页共用 Activity，先点底栏，避免连续返回。
                if not home_tab_attempted:
                    # 独立任务页未必有底栏；固定坐标不能证明这里存在首页标签。
                    tab_locators = tuple(locator for locator in navigation.home_tab.locators
                                         if locator.kind is not LocatorKind.COORDINATE)
                    tab_result = context.actions.resolve_in(
                        replace(navigation.home_tab, locators=tab_locators), observation,
                    ) if tab_locators else None
                    if tab_result is not None and tab_result.found and tab_result.target is not None:
                        if context.actions.tap_resolved(tab_result.target):
                            home_tab_attempted = True
                            context.wait_for_page()
                            continue
            context.actions.press(SystemKey.BACK)
            context.timing.operation_delay()
        return False

    def recover_home_in(self, context: AppContext, observation: Observation) -> bool:
        """App 可根据本轮新画面离开特殊来源页；复用当前导航预算。"""
        return False

    def go_task_page(self, context: AppContext) -> bool:
        return bool(self.navigate_task_page(context))

    def navigate_task_page(self, context: AppContext) -> NavigationResult:
        """保留布尔入口兼容 App 包装；详细结果使用同一条恢复链。"""
        result = self._navigate_task_page(context)
        if isinstance(result, NavigationResult):
            return result
        return context.step_progress("navigation.task")["last_result"]

    @navigation_operation
    def _navigate_task_page(self, context: AppContext) -> NavigationResult:
        progress = context.step_progress("navigation.task")
        retry_after = float(progress.get("retry_after", 0))
        started = context.timing.clock.now().timestamp()
        result = self._go_task_page(context, retry_after=retry_after)
        if result.reached:
            progress.pop("retry_after", None)
        elif started >= retry_after:
            # 一个步骤已耗尽恢复链，紧接着的余额、广告等步骤不重复消耗相同预算。
            cooldown = max(0.0, float(context.option("task_navigation_retry_cooldown_seconds", 45.0)))
            progress["retry_after"] = context.timing.clock.now().timestamp() + cooldown
        if not result.reached and result.status not in {NavigationStatus.COOLDOWN, NavigationStatus.UNSUPPORTED}:
            artifacts, evidence = capture_navigation_failure(context, operation="task_page")
            context.emit(
                "navigation.task.failed", "任务页导航失败", result.message,
                level=EventLevel.WARNING, workflow_id="daily", status="failed",
                data={"navigation_status": result.status.value, **evidence}, artifacts=artifacts,
            )
        return record_navigation(context, result)

    def _go_task_page(self, context: AppContext, *, retry_after: float) -> NavigationResult:
        navigation = self.spec.navigation
        if navigation.task_entry is None or navigation.task_marker is None:
            return NavigationResult(NavigationStatus.UNSUPPORTED, "当前应用未配置任务页入口或标记")
        home_page = navigation.home_page or PageSpec(
            f"{self.spec.identity.app_id}.home",
            self.spec.identity.package_name,
            (navigation.home_marker,),
        )
        task_page = navigation.task_page or PageSpec(
            f"{self.spec.identity.app_id}.task",
            self.spec.identity.package_name,
            (navigation.task_marker,),
        )
        current_result = context.actions.match_page(task_page)
        expected_layer = current_result.observation is not None and self.find_preserved_layer(
            context, navigation.task_preserve, current_result.observation,
        ) is not None
        if current_result.matched or expected_layer:
            settled = self._dismiss_then_match_task_page(
                context,
                task_page,
                page_result=current_result,
            )
            if (settled.matched or settled.observation is None
                    or context.actions.match_page(
                        task_page, observation=settled.observation, visual_fallback=False,
                    ).matched):
                return self._task_page_result(settled)
            # 等待/关闭结果层期间可能已经回到首页，不能把旧的任务页身份
            # 沿用成“仍在加载”。按最后一帧继续原来的有界入口恢复链。
            current_result = settled
        remaining = retry_after - context.timing.clock.now().timestamp()
        if remaining > 0:
            context.emit(
                "navigation.task_entry.deferred", "暂缓重复任务页恢复",
                f"{self.spec.display_name}任务页恢复刚刚失败，暂缓重复入口操作",
                level=EventLevel.WARNING, workflow_id="daily", status="failed",
                data={"page_id": task_page.page_id, "retry_after_seconds": round(remaining, 1)},
            )
            return NavigationResult(NavigationStatus.COOLDOWN, "任务页恢复冷却中，继续其他任务")
        if (current_result.observation is not None
                and current_result.observation.activity.package_name in _LAUNCHER_PACKAGES):
            recovered = self._dismiss_then_match_task_page(context, task_page, page_result=current_result)
            if recovered.matched:
                return self._task_page_result(recovered)

        back_attempts = 0
        source_stalls = 0
        page_result = current_result
        for entry_attempt in range(1, navigation.task_entry_attempts + 1):
            if not self.go_home(
                context,
                select_tab=navigation.select_home_tab_before_task,
            ):
                return NavigationResult(NavigationStatus.EXHAUSTED, "无法恢复任务页来源页")
            if entry_attempt > 1:
                context.emit(
                    "navigation.task_entry.retrying",
                    "重试任务页入口",
                    f"{self.spec.display_name}任务页未到达，重新点击入口",
                    workflow_id="daily",
                    status="recovering",
                    data={"attempt": entry_attempt},
                )
            # 复用入口定位刚读的一帧：恢复/关闭广告后可能已在任务页，
            # 选中底栏会把“领现金”变成金币数，此时无需再次点击入口。
            budget = getattr(context, "navigation_budget", None)
            if budget is None:
                entered = context.actions.tap_target(navigation.task_entry, timeout=2.0)
            else:
                previous = budget.last_observation
                entry = context.actions.resolve(navigation.task_entry, timeout=2.0)
                current = budget.last_observation
                if current is not None and current is not previous:
                    arrived = context.actions.match_page(
                        task_page, observation=current, visual_fallback=not entry.found,
                    )
                    if arrived.matched:
                        settled = self._dismiss_then_match_task_page(context, task_page, page_result=arrived)
                        return self._task_page_result(settled)
                entered = entry.found and entry.target is not None and context.actions.tap_resolved(entry.target)
            if not entered:
                continue
            # 入口点击后直接等目标内容，快页面不支付固定等待成本。
            page_result = self._dismiss_then_match_task_page(context, task_page)
            if page_result.matched:
                return self._task_page_result(page_result)
            if page_result.observation is None:
                continue

            if context.actions.match_page(
                task_page, observation=page_result.observation, visual_fallback=False,
            ).matched:
                # 已到任务页但内容加载超时，返回重进只会重新开始加载。
                context.emit(
                    "navigation.task_page.not_ready", "任务页加载超时",
                    f"{self.spec.display_name}任务页已到达，内容尚未就绪",
                    level=EventLevel.WARNING, workflow_id="daily", status="failed",
                    data={"page_id": task_page.page_id, "reason": page_result.message},
                )
                return NavigationResult(NavigationStatus.NOT_READY, page_result.message)

            source_matched = context.actions.match_page(
                home_page,
                observation=page_result.observation,
                visual_fallback=False,
            ).matched
            if source_matched:
                source_stalls += 1
                # 第一次仍在首页通常只是点击未生效，直接重试比按返回更稳妥。
                if source_stalls == 1:
                    continue

            while back_attempts < navigation.task_recovery_back_attempts:
                back_attempts += 1
                # 返回会改变现场；第一次恢复前保留真正未识别的页面，
                # 后续超时沿用同一证据，避免日志只剩返回后的首页。
                artifacts, evidence = capture_navigation_failure(context, operation="task_entry_before_back")
                context.emit(
                    "navigation.page.back_recovery",
                    "返回恢复页面",
                    f"{self.spec.display_name}任务页状态未知，尝试返回后重新识别",
                    level=EventLevel.WARNING,
                    workflow_id="daily",
                    status="recovering",
                    data={
                        "page_id": task_page.page_id,
                        "attempt": back_attempts,
                        **evidence,
                    },
                    artifacts=artifacts,
                )
                context.actions.press(SystemKey.BACK)
                context.timing.operation_delay()

                # 返回动作可能关闭未知弹窗，也可能直接回到来源页；每次都重新观察。
                page_result = self._dismiss_then_match_task_page(context, task_page)
                if page_result.matched:
                    context.emit(
                        "navigation.page.recovered",
                        "页面恢复成功",
                        f"已恢复到{self.spec.display_name}任务页",
                        workflow_id="daily",
                        status="success",
                        data={
                            "page_id": task_page.page_id,
                            "back_attempts": back_attempts,
                        },
                    )
                    return self._task_page_result(page_result)
                if page_result.observation is None:
                    break
                if context.actions.match_page(
                    task_page, observation=page_result.observation, visual_fallback=False,
                ).matched:
                    return NavigationResult(NavigationStatus.NOT_READY, page_result.message)
                if self._foreground_left_app(page_result.observation):
                    break
                if context.actions.match_page(
                    home_page,
                    observation=page_result.observation,
                    visual_fallback=False,
                ).matched:
                    break
            else:
                # 未知页面连续返回仍未恢复，不再叠加 go_home 的返回链。
                return self._task_page_result(page_result)
        return self._task_page_result(page_result)

    @staticmethod
    def _task_page_result(result: PageMatchResult) -> NavigationResult:
        if result.matched:
            status = NavigationStatus.REACHED
        elif result.observation is None:
            status = NavigationStatus.OBSERVATION_FAILED
        elif result.status is PageMatchStatus.OBSTRUCTED:
            status = NavigationStatus.OBSTRUCTED
        elif result.status is PageMatchStatus.NOT_READY:
            status = NavigationStatus.NOT_READY
        else:
            status = NavigationStatus.EXHAUSTED
        return NavigationResult(status, result.message)

    def _dismiss_then_match_task_page(
        self,
        context: AppContext,
        task_page: PageSpec,
        *,
        page_result: PageMatchResult | None = None,
    ) -> PageMatchResult:
        """保留业务弹层，清理干扰；等待加载，且只接受最后一次观察。"""

        navigation = self.spec.navigation
        preserved_ids = {target.target_id for target in navigation.task_preserve}
        popups = (_SHORTCUT_PROMPT, *navigation.task_intercepts) + tuple(
            popup for popup in navigation.home_intercepts
            if popup.marker is not None and popup.marker.target_id not in preserved_ids
        )
        # 首页要关闭、任务页要保留的同一业务层不能自动继承为任务页干扰。
        # task_intercepts 仍是显式干扰声明，优先级不变。
        canvas_markers = tuple(
            popup.marker for popup in popups
            if popup.marker is not None
        )
        targets = (
            *navigation.task_dismiss, *navigation.task_preserve, *navigation.task_ready, _DIALOG_CLOSE,
            *(target for popup in popups for target in (popup.marker, popup.close_target) if target),
        )
        deadline = context.timing.clock.now() + timedelta(
            seconds=max(0.0, float(context.option("page_ready_timeout_seconds", 12.0)))
        )
        dismissals = 0
        limit = max(1, int(context.option("task_popup_limit", self.task_popup_limit or 5)))
        next_visual = context.timing.clock.now()
        while True:
            if page_result is None:
                page_result = context.actions.match_page(task_page, extra_targets=targets)
            observation = page_result.observation
            if observation is not None:
                if observation.activity.package_name in _LAUNCHER_PACKAGES and observation.screenshot is None:
                    observation = context.actions.with_screenshot(observation) or observation
                enriched = self._with_popup_close_evidence(context, popups, observation)
                if enriched is not observation:
                    observation = enriched
                    page_result = context.actions.match_page(
                        task_page, observation=observation, visual_fallback=False,
                    )
                # 明确的干扰优先处理，不能被背后的签到按钮掩盖。
                close = self._foreground_popup_close(context, popups, observation)
                if (close is None and observation.screenshot is None
                        and not self._foreground_left_app(observation)
                        and canvas_markers and context.actions.needs_screenshot(canvas_markers)
                        and context.timing.clock.now() >= next_visual):
                    # 原生树可能只有遮罩后的任务内容；声明了画布弹窗时验收前补图。
                    visual = context.actions.with_screenshot(observation)
                    next_visual = context.timing.clock.now() + timedelta(seconds=3)
                    if visual is not None:
                        observation = visual
                        page_result = context.actions.match_page(
                            task_page, observation=visual, visual_fallback=False,
                        )
                        close = self._foreground_popup_close(context, popups, observation)
                preserved = self.find_preserved_layer(context, navigation.task_preserve, observation)
                if close is None and preserved is not None and not self._foreground_left_app(observation):
                    return PageMatchResult(
                        task_page.page_id, PageMatchStatus.MATCHED, observation,
                        matched_markers=(preserved,), message="已到达预期业务弹层",
                    )
                in_app = observation.activity.package_name == self.spec.identity.package_name
                if close is None and in_app:
                    for target in (*navigation.task_dismiss, _DIALOG_CLOSE):
                        result = context.actions.resolve_in(target, observation)
                        if result.found:
                            close = result.target
                            break
                modal = in_app and any(
                    node.visible is not False
                    and re.search(r"(?:Dialog|PopupWindow|Modal)(?:$|[.$])", node.class_name or "")
                    for node in observation.ui_nodes
                )
                if close is not None or modal:
                    if dismissals >= limit:
                        return PageMatchResult(
                            task_page.page_id, PageMatchStatus.OBSTRUCTED, observation,
                            message="弹窗恢复次数已达上限，仍有遮挡",
                        )
                    if close is not None:
                        if not context.actions.tap_resolved(close):
                            return PageMatchResult(task_page.page_id, PageMatchStatus.OBSTRUCTED,
                                                   observation, message="弹窗关闭动作失败")
                        target_id = close.target_id
                    else:
                        context.actions.press(SystemKey.BACK)
                        target_id = "未知模态弹窗返回关闭"
                    self.emit_popup_dismissed(context, target_id)
                    dismissals += 1
                    context.timing.operation_delay()
                    # 最后一次允许的关闭也要重新验收，不能返回动作前的页面结果。
                    page_result = context.actions.match_page(task_page, extra_targets=targets)
                    continue
                # 点击入口后 Activity 切换可能暂时报告桌面；仍使用同一就绪预算，
                # 立即返回会让上层 BACK 取消尚未完成的任务页加载。
            ready = page_result.matched and (
                not navigation.task_ready or observation is not None and any(
                    context.actions.resolve_in(target, observation).found for target in navigation.task_ready
                )
            )
            if ready:
                return page_result
            if (
                observation is not None and observation.screenshot is None
                and navigation.task_ready and context.actions.needs_screenshot(navigation.task_ready)
                and context.timing.clock.now() >= next_visual
            ):
                visual = context.actions.with_screenshot(observation)
                next_visual = context.timing.clock.now() + timedelta(seconds=3)
                if visual is not None:
                    page_result = context.actions.match_page(task_page, observation=visual, visual_fallback=False)
                    continue
            if context.timing.clock.now() >= deadline:
                return PageMatchResult(
                    task_page.page_id, PageMatchStatus.NOT_READY, observation,
                    message="任务页内容尚未就绪",
                )
            context.timing.sleep(min(1.0, max(0.0, (deadline - context.timing.clock.now()).total_seconds())))
            page_result = None

    @navigation_operation
    def recover_home(self, context: AppContext) -> None:
        if self.go_home(context):
            return
        self.hard_restart_app(context)
        self.go_home(context, select_tab=True)

    @navigation_operation
    def restart_app(self, context: AppContext) -> None:
        context.actions.press(SystemKey.HOME)
        if budget := getattr(context, "navigation_budget", None):
            budget.check()
        context.session.start_app(self.spec.identity)
        context.timing.wait(float(context.option("launch_wait_seconds", 6.0)))
        if check := getattr(context.session, "check_media_volume", None):
            check(self.spec.identity, phase="recovery_settled")

    @navigation_operation
    def hard_restart_app(self, context: AppContext) -> None:
        """只在返回链已确认无效时清理当前任务栈。"""

        if budget := getattr(context, "navigation_budget", None):
            budget.check()
        context.session.stop_app(self.spec.identity)
        context.timing.operation_delay()
        context.session.start_app(self.spec.identity)
        context.timing.wait(float(context.option("launch_wait_seconds", 6.0)))
        if check := getattr(context.session, "check_media_volume", None):
            check(self.spec.identity, phase="recovery_settled")

    @staticmethod
    def tap_first_in(
        context: AppContext,
        targets: Sequence[TargetSpec],
        observation: Observation,
    ) -> str | None:
        for target in targets:
            result = context.actions.resolve_in(target, observation)
            if not result.found or result.target is None:
                continue
            if context.actions.tap_resolved(result.target):
                return target.target_id
        return None

    @classmethod
    def dismiss_popup_in(
        cls,
        context: AppContext,
        popups: Sequence[PopupDismissSpec],
        observation: Observation,
    ) -> str | None:
        close = cls.find_popup_close_in(context, popups, observation)
        if close is not None and context.actions.tap_resolved(close):
            return close.target_id
        return None

    def dismiss_system_prompt(self, context: AppContext, observation: Observation) -> bool:
        """App 最终验收遇到迟到的主屏幕添加层时，复用系统规则并重新验收。"""
        if observation.activity.package_name not in {self.spec.identity.package_name, *_LAUNCHER_PACKAGES}:
            return False
        target_id = self._dismiss_foreground_popup(context, (_SHORTCUT_PROMPT,), observation)
        if target_id is None:
            return False
        self.emit_popup_dismissed(context, target_id)
        context.timing.operation_delay()
        return True

    def _foreground_popup_close(
        self, context: AppContext, popups: Sequence[PopupDismissSpec], observation: Observation,
    ) -> ResolvedTarget | None:
        package = observation.activity.package_name
        if package == self.spec.identity.package_name:
            return self.find_popup_close_in(context, popups, observation)
        if package in _LAUNCHER_PACKAGES:
            return NavigationController.find_popup_close_in(context, (_SHORTCUT_PROMPT,), observation)
        return None

    def _dismiss_foreground_popup(
        self, context: AppContext, popups: Sequence[PopupDismissSpec], observation: Observation,
    ) -> str | None:
        if observation.activity.package_name == self.spec.identity.package_name:
            # 保留 App 导航器的专属处理，例如用系统返回键离开广告。
            return self.dismiss_popup_in(context, popups, observation)
        close = self._foreground_popup_close(context, popups, observation)
        if close is not None and context.actions.tap_resolved(close):
            return close.target_id
        return None

    @staticmethod
    def find_preserved_layer(
        context: AppContext, targets: Sequence[TargetSpec], observation: Observation,
    ) -> str | None:
        nodes = {node.node_id: node for node in observation.ui_nodes}
        modals = [node.node_id for node in observation.ui_nodes if node.visible is not False
                  and re.search(r"(?:Dialog|PopupWindow|Modal)(?:$|[.$])", node.class_name or "")]
        for target in targets:
            result = context.actions.resolve_in(target, observation)
            if not result.found or result.target is None:
                continue
            if modals:
                # 背景签到按钮不能保护盖在它上面的未知原生弹窗。
                node_id = result.target.metadata.get("node_id")
                seen = set()
                while node_id in nodes and node_id not in seen and node_id != modals[-1]:
                    seen.add(node_id)
                    node_id = nodes[node_id].parent_id
                if node_id != modals[-1]:
                    continue
            return target.target_id
        return None

    def _with_popup_close_evidence(
        self, context: AppContext, popups: Sequence[PopupDismissSpec], observation: Observation,
    ) -> Observation:
        """已知上层弹窗的关闭键需要画面时，先补证据，再尝试后面的关闭规则。"""
        if observation.screenshot is not None or self._foreground_left_app(observation):
            return observation
        for popup in popups:
            if popup.marker is None or not context.actions.resolve_in(popup.marker, observation).found:
                continue
            if context.actions.resolve_in(popup.close_target, observation).found:
                return observation
            if context.actions.needs_screenshot((popup.close_target,)):
                # 仅补截图，不重读树、不重新开启等待预算；纯帧内查找仍无设备读取。
                return context.actions.with_screenshot(observation) or observation
        return observation

    @staticmethod
    def find_popup_close_in(
        context: AppContext, popups: Sequence[PopupDismissSpec], observation: Observation,
    ) -> ResolvedTarget | None:
        for popup in popups:
            if popup.marker is not None and not context.actions.resolve_in(
                popup.marker,
                observation,
            ).found:
                continue
            result = context.actions.resolve_in(popup.close_target, observation)
            if result.found:
                return result.target
        return None

    def emit_popup_dismissed(self, context: AppContext, target_id: str) -> None:
        context.emit(
            "navigation.popup.dismissed",
            "弹窗处理完成",
            f"已处理弹窗: {target_id}",
            workflow_id="daily",
            status="success",
            data={"app_id": self.spec.identity.app_id, "target_id": target_id},
        )

    def _foreground_left_app(self, observation: Observation | None) -> bool:
        return observation is not None and observation.activity.package_name != self.spec.identity.package_name
