"""Recover an owned fullscreen player using only its visible footer back arrow."""
from pathlib import Path

import pytest

from hym.apps.app_specs.baidu_lite import baidu_lite_spec
from hym.core.models import ActivityInfo, ImageFrame, Observation
from hym.locators.hybrid import HybridLocator
from hym.locators.vision import OpenCvTemplateMatcher
from hym.runtime.navigation import NavigationController
from test_slow_navigation_and_signin import setup


@pytest.mark.parametrize('scene', ['footer', 'body', 'missing', 'foreign', 'main'])
def test_collection_return_requires_owned_player_and_visible_footer_arrow(scene):
    cv2 = pytest.importorskip('cv2')
    np = pytest.importorskip('numpy')
    root = Path(__file__).resolve().parents[1]
    context, session, spec = setup(lambda _: (), spec_factory=baidu_lite_spec)
    pixels = cv2.imread(str(root / 'resource/baidu_lite/player_back.png'))
    frame = np.zeros((2340, 1080, 3), dtype=np.uint8)
    if scene != 'missing':
        x, y = (500, 1000) if scene == 'body' else (60, 2248)
        frame[y:y + pixels.shape[0], x:x + pixels.shape[1]] = pixels
    context.actions.locator = HybridLocator(
        context.random, image_matcher=OpenCvTemplateMatcher(root / 'resource'))
    activity = ActivityInfo(
        'other.package' if scene == 'foreign' else spec.identity.package_name,
        'MainActivity' if scene == 'main' else 'CollectionFlowActivity')
    observation = Observation(context.device_id, activity,
                              screenshot=ImageFrame(1080, 2340, frame.tobytes()))

    close = NavigationController.find_popup_close_in(
        context, spec.navigation.task_intercepts, observation)
    assert (close is not None) == (scene == 'footer')
    if close:
        assert close.target_id == '百度极速版返回短剧来源页'
        assert close.strategy_id == '短剧左下可见返回箭头'
        assert .06 < close.point.x < .10 and .96 < close.point.y < .99
    assert NavigationController.find_popup_close_in(
        context, spec.navigation.home_intercepts, observation) is None
    assert session.observations == session.taps == session.backs == 0
