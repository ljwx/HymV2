"""The ten-second offer has a different header close from the fifteen-second ad."""
from pathlib import Path

import pytest

from hym.apps.app_specs.hema_theater import hema_theater_spec
from hym.apps.app_specs.hema_theater import HemaNavigationController
from hym.core.models import ActivityInfo, ImageFrame, Observation, OcrText, Rect
from hym.locators.hybrid import HybridLocator
from hym.locators.vision import OpenCvTemplateMatcher
from hym.runtime.navigation import NavigationController
from test_slow_navigation_and_signin import setup


@pytest.mark.parametrize('scene', ['header', 'body_close', 'missing_close', 'signin', 'low_title', 'body_title'])
def test_short_hema_offer_requires_its_title_and_visible_header_close(scene):
    cv2 = pytest.importorskip('cv2')
    np = pytest.importorskip('numpy')
    root = Path(__file__).resolve().parents[1]
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    pixels = cv2.imread(str(root / 'tests/fixtures/hema_theater/short_reward_header.png'))
    image = np.zeros((2340, 1080, 3), dtype=np.uint8)
    if scene != 'missing_close':
        x, y = (500, 1000) if scene == 'body_close' else (980, 100)
        image[y:y + pixels.shape[0], x:x + pixels.shape[1]] = pixels
    context.actions.locator = HybridLocator(
        context.random, image_matcher=OpenCvTemplateMatcher(root / 'resource'))
    observation = Observation(context.device_id, session.activity,
        screenshot=ImageFrame(1080, 2340, image.tobytes()),
        ocr_texts=(OcrText('明日签到可领' if scene == 'signin' else '10秒更快拿奖',
                         Rect(.27, .50, .73, .54) if scene == 'body_title' else Rect(.27, .35, .73, .385),
                         .5 if scene == 'low_title' else 1., 'test'),))

    for popups in (spec.navigation.home_intercepts, spec.navigation.task_intercepts):
        close = NavigationController.find_popup_close_in(context, popups, observation)
        assert (close is not None) == (scene == 'header')
        if close:
            assert close.target_id == '河马剧场关闭十秒更快拿奖广告'
            assert close.strategy_id == '十秒广告页头关闭图片'
            assert .94 < close.point.x < .97 and .055 < close.point.y < .075
    assert session.observations == session.taps == session.backs == 0


@pytest.mark.parametrize('scene', ['entry', 'body', 'low_confidence', 'view', 'done'])
def test_compact_hema_signin_entry_requires_exact_visible_button(scene):
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    entry = spec.check_in.stages[0].action_targets[0]
    observation = Observation(context.device_id, session.activity, ocr_texts=(OcrText(
        {'view': '去观看', 'done': '已签到'}.get(scene, '去签到'),
        Rect(.79, .55, .90, .57) if scene == 'body' else Rect(.79, .300, .90, .318),
        .5 if scene == 'low_confidence' else 1., 'test'),))
    resolved = context.actions.resolve_in(entry, observation)
    assert resolved.found == (scene == 'entry')
    if resolved.found:
        assert resolved.target.strategy_id == '河马紧凑任务行去签到OCR'
    assert session.observations == session.taps == session.backs == 0


@pytest.mark.parametrize('scene', ['footer', 'body', 'missing', 'signin', 'external'])
def test_portrait_sdk_interference_needs_owned_activity_and_visible_footer_close(scene):
    cv2 = pytest.importorskip('cv2')
    np = pytest.importorskip('numpy')
    root = Path(__file__).resolve().parents[1]
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    pixels = cv2.imread(str(root / 'resource/hema_theater/portrait_ad_footer_close.png'))
    image = np.zeros((2340, 1080, 3), dtype=np.uint8)
    if scene != 'missing':
        x, y = (400, 1000) if scene == 'body' else (956, 2115)
        image[y:y + pixels.shape[0], x:x + pixels.shape[1]] = pixels
    context.actions.locator = HybridLocator(
        context.random, image_matcher=OpenCvTemplateMatcher(root / 'resource'))
    activity = ActivityInfo('com.other' if scene == 'external' else spec.identity.package_name,
                            'MainActivity' if scene == 'signin' else 'com.qq.e.ads.PortraitADActivity')
    observation = Observation(context.device_id, activity,
        screenshot=ImageFrame(1080, 2340, image.tobytes()))

    for popups in (spec.navigation.home_intercepts, spec.navigation.task_intercepts):
        close = HemaNavigationController.find_popup_close_in(context, popups, observation)
        assert (close is not None) == (scene == 'footer')
        if close:
            assert close.target_id == '河马关闭竖屏SDK干扰广告'
            assert close.strategy_id == '竖屏广告底部可见关闭图片'
            assert .89 < close.point.x < .93 and .90 < close.point.y < .94
    assert session.observations == session.taps == session.backs == 0


@pytest.mark.parametrize('title,y,found', [
    ('翻倍任务开启', 363, True),
    ('翻倍任务开启', 254, False),
    ('今日签到可领', 363, False),
])
def test_compact_boost_uses_only_the_foreground_close(title, y, found):
    cv2 = pytest.importorskip('cv2')
    np = pytest.importorskip('numpy')
    resources = Path(__file__).resolve().parents[1] / 'resource'
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    icon = cv2.imread(str(resources / 'hema_theater/boost_close_bkl.png'))
    image = np.zeros((1440, 720, 3), dtype=np.uint8)
    image[y-21:y+21, 587:629] = icon
    context.actions.locator = HybridLocator(context.random, image_matcher=OpenCvTemplateMatcher(resources))
    observation = Observation(context.device_id, session.activity,
        screenshot=ImageFrame(720, 1440, image.tobytes()),
        ocr_texts=(OcrText(title, Rect(.32, .392, .68, .432), 1, 'vision'),))
    popup = next(p for p in spec.navigation.task_intercepts if p.close_target.target_id == '河马关闭内容翻倍推广')
    close = NavigationController.find_popup_close_in(context, (popup,), observation)
    assert (close is not None) == found
    if found:
        assert close.strategy_id == '内容翻倍推广紧凑叉号'
        assert .25 < close.point.y < .26


@pytest.mark.parametrize('text,confidence,found', [
    ('去签到', 1., True), ('去领取', 1., False), ('领取', 1., False), ('去签到', .5, False),
])
def test_returning_user_section_shifts_only_the_daily_signin_entry(text, confidence, found):
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    observation = Observation(context.device_id, session.activity, ocr_texts=(
        OcrText('去领取', Rect(.75, .51, .94, .55), 1, 'vision'),
        OcrText(text, Rect(.77, .77, .92, .81), confidence, 'vision'),
    ))
    stage = next(stage for stage in spec.check_in.stages if stage.swipe)
    assert not stage.commit_action
    assert context.actions.resolve_in(stage.action_targets[0], observation).found is found


@pytest.mark.parametrize('text,confidence,y,found', [
    ('点击领264', 1., .87, True), ('点击领264…', .95, .87, True),
    ('点击领264', .5, .87, False), ('点击领264', 1., .4, False),
    ('去领取', 1., .87, False), ('01:23领264', 1., .87, False),
])
def test_compact_chest_truncation_does_not_match_countdowns(text, confidence, y, found):
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    observation = Observation(context.device_id, session.activity, ocr_texts=(
        OcrText(text, Rect(.72, y-.01, .94, y+.01), confidence, 'vision'),
    ))
    assert context.actions.resolve_in(spec.duration_reward.reward_target, observation).found is found
    assert not context.actions.resolve_in(spec.duration_reward.success_target, observation).found
