from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from hym.apps.specs import AppSpec, PopupDismissSpec
from hym.core.events import EventLevel
from hym.core.models import Observation, SystemKey, UiTreeSource
from hym.core.pages import PageMatchResult, PageSpec
from hym.core.targets import LocatorKind, LocatorSpec, TargetSpec
from hym.runtime.context import AppContext


_INSTALLED_APPS_PERMISSION = TargetSpec(
    "读取已安装应用提示",
    tuple(
        LocatorSpec(
            f"已安装应用权限文本{index}",
            LocatorKind.UI_QUERY,
            options={"contains_text": phrase},
        )
        for index, phrase in enumerate(
            (
                "获取已安装应用",
                "读取已安装应用",
                "查看已安装应用",
                "获取其他已安装应用",
                "读取其他已安装应用",
                "其他已安装的应用",
                "已安装的应用列表",
            ),
            start=1,
        )
    ),
)
_OPTIONAL_PERMISSION_DENY = TargetSpec(
    "拒绝非必要权限",
    tuple(
        LocatorSpec(f"{label}文本", LocatorKind.UI_TEXT, label, priority=index)
        for index, label in enumerate(
            ("不允许", "拒绝", "拒绝并不再询问", "禁止", "不同意", "取消", "暂不"),
            start=10,
        )
    ),
)
_SYSTEM_PERMISSION_PACKAGES = frozenset(
    (
        "com.android.permissioncontroller",
        "com.google.android.permissioncontroller",
        "com.huawei.systemmanager",
    )
)


@dataclass(frozen=True, slots=True)
class NavigationController:
    """根据 App 导航规格完成页面进入和有限恢复。"""

    spec: AppSpec

    def dismiss_launch(self, context: AppContext) -> int:
        navigation = self.spec.navigation
        targets = [
            *navigation.launch_dismiss,
            _INSTALLED_APPS_PERMISSION,
            _OPTIONAL_PERMISSION_DENY,
        ]
        for popup in navigation.launch_intercepts:
            targets.append(popup.close_target)
            if popup.marker is not None:
                targets.append(popup.marker)

        closed = 0
        # 最多处理两层连续弹窗，正常启动只观察一次。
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
            target_id = self.dismiss_optional_permission(context, observation)
            if target_id is None:
                target_id = self.tap_first_in(context, navigation.launch_dismiss, observation)
            if target_id is None:
                target_id = self.dismiss_popup_in(
                    context,
                    navigation.launch_intercepts,
                    observation,
                )
            if target_id is None:
                if used_activity_fallback and attempt == 0:
                    context.timing.operation_delay()
                    continue
                break
            closed += 1
            self.emit_popup_dismissed(context, target_id)
            context.timing.operation_delay()
        return closed

    def go_home(self, context: AppContext, *, select_tab: bool = False) -> bool:
        navigation = self.spec.navigation
        home_page = navigation.home_page or PageSpec(
            f"{self.spec.identity.app_id}.home",
            self.spec.identity.package_name,
            (navigation.home_marker,),
        )
        home_targets = [navigation.home_marker, navigation.home_tab]
        for popup in navigation.home_intercepts:
            home_targets.append(popup.close_target)
            if popup.marker is not None:
                home_targets.append(popup.marker)

        relaunched = False
        hard_restarted = False
        home_tab_attempted = False
        unexpected_activity = ""
        unexpected_activity_count = 0
        logged_transient_activities: set[str] = set()
        for _ in range(navigation.home_attempts):
            page_result = context.actions.match_page(
                home_page,
                extra_targets=home_targets,
                visual_fallback=False,
            )
            observation = page_result.observation
            if observation is None:
                current = context.actions.observe(
                    include_ui_tree=False,
                    include_screenshot=False,
                )
                if current is not None and self.dismiss_optional_permission(context, current):
                    self.emit_popup_dismissed(context, _OPTIONAL_PERMISSION_DENY.target_id)
                    context.timing.operation_delay()
                    continue
            if observation is not None:
                permission_id = self.dismiss_optional_permission(context, observation)
                if permission_id is not None:
                    self.emit_popup_dismissed(context, permission_id)
                    context.timing.operation_delay()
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
                target_id = self.dismiss_popup_in(
                    context,
                    navigation.home_intercepts,
                    observation,
                )
                if target_id is not None:
                    self.emit_popup_dismissed(context, target_id)
                    context.timing.operation_delay()
                    continue
                # 任务页常与首页共用 Activity，先点底栏，避免连续返回。
                if not home_tab_attempted:
                    tab_result = context.actions.resolve_in(navigation.home_tab, observation)
                    if tab_result.found and tab_result.target is not None:
                        if context.actions.tap_resolved(tab_result.target):
                            home_tab_attempted = True
                            context.wait_for_page()
                            continue
            context.actions.press(SystemKey.BACK)
            context.timing.operation_delay()
        return False

    def go_task_page(self, context: AppContext) -> bool:
        navigation = self.spec.navigation
        if navigation.task_entry is None or navigation.task_marker is None:
            return False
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
        current_result = context.actions.match_page(task_page, visual_fallback=False)
        if current_result.matched:
            return self._dismiss_then_match_task_page(
                context,
                task_page,
                page_result=current_result,
            ).matched

        back_attempts = 0
        source_stalls = 0
        for entry_attempt in range(1, navigation.task_entry_attempts + 1):
            if not self.go_home(
                context,
                select_tab=navigation.select_home_tab_before_task,
            ):
                return False
            if entry_attempt > 1:
                context.emit(
                    "navigation.task_entry.retrying",
                    "重试任务页入口",
                    f"{self.spec.display_name}任务页未到达，重新点击入口",
                    workflow_id="daily",
                    status="recovering",
                    data={"attempt": entry_attempt},
                )
            if not context.actions.tap_target(navigation.task_entry, timeout=2.0):
                continue
            context.wait_for_page(navigation.page_wait_seconds)
            page_result = self._dismiss_then_match_task_page(context, task_page)
            if page_result.matched:
                return True
            if page_result.observation is None:
                continue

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
                    },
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
                    return True
                if page_result.observation is None:
                    break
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
                return False
        return False

    def _dismiss_then_match_task_page(
        self,
        context: AppContext,
        task_page: PageSpec,
        *,
        page_result: PageMatchResult | None = None,
    ) -> PageMatchResult:
        """识别任务页并处理已知遮挡；发生动作后始终重新观察。"""

        dismiss_targets = self.spec.navigation.task_dismiss
        if page_result is None:
            page_result = context.actions.match_page(
                task_page,
                extra_targets=dismiss_targets,
            )
        observation = page_result.observation
        target_id = None
        if observation is not None and dismiss_targets:
            target_id = self.tap_first_in(context, dismiss_targets, observation)

        # 结构定位失败时才允许图片策略补一次。
        if target_id is None and dismiss_targets:
            target_id = context.actions.tap_first(dismiss_targets, timeout=0)
        if target_id is None:
            return page_result

        self.emit_popup_dismissed(context, target_id)
        context.timing.operation_delay()
        return context.actions.match_page(task_page)

    def recover_home(self, context: AppContext) -> None:
        if self.go_home(context):
            return
        self.hard_restart_app(context)
        self.go_home(context, select_tab=True)

    def restart_app(self, context: AppContext) -> None:
        context.actions.press(SystemKey.HOME)
        context.session.start_app(self.spec.identity)
        context.timing.wait(float(context.option("launch_wait_seconds", 6.0)))

    def hard_restart_app(self, context: AppContext) -> None:
        """只在返回链已确认无效时清理当前任务栈。"""

        context.session.stop_app(self.spec.identity)
        context.timing.operation_delay()
        context.session.start_app(self.spec.identity)
        context.timing.wait(float(context.option("launch_wait_seconds", 6.0)))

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
        for popup in popups:
            if popup.marker is not None and not context.actions.resolve_in(
                popup.marker,
                observation,
            ).found:
                continue
            target_id = cls.tap_first_in(context, (popup.close_target,), observation)
            if target_id is not None:
                return target_id
        return None

    @classmethod
    def dismiss_optional_permission(
        cls,
        context: AppContext,
        observation: Observation,
    ) -> str | None:
        """只拒绝系统权限弹窗或明确的已安装应用列表请求。"""

        system_dialog = observation.activity.package_name in _SYSTEM_PERMISSION_PACKAGES
        current = observation
        if system_dialog:
            native = context.actions.observe(
                include_ui_tree=True,
                include_screenshot=False,
                ui_tree_source=UiTreeSource.SYSTEM,
            )
            if native is not None:
                current = native
        elif not context.actions.resolve_in(_INSTALLED_APPS_PERMISSION, current).found:
            return None
        return cls.tap_first_in(context, (_OPTIONAL_PERMISSION_DENY,), current)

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
        return bool(
            observation is not None
            and observation.activity.package_name
            and observation.activity.package_name != self.spec.identity.package_name
        )
