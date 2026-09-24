"""
红果免费短剧每日流程：签到、刷短剧、领取已达标奖励并记录余额。
任务只点击有完成证据的直接奖励；首页短剧流和赚钱页文案作为页面标记。
"""

from hym.apps.app_specs.hongguo_common import (
    HongguoVariant,
    build_hongguo_spec,
    create_hongguo_plugin,
)
from hym.apps.plugin import ComposedAppPlugin
from hym.apps.specs import AppSpec
from hym.core.models import Point


def hongguo_short_drama_spec() -> AppSpec:
    return build_hongguo_spec(
        HongguoVariant(
            "hongguo_short_drama",
            "com.phoenix.read",
            "红果免费短剧",
            "7.3.7.32",
            Point(0.10, 0.96),
            Point(0.70, 0.96),
            ("漫剧", "真人剧", "推荐"),
        )
    )


def create_plugin() -> ComposedAppPlugin:
    return create_hongguo_plugin(hongguo_short_drama_spec())
