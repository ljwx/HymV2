"""App 规格声明使用的少量公共常量和目标构造器。"""

from __future__ import annotations

from hym.runtime.navigation_budget import navigation_operation

from dataclasses import dataclass

from hym.apps.specs import PopupDismissSpec
from hym.apps.targets import ocr_locator, regex_locator, target, text_locator
from hym.core.models import UiTreeSource
from hym.core.targets import TargetSpec
from hym.runtime.context import AppContext
from hym.runtime.navigation import NavigationController

TEXT = "android.widget.TextView"
BUTTON = "android.widget.Button"
IMAGE = "android.widget.ImageView"
GROUP = "android.view.ViewGroup"
FRAME = "android.widget.FrameLayout"
RECYCLER = "androidx.recyclerview.widget.RecyclerView"


def ad_reward_receipt(target_id: str) -> TargetSpec:
    """“已获得权限”等文案也会出现在广告页，必须同时看到奖励对象。"""
    receipt = r"(?:已(?:获得|领取)\s*(?:\d+\s*金币|(?:广告)?奖励)|(?:金币|奖励)已(?:获得|领取))"
    return target(
        target_id,
        regex_locator(f"{target_id}-Poco", receipt),
        ocr_locator(f"{target_id}-OCR", receipt, mode="regex"),
    )


def text_target(
    target_id: str,
    text: str,
    *,
    contains: bool = False,
    required: bool = False,
    ui_tree_source: UiTreeSource | None = None,
) -> TargetSpec:
    """优先匹配文字节点，结构树不可用时再用 OCR 补充。"""

    return target(
        target_id,
        text_locator(f"{target_id}-Poco", text, contains=contains),
        ocr_locator(
            f"{target_id}-OCR",
            text,
            mode="contains" if contains else "exact",
        ),
        required=required,
        metadata={"ui_tree_source": ui_tree_source} if ui_tree_source else None,
    )


@dataclass(frozen=True, slots=True)
class TaskPagePopupNavigator:
    """任务页被指定弹窗遮挡时，有限关闭后再确认页面。"""

    navigation: NavigationController
    popups: tuple[PopupDismissSpec, ...]
    max_dismissals: int = 3

    @navigation_operation
    def __call__(self, context: AppContext) -> bool:
        # 弹窗只声明规则；公共导航负责识别、关闭、等待和最终验收。
        # 不在外层再跑一套关闭循环或重新申请整条恢复链。
        return self.navigation.with_task_popups(self.popups, self.max_dismissals).go_task_page(context)
