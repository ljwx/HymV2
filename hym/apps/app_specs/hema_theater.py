"""
河马剧场业务核对说明

每日流程：启动 -> 签到/刷短剧随机先后 -> 主动领取右下角宝箱 -> 记录余额。

任务与限制：
- 主线只浏览竖屏短剧；广告或下载推广只短暂停留，不执行点赞、评论和关注。
- 福利中心是 Web 内容，Poco 只能稳定读取页头和底栏，因此签到与余额保留 OCR 后备。
- 只领取签到和已到时宝箱，不点击提现、兑换、邀请好友或付费入口。

页面与状态标记：
- 首页 Activity 为 MainActivity，书架页包含 iv_search/rv_tabs；进入剧集后，短剧容器 ID 为
  container/root_textureview。书架页和播放器必须分开判断。
- 底栏中央“赚钱”进入福利中心，页头包含“福利中心/福利商城”。
- 宝箱只有显示“点击领金币”时才可领取；签到以“明日签到可领”等当日完成状态确认。
"""

from __future__ import annotations

from hym.runtime.navigation_budget import navigation_operation

from dataclasses import dataclass, replace
import re

from hym.apps.app_specs.common import ad_reward_receipt
from hym.apps.plugin import (
    ComposedAppPlugin,
    create_daily_plugin,
    create_daily_task_set,
)
from hym.apps.specs import (
    AdExitStrategy,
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
    region_text_target,
    activity_locator,
    coordinate_locator,
    desc_locator,
    id_locator,
    image_locator,
    ocr_locator,
    regex_locator,
    target,
    text_locator,
)
from hym.core.models import AppIdentity, Observation, Point, Rect, SwipeGesture, UiTreeSource, WorkflowStatus
from hym.core.pages import ObservationProfile, PageSpec
from hym.core.targets import LocatorKind, TargetSpec
from hym.runtime.context import AppContext, DailyActionStatus
from hym.runtime.navigation import NavigationController
from hym.runtime.rewards import CheckInTask
from hym.runtime.video import VideoContentTask
from hym.runtime.workflow import StepOutcome


class HemaCheckInTask(CheckInTask):
    """结果弹层已消失时，用同日、同一行的签到入账记录只读核实。"""

    def run(self, context):
        outcome = super().run(context)
        if context.daily_action_status("check_in") is DailyActionStatus.CONFIRMED:
            # 先保存完成凭据，再关闭结果面板；未签到面板仍留给签到状态机。
            popup = _completed_signin_popup()
            observation = context.actions.wait_until(
                (popup.marker,),
                lambda current: current if context.actions.resolve_in(popup.marker, current).found else None,
                timeout=0,
            )
            if observation is not None:
                navigation = NavigationController(self.app_spec)
                closed = navigation.dismiss_popup_in(context, (popup,), observation)
                if closed:
                    navigation.emit_popup_dismissed(context, closed)
        return outcome

    def _run_states(self, context, spec, checkpoint):
        if checkpoint not in {DailyActionStatus.PENDING_CONFIRMATION, DailyActionStatus.UNCERTAIN}:
            return super()._run_states(context, spec, checkpoint)
        if context.action_records.read("check_in").get("invalid"):
            return StepOutcome.failure("签到记录不可读，保留原记录")
        visible_states = (*spec.success_targets, *spec.passive_success_targets,
                          *(goal for stage in spec.stages for goal in stage.action_targets))
        if context.actions.wait_for_any(visible_states, timeout=0) is not None:
            return super()._run_states(context, spec, checkpoint)
        receipt = self._find_receipt(context)
        if not receipt:
            return StepOutcome.failure("未找到今日签到的完成凭据，继续保留待确认")
        observation, evidence = receipt
        artifacts = context.diagnostics.capture("河马今日签到账单", observation, evidence)
        context.mark_daily_action(
            "check_in", DailyActionStatus.CONFIRMED, workflow_id="daily", step_id="每日签到",
            evidence_target_id="河马今日签到账单", evidence_kind="dated_receipt",
            evidence=evidence, artifact_uris=[item.uri for item in artifacts],
        )
        context.emit("reward.check_in.reconciled", "签到账单复核完成", "今日签到已入账，无需再次提交",
                     workflow_id="daily", step_id="每日签到", status="already_done", data=evidence)
        return StepOutcome(WorkflowStatus.ALREADY_DONE, "今日签到账单已确认，未重复领取")

    @navigation_operation
    def _find_receipt(self, context):
        entry = region_text_target(
            "河马只读金币明细入口", "金币余额", Rect(.02, .10, .46, .20),
            strategy="金币余额入口", confidence=.4, mode="contains",
        )
        if not context.actions.tap_target(entry, timeout=0):
            return None
        ledger = target("河马账户明细页", text_locator("账户明细文本", "账户明细"),
                        ocr_locator("账户明细OCR", "账户明细", region=Rect(.15, .04, .8, .12), confidence=.5))
        if context.actions.wait_for_any((ledger,), timeout=6) is None:
            return None
        for attempt in range(3):
            observation = context.actions.observe(include_ui_tree=True, include_screenshot=True)
            if observation is None or observation.activity.package_name != self.app_spec.identity.package_name:
                return None
            if not observation.ocr_texts and context.ocr is not None and observation.screenshot is not None:
                observation = replace(observation, ocr_texts=tuple(context.ocr.recognize(observation.screenshot)))
            evidence = self._receipt_in(context, observation)
            if evidence is not None:
                return observation, evidence
            if attempt == 2 or not context.actions.swipe(SwipeGesture(Point(.5, .70), Point(.5, .54), .6)):
                break
            context.timing.operation_delay()
        return None

    def _receipt_in(self, context, observation: Observation):
        if observation.activity.package_name != self.app_spec.identity.package_name:
            return None
        texts = tuple(item for item in observation.ocr_texts if item.confidence >= .5)
        if not any(item.text.strip() == "账户明细" for item in texts):
            return None
        today = context.business_date.isoformat()
        for label in texts:
            if label.text.strip() != "签到任务赠送" or label.bounds.center.x >= .6:
                continue
            dates = sorted((item for item in texts
                            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", item.text.strip())
                            and 0 < item.bounds.center.y - label.bounds.center.y < .045
                            and abs(item.bounds.left - label.bounds.left) < .08),
                           key=lambda item: item.bounds.center.y)
            amounts = tuple(item for item in texts if re.fullmatch(r"\+\s*[1-9]\d*", item.text.strip())
                            and item.bounds.center.x > .7
                            and abs(item.bounds.center.y - label.bounds.center.y) < .025)
            if dates and dates[0].text.strip() == today and amounts:
                return {"source": "签到任务赠送", "date": today,
                        "amount": amounts[0].text.strip(), "package_name": observation.activity.package_name}
        return None


def _completed_signin_popup() -> PopupDismissSpec:
    return PopupDismissSpec(
        marker=region_text_target(
            "河马已完成签到结果面板", "明日签到可领", Rect(.10, .35, .55, .46),
            strategy="签到完成结果", confidence=.4,
        ),
        close_target=target(
            "河马关闭已完成签到结果",
            coordinate_locator("完成签到面板右上关闭", Point(.86, .177)),
        ),
    )


@dataclass(frozen=True, slots=True)
class HemaCheckInPageNavigator:
    """任务列表保留滚动位置，签到前有限回到签到区域；不执行领取。"""

    spec: AppSpec
    navigation: NavigationController

    @navigation_operation
    def __call__(self, context: AppContext) -> bool:
        if not self.navigation.go_task_page(context):
            return False
        check_in = self.spec.check_in
        if check_in is None:
            return True
        # 页头金币卡可见就已到顶，继续下滑不会产生新的签到入口。
        page_top = region_text_target(
            "河马任务列表已到顶部", "金币余额", Rect(.02, .10, .46, .22),
            strategy="顶部金币余额", confidence=.4, mode="contains",
        )
        targets = (*check_in.success_targets, *check_in.passive_success_targets,
                   *(goal for stage in check_in.stages for goal in stage.action_targets), page_top)
        for attempt in range(4):
            if context.actions.wait_for_any(targets, timeout=0) is not None:
                return True
            if attempt == 3:
                break
            if not context.actions.swipe_down():
                return False
            context.timing.operation_delay()
        # 页面已到达，缺少业务状态仍交公共状态机保留真实失败。
        return True


@dataclass(frozen=True, slots=True)
class HemaNavigationController(NavigationController):
    """全屏剧集的页面返回与底栏首页分开处理。"""

    @classmethod
    def find_popup_close_in(cls, context: AppContext, popups, observation):
        close = NavigationController.find_popup_close_in(context, popups, observation)
        if close is not None:
            return close
        if (not popups or observation.activity.package_name != 'com.dz.hmjc'
                or not observation.activity.activity_name.endswith('MHRewardVideoNewActivity')):
            return None
        prompts = tuple(target(
            f"河马广告{word}",
            ocr_locator(f"摇动广告{word}OCR", word, mode="exact", region=region, confidence=.65),
            # SDK 提示区会整体下移；保留原窄裁剪，再逐句核实下移布局，
            # 不扩大成整屏文字，也不能只凭其中一句关闭其他页面。
            ocr_locator(f"摇动广告{word}下移OCR", word, mode="exact",
                        region=lowered_region, confidence=.65, priority=81),
        ) for word, region, lowered_region in (
            ("摇动手机", Rect(.30, .68, .70, .71), Rect(.30, .705, .70, .735)),
            ("跳转详情页或第三方应用", Rect(.25, .70, .75, .74), Rect(.25, .735, .75, .765)),
        ))
        if not all(context.actions.resolve_in(prompt, observation).found for prompt in prompts):
            return None
        # 本次 SDK 关闭叉号未被 OCR 输出；仅在上述 Activity 和两条完整提示
        # 同帧确认后用本广告页头关闭点，不点击“查看详情”或操作第三方应用。
        close = target("河马关闭摇动跳转广告",
                       coordinate_locator("摇动广告页头关闭", Point(.925, .095)))
        return context.actions.resolve_in(close, observation).target

    @navigation_operation
    def go_home(self, context: AppContext, *, select_tab: bool = False) -> bool:
        left_player = self._leave_fullscreen_player(context)
        if NavigationController.go_home(self, context, select_tab=select_tab):
            return True
        # 来源页恢复期间可能从 MainActivity 自动进入全屏剧集。
        # 复核当前页面后最多补一次顶部返回，仍共享本次导航总预算。
        if not left_player and self._leave_fullscreen_player(context):
            return NavigationController.go_home(self, context, select_tab=select_tab)
        return False

    def _leave_fullscreen_player(self, context: AppContext) -> bool:
        fullscreen, header, home_tab, blockers = self._player_exit_targets()
        activity = context.actions.observe(include_ui_tree=False, include_screenshot=False)
        if activity is not None and context.actions.resolve_in(fullscreen, activity).found:
            def player_ready(current):
                if (not context.actions.resolve_in(fullscreen, current).found
                        or context.actions.resolve_in(home_tab, current).found
                        or any(context.actions.resolve_in(marker, current).found for marker in blockers)):
                    return False, current
                return (True, current) if context.actions.resolve_in(header, current).found else None
            # Activity 先出现、页头稍后加载时，不能把全屏页误当作带底栏的首页。
            state = context.actions.wait_until(
                (header, home_tab, *blockers), player_ready,
                timeout=max(0.0, float(context.option("theater_player_ready_timeout_seconds", 5.0))),
            )
            if state is not None and state[0] and self._tap_player_back(context, state[1], header):
                context.timing.operation_delay()
                return True
        return False

    def recover_home_in(self, context: AppContext, observation: Observation) -> bool:
        # 播放器可能在首次探测后才打开；不要等通用恢复耗尽预算再复核。
        fullscreen, header, home_tab, blockers = self._player_exit_targets()
        if (not context.actions.resolve_in(fullscreen, observation).found
                or context.actions.resolve_in(home_tab, observation).found
                or any(context.actions.resolve_in(marker, observation).found for marker in blockers)):
            return False
        return self._tap_player_back(context, observation, header)

    def _player_exit_targets(self):
        fullscreen = target(
            "河马全屏剧集播放器", activity_locator(
                "全屏剧集Activity", r"NewPlayDetailActivity$",
                package_name=self.spec.identity.package_name,
            ),
        )
        header = target(
            "河马全屏剧集页头",
            regex_locator("剧集页头文本", r"^第\s*\d+\s*集$", region=Rect(.02, .03, .38, .12)),
            ocr_locator("剧集页头OCR", r"^第\s*\d+\s*集$", mode="regex",
                        region=Rect(.08, .03, .38, .12), confidence=.45),
        )
        home_tab = replace(self.spec.navigation.home_tab, locators=tuple(
            locator for locator in self.spec.navigation.home_tab.locators
            if locator.kind is not LocatorKind.COORDINATE
        ))
        blockers = (*self.spec.navigation.task_preserve,
                    *(popup.marker for popup in self.spec.navigation.home_intercepts if popup.marker is not None),
                    *(self.spec.ad.start_markers if self.spec.ad is not None else ()))
        return fullscreen, header, home_tab, blockers

    @staticmethod
    def _tap_player_back(context: AppContext, observation: Observation, header: TargetSpec) -> bool:
        heading = context.actions.resolve_in(header, observation)
        if heading.target is None:
            return False
        # 页头随状态栏和机型上下移动；返回箭头与已识别的剧集标题同高。
        back = target(
            "河马全屏播放器返回", coordinate_locator(
                "剧集标题同高返回", Point(.06, heading.target.point.y),
            ),
        )
        resolved = context.actions.resolve_in(back, observation)
        if resolved.target is None or not context.actions.tap_resolved(resolved.target):
            return False
        context.emit(
            "navigation.player.back", "返回剧集来源页", "已识别全屏剧集，点击播放器顶部返回",
            workflow_id="daily", status="recovering",
            data={"observation_id": observation.observation_id},
        )
        return True


@dataclass(frozen=True, slots=True)
class HemaTheaterContentNavigation:
    """从剧场书架进入播放器，再复用通用视频浏览任务。"""

    base: NavigationController
    player_entry: TargetSpec
    feed_marker: TargetSpec

    @property
    def spec(self) -> AppSpec:
        return self.base.spec

    @navigation_operation
    def go_home(self, context: AppContext, *, select_tab: bool = False) -> bool:
        if context.actions.exists(self.feed_marker, timeout=1.0):
            return True
        if not self.base.go_home(context, select_tab=True):
            context.timing.wait(
                max(0.0, float(context.option("theater_home_settle_seconds", 5.0)))
            )
            if not self.base.go_home(context, select_tab=True):
                return False
        # 新版首页直接播放推荐短剧，返回首页后不能再点卡片坐标把视频暂停。
        if context.actions.exists(self.feed_marker, timeout=1.0):
            return True
        if not context.actions.tap_target(self.player_entry, timeout=2.0):
            return False
        context.wait_for_page()
        return context.actions.exists(self.feed_marker, timeout=3.0)

    @navigation_operation
    def recover_home(self, context: AppContext) -> None:
        if self.go_home(context, select_tab=True):
            return
        self.base.hard_restart_app(context)
        self.go_home(context, select_tab=True)

    def dismiss_popup_in(self, context: AppContext, popups, observation):
        return self.base.dismiss_popup_in(context, popups, observation)

    def emit_popup_dismissed(self, context: AppContext, target_id: str) -> None:
        self.base.emit_popup_dismissed(context, target_id)


def hema_theater_spec() -> AppSpec:
    package_name = "com.dz.hmjc"
    prefix = f"{package_name}:id/"
    profile = ObservationProfile(UiTreeSource.APPLICATION)

    home_tab = target(
        "河马剧场首页标签",
        text_locator("首页底栏文本", "首页", region=Rect(0.0, 0.90, 0.20, 1.0)),
        ocr_locator("首页底栏OCR", "首页", mode="exact", region=Rect(0.0, 0.90, 0.20, 1.0), confidence=0.4),
        coordinate_locator("首页底栏坐标", Point(0.10, 0.96)),
        required=True,
    )
    home_marker = target(
        "河马剧场首页标记",
        id_locator("首页搜索ID", prefix + "iv_search"),
        id_locator("首页分类栏ID", prefix + "rv_tabs", priority=11),
        text_locator("首页热播文本", "热播", priority=20),
        text_locator("首页推荐频道文本", "推荐", region=Rect(0.0, 0.03, 0.85, 0.16), priority=21),
        ocr_locator("首页推荐频道OCR", "推荐", mode="exact", region=Rect(0.0, 0.03, 0.85, 0.16), confidence=0.4),
        ocr_locator(
            "首页热播OCR",
            "热播",
            mode="exact",
            region=Rect(0.0, 0.08, 0.20, 0.18),
            confidence=0.4,
            priority=80,
        ),
        required=True,
    )
    feed_marker = target(
        "河马剧场短剧流标记",
        id_locator("视频画面ID", prefix + "root_textureview", priority=11),
        id_locator("剧名ID", prefix + "tv_name_new", priority=12),
        activity_locator(
            "新版短剧播放Activity",
            r"NewPlayDetailActivity$",
            package_name=package_name,
            priority=20,
        ),
        ocr_locator(
            "短剧集数窄区OCR", r"第\s*\d+\s*集", mode="regex",
            # 第1集·全20集加长简介会使整行置信度降至 .3；窄区只取集数。
            region=Rect(.02, .72, .14, .90), confidence=.4, priority=78,
        ),
        ocr_locator(
            "短剧集数局部OCR", r"第\s*\d+\s*集", mode="regex",
            # 长简介会拉低整行置信度；先单独识别左侧集数，不降低识别门槛。
            region=Rect(0.0, 0.72, 0.22, 0.90), confidence=0.4, priority=79,
        ),
        ocr_locator(
            "短剧集数OCR", r"第\s*\d+\s*集", mode="regex",
            # 首页推荐流的集数行比全屏播放器更高；从 .76 裁剪会切掉字头。
            region=Rect(0.0, 0.72, 0.90, 0.94), confidence=0.4,
        ),
        required=True,
    )
    task_entry = target(
        "河马剧场赚钱入口",
        id_locator("赚钱图标ID", prefix + "iv_welfare_bottom"),
        ocr_locator(
            "赚钱底栏OCR",
            "赚钱",
            mode="exact",
            region=Rect(0.40, 0.90, 0.60, 1.0),
            confidence=0.45,
        ),
        coordinate_locator("赚钱底栏坐标", Point(0.50, 0.96)),
        required=True,
    )
    task_marker = target(
        "河马剧场福利中心标记",
        text_locator("福利中心页头文本", "福利中心"),
        text_locator("福利商城页头文本", "福利商城", priority=21),
        ocr_locator(
            "福利中心页头OCR",
            "福利中心",
            mode="exact",
            # 相邻“福利商城”会与页头合并成一行；只裁左侧页签，保留精确匹配。
            region=Rect(0.0, 0.04, 0.30, 0.12),
            confidence=0.45,
        ),
        required=True,
    )
    signin_panel = target(
        "河马剧场保留签到面板",
        text_locator("保留立即签到面板文本", "立即签到", contains=True,
                     region=Rect(0.10, 0.62, 0.90, 0.74)),
        text_locator("保留签到完成面板文本", "明日签到可领",
                     region=Rect(0.10, 0.35, 0.55, 0.46)),
        text_locator("保留今日可领面板文本", "今日签到可领",
                     region=Rect(.10, .35, .55, .46)),
        ocr_locator("保留立即签到面板OCR", r"立即签到\s*\+?\s*\d*\s*金币?", mode="regex",
                    region=Rect(0.10, 0.62, 0.90, 0.74), confidence=0.4),
        ocr_locator("保留签到完成面板OCR", "明日签到可领", mode="exact",
                    region=Rect(0.10, 0.35, 0.55, 0.46), confidence=0.4),
        ocr_locator("保留今日可领面板OCR", "今日签到可领", mode="exact",
                    region=Rect(.10, .35, .55, .46), confidence=.4),
    )
    ad_close = target(
        "河马剧场广告关闭",
        desc_locator("广告关闭描述", "关闭"),
        text_locator("广告关闭文本", "关闭"),
    )
    ad_close_fallback = target(
        "河马剧场广告关闭坐标兜底",
        coordinate_locator("广告右上角关闭坐标", Point(0.93, 0.085)),
    )
    exit_confirmation = PopupDismissSpec(
        marker=target(
            "河马剧场广告退出确认",
            regex_locator("浏览页退出确认文本", r"^确认要离开吗[？?]$",
                          region=Rect(.30, .47, .70, .50)),
            ocr_locator("浏览页退出确认OCR", r"^确认要离开吗[？?]$", mode="regex",
                        region=Rect(.30, .47, .70, .50), confidence=.65),
            regex_locator("退出确认奖励说明文本", r"^观看满\s*\d+\s*秒即可获得奖励$",
                          region=Rect(.20, .44, .80, .51)),
            ocr_locator("退出确认奖励说明OCR", r"^观看满\s*\d+\s*秒即可获得奖励$", mode="regex",
                        region=Rect(.20, .44, .80, .51), confidence=.65),
            text_locator("完整观看退出说明文本", "完整观看即可获得奖励", region=Rect(.22, .44, .78, .48)),
            ocr_locator("完整观看退出说明OCR", "完整观看即可获得奖励", mode="exact",
                        region=Rect(.22, .44, .78, .48), confidence=.65),
            regex_locator("提前领奖挽留标题文本", r"^点击进入浏览\s*\d+\s*秒\s*提前领奖$",
                          region=Rect(.06, .31, .92, .355)),
            ocr_locator("提前领奖挽留标题OCR", r"^点击进入浏览\s*\d+\s*秒\s*提前领奖$", mode="regex",
                        region=Rect(.06, .31, .92, .355), confidence=.45),
        ),
        close_target=target(
            "河马剧场确认放弃奖励离开",
            text_locator("放弃奖励离开文本", "放弃奖励离开", region=Rect(.12, .54, .48, .59)),
            ocr_locator("放弃奖励离开OCR", "放弃奖励离开", mode="exact",
                        region=Rect(.12, .54, .48, .59), confidence=.65),
            text_locator("残忍离开文本", "残忍离开", region=Rect(.34, .76, .66, .80)),
            ocr_locator("残忍离开OCR", "残忍离开", mode="exact",
                        region=Rect(.34, .76, .66, .80), confidence=.65),
        ),
    )
    content_boost = PopupDismissSpec(
        marker=region_text_target(
            "河马内容翻倍任务推广", "翻倍任务开启", Rect(.28, .38, .72, .44),
            strategy="内容翻倍标题", confidence=.65,
        ),
        close_target=target(
            "河马关闭内容翻倍推广",
            image_locator("内容翻倍推广紧凑叉号", "hema_theater/boost_close_bkl.png",
                          region=Rect(.79, .228, .90, .29), confidence=.92),
            ocr_locator("内容翻倍推广可见叉号OCR", r"^[×Xx✕✖]$", mode="regex",
                        region=Rect(.81, .25, .88, .29), confidence=.3),
        ),
    )
    portrait_ad = PopupDismissSpec(
        marker=target(
            "河马竖屏SDK干扰广告",
            activity_locator("竖屏SDK广告Activity", r"^com\.qq\.e\.ads\.PortraitADActivity$",
                             package_name=package_name),
        ),
        close_target=target(
            "河马关闭竖屏SDK干扰广告",
            # 此 SDK 叉号未被 OCR 识别；只接受实际可见的底部关闭。
            # Activity 和局部图片必须同时成立，不点击正文按钮或推广内容。
            image_locator("竖屏广告底部可见关闭图片", "hema_theater/portrait_ad_footer_close.png",
                          region=Rect(.86, .89, .96, .945), confidence=.96),
        ),
    )
    completed_ad = PopupDismissSpec(
        marker=region_text_target(
            "河马广告已经获得奖励页头", "已经获得奖励", Rect(.54, .095, .82, .145),
            strategy="已经获得奖励页头", confidence=.65, mode="contains",
        ),
        close_target=target(
            "河马关闭已发奖广告",
            text_locator("已发奖广告关闭文本", "关闭", region=Rect(.84, .095, .97, .145)),
            ocr_locator("已发奖广告关闭局部OCR", "关闭", mode="exact",
                        region=Rect(.84, .095, .97, .145), confidence=.65),
        ),
    )
    ad = AdSpec(
        start_markers=(
            target(
                "河马剧场激励广告页",
                activity_locator(
                    "激励广告Activity",
                    r"(?:Reward|reward|Exciting|exciting).*Activity$",
                    package_name=package_name,
                ),
            ),
            target(
                "河马剧场广告倒计时",
                text_locator("广告倒计时文本", "秒后可领取", contains=True),
                ocr_locator(
                    "广告倒计时OCR",
                    r"\d+秒后可领取",
                    mode="regex",
                    region=Rect(0.52, 0.02, 0.98, 0.16),
                    confidence=0.4,
                ),
            ),
        ),
        completion_markers=(
            completed_ad.marker,
            target(
                "河马剧场广告奖励到账",
                text_locator("广告领取成功文本", "领取成功", contains=True, priority=21),
                ocr_locator("广告奖励到账OCR", "奖励已到账", confidence=0.4),
            ),
            ad_reward_receipt("河马剧场广告金币回执"),
        ),
        exit_ready_markers=(
            target("河马剧场广告领取提示", text_locator("广告奖励已领取文本", "已领取", contains=True)),
        ),
        continue_targets=(),
        next_sequences=(),
        close_targets=(completed_ad.close_target, ad_close),
        final_close_targets=(completed_ad.close_target, ad_close, ad_close_fallback),
        exit_prompt_markers=(exit_confirmation.marker,),
        exit_prompt_close_targets=(exit_confirmation.close_target,),
        exit_targets=(task_marker, feed_marker),
        exit_strategy=AdExitStrategy.CLOSE_FIRST,
        completion_wait_seconds=60.0,
        max_cycles=5,
        max_back_attempts=2,
    )
    youth_mode = PopupDismissSpec(
        marker=target(
            "河马剧场青少年模式弹层",
            ocr_locator("青少年模式OCR", "青少年模式", confidence=0.45),
        ),
        close_target=target(
            "河马剧场青少年模式确认",
            coordinate_locator("我知道了坐标", Point(0.50, 0.91)),
        ),
    )
    pending_reward = PopupDismissSpec(
        marker=target(
            "河马剧场待领取奖励弹层",
            ocr_locator("待领取奖励OCR", "看短剧奖励待领取", confidence=0.45),
        ),
        close_target=target(
            "河马剧场待领取奖励关闭",
            coordinate_locator("待领取奖励关闭坐标", Point(0.855, 0.235)),
        ),
    )
    limited_offer = PopupDismissSpec(
        marker=target(
            "河马剧场广告限时福利遮挡",
            regex_locator("限时福利标题文本", r"恭喜获得限时福利|点击宝箱\s*解锁福利"),
            ocr_locator("限时福利标题OCR", r"恭喜获得限时福利|点击宝箱\s*解锁福利", mode="regex",
                        region=Rect(.08, .22, .92, .38), confidence=.4),
            ocr_locator("限时福利宝箱副标题OCR", r"点击宝箱\s*解锁福利", mode="regex",
                        region=Rect(.20, .32, .80, .37), confidence=.4, priority=81),
        ),
        close_target=target(
            "河马剧场放弃广告限时福利",
            text_locator("放弃福利文本", "放弃福利"),
            ocr_locator("放弃福利OCR", "放弃福利", mode="exact",
                        region=Rect(.20, .72, .80, .84), confidence=.4),
        ),
    )
    faster_reward = PopupDismissSpec(
        marker=region_text_target(
            "河马剧场广告更快拿奖遮挡", "15秒更快拿奖", Rect(.15, .27, .85, .35),
            strategy="更快拿奖标题", confidence=.5,
        ),
        close_target=target(
            "河马剧场关闭更快拿奖广告",
            replace(desc_locator("更快拿奖广告关闭描述", "关闭"), region=Rect(.86, .08, .96, .13)),
            ocr_locator("更快拿奖广告关闭OCR", r"^[×Xx✕✖]$", mode="regex",
                        region=Rect(.86, .08, .96, .13), confidence=.3),
            # 广告叉号在现场截图中不被 OCR 识别；只在精确标题命中后使用。
            coordinate_locator("更快拿奖广告右上关闭坐标", Point(.91, .102)),
        ),
    )
    short_faster_reward = PopupDismissSpec(
        marker=region_text_target(
            "河马剧场十秒更快拿奖遮挡", "10秒更快拿奖", Rect(.27, .345, .74, .39),
            strategy="十秒更快拿奖标题", confidence=.65,
        ),
        close_target=target(
            "河马剧场关闭十秒更快拿奖广告",
            replace(desc_locator("十秒广告关闭描述", "关闭"), region=Rect(.93, .052, .98, .077)),
            image_locator("十秒广告页头关闭图片", "hema_theater/short_reward_close.png",
                          region=Rect(.93, .052, .98, .077), confidence=.90),
            ocr_locator("十秒广告关闭OCR", r"^[×Xx✕✖]$", mode="regex",
                        region=Rect(.93, .052, .98, .077), confidence=.3),
        ),
    )
    ad_login = PopupDismissSpec(
        marker=target(
            "河马广告京东登录落地页",
            text_locator("广告顶部京东登录标题", "京东登录注册", region=Rect(.32, .075, .68, .105)),
            ocr_locator("广告顶部京东登录标题OCR", "京东登录注册", mode="exact",
                        region=Rect(.32, .075, .68, .105), confidence=.65),
        ),
        close_target=target(
            "河马关闭京东广告登录页",
            # SDK 页头右上叉号；只在顶部完整标题命中时关闭，不处理登录表单。
            coordinate_locator("京东广告页头关闭", Point(.943, .087)),
        ),
    )
    return AppSpec(
        identity=AppIdentity("hema_theater", package_name, "河马剧场", "3.11.1"),
        display_name="河马剧场",
        navigation=NavigationSpec(
            home_marker=home_marker,
            home_tab=home_tab,
            task_entry=task_entry,
            task_marker=task_marker,
            task_preserve=(signin_panel,),
            launch_intercepts=(youth_mode, pending_reward, content_boost),
            # 播放器是正常内容页面，不能作为弹窗交给视频循环关闭。
            # 退出确认覆盖在广告上方；必须先关最上层，不能一直点背后的叉号。
            home_intercepts=(exit_confirmation, completed_ad, ad_login, portrait_ad, youth_mode, pending_reward, limited_offer, faster_reward, short_faster_reward, content_boost),
            task_intercepts=(exit_confirmation, completed_ad, ad_login, portrait_ad, short_faster_reward, content_boost),
            reselect_home_tab=False,
            select_home_tab_before_task=False,
            home_page=PageSpec(
                "hema_theater.home",
                package_name,
                (home_marker, home_tab),
                minimum_markers=2,
                observation_profile=profile,
            ),
            task_page=PageSpec(
                "hema_theater.task",
                package_name,
                (task_marker,),
                activity_patterns=(r"MainActivity$",),
                observation_profile=profile,
            ),
        ),
        check_in=CheckInSpec(
            # 点击可能被系统当成长按；只有两次新观察明确显示“今日可领”才允许一次补交。
            retry_pending_once_if_not_done=True,
            not_done_targets=(region_text_target(
                "河马剧场今日仍可签到", "今日签到可领", Rect(.10, .35, .55, .46),
                strategy="签到面板今日可领", confidence=.4,
            ),),
            stages=(
                CheckInStageSpec(
                    "领取新人签到",
                    (
                        target(
                            "河马剧场签到领取按钮",
                            text_locator(
                                "河马去签到文本",
                                "去签到",
                                region=Rect(0.70, 0.32, 0.98, 0.50),
                            ),
                            ocr_locator(
                                "河马去签到OCR",
                                "去签到",
                                mode="exact",
                                region=Rect(0.70, 0.32, 0.98, 0.50),
                                confidence=0.4,
                                priority=80,
                            ),
                            ocr_locator(
                                "河马紧凑任务行去签到OCR", "去签到", mode="exact",
                                region=Rect(.75, .287, .95, .335), confidence=.65, priority=79,
                            ),
                            ocr_locator("河马滚动后去签到OCR", "去签到", mode="exact",
                                        region=Rect(.74, .40, .96, .48), confidence=.85),
                            ocr_locator(
                                "签到领取OCR",
                                "领取",
                                mode="exact",
                                region=Rect(0.72, 0.46, 0.98, 0.62),
                                confidence=0.45,
                            ),
                        ),
                    ),
                    commit_action=False,
                    reopen_for_confirmation=True,
                ),
                CheckInStageSpec(
                    "提交今日签到",
                    (target(
                        "河马剧场立即签到",
                        text_locator("立即签到文本", "立即签到", contains=True,
                                     region=Rect(0.10, 0.62, 0.90, 0.74)),
                        ocr_locator("立即签到OCR", r"立即签到\s*\+?\s*\d*\s*金币?", mode="regex",
                                    region=Rect(0.10, 0.62, 0.90, 0.74), confidence=0.4),
                        ocr_locator("立即签到按钮局部OCR", r"^立即签到\s*\+\s*\d+金币$", mode="regex",
                                    region=Rect(.28, .66, .74, .69), confidence=.4, priority=79),
                    ),),
                ),
                # 老朋友专区会把签到行推到浮动宝箱后面，先移开再按正常行重新定位。
                CheckInStageSpec(
                    "移开签到行上的浮动宝箱",
                    (region_text_target(
                        "河马下移签到入口", "去签到", Rect(.73, .72, .96, .83),
                        strategy="河马下移任务行去签到", confidence=.85,
                    ),),
                    state_markers=(region_text_target(
                        "河马下移今日签到标题", "今日签到", Rect(.02, .685, .50, .84),
                        strategy="河马下移今日签到", confidence=.85,
                    ),),
                    commit_action=False,
                    reopen_for_confirmation=True,
                    swipe=SwipeGesture(Point(.50, .71), Point(.50, .37), .78),
                ),
            ),
            success_targets=(
                target(
                    "河马剧场签到到账",
                    text_locator("签到完成面板文本", "明日签到可领", region=Rect(0.10, 0.35, 0.55, 0.46)),
                    ocr_locator("签到完成面板OCR", "明日签到可领", mode="exact",
                                region=Rect(0.10, 0.35, 0.55, 0.46), confidence=0.4),
                    required=True,
                ),
            ),
            passive_success_targets=(
                target(
                    "河马剧场今日签到完成",
                    text_locator(
                        "河马已签到文本",
                        "已签到",
                        contains=True,
                        region=Rect(0.68, 0.32, 0.98, 0.50),
                    ),
                    text_locator(
                        "河马明日签到文本",
                        "明日签到",
                        contains=True,
                        region=Rect(0.68, 0.32, 0.98, 0.50),
                        priority=21,
                    ),
                    ocr_locator(
                        "河马签到完成状态OCR",
                        r"已签到|明日签到",
                        mode="regex",
                        region=Rect(0.68, 0.32, 0.98, 0.50),
                        confidence=0.45,
                    ),
                ),
            ),
            # 不声明无条件关闭坐标：页面已签到时没有弹层，坐标点击会误入提现任务。
            close_target=None,
        ),
        balance=BalanceSpec(
            assets=(
                BalanceAssetSpec(
                    "coin",
                    "金币",
                    target(
                        "河马剧场金币余额",
                        ocr_locator(
                            "金币余额OCR",
                            r"\d+",
                            mode="regex",
                            region=Rect(0.03, 0.12, 0.40, 0.23),
                            confidence=0.4,
                        ),
                    ),
                    unit="金币",
                ),
                BalanceAssetSpec(
                    "cash",
                    "现金",
                    target(
                        "河马剧场现金余额",
                        ocr_locator(
                            "现金余额OCR",
                            r"\d+(?:\.\d+)?",
                            mode="regex",
                            region=Rect(0.48, 0.12, 0.82, 0.23),
                            confidence=0.4,
                        ),
                        # 新机把金额、标题和提现按钮一起识别时置信度仅 .3；
                        # 单独取金额，保留原区域兼容旧机，并要求完整两位小数。
                        ocr_locator(
                            "现金余额数字局部OCR",
                            r"^\d+\.\d{2}$",
                            mode="regex",
                            region=Rect(.49, .152, .68, .20),
                            confidence=.65,
                            priority=81,
                        ),
                    ),
                    scale=2,
                    unit="元",
                ),
            ),
        ),
        withdrawal=WithdrawalSpec(
            entry_sequence=(
                region_text_target(
                    "河马剧场提现入口", "去提现", Rect(0.65, 0.08, 0.98, 0.23),
                    strategy="顶部去提现", confidence=0.4,
                ),
            ),
            available_region=Rect(0.48, 0.11, 0.86, 0.23),
            minimum_region=Rect(0.04, 0.29, 0.96, 0.49),
            details_region=Rect(0.03, 0.26, 0.97, 0.88),
        ),
        ad=ad,
        ad_entry=None,
        duration_reward=DurationRewardSpec(
            reward_target=target(
                "河马剧场宝箱奖励",
                regex_locator("宝箱领取文本", r"点击领\d+金币", priority=20),
                # 浮动宝箱截断单位，数字仅用于定位。仍需独立开箱回执。
                ocr_locator("紧凑宝箱领取提示OCR", r"^点击领[1-9]\d{1,3}(?:…|⋯|\.{1,3})?$",
                            mode="regex", region=Rect(.70, .69, 1, .94), confidence=.9),
                ocr_locator(
                    "宝箱领取OCR",
                    r"点击领\s*\d+\s*金币",
                    mode="regex",
                    region=Rect(0.62, 0.62, 0.98, 0.96),
                    confidence=0.4,
                ),
            ),
            success_target=target(
                "河马剧场宝箱到账",
                text_locator("开宝箱奖励文本", "恭喜获得开宝箱奖励", contains=True),
                ocr_locator("开宝箱奖励OCR", "开宝箱奖励", confidence=0.45),
                ocr_locator("宝箱恭喜获得OCR", "恭喜获得开宝箱奖励", confidence=0.45),
            ),
            ad_target=target(
                "河马剧场宝箱附加广告奖励",
                text_locator("看视频再领金币文本", "看视频最高再领", contains=True),
                ocr_locator(
                    "看视频再领金币OCR",
                    r"看视频最高再领\d+金币",
                    mode="regex",
                    confidence=0.4,
                ),
            ),
            close_target=target(
                "河马剧场宝箱弹层关闭",
                text_locator("取消自动续看文本", "取消", region=Rect(.54, .70, .76, .82)),
                ocr_locator("取消自动续看OCR", "取消", mode="exact",
                            region=Rect(.54, .70, .76, .82), confidence=.4, priority=79),
                ocr_locator("宝箱结果右上角关闭OCR", r"[×Xx✕✖]", mode="regex",
                            region=Rect(.78, .08, .95, .24), confidence=.3),
                coordinate_locator("宝箱弹层关闭坐标", Point(0.86, 0.18)),
            ),
            # 新面板 2 秒后自动续看广告，立即读取回执并取消，不能先固定等 2 秒。
            result_wait_seconds=0,
        ),
        content=VideoContentSpec(
            item_identity_targets=(target(
                "河马短剧剧名身份",
                id_locator("短剧剧名身份ID", prefix + "tv_name_new"),
                ocr_locator("短剧剧名身份OCR", r".+[〉›>＞]", mode="regex",
                            region=Rect(0.0, 0.70, 0.85, 0.86), confidence=0.4),
            ), target(
                "河马短剧内容身份",
                regex_locator("短剧集数身份", r"第\s*\d+\s*集", region=Rect(0.0, 0.72, 0.90, 0.94)),
                ocr_locator("短剧集数身份OCR", r"第\s*\d+\s*集", mode="regex",
                            region=Rect(0.0, 0.72, 0.90, 0.94), confidence=0.4),
            ),),
            feed_marker=feed_marker,
            ad_markers=(
                target(
                    "河马剧场短剧广告标记",
                    text_locator("广告文本", "广告", contains=True),
                    text_locator("立即下载文本", "立即下载", contains=True, priority=21),
                    text_locator("查看详情文本", "查看详情", contains=True, priority=22),
                ),
            ),
            normal_markers=(feed_marker,),
            long_markers=(
                target(
                    "河马剧场长内容标记",
                    text_locator("全剧集文本", "全", contains=True),
                    id_locator("选集按钮ID", prefix + "episode_enter_bar", priority=11),
                ),
            ),
            interaction=InteractionSpec(),
        ),
        observation_profile=profile,
    )


def create_plugin() -> ComposedAppPlugin:
    spec = hema_theater_spec()
    navigation = HemaNavigationController(spec)
    video = spec.video
    if video is None:
        raise ValueError("河马剧场缺少短剧内容规格")
    player_entry = target(
        "河马剧场短剧播放入口",
        text_locator("继续观看文本", "继续观看"),
        id_locator("短剧卡片播放ID", "com.dz.hmjc:id/iv_play", priority=11),
        coordinate_locator("首个短剧卡片坐标", Point(0.25, 0.40), priority=90),
    )
    content_navigation = HemaTheaterContentNavigation(
        navigation,
        player_entry,
        video.feed_marker,
    )
    content = VideoContentTask(spec.identity, video, content_navigation)

    tasks = create_daily_task_set(
        spec,
        navigation=navigation,
        content_handler=content.run,
    )
    tasks = replace(tasks, check_in=HemaCheckInTask(spec, HemaCheckInPageNavigator(spec, navigation)).run)
    return create_daily_plugin(spec, navigation=navigation, tasks=tasks)
