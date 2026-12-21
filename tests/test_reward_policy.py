import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hym.apps.app_specs import fanqie_audio_spec, kuaishou_spec
from hym.apps.app_specs.fanqie_audio import FanqieAudioTaskPageNavigator
from hym.apps.app_specs.fanqie_novel import create_plugin as novel_plugin
from hym.core.config import AppRunSettings, BehaviorSettings, _validate_app_options
from hym.core.events import InMemoryEventSink
from hym.core.models import ActivityInfo, AppIdentity, DeviceDescriptor, Observation, Point, WorkflowStatus
from hym.core.targets import ResolvedTarget, ResolveResult, ResolveStatus
from hym.runtime.actions import ActionController
from hym.runtime.audio import AudioContentTask
from hym.runtime.content import ContentTask
from hym.runtime.context import AppContext, DailyActionStatus
from hym.runtime.behavior import BehaviorTiming
from hym.runtime.reward_policy import content_budget, optional_ad_reason, run_optional_ad
from hym.runtime.rewards import AdRewardTask
from hym.runtime.safety import SafetyLimitExceeded
from hym.runtime.workflow import StepOutcome
from hym.testing import DeterministicRandom, FakeClock, InMemoryStateStore


def _actions():
    def tap(entry, *, before_input):
        before_input()
        return True

    return SimpleNamespace(tap_resolved=Mock(side_effect=tap))


def context(options=None, *, daily=None, statuses=None):
    options = options or {}
    daily = {} if daily is None else daily
    statuses = {} if statuses is None else statuses
    clock = FakeClock()
    progress = {}
    return SimpleNamespace(
        app=AppIdentity("test", "com.test", "测试"),
        actions=_actions(),
        timing=SimpleNamespace(clock=clock, baseline_seconds=lambda value, **kwargs: value),
        option=lambda key, default: options.get(key, default),
        random=DeterministicRandom(),
        daily_value=lambda key: daily.get(key),
        mark_daily=lambda key, value: daily.__setitem__(key, {"value": value}),
        daily_action_status=lambda key: statuses.get(key, DailyActionStatus.NOT_STARTED),
        mark_daily_action=lambda key, value, **kwargs: statuses.__setitem__(key, value),
        emit=Mock(),
        step_progress=lambda key: progress.setdefault(key, {}),
    )


class RewardPolicyTest(unittest.TestCase):
    def setUp(self):
        self.spec = replace(kuaishou_spec().ad, completion_wait_seconds=35.0)
        self.entry = ResolvedTarget("广告入口", "观看", Point(.5, .5), 1., "ad")

    def test_rejected_input_does_not_reserve_budget_or_checkpoint(self):
        daily, statuses = {}, {}
        current = context(daily=daily, statuses=statuses)
        current.enforce_action_limit = Mock(side_effect=SafetyLimitExceeded("点击额度耗尽"))
        current.actions = ActionController(current, Mock())
        with self.assertRaises(SafetyLimitExceeded):
            run_optional_ad(current, self.spec, "广告", self.entry, attempt_key="已尝试")
        self.assertEqual({}, daily)
        self.assertEqual({}, statuses)
        current.actions = _actions()
        with patch("hym.runtime.ads.AdStateMachine.run", return_value=StepOutcome.success()):
            outcome = run_optional_ad(current, self.spec, "广告", self.entry, attempt_key="已尝试")
        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        self.assertTrue(daily["已尝试"]["value"])

    def test_daily_ad_time_is_shared_by_entries_and_survives_a_new_run(self):
        daily, statuses = {}, {}
        current = context(daily=daily, statuses=statuses)

        def finish(*args):
            current.timing.clock.sleep(35)
            return StepOutcome.success("奖励已确认")

        with patch("hym.runtime.ads.AdStateMachine.run", side_effect=finish):
            first = run_optional_ad(current, self.spec, "广告一", self.entry)
            second = run_optional_ad(current, self.spec, "广告二", self.entry)
        resumed = context(daily=daily, statuses=statuses)
        third = run_optional_ad(resumed, self.spec, "广告三", self.entry)

        self.assertEqual(WorkflowStatus.SUCCESS, first.status)
        self.assertEqual(WorkflowStatus.SUCCESS, second.status)
        self.assertEqual(70, daily["optional_ad_effort_seconds"]["value"])
        self.assertEqual(WorkflowStatus.SKIPPED, third.status)
        resumed.actions.tap_resolved.assert_not_called()

    def test_crash_after_submit_preserves_pending_and_reserved_time(self):
        daily, statuses = {}, {}
        current = context(daily=daily, statuses=statuses)

        def crash(entry, *, before_input):
            before_input()
            self.assertEqual(DailyActionStatus.PENDING_CONFIRMATION,
                             statuses["optional_ad:广告"])
            self.assertEqual(45, daily["optional_ad_effort_seconds"]["value"])
            raise RuntimeError("连接中断")

        current.actions.tap_resolved.side_effect = crash
        with self.assertRaises(RuntimeError):
            run_optional_ad(current, self.spec, "广告", self.entry)
        resumed = context(daily=daily, statuses=statuses)
        outcome = run_optional_ad(resumed, self.spec, "广告", self.entry)
        self.assertEqual(WorkflowStatus.SKIPPED, outcome.status)
        resumed.actions.tap_resolved.assert_not_called()

    def test_real_daily_checkpoints_are_separate_for_each_device(self):
        state, clock, random = InMemoryStateStore(), FakeClock(), DeterministicRandom()

        def build(device_id):
            return AppContext(
                app=AppIdentity("test", "com.test", "测试"),
                settings=AppRunSettings("test"),
                session=SimpleNamespace(descriptor=DeviceDescriptor(device_id)),
                timing=BehaviorTiming(BehaviorSettings(), clock, random),
                random_source=random, state=state, events=InMemoryEventSink(),
                diagnostics=SimpleNamespace(),
            )

        first, second = build("slow-device"), build("new-device")
        first.actions = _actions()
        with patch("hym.runtime.ads.AdStateMachine.run",
                   return_value=StepOutcome(WorkflowStatus.PARTIAL, "奖励未确认")):
            run_optional_ad(first, self.spec, "广告", self.entry)
        self.assertEqual(DailyActionStatus.UNCERTAIN, build("slow-device").daily_action_status("optional_ad:广告"))
        self.assertIn("未确认", optional_ad_reason(build("slow-device"), self.spec, "广告"))
        self.assertIsNone(optional_ad_reason(second, self.spec, "广告"))
        self.assertIsNone(second.daily_value("optional_ad_effort_seconds"))

    def test_an_ad_already_started_is_allowed_to_finish_past_the_budget(self):
        current = context()

        def slow_ad(*args):
            current.timing.clock.sleep(100)
            return StepOutcome.success("已确认到账")

        with patch("hym.runtime.ads.AdStateMachine.run", side_effect=slow_ad):
            outcome = run_optional_ad(current, self.spec, "广告", self.entry)
        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        self.assertEqual(100, current.daily_value("optional_ad_effort_seconds")["value"])
        self.assertIsNotNone(optional_ad_reason(current, self.spec, "下一广告"))

    def test_uncertain_result_blocks_only_that_entry_until_the_next_day(self):
        current = context()
        with patch("hym.runtime.ads.AdStateMachine.run",
                   return_value=StepOutcome(WorkflowStatus.PARTIAL, "到账未确认")):
            run_optional_ad(current, self.spec, "入口甲", self.entry)
        self.assertIn("未确认", optional_ad_reason(current, self.spec, "入口甲"))
        self.assertIsNone(optional_ad_reason(current, self.spec, "入口乙"))

    def test_low_value_ad_is_declined_before_the_click(self):
        current = context({"minimum_optional_ad_coins_per_minute": 300})
        outcome = run_optional_ad(current, self.spec, "广告", replace(self.entry, evidence="看视频领10金币"))
        self.assertEqual(WorkflowStatus.SKIPPED, outcome.status)
        current.actions.tap_resolved.assert_not_called()
        self.assertIsNone(current.daily_value("optional_ad_effort_seconds"))

    def test_slow_entry_search_is_charged_before_deciding_to_watch(self):
        current = context()
        started = current.timing.clock.now()
        current.timing.clock.sleep(60)
        outcome = run_optional_ad(current, self.spec, "广告", self.entry, started_at=started)
        self.assertEqual(WorkflowStatus.SKIPPED, outcome.status)
        self.assertEqual(60, current.daily_value("optional_ad_effort_seconds")["value"])
        current.actions.tap_resolved.assert_not_called()

    def test_unknown_and_marketing_amounts_use_the_bounded_trial_budget(self):
        current = context({"minimum_optional_ad_coins_per_minute": 300})
        for evidence in (None, "最高领10金币", "10金币或100金币", "瓜分100金币"):
            with self.subTest(evidence=evidence):
                self.assertIsNone(optional_ad_reason(current, self.spec, "广告", evidence))

    def test_content_budget_excludes_paused_time_and_is_not_reset_by_retry(self):
        current = context({"content_time_budget_seconds": 30})
        current._run_budget_started = True
        active = [0.0]
        current.active_runtime_seconds = lambda: active[0]
        budget = content_budget(current)
        active[0] = 20.0
        current.timing.clock.sleep(600)  # 其他 App 或桌面等待，不消耗此任务预算。
        self.assertEqual(10, budget.remaining)
        self.assertIs(budget, content_budget(current))
        self.assertFalse(budget.allows(11))
        self.assertTrue(budget.allows(5))

    def test_free_rewards_and_final_claims_are_before_optional_advertising(self):
        current = context({"first_check_in_probability": 0.0, "execute_ad_probability": 0.01})
        steps = novel_plugin().build_workflow(current).steps
        ids = [step.step_id for step in steps]
        self.assertLess(ids.index("每日签到"), ids.index("浏览内容"))
        self.assertLess(ids.index("领取饭点补贴"), ids.index("浏览内容"))
        self.assertLess(ids.index("领取任务页宝箱"), ids.index("广告奖励"))
        self.assertEqual(1, next(step for step in steps if step.step_id == "浏览内容").max_attempts)

    def test_daily_content_budget_survives_new_runs_and_charges_the_final_partial_item(self):
        daily = {}
        options = {'content_time_budget_seconds': 180, 'daily_content_time_budget_seconds': 60}
        first = context(options, daily=daily)
        def browse(current):
            current.timing.clock.sleep(35)
            return StepOutcome.success()
        ContentTask(browse).run(first)
        self.assertEqual(35, daily['content_effort_seconds']['value'])
        second = context(options, daily=daily)
        self.assertEqual(25, content_budget(second).remaining)
        ContentTask(browse).run(second)
        self.assertEqual(70, daily['content_effort_seconds']['value'])
        third = context(options, daily=daily)
        handler = Mock()
        outcome = ContentTask(handler).run(third)
        self.assertEqual(WorkflowStatus.SKIPPED, outcome.status)
        handler.assert_not_called()

    def test_daily_content_budget_records_failures_without_double_charging_checkpoints(self):
        current = context({'daily_content_time_budget_seconds': 60})
        def fail(current):
            current.timing.clock.sleep(10)
            self.assertEqual(50, content_budget(current).remaining)
            self.assertEqual(50, content_budget(current).remaining)
            current.timing.clock.sleep(5)
            raise RuntimeError('navigation failed')
        with self.assertRaises(RuntimeError):
            ContentTask(fail).run(current)
        self.assertEqual(15, current.daily_value('content_effort_seconds')['value'])

    def test_daily_content_budget_uses_active_time_and_preserves_invalid_records(self):
        current = context({'daily_content_time_budget_seconds': 60})
        current._run_budget_started = True
        active = [0.0]
        current.active_runtime_seconds = lambda: active[0]
        budget = content_budget(current)
        active[0] = 20
        current.timing.clock.sleep(600)
        self.assertEqual(40, budget.remaining)
        self.assertEqual(20, current.daily_value('content_effort_seconds')['value'])
        for record in ({'value': -1}, {'value': float('nan')}, {'value': 'bad'}, {'value': True}, []):
            with self.subTest(record=record):
                current = context({'daily_content_time_budget_seconds': 60},
                                  daily={'content_effort_seconds': record})
                handler = Mock()
                self.assertEqual(WorkflowStatus.SKIPPED, ContentTask(handler).run(current).status)
                self.assertIs(record, current.daily_value('content_effort_seconds'))
                handler.assert_not_called()

    def test_daily_content_budget_is_optional_and_does_not_touch_reward_checkpoints(self):
        daily, statuses = {}, {'check_in': DailyActionStatus.PENDING_CONFIRMATION}
        for options in ({}, {'daily_content_time_budget_seconds': 0, 'reward_efficiency_enabled': False}):
            current = context(options, daily=daily, statuses=statuses)
            handler = Mock(return_value=StepOutcome.success())
            self.assertEqual(WorkflowStatus.SUCCESS, ContentTask(handler).run(current).status)
            handler.assert_called_once()
        self.assertEqual({}, daily)
        self.assertEqual({'check_in': DailyActionStatus.PENDING_CONFIRMATION}, statuses)

    def test_daily_content_budget_is_separate_by_device_app_and_business_date(self):
        state, clock = InMemoryStateStore(), FakeClock()
        def build(device, app):
            random = DeterministicRandom()
            current = AppContext(
                app=AppIdentity(app, 'com.' + app, app),
                settings=AppRunSettings(app, options={'daily_content_time_budget_seconds': 20}),
                session=SimpleNamespace(descriptor=DeviceDescriptor(device)),
                timing=BehaviorTiming(BehaviorSettings(), clock, random),
                random_source=random, state=state, events=InMemoryEventSink(),
                diagnostics=SimpleNamespace(capture=Mock(return_value=())),
            )
            current.start_run_budget()
            return current
        def finish(current):
            clock.sleep(20)
            return StepOutcome.success()
        ContentTask(finish).run(build('slow-device', 'app1'))
        blocked = Mock()
        self.assertEqual(WorkflowStatus.SKIPPED,
                         ContentTask(blocked).run(build('slow-device', 'app1')).status)
        blocked.assert_not_called()
        self.assertEqual(20, content_budget(build('other-device', 'app1')).remaining)
        self.assertEqual(20, content_budget(build('slow-device', 'app2')).remaining)
        clock.sleep(86400)
        self.assertEqual(20, content_budget(build('slow-device', 'app1')).remaining)

    def test_ad_summary_preserves_budget_reason_before_and_after_search(self):
        for budget in (40, 50):
            with self.subTest(budget=budget):
                current = context({'optional_ad_time_budget_seconds': budget})
                current.sample_count = lambda *args: 1
                current.actions = Mock()
                current.actions.resolve.return_value = SimpleNamespace(
                    found=True, target=SimpleNamespace(evidence="领福利"),
                )
                def navigate(ctx):
                    ctx.timing.clock.sleep(10)
                    return True
                outcome = AdRewardTask(replace(kuaishou_spec(), ad=self.spec), navigate, Mock()).run(current)
                self.assertEqual(WorkflowStatus.SKIPPED, outcome.status)
                self.assertEqual("今天的额外广告时间预算不足", outcome.message)
                self.assertEqual(int(budget == 50), outcome.outputs["attempted"])
                current.actions.tap_resolved.assert_not_called()

    def test_missing_ad_entry_is_searched_once_without_repeated_navigation(self):
        current = context()
        current.sample_count = lambda *args: 3
        current.timing.operation_delay = lambda: None
        current.actions = SimpleNamespace(
            resolve=Mock(return_value=ResolveResult(ResolveStatus.NOT_FOUND)),
            swipe_up=Mock(return_value=True),
        )
        navigate, recover = Mock(return_value=True), Mock()
        outcome = AdRewardTask(kuaishou_spec(), navigate, recover).run(current)
        self.assertEqual(WorkflowStatus.SKIPPED, outcome.status)
        self.assertEqual(1, navigate.call_count)
        self.assertEqual(3, current.actions.resolve.call_count)
        self.assertEqual(2, current.actions.swipe_up.call_count)
        recover.assert_not_called()

    def test_audio_navigation_closes_marketing_popup_without_watching(self):
        current = context()
        current.timing.operation_delay = lambda: None
        current.actions = SimpleNamespace(
            resolve_many=Mock(return_value=(object(), object())),
            tap_target=Mock(return_value=True),
        )
        base = Mock(return_value=True)
        with patch("hym.runtime.ads.AdStateMachine.run") as run_ad:
            reached = FanqieAudioTaskPageNavigator(fanqie_audio_spec(), base)(current)
        self.assertTrue(reached)
        self.assertEqual("番茄畅听限时福利关闭", current.actions.tap_target.call_args.args[0].target_id)
        run_ad.assert_not_called()

    def test_paused_audio_is_not_counted_and_recovery_stops(self):
        current = context({"audio_check_interval_seconds": 15, "audio_recovery_limit": 1})
        progress = {}
        current.sample_seconds = lambda *args: 60
        current.step_progress = lambda *args: progress
        current.clear_step_progress = lambda *args: progress.clear()
        current.reach_safe_point = lambda *args, **kwargs: None
        current.actions = SimpleNamespace(observe=Mock(return_value=Observation(
            "device", ActivityInfo("com.test", "Player"))))
        current.session = SimpleNamespace(media_playback_state=lambda *args: 2)
        navigation = SimpleNamespace(go_home=Mock(return_value=True))
        playback = SimpleNamespace(ensure_playing=Mock(return_value=True))
        task = AudioContentTask(current.app, SimpleNamespace(), navigation, playback)
        outcome = task.run(current)
        self.assertEqual(WorkflowStatus.NO_PROGRESS, outcome.status)
        self.assertEqual(0, outcome.outputs["listened_seconds"])
        self.assertEqual(30, sum(current.timing.clock.sleeps))

    def test_invalid_effort_options_are_rejected_when_loading_config(self):
        for key in ('content_time_budget_seconds', 'daily_content_time_budget_seconds'):
            for value in (-1, float("nan"), float("inf")):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    _validate_app_options(AppRunSettings("test", options={key: value}))


if __name__ == "__main__":
    unittest.main()
