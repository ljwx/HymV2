"""抖音极速版账户余额与只读提现信息。"""

from __future__ import annotations

from dataclasses import dataclass

from hym.apps.specs import BalanceAssetSpec, BalanceSpec, WithdrawalSpec
from hym.apps.targets import ocr_locator, regex_locator, target, text_locator
from hym.core.models import Rect
from hym.runtime.context import AppContext
from hym.runtime.navigation_budget import navigation_operation

from .pages import DouyinTaskPageNavigator, _restore_task_list_top


def balance_spec() -> BalanceSpec:
    # 金币和现金位于赚钱页标题下方的账户卡片；区域保持互斥，避免读取任务奖励数字。
    return BalanceSpec(
        assets=(
            BalanceAssetSpec(
                "coin",
                "金币",
                target(
                    "抖音金币余额",
                    regex_locator(
                        "顶部金币数字文本",
                        r"^\d[\d,]*$",
                        region=Rect(0.06, 0.14, 0.38, 0.21),
                        priority=30,
                    ),
                    ocr_locator(
                        "顶部金币数字OCR",
                        r"^\d[\d,]*$",
                        mode="regex",
                        region=Rect(0.06, 0.14, 0.38, 0.21),
                        confidence=0.45,
                    ),
                ),
                unit="金币",
            ),
            BalanceAssetSpec(
                "cash",
                "现金",
                target(
                    "抖音现金余额",
                    regex_locator(
                        "顶部现金数字文本",
                        r"^\d+\.\d{2}$",
                        region=Rect(0.42, 0.14, 0.72, 0.21),
                        priority=30,
                    ),
                    ocr_locator(
                        "顶部现金数字OCR",
                        r"^\d+\.\d{2}$",
                        mode="regex",
                        region=Rect(0.42, 0.14, 0.72, 0.21),
                        # 粗体 3 会被 Vision 以 .5 置信度读成 5；不将弱识别当成账户金额。
                        confidence=0.65,
                    ),
                    ocr_locator(
                        "顶部现金数字局部OCR",
                        # 账户现金固定显示两位小数；遮挡后只剩“35”不能当作 35 元。
                        r"^\d+\.\d{2}$",
                        mode="regex",
                        region=Rect(0.47, 0.15, 0.73, 0.20),
                        confidence=0.65,
                        priority=79,
                    ),
                    ocr_locator(
                        "旧设备现金数字紧凑局部OCR",
                        r"^\d+\.\d{2}$", mode="regex",
                        region=Rect(.49, .16, .71, .195),
                        confidence=.65, priority=78,
                    ),
                    ocr_locator(
                        "下移账户现金数字局部OCR",
                        r"^\d+\.\d{2}$", mode="regex",
                        # 新版账户卡片金额下移；旧局部区域会截断小数。
                        # 保留完整字边；11 月 3 日 6.01 的更窄区域只有 .5 置信度。
                        region=Rect(.48, .17, .69, .215),
                        confidence=.65, priority=80,
                    ),
                    ocr_locator(
                        "下移现金数字窄边备用OCR",
                        r"^\d+\.\d{2}$", mode="regex",
                        # 6.16 原图：旧裁剪为 .5，缩小空白边后为 1.0。
                        # 最后才尝试，不放宽金额格式或置信度，也不再读取设备。
                        region=Rect(.47, .17, .68, .212),
                        confidence=.65, priority=81,
                    ),
                ),
                scale=2,
                unit="元",
            ),
        ),
        page_marker=target(
            "抖音顶部账户卡片",
            text_locator("账户卡片金币标题文本", "金币收益", contains=True,
                         region=Rect(.06, .12, .38, .165)),
            text_locator("账户卡片现金标题文本", "现金收益", contains=True,
                         region=Rect(.42, .12, .73, .165)),
            ocr_locator("账户卡片现金标题OCR", "现金收益", mode="contains",
                        region=Rect(.08, .12, .73, .165), confidence=.45),
            ocr_locator("遮罩下账户现金标题局部OCR", "现金收益", mode="exact",
                        region=Rect(.50, .145, .635, .165), confidence=.45, priority=79),
            ocr_locator("旧设备账户现金标题局部OCR", "现金收益", mode="exact",
                        region=Rect(.49, .125, .65, .15), confidence=.65),
        ),
    )


def withdrawal_spec() -> WithdrawalSpec:
    return WithdrawalSpec(
        entry_sequence=(
            target(
                "抖音提现入口",
                text_locator("去提现按钮文本", "去提现"),
                ocr_locator(
                    "去提现按钮OCR",
                    "去提现",
                    mode="exact",
                    region=Rect(0.65, 0.12, 1.0, 0.30),
                    confidence=0.45,
                ),
            ),
        ),
        available_region=Rect(0.25, 0.20, 0.72, 0.36),
        minimum_region=Rect(0.05, 0.45, 0.95, 0.72),
        details_region=Rect(0.03, 0.38, 0.97, 0.90),
    )


@dataclass(frozen=True, slots=True)
class DouyinBalancePageNavigator:
    """复用返回顶部入口，使余额采集避开滚动后的任务数字。"""

    task_page: DouyinTaskPageNavigator

    @navigation_operation
    def __call__(self, context: AppContext) -> bool:
        if not self.task_page(context):
            return False
        _restore_task_list_top(context, getattr(self.task_page, "spec", None))
        return True
