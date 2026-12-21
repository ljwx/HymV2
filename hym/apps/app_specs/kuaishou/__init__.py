"""
快手极速版业务核对说明

维护约定：
- 同一个 target(...) 内的 ID、文字、描述、OCR、图片和结构定位是“任选一个命中”。
- 同一业务状态出现新 ID/文案时，在原 target 内追加 locator；出现新的页面状态或流程分支时，
  才新增 target 或 CheckInStageSpec。保留旧标记，target_id 和策略名称不要随意改名，便于查日志。

阅读与调参：
- 页面与弹窗在 pages.py、popups.py，签到在 check_in.py，账户在 account.py。
- 直接奖励在 rewards.py，广告在 ads.py，视频分类与互动在 content.py。
- 次数、概率和等待时长不写死在流程里，在 config/automation.json 的 kuaishou.options 调整：
  content_count_* 控制刷视频数量，*_duration_* 控制各类视频时长，*_probability 控制随机行为，
  ad_task_count_* 和 ad_* 控制广告轮数及等待，skip_content 可临时跳过内容任务。

每日流程由 create_plugin 组合，执行顺序和预算以 config/app-flows.json 及设备覆盖为准。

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
- 激励广告由 AwardVideoPlayActivity、video_countdown 或直播底部遮罩识别。倒计时结束图标仅提示可以退出，
  奖励另查金币领取回执。默认效率模式不追加，关闭效率模式后才可在明确的续看弹窗中按配置追加 0~2 轮。

待持续校准：广告标记按真实页面持续追加，不能用单一 ID 判断所有广告；当前代码没有执行
“广告视频低概率进入广告主页”，因为点击目标和安全退出路径还没有稳定标记，需实测后再补。
"""

from __future__ import annotations

from dataclasses import replace

from hym.apps.plugin import ComposedAppPlugin, create_daily_plugin, create_daily_task_set
from hym.apps.specs import AppSpec
from hym.core.control import TaskScope
from hym.core.models import AppIdentity, UiTreeSource
from hym.core.pages import ObservationProfile
from hym.runtime.workflow import StepDefinition

from .account import balance_spec, withdrawal_spec
from .ads import ad_entry, ad_spec
from .check_in import KuaishouCheckInTask, check_in_spec
from .content import content_spec
from .pages import KuaishouNavigationController, navigation_spec
from .rewards import KuaishouChestRewardTask, KuaishouPendingWatchRewardTask, duration_reward_spec

# 旧回放脚本仍从插件入口引用这些定位函数。
from .check_in import _signin_receipt_popup as _signin_receipt_popup
from .check_in import _video_signin_entry as _video_signin_entry
from .rewards import _chest_receipt_popup as _chest_receipt_popup


def kuaishou_spec() -> AppSpec:
    package_name = "com.kuaishou.nebula"
    profile = ObservationProfile(UiTreeSource.APPLICATION)
    navigation = navigation_spec(package_name, profile)
    return AppSpec(
        identity=AppIdentity("kuaishou", package_name, "快手极速版", "1.0.0"),
        display_name="快手极速版",
        navigation=navigation,
        check_in=check_in_spec(profile.ui_tree_source),
        balance=balance_spec(profile.ui_tree_source),
        withdrawal=withdrawal_spec(),
        ad=ad_spec(package_name, navigation),
        duration_reward=duration_reward_spec(profile.ui_tree_source),
        content=content_spec(package_name),
        ad_entry=ad_entry(profile.ui_tree_source),
        observation_profile=profile,
    )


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
