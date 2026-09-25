from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

from hym.core.models import Observation
from hym.core.ports import OcrEnginePort


class AppRiskKind(str, Enum):
    ACCOUNT_RESTRICTED = "account_restricted"
    LOGIN_REQUIRED = "login_required"
    CAPTCHA_REQUIRED = "captcha_required"
    ACTIVITY_BUSY = "activity_busy"


@dataclass(frozen=True, slots=True)
class AppRiskSignal:
    kind: AppRiskKind
    evidence: str


class AppRiskDetected(RuntimeError):
    def __init__(self, signal: AppRiskSignal) -> None:
        self.signal = signal
        super().__init__(f"检测到应用风险状态: {signal.kind.value} ({signal.evidence})")


class SafetyLimitExceeded(RuntimeError):
    pass


_RISK_PATTERNS: tuple[tuple[AppRiskKind, re.Pattern[str]], ...] = (
    (
        AppRiskKind.ACCOUNT_RESTRICTED,
        re.compile(r"账号(?:已被)?(?:封禁|封号|冻结|限制)|账号(?:存在)?异常|账号存在风险"),
    ),
    (
        AppRiskKind.LOGIN_REQUIRED,
        re.compile(r"登录(?:已)?(?:失效|过期)|请重新登录|登录状态异常"),
    ),
    (
        AppRiskKind.CAPTCHA_REQUIRED,
        re.compile(r"安全验证|身份验证|请输入验证码|完成验证后继续|滑块验证"),
    ),
    (
        AppRiskKind.ACTIVITY_BUSY,
        re.compile(
            r"活动(?:太)?繁忙|操作过于频繁|操作频繁|请求过于频繁|"
            r"(?:系统|服务).{0,6}繁忙.{0,8}稍后再试"
        ),
    ),
)


def detect_app_risk(
    observation: Observation,
    ocr: OcrEnginePort | None = None,
) -> AppRiskSignal | None:
    texts = [
        value.strip()
        for node in observation.ui_nodes
        for value in (node.text or "", node.description or "")
        if value.strip()
    ]
    texts.extend(item.text.strip() for item in observation.ocr_texts if item.text.strip())
    if observation.screenshot is not None and ocr is not None and not observation.ocr_texts:
        try:
            texts.extend(item.text.strip() for item in ocr.recognize(observation.screenshot) if item.text.strip())
        except Exception:
            pass
    combined = "\n".join(texts)
    for kind, pattern in _RISK_PATTERNS:
        match = pattern.search(combined)
        if match is not None:
            return AppRiskSignal(kind, match.group(0))
    return None
