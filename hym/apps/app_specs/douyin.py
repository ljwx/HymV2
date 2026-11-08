"""
抖音极速版业务核对说明

维护约定：
- 同一个 target(...) 内的 ID、文字、描述、OCR、图片和结构定位是“任选一个命中”。
- 同一业务状态出现新 ID/文案时，在原 target 内追加 locator；出现新的页面状态或流程分支时，
  才新增 target 或 CheckInStageSpec。保留旧标记，target_id 和策略名称不要随意改名，便于查日志。

阅读与调参：
- 本文件从上到下依次声明页面导航、激励广告、签到、余额、提现信息、时段奖励、视频分类与互动；
  target 和 locator 的中文名称会原样进入日志，可直接对应真机命中过程。
- 次数、概率和等待时长不写死在流程里，在 config/automation.json 的 douyin.options 调整：
  content_count_* 控制刷视频数量，*_duration_* 控制各类视频时长，*_probability 控制随机行为，
  ad_task_count_* 和 ad_* 控制广告轮数及等待，skip_content 可临时跳过内容任务。

每日流程：启动应用 -> 签到/刷视频随机先后 -> 领取时段奖励 -> 按概率执行广告任务；
余额在这些步骤中随机插入，首次没记录成功时会在收尾补一次；最后只读更新提现门槛。

任务与限制：
- 签到每天最多完成一次，并按当前页面动态匹配新版面板、旧版进度条或确认领取页。
- “去签到”和旧版“进度条”只负责打开下一层，不算领取；“主动签到/立即签到领”才是提交动作。
- “今日预约明日领奖”推广只关闭；预约入口不属于签到，也不能作为到账凭据。
- 命中“已签到N天”或“打开签到提醒按钮”才确认完成。提交后状态不明时当天不重复领取。
- 余额从任务页顶部识别金币和现金；两个字段都命中后每天记录一次，失败时不写完成状态。
- 时段奖励匹配“开宝箱得金币”或右下角“领N”，兼容到账提示和“获得开宝箱奖励”弹窗，可继续看奖励广告。
- 刷视频时先分类广告、长视频和普通视频；明确广告只短暂停留且禁止互动。
- 当前普通视频标记覆盖不足，未分类内容按普通观看节奏浏览且不互动，不直接当成疑似广告。
- 普通视频约 8% 快速划过、25% 尝试完整观看，其余按常规时长观看；所有比例和时长可独立配置。
- 普通/长视频可按配置概率关注、点赞、查看评论、进入作者主页并浏览随机作品。
- 明确广告仍快速划走；后续只有找到可靠的新广告信号，才补进广告标记组。

页面与状态标记：
- 首页：底部“首页” + 视频流标记（user_avatar/顶部“推荐”任选），且不能出现任务页标记。
- 已确认处于视频流时不重复点击“首页”，避免在单视频和视频列表之间切换。
- “检测到更新”弹窗点击“以后再说”，并排除为可操作首页，避免在遮罩下浏览。
- 任务入口：识别底部“赚钱”文字、描述或图片，支持底栏位置变化；不盲点中间拍摄按钮。任务页：“金币收益”/
  “现金收益”的文字或描述，以及新版“今日签到立即领…金币，做任务最高领…金币”描述，
  兼容“已签到N天”/标题“赚钱任务”/新版签到或看视频任务 OCR。
  列表下翻时先点“返回顶部”，再识别签到。
- 视频广告：“当前直播间可用”/“广告”/“查看详情”/“立即下载”。
- 普通视频：“全屏观看”或“拍同款”；长视频：“点击进入看全集”/“听抖音”/“合集”。
- 激励广告入口只在右侧出现“去观看”时点击；播放页使用
  `ExcitingVideoActivity` 或“N秒后可领奖励”，进入应用详情页后返回并优先选择“坚持退出”。

待持续校准：页面结构和文案变化时优先在对应标记组增加新分支；不能因为某一次页面成立，
就删除仍可能出现的旧版签到和广告分支。
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from hym.apps.app_specs.common import FRAME, GROUP, IMAGE, RECYCLER, text_target
from hym.apps.daily import DailyWorkflowBuilder
from hym.apps.plugin import ComposedAppPlugin, create_daily_plugin, create_daily_task_set
from hym.apps.specs import (
    AdSpec,
    AppSpec,
    BalanceAssetSpec,
    BalanceSpec,
    CheckInSpec,
    CheckInStageSpec,
    DurationRewardSpec,
    InteractionSpec,
    NavigationSpec,
    PopupDismissSpec,
    VideoContentSpec,
    WithdrawalSpec,
)
from hym.apps.targets import (
    activity_locator,
    coordinate_locator,
    desc_locator,
    id_locator,
    image_locator,
    layout_locator,
    ocr_locator,
    query_locator,
    regex_locator,
    target,
    text_locator,
)
from hym.core.control import TaskScope
from hym.core.models import AppIdentity, Point, Rect, SystemKey, UiTreeSource, WorkflowStatus
from hym.core.pages import ObservationProfile, PageSpec
from hym.core.targets import LocatorKind, LocatorSpec
from hym.runtime.context import AppContext, DailyActionStatus
from hym.runtime.navigation import NavigationController
from hym.runtime.rewards import BalanceTask, CheckInTask, _confirmation_grace_elapsed
from hym.runtime.navigation_budget import navigation_operation
from hym.runtime.workflow import StepDefinition, StepOutcome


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


def _regular_signin_claim():
    return target(
        "抖音常规签到领取按钮",
        regex_locator("常规签到领取文本", r"^签到领(?:\s*\d+)?$",
                      region=Rect(.18, .58, .82, .65)),
        ocr_locator("常规签到领取OCR", r"^签到领(?:\s*\d+)?$", mode="regex",
                    region=Rect(.18, .58, .82, .65), confidence=.65),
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


def _expanded_group_coupon_popup():
    """旧机新版大卡片；不复用较矮卡片的关闭坐标。"""
    return PopupDismissSpec(
        marker=target(
            "抖音大卡片团购超值券弹窗",
            text_locator("大卡片团购券名称文本", "团购超值券", region=Rect(.53, .26, .80, .29)),
            ocr_locator("大卡片团购券名称OCR", "团购超值券", mode="exact",
                        region=Rect(.53, .26, .80, .29), confidence=.65),
        ),
        close_target=target(
            "抖音关闭大卡片团购超值券",
            ocr_locator("大卡片团购券关闭OCR", r"^[×Xx✕✖]$", mode="regex",
                        region=Rect(.47, .82, .53, .845), confidence=.3),
        ),
    )


def douyin_spec() -> AppSpec:
    package_name = "com.ss.android.ugc.aweme.lite"
    prefix = "com.ss.android.ugc.aweme.lite:id/"
    observation_profile = ObservationProfile(UiTreeSource.APPLICATION)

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

    # 激励广告可能连续出现，依次处理关闭提示和“下一个广告”入口
    close_ad = target(
        "抖音广告关闭",
        desc_locator("关闭描述", "领取成功，关闭，按钮"),
        ocr_locator(
            "领取成功OCR",
            "领取成功",
            mode="exact",
            region=Rect(0.68, 0.04, 0.98, 0.16),
            confidence=0.45,
        ),
    )
    ad_landing = target(
        "抖音广告落地页",
        activity_locator(
            "广告落地页Activity",
            r"SifContainerActivity$",
            package_name=package_name,
        ),
    )
    app_detail_landing = target(
        "抖音广告应用详情页",
        text_locator("应用权限文本", "应用权限"),
        ocr_locator(
            "应用权限OCR",
            "应用权限",
            mode="exact",
            region=Rect(0.25, 0.10, 0.75, 0.22),
            confidence=0.45,
        ),
    )
    ad_exit_prompt_close = target(
        "抖音广告退出弹窗关闭",
        layout_locator(
            "退出弹窗右上角关闭结构",
            IMAGE,
            position=(0.8033, 0.3741),
            size=(0.065, 0.0292),
            position_tolerance=0.04,
            size_tolerance=0.04,
        ),
    )
    persist_exit = target(
        "抖音广告坚持退出",
        text_locator("坚持退出文本", "坚持退出"),
        ocr_locator(
            "坚持退出OCR",
            "坚持退出",
            mode="exact",
            region=Rect(0.15, 0.35, 0.85, 0.80),
            confidence=0.45,
        ),
    )
    ad = AdSpec(
        start_markers=(
            target(
                "抖音激励广告页面",
                activity_locator(
                    "激励广告Activity",
                    r"ExcitingVideoActivity$",
                    package_name=package_name,
                ),
            ),
            target(
                "抖音广告倒计时",
                text_locator("倒计时文本", "秒后可领奖励", contains=True),
                ocr_locator("倒计时OCR", "秒后可领奖励"),
            ),
        ),
        completion_markers=(close_ad, ad_landing, app_detail_landing),
        continue_targets=(target("抖音广告返回", id_locator("广告返回ID", prefix + "iv_back")),),
        next_sequences=((
            close_ad,
            target(
                "抖音下一个广告",
                desc_locator("下一个广告描述", "下一个广告"),
                layout_locator("下一个广告结构", GROUP, position=(0.5, 0.4632), size=(0.7583, 0.3928)),
            ),
        ),),
        close_targets=(close_ad, persist_exit, ad_exit_prompt_close),
        final_close_targets=(close_ad, persist_exit, ad_exit_prompt_close),
        exit_targets=(task_marker, home_marker, home_tab),
        exit_after_wait_with_back=True,
        exit_prompt_markers=(persist_exit, ad_exit_prompt_close),
        exit_prompt_close_targets=(persist_exit, ad_exit_prompt_close),
    )

    update_prompt = target(
        "抖音版本更新弹窗",
        text_locator("检测到更新文本", "检测到更新"),
        ocr_locator(
            "检测到更新OCR", "检测到更新", mode="exact",
            region=Rect(0.15, 0.40, 0.85, 0.53), confidence=0.4,
        ),
    )
    dismiss_update = PopupDismissSpec(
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
    coupon_popup = PopupDismissSpec(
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
            coordinate_locator("优惠券底部关闭坐标", Point(.50, .742)),
        ),
    )
    group_coupon_popup = PopupDismissSpec(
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
            coordinate_locator("团购超值券底部关闭坐标", Point(.50, .773)),
        ),
    )
    reservation_popup = PopupDismissSpec(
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
            coordinate_locator("预约礼包底部关闭坐标", Point(.50, .81)),
        ),
    )

    return AppSpec(
        identity=AppIdentity("douyin", package_name, "抖音极速版", "1.0.0"),
        display_name="抖音极速版",
        navigation=NavigationSpec(
            home_marker,
            home_tab,
            task_entry,
            task_marker,
            launch_intercepts=(dismiss_update, _expanded_group_coupon_popup(), group_coupon_popup, reservation_popup),
            home_intercepts=(dismiss_update, coupon_popup, _expanded_group_coupon_popup(), group_coupon_popup, reservation_popup),
            task_intercepts=(coupon_popup, _expanded_group_coupon_popup(), group_coupon_popup, reservation_popup, PopupDismissSpec(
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
                    coordinate_locator("累计奖励右上角关闭坐标", Point(.775, .361)),
                ),
            )),
            reselect_home_tab=False,
            home_page=PageSpec(
                "douyin.home",
                package_name,
                (home_marker, home_tab),
                forbidden_markers=(task_marker, update_prompt),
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
        ),

        # 每天一次；新页面层级新增 stage，同一按钮换 ID 则在原 target 中追加 locator
        # 中间阶段只负责导航，确认领取阶段才写入待确认检查点
        check_in=CheckInSpec(
            stages=(
                CheckInStageSpec(
                    "回到任务页顶部",
                    (_return_to_top(),),
                    commit_action=False,
                    reopen_for_confirmation=True,
                    wait_seconds=2.0,
                ),
                CheckInStageSpec(
                    "提交新人签到",
                    (
                        target(
                            "抖音新人签到弹窗提交",
                            regex_locator(
                                "新人立即签到文本", r"^立即签到\s*\+\s*\d+金币$",
                                region=Rect(0.18, 0.55, 0.82, 0.75),
                            ),
                            ocr_locator(
                                "新人立即签到完整按钮OCR", r"^立即签到\s*\+\s*\d+金币$",
                                mode="regex", region=Rect(0.18, 0.55, 0.82, 0.75),
                                confidence=0.65,
                            ),
                            ocr_locator(
                                "新人立即签到按钮局部OCR", r"^立即签到\s*\+\s*\d+金币$",
                                # 奖励日历与提醒开关会降低整块 OCR 置信度；只裁剪完整按钮文字。
                                mode="regex", region=Rect(.22, .64, .76, .685),
                                confidence=.65, priority=79,
                            ),
                        ),
                    ),
                    state_markers=(
                        target(
                            "抖音新人签到领取弹窗",
                            regex_locator("新人签到弹窗标题文本", r"新人签到.*领大额金币"),
                            ocr_locator(
                                "新人签到弹窗标题OCR", r"新人签到\s*领大额金币",
                                mode="regex", region=Rect(0.18, 0.25, 0.82, 0.36),
                                confidence=0.30,
                            ),
                        ),
                    ),
                    wait_seconds=2.0,
                ),
                CheckInStageSpec(
                    "领取新人签到金币",
                    (
                        target(
                            "抖音新人签到直接领取",
                            text_locator("新人签到去签到文本", "去签到"),
                            ocr_locator(
                                "新人签到去签到OCR",
                                "去签到",
                                mode="exact",
                                region=Rect(0.70, 0.50, 0.98, 0.75),
                                confidence=0.25,
                            ),
                        ),
                    ),
                    state_markers=(
                        target(
                            "抖音新人签到直接领取任务",
                            ocr_locator(
                                "新人签到直接领取任务OCR",
                                r"新人签到领",
                                mode="regex",
                                region=Rect(0.05, 0.48, 0.65, 0.72),
                                confidence=0.25,
                            ),
                        ),
                    ),
                    # 保留阶段 ID 以识别旧检查点；“去签到”只打开领取弹窗。
                    commit_action=False,
                    reopen_for_confirmation=True,
                    wait_seconds=2.0,
                ),
                CheckInStageSpec(
                    "打开钱包签到页",
                    (
                        target(
                            "抖音去签到",
                            text_locator("新人签到去查看文本", "去查看", priority=22),
                            ocr_locator(
                                "新人签到去查看OCR",
                                "去查看",
                                mode="exact",
                                region=Rect(0.70, 0.50, 0.98, 0.75),
                                confidence=0.35,
                            ),
                            LocatorSpec(
                                "天天金币签到行按钮", LocatorKind.ANCHOR_OFFSET,
                                r"^(?:今日|明日)签到立即领\d+金币", region=Rect(0.05, 0.45, 0.72, 0.92),
                                min_confidence=0.8, priority=90,
                                options={"anchor_kind": LocatorKind.UI_REGEX.value,
                                         "offset_x": 0.42, "offset_y": -0.02},
                            ),
                            LocatorSpec(
                                "天天金币签到行按钮OCR", LocatorKind.ANCHOR_OFFSET,
                                "天天领金币", region=Rect(0.12, 0.45, 0.41, 0.92),
                                min_confidence=0.4, priority=91,
                                options={"anchor_kind": LocatorKind.OCR_TEXT.value,
                                         "anchor_options": {"mode": "exact"},
                                         "offset_x": 0.57, "offset_y": 0.025},
                            ),
                        ),
                    ),
                    state_markers=(
                        target(
                            "抖音新人签到任务",
                            text_locator("新人签到领金币文本", "新人签到领金币"),
                            ocr_locator(
                                "新人签到领金币OCR",
                                "新人签到领金币",
                                mode="exact",
                                region=Rect(0.05, 0.48, 0.65, 0.68),
                                confidence=0.45,
                            ),
                            ocr_locator(
                                "新人签到领金币模糊OCR",
                                r"新人签到领",
                                mode="regex",
                                region=Rect(0.05, 0.48, 0.65, 0.72),
                                confidence=0.25,
                                priority=22,
                            ),
                            text_locator(
                                "天天领金币文本",
                                "天天领金币",
                                contains=True,
                                priority=21,
                            ),
                            regex_locator(
                                "天天金币签到任务描述",
                                r"(?:今日|明日)签到立即领\d+金币",
                                region=Rect(0.05, 0.45, 0.70, 0.92),
                            ),
                            ocr_locator(
                                "天天金币签到任务说明OCR",
                                r"(?:今日|明日)签到立即领\d+金币",
                                mode="regex",
                                region=Rect(0.05, 0.45, 0.70, 0.92),
                                confidence=0.6,
                            ),
                            ocr_locator(
                                "天天领金币OCR",
                                "天天领金币",
                                region=Rect(0.12, 0.45, 0.41, 0.92),
                                confidence=0.4,
                            ),
                        ),
                    ),
                    commit_action=False,
                    reopen_for_confirmation=True,
                    wait_seconds=5.0,
                ),
                CheckInStageSpec(
                    "领取今日签到金币",
                    (
                        target(
                            "抖音钱包今日领取",
                            text_locator(
                                "钱包今日领取文本",
                                "领取",
                                region=Rect(0.58, 0.20, 0.98, 0.45),
                            ),
                            ocr_locator(
                                "钱包今日领取OCR",
                                "领取",
                                mode="exact",
                                region=Rect(0.58, 0.20, 0.98, 0.45),
                                confidence=0.45,
                            ),
                            coordinate_locator("钱包今日领取坐标", Point(0.82, 0.33), priority=210),
                        ),
                    ),
                    state_markers=(
                        target(
                            "抖音钱包今日可领",
                            text_locator("累计金币收益文本", "累计金币收益", contains=True),
                            text_locator(
                                "钱包今日可领文本",
                                "今日可领",
                                contains=True,
                                region=Rect(0.04, 0.18, 0.70, 0.48),
                                priority=21,
                            ),
                            ocr_locator(
                                "钱包今日可领OCR",
                                r"今日可领|累计金币收益",
                                mode="regex",
                                region=Rect(0.04, 0.16, 0.98, 0.48),
                                confidence=0.4,
                            ),
                        ),
                    ),
                ),
            ),
            success_targets=(
                target(
                    "抖音签到成功",
                    text_locator(
                        "钱包今日已领文本",
                        "今日已领",
                        region=Rect(0.58, 0.20, 0.98, 0.45),
                    ),
                    ocr_locator(
                        "钱包今日已领局部OCR", "今日已领", mode="exact",
                        region=Rect(0.68, 0.29, 0.91, 0.35), confidence=0.45, priority=78,
                    ),
                    ocr_locator(
                        "钱包明日再领局部OCR", "明日再领", mode="exact",
                        region=Rect(0.04, 0.28, 0.40, 0.37), confidence=0.45, priority=79,
                    ),
                    ocr_locator(
                        "钱包今日已领OCR",
                        "今日已领",
                        mode="exact",
                        region=Rect(0.58, 0.20, 0.98, 0.45),
                        confidence=0.45,
                    ),
                    ocr_locator(
                        "钱包明日再领OCR",
                        "明日再领",
                        mode="exact",
                        region=Rect(0.04, 0.20, 0.65, 0.45),
                        confidence=0.45,
                    ),
                    ocr_locator(
                        "新人签到明天领OCR",
                        "明天领",
                        mode="exact",
                        region=Rect(0.30, 0.58, 0.62, 0.78),
                        confidence=0.35,
                    ),
                    ocr_locator(
                        "新人签到明日金币OCR",
                        r"明日签到\s*\+?\s*\d+金币",
                        mode="regex",
                        region=Rect(0.15, 0.20, 0.85, 0.40),
                        confidence=0.40,
                    ),
                    required=True,
                ),
            ),
            close_with_back=True,
            # 返顶、打开钱包、两次反证、唯一补交、到账，另留一次干扰处置。
            max_transitions=6,
            # 冷启动可能先展示昨日缓存的“明天领”；只用当前明确的去签到按钮反证。
            revalidate_cached=True,
            not_done_targets=(target(
                "抖音新人签到仍可领取",
                text_locator("新人任务去签到反证文本", "去签到",
                             region=Rect(.70, .50, .98, .75)),
                ocr_locator("新人任务去签到反证OCR", "去签到", mode="exact",
                            region=Rect(.70, .50, .98, .75), confidence=.65),
            ),),
        ),

        # 金币和现金位于赚钱页标题下方的账户卡片；区域保持互斥，避免读取任务奖励数字。
        balance=BalanceSpec(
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
        ),
        withdrawal=WithdrawalSpec(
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
        ),
        ad=ad,
        duration_reward=DurationRewardSpec(
            reward_target=target(
                "抖音时段奖励",
                desc_locator("开宝箱描述", "开宝箱得金币"),
                regex_locator(
                    "当前宝箱领取描述",
                    r"领\d+",
                    priority=21,
                    region=Rect(0.72, 0.85, 1.0, 1.0),
                ),
            ),
            success_target=target(
                "抖音奖励到账",
                text_locator("到账提示文本", "开宝箱奖励已到账"),
                text_locator("奖励弹窗标题", "获得开宝箱奖励"),
                ocr_locator("到账提示OCR", "开宝箱奖励已到账", mode="exact"),
                ocr_locator("奖励弹窗标题OCR", "获得开宝箱奖励", mode="contains"),
            ),
            ad_target=target(
                "抖音奖励广告",
                image_locator("奖励广告图片", "douyin/go_video_ad_icon.png"),
                layout_locator("奖励广告结构", GROUP, position=(0.5, 0.5535), size=(0.5866, 0.0625)),
            ),
            close_target=target(
                "抖音奖励关闭",
                image_locator("奖励关闭图片", "douyin/duration_reward_close_icon.png"),
                layout_locator("奖励关闭结构", IMAGE, position=(0.8041, 0.3164), size=(0.075, 0.0333)),
            ),
        ),

        # 新广告特征追加到 ad_markers，不能混入 normal_markers
        # 内容分类优先级为广告、长视频、普通视频；未分类内容默认不互动
        content=VideoContentSpec(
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
        ),
        ad_entry=target(
            "抖音广告任务入口",
            ocr_locator(
                "广告去观看OCR",
                "去观看",
                mode="exact",
                region=Rect(0.72, 0.12, 1.0, 0.90),
                confidence=0.45,
                priority=10,
            ),
            desc_locator("广告任务描述", "分钟完成一次"),
            text_locator("广告任务文本", "分钟完成一次", contains=True),
            ocr_locator("广告任务OCR", "分钟完成一次"),
        ),
        observation_profile=observation_profile,
    )


@dataclass(frozen=True, slots=True)
class DouyinTaskPageNavigator:
    """任务页恢复统一交给公共导航，不在 App 包装中叠加重启链。"""

    spec: AppSpec
    navigation: NavigationController

    def __call__(self, context: AppContext) -> bool:
        return self.navigation.go_task_page(context)


@dataclass(frozen=True, slots=True)
class DouyinRegularCheckInTask:
    """常规签到与钱包天天金币是不同奖励，独立保存提交与回执。"""

    spec: AppSpec
    go_task_page: DouyinTaskPageNavigator

    def run(self, context: AppContext) -> StepOutcome:
        action = "regular_check_in"
        status = context.daily_action_status(action)
        if status is DailyActionStatus.CONFIRMED:
            return StepOutcome(WorkflowStatus.ALREADY_DONE, "常规签到已有独立完成回执")
        if not self.go_task_page(context):
            return StepOutcome.failure("常规签到前无法进入任务页")
        if status is not DailyActionStatus.NOT_STARTED:
            # 已提交只读核对回执，不能因下一轮启动就再次点击领取。
            return self._confirm(context)
        # 完整翻找未见入口后，短时间内的新运行仍核对当前可见入口，
        # 不再次回顶并遍历同一列表。未找到不是已签到，也不影响钱包签到。
        previous = context.daily_value("regular_check_in_absent_search") or {}
        searched_at = previous.get("value")
        now = context.timing.clock.now().timestamp()
        interval = max(0.0, float(context.option("regular_check_in_search_interval_seconds", 3600)))
        recent_search = (isinstance(searched_at, (int, float)) and not isinstance(searched_at, bool)
                         and 0 <= now - searched_at < interval)
        if not recent_search:
            _restore_task_list_top(context, self.spec)
        panel, claim = _regular_signin_panel(), _regular_signin_claim()
        row = target(
            "抖音常规签到任务行",
            text_locator("常规签到行标题文本", "签到", region=Rect(.12, .12, .41, .92)),
            ocr_locator("常规签到行标题OCR", "签到", mode="exact",
                        region=Rect(.12, .12, .41, .92), confidence=.65),
        )
        entry = target(
            "抖音常规签到行去签到",
            text_locator("常规签到行去签到文本", "去签到", region=Rect(.70, .12, .98, .92)),
            ocr_locator("常规签到行去签到OCR", "去签到", mode="exact",
                        region=Rect(.70, .12, .98, .92), confidence=.65),
        )
        observation = None
        search_swipes = max(0, min(3, int(context.option("regular_check_in_search_swipes", 3))))
        if recent_search:
            search_swipes = 0
        for attempt in range(search_swipes + 1):
            observation = context.actions.observe_for((panel, claim, row, entry), include_screenshot=True)
            if observation is None or observation.activity.package_name != self.spec.identity.package_name:
                break
            if (context.actions.resolve_in(panel, observation).found
                    or context.actions.resolve_in(row, observation).found):
                break
            if attempt == search_swipes or not context.actions.swipe_up():
                break
            context.timing.operation_delay()
        if observation is None or observation.activity.package_name != self.spec.identity.package_name:
            return StepOutcome.unconfirmed("常规签到页面尚未确认")
        if not context.actions.resolve_in(panel, observation).found:
            if not context.actions.resolve_in(row, observation).found:
                if not recent_search and attempt == search_swipes:
                    context.mark_daily("regular_check_in_absent_search", context.timing.clock.now().timestamp())
                artifacts = context.diagnostics.capture(
                    "douyin-常规签到入口未找到", observation=observation,
                    metadata=context.diagnostic_metadata("daily", "领取常规签到", "有限查找未找到签到任务行", 0),
                )
                return StepOutcome(WorkflowStatus.SKIPPED,
                                   "常规签到完整查找冷却中，当前可见区域未见入口" if recent_search
                                   else "当前没有常规签到入口", artifacts=artifacts)
            button = context.actions.resolve_in(entry, observation)
            row_result = context.actions.resolve_in(row, observation)
            if (not button.found or button.target is None or row_result.target is None
                    or abs(button.target.point.y - row_result.target.point.y) > .04):
                return StepOutcome.skipped("当前常规签到行没有去签到按钮")
            if not context.actions.tap_resolved(button.target):
                return StepOutcome.failure("常规签到面板打开失败")
            observation = context.actions.wait_until(
                (panel, claim), lambda current: current if context.actions.resolve_in(panel, current).found else None,
                timeout=8,
            )
        if observation is None:
            return StepOutcome.unconfirmed("未确认常规签到面板，未提交领取")
        button = context.actions.resolve_in(claim, observation)
        if not button.found or button.target is None:
            return StepOutcome.unconfirmed("常规签到面板没有明确领取按钮")
        artifacts = context.diagnostics.capture(
            "douyin-常规签到提交前", observation=observation,
            metadata={**context.diagnostic_metadata("daily", "领取常规签到", "领取按钮已定位", 0),
                      "strategy_id": button.target.strategy_id,
                      "point": {"x": button.target.point.x, "y": button.target.point.y},
                      "evidence": button.target.evidence},
        )
        context.emit("reward.check_in.submitting", "提交常规签到", "常规签到按钮已定位，提交一次后核对回执",
                     workflow_id="daily", step_id="领取常规签到", status="pending_confirmation",
                     data={"action_id": action, "strategy_id": button.target.strategy_id,
                           "point": {"x": button.target.point.x, "y": button.target.point.y},
                           "evidence": button.target.evidence}, artifacts=artifacts)
        context.mark_daily_action(action, DailyActionStatus.PENDING_CONFIRMATION,
                                  workflow_id="daily", step_id="领取常规签到")
        if not context.actions.tap_resolved(button.target):
            context.mark_daily_action(action, DailyActionStatus.UNCERTAIN)
            return StepOutcome.unconfirmed("常规签到领取结果不明")
        return self._confirm(context)

    def _confirm(self, context: AppContext) -> StepOutcome:
        action = "regular_check_in"
        receipt = target(
            "抖音常规签到独立回执",
            regex_locator("常规签到成功文本", r"^(?:今日已签到|签到成功|今日签到成功|已签到|明天再来|明日再来)$"),
            ocr_locator("常规签到成功OCR", r"^(?:今日已签到|签到成功|今日签到成功|已签到|明天再来|明日再来)$",
                        mode="regex", region=Rect(.10, .20, .90, .80), confidence=.65),
        )
        last = resolved_receipt = None
        def confirmed(current):
            nonlocal last, resolved_receipt
            last = current
            if current.activity.package_name != self.spec.identity.package_name:
                return None
            resolved_receipt = context.actions.resolve_in(receipt, current)
            return True if resolved_receipt.found else None
        if not context.actions.wait_until((receipt,), confirmed, timeout=8):
            context.mark_daily_action(action, DailyActionStatus.UNCERTAIN)
            artifacts = () if last is None else context.diagnostics.capture(
                "douyin-常规签到待确认", observation=last,
                metadata=context.diagnostic_metadata("daily", "领取常规签到", "未取得独立回执", 0),
            )
            return StepOutcome(WorkflowStatus.NO_PROGRESS, "常规签到已提交，尚未取得独立回执", artifacts=artifacts)
        evidence = {"action_id": action, "evidence_target_id": receipt.target_id,
                    "evidence_kind": "explicit_success",
                    "evidence": resolved_receipt.target.evidence if resolved_receipt.target else None}
        context.mark_daily_action(action, DailyActionStatus.CONFIRMED, **{k: v for k, v in evidence.items() if k != "action_id"})
        context.emit("reward.check_in.recorded", "常规签到结果记录", "常规签到已取得独立回执",
                     workflow_id="daily", step_id="领取常规签到", status="success", data=evidence)
        context.actions.press(SystemKey.BACK)
        return StepOutcome.success("常规签到完成，钱包天天金币记录独立保留")


@dataclass(frozen=True, slots=True)
class DouyinWorkflowBuilder:
    base: DailyWorkflowBuilder

    @property
    def tasks(self):
        return self.base.tasks

    def build(self, context):
        definition = self.base.build(context)
        steps = list(definition.steps)
        regular = next(step for step in steps if step.step_id == "领取常规签到")
        steps.remove(regular)
        steps.insert(next(i for i, step in enumerate(steps) if step.step_id == "每日签到"), regular)
        return replace(definition, steps=tuple(steps))


@dataclass(frozen=True, slots=True)
class DouyinCheckInTask(CheckInTask):
    """使用公共状态等待，不为同一次签到额外睡眠、导航和重放状态流。"""

    def _match_state(self, context, spec, stages, observation, *, committed):
        state = CheckInTask._match_state(self, context, spec, stages, observation, committed=committed)
        if (state is not None or not committed or observation is None
                or observation.activity.package_name != self.app_spec.identity.package_name
                or not _confirmation_grace_elapsed(context)):
            return state
        if any(p.marker is not None and context.actions.resolve_in(p.marker, observation).found
               for p in self.app_spec.navigation.task_intercepts):
            return None
        # 钱包“天天金币”与新人签到有独立界面。只有标题、收益卡、今日可领、
        # 正数金额和领取按钮在同一帧成立时，才允许公共账本的唯一补交。
        # 不把累计收益、泛化“领取”或残留的单行文案当作未到账反证。
        def exact(name, text, region, *, crops=()):
            return target(name, text_locator(name + "文本", text, region=region),
                          *(ocr_locator(name + f"局部OCR{index}", text, mode="exact", region=crop,
                                        confidence=.65, priority=79)
                            for index, crop in enumerate(crops)),
                          ocr_locator(name + "OCR", text, mode="exact", region=region, confidence=.65))
        pending = exact("抖音钱包今日仍可领", "今日可领", Rect(.05, .20, .46, .43))
        amount = target("抖音钱包今日正数金币",
                        regex_locator("今日正数金币文本", r"^[1-9]\d*$", region=Rect(.28, .20, .46, .43)),
                        ocr_locator("今日正数金币OCR", r"^[1-9]\d*$", mode="regex",
                                    region=Rect(.28, .20, .46, .43), confidence=.65))
        # 原图宽裁剪会把相邻“去实名”和收益箭头合并进标题；局部仍要求完整文字。
        markers = (exact("抖音钱包标题", "我的钱包", Rect(.05, .03, .55, .12),
                         crops=(Rect(.10, .045, .32, .085),)),
                   exact("抖音钱包累计收益", "累计金币收益", Rect(.05, .15, .50, .32),
                         # 紧凑钱包卡片标题在 .18 附近，旧裁剪只读到下方累计数字。
                         crops=(Rect(.08, .21, .37, .29), Rect(.08, .175, .37, .215))),
                   pending, amount, exact("抖音钱包仍可领取按钮", "领取", Rect(.65, .20, .95, .43),
                                          crops=(Rect(.68, .29, .91, .35),)))
        if not all(context.actions.resolve_in(marker, observation).found for marker in markers):
            return None
        retry_spec = replace(spec, not_done_targets=(pending,), retry_pending_once_if_not_done=True)
        return CheckInTask._match_state(self, context, retry_spec, (), observation, committed=True)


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


@dataclass(frozen=True, slots=True)
class DouyinPendingWatchRewardTask:
    """领取新人看视频任务中已经达标的档位，不主动补未达标时长。"""

    go_task_page: DouyinTaskPageNavigator

    def run(self, context: AppContext) -> StepOutcome:
        if not self.go_task_page(context):
            return StepOutcome.failure("领取看视频奖励时无法进入任务页")
        _restore_task_list_top(context, getattr(self.go_task_page, "spec", None))
        claim = target(
            "抖音新人看视频待领奖励",
            text_locator(
                "新人看视频立即领取文本",
                "立即领取",
                region=Rect(0.65, 0.23, 0.98, 0.38),
            ),
            ocr_locator(
                "新人看视频立即领取OCR",
                "立即领取",
                mode="exact",
                region=Rect(0.65, 0.23, 0.98, 0.38),
                confidence=0.45,
            ),
        )
        if not context.actions.tap_target(claim, timeout=2.0):
            return StepOutcome.skipped("当前没有已达标的新人看视频奖励")
        received = target(
            "抖音新人看视频奖励到账",
            text_locator("看视频奖励弹窗标题", "恭喜获得看视频奖励", contains=True),
            ocr_locator(
                "看视频奖励弹窗标题局部OCR",
                "恭喜获得看视频奖励",
                mode="exact",
                # 大区域混入金币图案与宣传文案时，Vision 会把标题误认成下方文字。
                region=Rect(0.18, 0.32, 0.82, 0.39),
                confidence=0.45,
                priority=79,
            ),
            ocr_locator(
                "看视频奖励弹窗标题OCR",
                "恭喜获得看视频奖励",
                mode="contains",
                region=Rect(0.15, 0.28, 0.85, 0.58),
                confidence=0.40,
            ),
        )
        if context.actions.wait_for_any(
            (received,), timeout=float(context.option("reward_confirmation_timeout_seconds", 8.0)),
        ) is None:
            return StepOutcome.failure("点击立即领取后没有确认奖励到账")
        collect = target(
            "抖音收下看视频奖励",
            text_locator("开心收下文本", "开心收下"),
            ocr_locator(
                "开心收下OCR",
                "开心收下",
                mode="exact",
                region=Rect(0.18, 0.55, 0.82, 0.72),
                confidence=0.45,
            ),
        )
        if not context.actions.tap_target(collect, timeout=3.0):
            return StepOutcome.failure("已看到看视频奖励到账提示，但未收下奖励面板")
        context.record_reward(
            "watch_reward", "已达标看视频奖励已确认",
            workflow_id="daily", step_id="领取看视频奖励",
            evidence_target_id=received.target_id,
        )
        return StepOutcome.success("已达标新人看视频奖励领取完成")


def create_plugin() -> ComposedAppPlugin:
    """抖音插件入口；组合标准奖励、视频内容和已达标看视频奖励。"""

    spec = douyin_spec()
    navigation = NavigationController(spec)
    task_page = DouyinTaskPageNavigator(spec, navigation)
    pending_watch_reward = DouyinPendingWatchRewardTask(task_page)
    tasks = create_daily_task_set(
        spec,
        navigation=navigation,
        task_page_navigator=task_page,
    )
    tasks = replace(tasks, check_in=DouyinCheckInTask(spec, task_page).run,
                    balance=BalanceTask(spec, DouyinBalancePageNavigator(task_page)).run)
    regular = DouyinRegularCheckInTask(spec, task_page)
    plugin = create_daily_plugin(
        spec,
        navigation=navigation,
        tasks=tasks,
        ready_steps=lambda _: (StepDefinition(
            "领取常规签到", "领取常规签到", regular.run, task_scope=TaskScope.CHECK_IN,
        ), StepDefinition(
            "领取已有看视频奖励", "领取已有达标看视频奖励", pending_watch_reward.run,
            recovery=navigation.recover_home, task_scope=TaskScope.FULL_ONLY,
        ),),
        extra_steps=lambda _: (
            StepDefinition(
                "领取看视频奖励",
                "领取已达标新人看视频奖励",
                pending_watch_reward.run,
                recovery=navigation.recover_home,
                task_scope=TaskScope.FULL_ONLY,
            ),
        ),
    )
    return ComposedAppPlugin(spec, DouyinWorkflowBuilder(plugin.workflow))
