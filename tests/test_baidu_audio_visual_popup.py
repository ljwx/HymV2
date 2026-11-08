"""Recover from the owned reward ad without entering its shopping CTA."""
from pathlib import Path

import pytest

from hym.apps.app_specs.baidu_audio import baidu_audio_spec
from hym.core.models import ActivityInfo, ImageFrame, Observation
from hym.locators.hybrid import HybridLocator
from hym.locators.vision import OpenCvTemplateMatcher
from hym.runtime.navigation import NavigationController
from test_slow_navigation_and_signin import setup


@pytest.mark.parametrize('scene', ['header', 'body', 'missing', 'signin', 'external'])
def test_audio_navigation_ad_requires_owned_activity_and_visible_header_close(scene):
    cv2 = pytest.importorskip('cv2')
    np = pytest.importorskip('numpy')
    root = Path(__file__).resolve().parents[1]
    context, session, spec = setup(lambda _: (), spec_factory=baidu_audio_spec)
    template = cv2.imread(str(root / 'resource/baidu_audio/navigation_ad_close.png'))
    pixels = np.zeros((2340, 1080, 3), dtype=np.uint8)
    if scene != 'missing':
        x, y = (450, 1000) if scene == 'body' else (978, 178)
        pixels[y:y + template.shape[0], x:x + template.shape[1]] = template
    context.actions.locator = HybridLocator(
        context.random, image_matcher=OpenCvTemplateMatcher(root / 'resource'))
    activity = ActivityInfo('com.other' if scene == 'external' else spec.identity.package_name,
        'MainActivity' if scene == 'signin' else 'com.baidu.nadcore.lp.reward.v2.NadRewardVideoActivityV2')
    observation = Observation(context.device_id, activity,
        screenshot=ImageFrame(1080, 2340, pixels.tobytes()))

    for popups in (spec.navigation.home_intercepts, spec.navigation.task_intercepts):
        close = NavigationController.find_popup_close_in(context, popups, observation)
        assert (close is not None) == (scene == 'header')
        if close:
            assert close.target_id == '百度畅听任务导航关闭可见广告'
            assert close.strategy_id == '畅听导航广告可见叉号图片'
            assert .92 < close.point.x < .94 and .08 < close.point.y < .10
    assert session.observations == session.taps == session.backs == 0
