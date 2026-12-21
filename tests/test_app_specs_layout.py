import importlib
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from hym.apps import catalog
from hym.apps.app_specs import (
    baidu_audio_spec,
    baidu_lite_spec,
    douyin_spec,
    fanqie_audio_spec,
    fanqie_novel_spec,
    hema_theater_spec,
    hongguo_comic_spec,
    hongguo_short_drama_spec,
    huolong_comic_spec,
    kuaishou_spec,
    qutoutiao_spec,
    toutiao_lite_spec,
    wukong_browser_spec,
    xifan_theater_spec,
    ximalaya_spec,
)
from hym.apps.app_specs.baidu_audio import (
    BaiduAudioCheckInTask,
    BaiduAudioTaskPageNavigator,
    check_login,
    create_plugin as create_baidu_audio_plugin,
)
from hym.apps.app_specs.baidu_lite import (
    BaiduChestRewardTask,
    BaiduPendingRewardTask,
    create_plugin as create_baidu_lite_plugin,
)
from hym.apps.app_specs.douyin import (
    DouyinCheckInTask,
    DouyinPendingWatchRewardTask,
    create_plugin as create_douyin_plugin,
)
from hym.apps.app_specs.fanqie_audio import (
    FanqieAudioTaskPageNavigator,
    create_plugin as create_fanqie_audio_plugin,
)
from hym.apps.app_specs.fanqie_novel import (
    FanqieNovelContentTask,
    FanqieNovelChestRewardTask,
    FanqieNovelMealSubsidyTask,
    FanqieNovelTaskPageNavigator,
    create_plugin as create_fanqie_novel_plugin,
)
from hym.apps.specs import AdExitStrategy
from hym.apps.app_specs.hema_theater import (
    HemaTheaterContentNavigation,
    create_plugin as create_hema_theater_plugin,
)
from hym.apps.app_specs.hongguo_comic import create_plugin as create_hongguo_comic_plugin
from hym.apps.app_specs.hongguo_short_drama import (
    create_plugin as create_hongguo_short_drama_plugin,
)
from hym.apps.app_specs.hongguo_common import HongguoCheckInTask
from hym.apps.app_specs.huolong_comic import create_plugin as create_huolong_comic_plugin
from hym.apps.app_specs.kuaishou import create_plugin as create_kuaishou_plugin
from hym.apps.app_specs.qutoutiao import (
    QutoutiaoHomeRewardTask,
    create_plugin as create_qutoutiao_plugin,
)
from hym.apps.app_specs.toutiao_lite import create_plugin as create_toutiao_lite_plugin
from hym.apps.app_specs.wukong_browser import (
    WukongAccumulatedRewardTask,
    create_plugin as create_wukong_browser_plugin,
)
from hym.apps.app_specs.xifan_theater import (
    XifanDirectRewardTask,
    create_plugin as create_xifan_theater_plugin,
)
from hym.apps.app_specs.ximalaya import create_plugin as create_ximalaya_plugin
from hym.apps.plugin import (
    ComposedAppPlugin,
    create_custom_plugin,
    create_daily_plugin,
    create_daily_task_set,
)
from hym.apps.registry import AppRegistry, create_default_registry
from hym.core.models import ActionResult, AppIdentity, Rect, WorkflowStatus
from hym.core.targets import LocatorKind
from hym.runtime.navigation import NavigationController
from hym.runtime.context import DailyActionStatus
from hym.runtime.rewards import CheckInTask
from hym.runtime.workflow import StepDefinition, StepOutcome, WorkflowDefinition
from hym.testing import FakeClock


def _policy_context(current):
    """页面布局测试补全奖励预算所用的时钟和每日状态。"""
    daily, statuses = {}, {}
    if not hasattr(current, "option"):
        current.option = lambda key, default: default
    if not hasattr(current.timing, "clock"):
        current.timing.clock = FakeClock()
    current.timing.baseline_seconds = lambda seconds, **kwargs: seconds
    if not hasattr(current, "daily_value"):
        current.daily_value = lambda key: daily.get(key)
        current.mark_daily = lambda key, value: daily.__setitem__(key, {"value": value})
    if not hasattr(current, "step_progress"):
        progress = {}
        current.step_progress = lambda key, **defaults: progress.setdefault(key, dict(defaults))
    current.daily_action_status = lambda key: statuses.get(key, DailyActionStatus.NOT_STARTED)
    current.mark_daily_action = lambda key, value, **kwargs: statuses.__setitem__(key, value)

    def tap(target, *, before_input):
        before_input()
        return True

    current.actions.tap_resolved = MagicMock(side_effect=tap)
    current.emit = MagicMock()
    return current


def _entry(goal, **kwargs):
    return SimpleNamespace(found=True, target=SimpleNamespace(target_id=goal.target_id, evidence=None))


class AppSpecLayoutTest(unittest.TestCase):
    def test_baidu_audio_stops_before_business_tasks_when_account_is_logged_out(self):
        builder = create_baidu_audio_plugin().workflow
        context = SimpleNamespace(
            actions=SimpleNamespace(exists=MagicMock(return_value=True)),
            emit=MagicMock(),
        )

        outcome = check_login(context)

        self.assertIs(builder.insertions[0].step.handler, check_login)
        self.assertEqual(WorkflowStatus.FATAL, outcome.status)
        self.assertIn("账号未登录", outcome.message)
        context.emit.assert_called_once()

    def test_hema_home_tab_does_not_use_the_id_shared_by_every_bottom_tab(self):
        strategies = {
            locator.strategy_id
            for locator in hema_theater_spec().navigation.home_tab.locators
        }

        self.assertNotIn("首页底栏文字ID", strategies)
        self.assertIn("首页底栏文本", strategies)
        self.assertIn("首页底栏坐标", strategies)

    def test_hema_distinguishes_theater_home_from_the_immersive_player(self):
        spec = hema_theater_spec()

        self.assertEqual("河马剧场首页标记", spec.navigation.home_marker.target_id)
        self.assertEqual(
            ("河马剧场首页标记", "河马剧场首页标签"),
            tuple(marker.target_id for marker in spec.navigation.home_page.markers),
        )
        self.assertNotEqual(
            spec.navigation.home_marker.target_id,
            spec.video.feed_marker.target_id,
        )
        self.assertIn(
            "新版短剧播放Activity",
            {locator.strategy_id for locator in spec.video.feed_marker.locators},
        )

    def test_hema_content_navigation_enters_player_from_theater_home(self):
        spec = hema_theater_spec()
        base = MagicMock()
        base.spec = spec
        base.go_home.return_value = True
        actions = SimpleNamespace(
            exists=MagicMock(side_effect=(False, False, True)),
            tap_target=MagicMock(return_value=True),
        )
        context = SimpleNamespace(
            actions=actions,
            wait_for_page=MagicMock(),
            timing=SimpleNamespace(wait=MagicMock()),
            option=lambda _key, default: default,
        )
        content_task = (
            create_hema_theater_plugin()
            .workflow.tasks.content.__self__.handler.__self__
        )
        player_entry = content_task.navigation.player_entry
        navigation = HemaTheaterContentNavigation(
            base,
            player_entry,
            spec.video.feed_marker,
        )

        self.assertTrue(navigation.go_home(context, select_tab=True))
        base.go_home.assert_called_once_with(context, select_tab=True)
        actions.tap_target.assert_called_once_with(player_entry, timeout=2.0)
        context.wait_for_page.assert_called_once_with()

    def test_hema_content_navigation_delegates_player_popup_handling(self):
        spec = hema_theater_spec()
        base = MagicMock()
        base.spec = spec
        navigation = HemaTheaterContentNavigation(
            base,
            MagicMock(),
            spec.video.feed_marker,
        )
        context = MagicMock()
        popups = (MagicMock(),)
        observation = MagicMock()
        base.dismiss_popup_in.return_value = "河马播放器浮层"

        self.assertEqual(
            "河马播放器浮层",
            navigation.dismiss_popup_in(context, popups, observation),
        )
        navigation.emit_popup_dismissed(context, "河马播放器浮层")

        base.dismiss_popup_in.assert_called_once_with(context, popups, observation)
        base.emit_popup_dismissed.assert_called_once_with(context, "河马播放器浮层")

    def test_hema_recommendation_home_does_not_tap_player_entry_again(self):
        spec = hema_theater_spec()
        base = MagicMock(spec=NavigationController)
        base.spec = spec
        base.go_home.return_value = True
        actions = SimpleNamespace(exists=MagicMock(side_effect=(False, True)), tap_target=MagicMock())
        context = SimpleNamespace(actions=actions, option=lambda _key, default: default)
        navigation = HemaTheaterContentNavigation(base, MagicMock(), spec.video.feed_marker)

        self.assertTrue(navigation.go_home(context))

        base.go_home.assert_called_once_with(context, select_tab=True)
        actions.tap_target.assert_not_called()

    def test_hema_content_navigation_rechecks_slow_theater_home(self):
        spec = hema_theater_spec()
        base = MagicMock()
        base.spec = spec
        base.go_home.side_effect = (False, True)
        actions = SimpleNamespace(
            exists=MagicMock(side_effect=(False, True)),
            tap_target=MagicMock(return_value=True),
        )
        context = SimpleNamespace(
            actions=actions,
            wait_for_page=MagicMock(),
            timing=SimpleNamespace(wait=MagicMock()),
            option=lambda key, default: 7.0 if key == "theater_home_settle_seconds" else default,
        )
        player_entry = (
            create_hema_theater_plugin()
            .workflow.tasks.content.__self__.handler.__self__.navigation.player_entry
        )
        navigation = HemaTheaterContentNavigation(base, player_entry, spec.video.feed_marker)

        self.assertTrue(navigation.go_home(context, select_tab=True))
        self.assertEqual(2, base.go_home.call_count)
        context.timing.wait.assert_called_once_with(7.0)
        self.assertIn(
            "首个短剧卡片坐标",
            {locator.strategy_id for locator in player_entry.locators},
        )

    def test_douyin_home_requires_the_home_tab_instead_of_a_shared_container(self):
        strategies = {
            locator.strategy_id for locator in douyin_spec().navigation.home_marker.locators
        }

        self.assertIn("首页底栏文本", strategies)
        self.assertNotIn("首页视频容器ID", strategies)
        self.assertIn("首页底部OCR", strategies)

    def test_baidu_audio_keeps_first_launch_consent_manual(self):
        spec = baidu_audio_spec()
        self.assertEqual(
            {"关闭", r"[×Xx✕✖]", r"^[×Xx✕✖]$", None},
            {locator.query for popup in spec.navigation.launch_intercepts
             for locator in popup.close_target.locators},
        )
        self.assertIn(r"CollectionFlowActivity$", spec.navigation.home_page.activity_patterns)
        self.assertNotIn(
            "畅听主页面Activity",
            {locator.strategy_id for locator in spec.navigation.home_marker.locators},
        )
        self.assertIn("畅听主页面底栏OCR",
                      {locator.strategy_id for locator in spec.navigation.home_marker.locators})

    def test_baidu_audio_task_entry_uses_verified_bottom_bar(self):
        spec = baidu_audio_spec()

        self.assertFalse(any(item.kind is LocatorKind.COORDINATE for item in spec.navigation.task_entry.locators))
        self.assertIn("畅听领现金底栏OCR", {item.strategy_id for item in spec.navigation.task_entry.locators})
        self.assertFalse(any(item.query == "任务" for item in spec.navigation.task_entry.locators))

    def test_baidu_audio_does_not_repeat_failed_navigation_with_fixed_sleeps(self):
        task_page = MagicMock(return_value=True)
        task = BaiduAudioCheckInTask(baidu_audio_spec(), task_page)
        context = SimpleNamespace(
            timing=SimpleNamespace(wait=MagicMock()),
            daily_action_status=MagicMock(return_value=DailyActionStatus.NOT_STARTED),
        )

        with (
            patch.object(
                CheckInTask,
                "run",
                return_value=StepOutcome.skipped("首次被奖励弹窗遮挡"),
            ),
            patch.object(
                BaiduAudioCheckInTask,
                "_run_states",
                return_value=StepOutcome(
                    WorkflowStatus.ALREADY_DONE,
                    "页面显示今天已经签到",
                ),
            ) as run_states,
        ):
            outcome = task.run(context)

        self.assertEqual(WorkflowStatus.SKIPPED, outcome.status)
        task_page.assert_not_called()
        context.timing.wait.assert_not_called()
        run_states.assert_not_called()

    def test_baidu_audio_claims_coin_popup_video_as_an_explicit_task(self):
        plugin = create_baidu_audio_plugin()
        task = plugin.workflow.tasks.check_in.__self__
        navigator = task.go_task_page
        resolved = SimpleNamespace(target_id="金币弹窗", evidence="看视频再得100金币")
        actions = SimpleNamespace(
            resolve=MagicMock(
                return_value=SimpleNamespace(found=True, target=resolved),
            ),
            tap_resolved=MagicMock(return_value=True),
        )
        context = SimpleNamespace(
            actions=actions,
            daily_value=MagicMock(return_value=None),
            mark_daily=MagicMock(),
            timing=SimpleNamespace(operation_delay=MagicMock()),
            record_reward=MagicMock(),
        )
        _policy_context(context)

        with patch(
            "hym.runtime.ads.AdStateMachine.run",
            return_value=StepOutcome.success("广告完成"),
        ) as run_ad, patch.object(NavigationController, "go_task_page", return_value=True):
            claimed = navigator.claim_coin_reward_ad(context)

        self.assertEqual(WorkflowStatus.SUCCESS, claimed.status)
        actions.tap_resolved.assert_called_once()
        self.assertIs(resolved, actions.tap_resolved.call_args.args[0])
        context.mark_daily.assert_any_call("coin_reward_ad_attempted", True)
        run_ad.assert_called_once_with(context, plugin.spec.ad)
        context.record_reward.assert_called_once_with(
            "baidu_audio_coin_reward_ad",
            "百度畅听金币弹窗附加广告奖励已确认",
            workflow_id="daily",
            step_id="领取弹窗附加广告",
        )

    def test_baidu_audio_declares_one_per_round_ad_reward_entry(self):
        plugin = create_baidu_audio_plugin()

        self.assertIsNotNone(plugin.spec.ad)
        self.assertIsNotNone(plugin.spec.ad_entry)
        self.assertIsNotNone(plugin.workflow.tasks.ad_reward)
        self.assertIn(
            "畅听看广告赚钱文本",
            {locator.strategy_id for locator in plugin.spec.ad_entry.locators},
        )

    def test_baidu_audio_recognizes_left_check_in_state_and_pending_reward(self):
        spec = baidu_audio_spec()
        completed = spec.check_in.success_targets[-1]

        self.assertIn(
            "畅听明日签到任务标题OCR",
            {locator.strategy_id for locator in completed.locators},
        )
        self.assertIsNotNone(spec.duration_reward)
        self.assertEqual(
            "百度畅听版已成熟内容红包",
            spec.duration_reward.reward_target.target_id,
        )
        self.assertIsNotNone(spec.duration_reward.ad_target)

    def test_baidu_audio_recognizes_observed_ad_reward_and_exit_prompt(self):
        spec = baidu_audio_spec()

        self.assertIn(
            "畅听广告已领取金币OCR",
            {
                locator.strategy_id
                for marker in spec.ad.completion_markers
                for locator in marker.locators
            },
        )
        self.assertIn(
            "畅听再看一个广告OCR",
            {
                locator.strategy_id
                for marker in spec.ad.exit_prompt_markers
                for locator in marker.locators
            },
        )
        self.assertIn(
            "畅听残忍离开OCR",
            {
                locator.strategy_id
                for marker in spec.ad.exit_prompt_close_targets
                for locator in marker.locators
            },
        )

    def test_baidu_chest_claims_visible_boost_reward_after_first_ad(self):
        actions = SimpleNamespace(tap_target=MagicMock(return_value=True), exists=MagicMock(return_value=False),
                                  resolve=MagicMock(side_effect=_entry))
        context = SimpleNamespace(
            actions=actions,
            timing=SimpleNamespace(operation_delay=MagicMock()),
            record_reward=MagicMock(),
        )
        task = BaiduChestRewardTask(baidu_lite_spec(), MagicMock(return_value=True))
        _policy_context(context)

        with patch(
            "hym.runtime.ads.AdStateMachine.run",
            side_effect=(
                StepOutcome.success("首段广告完成"),
                StepOutcome.success("翻倍广告完成"),
            ),
        ) as run_ad:
            outcome = task.run(context)

        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        self.assertEqual("百度任务页宝箱及翻倍特权领取完成", outcome.message)
        self.assertEqual(2, run_ad.call_count)
        self.assertEqual(
            "百度极速版翻倍特权广告",
            actions.tap_resolved.call_args_list[-1].args[0].target_id,
        )
        context.record_reward.assert_called_once_with(
            "baidu_chest_boost",
            "百度任务页宝箱翻倍特权已确认",
            workflow_id="daily",
            step_id="领取任务页宝箱",
        )

    def test_baidu_chest_reports_partial_when_ad_exit_fails(self):
        actions = SimpleNamespace(tap_target=MagicMock(return_value=True), resolve=MagicMock(side_effect=_entry),
                                  exists=MagicMock(return_value=False))
        context = SimpleNamespace(
            actions=actions,
            timing=SimpleNamespace(operation_delay=MagicMock()),
            record_reward=MagicMock(),
        )
        task = BaiduChestRewardTask(baidu_lite_spec(), MagicMock(return_value=True))
        _policy_context(context)

        with patch(
            "hym.runtime.ads.AdStateMachine.run",
            return_value=StepOutcome.failure("广告退出失败"),
        ):
            outcome = task.run(context)

        self.assertEqual(WorkflowStatus.PARTIAL, outcome.status)
        self.assertIn("退出或到账状态未完全确认", outcome.message)
        self.assertEqual("广告退出失败", outcome.outputs["ad_message"])

    def test_baidu_pending_reward_distinguishes_navigation_failure_from_missing_observation(self):
        for ready, expected in (
            (False, WorkflowStatus.RETRYABLE_FAILURE),
            (True, WorkflowStatus.NO_PROGRESS),
        ):
            with self.subTest(ready=ready):
                navigator = MagicMock(return_value=ready)
                navigator.navigation.spec = baidu_lite_spec()
                actions = SimpleNamespace(
                    observe_for=MagicMock(return_value=None), tap_resolved=MagicMock(), press=MagicMock(),
                )
                context = SimpleNamespace(
                    actions=actions, option=lambda key, default: default,
                    timing=SimpleNamespace(operation_delay=MagicMock()),
                )

                outcome = BaiduPendingRewardTask(navigator).run(context)

                self.assertEqual(expected, outcome.status)
                if ready:
                    self.assertEqual("observation_unavailable", outcome.outputs["reason_code"])
                actions.tap_resolved.assert_not_called()
                actions.press.assert_not_called()
                navigator.assert_called_once()

    def test_baidu_lite_closes_observed_post_ad_reward_popup(self):
        spec = baidu_lite_spec()

        self.assertIn(
            "百度广告看视频再得OCR",
            {
                locator.strategy_id
                for marker in spec.ad.exit_prompt_markers
                for locator in marker.locators
            },
        )
        self.assertEqual(
            "百度极速版广告残忍离开",
            spec.ad.exit_prompt_close_targets[0].target_id,
        )
        self.assertEqual(
            "百度极速版广告关闭坐标兜底",
            spec.ad.final_close_targets[-1].target_id,
        )
        self.assertEqual(60.0, spec.ad.completion_wait_seconds)
        self.assertIs(AdExitStrategy.CLOSE_FIRST, spec.ad.exit_strategy)

    def test_hema_duration_reward_declares_optional_video_reward(self):
        spec = hema_theater_spec()

        self.assertIsNotNone(spec.ad)
        self.assertIsNotNone(spec.duration_reward)
        self.assertIsNotNone(spec.duration_reward.ad_target)
        self.assertEqual(
            "河马剧场宝箱附加广告奖励",
            spec.duration_reward.ad_target.target_id,
        )
        self.assertNotIn(
            LocatorKind.UI_ID,
            {locator.kind for locator in spec.duration_reward.reward_target.locators},
        )
        self.assertIn(
            "宝箱领取OCR",
            {locator.strategy_id for locator in spec.duration_reward.reward_target.locators},
        )
        self.assertEqual(60.0, spec.ad.completion_wait_seconds)
        self.assertIs(AdExitStrategy.CLOSE_FIRST, spec.ad.exit_strategy)

    def test_hema_check_in_does_not_treat_generic_completed_copy_as_success(self):
        spec = hema_theater_spec()
        action_locators = {
            locator.strategy_id
            for stage in spec.check_in.stages
            for action in stage.action_targets
            for locator in action.locators
        }
        passive_locators = {
            locator.strategy_id
            for marker in spec.check_in.passive_success_targets
            for locator in marker.locators
        }

        self.assertIn("河马去签到OCR", action_locators)
        self.assertIn("河马签到完成状态OCR", passive_locators)
        self.assertNotIn("签到已完成OCR", passive_locators)

    def test_hongguo_sign_in_declares_submission_and_result_panel_separately(self):
        spec = hongguo_comic_spec()
        commit = next(stage for stage in spec.check_in.stages if stage.commit_action)
        panel = next(stage for stage in spec.check_in.stages if not stage.commit_action)
        self.assertEqual("领取签到金币", commit.stage_id)
        self.assertTrue(panel.reopen_for_confirmation)
        self.assertNotIn(spec.navigation.task_marker, spec.check_in.success_targets)

    def test_each_app_owns_an_independent_business_spec(self):
        factories = (
            (kuaishou_spec, "hym.apps.app_specs.kuaishou"),
            (douyin_spec, "hym.apps.app_specs.douyin"),
            (qutoutiao_spec, "hym.apps.app_specs.qutoutiao"),
            (ximalaya_spec, "hym.apps.app_specs.ximalaya"),
            (fanqie_novel_spec, "hym.apps.app_specs.fanqie_novel"),
            (toutiao_lite_spec, "hym.apps.app_specs.toutiao_lite"),
            (fanqie_audio_spec, "hym.apps.app_specs.fanqie_audio"),
            (baidu_lite_spec, "hym.apps.app_specs.baidu_lite"),
            (baidu_audio_spec, "hym.apps.app_specs.baidu_audio"),
            (wukong_browser_spec, "hym.apps.app_specs.wukong_browser"),
            (hema_theater_spec, "hym.apps.app_specs.hema_theater"),
            (xifan_theater_spec, "hym.apps.app_specs.xifan_theater"),
            (hongguo_short_drama_spec, "hym.apps.app_specs.hongguo_short_drama"),
            (huolong_comic_spec, "hym.apps.app_specs.huolong_comic"),
            (hongguo_comic_spec, "hym.apps.app_specs.hongguo_comic"),
        )

        for factory, module_name in factories:
            with self.subTest(module=module_name):
                self.assertEqual(factory.__module__, module_name)
                module_doc = importlib.import_module(module_name).__doc__ or ""
                self.assertIn("每日流程", module_doc)
                self.assertIn("任务", module_doc)
                self.assertIn("标记", module_doc)

    def test_legacy_catalog_reexports_the_independent_specs(self):
        self.assertIs(catalog.kuaishou_spec, kuaishou_spec)
        self.assertIs(catalog.douyin_spec, douyin_spec)
        self.assertIs(catalog.qutoutiao_spec, qutoutiao_spec)
        self.assertIs(catalog.ximalaya_spec, ximalaya_spec)
        self.assertIs(catalog.fanqie_novel_spec, fanqie_novel_spec)
        self.assertIs(catalog.toutiao_lite_spec, toutiao_lite_spec)
        self.assertIs(catalog.fanqie_audio_spec, fanqie_audio_spec)
        self.assertIs(catalog.baidu_lite_spec, baidu_lite_spec)
        self.assertIs(catalog.baidu_audio_spec, baidu_audio_spec)
        self.assertIs(catalog.wukong_browser_spec, wukong_browser_spec)
        self.assertIs(catalog.hema_theater_spec, hema_theater_spec)
        self.assertIs(catalog.xifan_theater_spec, xifan_theater_spec)
        self.assertIs(catalog.hongguo_short_drama_spec, hongguo_short_drama_spec)
        self.assertIs(catalog.huolong_comic_spec, huolong_comic_spec)
        self.assertIs(catalog.hongguo_comic_spec, hongguo_comic_spec)

    def test_each_app_owns_its_plugin_factory(self):
        factories = (
            (create_kuaishou_plugin, "kuaishou"),
            (create_douyin_plugin, "douyin"),
            (create_qutoutiao_plugin, "qutoutiao"),
            (create_ximalaya_plugin, "ximalaya"),
            (create_fanqie_novel_plugin, "fanqie_novel"),
            (create_toutiao_lite_plugin, "toutiao_lite"),
            (create_fanqie_audio_plugin, "fanqie_audio"),
            (create_baidu_lite_plugin, "baidu_lite"),
            (create_wukong_browser_plugin, "wukong_browser"),
            (create_hema_theater_plugin, "hema_theater"),
            (create_xifan_theater_plugin, "xifan_theater"),
            (create_hongguo_short_drama_plugin, "hongguo_short_drama"),
            (create_huolong_comic_plugin, "huolong_comic"),
            (create_baidu_audio_plugin, "baidu_audio"),
            (create_hongguo_comic_plugin, "hongguo_comic"),
        )

        for factory, app_id in factories:
            with self.subTest(app_id=app_id):
                plugin = factory()
                self.assertEqual(plugin.app_id, app_id)
                self.assertIs(type(plugin), ComposedAppPlugin)

    def test_app_specific_steps_can_be_added_without_changing_common_scheduler(self):
        def extra_steps(context):
            return (
                StepDefinition(
                    "应用独有任务",
                    "应用独有任务",
                    lambda _: StepOutcome.success("完成"),
                ),
            )

        plugin = create_daily_plugin(ximalaya_spec(), extra_steps=extra_steps)
        context = SimpleNamespace(option=lambda key, default: default)
        step_ids = [step.step_id for step in plugin.build_workflow(context).steps]

        self.assertEqual(
            ["启动应用", "处理启动弹窗", "浏览内容", "应用独有任务"],
            step_ids,
        )

    def test_completely_different_app_can_supply_its_own_workflow(self):
        class CustomWorkflow:
            def build(self, context):
                return WorkflowDefinition(
                    "custom",
                    "自定义流程",
                    (
                        StepDefinition(
                            "独立步骤",
                            "独立步骤",
                            lambda _: StepOutcome.success("完成"),
                        ),
                    ),
                )

        spec_without_content = replace(ximalaya_spec(), content=None)
        plugin = create_custom_plugin(spec_without_content, CustomWorkflow())

        self.assertEqual("", plugin.spec.content_kind)
        self.assertEqual(
            ["独立步骤"],
            [step.step_id for step in plugin.build_workflow(object()).steps],
        )

    def test_app_can_replace_or_remove_individual_tasks_without_inheritance(self):
        spec = ximalaya_spec()
        navigation = NavigationController(spec)
        tasks = create_daily_task_set(spec, navigation=navigation)
        tasks = replace(
            tasks,
            content=None,
            check_in=lambda _: StepOutcome.success("自定义签到完成"),
        )
        plugin = create_daily_plugin(spec, navigation=navigation, tasks=tasks)
        context = SimpleNamespace(
            option=lambda key, default: default,
            random=SimpleNamespace(random=lambda: 0.0, randint=lambda start, end: start),
        )

        self.assertEqual(
            ["启动应用", "处理启动弹窗", "每日签到"],
            [step.step_id for step in plugin.build_workflow(context).steps],
        )

    def test_ximalaya_stops_app_after_audio_task(self):
        stopped = []
        context = SimpleNamespace(
            option=lambda key, default: default,
            session=SimpleNamespace(
                stop_app=lambda app: stopped.append(app) or ActionResult.success("stop_app")
            ),
        )
        steps = create_ximalaya_plugin().build_workflow(context).steps

        self.assertEqual("浏览内容", steps[-2].step_id)
        self.assertEqual("停止应用", steps[-1].step_id)
        outcome = steps[-1].handler(context)
        self.assertEqual("success", outcome.status.value)
        self.assertEqual("ximalaya", stopped[0].app_id)

    def test_default_specs_have_globally_unique_target_ids(self):
        self.assertEqual(
            (
                "kuaishou",
                "douyin",
                "qutoutiao",
                "ximalaya",
                "fanqie_novel",
                "toutiao_lite",
                "fanqie_audio",
                "baidu_lite",
                "wukong_browser",
                "hema_theater",
                "xifan_theater",
                "hongguo_short_drama",
                "huolong_comic",
                "baidu_audio",
                "hongguo_comic",
            ),
            create_default_registry().app_ids(),
        )

    def test_baidu_apps_declare_the_same_shared_reward_wallet(self):
        self.assertEqual(
            "baidu_rewards",
            baidu_lite_spec().identity.metadata["shared_wallet_key"],
        )
        self.assertEqual(
            "baidu_rewards",
            baidu_audio_spec().identity.metadata["shared_wallet_key"],
        )

    def test_huolong_check_in_opens_then_claims_the_daily_envelope(self):
        check_in = huolong_comic_spec().check_in

        self.assertIsNotNone(check_in)
        self.assertEqual(
            ["打开七日签到红包", "领取今日签到金币"],
            [stage.stage_id for stage in check_in.stages],
        )
        self.assertFalse(check_in.stages[0].commit_action)
        self.assertTrue(check_in.stages[1].commit_action)

    def test_immersive_drama_feeds_keep_activity_as_a_hidden_controls_fallback(self):
        specs = (
            hongguo_short_drama_spec(),
            hongguo_comic_spec(),
            huolong_comic_spec(),
        )

        for spec in specs:
            with self.subTest(app_id=spec.identity.app_id):
                self.assertTrue(
                    any(
                        locator.kind is LocatorKind.ACTIVITY
                        for locator in spec.video.feed_marker.locators
                    )
                )
                self.assertTrue(spec.navigation.reselect_home_tab)

        self.assertEqual(2, huolong_comic_spec().navigation.home_page.minimum_markers)
        for spec in (hongguo_short_drama_spec(), hongguo_comic_spec()):
            self.assertEqual(
                (r"MainFragmentActivity$",),
                spec.navigation.home_page.activity_patterns,
            )
            activity_queries = {
                locator.query
                for locator in spec.video.feed_marker.locators
                if locator.kind is LocatorKind.ACTIVITY
            }
            self.assertEqual(
                {r"ShortSeriesActivity$"},
                activity_queries,
            )

    def test_hongguo_variants_run_sign_in_before_content(self):
        context = SimpleNamespace(
            option=lambda key, default: default,
            random=SimpleNamespace(random=lambda: 0.0, randint=lambda start, end: start),
        )

        for create_plugin in (create_hongguo_short_drama_plugin, create_hongguo_comic_plugin):
            with self.subTest(app_id=create_plugin().app_id):
                step_ids = [
                    step.step_id
                    for step in create_plugin().build_workflow(context).steps
                ]
                self.assertLess(step_ids.index("每日签到"), step_ids.index("浏览内容"))
                self.assertIn("领取天天金币", step_ids)

    def test_hongguo_variants_dismiss_referral_popup_before_task_actions(self):
        for spec in (hongguo_short_drama_spec(), hongguo_comic_spec()):
            with self.subTest(app_id=spec.identity.app_id):
                popup = spec.navigation.home_intercepts[0]
                self.assertIn("推荐官弹窗", popup.marker.target_id)
                self.assertIn("推荐官弹窗关闭", popup.close_target.target_id)
                self.assertTrue(
                    any(locator.query == "查看权益" for locator in popup.marker.locators)
                )

    def test_hongguo_task_page_accepts_current_reward_page_markers(self):
        for spec in (hongguo_short_drama_spec(), hongguo_comic_spec()):
            with self.subTest(app_id=spec.identity.app_id):
                queries = {locator.query for locator in spec.navigation.task_marker.locators}
                self.assertIn("新人福利", queries)
                self.assertIn(
                    r"连续看短剧福利|看短剧得福利|[1-9]\d*金币待领取",
                    queries,
                )

    def test_douyin_daily_coin_entry_and_header_balances_match_current_layout(self):
        spec = douyin_spec()
        first_stage = next(
            stage for stage in spec.check_in.stages if stage.stage_id == "打开钱包签到页"
        )
        state_queries = {
            locator.query
            for marker in first_stage.state_markers
            for locator in marker.locators
        }
        action_queries = {
            locator.query
            for action in first_stage.action_targets
            for locator in action.locators
        }

        self.assertIn("天天领金币", state_queries)
        self.assertIn("天天领金币", action_queries)
        self.assertNotIn("去领取", action_queries)
        self.assertEqual(
            Rect(0.06, 0.14, 0.38, 0.21),
            spec.balance.assets[0].target.locators[1].region,
        )
        self.assertEqual(
            Rect(0.42, 0.14, 0.72, 0.21),
            spec.balance.assets[1].target.locators[1].region,
        )
        self.assertEqual(
            ["顶部金币数字文本", "顶部金币数字OCR"],
            [locator.strategy_id for locator in spec.balance.assets[0].target.locators],
        )

    def test_fanqie_audio_stops_after_single_balance_and_withdrawal_steps(self):
        context = SimpleNamespace(
            option=lambda key, default: default,
            random=SimpleNamespace(random=lambda: 0.0, randint=lambda start, end: start),
        )

        steps = create_fanqie_audio_plugin().build_workflow(context).steps

        self.assertEqual(1, sum(step.step_id == "记录余额" for step in steps))
        self.assertEqual("记录余额", steps[-3].step_id)
        self.assertEqual("更新提现信息", steps[-2].step_id)
        self.assertEqual("停止应用", steps[-1].step_id)

    def test_baidu_lite_ad_entry_prefers_current_action_button(self):
        spec = baidu_lite_spec()

        self.assertEqual(
            ["广告去完成按钮文本", "广告去完成按钮OCR"],
            [locator.strategy_id for locator in spec.ad_entry.locators[:2]],
        )
        self.assertEqual(
            Rect(0.65, 0.47, 0.98, 0.67),
            spec.ad_entry.locators[0].region,
        )
        self.assertIn(
            "百度极速版主页面底栏",
            {target.target_id for target in spec.ad.exit_targets},
        )

    def test_baidu_audio_clears_campaigns_before_accepting_task_page(self):
        plugin = create_baidu_audio_plugin()
        task_page = plugin.workflow.tasks.check_in.__self__.go_task_page

        self.assertIsInstance(task_page, BaiduAudioTaskPageNavigator)
        self.assertIn(
            "百度畅听版瓜分金币弹窗",
            {popup.marker.target_id for popup in task_page.base.popups},
        )
        self.assertIn(
            "百度畅听版金币到账弹窗",
            {popup.marker.target_id for popup in task_page.base.popups},
        )
        self.assertIn(
            "百度畅听版开宝箱奖励选择弹窗",
            {popup.marker.target_id for popup in task_page.base.popups},
        )

    def test_fanqie_audio_uses_limited_bonus_task_page_navigator(self):
        plugin = create_fanqie_audio_plugin()
        task_page = plugin.workflow.tasks.check_in.__self__.go_task_page

        self.assertIsInstance(task_page, FanqieAudioTaskPageNavigator)
        self.assertNotIn(
            "恭喜获得文本",
            {
                locator.strategy_id
                for popup in task_page.base.popups
                for locator in (() if popup.marker is None else popup.marker.locators)
            },
        )

    def test_toutiao_claims_direct_sign_in_before_accepting_task_page(self):
        spec = toutiao_lite_spec()
        plugin = create_toutiao_lite_plugin()
        check_in_task = plugin.workflow.tasks.check_in.__self__
        task_page = check_in_task.go_task_page

        self.assertIsNotNone(spec.check_in)
        self.assertIn(
            "头条极速版七天签到弹窗",
            {popup.marker.target_id for popup in task_page.popups},
        )
        self.assertEqual(
            "头条极速版签到直接领取",
            task_page.popups[0].close_target.target_id,
        )

    def test_baidu_direct_sign_in_is_a_confirmed_check_in_stage(self):
        spec = baidu_lite_spec()
        plugin = create_baidu_lite_plugin()
        task_page = plugin.workflow.tasks.check_in.__self__.go_task_page.task_page

        self.assertIn(
            "直接领取签到奖励",
            {stage.stage_id for stage in spec.check_in.stages},
        )
        self.assertNotIn(
            "今日签到奖励文本",
            {
                locator.strategy_id
                for target in spec.check_in.success_targets
                for locator in target.locators
            },
        )
        self.assertNotIn(
            "百度极速版签到奖励弹窗",
            {popup.marker.target_id for popup in task_page.popups},
        )
        self.assertIn(
            "百度极速版连续打卡挑战弹窗",
            {popup.marker.target_id for popup in task_page.popups},
        )
        self.assertIn(
            "新版签到结果弹窗OCR",
            {
                locator.strategy_id
                for target in spec.check_in.success_targets
                for locator in target.locators
            },
        )
        self.assertIn(
            "新版签到结果确认文本",
            {locator.strategy_id for locator in spec.check_in.close_target.locators},
        )

    def test_xifan_direct_rewards_respect_per_round_claim_limit(self):
        actions = SimpleNamespace(
            match_page=MagicMock(return_value=SimpleNamespace(matched=True)),
            tap_target=MagicMock(return_value=True),
            press=MagicMock(return_value=True),
            swipe_up=MagicMock(return_value=True),
        )
        context = SimpleNamespace(
            actions=actions,
            timing=SimpleNamespace(operation_delay=lambda: None),
            sample_count=MagicMock(return_value=1),
        )

        navigation = MagicMock(spec=NavigationController)
        navigation.spec = xifan_theater_spec()
        outcome = XifanDirectRewardTask(navigation).run(context)

        navigation.go_task_page.assert_not_called()
        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        self.assertEqual("unconfirmed", outcome.outputs["reward_state"])
        self.assertEqual(1, actions.tap_target.call_count)
        context.sample_count.assert_called_once_with(
            "direct_reward_claim_count",
            1,
            2,
            default_center=1.4,
            default_stddev=0.3,
        )

    def test_xifan_direct_rewards_require_welfare_page_when_selected_alone(self):
        for reached in (True, False):
            with self.subTest(reached=reached):
                context = MagicMock()
                context.sample_count.return_value = 2
                context.actions.match_page.return_value.matched = False
                context.actions.tap_target.return_value = False
                navigation = MagicMock(spec=NavigationController)
                navigation.spec = xifan_theater_spec()
                navigation.go_task_page.return_value = reached
                outcome = XifanDirectRewardTask(navigation).run(context)
                navigation.go_task_page.assert_called_with(context)
                if reached:
                    self.assertEqual(WorkflowStatus.SKIPPED, outcome.status)
                    context.actions.swipe_up.assert_called_once()
                else:
                    self.assertEqual(WorkflowStatus.RETRYABLE_FAILURE, outcome.status)
                    context.actions.tap_target.assert_not_called()
                    context.actions.swipe_up.assert_not_called()

    def test_xifan_check_in_uses_delayed_home_popup_without_zero_day_success(self):
        spec = xifan_theater_spec()
        plugin = create_xifan_theater_plugin()

        self.assertEqual(
            "XifanCheckInTask",
            plugin.workflow.tasks.check_in.__self__.__class__.__name__,
        )
        action_strategies = {
            locator.strategy_id
            for locator in spec.check_in.stages[0].action_targets[0].locators
        }
        self.assertIn("立即签到领金币OCR", action_strategies)
        success_queries = {
            locator.query
            for target in spec.check_in.success_targets
            for locator in target.locators
        }
        self.assertNotIn("已签", success_queries)
        self.assertNotIn(r"已签[1-9]\d*/7天", success_queries)
        self.assertIn("今日已签到|明日签到可领", success_queries)

    def test_wukong_task_entry_uses_bottom_bar_instead_of_video_overlay(self):
        spec = wukong_browser_spec()
        navigation = spec.navigation
        home_strategies = {item.strategy_id for item in navigation.home_tab.locators}
        task_strategies = {item.strategy_id for item in navigation.task_entry.locators}

        self.assertNotIn("底栏赚钱入口坐标", home_strategies)
        self.assertIn("底栏赚钱入口坐标", task_strategies)
        self.assertTrue(navigation.reselect_home_tab)
        self.assertFalse(navigation.select_home_tab_before_task)
        self.assertEqual("wukong_browser.main", navigation.home_page.page_id)
        balance_locator = spec.balance.assets[0].target.locators[0]
        self.assertEqual(r"金币\s*\d+(?:\.\d+)?", balance_locator.query)
        self.assertEqual(Rect(0.03, 0.05, 0.24, 0.11), balance_locator.region)
        self.assertEqual(50.0, spec.ad.completion_wait_seconds)
        self.assertEqual((1, 1), (spec.ad.extra_rounds_min, spec.ad.extra_rounds_max))
        self.assertEqual(
            "悟空浏览器追加金币继续",
            spec.ad.exit_prompt_continue_targets[0].target_id,
        )
        plugin = create_wukong_browser_plugin()
        workflow = plugin.build_workflow(
            SimpleNamespace(
                option=lambda key, default: default,
                random=SimpleNamespace(random=lambda: 0.0),
            )
        )
        self.assertIn("领取累计金币", [step.step_id for step in workflow.steps])

    def test_wukong_direct_receipt_and_ad_are_confirmed_independently(self):
        for receipt in (False, True):
            for ad in (WorkflowStatus.SUCCESS, WorkflowStatus.PARTIAL, WorkflowStatus.RETRYABLE_FAILURE):
                with self.subTest(receipt=receipt, ad=ad):
                    actions = MagicMock()
                    actions.resolve.side_effect = _entry
                    actions.match_page.return_value.matched = True
                    actions.wait_until.side_effect = lambda goals, evaluate, **kw: evaluate(object())
                    actions.resolve_in.side_effect = lambda goal, current: SimpleNamespace(
                        found=receipt and goal.target_id == "悟空浏览器累计金币回执",
                    )
                    context = _policy_context(SimpleNamespace(
                        actions=actions, timing=SimpleNamespace(operation_delay=lambda: None),
                        record_reward=MagicMock(), sample_seconds=MagicMock(return_value=7),
                    ))
                    task = WukongAccumulatedRewardTask(wukong_browser_spec(), lambda _: True)
                    with patch("hym.runtime.ads.AdStateMachine.run", return_value=StepOutcome(ad)):
                        outcome = task.run(context)
                        if not receipt or ad is not WorkflowStatus.SUCCESS:
                            self.assertEqual(WorkflowStatus.NO_PROGRESS, task.run(context).status)
                            actions.tap_resolved.assert_called_once()
                    rewards = [call.args[0] for call in context.record_reward.call_args_list]
                    self.assertEqual(receipt, "wukong_accumulated_coin" in rewards)
                    self.assertEqual(ad is WorkflowStatus.SUCCESS, "wukong_accumulated_ad" in rewards)
                    self.assertEqual(ad is WorkflowStatus.SUCCESS, outcome.outputs["additional_ad_completed"])
                    self.assertEqual("confirmed" if receipt and ad is WorkflowStatus.SUCCESS else "unconfirmed",
                                     outcome.outputs["reward_state"])
                    self.assertEqual(receipt and ad is WorkflowStatus.SUCCESS,
                                     outcome.status is WorkflowStatus.SUCCESS)

    def test_fanqie_unknown_chest_popup_is_closed_and_skipped(self):
        actions = SimpleNamespace(
            exists=MagicMock(return_value=False),
            tap_target=MagicMock(return_value=True),
            resolve=MagicMock(return_value=SimpleNamespace(found=False)),
            resolve_many=MagicMock(return_value=None),
            press=MagicMock(return_value=True),
        )
        context = SimpleNamespace(
            actions=actions,
            timing=SimpleNamespace(operation_delay=lambda: None),
        )
        task = FanqieNovelChestRewardTask(fanqie_novel_spec(), lambda _: True)
        _policy_context(context)

        outcome = task.run(context)

        self.assertEqual(WorkflowStatus.SKIPPED, outcome.status)
        actions.press.assert_called_once()

    def test_baidu_task_entry_does_not_reselect_video_tab(self):
        spec = baidu_lite_spec()
        navigation = spec.navigation

        self.assertFalse(navigation.select_home_tab_before_task)
        self.assertEqual(4, navigation.task_recovery_back_attempts)
        self.assertEqual("baidu_lite.main", navigation.home_page.page_id)
        self.assertEqual(
            ("打开签到面板", "领取今日奖励", "直接领取签到奖励"),
            tuple(stage.stage_id for stage in spec.check_in.stages),
        )
        self.assertFalse(spec.check_in.stages[0].commit_action)
        self.assertTrue(spec.check_in.stages[1].commit_action)
        self.assertTrue(
            any(
                locator.query == "明日签到"
                for locator in spec.check_in.success_targets[0].locators
            )
        )
        self.assertIn(
            "每日福利OCR",
            {locator.strategy_id for locator in navigation.task_marker.locators},
        )

    def test_baidu_video_page_supports_canvas_short_drama_markers(self):
        spec = baidu_lite_spec()

        self.assertIn(
            "沉浸视频页OCR",
            {locator.strategy_id for locator in spec.video.feed_marker.locators},
        )
        self.assertIn(
            "百度选集OCR",
            {locator.strategy_id for locator in spec.video.long_markers[0].locators},
        )
        self.assertIn(
            "百度极速版广告奖励阶段结束",
            {target.target_id for target in spec.ad.exit_targets},
        )

    def test_new_theater_apps_use_distinct_welfare_navigation(self):
        hema = hema_theater_spec().navigation
        xifan = xifan_theater_spec().navigation

        self.assertEqual("com.dz.hmjc:id/iv_welfare_bottom", hema.task_entry.locators[0].query)
        self.assertEqual(
            "com.kwai.theater:id/welfare_pendant_bottom_text",
            xifan.task_entry.locators[0].query,
        )
        self.assertFalse(hema.select_home_tab_before_task)
        self.assertFalse(xifan.select_home_tab_before_task)
        self.assertEqual(2, hema.home_page.minimum_markers)
        self.assertEqual(
            ("河马剧场首页标记", "河马剧场首页标签"),
            tuple(marker.target_id for marker in hema.home_page.markers),
        )
        self.assertEqual(
            (
                "河马剧场广告退出确认",
                "河马广告已经获得奖励页头",
                "河马广告京东登录落地页",
                "河马竖屏SDK干扰广告",
                "河马剧场青少年模式弹层",
                "河马剧场待领取奖励弹层",
                "河马剧场广告限时福利遮挡",
                "河马剧场广告更快拿奖遮挡",
                "河马剧场十秒更快拿奖遮挡",
                "河马内容翻倍任务推广",
            ),
            tuple(item.marker.target_id for item in hema.home_intercepts),
        )

    def test_xifan_check_in_avoids_the_floating_chest(self):
        action = xifan_theater_spec().check_in.stages[0].action_targets[0]

        self.assertEqual("可领取", action.locators[0].query)
        self.assertGreater(action.locators[0].region.left, 0.2)
        self.assertLess(action.locators[0].region.top, 0.3)

    def test_xifan_supports_current_welfare_pendant_and_check_in_card(self):
        spec = xifan_theater_spec()

        self.assertIn(
            "福利悬浮挂件坐标",
            {locator.strategy_id for locator in spec.navigation.task_entry.locators},
        )
        self.assertIn(
            "每日看剧赚钱标题",
            {locator.strategy_id for locator in spec.navigation.task_marker.locators},
        )
        self.assertIn(
            "福利中心标题OCR",
            {locator.strategy_id for locator in spec.navigation.task_marker.locators},
        )
        self.assertEqual((), spec.navigation.task_page.activity_patterns)

    def test_kuaishou_home_rejects_pages_that_only_keep_bottom_bar(self):
        spec = kuaishou_spec()
        home_page = spec.navigation.home_page

        self.assertIsNotNone(home_page)
        self.assertEqual(2, home_page.minimum_markers)
        self.assertEqual(
            ("快手首页标记", "快手首页标签"),
            tuple(marker.target_id for marker in home_page.markers),
        )

    def test_kuaishou_ad_entry_prefers_the_action_button(self):
        spec = kuaishou_spec()

        self.assertEqual("广告福利按钮文本", spec.ad_entry.locators[0].strategy_id)
        self.assertEqual("领福利", spec.ad_entry.locators[0].query)
        self.assertEqual(
            {"领福利"},
            {locator.query for locator in spec.ad_entry.locators},
        )

    def test_fanqie_novel_does_not_treat_generic_claim_as_ad_entry(self):
        spec = fanqie_novel_spec()

        self.assertEqual(1, len(spec.ad_entry.locators))
        self.assertEqual(
            "看视频赚金币",
            spec.ad_entry.locators[0].options["contains_text"],
        )

    def test_reward_ad_coordinate_fallbacks_are_not_used_in_main_loop(self):
        specs = (
            baidu_lite_spec(),
            baidu_audio_spec(),
            fanqie_novel_spec(),
            hema_theater_spec(),
        )

        for spec in specs:
            with self.subTest(app_id=spec.identity.app_id):
                self.assertFalse(
                    any(
                        locator.kind is LocatorKind.COORDINATE
                        for close_target in spec.ad.close_targets
                        for locator in close_target.locators
                    )
                )
                self.assertTrue(
                    any(
                        locator.kind is LocatorKind.COORDINATE
                        for close_target in spec.ad.final_close_targets
                        for locator in close_target.locators
                    )
                )

    def test_fanqie_balance_requires_real_balance_page_and_uses_value_regions(self):
        spec = fanqie_novel_spec()

        self.assertEqual("番茄小说余额页标记", spec.balance.page_marker.target_id)
        self.assertEqual(
            Rect(0.06, 0.15, 0.27, 0.21),
            spec.balance.assets[0].target.locators[0].region,
        )
        self.assertEqual(
            Rect(0.35, 0.15, 0.61, 0.21),
            spec.balance.assets[1].target.locators[0].region,
        )

    def test_fanqie_novel_withdrawal_requires_yuan_amount(self):
        spec = fanqie_novel_spec()

        self.assertIsNotNone(spec.withdrawal)
        self.assertEqual(
            r"(?:可提现|现金|余额)?\s*[¥￥]?\s*(\d[\d,]*(?:\.\d+)?)\s*元",
            spec.withdrawal.available_amount_pattern,
        )

    def test_fanqie_novel_recognizes_canvas_check_in_and_claims_video_bonus(self):
        spec = fanqie_novel_spec()

        self.assertIn(
            "签到完成状态OCR",
            {
                locator.strategy_id
                for locator in spec.check_in.success_targets[0].locators
            },
        )
        watch_stage = next(stage for stage in spec.check_in.stages if stage.stage_id == "观看视频完成签到")
        self.assertTrue(watch_stage.ad_after_action)
        self.assertIn(
            "看视频签到OCR",
            {
                locator.strategy_id
                for locator in watch_stage.action_targets[0].locators
            },
        )
        self.assertIn(
            "广告领取成功OCR",
            {locator.strategy_id for locator in spec.ad.completion_markers[0].locators},
        )
        self.assertEqual(50.0, spec.ad.completion_wait_seconds)
        self.assertEqual("番茄小说激励广告Activity", spec.ad.start_markers[0].target_id)
        self.assertEqual("番茄小说继续领取广告奖励", spec.ad.exit_prompt_continue_targets[0].target_id)

    def test_fanqie_novel_treats_audio_player_as_reading_without_page_swipes(self):
        spec = fanqie_novel_spec()
        activity_patterns = {
            locator.query
            for locator in spec.news.detail_marker.locators
            if locator.kind is LocatorKind.ACTIVITY
        }
        self.assertIn(
            r"component\.audio\.impl\.ui\.page\.AudioPlayActivity$",
            activity_patterns,
        )

        progress = {}
        actions = SimpleNamespace(
            tap_target=MagicMock(return_value=True),
            exists=MagicMock(side_effect=(False, True, True)),
            press=MagicMock(return_value=True),
        )
        context = SimpleNamespace(
            actions=actions,
            timing=SimpleNamespace(
                operation_delay=MagicMock(),
                clock=FakeClock(),
                swipe_duration=MagicMock(return_value=0.3),
            ),
            session=SimpleNamespace(swipe=MagicMock()),
            step_progress=MagicMock(return_value=progress),
            sample_count=MagicMock(return_value=2),
            sample_seconds=MagicMock(return_value=1.0),
            reach_safe_point=MagicMock(),
            clear_step_progress=MagicMock(),
        )
        navigation = SimpleNamespace(go_home=MagicMock(return_value=True))
        context.option = lambda key, default: default

        outcome = FanqieNovelContentTask(spec, navigation).run(context)

        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        self.assertEqual("真人讲书收听完成", outcome.message)
        context.session.swipe.assert_not_called()

    def test_fanqie_novel_task_page_accepts_blocking_video_bonus(self):
        spec = fanqie_novel_spec()

        self.assertIn(
            "加倍视频奖励文本",
            {locator.strategy_id for locator in spec.navigation.task_marker.locators},
        )

    def test_fanqie_novel_navigation_closes_bonus_without_starting_an_ad(self):
        resolved_target = object()
        actions = SimpleNamespace(
            resolve_many=MagicMock(return_value=(object(), SimpleNamespace(target=resolved_target))),
            tap_resolved=MagicMock(return_value=True),
            tap_target=MagicMock(return_value=True),
        )
        context = SimpleNamespace(
            actions=actions,
            timing=SimpleNamespace(operation_delay=lambda: None),
            daily_value=MagicMock(return_value=None),
            mark_daily=MagicMock(),
            record_reward=MagicMock(),
        )
        base = MagicMock(return_value=True)
        base.max_dismissals = 5
        base.popups = ()
        navigator = FanqieNovelTaskPageNavigator(
            base,
            object(),
            object(),
            fanqie_novel_spec().ad,
        )

        with patch(
            "hym.runtime.ads.AdStateMachine.run",
            return_value=StepOutcome.success("广告完成"),
        ) as run_ad:
            reached = navigator(context)

        self.assertTrue(reached)
        self.assertEqual(2, base.call_count)
        actions.tap_resolved.assert_not_called()
        actions.tap_target.assert_called_once_with(navigator.bonus_close, timeout=1.0)
        context.mark_daily.assert_not_called()
        context.record_reward.assert_not_called()
        run_ad.assert_not_called()

    def test_fanqie_novel_task_page_dismisses_raffle_popup(self):
        plugin = create_fanqie_novel_plugin()
        check_in_task = plugin.workflow.tasks.check_in.__self__

        popup_ids = {
            popup.marker.target_id
            for popup in check_in_task.go_task_page.popups
            if popup.marker is not None
        }

        self.assertIn("番茄小说抽奖赢好礼弹窗", popup_ids)

    def test_fanqie_novel_meal_subsidy_claims_direct_reward_only(self):
        spec = fanqie_novel_spec()
        claim_target = object()
        entry_target = SimpleNamespace(point=SimpleNamespace(y=.65))
        actions = SimpleNamespace(
            observe_for=MagicMock(return_value=SimpleNamespace(activity=SimpleNamespace(
                package_name=spec.identity.package_name))),
            resolve_in=MagicMock(side_effect=lambda goal, _: SimpleNamespace(target=entry_target)
                if goal.target_id in {'番茄小说饭点补贴任务行', '番茄小说饭点补贴入口'}
                else SimpleNamespace(found=False)),
            tap_target=MagicMock(return_value=True),
            resolve_many=MagicMock(
                side_effect=(
                    (object(), SimpleNamespace(target=claim_target)),
                    (object(), SimpleNamespace(target=object())),
                )
            ),
            tap_resolved=MagicMock(return_value=True),
            press=MagicMock(return_value=True),
        )
        context = SimpleNamespace(
            app=spec.identity,
            actions=actions,
            timing=SimpleNamespace(operation_delay=MagicMock()),
            record_reward=MagicMock(),
        )

        outcome = FanqieNovelMealSubsidyTask(spec, lambda _: True).run(context)

        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        self.assertEqual([entry_target, claim_target], [call.args[0] for call in actions.tap_resolved.call_args_list])
        self.assertEqual(3, context.timing.operation_delay.call_count)
        context.record_reward.assert_called_once()

    def test_fanqie_novel_drains_canvas_popups_before_check_in(self):
        plugin = create_fanqie_novel_plugin()
        check_in_task = plugin.workflow.tasks.check_in.__self__
        task_page = check_in_task.go_task_page

        self.assertEqual(5, task_page.max_dismissals)
        self.assertIn(
            "番茄小说跳一跳活动弹窗",
            {popup.marker.target_id for popup in task_page.popups},
        )
        jump_popup = next(
            popup
            for popup in task_page.popups
            if popup.marker.target_id == "番茄小说跳一跳活动弹窗"
        )
        self.assertTrue(any(locator.kind is LocatorKind.OCR_TEXT for locator in jump_popup.close_target.locators))
        self.assertFalse(any(locator.kind is LocatorKind.COORDINATE for locator in jump_popup.close_target.locators))
        self.assertIn(
            "领取任务页宝箱",
            [step.step_id for step in plugin.build_workflow(SimpleNamespace(
                option=lambda key, default: default,
                random=SimpleNamespace(random=lambda: 0.0),
            )).steps],
        )

    def test_kuaishou_task_entry_has_visual_fallback(self):
        spec = kuaishou_spec()

        self.assertIn(
            "任务底部OCR",
            {locator.strategy_id for locator in spec.navigation.task_entry.locators},
        )
        self.assertIn(
            "任务底部坐标",
            {locator.strategy_id for locator in spec.navigation.task_entry.locators},
        )

    def test_kuaishou_keeps_task_page_open_during_navigation(self):
        spec = kuaishou_spec()

        self.assertEqual((), spec.navigation.task_dismiss)
        self.assertEqual("快手任务弹窗关闭", spec.check_in.close_target.target_id)

    def test_kuaishou_reward_navigation_does_not_restart_after_shared_recovery_exhausts(self):
        with (
            patch.object(
                NavigationController,
                "go_task_page",
                return_value=False,
            ) as go_task_page,
            patch.object(NavigationController, "hard_restart_app") as restart,
        ):
            plugin = create_kuaishou_plugin()
            task = plugin.workflow.tasks.check_in.__self__
            timing = MagicMock()
            context = SimpleNamespace(
                timing=timing,
                option=lambda key, default: 10.0 if key == "task_content_wait_seconds" else default,
            )

            self.assertFalse(task.go_task_page(context))

        self.assertEqual(1, go_task_page.call_count)
        restart.assert_not_called()
        timing.wait.assert_not_called()

    def test_kuaishou_dismisses_invite_popup_during_launch_and_home_recovery(self):
        spec = kuaishou_spec()
        invite_popup = next(
            popup
            for popup in spec.navigation.launch_intercepts
            if popup.marker.target_id == "快手邀请活动弹窗"
        )

        self.assertIn(invite_popup, spec.navigation.home_intercepts)
        self.assertIn(
            "邀请活动右上角关闭坐标",
            {locator.strategy_id for locator in invite_popup.close_target.locators},
        )

    def test_kuaishou_defers_location_service_prompt_during_launch_and_recovery(self):
        spec = kuaishou_spec()
        location_popup = next(
            popup
            for popup in spec.navigation.launch_intercepts
            if popup.marker.target_id == "快手定位服务弹窗"
        )

        self.assertIn(location_popup, spec.navigation.home_intercepts)
        self.assertEqual("快手暂不开启定位服务", location_popup.close_target.target_id)
        self.assertIn(
            "以后再说文本",
            {locator.strategy_id for locator in location_popup.close_target.locators},
        )
        self.assertIn(
            "以后再说坐标",
            {locator.strategy_id for locator in location_popup.close_target.locators},
        )

    def test_qutoutiao_claims_only_the_ready_home_reward(self):
        spec = qutoutiao_spec()

        self.assertIsNotNone(spec.duration_reward)
        self.assertEqual("趣头条首页金币领取", spec.duration_reward.reward_target.target_id)
        self.assertIsNone(spec.duration_reward.ad_target)
        self.assertEqual(1, spec.check_in.pre_ad_attempts)
        self.assertIn(
            "趣头条放弃奖励确认",
            {target.target_id for target in spec.ad.exit_prompt_markers},
        )
        self.assertIn(
            "趣头条确认放弃奖励",
            {target.target_id for target in spec.ad.exit_prompt_close_targets},
        )
        plugin = create_qutoutiao_plugin()
        reward_task = plugin.workflow.tasks.duration_reward.__self__
        self.assertEqual("QutoutiaoHomeRewardTask", type(reward_task).__name__)

    def test_qutoutiao_home_reward_confirms_with_visual_observation(self):
        actions = SimpleNamespace(
            tap_target=MagicMock(return_value=True),
            resolve_many=MagicMock(return_value=(object(), object())),
        )
        context = SimpleNamespace(
            actions=actions,
            timing=SimpleNamespace(wait=lambda _: None),
        )
        navigation = SimpleNamespace(go_home=MagicMock(return_value=True))

        outcome = QutoutiaoHomeRewardTask(qutoutiao_spec(), navigation).run(context)

        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        actions.resolve_many.assert_called_once()
        self.assertTrue(actions.resolve_many.call_args.kwargs["include_screenshot"])

    def test_kuaishou_supports_video_streak_check_in_result(self):
        spec = kuaishou_spec()

        self.assertIn(
            "今日签到完成文本",
            {
                locator.strategy_id
                for locator in spec.check_in.success_targets[0].locators
            },
        )

    def test_kuaishou_does_not_accept_coin_campaign_as_signin_success(self):
        check_in = kuaishou_spec().check_in

        self.assertIsNotNone(check_in)
        self.assertNotIn(
            "快手签到后瓜分金币活动",
            {target.target_id for target in check_in.passive_success_targets},
        )

    def test_douyin_supports_the_newcomer_task_page(self):
        spec = douyin_spec()
        direct_check_in = next(
            stage for stage in spec.check_in.stages if stage.stage_id == "领取新人签到金币"
        )
        task_entry_strategies = {
            locator.strategy_id for locator in spec.navigation.task_entry.locators
        }
        task_marker_strategies = {
            locator.strategy_id for locator in spec.navigation.task_marker.locators
        }
        sign_in_strategies = {
            locator.strategy_id for receipt in spec.check_in.success_targets for locator in receipt.locators
        }
        reward_strategies = {
            locator.strategy_id for locator in spec.duration_reward.reward_target.locators
        }
        ad_entry_strategies = {
            locator.strategy_id for locator in spec.ad_entry.locators
        }
        feed_strategies = {
            locator.strategy_id for locator in spec.video.feed_marker.locators
        }
        completion_targets = {
            target.target_id for target in spec.ad.completion_markers
        }
        exit_prompt_targets = {
            target.target_id for target in spec.ad.exit_prompt_close_targets
        }
        final_close_targets = {
            target.target_id for target in spec.ad.final_close_targets
        }
        exit_targets = {target.target_id for target in spec.ad.exit_targets}

        self.assertNotIn("赚钱底栏坐标", task_entry_strategies)
        self.assertIn("新版已签描述", task_marker_strategies)
        self.assertIn("钱包今日已领文本", sign_in_strategies)
        self.assertIn("赚钱入口OCR", task_entry_strategies)
        self.assertIn("新版任务内容描述", task_marker_strategies)
        self.assertIn("钱包明日再领OCR", sign_in_strategies)
        self.assertIn("新人签到明天领OCR", sign_in_strategies)
        self.assertEqual(2.0, direct_check_in.wait_seconds)
        self.assertIn("当前宝箱领取描述", reward_strategies)
        self.assertIn("广告去观看OCR", ad_entry_strategies)
        self.assertIn("推荐顶部OCR", feed_strategies)
        self.assertNotIn("视频流Activity", feed_strategies)
        self.assertEqual({"抖音广告关闭"}, completion_targets)
        self.assertEqual({"抖音广告落地页", "抖音广告应用详情页"},
                         {target.target_id for target in spec.ad.exit_ready_markers})
        self.assertIn("抖音广告退出弹窗关闭", exit_prompt_targets)
        self.assertIn("抖音广告坚持退出", final_close_targets)
        self.assertIn("抖音首页标签", exit_targets)
        self.assertEqual(
            "抖音广告坚持退出",
            spec.ad.exit_prompt_close_targets[0].target_id,
        )
        plugin = create_douyin_plugin()
        context = SimpleNamespace(
            option=lambda key, default: default,
            random=SimpleNamespace(random=lambda: 0.0),
        )
        self.assertIn(
            "领取看视频奖励",
            [step.step_id for step in plugin.build_workflow(context).steps],
        )

    def test_douyin_pending_watch_reward_confirms_with_visual_observation(self):
        actions = SimpleNamespace(
            observe_for=MagicMock(return_value=None),
            tap_target=MagicMock(return_value=True),
            wait_for_any=MagicMock(return_value=(object(), object())),
        )
        context = SimpleNamespace(
            actions=actions,
            timing=SimpleNamespace(operation_delay=lambda: None),
            option=lambda key, default: default,
            record_reward=MagicMock(),
        )

        outcome = DouyinPendingWatchRewardTask(lambda _: True).run(context)

        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        actions.wait_for_any.assert_called_once()
        self.assertEqual(8, actions.wait_for_any.call_args.kwargs["timeout"])
        context.record_reward.assert_called_once()

    def test_douyin_does_not_repeat_shared_state_wait_after_skip(self):
        task_page = MagicMock(return_value=True)
        task = DouyinCheckInTask(douyin_spec(), task_page)
        context = SimpleNamespace(
            timing=SimpleNamespace(wait=MagicMock()),
            daily_action_status=MagicMock(return_value=DailyActionStatus.NOT_STARTED),
        )

        with patch.object(CheckInTask, "run", return_value=StepOutcome.skipped("未识别")), patch.object(
            DouyinCheckInTask,
            "_run_states",
            return_value=StepOutcome.success("二次识别成功"),
        ) as run_states:
            outcome = task.run(context)

        self.assertEqual(WorkflowStatus.SKIPPED, outcome.status)
        context.timing.wait.assert_not_called()
        task_page.assert_not_called()
        run_states.assert_not_called()

    def test_fanqie_novel_check_in_accepts_watch_video_claim_copy(self):
        spec = fanqie_novel_spec()
        watch_stage = next(stage for stage in spec.check_in.stages if stage.stage_id == "观看视频完成签到")

        self.assertIn(
            "看视频领签到奖励OCR",
            {
                locator.strategy_id
                for action in watch_stage.action_targets
                for locator in action.locators
            },
        )

    def test_fanqie_novel_chest_closes_jump_game_promotion(self):
        actions = SimpleNamespace(
            exists=MagicMock(return_value=False),
            tap_target=MagicMock(return_value=True),
            resolve=MagicMock(return_value=SimpleNamespace(found=False)),
            resolve_many=MagicMock(return_value=(object(), object())),
        )
        context = SimpleNamespace(
            actions=actions,
            timing=SimpleNamespace(operation_delay=lambda: None),
        )
        _policy_context(context)

        outcome = FanqieNovelChestRewardTask(
            fanqie_novel_spec(),
            lambda _: True,
        ).run(context)

        self.assertEqual(WorkflowStatus.SKIPPED, outcome.status)
        self.assertIn("跳一跳推广", outcome.message)
        self.assertEqual(2, actions.tap_target.call_count)
        close_target = actions.tap_target.call_args_list[1].args[0]
        self.assertEqual((0.50, 0.69), close_target.locators[0].options["point"])

    def test_fanqie_novel_chest_requires_a_button_before_booking_the_ad(self):
        actions = SimpleNamespace(
            exists=MagicMock(return_value=False),
            tap_target=MagicMock(return_value=True),
            resolve=MagicMock(return_value=SimpleNamespace(found=False)),
            resolve_many=MagicMock(return_value=None),
            press=MagicMock(),
        )
        context = SimpleNamespace(
            actions=actions,
            timing=SimpleNamespace(operation_delay=lambda: None),
            record_reward=MagicMock(),
        )
        _policy_context(context)

        with patch(
            "hym.runtime.ads.AdStateMachine.run",
            return_value=StepOutcome.success("广告完成"),
        ):
            outcome = FanqieNovelChestRewardTask(
                fanqie_novel_spec(),
                lambda _: True,
            ).run(context)

        self.assertEqual(WorkflowStatus.SKIPPED, outcome.status)
        self.assertEqual(DailyActionStatus.NOT_STARTED, context.daily_action_status("optional_ad:番茄任务页宝箱"))
        actions.tap_target.assert_called_once()
        actions.tap_resolved.assert_not_called()
        context.record_reward.assert_not_called()

    def test_fanqie_novel_chest_accepts_direct_watch_video_copy(self):
        actions = SimpleNamespace(
            resolve=MagicMock(side_effect=_entry),
            exists=MagicMock(return_value=False),
            tap_target=MagicMock(side_effect=(True, True, True)),
            resolve_many=MagicMock(side_effect=((object(), object()), (object(), object()))),
        )
        context = SimpleNamespace(
            actions=actions,
            timing=SimpleNamespace(operation_delay=lambda: None),
            record_reward=MagicMock(),
        )
        _policy_context(context)

        with patch(
            "hym.runtime.ads.AdStateMachine.run",
            return_value=StepOutcome.success("广告完成"),
        ):
            outcome = FanqieNovelChestRewardTask(
                fanqie_novel_spec(),
                lambda _: True,
            ).run(context)

        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        context.record_reward.assert_called_once_with(
            "fanqie_novel_chest", "番茄小说任务页宝箱高奖励已领取",
            workflow_id="daily", step_id="领取任务页宝箱", ad_status="success",
            reward_popup_confirmed=True, cooldown_confirmed=True,
        )
        high_reward = actions.resolve.call_args.args[0]
        self.assertIn(
            "直接看视频领金币OCR",
            {locator.strategy_id for locator in high_reward.locators},
        )

    def test_fanqie_novel_chest_does_not_report_reward_without_confirmation(self):
        actions = SimpleNamespace(
            resolve=MagicMock(side_effect=_entry),
            exists=MagicMock(return_value=False),
            tap_target=MagicMock(side_effect=(True, True)),
            resolve_many=MagicMock(side_effect=(None, None)),
        )
        context = SimpleNamespace(
            actions=actions,
            timing=SimpleNamespace(operation_delay=lambda: None),
            record_reward=MagicMock(),
        )
        _policy_context(context)

        with patch(
            "hym.runtime.ads.AdStateMachine.run",
            return_value=StepOutcome.success("广告完成"),
        ):
            outcome = FanqieNovelChestRewardTask(
                fanqie_novel_spec(),
                lambda _: True,
            ).run(context)

        self.assertEqual(WorkflowStatus.PARTIAL, outcome.status)
        self.assertIn("没有识别到到账弹窗或冷却状态", outcome.message)
        context.record_reward.assert_not_called()

    def test_registry_rejects_cross_app_target_id_collision(self):
        first_spec = kuaishou_spec()
        second_spec = replace(
            first_spec,
            identity=AppIdentity("copy", "com.example.copy", "副本"),
            display_name="副本",
        )
        registry = AppRegistry()
        registry.register(create_daily_plugin(first_spec))

        with self.assertRaisesRegex(ValueError, "定位目标 ID 跨应用重复"):
            registry.register(create_daily_plugin(second_spec))


if __name__ == "__main__":
    unittest.main()
