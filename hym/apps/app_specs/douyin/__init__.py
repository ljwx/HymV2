"""
抖音极速版业务核对说明

维护约定：
- 同一个 target(...) 内的 ID、文字、描述、OCR、图片和结构定位是“任选一个命中”。
- 同一业务状态出现新 ID/文案时，在原 target 内追加 locator；出现新的页面状态或流程分支时，
  才新增 target 或 CheckInStageSpec。保留旧标记，target_id 和策略名称不要随意改名，便于查日志。

阅读与调参：
- 页面与弹窗在 pages.py、popups.py，签到在 check_in.py，账户在 account.py。
- 直接奖励在 rewards.py，广告在 ads.py，视频分类与互动在 content.py。
- 次数、概率和等待时长不写死在流程里，在 config/automation.json 的 douyin.options 调整：
  content_count_* 控制刷视频数量，*_duration_* 控制各类视频时长，*_probability 控制随机行为，
  ad_task_count_* 和 ad_* 控制广告轮数及等待，skip_content 可临时跳过内容任务。

每日流程由 create_plugin 组合，执行顺序和预算以 config/app-flows.json 及设备覆盖为准。

任务与限制：
- 签到每天最多完成一次，并按当前页面动态匹配新版面板、旧版进度条或确认领取页。
- 常规签到和钱包签到分别核对回执，打开面板不会消耗实际提交机会。
- “今日预约明日领奖”推广只关闭；预约入口不属于签到，也不能作为到账凭据。
- 钱包需要标题、累计收益及当日领取状态同帧成立；补交只在冷却及连续反证通过后执行一次。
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
  优先处理当前可见的签到行。找不到时回顶，日常任务靠近屏底时有限上滑。
- 视频广告：“当前直播间可用”/“广告”/“查看详情”/“立即下载”。
- 普通视频：“全屏观看”或“拍同款”；长视频：“点击进入看全集”/“听抖音”/“合集”。
- 激励广告入口只在右侧出现“去观看”时点击；播放页使用
  `ExcitingVideoActivity` 或“N秒后可领奖励”，进入应用详情页后返回并优先选择“坚持退出”。

待持续校准：页面结构和文案变化时优先在对应标记组增加新分支；不能因为某一次页面成立，
就删除仍可能出现的旧版签到和广告分支。
"""

from __future__ import annotations

from dataclasses import replace

from hym.apps.daily import StepInsertion
from hym.apps.plugin import ComposedAppPlugin, create_daily_plugin, create_daily_task_set
from hym.apps.specs import AppSpec
from hym.core.control import TaskScope
from hym.core.models import AppIdentity, UiTreeSource
from hym.core.pages import ObservationProfile
from hym.runtime.navigation import NavigationController
from hym.runtime.rewards import BalanceTask, WithdrawalTask
from hym.runtime.workflow import StepDefinition

from .account import DouyinBalancePageNavigator, balance_spec, withdrawal_spec
from .ads import ad_entry, ad_spec
from .check_in import DouyinCheckInTask, DouyinRegularCheckInTask, check_in_spec
from .content import content_spec
from .pages import DouyinTaskPageNavigator, navigation_spec
from .rewards import DouyinPendingWatchRewardTask, duration_reward_spec

# 旧回放脚本仍从插件入口引用这些定位函数。
from .pages import _restore_task_list_top as _restore_task_list_top
from .popups import _expanded_group_coupon_popup as _expanded_group_coupon_popup


def douyin_spec() -> AppSpec:
    package_name = "com.ss.android.ugc.aweme.lite"
    profile = ObservationProfile(UiTreeSource.APPLICATION)
    navigation = navigation_spec(package_name, profile)
    return AppSpec(
        identity=AppIdentity("douyin", package_name, "抖音极速版", "1.0.0"),
        display_name="抖音极速版",
        navigation=navigation,
        check_in=check_in_spec(),
        balance=balance_spec(),
        withdrawal=withdrawal_spec(),
        ad=ad_spec(package_name, navigation),
        duration_reward=duration_reward_spec(),
        content=content_spec(package_name),
        ad_entry=ad_entry(),
        observation_profile=profile,
    )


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
    account_page = DouyinBalancePageNavigator(task_page)
    tasks = replace(tasks, check_in=DouyinCheckInTask(spec, task_page).run,
                    balance=BalanceTask(spec, account_page).run,
                    withdrawal=WithdrawalTask(spec, account_page).run)
    regular = DouyinRegularCheckInTask(spec, task_page)
    return create_daily_plugin(
        spec,
        navigation=navigation,
        tasks=tasks,
        insertions=(StepInsertion("每日签到", StepDefinition(
            "领取常规签到", "领取常规签到", regular.run, task_scope=TaskScope.CHECK_IN,
        )),),
        ready_steps=lambda _: (StepDefinition(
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
