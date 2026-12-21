"""抖音极速版页面身份与任务导航。"""

from __future__ import annotations

from dataclasses import dataclass, replace

from hym.apps.specs import AppSpec, NavigationSpec, PopupDismissSpec
from hym.apps.targets import (
    desc_locator,
    image_locator,
    ocr_locator,
    query_locator,
    regex_locator,
    target,
    text_locator,
)
from hym.core.models import Rect
from hym.core.pages import ObservationProfile, PageSpec
from hym.runtime.context import AppContext
from hym.runtime.navigation import NavigationController
from hym.runtime.navigation_budget import navigation_operation

from . import popups


def _return_to_top():
    return target(
        "抖音返回顶部",
        text_locator("返回顶部文本", "返回顶部"),
        desc_locator("返回顶部描述", "返回顶部"),
        ocr_locator("返回顶部OCR", "返回顶部", mode="exact",
                    region=Rect(.65, .02, 1.0, .18), confidence=.4),
    )


def _regular_signin_panel():
    return target(
        "抖音常规连续签到弹窗",
        text_locator("常规连续签到标题文本", "连续签到赚大钱"),
        ocr_locator("常规连续签到标题OCR", "连续签到赚大钱", mode="exact",
                    region=Rect(.15, .30, .78, .37), confidence=.65),
    )


@navigation_operation
def _restore_task_list_top(context, spec=None):
    """复用回顶观察处理迟到干扰，不穿透签到面板或点击被遮住的入口。"""
    top, panel = _return_to_top(), _regular_signin_panel()
    popups = spec.navigation.task_intercepts if spec is not None else ()
    preserve = (panel, *(spec.navigation.task_preserve if spec is not None else ()))
    goals = (top, *preserve, *(goal for popup in popups
                             for goal in (popup.marker, popup.close_target) if goal is not None))
    for _ in range(3):
        observation = context.actions.observe_for(goals, include_screenshot=True)
        if (observation is None or observation.activity.package_name != context.app.package_name
                or NavigationController.find_preserved_layer(context, preserve, observation) is not None):
            return
        if spec is not None:
            navigation = NavigationController(spec)
            closed = navigation.dismiss_popup_in(context, popups, observation)
            if closed:
                navigation.emit_popup_dismissed(context, closed)
                context.timing.operation_delay()
                continue
            if any(popup.marker is not None and context.actions.resolve_in(popup.marker, observation).found
                   for popup in popups):
                return
        resolved = context.actions.resolve_in(top, observation)
        if resolved.target is not None and context.actions.tap_resolved(resolved.target):
            context.wait_for_page(.5)
        return


def navigation_spec(package_name: str, observation_profile: ObservationProfile) -> NavigationSpec:
    # 首页、任务页和视频流标记；同一 target 内可继续追加新版 ID 或文案作为备选
    home_marker = target(
        "抖音首页标记",
        text_locator("首页底栏文本", "首页", region=Rect(0.0, 0.90, 0.25, 1.0)),
        ocr_locator(
            "首页底部OCR",
            "首页",
            mode="exact",
            region=Rect(0.0, 0.90, 0.25, 1.0),
            confidence=0.45,
        ),
        required=True,
    )
    home_tab = target(
        "抖音首页标签",
        text_locator("首页底栏文本", "首页", region=Rect(0.0, 0.90, 0.25, 1.0)),
        ocr_locator(
            "首页底部OCR",
            "首页",
            mode="exact",
            region=Rect(0.0, 0.90, 0.25, 1.0),
            confidence=0.45,
        ),
        required=True,
    )
    task_entry = target(
        "抖音任务入口",
        text_locator("赚钱底栏文本", "赚钱", region=Rect(0.18, 0.90, 0.82, 1.0), priority=10),
        replace(desc_locator("赚钱底栏描述", "赚钱", priority=11), region=Rect(.18, .90, .82, 1.0)),
        text_locator("顶部赚钱入口文本", "赚钱", region=Rect(.68, .045, .84, .09), priority=12),
        ocr_locator(
            "赚钱入口OCR",
            "赚钱",
            mode="exact",
            region=Rect(0.18, 0.90, 0.82, 1.0),
            confidence=0.45,
            priority=20,
        ),
        ocr_locator("顶部赚钱入口OCR", "赚钱", mode="exact",
                    region=Rect(.68, .045, .84, .09), confidence=.65, priority=21),
        # 悬浮红包遮住右侧文字时，Vision 会把“赚钱”读成“赚钳”。
        # 仅在真实顶部按钮区域匹配原图，不扩大 OCR 匹配或使用固定点击坐标。
        image_locator("顶部赚钱入口遮挡图片", "douyin/top_earning_entry_obscured.png",
                      region=Rect(.68, .045, .84, .09), confidence=.90, priority=22),
        image_locator("顶部赚钱入口旧机遮挡图片", "douyin/top_earning_entry_obscured_bkl.png",
                      region=Rect(.68, .045, .84, .09), confidence=.90, priority=23),
        # 红包动画可完全盖住“钱”；仅接受原顶部入口中清晰可见的“赚”，
        # 不随红包颜色或计数追加模板，也不把正文里的赚钱文案当作入口。
        ocr_locator("顶部赚钱入口半遮挡OCR", "赚", mode="exact",
                    region=Rect(.735, .06, .78, .09), confidence=.95, priority=24),
        # 旧机字形可右移到 .783，原窄区域会截掉右笔画。原区域先试，
        # 再在同一顶部按钮中读完整的“赚”，仍要求高置信度与精确文字。
        ocr_locator("顶部赚钱入口右移半遮挡OCR", "赚", mode="exact",
                    region=Rect(.745, .06, .80, .09), confidence=.95, priority=25),
        # 紧凑页头左上多留字边，避免首笔被截掉，不降低单字置信度。
        ocr_locator("顶部赚钱入口紧凑半遮挡OCR", "赚", mode="exact",
                    region=Rect(.724, .046, .78, .09), confidence=.95, priority=26),
        image_locator("任务标签图片", "douyin/main_task_tab.png"),
        # 同一设备的底栏会切成中间“+”拍摄按钮，不能在未识别入口时盲点中间。
        required=True,
    )
    task_marker = target(
        "抖音任务页标记",
        # 赚钱页和视频流共用 SplashActivity，底层 viewpager 仍在树上。
        # 必须用界面文字排除，否则首页判断会停在赚钱页并把任务列表当成视频。
        text_locator("金币收益文本", "金币收益", contains=True),
        text_locator("现金收益文本", "现金收益", contains=True, priority=21),
        query_locator("金币收益描述", options={"contains_desc": "金币收益"}),
        query_locator("现金收益描述", options={"contains_desc": "现金收益"}),
        # 列表滚动后标题和签到可能离屏，应用树也可能为空；固定页头仍可见。
        # 仅匹配页头完整标签，避开数字、累计收益和正文中的营销文案。
        ocr_locator(
            "滚动页头金币收益OCR", "金币收益", mode="exact",
            region=Rect(.13, .075, .28, .10), confidence=.95,
        ),
        ocr_locator(
            "滚动紧凑页头金币收益OCR", "金币收益", mode="exact",
            region=Rect(.13, .046, .28, .08), confidence=.95,
        ),
        regex_locator(
            "任务列表签到奖励描述",
            r"今日签到立即领\d+金币[，,]做任务最高领\d+金币",
            region=Rect(0.0, 0.10, 0.85, 0.40),
        ),
        ocr_locator(
            "赚钱任务标题OCR",
            "赚钱任务",
            mode="contains",
            # 标题居中；左半屏会把“赚钱任务”截断，导致已到任务页仍被返回恢复。
            region=Rect(0.25, 0.03, 0.80, 0.14),
            confidence=0.25,
        ),
        ocr_locator(
            "限时任务OCR",
            "限时任务",
            mode="exact",
            region=Rect(0.0, 0.35, 0.55, 0.60),
            confidence=0.35,
        ),
        ocr_locator(
            "新版已签描述",
            r"已签[1-9]\d*天",
            mode="regex",
            region=Rect(0.0, 0.10, 1.0, 0.70),
            confidence=0.35,
        ),
        ocr_locator(
            "新版任务内容描述",
            r"(?:签到|看视频).*(?:金币|赚钱)",
            mode="regex",
            region=Rect(0.0, 0.10, 1.0, 0.85),
            confidence=0.30,
        ),
        required=True,
    )

    dismiss_update = popups.update_popup()
    coupon_popup = popups.coupon_popup()
    group_coupon_popup = popups.group_coupon_popup()
    silent_popup = popups.silent_popup()
    reservation_popup = popups.reservation_popup()
    expanded_coupon = popups._expanded_group_coupon_popup()
    return NavigationSpec(
        home_marker,
        home_tab,
        task_entry,
        task_marker,
        launch_intercepts=(dismiss_update, silent_popup, expanded_coupon, group_coupon_popup, reservation_popup),
        home_intercepts=(dismiss_update, silent_popup, coupon_popup, expanded_coupon, group_coupon_popup, reservation_popup),
        task_intercepts=(coupon_popup, expanded_coupon, group_coupon_popup, reservation_popup, PopupDismissSpec(
            marker=target(
                "抖音广告累计奖励评价弹窗",
                text_locator("累计获得奖励标题文本", "恭喜累计获得奖励"),
                ocr_locator("累计获得奖励标题OCR", "恭喜累计获得奖励", mode="exact",
                            region=Rect(.20, .35, .80, .45), confidence=.45),
            ),
            close_target=target(
                "抖音关闭累计奖励评价弹窗",
                ocr_locator("累计奖励右上角关闭OCR", r"^[×Xx✕✖]$", mode="regex",
                            region=Rect(.72, .32, .82, .40), confidence=.3),
                regex_locator("累计奖励右上角关闭文本", r"^[×Xx✕✖]$", region=Rect(.72, .32, .82, .40)),
            ),
        )),
        reselect_home_tab=False,
        home_page=PageSpec(
            "douyin.home",
            package_name,
            (home_marker, home_tab),
            forbidden_markers=(task_marker, dismiss_update.marker, silent_popup.marker),
            activity_patterns=(r"SplashActivity$",),
            # 详情页也保留 viewpager；必须同时看到首页底栏，才能点击赚钱坐标。
            minimum_markers=2,
            observation_profile=observation_profile,
        ),
        task_page=PageSpec(
            "douyin.task",
            package_name,
            (task_marker,),
            activity_patterns=(r"SplashActivity$",),
            observation_profile=observation_profile,
        ),
    )


@dataclass(frozen=True, slots=True)
class DouyinTaskPageNavigator:
    """任务页恢复统一交给公共导航，不在 App 包装中叠加重启链。"""

    spec: AppSpec
    navigation: NavigationController

    def __call__(self, context: AppContext) -> bool:
        return self.navigation.go_task_page(context)
