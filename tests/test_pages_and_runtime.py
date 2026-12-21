import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from hym.apps.catalog import douyin_spec, fanqie_audio_spec, kuaishou_spec, qutoutiao_spec, ximalaya_spec
from hym.apps.plugin import create_daily_plugin
from hym.core.config import AppRunSettings, BehaviorSettings
from hym.core.events import InMemoryEventSink
from hym.core.models import (
    ActionStatus,
    ActivityInfo,
    AppIdentity,
    DeviceDescriptor,
    ImageFrame,
    Observation,
    ObservationResult,
    Point,
    Rect,
    UiNode,
    UiTreeSource,
    WorkflowStatus,
)
from hym.core.pages import ObservationProfile, PageMatchStatus, PageSpec
from hym.core.targets import LocatorKind, LocatorSpec, ResolveResult, ResolveStatus, ResolvedTarget, TargetSpec
from hym.locators.hybrid import HybridLocator
from hym.runtime.actions import ActionController
from hym.runtime.behavior import BehaviorTiming
from hym.runtime.context import AppContext, DailyActionStatus
from hym.runtime.lease import DeviceBusyError, DeviceLease
from hym.runtime.rewards import CheckInTask
from hym.runtime.workflow import StepOutcome
from hym.testing import DeterministicRandom, FakeClock, InMemoryStateStore


class StubDiagnostics:
    def capture(self, *args, **kwargs):
        return ()


class StubOcr:
    def recognize(self, frame, region=None):
        from hym.core.models import OcrText

        return (OcrText("目标页", Rect(0.2, 0.2, 0.4, 0.3), 0.99, "测试OCR"),)


class StubSession:
    descriptor = DeviceDescriptor("device-1")

    def __init__(self, package="com.example", activity="MainActivity", nodes=()):
        self.package = package
        self.activity = activity
        self.nodes = tuple(nodes)
        self.requests = []

    def observe(self, request):
        self.requests.append(request)
        frame = ImageFrame(1, 1, b"\x00\x00\x00") if request.include_screenshot else None
        return ObservationResult(
            ActionStatus.SUCCESS,
            Observation(
                "device-1",
                ActivityInfo(self.package, self.activity),
                ui_nodes=self.nodes,
                screenshot=frame,
            ),
        )


def create_actions(session, *, ocr=None, profile=None, clock=None):
    clock = clock or FakeClock()
    random_source = DeterministicRandom()
    context = AppContext(
        app=AppIdentity("app", "com.example", "示例"),
        settings=AppRunSettings("app"),
        session=session,
        timing=BehaviorTiming(BehaviorSettings(), clock, random_source),
        random_source=random_source,
        state=InMemoryStateStore(),
        events=InMemoryEventSink(),
        diagnostics=StubDiagnostics(),
        observation_profile=profile,
    )
    return context, ActionController(context, HybridLocator(random_source, ocr_engine=ocr))


def text_target(target_id, text):
    return TargetSpec(target_id, (LocatorSpec("文字", LocatorKind.UI_TEXT, text),))


class PageMatcherTest(unittest.TestCase):
    def test_coordinate_fallback_cannot_satisfy_a_mixed_page_marker(self):
        marker = TargetSpec('首页标签', (
            LocatorSpec('文字', LocatorKind.UI_TEXT, '首页'),
            LocatorSpec('坐标', LocatorKind.COORDINATE, options={'point': (0.1, 0.96)}),
        ))
        _, actions = create_actions(StubSession())
        page = PageSpec('example.home', 'com.example', (marker,))
        assert not actions.match_page(page).matched
        assert actions.resolve(marker, timeout=0).found  # 点击仍保留坐标兜底。

    def test_page_signal_cannot_be_only_a_coordinate(self):
        marker = TargetSpec(
            "固定坐标",
            (LocatorSpec("坐标", LocatorKind.COORDINATE, options={"point": (0.5, 0.5)}),),
        )

        with self.assertRaisesRegex(ValueError, "不能只使用固定坐标"):
            PageSpec("example.invalid", "com.example", (marker,))

    def test_page_requires_package_activity_and_all_required_signals(self):
        nodes = (
            UiNode("1", None, text="首页", bounds=Rect(0.0, 0.9, 0.2, 1.0)),
            UiNode("2", None, resource_id="com.example:id/feed", bounds=Rect(0.0, 0.1, 1.0, 0.9)),
        )
        session = StubSession(nodes=nodes)
        _, actions = create_actions(session)
        page = PageSpec(
            "example.home",
            "com.example",
            (
                text_target("首页", "首页"),
                TargetSpec("信息流", (LocatorSpec("ID", LocatorKind.UI_ID, "com.example:id/feed"),)),
            ),
            activity_patterns=(r"MainActivity$",),
            minimum_markers=2,
        )

        self.assertTrue(actions.match_page(page).matched)

        session.package = "com.other"
        result = actions.match_page(page)
        self.assertEqual(PageMatchStatus.NOT_MATCHED, result.status)
        self.assertIn("前台包名不符", result.message)

    def test_forbidden_signal_rejects_visually_similar_page(self):
        nodes = (
            UiNode("1", None, text="首页", bounds=Rect(0.0, 0.9, 0.2, 1.0)),
            UiNode("2", None, text="任务中心", bounds=Rect(0.2, 0.2, 0.8, 0.3)),
        )
        _, actions = create_actions(StubSession(nodes=nodes))
        page = PageSpec(
            "example.home",
            "com.example",
            (text_target("首页", "首页"),),
            forbidden_markers=(text_target("任务页", "任务中心"),),
        )

        result = actions.match_page(page)

        self.assertFalse(result.matched)
        self.assertEqual(("任务页",), result.forbidden_markers)

    def test_visual_page_signal_runs_only_as_fallback(self):
        session = StubSession()
        profile = ObservationProfile(UiTreeSource.APPLICATION, screenshot_max_size=720)
        _, actions = create_actions(session, ocr=StubOcr(), profile=profile)
        marker = TargetSpec(
            "OCR页面",
            (LocatorSpec("OCR", LocatorKind.OCR_TEXT, "目标页", options={"mode": "exact"}),),
        )

        result = actions.match_page(PageSpec("example.ocr", "com.example", (marker,)))

        self.assertTrue(result.matched)
        self.assertEqual([False, True], [item.include_screenshot for item in session.requests])
        self.assertTrue(all(item.ui_tree_source is UiTreeSource.APPLICATION for item in session.requests))
        self.assertEqual(720, session.requests[-1].screenshot_max_size)

    def test_visual_page_fallback_reuses_tree_only_while_activity_is_unchanged(self):
        class RequestedTreeSession(StubSession):
            changed_activity = False

            def observe(self, request):
                result = super().observe(request)
                if not request.include_ui_tree:
                    activity = (ActivityInfo("com.example", "OtherActivity")
                                if self.changed_activity else result.observation.activity)
                    return replace(result, observation=replace(
                        result.observation, ui_nodes=(), activity=activity,
                    ))
                return result

        marker = TargetSpec("目标页", (LocatorSpec("OCR", LocatorKind.OCR_TEXT, "目标页"),))
        page = PageSpec("example.mixed", "com.example", (text_target("锚点", "底栏"), marker),
                        minimum_markers=2)
        for changed in (False, True):
            with self.subTest(activity_changed=changed):
                session = RequestedTreeSession(nodes=(UiNode(
                    "anchor", None, text="底栏", bounds=Rect(0, .9, .2, 1),
                ),))
                session.changed_activity = changed
                _, actions = create_actions(session, ocr=StubOcr())
                result = actions.match_page(page)
                self.assertEqual(not changed, result.matched)
                self.assertEqual([True, False], [r.include_ui_tree for r in session.requests])

    def test_failed_tree_can_fall_back_to_declared_visual_page_signal(self):
        class FailedTreeSession(StubSession):
            def observe(self, request):
                if not request.include_screenshot:
                    self.requests.append(request)
                    return ObservationResult(ActionStatus.FAILED, message="树读取失败")
                return super().observe(request)

        for fallback, package in ((True, "com.example"), (False, "com.example"), (True, "com.other")):
            with self.subTest(fallback=fallback, package=package):
                session = FailedTreeSession(package=package)
                _, actions = create_actions(session, ocr=StubOcr())
                marker = TargetSpec("OCR页面", (LocatorSpec("OCR", LocatorKind.OCR_TEXT, "目标页"),))
                result = actions.match_page(
                    PageSpec("example.ocr", "com.example", (marker,)), visual_fallback=fallback,
                )
                self.assertEqual(fallback and package == "com.example", result.matched)
                self.assertEqual([False, True] if fallback else [False],
                                 [r.include_screenshot for r in session.requests])
                if fallback:
                    self.assertFalse(session.requests[-1].include_ui_tree)


class WaitingActions:
    wait_until = ActionController.wait_until
    _wait_until = ActionController._wait_until
    wait_for_any = ActionController.wait_for_any

    def tap_resolved(self, target, *, before_input=None):
        if before_input is not None:
            before_input()
        return self._tap(target)


class RuntimeStateTest(unittest.TestCase):
    def test_daily_key_is_frozen_when_context_crosses_midnight(self):
        clock = FakeClock(datetime(2026, 9, 13, 23, 59, tzinfo=timezone.utc))
        context, _ = create_actions(StubSession(), clock=clock)
        original_key = context.daily_key("balance")

        clock.sleep(48 * 60 * 60)

        self.assertEqual(original_key, context.daily_key("balance"))

    def test_daily_action_checkpoint_is_persisted(self):
        context, _ = create_actions(StubSession())

        self.assertEqual(DailyActionStatus.NOT_STARTED, context.daily_action_status("check_in"))
        context.mark_daily_action("check_in", DailyActionStatus.PENDING_CONFIRMATION)
        self.assertEqual(
            DailyActionStatus.PENDING_CONFIRMATION,
            context.daily_action_status("check_in"),
        )

    def test_daily_action_checkpoint_reports_evidence_details(self):
        context, _ = create_actions(StubSession())

        context.mark_daily_action(
            "check_in",
            DailyActionStatus.CONFIRMED,
            evidence_target_id="签到到账提示",
            evidence_kind="explicit_success",
        )

        event = context.events.events[-1]
        self.assertEqual("action.checkpoint.changed", event.event_type)
        self.assertEqual("签到到账提示", event.data["evidence_target_id"])
        self.assertEqual("explicit_success", event.data["evidence_kind"])

    def test_uncertain_checkpoint_retains_the_submitted_stage_for_recovery(self):
        context, _ = create_actions(StubSession())
        context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION,
                                  stage_id='实际领取', target_id='领取按钮')
        context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN, reason='成功提示尚未出现')
        details = context.daily_value('action:check_in')['details']
        self.assertEqual('实际领取', details['stage_id'])
        self.assertEqual('领取按钮', details['target_id'])

    def test_device_lease_rejects_second_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "device.lock"
            first = DeviceLease(path)
            second = DeviceLease(path)
            first.acquire()
            try:
                with self.assertRaises(DeviceBusyError):
                    second.acquire()
            finally:
                first.release()

            second.acquire()
            second.release()

    def test_uncertain_check_in_is_not_clicked_twice(self):
        context, _ = create_actions(StubSession())
        spec = kuaishou_spec()
        task = CheckInTask(spec, lambda _: True)
        action_id = spec.check_in.stages[0].action_targets[0].target_id

        class CheckInActions(WaitingActions):
            def __init__(self):
                self.taps = 0
                self.current = {action_id}

            def observe_for(self, targets, *, include_screenshot):
                return Observation("device-1", ActivityInfo(spec.identity.package_name, "MainActivity"))

            def resolve_in(self, target, observation):
                if target.target_id not in self.current:
                    return ResolveResult(ResolveStatus.NOT_FOUND)
                return ResolveResult(
                    ResolveStatus.FOUND,
                    ResolvedTarget(target.target_id, "测试", Point(0.5, 0.5), 1.0, "observation"),
                )

            def needs_screenshot(self, targets):
                return False

            def resolve_many(self, targets, *, include_screenshot):
                return None

            def _tap(self, target):
                self.taps += 1
                self.current.clear()
                return True

        context.actions = CheckInActions()
        context.actions.context = context
        first = task.run(context)
        second = task.run(context)

        self.assertEqual("retryable_failure", first.status.value)
        self.assertEqual("retryable_failure", second.status.value)
        self.assertEqual(1, context.actions.taps)
        self.assertEqual(DailyActionStatus.UNCERTAIN, context.daily_action_status("check_in"))

    def test_check_in_dynamically_advances_multiple_stages(self):
        context, _ = create_actions(StubSession())
        spec = douyin_spec()
        task = CheckInTask(spec, lambda _: True)
        open_stage = next(
            stage for stage in spec.check_in.stages if stage.stage_id == "打开钱包签到页"
        )
        confirm_stage = next(
            stage for stage in spec.check_in.stages if stage.stage_id == "领取今日签到金币"
        )
        success = spec.check_in.success_targets[0]

        class MultiStageActions(WaitingActions):
            def __init__(self):
                self.states = [
                    {
                        open_stage.state_markers[0].target_id,
                        open_stage.action_targets[0].target_id,
                    },
                    {
                        confirm_stage.state_markers[0].target_id,
                        confirm_stage.action_targets[0].target_id,
                    },
                    {success.target_id},
                ]
                self.index = 0
                self.tapped = []
                self.pressed = []

            def observe_for(self, targets, *, include_screenshot):
                return Observation("device-1", ActivityInfo(spec.identity.package_name, "MainActivity"))

            def resolve_in(self, target, observation):
                if target.target_id not in self.states[self.index]:
                    return ResolveResult(ResolveStatus.NOT_FOUND)
                return ResolveResult(
                    ResolveStatus.FOUND,
                    ResolvedTarget(target.target_id, "测试", Point(0.5, 0.5), 1.0, "observation"),
                )

            def needs_screenshot(self, targets):
                return False

            def _tap(self, target):
                self.tapped.append(target.target_id)
                self.index += 1
                return True

            def press(self, key):
                self.pressed.append(key)
                return True

        context.actions = MultiStageActions()
        context.actions.context = context
        outcome = task.run(context)

        self.assertEqual("success", outcome.status.value)
        self.assertEqual(
            [open_stage.action_targets[0].target_id, confirm_stage.action_targets[0].target_id],
            context.actions.tapped,
        )
        self.assertEqual(DailyActionStatus.CONFIRMED, context.daily_action_status("check_in"))

    def test_check_in_action_takes_priority_over_passive_success(self):
        context, _ = create_actions(StubSession())
        spec = qutoutiao_spec()
        task = CheckInTask(spec, lambda _: True)
        action = spec.check_in.stages[0].action_targets[0]
        passive = spec.check_in.passive_success_targets[0]

        class PassiveSuccessActions(WaitingActions):
            def __init__(self):
                self.states = [{action.target_id, passive.target_id}, {passive.target_id}]
                self.index = 0
                self.tapped = []

            def observe_for(self, targets, *, include_screenshot):
                return Observation("device-1", ActivityInfo(spec.identity.package_name, "MainActivity"))

            def resolve_in(self, target, observation):
                if target.target_id not in self.states[self.index]:
                    return ResolveResult(ResolveStatus.NOT_FOUND)
                return ResolveResult(
                    ResolveStatus.FOUND,
                    ResolvedTarget(target.target_id, "测试", Point(0.5, 0.5), 1.0, "observation"),
                )

            def needs_screenshot(self, targets):
                return False

            def resolve_many(self, targets, *, include_screenshot):
                return None

            def _tap(self, target):
                self.tapped.append(target.target_id)
                self.index += 1
                return True

        context.actions = PassiveSuccessActions()
        context.actions.context = context
        outcome = task.run(context)

        self.assertEqual("success", outcome.status.value)
        self.assertEqual([action.target_id], context.actions.tapped)

    def test_transient_passive_check_in_state_is_not_confirmed(self):
        context, _ = create_actions(StubSession())
        spec = qutoutiao_spec()
        task = CheckInTask(spec, lambda _: True)
        passive = spec.check_in.passive_success_targets[0]

        class TransientPassiveActions(WaitingActions):
            def __init__(self):
                self.observations = 0

            def observe_for(self, targets, *, include_screenshot):
                self.observations += 1
                return Observation("device-1", ActivityInfo("com.example", "MainActivity"))

            def resolve_in(self, target, observation):
                if self.observations == 1 and target.target_id == passive.target_id:
                    return ResolveResult(
                        ResolveStatus.FOUND,
                        ResolvedTarget(
                            target.target_id,
                            "测试",
                            Point(0.5, 0.5),
                            1.0,
                            observation.observation_id,
                        ),
                    )
                return ResolveResult(ResolveStatus.NOT_FOUND)

            def needs_screenshot(self, targets):
                return False

            def resolve_many(self, targets, *, include_screenshot):
                return None

        context.actions = TransientPassiveActions()
        context.actions.context = context

        outcome = task.run(context)

        self.assertEqual(WorkflowStatus.NO_PROGRESS, outcome.status)
        self.assertIsNone(context.daily_value("check_in"))
        self.assertEqual(DailyActionStatus.NOT_STARTED, context.daily_action_status("check_in"))


class ExtensibilityTest(unittest.TestCase):
    def test_content_handler_can_be_replaced_without_changing_workflow(self):
        called = []

        def handler(context):
            called.append("audio")
            return StepOutcome.success("自定义策略完成")

        plugin = create_daily_plugin(ximalaya_spec(), content_handler=handler)
        context = SimpleNamespace(option=lambda key, default: default,
                                  timing=SimpleNamespace(clock=FakeClock()))
        definition = plugin.build_workflow(context)
        content_step = next(step for step in definition.steps if step.step_id == "浏览内容")

        outcome = content_step.handler(context)

        self.assertEqual("success", outcome.status.value)
        self.assertEqual(["audio"], called)
        self.assertEqual(1, content_step.max_attempts)
        self.assertIsNotNone(content_step.recovery)

    def test_real_observations_are_reflected_in_app_specs(self):
        douyin = douyin_spec()
        qutoutiao = qutoutiao_spec()
        fanqie_audio = fanqie_audio_spec()
        ximalaya = ximalaya_spec()

        self.assertEqual(2, douyin.navigation.home_page.minimum_markers)
        self.assertEqual(
            (douyin.navigation.home_marker, douyin.navigation.home_tab),
            douyin.navigation.home_page.markers,
        )
        self.assertTrue(
            any(
                locator.kind is LocatorKind.OCR_TEXT
                for locator in douyin.navigation.home_marker.locators
            )
        )
        self.assertTrue(
            any(
                locator.query == "推荐"
                for locator in douyin.content.feed_marker.locators
            )
        )
        self.assertIn(
            douyin.navigation.task_marker,
            douyin.navigation.home_page.forbidden_markers,
        )
        self.assertEqual(1, qutoutiao.navigation.home_page.minimum_markers)
        self.assertIn(
            qutoutiao.navigation.task_marker,
            qutoutiao.navigation.home_page.forbidden_markers,
        )
        self.assertEqual(2, fanqie_audio.navigation.home_page.minimum_markers)
        self.assertEqual(
            "番茄畅听首页频道已选中",
            fanqie_audio.navigation.home_page.markers[0].target_id,
        )
        self.assertIn(
            fanqie_audio.navigation.task_marker,
            fanqie_audio.navigation.home_page.forbidden_markers,
        )
        task_ocr = next(
            locator
            for locator in qutoutiao.navigation.task_entry.locators
            if locator.kind is LocatorKind.OCR_TEXT
        )
        self.assertEqual("exact", task_ocr.options["mode"])
        self.assertEqual("audio", ximalaya.content_kind)
        self.assertEqual("com.ximalaya.ting.lite", ximalaya.identity.package_name)

        ad_activity = qutoutiao.ad.start_markers[0]
        self.assertEqual("趣头条激励广告页面", ad_activity.target_id)
        self.assertEqual(
            {r"InciteADActivity$", r"MobRewardVideoActivity$"},
            {locator.query for locator in ad_activity.locators},
        )
        self.assertTrue(all(locator.kind is LocatorKind.ACTIVITY for locator in ad_activity.locators))
        self.assertTrue(qutoutiao.ad.exit_after_wait_with_back)
        self.assertIsNone(qutoutiao.ad_entry)
        self.assertEqual(8, qutoutiao.navigation.home_attempts)


if __name__ == "__main__":
    unittest.main()
