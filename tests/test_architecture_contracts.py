import json
from dataclasses import replace
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from hym.adapters.local import AtomicJsonStateStore, StateReadError
from hym.apps.app_specs.douyin import DouyinTaskPageNavigator, douyin_spec
from hym.apps.app_specs.hongguo_short_drama import hongguo_short_drama_spec
from hym.apps.app_specs.hongguo_comic import hongguo_comic_spec
from hym.apps.app_specs.xifan_theater import xifan_theater_spec
from hym.apps.app_specs.fanqie_novel import FanqieNovelContentTask, fanqie_novel_spec
from hym.apps.targets import coordinate_locator, ocr_locator, target, text_locator
from hym.core.config import AppRunSettings, BehaviorSettings, InterruptionSettings, SafetySettings
from hym.core.events import InMemoryEventSink
from hym.core.models import ActionResult, ActionStatus, ActivityInfo, AppIdentity, DeviceDescriptor, ImageFrame, Observation, ObservationResult, OcrText, Point, Rect, SwipeGesture, UiNode, WorkflowStatus
from hym.core.navigation import NavigationResult, NavigationStatus
from hym.core.targets import ResolveStatus
from hym.locators.hybrid import HybridLocator
from hym.runtime.behavior import BehaviorTiming
from hym.runtime.actions import ActionController
from hym.runtime.context import AppContext, DailyActionStatus
from hym.runtime.action_records import ActionRecordError
from hym.runtime.navigation import NavigationController
from hym.runtime.navigation_budget import NavigationDeadlineExceeded
from hym.runtime.diagnostics import DiagnosticsService
from hym.runtime.rewards import CheckInTask
from hym.runtime.supervisor import run_supervised
from hym.runtime.safety import SafetyLimitExceeded
from hym.runtime.runner import DeviceWorker
from hym.runtime.workflow import StepDefinition, StepOutcome, WorkflowDefinition, WorkflowExecutor
from hym.testing import DeterministicRandom, FakeClock, InMemoryStateStore


def make_context():
    return AppContext(
        app=AppIdentity("test", "com.test", "测试"), settings=AppRunSettings("test"),
        session=SimpleNamespace(descriptor=DeviceDescriptor("device")),
        timing=BehaviorTiming(BehaviorSettings(), FakeClock(), DeterministicRandom()),
        random_source=DeterministicRandom(), state=InMemoryStateStore(),
        events=InMemoryEventSink(), diagnostics=SimpleNamespace(capture=Mock(return_value=())),
    )


def test_nested_navigation_shares_remaining_time_and_stops_before_restart():
    context = make_context()
    context.settings = replace(context.settings, options={"navigation_timeout_seconds": 3})
    context.session = Mock(descriptor=DeviceDescriptor("device"))
    context.actions = ActionController(context, HybridLocator(context.random))
    navigation = NavigationController(douyin_spec())
    started = context.timing.clock.now()

    def reach_task(self, current, **kwargs):
        current.timing.sleep(1)
        self.recover_home(current)
        pytest.fail("超时后不应返回业务路径")

    def slow_home(self, current, **kwargs):
        current.timing.sleep(5)
        return False

    # 保留真实装饰器，替换内部页面路径，验证嵌套失败不能再启动恢复。
    from hym.runtime.navigation_budget import navigation_operation
    with patch.object(NavigationController, "_go_task_page", reach_task), patch.object(
        NavigationController, "go_home", navigation_operation(slow_home),
    ):
        assert navigation.go_task_page(context) is False

    assert (context.timing.clock.now() - started).total_seconds() == 3
    context.session.stop_app.assert_not_called()
    context.session.start_app.assert_not_called()
    assert [event.event_type for event in context.events.events].count("navigation.budget.exhausted") == 1
    assert context.navigation_budget.deadline is None
    context.timing.sleep(4)  # 导航退出后不影响阅读和奖励倒计时。
    assert (context.timing.clock.now() - started).total_seconds() == 7


def test_slow_device_locator_floor_cannot_extend_navigation_budget():
    context = make_context()
    context.settings = replace(context.settings, options={"locator_timeout_seconds": 8})
    context.session = Mock(descriptor=DeviceDescriptor("device"), connection_exhausted=False)
    context.session.observe.return_value = ObservationResult(
        ActionStatus.SUCCESS, Observation("device", ActivityInfo("com.test")),
    )
    context.actions = ActionController(context, HybridLocator(context.random))
    started = context.timing.clock.now()
    with pytest.raises(NavigationDeadlineExceeded), context.navigation_budget.scope("任务页", 2):
        context.actions.tap_target(target("延迟按钮", text_locator("原生", "领取")), timeout=1)
    assert (context.timing.clock.now() - started).total_seconds() == 2
    context.session.tap.assert_not_called()


@pytest.mark.parametrize('diagnostic_failure', [False, True])
def test_navigation_timeout_saves_the_last_observation_without_another_device_read(diagnostic_failure):
    context = make_context()
    context.settings = replace(context.settings, options={"navigation_timeout_seconds": 2})
    observation = Observation("device", ActivityInfo("com.test"))
    context.session = Mock(descriptor=DeviceDescriptor("device"), connection_exhausted=False)
    context.session.observe.return_value = ObservationResult(ActionStatus.SUCCESS, observation)
    context.actions = ActionController(context, HybridLocator(context.random))
    if diagnostic_failure:
        context.diagnostics.capture.side_effect = OSError('证据写入失败')

    def stuck(self, current, **kwargs):
        current.actions.observe(include_ui_tree=True, include_screenshot=False)
        current.timing.sleep(3)

    with patch.object(NavigationController, "_go_task_page", stuck):
        assert NavigationController(douyin_spec()).go_task_page(context) is False
    assert context.session.observe.call_count == 1
    context.diagnostics.capture.assert_called_once()
    assert context.diagnostics.capture.call_args.kwargs['observation'] is observation
    assert sum(e.event_type == 'navigation.budget.exhausted' for e in context.events.events) == 1
    event = next(e for e in context.events.events if e.event_type == 'navigation.budget.exhausted')
    assert event.data.get('diagnostic_error') == ('证据写入失败' if diagnostic_failure else None)
    with context.navigation_budget.scope('下一次导航', 2):
        assert context.navigation_budget.last_observation is None


def test_exhausted_navigation_also_retains_its_original_frame_and_reuses_evidence():
    from hym.runtime.navigation_budget import capture_navigation_failure
    context = make_context()
    observation = Observation('device', ActivityInfo('com.test'))
    context.session = Mock(descriptor=DeviceDescriptor('device'), connection_exhausted=False)
    context.session.observe.return_value = ObservationResult(ActionStatus.SUCCESS, observation)
    context.actions = ActionController(context, HybridLocator(context.random))
    def exhausted(self, current, **kwargs):
        current.actions.observe(include_ui_tree=True, include_screenshot=False)
        current.actions.resolve_in(target('missing target', text_locator('missing text', '不存在的目标')), observation)
        current.recent_input_actions.append({'target_id': 'prior input', 'status': 'success'})
        return NavigationResult(NavigationStatus.EXHAUSTED, '无法恢复来源页')
    with patch.object(NavigationController, '_go_task_page', exhausted):
        assert not NavigationController(douyin_spec()).go_task_page(context)
    capture_navigation_failure(context, operation='外层相同恢复链')
    assert context.session.observe.call_count == 1
    context.diagnostics.capture.assert_called_once()
    assert context.diagnostics.capture.call_args.kwargs['observation'] is observation
    metadata = context.diagnostics.capture.call_args.kwargs['metadata']
    assert metadata['recent_locator_attempts'][-1]['observation_id'] == observation.observation_id
    assert metadata['recent_locator_attempts'][-1]['found'] is False
    assert metadata['recent_input_actions'][-1]['target_id'] == 'prior input'
    event = next(e for e in context.events.events if e.event_type == 'navigation.task.failed')
    assert event.data['navigation_status'] == 'exhausted'
    assert event.data['observation_id'] == observation.observation_id


def test_late_observation_cannot_cause_input_after_navigation_expiry():
    context = make_context()
    context.session = Mock(descriptor=DeviceDescriptor("device"), connection_exhausted=False)
    def observe(request):
        context.timing.clock.sleep(4)  # 模拟不能中断的设备调用。
        return ObservationResult(ActionStatus.SUCCESS, Observation(
            "device", ActivityInfo("com.test"),
            ui_nodes=(UiNode("claim", None, text="领取", bounds=Rect(.1, .1, .3, .3)),),
        ))
    context.session.observe.side_effect = observe
    context.actions = ActionController(context, HybridLocator(context.random))
    with pytest.raises(NavigationDeadlineExceeded), context.navigation_budget.scope("任务页", 2):
        context.actions.tap_target(target("按钮", text_locator("原生", "领取")), timeout=1)
    context.session.tap.assert_not_called()


def test_restart_does_not_launch_app_when_home_input_consumed_budget():
    context = make_context()
    context.settings = replace(context.settings, options={"navigation_timeout_seconds": 2})
    context.session = Mock(descriptor=DeviceDescriptor("device"))
    def press(key):
        context.timing.clock.sleep(3)
        return ActionResult.success("press")
    context.session.press.side_effect = press
    context.actions = ActionController(context, HybridLocator(context.random))
    assert NavigationController(douyin_spec()).restart_app(context) is False
    context.session.start_app.assert_not_called()


def test_navigation_native_ready_target_returns_without_extra_wait():
    context = make_context()
    context.session = Mock(descriptor=DeviceDescriptor("device"), connection_exhausted=False)
    context.session.observe.return_value = ObservationResult(ActionStatus.SUCCESS, Observation(
        "device", ActivityInfo("com.test"),
        ui_nodes=(UiNode("claim", None, text="领取", bounds=Rect(.1, .1, .3, .3)),),
    ))
    context.actions = ActionController(context, HybridLocator(context.random))
    started = context.timing.clock.now()
    with context.navigation_budget.scope("任务页", 2):
        assert context.actions.resolve(target("按钮", text_locator("原生", "领取")), timeout=8).found
    assert context.timing.clock.now() == started
    assert context.session.observe.call_count == 1


def test_legacy_completion_migrates_without_replaying_and_preserves_evidence():
    context = make_context()
    old = {"value": True, "recorded_at": "2026-10-17T08:00:00+08:00"}
    context.state.set(context.namespace, context.daily_key("check_in"), old)
    assert context.daily_action_status("check_in") is DailyActionStatus.CONFIRMED
    record = context.daily_value("action:check_in")
    assert record["schema_version"] == 1
    assert record["completed_at"] == old["recorded_at"]
    assert record["details"]["legacy_confirmation"] == old
    assert record["submission_attempts"] == 0
    assert context.state.get(context.namespace, context.daily_key("check_in")) == old


def test_pending_canonical_record_wins_over_stale_legacy_completion_and_migrates_retry():
    context = make_context()
    context.state.set(context.namespace, context.daily_key("check_in"), {"value": True})
    context.state.set(context.namespace, context.daily_key("check_in_pending_retried"), {"value": True})
    context.state.set(context.namespace, context.daily_key("action:check_in"), {
        "status": "pending_confirmation", "details": {"stage_id": "领取"},
    })
    record = context.daily_value("action:check_in")
    assert record["status"] == "pending_confirmation"
    assert record["correction_attempts"] == 1
    assert record["submission_attempts"] == 0
    assert record["legacy_submission_count_unknown"] is True
    assert context.daily_value("check_in") is None
    assert context.daily_value("check_in_pending_retried")["value"] is True


def test_correction_is_one_atomic_write_and_survives_following_submissions(tmp_path):
    context = make_context()
    path = tmp_path / "state.json"
    context.state = AtomicJsonStateStore(path)
    context.mark_daily_action("check_in", DailyActionStatus.PENDING_CONFIRMATION, stage_id="领取")
    context.mark_daily_action("check_in", DailyActionStatus.UNCERTAIN, reason="未见成功凭据")
    with patch.object(context.state, "set", wraps=context.state.set) as save:
        context.action_records.correct("check_in", evidence_target_id="今日可签到")
    assert save.call_count == 1
    context.mark_daily_action("check_in", DailyActionStatus.PENDING_CONFIRMATION, stage_id="补交")
    context.mark_daily_action("check_in", DailyActionStatus.UNCERTAIN, reason="网络延迟")
    context.state = AtomicJsonStateStore(path)  # 模拟进程重启，不能丢掉额度或提交证据。
    record = context.daily_value("action:check_in")
    assert record["correction_attempts"] == 1
    assert record["submission_attempts"] == 2
    assert record["details"]["stage_id"] == "补交"
    assert record["last_correction"]["evidence_target_id"] == "今日可签到"
    assert context.daily_value("check_in") is None


@pytest.mark.parametrize("record", [None, {}, {"schema_version": 2, "status": "confirmed"},
                                          {"schema_version": 1, "status": "uncertain", "correction_attempts": True}])
def test_invalid_versioned_action_record_is_preserved_and_cannot_be_overwritten(record):
    context = make_context()
    key = context.daily_key("action:check_in")
    context.state.set(context.namespace, key, record)
    assert context.daily_action_status("check_in") is DailyActionStatus.UNCERTAIN
    with pytest.raises(ActionRecordError):
        context.mark_daily_action("check_in", DailyActionStatus.PENDING_CONFIRMATION)
    with pytest.raises(ActionRecordError):
        context.action_records.correct("check_in")
    assert context.state.get(context.namespace, key) == record


@pytest.mark.parametrize("legacy", [False, "done", {"value": False}, {"value": 1}])
def test_ambiguous_legacy_value_never_becomes_confirmation(legacy):
    context = make_context()
    context.state.set(context.namespace, context.daily_key("check_in"), legacy)
    assert context.daily_action_status("check_in") is DailyActionStatus.UNCERTAIN
    assert context.daily_value("check_in") is None


def test_versioned_action_read_does_not_reload_legacy_keys():
    context = make_context()
    context.mark_daily_action("check_in", DailyActionStatus.CONFIRMED, evidence="明日签到可领")
    with patch.object(context.state, "get", wraps=context.state.get) as read:
        assert context.daily_value("check_in")["value"] is True
    assert read.call_count == 1


def test_ad_cleanup_inside_navigation_obeys_remaining_budget():
    from hym.runtime.ads import _wait_for_completion
    context = make_context()
    with pytest.raises(NavigationDeadlineExceeded), context.navigation_budget.scope("导航广告收尾", 2):
        _wait_for_completion(context, replace(
            douyin_spec().ad, completion_markers=(), exit_ready_markers=(), completion_wait_seconds=50,
        ))
    assert context.timing.clock.sleeps == [2]


@pytest.mark.parametrize("module", ["hym.apps.specs", "hym.runtime.rewards", "hym.runtime.actions", "hym.runtime.video"])
def test_runtime_modules_import_in_fresh_process_without_loading_registry(module):
    code = f"import {module}; import sys; assert 'hym.apps.registry' not in sys.modules"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=Path(__file__).resolve().parents[1])
    assert result.returncode == 0, result.stderr


def test_device_worker_does_not_import_concrete_apps_or_legacy_runtime():
    code = """
import sys
from hym.runtime.runner import DeviceWorker
assert not any(name.startswith("hym.apps.app_specs.") for name in sys.modules)
assert "device.DeviceManager" not in sys.modules
"""
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                            cwd=Path(__file__).resolve().parents[1])
    assert result.returncode == 0, result.stderr


def test_lazy_public_imports_still_support_existing_callers():
    from hym.apps import AppRegistry, create_default_registry
    from hym.apps.app_specs import kuaishou_spec
    assert isinstance(create_default_registry(), AppRegistry)
    assert kuaishou_spec().identity.app_id == "kuaishou"


@pytest.mark.parametrize("fallback", ["coordinate", "ocr"])
def test_cached_fallback_never_masks_reappearing_native_control(fallback):
    locator = HybridLocator(DeterministicRandom())
    weak = coordinate_locator("坐标", Point(.8, .8)) if fallback == "coordinate" else ocr_locator("OCR", "领取")
    goal = target("领奖", text_locator("原生", "领取"), weak)
    first = Observation("device", ActivityInfo("com.test"),
                        ocr_texts=(OcrText("领取", Rect(.1, .1, .2, .2), .9, "fake"),))
    assert locator.resolve(goal, first).target.strategy_id == weak.strategy_id
    second = replace(first, ui_nodes=(UiNode("native", None, text="领取", bounds=Rect(.4, .4, .6, .6)),))
    resolved = locator.resolve(goal, second)
    assert resolved.target.strategy_id == "原生"
    assert resolved.target.point == Point(.5, .5)


def test_ocr_cache_reuses_current_observation_and_evicts_old_ones():
    ocr = Mock()
    ocr.recognize.return_value = (OcrText("领取", Rect(.1, .1, .2, .2), .9, "fake"),)
    locator = HybridLocator(DeterministicRandom(), ocr_engine=ocr)
    goal = target("领奖", ocr_locator("OCR", "领取"))
    observations = [Observation("device", ActivityInfo("com.test"),
                                screenshot=ImageFrame(1, 1, b"\x00", "GRAY")) for _ in range(6)]
    for observation in observations:
        locator.resolve(goal, observation)
        locator.resolve(goal, observation)
    assert ocr.recognize.call_count == 6
    locator.resolve(goal, observations[0])
    assert ocr.recognize.call_count == 7


def test_foreign_package_cannot_confirm_or_submit_same_named_sign_in():
    spec = douyin_spec()
    task = CheckInTask(spec, Mock(return_value=True))
    context = make_context()
    context.actions = SimpleNamespace(resolve_in=Mock())
    for package in ("com.android.launcher", "com.ad.sdk", ""):
        result = task._match_state(context, spec.check_in, spec.check_in.stages,
                                   Observation("device", ActivityInfo(package)), committed=True)
        assert result is None
    context.actions.resolve_in.assert_not_called()


def test_single_run_business_failure_is_never_replayed_by_supervisor():
    process = Mock(exitcode=2)
    process.is_alive.return_value = False
    process_context = Mock()
    process_context.Process.return_value = process
    settings = SimpleNamespace(
        devices=(SimpleNamespace(descriptor=DeviceDescriptor("device"), apps=()),),
        processes=SimpleNamespace(restart_limit=3, monitor_interval_seconds=.01),
    )
    with patch("hym.runtime.supervisor.load_runtime_settings", return_value=settings), patch(
        "hym.runtime.supervisor.multiprocessing.get_context", return_value=process_context,
    ):
        assert run_supervised("config.json", once=True) == 2
    process.start.assert_called_once()


@pytest.mark.parametrize("contents", ["{", "[]", "null", '{"device": 3}'])
def test_unreadable_state_is_preserved_and_cannot_be_overwritten(tmp_path, contents):
    path = tmp_path / "state.json"
    path.write_text(contents)
    store = AtomicJsonStateStore(path)
    with pytest.raises(StateReadError):
        store.get("device", "check_in")
    with pytest.raises(StateReadError):
        store.set("device", "check_in", "new")
    assert path.read_text() == contents


def test_missing_state_can_still_be_initialized(tmp_path):
    store = AtomicJsonStateStore(tmp_path / "new.json")
    assert store.get("device", "key") is None
    store.set("device", "key", True)
    assert store.get("device", "key") is True


@pytest.mark.parametrize("record", ["broken", {"status": "unknown"}, {"recorded_at": "yesterday"}])
def test_invalid_action_record_becomes_uncertain_instead_of_new_submission(record):
    context = make_context()
    context.state.set(context.namespace, context.daily_key("action:check_in"), record)
    assert context.daily_action_status("check_in") is DailyActionStatus.UNCERTAIN


def test_failed_recovery_does_not_lose_original_failure_or_abort_next_task():
    context = make_context()
    recovery = Mock(side_effect=OSError("恢复失败"))
    failure = Mock(return_value=StepOutcome.failure("原始入口缺失"))
    next_task = Mock(return_value=StepOutcome.success())
    result = WorkflowExecutor().run(context, "daily", "任务", (
        StepDefinition("领取", "领取", failure, max_attempts=3, recovery=recovery),
        StepDefinition("余额", "余额", next_task),
    ))
    failure.assert_called_once()
    recovery.assert_called_once()
    next_task.assert_called_once()
    assert result.steps[0].message == "原始入口缺失"
    assert result.steps[0].status is WorkflowStatus.RETRYABLE_FAILURE


def test_final_failure_does_not_run_another_recovery_chain():
    context = make_context()
    recovery = Mock()
    result = WorkflowExecutor().run(context, "daily", "任务", (
        StepDefinition("领取", "领取", lambda _: StepOutcome.failure("入口缺失"), max_attempts=2, recovery=recovery),
    ))
    assert result.steps[0].attempts == 2
    recovery.assert_called_once()


def test_diagnostic_storage_failure_cannot_turn_business_result_into_exception():
    context = make_context()
    artifacts = Mock()
    artifacts.save_bytes.side_effect = OSError("磁盘不可写")
    observation = Observation("device", ActivityInfo("com.test"))
    session = Mock()
    session.observe.return_value = SimpleNamespace(succeeded=True, observation=observation)
    context.diagnostics = DiagnosticsService(session, artifacts)
    subsequent = Mock(return_value=StepOutcome.success())
    result = WorkflowExecutor().run(context, "daily", "任务", (
        StepDefinition("领取", "领取", lambda _: StepOutcome.failure("业务失败", retryable=False)),
        StepDefinition("余额", "余额", subsequent),
    ))
    assert result.steps[0].message == "业务失败"
    assert result.steps[0].status is WorkflowStatus.FATAL
    subsequent.assert_called_once()


def test_app_navigation_cannot_restart_after_shared_budget_exhausted():
    navigation = Mock()
    navigation.go_task_page.return_value = False
    assert not DouyinTaskPageNavigator(douyin_spec(), navigation)(make_context())
    navigation.hard_restart_app.assert_not_called()
    navigation.go_task_page.assert_called_once()


@pytest.mark.parametrize("spec_factory", [hongguo_short_drama_spec, hongguo_comic_spec, xifan_theater_spec])
@pytest.mark.parametrize("checkpoint", [DailyActionStatus.PENDING_CONFIRMATION, DailyActionStatus.UNCERTAIN, DailyActionStatus.CONFIRMED])
@pytest.mark.parametrize("button_visible", [True, False])
def test_signin_never_replays_pending_commit_or_confirms_button_disappearance(spec_factory, checkpoint, button_visible):
    spec = spec_factory()
    if checkpoint is DailyActionStatus.CONFIRMED:
        spec = replace(spec, check_in=replace(spec.check_in, revalidate_cached=True))
    context = make_context()
    context.app = spec.identity
    context.settings = AppRunSettings(spec.identity.app_id, options={"check_in_state_timeout_seconds": 0})
    observation = Observation("device", ActivityInfo(spec.identity.package_name), ui_nodes=(
        (UiNode("claim", None, text="立即签到领100金币", bounds=Rect(.2, .56, .8, .65)),)
        if button_visible else ()
    ))
    context.session = Mock(descriptor=DeviceDescriptor("device"), connection_exhausted=False)
    context.session.observe.return_value = ObservationResult(ActionStatus.SUCCESS, observation)
    context.actions = ActionController(context, HybridLocator(context.random))
    context.mark_daily_action("check_in", checkpoint, workflow_id="daily", step_id="每日签到")
    if button_visible:
        assert any(context.actions.resolve(goal, timeout=0).found
                   for stage in spec.check_in.stages if stage.commit_action for goal in stage.action_targets)

    outcome = CheckInTask(spec, lambda _: True).run(context)

    context.session.tap.assert_not_called()
    assert outcome.status is WorkflowStatus.RETRYABLE_FAILURE
    assert context.daily_value("check_in") is None
    assert context.daily_action_status("check_in") is DailyActionStatus.UNCERTAIN


def test_revalidating_legacy_confirmation_does_not_report_a_new_submission():
    spec = hongguo_short_drama_spec()
    spec = replace(spec, check_in=replace(spec.check_in, revalidate_cached=True))
    context = make_context()
    context.app = spec.identity
    context.session = Mock(descriptor=DeviceDescriptor("device"), connection_exhausted=False)
    context.session.observe.return_value = ObservationResult(ActionStatus.SUCCESS, Observation(
        "device", ActivityInfo(spec.identity.package_name),
        ui_nodes=(UiNode("done", None, text="明日签到可领", bounds=Rect(.2, .3, .7, .4)),),
    ))
    context.actions = ActionController(context, HybridLocator(context.random))
    context.mark_daily_action("check_in", DailyActionStatus.CONFIRMED, workflow_id="daily", step_id="每日签到")

    result = CheckInTask(spec, lambda _: True).run(context)

    assert result.status is WorkflowStatus.ALREADY_DONE
    context.session.tap.assert_not_called()
    assert context.daily_value("check_in")["value"] is True


def test_resolve_uses_bounded_visual_polling_and_native_controls_win_regardless_of_priority():
    context = make_context()
    requests = []
    started = context.timing.clock.now()

    def observe(request):
        requests.append(request)
        ready = (context.timing.clock.now() - started).total_seconds() >= 4
        return ObservationResult(ActionStatus.SUCCESS, Observation(
            "device", ActivityInfo("com.test"),
            ui_nodes=(UiNode("ready", None, text="领取", bounds=Rect(.2, .2, .4, .4)),) if ready else (),
            screenshot=ImageFrame(1, 1, b"\x00", "GRAY") if request.include_screenshot else None,
        ))

    context.session = Mock(descriptor=DeviceDescriptor("device"), connection_exhausted=False)
    context.session.observe.side_effect = observe
    context.actions = ActionController(context, HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=lambda _: ())))
    goal = target("延迟领取", text_locator("原生", "领取", priority=90), ocr_locator("OCR", "领取", priority=1))

    result = context.actions.resolve(goal, timeout=5)

    assert result.found and result.target.strategy_id == "原生"
    assert sum(request.include_screenshot for request in requests) == 2
    assert 4 <= (context.timing.clock.now() - started).total_seconds() < 5


def test_custom_horizontal_gesture_obeys_shared_action_limit():
    context = make_context()
    context.safety = SafetySettings(max_swipes_per_run=1)
    context.session = Mock(descriptor=DeviceDescriptor("device"))
    context.session.swipe.return_value = ActionResult.success("swipe")
    actions = ActionController(context, HybridLocator(context.random))
    gesture = SwipeGesture(Point(.8, .5), Point(.2, .5), .3)

    assert actions.swipe(gesture)
    with pytest.raises(SafetyLimitExceeded):
        actions.swipe(gesture)
    context.session.swipe.assert_called_once_with(gesture)


def test_failed_novel_page_turn_cannot_count_more_pages():
    spec = fanqie_novel_spec()
    spec = replace(spec, content=replace(spec.news, detail_marker=target("正文页", text_locator("正文", "正文"))))
    context = make_context()
    context.app = spec.identity
    context.settings = AppRunSettings(spec.identity.app_id)
    context.step_progress("浏览内容").update(target_pages=3, next_page=1, content_kind="novel")
    context.session = Mock(descriptor=DeviceDescriptor("device"), connection_exhausted=False)
    context.session.observe.return_value = ObservationResult(ActionStatus.SUCCESS, Observation(
        "device", ActivityInfo(spec.identity.package_name),
        ui_nodes=(UiNode("page", None, text="正文", bounds=Rect(.1, .2, .9, .8)),),
    ))
    context.session.swipe.return_value = ActionResult.failure("swipe", "输入失败")
    context.session.press.return_value = ActionResult.success("press")
    context.actions = ActionController(context, HybridLocator(context.random))
    navigation = Mock()

    outcome = FanqieNovelContentTask(spec, navigation).run(context)

    assert outcome.status is WorkflowStatus.PARTIAL
    assert outcome.outputs["pages"] == 1
    assert outcome.outputs["requested_pages"] == 3
    context.session.swipe.assert_called_once()
    navigation.go_home.assert_not_called()


@pytest.mark.parametrize("status,expected,failed,partial", [
    (WorkflowStatus.PARTIAL, "partial", 0, 1),
    (WorkflowStatus.RETRYABLE_FAILURE, "failed", 1, 0),
    (WorkflowStatus.FATAL, "failed", 1, 0),
])
def test_device_cycle_preserves_partial_result_and_real_failure(status, expected, failed, partial):
    context = make_context()
    context.session = Mock(descriptor=DeviceDescriptor("device"), connection_exhausted=False)
    context.session.unlock.return_value = ActionResult.success("unlock")
    context.actions = SimpleNamespace()
    workflow = WorkflowDefinition("daily", "任务", (
        StepDefinition("浏览", "浏览", lambda _: StepOutcome(status, "实际结果")),
    ))
    plugin = SimpleNamespace(spec=SimpleNamespace(identity=context.app, display_name="测试"),
                             build_workflow=lambda _: workflow)
    worker = object.__new__(DeviceWorker)
    worker.settings = SimpleNamespace(interruptions=InterruptionSettings(enabled=False))
    worker.device_settings = SimpleNamespace(apps=(context.settings,))
    worker.session, worker.state = context.session, context.state
    worker._pending_risk_blocks = {}
    worker.clock, worker.random = context.timing.clock, context.random
    worker.registry = SimpleNamespace(get=lambda _: plugin)
    worker._create_context = lambda *args: context
    worker._finish_app = Mock()
    worker._finish_cycle = Mock(return_value=0)
    worker._emit_worker_event = Mock()

    assert worker._run_cycle(sequential=True) == expected

    finished = worker._emit_worker_event.call_args.kwargs
    assert finished["status"] == expected
    assert finished["data"]["app_failed"] == failed
    assert finished["data"]["app_partial"] == partial
    assert finished["data"]["step_failed"] == failed
    assert finished["data"]["step_partial"] == partial
