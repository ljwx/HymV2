"""验证期余额基线不能越过登录检查或破坏用户流程。"""
from types import SimpleNamespace
import pytest

from hym.apps.app_specs.baidu_audio import create_plugin
from hym.core.app_flow import FlowStepSettings
from hym.core.config import AppRunSettings
from hym.core.control import TaskScope
from hym.testing import DeterministicRandom
from scripts.verify_device_flows import BalanceTrackingPlugin


def context(steps):
    settings = AppRunSettings('baidu_audio', flow_steps=tuple(FlowStepSettings(s) for s in steps))
    return SimpleNamespace(settings=settings, random=DeterministicRandom(),
                           option=lambda key, default: settings.options.get(key, default))


def test_baseline_follows_login_and_preserves_configured_steps_and_handlers():
    plugin = create_plugin()
    current = context(('每日签到', '浏览内容', '记录余额'))
    original = plugin.build_workflow(current)
    tracked = BalanceTrackingPlugin(plugin.spec, plugin.workflow, True).build_workflow(current)
    names = [step.step_id for step in tracked.steps]
    assert names.index('检查登录状态') < names.index('记录运行前余额') < names.index('每日签到')
    assert tuple(step for step in tracked.steps if step.step_id != '记录运行前余额') == original.steps
    baseline = next(step for step in tracked.steps if step.step_id == '记录运行前余额')
    balance = next(step for step in original.steps if step.step_id == '记录余额')
    assert baseline.handler == balance.handler
    assert baseline.max_attempts == 1
    assert not baseline.required
    assert baseline.task_scope is TaskScope.BALANCE


def test_disabled_balance_or_later_round_adds_no_baseline():
    plugin = create_plugin()
    for steps, baseline in ((('每日签到',), True), (('每日签到', '记录余额'), False)):
        current = context(steps)
        assert BalanceTrackingPlugin(plugin.spec, plugin.workflow, baseline).build_workflow(current) == plugin.build_workflow(current)


@pytest.mark.parametrize('cash_value', ['0.20', None])
def test_tracking_balance_keeps_the_exact_read_frame_and_field_evidence(cash_value):
    from datetime import date
    from unittest.mock import Mock
    from hym.apps.app_specs.kuaishou import kuaishou_spec
    from hym.core.models import ActivityInfo, ArtifactRef, ImageFrame, Observation, WorkflowStatus
    from hym.runtime.rewards import BalanceTask

    spec = kuaishou_spec()
    observation = Observation('phone', ActivityInfo(spec.identity.package_name), screenshot=ImageFrame(1, 1, b'123'))
    refs = (ArtifactRef('proof', '页面截图', '/tmp/read-frame.png'),)
    actions = Mock()
    actions.observe_for.return_value = observation
    actions.resolve_in.side_effect = [SimpleNamespace(found=value is not None,
        target=SimpleNamespace(evidence=value, strategy_id='OCR') if value is not None else None)
                                      for value in ('1000', cash_value)]
    current = SimpleNamespace(actions=actions, business_date=date(2026, 10, 22),
        daily_value=lambda _: None, option=lambda key, default: key == 'record_balance_each_run' or default,
        diagnostics=SimpleNamespace(capture=Mock(return_value=refs)), mark_daily=Mock(), emit=Mock(),
        step_progress=lambda _: {})

    outcome = BalanceTask(spec, lambda _: True).run(current)

    assert outcome.status is (WorkflowStatus.SUCCESS if cash_value is not None else WorkflowStatus.NO_PROGRESS)
    assert outcome.artifacts == refs
    assert actions.observe_for.call_count == 1
    assert current.diagnostics.capture.call_args.kwargs['observation'] is observation
    data = current.diagnostics.capture.call_args.kwargs['metadata']
    assert data['field_evidence']['coin'] == {'text': '1000', 'strategy_id': 'OCR'}
    if cash_value is not None:
        assert current.emit.call_args.kwargs['artifacts'] == refs
    else:
        current.mark_daily.assert_not_called()
        assert current.emit.call_args.kwargs['status'] == 'no_progress'


@pytest.mark.parametrize('page_state', ['ready', 'late', 'late_native', 'missing'])
def test_balance_header_and_amounts_share_one_frame_and_failed_header_keeps_proof(page_state):
    from dataclasses import replace
    from datetime import date
    from unittest.mock import Mock
    from hym.apps.app_specs.douyin import douyin_spec
    from hym.core.models import ActivityInfo, ArtifactRef, ImageFrame, Observation, WorkflowStatus
    from hym.runtime.rewards import BalanceTask

    spec = douyin_spec()
    first = Observation('phone', ActivityInfo(spec.identity.package_name), observation_id='first',
                        screenshot=ImageFrame(1, 1, b'123'))
    later = replace(first, observation_id='later')
    native = replace(later, screenshot=None)
    amount_frames = []
    def resolve(goal, frame):
        if goal is spec.balance.page_marker:
            return SimpleNamespace(found=page_state == 'ready' or frame.observation_id == 'later')
        amount_frames.append(frame)
        value = '1000' if goal is spec.balance.assets[0].target else '0.20'
        return SimpleNamespace(found=True, target=SimpleNamespace(evidence=value, strategy_id='OCR'))
    actions = Mock()
    actions.observe_for.side_effect = [first, later]
    actions.resolve_in.side_effect = resolve
    actions.wait_until.side_effect = lambda goals, evaluate, **kwargs: (
        None if page_state == 'missing' else evaluate(native if page_state == 'late_native' else later))
    refs = (ArtifactRef('proof', '页面截图', '/tmp/balance-frame.png'),)
    current = SimpleNamespace(actions=actions, business_date=date(2026, 10, 22),
        daily_value=lambda _: None, option=lambda key, default: key == 'record_balance_each_run' or default,
        diagnostics=SimpleNamespace(capture=Mock(return_value=refs)), mark_daily=Mock(), emit=Mock(),
        step_progress=lambda _: {})

    result = BalanceTask(spec, lambda _: True).run(current)

    actions.exists.assert_not_called()  # 页面标记不再另读一份观察。
    assert result.artifacts == refs
    if page_state == 'missing':
        assert result.status is WorkflowStatus.NO_PROGRESS
        assert result.outputs['reason_code'] == 'page_not_recognized'
        assert not amount_frames
        current.mark_daily.assert_not_called()
        expected_frame = first
    else:
        assert result.status is WorkflowStatus.SUCCESS
        expected_frame = first if page_state == 'ready' else later
        assert amount_frames == [expected_frame, expected_frame]
        assert actions.observe_for.call_count == (2 if page_state == 'late_native' else 1)
    assert current.diagnostics.capture.call_args.kwargs['observation'] is expected_frame
