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
- 命中“已签到N天”或“打开签到提醒按钮”才确认完成。提交后状态不明时当天不重复领取。
- 余额从任务页顶部识别金币和现金；两个字段都命中后每天记录一次，失败时不写完成状态。
- 时段奖励匹配“开宝箱得金币”或右下角“领N”，兼容到账提示和“获得开宝箱奖励”弹窗，可继续看奖励广告。
- 刷视频时先分类广告、长视频和普通视频；明确广告只短暂停留且禁止互动。
- 当前普通视频标记覆盖不足，未分类内容按普通观看节奏浏览且不互动，不直接当成疑似广告。
- 普通视频约 8% 快速划过、25% 尝试完整观看，其余按常规时长观看；所有比例和时长可独立配置。
- 普通/长视频可按配置概率关注、点赞、查看评论、进入作者主页并浏览随机作品。
- 明确广告仍快速划走；后续只有找到可靠的新广告信号，才补进广告标记组。

页面与状态标记：
- 首页：底部“首页” + 视频流标记（user_avatar/viewpager/顶部“推荐”任选），且不能出现任务页标记。
- 已确认处于视频流时不重复点击“首页”，避免在单视频和视频列表之间切换。
- 任务入口：描述“福袋”，兼容图片、底栏结构和底部“赚钱”OCR；任务页：“每天都能领金币”/
  “已签到N天”/标题“赚钱任务”/新版签到或看视频任务描述。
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
from hym.core.models import AppIdentity, Point, Rect, UiTreeSource, WorkflowStatus
from hym.core.pages import ObservationProfile, PageSpec
from hym.runtime.context import AppContext
from hym.runtime.navigation import NavigationController
from hym.runtime.rewards import CheckInTask
from hym.runtime.workflow import StepDefinition, StepOutcome


def douyin_spec() -> AppSpec:
    package_name = "com.ss.android.ugc.aweme.lite"
    prefix = "com.ss.android.ugc.aweme.lite:id/"
    observation_profile = ObservationProfile(UiTreeSource.APPLICATION)

    # 首页、任务页和视频流标记；同一 target 内可继续追加新版 ID 或文案作为备选
    home_marker = target(
        "抖音首页标记",
        id_locator("首页视频容器ID", prefix + "viewpager", priority=11),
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
        coordinate_locator("赚钱底栏坐标", Point(0.50, 0.94), priority=19),
        ocr_locator(
            "赚钱入口OCR",
            "赚钱",
            mode="exact",
            region=Rect(0.38, 0.90, 0.62, 1.0),
            confidence=0.45,
            priority=20,
        ),
        image_locator("任务标签图片", "douyin/main_task_tab.png"),
        required=True,
    )
    task_marker = target(
        "抖音任务页标记",
        ocr_locator(
            "赚钱任务标题OCR",
            "赚钱任务",
            mode="contains",
            region=Rect(0.0, 0.03, 0.55, 0.14),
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
        activity_locator(
            "视频流Activity",
            r"SplashActivity$",
            package_name=package_name,
        ),
        id_locator("用户头像ID", prefix + "user_avatar"),
        id_locator("视频容器ID", prefix + "viewpager", priority=11),
        text_locator(
            "推荐顶部文本",
            "推荐",
            region=Rect(0.55, 0.04, 0.85, 0.16),
            priority=20,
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

    return AppSpec(
        identity=AppIdentity("douyin", package_name, "抖音极速版", "1.0.0"),
        display_name="抖音极速版",
        navigation=NavigationSpec(
            home_marker,
            home_tab,
            task_entry,
            task_marker,
            reselect_home_tab=False,
            home_page=PageSpec(
                "douyin.home",
                package_name,
                (home_marker,),
                forbidden_markers=(task_marker,),
                activity_patterns=(r"SplashActivity$",),
                # 视频流节点在播放时会频繁重建，底栏选中态才是稳定的首页信号。
                minimum_markers=1,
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
                    "领取预约礼包",
                    (
                        target(
                            "抖音立即预约领金币",
                            ocr_locator(
                                "立即预约领金币OCR",
                                "立即预约领金币",
                                mode="exact",
                                region=Rect(0.10, 0.65, 0.90, 0.82),
                                confidence=0.40,
                            ),
                        ),
                    ),
                    state_markers=(
                        target(
                            "抖音预约礼包弹窗",
                            ocr_locator(
                                "预约礼包标题OCR",
                                "今日预约 明日领奖",
                                mode="contains",
                                region=Rect(0.05, 0.20, 0.95, 0.45),
                                confidence=0.25,
                            ),
                        ),
                    ),
                    commit_action=False,
                    wait_seconds=3.0,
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
                    # 到账提示停留很短，先在 2 秒时观察；页面导航仍使用设备级等待。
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
                            text_locator(
                                "天天金币去领取文本",
                                "去领取",
                                region=Rect(0.70, 0.52, 0.98, 0.72),
                                priority=23,
                            ),
                            ocr_locator(
                                "天天金币去领取OCR",
                                "去领取",
                                mode="exact",
                                region=Rect(0.70, 0.52, 0.98, 0.72),
                                confidence=0.35,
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
                            ocr_locator(
                                "天天领金币OCR",
                                "天天领金币",
                                region=Rect(0.05, 0.48, 0.65, 0.72),
                                confidence=0.4,
                            ),
                        ),
                    ),
                    commit_action=False,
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
            max_transitions=4,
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
                            r"\d[\d,]*",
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
                            r"^\d+(?:\.\d+)?$",
                            region=Rect(0.42, 0.14, 0.72, 0.21),
                            priority=30,
                        ),
                        ocr_locator(
                            "顶部现金数字OCR",
                            r"\d+(?:\.\d+)?",
                            mode="regex",
                            region=Rect(0.42, 0.14, 0.72, 0.21),
                            confidence=0.45,
                        ),
                    ),
                    scale=2,
                    unit="元",
                ),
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
    """视频流状态异常时重启并直接使用底栏入口恢复任务页。"""

    spec: AppSpec
    navigation: NavigationController

    def __call__(self, context: AppContext) -> bool:
        if self.navigation.go_task_page(context):
            return True
        self.navigation.hard_restart_app(context)
        task_page = self.spec.navigation.task_page
        if task_page is not None and context.actions.match_page(task_page).matched:
            return True
        entry = self.spec.navigation.task_entry
        if entry is None or not context.actions.tap_target(entry, timeout=2.0):
            return False
        context.wait_for_page(self.spec.navigation.page_wait_seconds)
        return bool(task_page is not None and context.actions.match_page(task_page).matched)


@dataclass(frozen=True, slots=True)
class DouyinCheckInTask(CheckInTask):
    """任务页首屏延迟或活动弹层遮挡时，稳定后重新核对签到。"""

    def run(self, context: AppContext) -> StepOutcome:
        outcome = CheckInTask.run(self, context)
        if outcome.status is not WorkflowStatus.SKIPPED:
            return outcome
        spec = self.app_spec.check_in
        if spec is None:
            return outcome

        context.timing.wait(3.0)
        if not self.go_task_page(context):
            return outcome
        context.timing.wait(2.0)
        return self._run_states(
            context,
            spec,
            context.daily_action_status("check_in"),
        )


@dataclass(frozen=True, slots=True)
class DouyinPendingWatchRewardTask:
    """领取新人看视频任务中已经达标的档位，不主动补未达标时长。"""

    go_task_page: DouyinTaskPageNavigator

    def run(self, context: AppContext) -> StepOutcome:
        if not self.go_task_page(context):
            return StepOutcome.skipped("领取看视频奖励时无法进入任务页")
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
        context.timing.operation_delay()
        received = target(
            "抖音新人看视频奖励到账",
            text_locator("看视频奖励弹窗标题", "恭喜获得看视频奖励", contains=True),
            ocr_locator(
                "看视频奖励弹窗标题OCR",
                "恭喜获得看视频奖励",
                mode="contains",
                region=Rect(0.15, 0.28, 0.85, 0.58),
                confidence=0.40,
            ),
        )
        if context.actions.resolve_many((received,), include_screenshot=True) is None:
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
        context.actions.tap_target(collect, timeout=1.5)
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
    tasks = replace(tasks, check_in=DouyinCheckInTask(spec, task_page).run)
    return create_daily_plugin(
        spec,
        navigation=navigation,
        tasks=tasks,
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
