"""快手极速版干扰弹窗与关闭证据。"""

from __future__ import annotations

from hym.apps.app_specs.common import IMAGE, text_target
from hym.apps.specs import PopupDismissSpec
from hym.apps.targets import (
    coordinate_locator,
    image_locator,
    layout_locator,
    ocr_locator,
    regex_locator,
    region_text_target,
    target,
    text_locator,
)
from hym.core.models import Point, Rect, UiTreeSource
from hym.core.targets import LocatorKind, LocatorSpec


def invite_popup(tree_source: UiTreeSource) -> PopupDismissSpec:
    return PopupDismissSpec(
        marker=text_target(
            "快手邀请活动弹窗",
            "邀请2个新用户必得",
            ui_tree_source=tree_source,
        ),
        close_target=target(
            "快手邀请活动关闭",
            layout_locator(
                "邀请活动右上角关闭结构",
                IMAGE,
                position=(0.902, 0.214),
                size=(0.075, 0.034),
            ),
            layout_locator(
                "旧版邀请活动底部关闭结构",
                IMAGE,
                position=(0.5, 0.7003),
                size=(0.0758, 0.0340),
                priority=61,
            ),
            coordinate_locator(
                "邀请活动右上角关闭坐标",
                Point(0.902, 0.214),
                priority=90,
            ),
            metadata={"ui_tree_source": tree_source},
        ),
    )


def cash_invite_popup(tree_source: UiTreeSource) -> PopupDismissSpec:
    cash_invite_marker = target(
        "快手限时邀请现金弹窗",
        regex_locator("限时邀请现金标题", r"限时邀\s*1\s*位好友立得现金"),
        ocr_locator(
            "限时邀请现金标题OCR",
            r"限时邀\s*1\s*位好[友互]立得现[金全]",
            mode="regex",
            region=Rect(0.12, 0.36, 0.90, 0.46),
            confidence=0.4,
        ),
        metadata={"ui_tree_source": tree_source},
    )
    return PopupDismissSpec(
        marker=cash_invite_marker,
        close_target=target(
            "快手限时邀请现金关闭",
            layout_locator(
                "限时邀请右上角关闭结构",
                IMAGE,
                position=(0.91, 0.268),
                size=(0.07, 0.032),
                position_tolerance=0.025,
                size_tolerance=0.025,
            ),
            coordinate_locator("限时邀请右上角关闭坐标", Point(0.91, 0.268)),
            metadata={"ui_tree_source": tree_source},
        ),
    )


def meal_exit_popup() -> PopupDismissSpec:
    return PopupDismissSpec(
        marker=region_text_target(
            "快手饭补挽留弹窗", r"^现在能领[早午晚]饭补贴哦[！!]?$", Rect(.37, .515, .95, .61),
            strategy="饭补挽留标题", confidence=.85, mode="regex",
        ),
        close_target=region_text_target(
            "快手离开饭补挽留", "狠心离开", Rect(.06, .81, .50, .92),
            strategy="饭补左侧离开", confidence=.85,
        ),
    )


def coin_pool_popup() -> PopupDismissSpec:
    return PopupDismissSpec(
        marker=region_text_target(
            "快手投币瓜分推广弹窗", "瓜分百亿金币", Rect(.12, .32, .90, .46),
            strategy="投币活动标题", confidence=.45,
        ),
        close_target=target(
            "快手关闭投币瓜分推广",
            coordinate_locator("投币活动右上角关闭", Point(.904, .205), priority=90),
        ),
    )


def doubled_task_popup() -> PopupDismissSpec:
    return PopupDismissSpec(
        marker=target(
            "快手翻倍任务推广弹窗",
            text_locator("翻倍任务标题文本", "翻倍任务开启", region=Rect(.12, .32, .90, .46)),
            ocr_locator("翻倍任务标题OCR", r"^翻[倍信]任务开启$", mode="regex",
                        region=Rect(.12, .32, .90, .46), confidence=.45),
        ),
        close_target=target(
            "快手关闭翻倍任务推广",
            LocatorSpec(
                "翻倍任务标题上方关闭OCR", LocatorKind.ANCHOR_OFFSET,
                r"^翻[倍信]任务开启$", region=Rect(.12, .32, .90, .46), min_confidence=.45,
                options={"anchor_kind": LocatorKind.OCR_TEXT.value,
                         "anchor_options": {"mode": "regex"},
                         "offset_x": .405, "offset_y": -.187},
            ),
            coordinate_locator("翻倍任务右上角关闭", Point(.904, .181), priority=90),
        ),
    )


def location_service_popup(tree_source: UiTreeSource) -> PopupDismissSpec:
    return PopupDismissSpec(
        marker=target(
            "快手定位服务弹窗",
            text_locator("定位服务标题文本", "开启定位服务"),
            ocr_locator(
                "定位服务标题OCR",
                "开启定位服务",
                mode="exact",
                region=Rect(0.15, 0.25, 0.85, 0.55),
                confidence=0.4,
            ),
            metadata={"ui_tree_source": tree_source},
        ),
        close_target=target(
            "快手暂不开启定位服务",
            text_locator("以后再说文本", "以后再说"),
            ocr_locator(
                "以后再说OCR",
                "以后再说",
                mode="exact",
                region=Rect(0.0, 0.55, 0.5, 0.8),
                confidence=0.4,
            ),
            coordinate_locator(
                "以后再说坐标",
                Point(0.28, 0.665),
                priority=90,
            ),
            metadata={"ui_tree_source": tree_source},
        ),
    )


def livestream_coupon_popup() -> PopupDismissSpec:
    return PopupDismissSpec(
        marker=region_text_target(
            "快手双十一直播消费券弹窗", "双11购物节消费券", Rect(.25, .36, .75, .40),
            strategy="直播消费券标题", confidence=.65,
        ),
        close_target=region_text_target(
            "快手关闭双十一直播消费券", r"^[×Xx✕✖]$", Rect(.475, .73, .525, .75),
            strategy="直播消费券底部叉号", confidence=.3, mode="regex",
        ),
    )


def product_card_popup() -> PopupDismissSpec:
    return PopupDismissSpec(
        marker=target(
            "快手商品详情推广弹窗",
            regex_locator("商品卡片详情文本", r"^查看商品详情[＞>〉]?$",
                          region=Rect(.28, .64, .72, .70)),
            ocr_locator("商品卡片详情局部OCR", r"^查看商品详情[＞>〉]?$", mode="regex",
                        region=Rect(.28, .64, .72, .70), confidence=.45),
        ),
        close_target=target(
            "快手关闭商品详情推广",
            # 两机卡片宽高不同；只识别实际叉号，不能沿用详情按钮的固定偏移。
            image_locator("商品卡片新机叉号", "kuaishou/product_card_close_ana.png",
                          region=Rect(.78, .28, .92, .38), confidence=.90),
            image_locator("商品卡片旧机叉号", "kuaishou/product_card_close_bkl.png",
                          region=Rect(.78, .28, .92, .38), confidence=.90, priority=71),
        ),
    )


def friend_recommendation_popup(tree_source: UiTreeSource) -> PopupDismissSpec:
    return PopupDismissSpec(
        marker=target(
            "快手朋友推荐弹窗",
            text_locator("朋友推荐标题文本", "朋友推荐"),
            ocr_locator("朋友推荐标题OCR", "朋友推荐", mode="exact",
                        region=Rect(.25, .15, .75, .30), confidence=.65),
            metadata={"ui_tree_source": tree_source},
        ),
        close_target=target(
            "快手关闭朋友推荐",
            regex_locator("朋友推荐关闭文本", r"^[×Xx✕✖]$", region=Rect(.75, .12, .94, .32)),
            ocr_locator("朋友推荐关闭OCR", r"^[×Xx✕✖]$", mode="regex",
                        region=Rect(.75, .12, .94, .32), confidence=.3),
            coordinate_locator("朋友推荐右上角关闭", Point(.844, .213), priority=90),
            metadata={"ui_tree_source": tree_source},
        ),
    )
