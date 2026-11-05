"""Same-marker popup alternatives must not hide a later available close control."""
from dataclasses import replace

import pytest

from hym.apps.specs import CheckInStageSpec, PopupDismissSpec
from hym.apps.targets import text_locator, target
from hym.core.models import Observation, SystemKey
from hym.runtime.rewards import CheckInTask
from test_slow_navigation_and_signin import label, setup


@pytest.mark.parametrize('available', ['second', 'first', 'none'])
def test_checkin_tries_all_matching_popup_close_rules_and_blocks_background(available):
    context, session, spec = setup(lambda _: ())
    marker = target('known_overlay', text_locator('overlay_label', '广告面板'))
    popups = tuple(PopupDismissSpec(marker=marker,
        close_target=target(name, text_locator(name, text)))
        for name, text in [('first', '残忍离开'), ('second', '关闭')])
    spec = replace(spec, navigation=replace(spec.navigation, task_intercepts=popups))
    # 即使原生树保留了底层签到按钮，也不能透过未关闭的遮挡执行它。
    nodes = (label('overlay', '广告面板'), label('background', '去签到'))
    if available != 'none':
        nodes += (label('visible_close', '关闭' if available == 'second' else '残忍离开'),)
    observation = Observation(context.device_id, session.activity, ui_nodes=nodes)
    state = CheckInTask(spec, lambda _: True)._match_state(
        context, spec.check_in, spec.check_in.stages, observation, committed=False)
    assert (state is None) == (available == 'none')
    if state is not None:
        assert state[0] == 'intercept'
        assert state[2].target_id == available
    assert session.observations == session.taps == session.backs == 0


@pytest.mark.parametrize('scene', ['recovered', 'persistent', 'failed', 'ready'])
def test_signin_search_reuses_navigation_once_instead_of_swiping_an_overlay(scene):
    def nodes(session):
        if scene == 'ready' or (scene == 'recovered' and session.backs):
            return (label('entry', '去签到'),)
        return (label('overlay', '广告面板'), label('hidden_entry', '去签到'))
    context, session, spec = setup(nodes)
    marker = target('overlay', text_locator('overlay', '广告面板'))
    spec = replace(spec, navigation=replace(spec.navigation, task_intercepts=(
        PopupDismissSpec(marker=marker, close_target=target('missing', text_locator('missing', '关闭'))),)),
        check_in=replace(spec.check_in, passive_success_targets=(),
                         not_done_targets=(target('pending', text_locator('pending', '去签到')),),
                         stages=(CheckInStageSpec('open', (target('entry', text_locator('entry', '去签到')),),
                                                 commit_action=False),)))
    navigations = []
    def recover(current):
        navigations.append(True)
        if scene == 'failed':
            return False
        return current.actions.press(SystemKey.BACK)
    found = CheckInTask(spec, recover)._find_check_in_row(context, spec.check_in)
    assert found == (scene in {'ready', 'recovered'})
    assert len(navigations) == (0 if scene == 'ready' else 1)
    assert session.swipe_gestures == []
    assert session.taps == 0
