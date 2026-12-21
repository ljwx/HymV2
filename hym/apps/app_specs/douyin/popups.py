"""抖音极速版干扰弹窗与关闭证据。"""

from __future__ import annotations

from hym.apps.specs import PopupDismissSpec
from hym.apps.targets import ocr_locator, regex_locator, region_text_target, target, text_locator
from hym.core.models import Rect


def _expanded_group_coupon_popup():
    """旧机新版大卡片；不复用较矮卡片的关闭坐标。"""
    return PopupDismissSpec(
        marker=region_text_target(
            "抖音大卡片团购超值券弹窗", "团购超值券", Rect(.53, .26, .80, .29),
            strategy="大卡片团购券名称", confidence=.65,
        ),
        close_target=target(
            "抖音关闭大卡片团购超值券",
            ocr_locator("大卡片团购券关闭OCR", r"^[×Xx✕✖]$", mode="regex",
                        region=Rect(.47, .82, .53, .845), confidence=.3),
        ),
    )


def update_popup() -> PopupDismissSpec:
    update_prompt = target(
        "抖音版本更新弹窗",
        text_locator("检测到更新文本", "检测到更新"),
        ocr_locator(
            "检测到更新OCR", "检测到更新", mode="exact",
            region=Rect(0.15, 0.40, 0.85, 0.53), confidence=0.4,
        ),
    )
    return PopupDismissSpec(
        marker=update_prompt,
        close_target=target(
            "抖音暂不更新",
            text_locator("以后再说文本", "以后再说"),
            ocr_locator(
                "更新以后再说OCR", "以后再说", mode="exact",
                region=Rect(0.20, 0.70, 0.80, 0.79), confidence=0.4,
            ),
        ),
    )


def coupon_popup() -> PopupDismissSpec:
    return PopupDismissSpec(
        marker=target(
            "抖音购物优惠券弹窗",
            text_locator("优惠券弹窗标题文本", "恭喜获得优惠券"),
            ocr_locator("优惠券弹窗标题OCR", "恭喜获得优惠券", mode="exact",
                        region=Rect(.15, .20, .85, .38), confidence=.4),
        ),
        close_target=target(
            "抖音关闭购物优惠券",
            ocr_locator("优惠券底部关闭OCR", r"^[×Xx✕✖]$", mode="regex",
                        region=Rect(.40, .68, .60, .82), confidence=.3),
            regex_locator("优惠券底部关闭文本", r"^[×Xx✕✖]$", region=Rect(.40, .68, .60, .82)),
        ),
    )


def group_coupon_popup() -> PopupDismissSpec:
    return PopupDismissSpec(
        marker=target(
            "抖音团购超值券弹窗",
            text_locator("团购超值券标题文本", "恭喜获得团购超值券"),
            ocr_locator("团购超值券标题OCR", r"^恭喜获[得碍]团购超值券$", mode="regex",
                        region=Rect(.08, .16, .94, .23), confidence=.45),
        ),
        close_target=target(
            "抖音关闭团购超值券",
            ocr_locator("团购超值券底部关闭OCR", r"^[×Xx✕✖]$", mode="regex",
                        region=Rect(.40, .72, .60, .82), confidence=.3),
            regex_locator("团购超值券底部关闭文本", r"^[×Xx✕✖]$", region=Rect(.40, .72, .60, .82)),
        ),
    )


def silent_popup() -> PopupDismissSpec:
    silent_prompt = region_text_target(
        "抖音无声进入提示", "设置无声进入抖音", Rect(.23, .78, .77, .84),
        strategy="无声进入标题", confidence=.9,
    )
    return PopupDismissSpec(
        marker=silent_prompt,
        visual_on_launch=True,
        close_target=region_text_target(
            "抖音拒绝无声进入设置", "拒绝", Rect(.03, .90, .47, .995),
            strategy="拒绝无声进入设置", confidence=.9,
        ),
    )


def reservation_popup() -> PopupDismissSpec:
    return PopupDismissSpec(
        marker=target(
            "抖音预约礼包弹窗",
            regex_locator("预约礼包标题文本", r"今日\s*预约\s*明日\s*领奖",
                          region=Rect(.05, .20, .95, .45)),
            ocr_locator("预约礼包标题OCR", r"今日\s*预约\s*明日\s*领奖", mode="regex",
                        region=Rect(.08, .25, .92, .35), confidence=.3),
        ),
        close_target=target(
            "抖音关闭预约礼包",
            ocr_locator("预约礼包底部关闭OCR", r"^[×Xx✕✖]$", mode="regex",
                        region=Rect(.42, .77, .58, .84), confidence=.3),
            regex_locator("预约礼包底部关闭文本", r"^[×Xx✕✖]$", region=Rect(.42, .77, .58, .84)),
        ),
    )
