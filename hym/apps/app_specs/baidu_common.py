"""百度奖励页面共用的干扰声明。"""
from dataclasses import replace

from hym.apps.specs import PopupDismissSpec
from hym.apps.targets import coordinate_locator, desc_locator, ocr_locator, target, text_locator
from hym.core.models import Point, Rect


def chest_choice_popup(display_name: str) -> PopupDismissSpec:
    return PopupDismissSpec(
        marker=target(
            f"{display_name}宝箱奖励选择弹窗",
            text_locator("宝箱奖励选择标题文本", "请选择宝箱奖励"),
            ocr_locator(
                "宝箱奖励选择标题OCR", "请选择宝箱奖励", mode="exact",
                region=Rect(.20, .23, .80, .30), confidence=.65,
            ),
        ),
        close_target=target(
            f"{display_name}关闭宝箱奖励选择",
            replace(desc_locator("宝箱奖励选择关闭描述", "关闭"), region=Rect(.78, .17, .95, .27)),
            ocr_locator(
                "宝箱奖励选择关闭OCR", r"[×Xx✕✖]", mode="regex",
                region=Rect(.78, .17, .95, .27), confidence=.3,
            ),
            coordinate_locator("宝箱奖励选择关闭坐标", Point(.882, .222), priority=210),
        ),
    )
