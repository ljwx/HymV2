import unittest

from hym.core.config import AppRunSettings, BehaviorSettings, SafetySettings
from hym.core.events import InMemoryEventSink
from hym.core.models import (
    ActionStatus,
    ActivityInfo,
    AppIdentity,
    DeviceDescriptor,
    Observation,
    ObservationResult,
    UiNode,
)
from hym.locators.hybrid import HybridLocator
from hym.runtime.actions import ActionController
from hym.runtime.behavior import BehaviorTiming
from hym.runtime.context import AppContext
from hym.runtime.safety import AppRiskDetected, AppRiskKind, SafetyLimitExceeded, detect_app_risk, risk_block_is_active
from hym.testing import DeterministicRandom, FakeClock, InMemoryStateStore


class _Session:
    descriptor = DeviceDescriptor("device-1")

    def __init__(self, observation):
        self.observation = observation

    def observe(self, request):
        return ObservationResult(ActionStatus.SUCCESS, self.observation)


class _Diagnostics:
    def capture(self, *args, **kwargs):
        return ()


class SafetyTest(unittest.TestCase):
    def _context(self, observation, *, safety=None):
        clock = FakeClock()
        random_source = DeterministicRandom()
        state = InMemoryStateStore()
        context = AppContext(
            app=AppIdentity("app", "com.example", "示例"),
            settings=AppRunSettings("app"),
            session=_Session(observation),
            timing=BehaviorTiming(BehaviorSettings(), clock, random_source),
            random_source=random_source,
            state=state,
            events=InMemoryEventSink(),
            diagnostics=_Diagnostics(),
            safety=safety,
        )
        context.actions = ActionController(context, HybridLocator(random_source))
        return context, state, clock

    def test_detects_account_restriction_from_ui_text(self):
        observation = Observation(
            "device-1",
            ActivityInfo("com.example", "Main"),
            ui_nodes=(UiNode("1", None, text="账号异常，请联系客服"),),
        )

        signal = detect_app_risk(observation)

        self.assertIsNotNone(signal)
        self.assertEqual(AppRiskKind.ACCOUNT_RESTRICTED, signal.kind)

    def test_observation_persists_risk_block_and_stops_workflow(self):
        observation = Observation(
            "device-1",
            ActivityInfo("com.example", "Main"),
            ui_nodes=(UiNode("1", None, text="操作过于频繁，请稍后再试"),),
        )
        context, state, _ = self._context(observation)

        with self.assertRaises(AppRiskDetected):
            context.actions.observe(include_ui_tree=True, include_screenshot=False)

        block = state.get(context.namespace, "runtime:risk_block")
        self.assertEqual("activity_busy", block["kind"])
        self.assertTrue(block["requires_manual_clear"])

    def test_action_hard_limit_stops_before_next_action(self):
        observation = Observation("device-1", ActivityInfo("com.example", "Main"))
        safety = SafetySettings(max_actions_per_run=1, max_taps_per_run=1)
        context, _, _ = self._context(observation, safety=safety)

        context.enforce_action_limit("tap")
        with self.assertRaises(SafetyLimitExceeded):
            context.enforce_action_limit("tap")

    def test_app_cannot_raise_global_hard_limit(self):
        observation = Observation("device-1", ActivityInfo("com.example", "Main"))
        safety = SafetySettings(max_actions_per_run=1, max_taps_per_run=10)
        context, _, _ = self._context(observation, safety=safety)
        context.settings = AppRunSettings("app", options={"max_actions_per_run": 99})

        context.enforce_action_limit("tap")
        with self.assertRaises(SafetyLimitExceeded):
            context.enforce_action_limit("tap")

    def test_generic_retry_message_is_not_a_permanent_risk_block(self):
        observation = Observation(
            "device-1",
            ActivityInfo("com.example", "Main"),
            ui_nodes=(UiNode("1", None, text="网络开小差了，请稍后再试"),),
        )

        self.assertIsNone(detect_app_risk(observation))

    def test_service_busy_expires_without_releasing_frequency_or_account_blocks(self):
        observation = Observation(
            "device-1", ActivityInfo("com.example", "Main"),
            ui_nodes=(UiNode("1", None, text="活动繁忙，请稍后再试"),),
        )
        context, state, clock = self._context(observation)
        with self.assertRaises(AppRiskDetected):
            context.actions.observe(include_ui_tree=True, include_screenshot=False)
        block = state.get(context.namespace, "runtime:risk_block")
        self.assertEqual(AppRiskKind.SERVICE_BUSY.value, block["kind"])
        self.assertFalse(block["requires_manual_clear"])
        self.assertTrue(risk_block_is_active(block, clock.now()))
        clock.sleep(1800)
        self.assertFalse(risk_block_is_active(block, clock.now()))
        for protected in (
            {"kind": "activity_busy", "requires_manual_clear": True},
            {"kind": "account_restricted", "requires_manual_clear": False, "expires_at": 0},
            {"kind": "service_busy", "requires_manual_clear": True, "expires_at": 0},
            {"kind": "service_busy", "requires_manual_clear": False},
            {"kind": "service_busy", "requires_manual_clear": False, "expires_at": float('nan')},
            {"kind": "service_busy", "requires_manual_clear": False, "expires_at": False},
        ):
            with self.subTest(block=protected):
                self.assertTrue(risk_block_is_active(protected, clock.now()))
        self.assertFalse(risk_block_is_active(None, clock.now()))

    def test_runtime_budget_starts_when_app_actually_runs(self):
        observation = Observation("device-1", ActivityInfo("com.example", "Main"))
        safety = SafetySettings(max_runtime_seconds=60)
        context, _, clock = self._context(observation, safety=safety)

        clock.sleep(3600)
        context.start_run_budget()
        context.enforce_runtime_limit()

        self.assertEqual(0, context.active_runtime_seconds())

    def test_runtime_budget_excludes_time_while_app_is_suspended(self):
        observation = Observation("device-1", ActivityInfo("com.example", "Main"))
        safety = SafetySettings(max_runtime_seconds=60)
        context, _, clock = self._context(observation, safety=safety)
        context.start_run_budget()

        clock.sleep(30)
        context.pause_run_budget()
        clock.sleep(3600)
        context.resume_run_budget()
        context.enforce_runtime_limit()
        self.assertEqual(30, context.active_runtime_seconds())

        clock.sleep(31)
        with self.assertRaises(SafetyLimitExceeded):
            context.enforce_runtime_limit()


if __name__ == "__main__":
    unittest.main()
