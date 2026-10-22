"""百度奖励页面共用的干扰声明。"""
from dataclasses import replace

from hym.apps.specs import PopupDismissSpec
from hym.apps.targets import coordinate_locator, desc_locator, ocr_locator, target, text_locator
from hym.core.models import Point, Rect


def balance_header(display_name: str):
    return target(
        f"{display_name}顶部账户卡片",
        text_locator("顶部现金收益标题文本", "现金收益", contains=True,
                     region=Rect(.02, .05, .70, .115)),
        ocr_locator("顶部现金收益标题局部OCR", "现金收益", mode="contains",
                    region=Rect(.40, .08, .60, .105), confidence=.45, priority=79),
        ocr_locator("顶部金币收益标题局部OCR", "金币收益", mode="contains",
                    region=Rect(.065, .08, .215, .105), confidence=.45, priority=79),
        ocr_locator("顶部现金收益标题OCR", "现金收益", mode="contains",
                    region=Rect(.35, .05, .70, .115), confidence=.45),
        ocr_locator("顶部金币收益标题OCR", "金币收益", mode="contains",
                    region=Rect(.02, .05, .35, .115), confidence=.45),
    )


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
