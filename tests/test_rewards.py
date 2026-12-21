import unittest
from dataclasses import replace
from datetime import date, datetime, timezone
from types import SimpleNamespace

from hym.apps.app_specs import kuaishou_spec, qutoutiao_spec
from hym.apps.app_specs.toutiao_lite import ToutiaoNovelBonusTask
from hym.apps.targets import target, text_locator
from hym.core.models import ActivityInfo, ImageFrame, Observation, OcrText, Rect, WorkflowStatus
from hym.locators.hybrid import HybridLocator
from hym.runtime.context import DailyActionStatus
from hym.runtime.rewards import (
    AdRewardTask,
    BalanceTask,
    CheckInTask,
    DurationRewardTask,
    WithdrawalTask,
)
from hym.runtime.rewards.withdrawal import (
    _default_available_amount_pattern,
    _first_amount_in_region,
)
from hym.testing import DeterministicRandom


class StubContext(SimpleNamespace):
    def step_progress(self, key):
        return self.__dict__.setdefault('_progress', {}).setdefault(key, {})


class StubActions:
    def __init__(self, *, page_exists: bool = True, reward_exists: bool = True):
        self.page_exists = page_exists
        self.reward_exists = reward_exists
        self.tapped = []

    def tap_target(self, target, timeout=2.0):
        self.tapped.append(target.target_id)
        if target.target_id == "快手奖励广告":
            return False
        return True

    def exists(self, target, timeout=1.0):
        if target.target_id == "快手收益页":
            return self.page_exists
        return self.reward_exists

    def needs_screenshot(self, targets):
        return False


class StubTiming:
    def __init__(self):
        self.waits = []
        self.operation_delays = 0

    def wait(self, seconds):
        self.waits.append(seconds)

    def operation_delay(self):
        self.operation_delays += 1


class StubState:
    def __init__(self):
        self.values = {}

    def get(self, namespace, key, default=None):
        return self.values.get((namespace, key), default)

    def set(self, namespace, key, value):
        self.values[(namespace, key)] = value


def context(actions):
    rewards = []
    current = StubContext(
        actions=actions,
        timing=StubTiming(),
        daily_value=lambda key: None,
        rewards=rewards,
        record_reward=lambda reward_type, message, **data: rewards.append(
            (reward_type, message, data)
        ),
        emit=lambda *args, **kwargs: None,
    )
    current.wait_for_page = lambda default_seconds=None: current.timing.wait(default_seconds)
    return current


class RewardTaskTest(unittest.TestCase):
    def test_hema_chest_cancels_auto_ad_without_paying_its_two_second_countdown(self):
        from hym.apps.app_specs.hema_theater import hema_theater_spec
        chest = hema_theater_spec().duration_reward
        self.assertEqual(0, chest.result_wait_seconds)
        observation = Observation('device', ActivityInfo('com.dz.hmjc'), ocr_texts=(
            OcrText('取消', Rect(.60, .74, .67, .78), .9, 'test'),
            OcrText('X', Rect(.848, .129, .875, .144), .3, 'test'),
        ))
        result = HybridLocator(DeterministicRandom()).resolve(chest.close_target, observation)
        self.assertTrue(result.found)
        self.assertLess(result.target.point.x, .7)

    def test_kuaishou_completed_chest_close_covers_both_phone_layouts(self):
        from hym.apps.app_specs.kuaishou import _chest_receipt_popup
        popup = _chest_receipt_popup()
        locator = HybridLocator(DeterministicRandom())
        for y in (.182, .206):
            with self.subTest(y=y):
                observation = Observation('device', ActivityInfo('com.kuaishou.nebula'), ocr_texts=(
                    OcrText('开宝箱奖励已到账', Rect(.2, .26, .8, .30), .99, 'test'),
                    OcrText('×', Rect(.90, y-.01, .93, y+.01), .3, 'test'),
                ))
                self.assertTrue(locator.resolve(popup.marker, observation).found)
                self.assertTrue(locator.resolve(popup.close_target, observation).found)
        choice = Observation('device', ActivityInfo('com.kuaishou.nebula'), ocr_texts=(
            OcrText('请选择宝箱奖励', Rect(.2, .26, .8, .30), 1, 'test'),))
        self.assertFalse(locator.resolve(popup.marker, choice).found)

    def test_kuaishou_pending_claims_new_earnings_only_after_previous_receipt(self):
        from hym.apps.app_specs.kuaishou import KuaishouPendingWatchRewardTask
        from unittest.mock import Mock
        actions = Mock()
        actions.exists.return_value = True
        actions.tap_target.return_value = True
        current = context(actions)
        task = KuaishouPendingWatchRewardTask(SimpleNamespace(go_task_page=lambda _: True))
        self.assertEqual(WorkflowStatus.SUCCESS, task.run(current).status)
        self.assertEqual(1, len(current.rewards))
        self.assertEqual(2, actions.tap_target.call_count)
        task.run(current)
        self.assertEqual(4, actions.tap_target.call_count)
        self.assertEqual(2, len(current.rewards))

    def test_kuaishou_pending_claim_without_receipt_is_not_confirmed_or_replayed(self):
        from hym.apps.app_specs.kuaishou import KuaishouPendingWatchRewardTask
        from unittest.mock import Mock
        actions = Mock()
        actions.exists.side_effect = [True, False, True]
        actions.tap_target.return_value = True
        current = context(actions)
        task = KuaishouPendingWatchRewardTask(SimpleNamespace(go_task_page=lambda _: True))
        self.assertEqual('unconfirmed', task.run(current).outputs['reward_state'])
        task.run(current)
        self.assertEqual(1, actions.tap_target.call_count)
        self.assertEqual([], current.rewards)

    def test_cash_invite_actual_ocr_variant_remains_an_interference(self):
        popup = next(p for p in kuaishou_spec().navigation.home_intercepts
                     if p.marker is not None and p.marker.target_id == '快手限时邀请现金弹窗')
        locator = HybridLocator(DeterministicRandom())
        for text in ('限时邀1位好友立得现金', '限时邀1位好友立得现全'):
            with self.subTest(text=text):
                observation = Observation('device', ActivityInfo('com.kuaishou.nebula'),
                    ocr_texts=(OcrText(text, Rect(.197, .395, .802, .426), .5, 'test'),))
                self.assertTrue(locator.resolve(popup.marker, observation).found)

    def test_kuaishou_chest_variants_keep_claim_and_countdown_distinct(self):
        spec = kuaishou_spec().duration_reward
        locator = HybridLocator(DeterministicRandom())
        def found(target, text, bounds=Rect(.77, .86, .99, .91)):
            observation = Observation('device', ActivityInfo('com.kuaishou.nebula'),
                ocr_texts=(OcrText(text, bounds, .99, 'test'),))
            return locator.resolve(target, observation).found
        for text in ('点击领392', '点可领925金币'):
            with self.subTest(text=text):
                self.assertTrue(found(spec.reward_target, text))
                self.assertFalse(found(spec.success_target, text))
        for text in ('00:11领925', '01:30 392金币'):
            with self.subTest(text=text):
                self.assertFalse(found(spec.reward_target, text))
                self.assertTrue(found(spec.success_target, text))
        self.assertFalse(found(spec.reward_target, '点击领392', Rect(.1, .3, .4, .4)))
        self.assertFalse(found(spec.reward_target, '最高392金币'))

    def test_unrecognized_balance_page_is_no_progress_and_keeps_no_completion_record(self):
        spec = qutoutiao_spec()
        spec = replace(spec, balance=replace(
            spec.balance, enter_target=None,
            page_marker=target('快手收益页', text_locator('标题', '收益')),
        ))
        daily, events = {}, []
        current = context(StubActions(page_exists=False))
        current.daily_value = lambda key: daily.get(key)
        current.mark_daily = lambda key, value: daily.__setitem__(key, {'value': value})
        current.emit = lambda *args, **kwargs: events.append((args, kwargs))
        outcome = BalanceTask(spec, lambda _: True).run(current)
        self.assertEqual(WorkflowStatus.NO_PROGRESS, outcome.status)
        self.assertEqual('unconfirmed', outcome.outputs['collection_state'])
        self.assertEqual('page_not_recognized', outcome.outputs['reason_code'])
        self.assertNotIn('balance', daily)
        self.assertEqual('no_progress', events[-1][1]['status'])

    def test_missing_withdrawal_ocr_is_no_progress_without_a_snapshot(self):
        state, daily = StubState(), {}
        current = StubContext(
            state=state, namespace='device:kuaishou',
            daily_value=lambda key: daily.get(key),
            mark_daily=lambda key, value: daily.__setitem__(key, {'value': value}),
            option=lambda key, default: default,
            random=SimpleNamespace(random=lambda: 0.0), ocr=None,
            emit=lambda *args, **kwargs: None,
        )
        navigation_calls = []
        outcome = WithdrawalTask(kuaishou_spec(), lambda _: navigation_calls.append(True)).run(current)
        self.assertEqual(WorkflowStatus.NO_PROGRESS, outcome.status)
        self.assertEqual('ocr_unavailable', outcome.outputs['reason_code'])
        self.assertIsNone(state.get(current.namespace, 'withdrawal:last'))
        self.assertEqual([], navigation_calls)

    def test_returning_to_video_is_not_check_in_completion(self):
        spec = kuaishou_spec()
        locator = HybridLocator(DeterministicRandom())
        current = SimpleNamespace(
            actions=SimpleNamespace(resolve_in=locator.resolve, needs_screenshot=lambda targets: False),
        )
        observation = Observation(
            "device-1",
            ActivityInfo(
                "com.kuaishou.nebula",
                "com.yxcorp.gifshow.HomeActivity",
            ),
        )
        task = CheckInTask(spec, lambda _: True)

        before = task._match_state(
            current,
            spec.check_in,
            (),
            observation,
            committed=False,
        )
        after = task._match_state(
            current,
            spec.check_in,
            (),
            observation,
            committed=True,
        )

        self.assertIsNone(before)
        self.assertIsNone(after)

    def test_withdrawal_available_amount_can_require_currency_unit(self):
        texts = (
            OcrText("7873火龙币", Rect(0.10, 0.18, 0.30, 0.22), 0.99, "test"),
            OcrText("可提现0.78元", Rect(0.10, 0.23, 0.30, 0.27), 0.99, "test"),
        )

        amount = _first_amount_in_region(
            texts,
            Rect(0.05, 0.10, 0.60, 0.30),
            2,
            pattern=r"(?:[¥￥]\s*)?(\d[\d,]*(?:\.\d+)?)\s*元",
        )

        self.assertEqual(78, amount)

    def test_default_withdrawal_pattern_ignores_coin_count(self):
        texts = (
            OcrText("210金币", Rect(0.10, 0.18, 0.30, 0.22), 0.99, "test"),
            OcrText("可提现0.38元", Rect(0.10, 0.23, 0.30, 0.27), 0.99, "test"),
        )

        amount = _first_amount_in_region(
            texts,
            Rect(0.05, 0.10, 0.60, 0.30),
            2,
            pattern=_default_available_amount_pattern("元"),
        )

        self.assertEqual(38, amount)

    def test_withdrawal_parser_without_semantic_pattern_fails_closed(self):
        texts = (OcrText("210", Rect(0.10, 0.18, 0.30, 0.22), 0.99, "test"),)

        amount = _first_amount_in_region(
            texts,
            Rect(0.05, 0.10, 0.60, 0.30),
            2,
        )

        self.assertIsNone(amount)

    def test_withdrawal_amount_supports_split_currency_unit(self):
        texts = (
            OcrText("可提现3.20", Rect(0.10, 0.18, 0.25, 0.22), 0.99, "test"),
            OcrText("元", Rect(0.26, 0.18, 0.30, 0.22), 0.99, "test"),
        )

        amount = _first_amount_in_region(
            texts,
            Rect(0.05, 0.10, 0.60, 0.30),
            2,
            pattern=_default_available_amount_pattern("元"),
        )

        self.assertEqual(320, amount)

    def test_reward_navigation_failures_are_reported_as_failures(self):
        events = []
        daily = {}
        progress = {}
        current = SimpleNamespace(
            daily_value=lambda key: daily.get(key),
            mark_daily=lambda key, value: daily.__setitem__(key, {"value": value}),
            daily_action_status=lambda key: DailyActionStatus.NOT_STARTED,
            action_records=SimpleNamespace(read=lambda key: {
                "status": DailyActionStatus.NOT_STARTED.value, "details": {},
            }),
            step_progress=lambda key: progress.setdefault(key, {}),
            emit=lambda *args, **kwargs: events.append((args, kwargs)),
        )

        outcomes = (
            CheckInTask(kuaishou_spec(), lambda _: False).run(current),
            BalanceTask(kuaishou_spec(), lambda _: False).run(current),
            DurationRewardTask(kuaishou_spec(), lambda _: False).run(current),
        )

        self.assertTrue(all(outcome.status is WorkflowStatus.RETRYABLE_FAILURE for outcome in outcomes))
        self.assertTrue(all(args[0] == "navigation.task.result" for args, _ in events))

    def test_toutiao_novel_navigation_failure_is_an_optional_reward(self):
        events = []
        current = SimpleNamespace(
            random=SimpleNamespace(random=lambda: 0.0),
            option=lambda key, default: default,
            emit=lambda *args, **kwargs: events.append((args, kwargs)),
        )

        outcome = ToutiaoNovelBonusTask(lambda _: False).run(current)

        self.assertEqual(WorkflowStatus.SKIPPED, outcome.status)
        self.assertEqual("reward.optional.unavailable", events[0][0][0])
        self.assertEqual("skipped", events[0][1]["status"])

    def test_ad_reward_success_is_not_downgraded_when_later_entry_is_unavailable(self):
        outcome = AdRewardTask._summarize(completed=1, uncertain=0, failed=0, total=2, unavailable=1)

        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        self.assertEqual(1, outcome.outputs["completed"])
        self.assertEqual(1, outcome.outputs["unavailable"])

    def test_ad_reward_with_no_available_entry_is_skipped(self):
        outcome = AdRewardTask._summarize(completed=0, uncertain=0, failed=0, total=2, unavailable=2)

        self.assertEqual(WorkflowStatus.SKIPPED, outcome.status)

    def test_ad_failures_are_not_hidden_by_another_success(self):
        self.assertEqual(WorkflowStatus.PARTIAL,
                         AdRewardTask._summarize(1, 0, 1, 2).status)
        self.assertEqual(WorkflowStatus.RETRYABLE_FAILURE,
                         AdRewardTask._summarize(0, 0, 1, 1).status)

    def test_kuaishou_balance_reads_both_assets_from_task_page(self):
        spec = kuaishou_spec()
        balance = spec.balance

        self.assertIsNotNone(balance)
        self.assertIsNone(balance.enter_target)
        self.assertEqual(["coin", "cash"], [asset.asset_key for asset in balance.assets])

    def test_single_value_balance_is_not_recorded_twice(self):
        actions = StubActions()
        current = context(actions)
        current.daily_value = lambda _: {
            "value": {"value": "约0.0元", "artifacts": []},
            "recorded_at": "2026-09-17T12:00:00+08:00",
        }

        outcome = BalanceTask(qutoutiao_spec(), lambda _: False).run(current)

        self.assertEqual(WorkflowStatus.ALREADY_DONE, outcome.status)

    def test_balance_navigation_failure_does_not_spend_capture_quota(self):
        daily = {}
        navigation_calls = []
        current = context(StubActions())
        current.daily_value = lambda key: daily.get(key)
        current.mark_daily = lambda key, value: daily.__setitem__(
            key,
            {"value": value},
        )
        current.emit = lambda *args, **kwargs: None
        task = BalanceTask(
            qutoutiao_spec(),
            lambda _: navigation_calls.append(True) or False,
        )

        first = task.run(current)
        second = task.run(current)

        self.assertEqual(WorkflowStatus.RETRYABLE_FAILURE, first.status)
        self.assertEqual(WorkflowStatus.RETRYABLE_FAILURE, second.status)
        self.assertNotIn("balance", daily)
        self.assertNotIn("balance_observation_attempted", daily)
        self.assertEqual([True, True], navigation_calls)

    def test_balance_navigation_retry_has_its_own_daily_limit(self):
        daily = {}
        navigation_calls = []
        current = context(StubActions())
        current.daily_value = lambda key: daily.get(key)
        current.mark_daily = lambda key, value: daily.__setitem__(
            key,
            {"value": value},
        )
        current.option = lambda key, default: (
            2 if key == "balance_navigation_attempts_per_day" else default
        )
        current.emit = lambda *args, **kwargs: None
        task = BalanceTask(
            qutoutiao_spec(),
            lambda _: navigation_calls.append(True) or False,
        )

        first = task.run(current)
        second = task.run(current)
        third = task.run(current)

        self.assertEqual(WorkflowStatus.RETRYABLE_FAILURE, first.status)
        self.assertEqual(WorkflowStatus.RETRYABLE_FAILURE, second.status)
        self.assertEqual(WorkflowStatus.SKIPPED, third.status)
        self.assertNotIn("balance", daily)
        self.assertEqual([True, True], navigation_calls)

    def test_duration_reward_reports_unconfirmed_without_follow_up_clicks(self):
        spec = kuaishou_spec()
        actions = StubActions(reward_exists=False)
        current = context(actions)

        outcome = DurationRewardTask(spec, lambda _: True).run(current)

        self.assertEqual(WorkflowStatus.RETRYABLE_FAILURE, outcome.status)
        self.assertEqual([3.0], current.timing.waits)
        self.assertEqual(["快手任务页右下角宝箱"], actions.tapped)
        self.assertEqual([], current.rewards)

    def test_duration_reward_records_only_confirmed_claim(self):
        spec = kuaishou_spec()
        current = context(StubActions())

        outcome = DurationRewardTask(spec, lambda _: True).run(current)

        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        self.assertEqual("confirmed", outcome.outputs["reward_state"])
        self.assertEqual(spec.duration_reward.success_target.target_id, outcome.outputs["evidence_target_id"])
        self.assertEqual("duration_reward", current.rewards[0][0])
        self.assertIsNone(spec.duration_reward.ad_target)
        self.assertIsNone(spec.duration_reward.close_target)

    def test_duration_reward_without_receipt_spec_only_reports_submission(self):
        spec = kuaishou_spec()
        spec = replace(spec, duration_reward=replace(spec.duration_reward, success_target=None))
        current = context(StubActions())
        outcome = DurationRewardTask(spec, lambda _: True).run(current)
        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        self.assertEqual("unconfirmed", outcome.outputs["reward_state"])
        self.assertEqual([], current.rewards)

    def test_withdrawal_reads_one_screenshot_and_records_structured_amounts(self):
        spec = kuaishou_spec()
        actions = StubActions()
        actions.tap_first = lambda targets, timeout=1.0: None
        actions.press = lambda key: True
        actions.observe = lambda **kwargs: Observation(
            "device-1",
            ActivityInfo(),
            screenshot=ImageFrame(10, 10, b"frame"),
        )
        state = StubState()
        daily = {}
        events = []
        current = StubContext(
            actions=actions,
            timing=SimpleNamespace(
                wait=lambda seconds: None,
                operation_delay=lambda: None,
                clock=SimpleNamespace(now=lambda: datetime(2026, 9, 19, tzinfo=timezone.utc)),
            ),
            sample_seconds=lambda *args, **kwargs: 0,
            state=state,
            namespace="device-1:kuaishou",
            business_date=date(2026, 9, 19),
            daily_value=lambda key: daily.get(key),
            mark_daily=lambda key, value: daily.__setitem__(key, {"value": value}),
            option=lambda key, default: default,
            random=SimpleNamespace(random=lambda: 0.0),
            ocr=SimpleNamespace(
                recognize=lambda frame: (
                    OcrText("可提现3.20元", Rect(0.10, 0.18, 0.25, 0.22), 0.99, "test"),
                    OcrText("0.5元", Rect(0.10, 0.42, 0.25, 0.47), 0.99, "test"),
                    OcrText("连续签到3天", Rect(0.08, 0.48, 0.27, 0.52), 0.99, "test"),
                    OcrText("15元", Rect(0.40, 0.42, 0.55, 0.47), 0.99, "test"),
                    OcrText("需完成实名认证", Rect(0.37, 0.48, 0.61, 0.52), 0.99, "test"),
                    OcrText("30元", Rect(0.70, 0.42, 0.84, 0.47), 0.99, "test"),
                    OcrText("仅限新用户", Rect(0.68, 0.48, 0.88, 0.52), 0.99, "test"),
                )
            ),
            emit=lambda *args, **kwargs: events.append((args, kwargs)),
        )
        current.wait_for_page = lambda default_seconds=None: current.timing.wait(default_seconds)

        outcome = WithdrawalTask(spec, lambda _: True).run(current)

        self.assertEqual(WorkflowStatus.SUCCESS, outcome.status)
        snapshot = state.get(current.namespace, "withdrawal:last")
        self.assertEqual(320, snapshot["available_amount_minor"])
        self.assertEqual(50, snapshot["minimum_amount_minor"])
        self.assertTrue(snapshot["eligible"])
        self.assertEqual([50, 1500, 3000], [tier["amount_minor"] for tier in snapshot["tiers"]])
        self.assertEqual("连续签到3天", snapshot["tiers"][0]["requirement"])
        self.assertEqual("需完成实名认证", snapshot["tiers"][1]["requirement"])
        self.assertEqual("仅限新用户", snapshot["tiers"][2]["requirement"])
        self.assertTrue(snapshot["tiers"][0]["balance_eligible"])
        self.assertFalse(snapshot["tiers"][1]["balance_eligible"])
        self.assertEqual(1, sum(args[0] == "reward.withdrawal.snapshot" for args, _ in events))

    def test_withdrawal_navigation_failure_retries_without_claiming_completion(self):
        events = []
        daily = {}
        current = StubContext(
            state=StubState(),
            namespace="device-1:kuaishou",
            business_date=date(2026, 9, 19),
            daily_value=lambda key: daily.get(key),
            mark_daily=lambda key, value: daily.__setitem__(key, {"value": value}),
            option=lambda key, default: default,
            random=SimpleNamespace(random=lambda: 0.0),
            ocr=object(),
            emit=lambda *args, **kwargs: events.append((args, kwargs)),
        )

        task = WithdrawalTask(kuaishou_spec(), lambda _: False)
        first = task.run(current)
        second = task.run(current)
        third = task.run(current)

        self.assertEqual(WorkflowStatus.RETRYABLE_FAILURE, first.status)
        self.assertEqual(WorkflowStatus.RETRYABLE_FAILURE, second.status)
        self.assertEqual(WorkflowStatus.SKIPPED, third.status)

    def test_withdrawal_refresh_is_sampled_only_once_per_day(self):
        daily = {}
        random_calls = []
        navigation_calls = []
        current = SimpleNamespace(
            state=StubState(),
            namespace="device-1:kuaishou",
            business_date=date(2026, 9, 19),
            daily_value=lambda key: daily.get(key),
            mark_daily=lambda key, value: daily.__setitem__(key, {"value": value}),
            option=lambda key, default: default,
            random=SimpleNamespace(
                random=lambda: random_calls.append(True) or 0.75,
            ),
            ocr=object(),
            emit=lambda *args, **kwargs: None,
        )
        task = WithdrawalTask(
            kuaishou_spec(),
            lambda _: navigation_calls.append(True) or True,
        )

        first = task.run(current)
        second = task.run(current)

        self.assertEqual(WorkflowStatus.SKIPPED, first.status)
        self.assertEqual(WorkflowStatus.SKIPPED, second.status)
        self.assertEqual([True], random_calls)
        self.assertEqual([], navigation_calls)


if __name__ == "__main__":
    unittest.main()
