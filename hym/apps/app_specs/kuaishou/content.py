"""快手极速版视频分类和互动目标。"""

from __future__ import annotations

from hym.apps.app_specs.common import text_target
from hym.apps.specs import InteractionSpec, VideoContentSpec
from hym.apps.targets import activity_locator, id_locator, ocr_locator, query_locator, target, text_locator
from hym.core.models import Rect


def content_spec(package_name: str) -> VideoContentSpec:
    prefix = package_name + ":id/"
    # 新广告特征追加到 ad_markers，不能混入 normal_markers
    # 广告标记优先于长视频和普通视频；只有非广告分类才允许概率互动
    return VideoContentSpec(
        item_identity_targets=(target("快手内容文案身份", id_locator("内容文案身份ID", prefix + "element_caption_label")),),
        feed_marker=target(
            "快手内容标记",
            id_locator("头像ID", prefix + "follow_avatar_view"),
            id_locator("直播预览ID", prefix + "layout_root_hot_live_play", priority=11),
            activity_locator(
                "视频流Activity",
                r"HomeActivity$",
                package_name=package_name,
                priority=20,
            ),
            ocr_locator(
                "视频侧栏OCR",
                r"关注|评论|分享",
                mode="regex",
                region=Rect(0.72, 0.10, 1.0, 0.92),
                confidence=0.45,
                priority=30,
            ),
            required=True,
        ),
        ad_markers=(
            target("快手购物广告", id_locator("下载进度ID", prefix + "ad_download_progress")),
            text_target("快手咨询广告", "咨询"),
            target("快手侧边广告", id_locator("侧边广告ID", prefix + "slide_play_right_link_icon")),
            target("快手广告卡片", id_locator("广告卡片ID", prefix + "ad_card_container_root")),
            target("快手广告信息", id_locator("广告信息ID", prefix + "slide_play_ad_info_layout")),
            target(
                "快手直播卖货",
                id_locator("直播预览根节点", prefix + "layout_root_hot_live_play"),
                text_locator("直播卖货文本", "直播卖货", priority=21),
                text_locator("直播入口文本", "点击进入直播间", priority=22),
            ),
            target(
                "快手推广文案",
                ocr_locator(
                    "推广关键词OCR",
                    r"私信|下单|购买|咨询|预约|到店|门店|加微信|领券|立即抢购|免费领取",
                    mode="regex",
                    region=Rect(0.0, 0.10, 0.85, 0.93),
                    confidence=0.6,
                ),
            ),
        ),
        normal_markers=(
            text_target("快手全屏内容", "全屏观看"),
            text_target("快手演绎声明", "作者声明：演绎情节，仅供娱乐"),
            target("快手作品文案", id_locator("作品文案ID", prefix + "element_caption_label")),
            target("快手常规入口", id_locator("常规入口ID", prefix + "general_entry_single_root_view")),
            target("快手图文内容", id_locator("图文ID", prefix + "pic_text")),
            target("快手日期内容", id_locator("日期ID", prefix + "create_date_tv")),
        ),
        long_markers=tuple(
            text_target(f"快手长内容-{text}", text)
            for text in ("继续观看完整版", "完整版", "合集")
        ),
        interaction=InteractionSpec(
            like_target=target("快手点赞", id_locator("点赞ID", prefix + "like_icon")),
            comment_target=target("快手评论", id_locator("评论ID", prefix + "comment_icon")),
            profile_target=target("快手作者主页", id_locator("用户名ID", prefix + "user_name_text_view")),
            profile_marker=target(
                "快手作品页标记",
                id_locator("快手号ID", prefix + "profile_user_kwai_id"),
            ),
            work_item_target=target(
                "快手随机作品",
                query_locator(
                    "作品列表子项",
                    options={
                        "parent_resource_id": prefix + "recycler_view",
                        "clickable": True,
                        "pick": "random",
                    },
                ),
            ),
            follow_target=target("快手关注", id_locator("关注ID", prefix + "follow_button")),
        ),
    )
