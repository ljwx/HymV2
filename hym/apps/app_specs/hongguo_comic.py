"""
红果免费漫剧每日流程：签到、刷漫剧、领取已达标奖励并记录余额。
任务与短剧版独立记账；首页漫剧流和赚钱页文案作为页面标记。
"""

from hym.apps.app_specs.hongguo_common import (
    HongguoVariant,
    build_hongguo_spec,
    create_hongguo_plugin,
)
from hym.apps.plugin import ComposedAppPlugin
from hym.apps.specs import AppSpec
from hym.core.models import Point


def hongguo_comic_spec() -> AppSpec:
    return build_hongguo_spec(
        HongguoVariant(
            "hongguo_comic",
            "com.kylin.read",
            "红果免费漫剧",
            "7.3.7.32",
            Point(0.125, 0.96),
            Point(0.625, 0.96),
            ("短剧", "漫剧", "推荐"),
        )
    )


def create_plugin() -> ComposedAppPlugin:
    return create_hongguo_plugin(hongguo_comic_spec())
