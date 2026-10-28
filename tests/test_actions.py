import unittest
from unittest.mock import Mock

from hym.core.config import AppRunSettings, BehaviorSettings
from hym.core.events import InMemoryEventSink
from hym.core.models import (
    ActionResult,
    ActionStatus,
    ActivityInfo,
    AppIdentity,
    DeviceDescriptor,
    ImageFrame,
    Observation,
    ObservationResult,
    OcrText,
    Point,
    Rect,
    UiTreeSource,
)
from hym.core.targets import LocatorKind, LocatorSpec, TargetSpec, ResolvedTarget, ResolveResult, ResolveStatus
from hym.locators.hybrid import HybridLocator
from hym.runtime.actions import ActionController
from hym.runtime.behavior import BehaviorTiming
from hym.runtime.context import AppContext
from hym.runtime.session import DeviceConnectionLost
from hym.testing import DeterministicRandom, FakeClock, InMemoryStateStore


class StubSession:
    descriptor = DeviceDescriptor("device-1")
    connection_exhausted = False

    def __init__(self):
        self.requests = []

    def observe(self, request):
        self.requests.append(request)
        return ObservationResult(
            ActionStatus.SUCCESS,
            Observation("device-1", ActivityInfo("com.example", "Main")),
        )

    def input_text(self, value):
        self.input_value = value
        return ActionResult.success("input_text")


class StubDiagnostics:
    def capture(self, *args, **kwargs):
        return ()


class StubOcrEngine:
    def recognize(self, frame, region=None):
        return (OcrText("签到", Rect(0.4, 0.4, 0.6, 0.6), 0.99, "测试OCR"),)


class ActionControllerTest(unittest.TestCase):
    def test_empty_tree_screenshot_failure_retries_after_poll_instead_of_capturing_twice(self):
        clock = FakeClock()
        session = StubSession()
        empty = ObservationResult(
            ActionStatus.UNAVAILABLE, retryable=False,
            metadata={'failure_kind': 'empty_visual_observation'},
        )
        ready = ObservationResult(ActionStatus.SUCCESS, Observation(
            'device-1', ActivityInfo('com.example', 'Main'),
            screenshot=ImageFrame(1, 1, b'\0\0\0'),
            ocr_texts=(OcrText('签到', Rect(.4, .4, .6, .6), .99, '测试OCR'),),
        ))
        attempts = []
        def observe(request):
            attempts.append(clock.now())
            return ready if len(attempts) == 3 else empty
        session.observe = observe
        random = DeterministicRandom()
        context = AppContext(
            app=AppIdentity('app', 'com.example', '示例'), settings=AppRunSettings('app'),
            session=session, timing=BehaviorTiming(BehaviorSettings(), clock, random),
            random_source=random, state=InMemoryStateStore(), events=InMemoryEventSink(),
            diagnostics=StubDiagnostics(),
        )
        actions = ActionController(context, HybridLocator(random, ocr_engine=StubOcrEngine()))
        result = actions.resolve(TargetSpec('签到', (
            LocatorSpec('签到OCR', LocatorKind.OCR_TEXT, '签到'),
        )), timeout=1)
        self.assertTrue(result.found)
        self.assertEqual(3, len(attempts))
        self.assertTrue(all((later - earlier).total_seconds() >= .4
                            for earlier, later in zip(attempts, attempts[1:])))

    def test_unavailable_visual_observation_emits_the_actual_cause_without_accepting_a_page(self):
        session = StubSession()
        session.observe = Mock(return_value=ObservationResult(
            ActionStatus.UNAVAILABLE, message='本次观察没有取得可用 UI 树或截图', retryable=False,
            metadata={'failure_kind': 'empty_visual_observation', 'package_name': 'com.example',
                      'activity': 'PlayerActivity', 'warnings': ('截图失败: zero bytes',)},
        ))
        random = DeterministicRandom()
        events = InMemoryEventSink()
        context = AppContext(
            app=AppIdentity('app', 'com.example', '示例'), settings=AppRunSettings('app'),
            session=session, timing=BehaviorTiming(BehaviorSettings(), FakeClock(), random),
            random_source=random, state=InMemoryStateStore(), events=events, diagnostics=StubDiagnostics(),
        )
        actions = ActionController(context, HybridLocator(random))
        self.assertIsNone(actions.observe(include_ui_tree=True, include_screenshot=True))
        session.observe.assert_called_once()
        event = next(event for event in events.events if event.event_type == 'observation.failed')
        self.assertEqual('PlayerActivity', event.data['activity'])
        self.assertEqual(('截图失败: zero bytes',), event.data['warnings'])
        self.assertTrue(event.data['include_screenshot'])

    def test_resolved_and_located_taps_share_one_dispatch_and_preserve_actual_input_evidence(self):
        for resolved_api in (False, True):
            for succeeded in (False, True):
                with self.subTest(resolved_api=resolved_api, succeeded=succeeded):
                    random = DeterministicRandom()
                    session = StubSession()
                    session.tap = Mock(return_value=(ActionResult.success('tap') if succeeded else
                                                     ActionResult.failure('tap', 'input failed', retryable=False)))
                    context = AppContext(
                        app=AppIdentity('app', 'com.example', '示例'), settings=AppRunSettings('app'),
                        session=session, timing=BehaviorTiming(BehaviorSettings(), FakeClock(), random),
                        random_source=random, state=InMemoryStateStore(), events=InMemoryEventSink(),
                        diagnostics=StubDiagnostics(),
                    )
                    actions = ActionController(context, HybridLocator(random))
                    resolved = ResolvedTarget('claim', 'ocr', Point(.27, .64), .9, 'before-submit',
                                              bounds=Rect(.10, .60, .45, .68))
                    actions.resolve = Mock(return_value=ResolveResult(ResolveStatus.FOUND, resolved))
                    result = (actions.tap_resolved(resolved) if resolved_api else actions.tap_target(
                        TargetSpec('claim', (LocatorSpec('ocr', LocatorKind.OCR_TEXT, '领取'),))))
                    self.assertEqual(succeeded, result)
                    session.tap.assert_called_once()
                    self.assertEqual([], session.requests)
                    evidence = context.diagnostic_metadata('daily', 'signin', 'failure', 1)['recent_input_actions']
                    self.assertEqual(1, len(evidence))
                    point, duration = session.tap.call_args.args
                    self.assertEqual({'x': point.x, 'y': point.y}, evidence[0]['point'])
                    self.assertEqual(duration, evidence[0]['duration_seconds'])
                    self.assertEqual('before-submit', evidence[0]['observation_id'])
                    self.assertEqual(succeeded, evidence[0]['status'] == 'success')
                    self.assertEqual(1, sum(e.event_type == 'action.tap.finished' for e in context.events.events))

    def test_observation_aborts_after_device_reconnect_is_exhausted(self):
        class DisconnectedSession(StubSession):
            connection_exhausted = True

            def observe(self, request):
                return ObservationResult(
                    ActionStatus.UNAVAILABLE,
                    message="设备连接不可用",
                    retryable=True,
                )

        clock = FakeClock()
        random_source = DeterministicRandom()
        context = AppContext(
            app=AppIdentity("app", "com.example", "示例"),
            settings=AppRunSettings("app"),
            session=DisconnectedSession(),
            timing=BehaviorTiming(BehaviorSettings(), clock, random_source),
            random_source=random_source,
            state=InMemoryStateStore(),
            events=InMemoryEventSink(),
            diagnostics=StubDiagnostics(),
        )
        actions = ActionController(context, HybridLocator(random_source))

        with self.assertRaises(DeviceConnectionLost):
            actions.observe(include_ui_tree=False, include_screenshot=False)

    def test_activity_only_target_does_not_request_ui_tree(self):
        clock = FakeClock()
        random_source = DeterministicRandom()
        session = StubSession()
        context = AppContext(
            app=AppIdentity("app", "com.example", "示例"),
            settings=AppRunSettings("app"),
            session=session,
            timing=BehaviorTiming(BehaviorSettings(), clock, random_source),
            random_source=random_source,
            state=InMemoryStateStore(),
            events=InMemoryEventSink(),
            diagnostics=StubDiagnostics(),
        )
        actions = ActionController(context, HybridLocator(random_source))
        target = TargetSpec(
            "页面",
            (
                LocatorSpec(
                    "Activity",
                    LocatorKind.ACTIVITY,
                    "Main",
                    options={"mode": "exact"},
                ),
            ),
        )

        actions.resolve(target, timeout=0)

        self.assertFalse(session.requests[0].include_ui_tree)
        self.assertFalse(session.requests[0].include_screenshot)

    def test_text_input_log_contains_only_length(self):
        clock = FakeClock()
        random_source = DeterministicRandom()
        session = StubSession()
        events = InMemoryEventSink()
        context = AppContext(
            app=AppIdentity("app", "com.example", "示例"),
            settings=AppRunSettings("app"),
            session=session,
            timing=BehaviorTiming(BehaviorSettings(), clock, random_source),
            random_source=random_source,
            state=InMemoryStateStore(),
            events=events,
            diagnostics=StubDiagnostics(),
        )
        actions = ActionController(context, HybridLocator(random_source))

        self.assertTrue(actions.input_text("不写入日志的正文"))

        event = events.events[-1]
        self.assertEqual({"text_length": 8}, event.data)
        self.assertNotIn("不写入日志的正文", event.message)

    def test_target_can_select_system_tree(self):
        clock = FakeClock()
        random_source = DeterministicRandom()
        session = StubSession()
        context = AppContext(
            app=AppIdentity("app", "com.example", "示例"),
            settings=AppRunSettings("app"),
            session=session,
            timing=BehaviorTiming(BehaviorSettings(), clock, random_source),
            random_source=random_source,
            state=InMemoryStateStore(),
            events=InMemoryEventSink(),
            diagnostics=StubDiagnostics(),
        )
        actions = ActionController(context, HybridLocator(random_source))
        target = TargetSpec(
            "任务页",
            (LocatorSpec("文本", LocatorKind.UI_TEXT, "任务中心"),),
            metadata={"ui_tree_source": "system"},
        )

        actions.resolve(target, timeout=0)

        self.assertEqual(UiTreeSource.SYSTEM, session.requests[0].ui_tree_source)

    def test_disabled_ocr_does_not_trigger_screenshot(self):
        clock = FakeClock()
        random_source = DeterministicRandom()
        session = StubSession()
        context = AppContext(
            app=AppIdentity("app", "com.example", "示例"),
            settings=AppRunSettings("app"),
            session=session,
            timing=BehaviorTiming(BehaviorSettings(), clock, random_source),
            random_source=random_source,
            state=InMemoryStateStore(),
            events=InMemoryEventSink(),
            diagnostics=StubDiagnostics(),
        )
        locator = HybridLocator(random_source)
        actions = ActionController(context, locator)
        target = TargetSpec(
            "签到",
            (
                LocatorSpec("文本", LocatorKind.UI_TEXT, "签到"),
                LocatorSpec("OCR", LocatorKind.OCR_TEXT, "签到"),
            ),
        )

        result = actions.resolve(target, timeout=0)

        self.assertFalse(result.found)
        self.assertFalse(actions.needs_screenshot((target,)))
        self.assertEqual(1, len(session.requests))
        self.assertFalse(session.requests[0].include_screenshot)

    def test_ocr_runs_before_coordinate_fallback(self):
        clock = FakeClock()
        random_source = DeterministicRandom()
        session = StubSession()
        original_observe = session.observe

        def observe(request):
            result = original_observe(request)
            if request.include_screenshot:
                return ObservationResult(
                    ActionStatus.SUCCESS,
                    Observation(
                        "device-1",
                        ActivityInfo("com.example", "Main"),
                        screenshot=ImageFrame(1, 1, b"\x00\x00\x00", "BGR"),
                    ),
                )
            return result

        session.observe = observe
        context = AppContext(
            app=AppIdentity("app", "com.example", "示例"),
            settings=AppRunSettings("app"),
            session=session,
            timing=BehaviorTiming(BehaviorSettings(), clock, random_source),
            random_source=random_source,
            state=InMemoryStateStore(),
            events=InMemoryEventSink(),
            diagnostics=StubDiagnostics(),
        )
        actions = ActionController(context, HybridLocator(random_source, ocr_engine=StubOcrEngine()))
        target_spec = TargetSpec(
            "签到",
            (
                LocatorSpec("文本", LocatorKind.UI_TEXT, "签到", priority=20),
                LocatorSpec("OCR", LocatorKind.OCR_TEXT, "签到", priority=80),
                LocatorSpec(
                    "坐标",
                    LocatorKind.COORDINATE,
                    priority=200,
                    options={"point": (0.8, 0.8)},
                ),
            ),
        )

        result = actions.resolve(target_spec, timeout=0)

        self.assertTrue(result.found)
        self.assertEqual("OCR", result.target.strategy_id)
        self.assertEqual([False, True], [request.include_screenshot for request in session.requests])


if __name__ == "__main__":
    unittest.main()
