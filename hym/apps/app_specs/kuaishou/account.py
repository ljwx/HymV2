"""快手极速版账户余额与只读提现信息。"""

from __future__ import annotations

from hym.apps.specs import BalanceAssetSpec, BalanceSpec, WithdrawalSpec
from hym.apps.targets import ocr_locator, target, text_locator
from hym.core.models import Rect, UiTreeSource


def balance_spec(tree_source: UiTreeSource) -> BalanceSpec:
    # 任务页顶部左右分别是金币和现金，两个字段都命中后才写入当天状态。
    return BalanceSpec(
        assets=(
            BalanceAssetSpec(
                "coin",
                "金币",
                target(
                    "快手金币余额",
                    ocr_locator(
                        "顶部金币数字OCR",
                        r"^\d[\d,]*$",
                        mode="regex",
                        region=Rect(0.05, 0.14, 0.35, 0.23),
                        confidence=0.45,
                    ),
                    metadata={"ui_tree_source": tree_source},
                ),
                unit="金币",
            ),
            BalanceAssetSpec(
                "cash",
                "现金",
                target(
                    "快手现金余额",
                    ocr_locator(
                        "顶部现金数字OCR",
                        r"^\d+(?:\.\d+)?$",
                        mode="regex",
                        region=Rect(0.52, 0.14, 0.82, 0.23),
                        confidence=0.30,
                    ),
                    metadata={"ui_tree_source": tree_source},
                ),
                scale=2,
                unit="元",
            ),
        ),
    )


def withdrawal_spec() -> WithdrawalSpec:
    return WithdrawalSpec(
        entry_sequence=(
            target(
                "快手提现入口",
                text_locator("领现金按钮文本", "领现金"),
                ocr_locator(
                    "领现金按钮OCR",
                    "领现金",
                    mode="exact",
                    region=Rect(0.65, 0.12, 1.0, 0.30),
                    confidence=0.45,
                ),
            ),
        ),
        available_region=Rect(0.05, 0.13, 0.45, 0.28),
        minimum_region=Rect(0.05, 0.39, 0.95, 0.58),
        details_region=Rect(0.03, 0.34, 0.97, 0.88),
    )
