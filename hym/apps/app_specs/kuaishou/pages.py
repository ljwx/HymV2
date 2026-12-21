"""快手极速版页面身份与任务导航。"""

from __future__ import annotations

from hym.apps.app_specs.common import text_target
from hym.apps.specs import NavigationSpec, PopupDismissSpec
from hym.apps.targets import (
    activity_locator,
    coordinate_locator,
    desc_locator,
    id_locator,
    ocr_locator,
    regex_locator,
    region_text_target,
    target,
    text_locator,
)
from hym.core.models import Point, Rect, SwipeGesture, SystemKey
from hym.core.pages import ObservationProfile, PageSpec
from hym.runtime.context import AppContext
from hym.runtime.navigation import NavigationController
from hym.runtime.navigation_budget import navigation_operation

from . import popups
from .check_in import _signin_success, _video_signin_entry
from .rewards import _chest_choice_marker, _chest_receipt_popup


def _scrolled_task_header():
    return region_text_target(
        "快手任务列表悬浮收益栏", r"^金币\s*[:：]\s*\d[\d,]*$", Rect(0, .06, .28, .10),
        strategy="任务列表悬浮金币栏", confidence=.45, mode="regex",
    )


def _private_message_ad_markers():
    return (
        region_text_target(
            "快手推广私信咨询按钮", "私信咨询", Rect(.18, .30, .85, .72),
            strategy="推广私信咨询", confidence=.65,
        ),
        target("快手推广结束重播提示",
               text_locator("推广结束重播文本", "点击重播", region=Rect(.25, .58, .75, .80)),
               ocr_locator("推广结束重播OCR", "点击重播", mode="exact",
                           region=Rect(.35, .625, .66, .67), confidence=.65)),
    )


def navigation_spec(package_name: str, observation_profile: ObservationProfile) -> NavigationSpec:
    tree_source = observation_profile.ui_tree_source
    prefix = package_name + ":id/"
    # 首页和任务页标记；同一 target 内可继续追加新版 ID 或文案作为备选
    home_marker = target(
        "快手首页标记",
        id_locator("首页底栏", prefix + "bottom_bar_container"),
        activity_locator(
            "首页Activity",
            r"HomeActivity$",
            package_name=package_name,
            priority=40,
        ),
        required=True,
        metadata={"ui_tree_source": tree_source},
    )
    home_tab = target(
        "快手首页标签",
        text_locator("首页底部文本", "首页", region=Rect(0.0, 0.90, 0.25, 1.0)),
        desc_locator("首页底部描述", "首页"),
        ocr_locator(
            "首页底部OCR",
            "首页",
            mode="exact",
            region=Rect(0.0, 0.88, 0.25, 1.0),
            confidence=0.45,
            priority=30,
        ),
        coordinate_locator("首页底部坐标", Point(0.12, 0.96), priority=90),
        required=True,
        metadata={"ui_tree_source": tree_source},
    )
    task_marker = target(
        "快手任务页标记",
        text_locator("任务中心标题", "任务中心", contains=True),
        ocr_locator(
            "任务中心标题OCR",
            "任务中心",
            mode="contains",
            confidence=0.25,
            priority=20,
        ),
        *_scrolled_task_header().locators,
        required=True,
        metadata={"ui_tree_source": tree_source},
    )

    invite_popup = popups.invite_popup(tree_source)
    cash_invite_popup = popups.cash_invite_popup(tree_source)
    meal_exit_popup = popups.meal_exit_popup()
    coin_pool_popup = popups.coin_pool_popup()
    doubled_task_popup = popups.doubled_task_popup()
    location_service_popup = popups.location_service_popup(tree_source)
    livestream_coupon_popup = popups.livestream_coupon_popup()
    product_card_popup = popups.product_card_popup()
    friend_recommendation_popup = popups.friend_recommendation_popup(tree_source)
    return NavigationSpec(
        home_marker=home_marker,
        home_tab=home_tab,
        task_entry=target(
            "快手任务入口",
            text_locator("任务底部文本", "去赚钱", region=Rect(0.55, 0.90, 0.85, 1.0)),
            desc_locator("任务底部描述", "去赚钱"),
            ocr_locator(
                "任务底部OCR",
                "去赚钱",
                mode="exact",
                region=Rect(0.55, 0.90, 0.85, 1.0),
                confidence=0.45,
                priority=20,
            ),
            coordinate_locator("任务底部坐标", Point(0.67, 0.96), priority=90),
            required=True,
            metadata={"ui_tree_source": tree_source},
        ),
        task_marker=task_marker,
        task_preserve=(_video_signin_entry(task_row=False), text_target("快手保留签到弹层", "立即签到"),
                       _signin_success(), _chest_choice_marker()),
        # 下翻列表已加载时先交给 App 导航恢复顶部，不能在公共验收处拦死。
        task_ready=(target(
            "快手任务内容已加载",
            regex_locator("任务内容文字", r"日常任务|看广告得金币|刷广告视频赚金币|到饭点领饭补|搜索看广告|搜索赚金币|看短剧领金币|每日种菜得金币|立即签到|看视频\s*[12]\s*分钟签到"),
            ocr_locator(
                "任务内容OCR", r"日常任务|看广告得金币|刷广告视频赚金币|到饭点领饭补|搜索看广告|搜索赚金币|看短剧领金币|每日种菜得金币|立即签到|看视频\s*[12]\s*分钟签到",
                mode="regex", region=Rect(0.0, 0.23, 1.0, 0.9), confidence=0.4,
            ),
            metadata={"ui_tree_source": tree_source},
        ), _scrolled_task_header()),
        task_intercepts=(product_card_popup, livestream_coupon_popup, friend_recommendation_popup, location_service_popup, invite_popup, cash_invite_popup,
                         coin_pool_popup, doubled_task_popup, _chest_receipt_popup()),
        launch_dismiss=(
            target(
                "快手启动关闭",
                id_locator("启动关闭ID", prefix + "close_btn"),
                metadata={"ui_tree_source": tree_source},
            ),
        ),
        launch_intercepts=(product_card_popup, livestream_coupon_popup, friend_recommendation_popup, location_service_popup, invite_popup, cash_invite_popup, coin_pool_popup,
                           doubled_task_popup),
        home_intercepts=(
            product_card_popup,
            livestream_coupon_popup,
            meal_exit_popup,
            PopupDismissSpec(
                close_target=text_target(
                    "快手确认离开",
                    "离开",
                    ui_tree_source=tree_source,
                )
            ),
            location_service_popup,
            friend_recommendation_popup,
            invite_popup,
            cash_invite_popup,
            coin_pool_popup,
            doubled_task_popup,
            _chest_receipt_popup(),
        ),
        home_page=PageSpec(
            "kuaishou.home",
            package_name,
            # 作者主页也会保留底栏容器，必须同时看到“首页”标签才算首页。
            (home_marker, home_tab),
            forbidden_markers=(task_marker, product_card_popup.marker, livestream_coupon_popup.marker, friend_recommendation_popup.marker,
                               invite_popup.marker, cash_invite_popup.marker),
            activity_patterns=(r"HomeActivity$",),
            minimum_markers=2,
            observation_profile=observation_profile,
        ),
        task_page=PageSpec(
            "kuaishou.task",
            package_name,
            (task_marker,),
            activity_patterns=(r"HomeActivity$", r"KwaiRnActivity$", r"KwaiYodaWebViewActivity$"),
            observation_profile=observation_profile,
        ),
    )


class KuaishouNavigationController(NavigationController):
    """任务列表保留滚动位置时，先恢复签到、余额和宝箱所在区域。"""

    @classmethod
    def dismiss_popup_in(cls, context, popups, observation):
        # 此结束页没有叉号；只根据当前帧的两个明确标记返回，不触碰咨询或重播。
        if (observation.activity.package_name == "com.kuaishou.nebula"
                and observation.activity.activity_name.endswith("HomeActivity")
                and all(context.actions.resolve_in(marker, observation).found
                        for marker in _private_message_ad_markers())):
            return "快手返回私信推广结束页" if context.actions.press(SystemKey.BACK) else None
        return NavigationController.dismiss_popup_in(context, popups, observation)

    @navigation_operation
    def go_task_page(self, context: AppContext) -> bool:
        if not NavigationController.go_task_page(self, context):
            return False
        sticky = _scrolled_task_header()
        navigation = self.spec.navigation
        for attempt in range(5):
            observation = context.actions.observe_for(
                (sticky, navigation.task_marker, *navigation.task_preserve), include_screenshot=True,
            )
            if observation is None:
                return False
            if self.dismiss_system_prompt(context, observation):
                continue
            if observation.activity.package_name != self.spec.identity.package_name:
                return False
            if self.find_preserved_layer(context, navigation.task_preserve, observation) is not None:
                return True
            if not context.actions.resolve_in(sticky, observation).found:
                return context.actions.resolve_in(navigation.task_marker, observation).found
            if attempt == 4:
                return False
            if not context.actions.swipe(SwipeGesture(Point(.50, .28), Point(.50, .84), .65)):
                return False
            context.emit("navigation.task.scroll_top", "恢复快手任务列表顶部",
                         "任务列表保留了下翻位置，先恢复签到与余额区域", status="recovering")
            context.timing.operation_delay()
        return False
