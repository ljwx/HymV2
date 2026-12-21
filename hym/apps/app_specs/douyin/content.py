"""抖音极速版视频分类和互动目标。"""

from __future__ import annotations

from hym.apps.app_specs.common import IMAGE, RECYCLER, text_target
from hym.apps.specs import InteractionSpec, VideoContentSpec
from hym.apps.targets import (
    desc_locator,
    id_locator,
    layout_locator,
    ocr_locator,
    query_locator,
    target,
    text_locator,
)
from hym.core.models import Rect


def content_spec(package_name: str) -> VideoContentSpec:
    prefix = package_name + ":id/"
    feed_marker = target(
        "抖音内容标记",
        # 任务页、商品列表也共用 SplashActivity/viewpager，不能据此确认视频流。
        id_locator("用户头像ID", prefix + "user_avatar"),
        text_locator(
            "推荐顶部文本",
            "推荐",
            region=Rect(0.55, 0.04, 0.85, 0.16),
            priority=20,
        ),
        ocr_locator(
            "推荐顶部OCR", "推荐", mode="exact",
            # 慢设备截图中灰色选中标签的 Vision 置信度实测为 0.3。
            region=Rect(0.55, 0.04, 0.85, 0.16), confidence=0.30,
        ),
        ocr_locator(
            "推荐选中标签局部OCR", "推荐", mode="exact",
            # 宽区域在新版顶部会将相邻“商城”合并为“城 推荐”；局部裁剪保留精确匹配。
            region=Rect(0.60, 0.065, 0.75, 0.115), confidence=0.45,
        ),
        required=True,
    )
    # 新广告特征追加到 ad_markers，不能混入 normal_markers
    # 内容分类优先级为广告、长视频、普通视频；未分类内容默认不互动
    return VideoContentSpec(
        feed_marker=feed_marker,
        ad_markers=(
            target("抖音直播广告", desc_locator("直播广告描述", "当前直播间可用")),
            text_target("抖音广告文本", "广告"),
            target("抖音详情广告", desc_locator("查看详情描述", "查看详情")),
            target("抖音下载广告", desc_locator("立即下载描述", "立即下载")),
        ),
        normal_markers=tuple(
            text_target(f"抖音常规内容-{text}", text)
            for text in ("全屏观看", "拍同款")
        ),
        long_markers=tuple(
            text_target(f"抖音长内容-{text}", text)
            for text in ("点击进入看全集", "听抖音", "合集")
        ),
        interaction=InteractionSpec(
            like_target=target(
                "抖音点赞",
                layout_locator(
                    "点赞结构",
                    IMAGE,
                    position=(0.9141, 0.5438),
                    size=(0.0975, 0.043),
                ),
            ),
            comment_target=target(
                "抖音评论",
                layout_locator(
                    "评论结构",
                    IMAGE,
                    position=(0.9141, 0.6277),
                    size=(0.0975, 0.0438),
                ),
            ),
            profile_target=target("抖音作者主页", id_locator("用户头像ID", prefix + "user_avatar")),
            profile_marker=text_target("抖音作品页标记", "获赞"),
            work_item_target=target(
                "抖音随机作品",
                query_locator(
                    "作品列表子项",
                    options={"parent_class": RECYCLER, "clickable": True, "pick": "random"},
                ),
            ),
            follow_target=target(
                "抖音关注",
                layout_locator(
                    "关注结构",
                    IMAGE,
                    position=(0.9216, 0.4910),
                    size=(0.065, 0.0292),
                ),
            ),
        ),
    )
