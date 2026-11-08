"""
快手极速版业务核对说明

维护约定：
- 同一个 target(...) 内的 ID、文字、描述、OCR、图片和结构定位是“任选一个命中”。
- 同一业务状态出现新 ID/文案时，在原 target 内追加 locator；出现新的页面状态或流程分支时，
  才新增 target 或 CheckInStageSpec。保留旧标记，target_id 和策略名称不要随意改名，便于查日志。

阅读与调参：
- 本文件从上到下依次声明页面导航、激励广告、签到、余额、提现信息、时段奖励、视频分类与互动；
  target 和 locator 的中文名称会原样进入日志，可直接对应真机命中过程。
- 次数、概率和等待时长不写死在流程里，在 config/automation.json 的 kuaishou.options 调整：
  content_count_* 控制刷视频数量，*_duration_* 控制各类视频时长，*_probability 控制随机行为，
  ad_task_count_* 和 ad_* 控制广告轮数及等待，skip_content 可临时跳过内容任务。

每日流程：启动并处理弹窗 -> 签到/刷视频随机先后 -> 领取时段奖励 -> 按概率执行广告任务；
余额在这些步骤中随机插入，首次没记录成功时会在收尾补一次；最后只读更新提现门槛。

任务与限制：
- 签到区分可恢复的视频前置观看与“立即签到”的实际提交。视频观看按真实倒计时/浮标已完成推进。
- 成功只认“今日已签到/签到成功/明日签到可领”等明确文案；未签到入口或零天反证优先，
  日历、累计天数、其他看视频活动和返回首页均不构成签到成功。实际提交后状态不明不重复领取。
- “连续打卡白拿手机/去领取”属于另一种 365 天活动，当前不能当成每日签到入口。
- 签到完成后如果出现“去看视频”，可继续处理奖励广告，然后关闭任务弹窗。
- 余额从任务页顶部识别金币和现金；两个字段都命中后每天记录一次，失败时不写完成状态。
- 时段奖励匹配“金币立即领取”、“点击领N金币”或任务页右下角“点可领N金币”，到账后可继续看奖励广告。
- 刷视频时先分类广告、长视频和普通视频；明确广告只短暂停留且禁止互动。
- 视频流结构存在但关键分类标记均未命中时，按可配置的疑似广告快速划走并记录原因。
- 普通视频约 8% 快速划过、25% 尝试完整观看，其余按常规时长观看；分类结束后仍保留最低停留时间。
- 当前进度条节点不暴露进度和总时长，“完整观看尝试”使用较长等待兜底，日志不会误记成确认看完。
- 普通/长视频可按配置概率关注、点赞、查看评论、进入作者主页并浏览随机作品。
- 未开启疑似广告策略的 App 才按未分类视频保守浏览，默认不互动。

页面与状态标记：
- 首页：同时命中 bottom_bar_container 和“首页”；任务入口：“去赚钱”，树为空时用底部 OCR 兜底；任务页：“任务中心”。
- 启动关闭：close_btn；定位服务弹窗：“开启定位服务”后选“以后再说”；邀请弹窗：“邀请2个新用户必得”；
  新版“限时邀1位好友立得现金”只关闭右上角叉号，不进入邀请；返回拦截：“离开”。
- 视频流：follow_avatar_view，兼容直播预览 layout_root_hot_live_play。
- 广告视频：ad_download_progress / slide_play_right_link_icon / ad_card_container_root /
  slide_play_ad_info_layout / 直播卖货文案 / 推广关键词。
- 普通视频：“全屏观看”/演绎声明/作品文案等；长视频：“继续观看完整版”/“完整版”/“合集”。
- 激励广告：AwardVideoPlayActivity、video_countdown 或直播底部遮罩。完整播放后按返回触发奖励弹窗；弹窗明确支持
  “领取奖励”时按配置随机追加 0~2 轮，达到上限后点右上角关闭，最终回到任务页或首页。

待持续校准：广告标记按真实页面持续追加，不能用单一 ID 判断所有广告；当前代码没有执行
“广告视频低概率进入广告主页”，因为点击目标和安全退出路径还没有稳定标记，需实测后再补。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta
import re

from hym.apps.app_specs.common import IMAGE, text_target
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
from hym.core.models import AppIdentity, Point, Rect, SwipeGesture, SystemKey, UiTreeSource, WorkflowStatus
from hym.core.pages import ObservationProfile, PageSpec
from hym.core.targets import LocatorKind, LocatorSpec
from hym.runtime.ads import AdStateMachine
from hym.runtime.context import AppContext, DailyActionStatus
from hym.runtime.navigation import NavigationController
from hym.runtime.navigation_budget import navigation_operation
from hym.runtime.rewards import CheckInTask
from hym.runtime.workflow import StepDefinition, StepOutcome


def _chest_choice_marker():
    return target(
        "快手宝箱奖励选择面板",
        text_locator("宝箱选择标题文本", "请选择宝箱奖励"),
        ocr_locator("宝箱选择标题OCR", "请选择宝箱奖励", mode="exact",
                    region=Rect(.12, .25, .88, .42), confidence=.4),
    )


def _chest_receipt_popup():
    return PopupDismissSpec(
        marker=target(
            "快手宝箱已到账结果弹窗",
            text_locator("开宝箱奖励已到账文本", "开宝箱奖励已到账"),
            ocr_locator("开宝箱到账标题局部OCR", "开宝箱奖励已到账", mode="exact",
                        region=Rect(.20, .27, .80, .32), confidence=.4, priority=79),
            ocr_locator("开宝箱奖励已到账OCR", "开宝箱奖励已到账", mode="exact",
                        region=Rect(.15, .22, .90, .35), confidence=.4),
        ),
        close_target=target(
            "快手关闭宝箱已到账结果",
            layout_locator("宝箱结果关闭结构", IMAGE, position=(.917, .195),
                           size=(.071, .031), position_tolerance=.025, size_tolerance=.6),
            ocr_locator("宝箱结果关闭OCR", r"[×Xx✕✖]", mode="regex",
                        region=Rect(.85, .15, .97, .25), confidence=.3),
            # 两台画布关闭圆钮的共同可点击区域；仅在到账标题已确认后使用。
            coordinate_locator("宝箱结果关闭坐标", Point(.917, .195)),
        ),
    )


def _video_signin_entry(*, task_row=True):
    return target(
        "快手看视频前置签到",
        regex_locator("看视频签到文字描述", r"^看视频\s*[12]\s*分钟签到$"),
        ocr_locator(
            "看视频签到OCR", r"^看视频\s*[12]\s*分钟签到$", mode="regex",
            region=Rect(0.12, 0.60, 0.88, 0.82), confidence=0.5,
        ),
        # 新版任务行用明确的今日领取前置说明；仅从该说明定位同行右侧按钮，
        # 不将其他活动或签到后的通用“去看视频”当作前置签到。
        *(LocatorSpec(
            f"签到任务行观看入口{kind.value}", LocatorKind.ANCHOR_OFFSET,
            r"^看视频\s*[12]\s*分钟领取今天奖励$",
            region=Rect(.30, .20, .78, .90), min_confidence=.65,
            options={"anchor_kind": kind.value, "anchor_options": {"mode": "regex"},
                     "offset_x": .32, "offset_y": -.014},
        ) for kind in (LocatorKind.UI_REGEX, LocatorKind.OCR_TEXT) if task_row),
        metadata={"ui_tree_source": UiTreeSource.APPLICATION},
    )


def _video_signin_countdown():
    region = Rect(0.76, 0.35, 1.0, 0.70)
    return target(
        "快手签到观看倒计时",
        regex_locator("签到观看倒计时文字", r"\b[0-2]?\d:[0-5]\d\b", region=region),
        ocr_locator("签到观看倒计时OCR", r"\b[0-2]?\d[:：][0-5]\d\b", mode="regex",
                    region=region, confidence=0.5),
    )


def _video_signin_finished():
    region = Rect(0.76, 0.35, 1.0, 0.70)
    return target(
        "快手签到观看已完成",
        text_locator("签到浮标已完成", "已完成", region=region),
        ocr_locator("签到浮标已完成OCR", "已完成", mode="exact", region=region, confidence=0.5),
    )


def _signin_success():
    return target(
        "快手签到成功",
        regex_locator("今日签到完成文本", r"^(?:今日已签到|今天已签到|签到成功|今日签到成功)(?:$|[，,！!])"),
        text_locator("旧版签到状态", "明日签到可领", priority=23),
        ocr_locator(
            "今日签到完成OCR", r"^(?:今日已签到|今天已签到|签到成功|今日签到成功|明日签到可领)(?:$|[，,！!])",
            mode="regex", region=Rect(0.0, 0.15, 1.0, 0.85), confidence=0.4,
        ),
        required=True, metadata={"ui_tree_source": UiTreeSource.APPLICATION},
    )


def _signin_receipt_popup():
    """签到凭据交给签到任务；领取其他奖励前才清理这个结果层。"""
    return PopupDismissSpec(
        marker=target(
            "快手签到结果弹层",
            text_locator("签到结果明日文案", "明日签到可领", region=Rect(.20, .28, .80, .44)),
            ocr_locator("签到结果明日文案OCR", "明日签到可领", mode="exact",
                        region=Rect(.20, .28, .80, .44), confidence=.65),
        ),
        close_target=target(
            "快手关闭签到结果",
            layout_locator("签到结果关闭结构", IMAGE, position=(.92, .195),
                           size=(.071, .031), position_tolerance=.025, size_tolerance=.6),
            ocr_locator("签到结果关闭局部OCR", r"^[×Xx✕✖]$", mode="regex",
                        region=Rect(.90, .185, .95, .205), confidence=.3),
            # 只在明日领取文案确认结果弹层存在时使用。
            coordinate_locator("签到结果右上关闭", Point(.929, .195)),
        ),
    )


def _scrolled_task_header():
    return target(
        "快手任务列表悬浮收益栏",
        regex_locator("任务列表悬浮金币栏文本", r"^金币\s*[:：]\s*\d[\d,]*$",
                      region=Rect(0, .06, .28, .10)),
        ocr_locator("任务列表悬浮金币栏OCR", r"^金币\s*[:：]\s*\d[\d,]*$", mode="regex",
                    region=Rect(0, .06, .28, .10), confidence=.45),
    )


def kuaishou_spec() -> AppSpec:
    package_name = "com.kuaishou.nebula"
    prefix = "com.kuaishou.nebula:id/"
    ad_prefix = "com.kuaishou.nebula.commercial_neo:id/"
    # 当前版本只能从应用界面树稳定读取首页和任务页。
    tree_source = UiTreeSource.APPLICATION
    observation_profile = ObservationProfile(UiTreeSource.APPLICATION)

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
    task_close = target(
        "快手任务弹窗关闭",
        image_locator("任务页关闭图片", "kuaishou/task_tab_page_close_icon.png"),
        layout_locator("任务页关闭结构", IMAGE, position=(0.92, 0.1921), size=(0.0708, 0.0314)),
        ocr_locator("签到结果关闭局部OCR", r"^[×Xx✕✖]$", mode="regex",
                    region=Rect(.90, .185, .95, .205), confidence=.3),
        metadata={"ui_tree_source": tree_source},
    )
    # 每轮奖励到账后按返回；只在奖励挽留弹窗内随机续看，达到上限后点右上角关闭
    ad_exit_targets = (task_marker, home_marker)
    ad_exit_prompt = target(
        "快手广告退出弹窗",
        text_locator("继续观看按钮文本", "继续观看"),
        text_locator("换广告按钮文本", "换一个广告", priority=21),
        regex_locator("追加奖励标题", r"再看\s*1\s*个", priority=22),
        regex_locator("下载加码奖励标题", r"本次有额外\s*\d+\s*金币", priority=23),
        ocr_locator("下载加码奖励标题OCR", r"本次有额外\s*\d+\s*金币", mode="regex",
                    region=Rect(.12, .42, .88, .54), confidence=.4),
    )
    ad_exit_prompt_close = target(
        "快手广告退出弹窗关闭",
        desc_locator("退出弹窗关闭描述", "close_view"),
        ocr_locator("退出弹窗右上关闭OCR", r"^[×Xx✕✖]$", mode="regex",
                    region=Rect(.74, .32, .87, .42), confidence=.3),
        layout_locator(
            "退出弹窗关闭结构",
            IMAGE,
            position=(0.805, 0.38),
            size=(0.05, 0.022),
            position_tolerance=0.08,
            size_tolerance=0.6,
            priority=65,
        ),
    )
    ad_completion = target(
        "快手广告奖励完成",
        id_locator("倒计时结束ID", ad_prefix + "video_countdown_end_icon"),
        regex_locator("广告奖励到账文本", r"已成功领取\s*\d+\s*金币", priority=20),
        ocr_locator("广告奖励到账OCR", r"已成功领取\s*\d+\s*金币", mode="regex",
                    region=Rect(.01, .04, .60, .15), confidence=.4),
    )
    ad = AdSpec(
        start_markers=(
            target(
                "快手激励广告页面",
                activity_locator(
                    "激励广告Activity",
                    r"AwardVideoPlayActivity$",
                    package_name=package_name,
                ),
            ),
            target("快手广告倒计时", id_locator("广告倒计时ID", ad_prefix + "video_countdown")),
            target(
                "快手直播广告",
                id_locator(
                    "直播广告ID",
                    "com.kuaishou.nebula.live_audience_plugin:id/live_audience_bottom_mask_view",
                ),
            ),
        ),
        completion_markers=(ad_completion,),
        continue_targets=(),
        next_sequences=(),
        close_targets=(ad_exit_prompt_close,),
        final_close_targets=(
            target(
                "快手直播关闭",
                id_locator(
                    "直播关闭ID",
                    "com.kuaishou.nebula.live_audience_plugin:id/live_close_place_holder",
                ),
            ),
            target("快手最终关闭", desc_locator("最终描述关闭", "close_view")),
        ),
        exit_targets=ad_exit_targets,
        exit_after_wait_with_back=True,
        exit_prompt_markers=(ad_exit_prompt,),
        exit_prompt_continue_targets=(text_target("快手追加广告奖励", "领取奖励"),),
        exit_prompt_close_targets=(ad_exit_prompt_close,),
        extra_rounds_min=0,
        extra_rounds_max=2,
    )

    invite_popup = PopupDismissSpec(
        marker=text_target(
            "快手邀请活动弹窗",
            "邀请2个新用户必得",
            ui_tree_source=tree_source,
        ),
        close_target=target(
            "快手邀请活动关闭",
            layout_locator(
                "邀请活动右上角关闭结构",
                IMAGE,
                position=(0.902, 0.214),
                size=(0.075, 0.034),
            ),
            layout_locator(
                "旧版邀请活动底部关闭结构",
                IMAGE,
                position=(0.5, 0.7003),
                size=(0.0758, 0.0340),
                priority=61,
            ),
            coordinate_locator(
                "邀请活动右上角关闭坐标",
                Point(0.902, 0.214),
                priority=90,
            ),
            metadata={"ui_tree_source": tree_source},
        ),
    )

    cash_invite_marker = target(
        "快手限时邀请现金弹窗",
        regex_locator("限时邀请现金标题", r"限时邀\s*1\s*位好友立得现金"),
        ocr_locator(
            "限时邀请现金标题OCR",
            r"限时邀\s*1\s*位好[友互]立得现[金全]",
            mode="regex",
            region=Rect(0.12, 0.36, 0.90, 0.46),
            confidence=0.4,
        ),
        metadata={"ui_tree_source": tree_source},
    )
    cash_invite_popup = PopupDismissSpec(
        marker=cash_invite_marker,
        close_target=target(
            "快手限时邀请现金关闭",
            layout_locator(
                "限时邀请右上角关闭结构",
                IMAGE,
                position=(0.91, 0.268),
                size=(0.07, 0.032),
                position_tolerance=0.025,
                size_tolerance=0.025,
            ),
            coordinate_locator("限时邀请右上角关闭坐标", Point(0.91, 0.268)),
            metadata={"ui_tree_source": tree_source},
        ),
    )

    coin_pool_popup = PopupDismissSpec(
        marker=target(
            "快手投币瓜分推广弹窗",
            text_locator("投币活动标题文本", "瓜分百亿金币", region=Rect(.12, .32, .90, .46)),
            ocr_locator("投币活动标题OCR", "瓜分百亿金币", mode="exact",
                        region=Rect(.12, .32, .90, .46), confidence=.45),
        ),
        close_target=target(
            "快手关闭投币瓜分推广",
            coordinate_locator("投币活动右上角关闭", Point(.904, .205), priority=90),
        ),
    )
    doubled_task_popup = PopupDismissSpec(
        marker=target(
            "快手翻倍任务推广弹窗",
            text_locator("翻倍任务标题文本", "翻倍任务开启", region=Rect(.12, .32, .90, .46)),
            ocr_locator("翻倍任务标题OCR", r"^翻[倍信]任务开启$", mode="regex",
                        region=Rect(.12, .32, .90, .46), confidence=.45),
        ),
        close_target=target(
            "快手关闭翻倍任务推广",
            LocatorSpec(
                "翻倍任务标题上方关闭OCR", LocatorKind.ANCHOR_OFFSET,
                r"^翻[倍信]任务开启$", region=Rect(.12, .32, .90, .46), min_confidence=.45,
                options={"anchor_kind": LocatorKind.OCR_TEXT.value,
                         "anchor_options": {"mode": "regex"},
                         "offset_x": .405, "offset_y": -.187},
            ),
            coordinate_locator("翻倍任务右上角关闭", Point(.904, .181), priority=90),
        ),
    )

    location_service_popup = PopupDismissSpec(
        marker=target(
            "快手定位服务弹窗",
            text_locator("定位服务标题文本", "开启定位服务"),
            ocr_locator(
                "定位服务标题OCR",
                "开启定位服务",
                mode="exact",
                region=Rect(0.15, 0.25, 0.85, 0.55),
                confidence=0.4,
            ),
            metadata={"ui_tree_source": tree_source},
        ),
        close_target=target(
            "快手暂不开启定位服务",
            text_locator("以后再说文本", "以后再说"),
            ocr_locator(
                "以后再说OCR",
                "以后再说",
                mode="exact",
                region=Rect(0.0, 0.55, 0.5, 0.8),
                confidence=0.4,
            ),
            coordinate_locator(
                "以后再说坐标",
                Point(0.28, 0.665),
                priority=90,
            ),
            metadata={"ui_tree_source": tree_source},
        ),
    )

    livestream_coupon_popup = PopupDismissSpec(
        marker=target(
            "快手双十一直播消费券弹窗",
            text_locator("直播消费券标题文本", "双11购物节消费券", region=Rect(.25, .36, .75, .40)),
            ocr_locator("直播消费券标题OCR", "双11购物节消费券", mode="exact",
                        region=Rect(.25, .36, .75, .40), confidence=.65),
        ),
        close_target=target(
            "快手关闭双十一直播消费券",
            regex_locator("直播消费券底部叉号文本", r"^[×Xx✕✖]$", region=Rect(.475, .73, .525, .75)),
            ocr_locator("直播消费券底部叉号OCR", r"^[×Xx✕✖]$", mode="regex",
                        region=Rect(.475, .73, .525, .75), confidence=.3),
        ),
    )

    product_card_popup = PopupDismissSpec(
        marker=target(
            "快手商品详情推广弹窗",
            regex_locator("商品卡片详情文本", r"^查看商品详情[＞>〉]?$",
                          region=Rect(.28, .64, .72, .70)),
            ocr_locator("商品卡片详情局部OCR", r"^查看商品详情[＞>〉]?$", mode="regex",
                        region=Rect(.28, .64, .72, .70), confidence=.45),
        ),
        close_target=target(
            "快手关闭商品详情推广",
            # 两机卡片宽高不同；只识别实际叉号，不能沿用详情按钮的固定偏移。
            image_locator("商品卡片新机叉号", "kuaishou/product_card_close_ana.png",
                          region=Rect(.78, .28, .92, .38), confidence=.90),
            image_locator("商品卡片旧机叉号", "kuaishou/product_card_close_bkl.png",
                          region=Rect(.78, .28, .92, .38), confidence=.90, priority=71),
        ),
    )

    friend_recommendation_popup = PopupDismissSpec(
        marker=target(
            "快手朋友推荐弹窗",
            text_locator("朋友推荐标题文本", "朋友推荐"),
            ocr_locator("朋友推荐标题OCR", "朋友推荐", mode="exact",
                        region=Rect(.25, .15, .75, .30), confidence=.65),
            metadata={"ui_tree_source": tree_source},
        ),
        close_target=target(
            "快手关闭朋友推荐",
            regex_locator("朋友推荐关闭文本", r"^[×Xx✕✖]$", region=Rect(.75, .12, .94, .32)),
            ocr_locator("朋友推荐关闭OCR", r"^[×Xx✕✖]$", mode="regex",
                        region=Rect(.75, .12, .94, .32), confidence=.3),
            coordinate_locator("朋友推荐右上角关闭", Point(.844, .213), priority=90),
            metadata={"ui_tree_source": tree_source},
        ),
    )

    return AppSpec(
        identity=AppIdentity("kuaishou", package_name, "快手极速版", "1.0.0"),
        display_name="快手极速版",
        navigation=NavigationSpec(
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
                                   invite_popup.marker, cash_invite_marker),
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
        ),

        # 每天一次；新入口新增 stage，同一入口换 ID 则在原 target 中追加 locator
        # 365 天打卡活动没有列入这里，避免误当作每日签到
        check_in=CheckInSpec(
            stages=(
                CheckInStageSpec(
                    "领取签到奖励",
                    (
                        target(
                            "快手立即签到",
                            text_locator("签到按钮文本", "立即签到"),
                            ocr_locator(
                                "签到弹窗完整按钮OCR",
                                "立即签到",
                                mode="exact",
                                # 居中按钮跨过屏幕中线，左右半屏会分别截成“立即”和“签到”。
                                region=Rect(0.20, 0.55, 0.80, 0.85),
                                confidence=0.65,
                                priority=79,
                            ),
                            ocr_locator(
                                "签到按钮OCR",
                                "立即签到",
                                mode="exact",
                                region=Rect(0.5, 0.10, 1.0, 0.75),
                                confidence=0.65,
                            ),
                            ocr_locator(
                                "签到弹窗按钮OCR",
                                "立即签到",
                                mode="exact",
                                region=Rect(0.0, 0.55, 0.50, 0.85),
                                confidence=0.65,
                                priority=81,
                            ),
                            image_locator("旧版签到图片", "kuaishou/check_in_icon.png", priority=90),
                            metadata={"ui_tree_source": tree_source},
                        ),
                    ),
                    wait_seconds=5.0,
                ),
                CheckInStageSpec(
                    "打开签到日历核对",
                    (
                        target(
                            "快手签到行查看日历",
                            text_locator("签到行查看日历文本", "查看日历", region=Rect(.75, .15, .99, .92)),
                            ocr_locator(
                                "签到行查看日历OCR", "查看日历", mode="exact",
                                region=Rect(.75, .15, .99, .92), confidence=.65,
                            ),
                        ),
                    ),
                    state_markers=(
                        target(
                            "快手连续签到任务行",
                            regex_locator("连续签到任务标题文本", r"连续签到\d+天.*得"),
                            ocr_locator(
                                "连续签到任务标题OCR", r"连续签到\d+天.*得", mode="regex",
                                region=Rect(.08, .15, .72, .92), confidence=.45,
                            ),
                        ),
                    ),
                    # 日历入口和累计天数本身不构成凭据，只打开面板核对明确完成文案。
                    commit_action=False,
                    reopen_for_confirmation=True,
                    wait_seconds=2.0,
                ),
            ),
            success_targets=(_signin_success(),),
            not_done_targets=(
                _video_signin_entry(),
                target("快手尚未签到", regex_locator("零天签到", r"已(?:连签|签到)0/\d+天")),
                text_target("快手尚可立即签到", "立即签到", ui_tree_source=tree_source),
            ),
            revalidate_cached=True,
            post_ad_target=text_target(
                "快手签到后广告",
                "去看视频",
                ui_tree_source=tree_source,
            ),
            close_target=task_close,
        ),

        # 任务页顶部左右分别是金币和现金，两个字段都命中后才写入当天状态。
        balance=BalanceSpec(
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
        ),
        withdrawal=WithdrawalSpec(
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
        ),
        ad=ad,
        # 任务页右下角宝箱领取后原位变成倒计时，不会稳定出现到账弹窗。
        # 新版浮动宝箱也会移到上半部；只认其明确领取提示及回执，不用坐标兜底。
        duration_reward=DurationRewardSpec(
            reward_target=target(
                "快手任务页右下角宝箱",
                regex_locator(
                    "右下角宝箱可领取描述",
                    r"^(?:点可领|点击领)\s*\d+(?:\s*金币)?$",
                    region=Rect(0.70, 0.70, 1.0, 1.0),
                ),
                LocatorSpec(
                    "宝箱领取提示上方图标OCR", LocatorKind.ANCHOR_OFFSET,
                    r"^点击领\s*\d+(?:\s*金币)?$", priority=19,
                    region=Rect(.70, .70, 1, 1), min_confidence=.65,
                    options={"anchor_kind": LocatorKind.OCR_TEXT.value,
                             "anchor_options": {"mode": "regex"},
                             "offset_x": 0, "offset_y": -.04},
                ),
                ocr_locator(
                    "右下角宝箱可领取OCR",
                    # 新版“点击领”只是一行提示，实际点击其上方宝箱图标。
                    r"^点可领\s*\d+(?:\s*金币)?$",
                    mode="regex",
                    region=Rect(0.70, 0.70, 1.0, 1.0),
                    confidence=0.45,
                    priority=20,
                ),
                regex_locator(
                    "上半部浮动宝箱可领取描述", r"^(?:点可领|点击领)\s*\d+(?:\s*金币)?$",
                    region=Rect(.72, .35, 1, .50),
                ),
                LocatorSpec(
                    "上半部宝箱领取提示上方图标OCR", LocatorKind.ANCHOR_OFFSET,
                    r"^点击领\s*\d+(?:\s*金币)?$", priority=19,
                    region=Rect(.72, .35, 1, .50), min_confidence=.65,
                    options={"anchor_kind": LocatorKind.OCR_TEXT.value,
                             "anchor_options": {"mode": "regex"},
                             "offset_x": 0, "offset_y": -.04},
                ),
                metadata={"ui_tree_source": tree_source},
            ),
            success_target=target(
                "快手宝箱进入冷却",
                regex_locator(
                    "右下角宝箱倒计时结构",
                    r"^\d{1,2}[:：]\d{2}\s*(?:领)?\s*\d+(?:\s*金币)?$",
                    region=Rect(0.70, 0.70, 1.0, 1.0),
                ),
                ocr_locator(
                    "右下角宝箱倒计时OCR",
                    r"^\d{1,2}[:：]\d{2}\s*(?:领)?\s*\d+(?:\s*金币)?$",
                    mode="regex",
                    region=Rect(0.70, 0.70, 1.0, 1.0),
                    confidence=0.45,
                    priority=20,
                ),
                regex_locator(
                    "上半部浮动宝箱倒计时结构",
                    r"^\d{1,2}[:：]\d{2}\s*(?:领)?\s*\d+(?:\s*金币)?$",
                    region=Rect(.72, .35, 1, .50),
                ),
                ocr_locator(
                    "上半部浮动宝箱倒计时OCR",
                    r"^\d{1,2}[:：]\d{2}\s*(?:领)?\s*\d+(?:\s*金币)?$",
                    mode="regex", region=Rect(.72, .35, 1, .50), confidence=.45, priority=20,
                ),
                *_chest_receipt_popup().marker.locators,
                metadata={"ui_tree_source": tree_source},
            ),
            result_wait_seconds=3.0,
        ),

        # 新广告特征追加到 ad_markers，不能混入 normal_markers
        # 广告标记优先于长视频和普通视频；只有非广告分类才允许概率互动
        content=VideoContentSpec(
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
        ),
        ad_entry=target(
            "快手广告任务入口",
            # “看广告得金币”是任务标题，真机上的可点击按钮是“领福利”。
            text_locator("广告福利按钮文本", "领福利", region=Rect(0.65, 0.20, 1.0, 0.95)),
            ocr_locator(
                "广告福利按钮OCR",
                "领福利",
                mode="exact",
                region=Rect(0.65, 0.20, 1.0, 0.95),
                priority=80,
            ),
            metadata={"ui_tree_source": tree_source},
        ),
        observation_profile=observation_profile,
    )


def _private_message_ad_markers():
    return (
        target("快手推广私信咨询按钮",
               text_locator("推广私信咨询文本", "私信咨询", region=Rect(.18, .30, .85, .72)),
               ocr_locator("推广私信咨询OCR", "私信咨询", mode="exact",
                           region=Rect(.18, .30, .85, .72), confidence=.65)),
        target("快手推广结束重播提示",
               text_locator("推广结束重播文本", "点击重播", region=Rect(.25, .58, .75, .80)),
               ocr_locator("推广结束重播OCR", "点击重播", mode="exact",
                           region=Rect(.35, .625, .66, .67), confidence=.65)),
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


@dataclass(frozen=True, slots=True)
class KuaishouCheckInTask(CheckInTask):
    """视频签到需要完成观看并回到任务页核对，进入视频页不算成功。"""

    def _run_states(self, context, spec, checkpoint):
        self._find_check_in_row(context, spec)
        entry = context.actions.wait_for_any((_video_signin_entry(),), timeout=0)
        if entry is not None and entry[1].target is not None:
            # 这个入口只恢复观看；未签到反证存在时允许恢复，不重放金币领取。
            context.mark_daily("check_in_video", {"status": "watching"})
            if not context.actions.tap_resolved(entry[1].target):
                return StepOutcome.failure("签到观看入口点击失败，保留待确认状态")
            assert self.app_spec.ad is not None and self.app_spec.video is not None
            markers = (*self.app_spec.ad.start_markers, self.app_spec.video.feed_marker)
            playback = context.actions.wait_for_any(markers, timeout=30)
            if playback is None:
                return StepOutcome.failure("签到观看尚未进入可确认的视频播放页")
            if playback[0].target_id != self.app_spec.video.feed_marker.target_id:
                AdStateMachine().run(context, self.app_spec.ad)
            else:
                minutes = re.search(r"看视频\s*([12])\s*分钟", entry[1].target.evidence or "")
                required_seconds = int(minutes[1]) * 60 if minutes else 60
                if not self._watch_signin_video(context, spec, required_seconds=required_seconds):
                    return StepOutcome.failure("签到观看未确认完成，保留待确认状态")
                # 观看结束的浮标是返回签到领取的直接入口；先用明确完成态返回，
                # 避免在慢设备上经首页标签重选后丢失这个前置任务的上下文。
                completed = context.actions.wait_for_any((_video_signin_finished(),), timeout=0)
                if completed is not None and completed[1].target is not None:
                    if context.actions.tap_resolved(completed[1].target):
                        context.timing.operation_delay()
            if not self.go_task_page(context):
                return StepOutcome.failure("签到视频结束后未恢复任务页，保留待确认状态")
            # 视频是可恢复的前置导航，真正提交在随后出现的“立即签到”。
            # 迁移旧版把观看入口误标为提交的状态，不将它带入最终领取阶段。
            context.mark_daily("check_in_video", {"status": "watched"})
            context.mark_daily_action(
                "check_in", DailyActionStatus.NOT_STARTED,
                workflow_id="daily", step_id="每日签到",
                reason="前置观看完成，尚未提交签到领取",
            )
            checkpoint = DailyActionStatus.NOT_STARTED
        return CheckInTask._run_states(self, context, spec, checkpoint)

    def _watch_signin_video(self, context, spec, *, required_seconds=60):
        """低频核对实际倒计时；正常翻页观看，不能把 sleep 时长当完成。"""
        countdown = _video_signin_countdown()
        finished = _video_signin_finished()
        video = self.app_spec.video
        deadline = context.timing.clock.now() + timedelta(
            # 慢设备观察与切换会暂停计时；只按明确前置时长扩大有界等待，
            # 用户指定的上限仍优先，实际完成仍须倒计时或完成态佐证。
            seconds=max(0.0, float(context.option(
                "check_in_video_timeout_seconds", max(180, required_seconds * 2 + 60),
            )))
        )
        targets = (*spec.not_done_targets, *spec.success_targets, countdown, finished, video.feed_marker,
                   *self.app_spec.ad.start_markers)
        read_retries_remaining = 1
        while context.timing.clock.now() < deadline:
            context.enforce_runtime_limit()
            context.reach_safe_point("check_in_video")
            observation = context.actions.observe_for(targets, include_screenshot=False)
            if observation is None:
                # 无线/慢设备的一次只读超时不能证明观看中断。只补读一次，
                # 仍用原截止时间；未取得新页面前不点击、不滑动，也不认定完成。
                if not read_retries_remaining or context.timing.clock.now() >= deadline:
                    return False
                read_retries_remaining -= 1
                context.emit(
                    "reward.check_in.video.read_retry", "签到观看补读页面",
                    "签到观看页面读取失败，在原时限内补读一次",
                    workflow_id="daily", step_id="每日签到", status="recovering",
                )
                context.timing.clock.sleep(min(1.0, (deadline - context.timing.clock.now()).total_seconds()))
                continue
            state = self._match_state(context, spec, (), observation, committed=True)
            if state is not None:
                return True
            if context.actions.resolve_in(finished, observation).found:
                return True
            if any(context.actions.resolve_in(t, observation).found for t in self.app_spec.ad.start_markers):
                return AdStateMachine().run(context, self.app_spec.ad).status is WorkflowStatus.SUCCESS
            timer = context.actions.resolve_in(countdown, observation)
            if not timer.found:
                observation = context.actions.with_screenshot(observation)
                if observation is not None:
                    timer = context.actions.resolve_in(countdown, observation)
                    if self._match_state(context, spec, (), observation, committed=True) is not None:
                        return True
                    if context.actions.resolve_in(finished, observation).found:
                        return True
            if timer.found and timer.target is not None:
                evidence = timer.target.evidence or ""
                match = re.search(r"([0-2]?\d)[:：]([0-5]\d)", evidence)
                if match:
                    remaining = int(match[1]) * 60 + int(match[2])
                    context.emit(
                        "reward.check_in.video.progress", "签到观看进度", f"签到视频剩余 {remaining} 秒",
                        workflow_id="daily", step_id="每日签到", status="pending_confirmation",
                        data={"remaining_seconds": remaining, "evidence": evidence},
                    )
                    if remaining == 0:
                        return True
            if observation is None or not context.actions.resolve_in(video.feed_marker, observation).found:
                return False
            context.timing.clock.sleep(min(10.0, max(0.0, (deadline - context.timing.clock.now()).total_seconds())))
            if not context.actions.swipe_up():
                return False
        return False


@dataclass(frozen=True, slots=True)
class KuaishouPendingWatchRewardTask:
    """部分进度也可领；只有待领取文案与按钮同在才提交一次。"""

    navigation: NavigationController

    def run(self, context: AppContext) -> StepOutcome:
        if not self.navigation.go_task_page(context):
            return StepOutcome.failure("领取快手已获得金币时无法进入任务页")
        pending = target(
            "快手看视频待领取金币",
            regex_locator("待领取金币文本", r"\d+金币待领取", region=Rect(.04, .38, .74, .49)),
            ocr_locator("待领取金币OCR", r"\d+金币待领取", mode="regex",
                        region=Rect(.04, .38, .74, .49), confidence=.4),
        )
        if not context.actions.exists(pending, timeout=0):
            return StepOutcome.skipped("当前没有可领取的快手看视频金币")
        progress = context.step_progress("kuaishou.pending_watch_reward")
        if progress.get("submitted") and not progress.get("confirmed"):
            return StepOutcome.unconfirmed("本轮已提交看视频金币领取，不重复点击")
        claim = target(
            "快手看视频金币领取按钮",
            text_locator("领金币按钮文本", "领金币", region=Rect(.73, .38, .97, .49)),
            ocr_locator("领金币按钮OCR", "领金币", mode="exact",
                        region=Rect(.73, .38, .97, .49), confidence=.4),
        )
        if not context.actions.tap_target(claim, timeout=1):
            return StepOutcome.skipped("待领取金币按钮当前不可用")
        progress["submitted"] = True
        progress["confirmed"] = False
        receipt = target(
            "快手看视频金币领取回执",
            text_locator("任务完成奖励文本", "任务完成奖励", region=Rect(.15, .28, .85, .38)),
            ocr_locator("任务完成奖励OCR", "任务完成奖励", mode="exact",
                        region=Rect(.15, .28, .85, .38), confidence=.4),
        )
        if not context.actions.exists(receipt, timeout=8):
            return StepOutcome.unconfirmed("已提交快手看视频金币领取，未取得完成回执")
        progress["confirmed"] = True
        close = target(
            "快手关闭看视频领取回执",
            text_locator("继续赚钱文本", "继续赚钱", region=Rect(.20, .61, .80, .74)),
            ocr_locator("继续赚钱OCR", "继续赚钱", mode="exact",
                        region=Rect(.20, .61, .80, .74), confidence=.4),
        )
        context.actions.tap_target(close, timeout=1)
        context.record_reward("kuaishou_watch_reward", "快手看视频金币已取得领取回执，到账可能延迟",
                              workflow_id="daily", step_id="领取看视频金币",
                              evidence_target_id=receipt.target_id)
        return StepOutcome.success("快手看视频金币领取完成，应用提示到账可能延迟")


@dataclass(frozen=True, slots=True)
class KuaishouChestRewardTask:
    """旧版宝箱直接冷却；新版先领无广告奖励，再等待真实冷却回执。"""

    spec: AppSpec
    navigation: NavigationController

    def run(self, context: AppContext) -> StepOutcome:
        chest = self.spec.duration_reward
        if chest is None or chest.success_target is None:
            return StepOutcome.skipped("当前版本没有宝箱规格")
        if not self.navigation.go_task_page(context):
            return StepOutcome.failure("领取快手宝箱时无法进入任务页")
        # 前后两个领奖步骤共享本轮状态；未知结果不能被下一步骤当成新请求。
        progress = context.step_progress("kuaishou.chest")
        choice = _chest_choice_marker()
        # 通用任务导航保留签到结果供签到核验；宝箱不能穿透这个保留层。
        popups = (_signin_receipt_popup(), *(
            popup for popup in self.spec.navigation.task_intercepts if popup.marker is not None
        ))
        expected = (choice, chest.success_target)
        last_observation = None
        def wait_state(timeout, *, closing=None):
            def evaluate(observation):
                nonlocal last_observation
                last_observation = observation
                if observation.activity.package_name != self.spec.identity.package_name:
                    return None
                close = self.navigation.find_popup_close_in(context, popups, observation)
                if close is not None:
                    if close.target_id == closing:
                        return None  # 关闭动作已经发出，等待旧遮罩消失，不能再点一次。
                    return "popup", close
                if (observation.screenshot is None and not observation.ocr_texts
                        and context.actions.needs_screenshot(tuple(p.marker for p in popups))):
                    return None
                for goal in expected:
                    resolved = context.actions.resolve_in(goal, observation)
                    if resolved.found:
                        return goal.target_id, resolved.target
                if closing and context.actions.resolve_in(self.spec.navigation.task_marker, observation).found:
                    return "task_ready", None
                return None
            return context.actions.wait_until(
                (*expected, *(p.marker for p in popups), *(p.close_target for p in popups),
                 self.spec.navigation.task_marker),
                evaluate, timeout=timeout,
            )
        def unconfirmed(message):
            artifacts = () if last_observation is None else context.diagnostics.capture(
                "kuaishou-宝箱领取未确认", observation=last_observation,
                metadata=context.diagnostic_metadata("daily", "领取时段奖励", message, 0),
            )
            return StepOutcome(WorkflowStatus.RETRYABLE_FAILURE, message, artifacts=artifacts)
        # 推广可能在导航验收后才出现；只有确认并关闭了干扰才允许补点一次。
        # 每次补点前先重新检查选择面板/冷却，不能重放已经领取的宝箱。
        result = wait_state(0)
        submitted = bool(progress.get("entry_submitted") or progress.get("direct_submitted"))
        retry_after_obstruction = False
        for _ in range(2):
            if result is not None and result[0] == "popup":
                if not context.actions.tap_resolved(result[1]):
                    return StepOutcome.failure("快手宝箱被推广遮挡，关闭失败")
                self.navigation.emit_popup_dismissed(context, result[1].target_id)
                result = wait_state(4, closing=result[1].target_id)
                if result is None:
                    return unconfirmed("关闭宝箱推广后未确认页面恢复，停止重复点击")
                if result[0] == "task_ready":
                    result = None
                    retry_after_obstruction = not progress.get("direct_submitted")
            if result is not None:
                break
            if submitted and not retry_after_obstruction:
                return StepOutcome.unconfirmed("本轮宝箱点击已提交但未确认，不重复点击")
            retry_after_obstruction = False
            if not context.actions.tap_target(chest.reward_target, timeout=2):
                return StepOutcome.skipped("当前没有可领取的快手宝箱")
            submitted = True
            progress["entry_submitted"] = True
            result = wait_state(8)
            if result is None:
                return unconfirmed("点击宝箱后没有识别到选择面板或冷却回执")
            if result[0] != "popup":
                break
        if result is None or result[0] == "popup":
            return unconfirmed("快手宝箱仍被推广遮挡，停止重复点击")
        choose_direct = result[0] == choice.target_id
        if not choose_direct and not submitted:
            return StepOutcome.skipped("快手宝箱仍在冷却，当前没有新领取")
        if choose_direct:
            if progress.get("direct_submitted"):
                return StepOutcome.unconfirmed("本轮宝箱直接领取已提交，等待回执，不重复领取")
            direct = target(
                "快手宝箱直接领取",
                text_locator("宝箱直接领文本", "直接领", region=Rect(.08, .50, .49, .80)),
                ocr_locator("宝箱直接领OCR", "直接领", mode="exact",
                            region=Rect(.08, .50, .49, .80), confidence=.4),
            )
            resolved = context.actions.resolve(direct, timeout=2)
            if not resolved.found:
                return StepOutcome.failure("已识别宝箱选择面板，但没有找到直接领按钮")
            progress["direct_submitted"] = True
            if not context.actions.tap_resolved(resolved.target):
                return StepOutcome.failure("宝箱直接领取点击未确认，不重复提交")
            def cooldown(observation):
                nonlocal last_observation
                last_observation = observation
                return True if context.actions.resolve_in(chest.success_target, observation).found else None
            if not context.actions.wait_until((chest.success_target,), cooldown, timeout=8):
                return unconfirmed("已直接领取宝箱，但冷却回执尚未确认")
        context.clear_step_progress("kuaishou.chest")
        context.record_reward("kuaishou_chest", "快手宝箱直接奖励已确认",
                              workflow_id="daily", step_id="领取时段奖励",
                              evidence_target_id=chest.success_target.target_id)
        popup = _chest_receipt_popup()
        observation = context.actions.wait_until(
            (popup.marker,),
            lambda current: current if context.actions.resolve_in(popup.marker, current).found else None,
            timeout=0,
        )
        if observation is not None:
            closed = self.navigation.dismiss_popup_in(context, (popup,), observation)
            if closed:
                self.navigation.emit_popup_dismissed(context, closed)
        return StepOutcome.success("快手宝箱直接奖励领取完成")


def create_plugin() -> ComposedAppPlugin:
    """快手插件入口；导航恢复与失败退避统一由公共控制器管理。"""

    spec = kuaishou_spec()
    navigation = KuaishouNavigationController(spec)

    tasks = create_daily_task_set(spec, navigation=navigation)
    tasks = replace(tasks, check_in=KuaishouCheckInTask(spec, navigation.go_task_page).run,
                    duration_reward=KuaishouChestRewardTask(spec, navigation).run)
    pending = KuaishouPendingWatchRewardTask(navigation)
    return create_daily_plugin(
        spec,
        navigation=navigation,
        tasks=tasks,
        ready_steps=lambda _: (StepDefinition(
            "领取已有看视频金币", "领取已有看视频金币", pending.run,
            task_scope=TaskScope.FULL_ONLY,
        ),),
        extra_steps=lambda _: (StepDefinition(
            "领取看视频金币", "领取看视频金币", pending.run,
            task_scope=TaskScope.FULL_ONLY,
        ),),
    )
