"""非必要权限拦截只读取明确的请求和拒绝选项。"""
from __future__ import annotations

from hym.core.models import Observation, UiTreeSource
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
PERMISSION_TARGETS = (_INSTALLED_APPS_PERMISSION, _OPTIONAL_PERMISSION_DENY)


def dismiss_optional_permission(
    context: AppContext,
    observation: Observation,
    *,
    app_package: str,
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
        # 读取系统树时弹窗可能已消失，不可借用下一个页面的“拒绝”按钮。
        if native is None or native.activity != observation.activity:
            return None
        current = native
    elif (observation.activity.package_name != app_package
          or not context.actions.resolve_in(_INSTALLED_APPS_PERMISSION, current).found):
        return None
    denial = context.actions.resolve_in(_OPTIONAL_PERMISSION_DENY, current)
    if denial.found and denial.target is not None and context.actions.tap_resolved(denial.target):
        return _OPTIONAL_PERMISSION_DENY.target_id
    return None
