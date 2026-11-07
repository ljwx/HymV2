"""Recover an owned fullscreen player using only its visible footer back arrow."""
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from hym.apps.app_specs.baidu_lite import BaiduLiteNavigationController, baidu_lite_spec
from hym.core.models import ActivityInfo, ImageFrame, Observation, OcrText, Rect, UiNode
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


@pytest.mark.parametrize('footer', [None, '百度', '我的', '百度一下', 'body'])
def test_home_requires_visible_footer_even_when_native_tabs_remain(footer):
    context, session, spec = setup(lambda _: (), spec_factory=baidu_lite_spec)
    hidden_tabs = tuple(UiNode(word, None, text=word, bounds=bounds, visible=True)
                        for word, bounds in [('百度', Rect(.02, .96, .12, .99)),
                                             ('我的', Rect(.86, .96, .96, .99))])
    observation = Observation(context.device_id, session.activity, ui_nodes=hidden_tabs,
        screenshot=ImageFrame(10, 10, bytes(300)),
        ocr_texts=() if footer is None else (OcrText(
            '百度' if footer == 'body' else footer,
            Rect(.02, .50, .12, .53) if footer == 'body' else
            Rect(.86, .96, .96, .99) if footer == '我的' else Rect(.02, .96, .12, .99),
            1., 'vision'),))
    assert context.actions.match_page(spec.navigation.home_page,
        observation=observation, visual_fallback=False).matched == (footer in {'百度', '我的'})
    assert session.observations == session.taps == session.backs == 0


def test_task_entry_does_not_tap_picker_coordinate_after_footer_disappears():
    context, session, spec = setup(lambda _: (), spec_factory=baidu_lite_spec)
    player = Observation(context.device_id, session.activity,
        screenshot=ImageFrame(10, 10, bytes(300)), ocr_texts=(
            OcrText('选集', Rect(.25, .96, .37, .98), 1., 'vision'),
            OcrText('下一集', Rect(.65, .96, .79, .98), 1., 'vision')))
    assert not context.actions.resolve_in(spec.navigation.task_entry, player).found
    footer = replace(player, ocr_texts=(OcrText('任务', Rect(.45, .96, .55, .99), 1., 'vision'),))
    assert context.actions.resolve_in(spec.navigation.task_entry, footer).found
    assert session.observations == session.taps == session.backs == 0


@pytest.mark.parametrize('scene', ['footer', 'body', 'missing'])
@pytest.mark.parametrize('icon,strategy', [
    ('wallet_entry.png', '底栏金币图标'),
    ('wallet_red_packet.png', '底栏红包图标'),
    ('wallet_pouch.png', '底栏钱袋图标'),
])
def test_wallet_icon_entry_requires_its_actual_footer_image(scene, icon, strategy):
    cv2 = pytest.importorskip('cv2')
    np = pytest.importorskip('numpy')
    root = Path(__file__).resolve().parents[1]
    context, session, spec = setup(lambda _: (), spec_factory=baidu_lite_spec)
    pixels = cv2.imread(str(root / 'resource/baidu_lite' / icon))
    frame = np.zeros((2340, 1080, 3), dtype=np.uint8)
    if scene != 'missing':
        x, y = (492, 1000) if scene == 'body' else (492, 2230)
        frame[y:y + pixels.shape[0], x:x + pixels.shape[1]] = pixels
    context.actions.locator = HybridLocator(context.random,
        image_matcher=OpenCvTemplateMatcher(root / 'resource'))
    observation = Observation(context.device_id, session.activity,
        screenshot=ImageFrame(1080, 2340, frame.tobytes()))
    entry = context.actions.resolve_in(spec.navigation.task_entry, observation)
    assert entry.found == (scene == 'footer')
    if entry.found:
        assert entry.target.strategy_id == strategy
        assert .95 < entry.target.point.y < .98
    assert session.observations == session.taps == session.backs == 0


def test_home_rechecks_visible_footer_after_back_instead_of_accepting_hidden_tabs():
    hidden_tab = UiNode('baidu', None, text='百度', bounds=Rect(.02, .96, .12, .99), visible=True)
    context, session, spec = setup(lambda _: (hidden_tab,), spec_factory=baidu_lite_spec)
    context.actions.locator = HybridLocator(context.random,
        ocr_engine=SimpleNamespace(recognize=lambda *args: ()))
    original_observe = session.observe

    def observe(request):
        result = original_observe(request)
        texts = (OcrText('百度', Rect(.02, .96, .12, .99), 1., 'vision'),) if session.backs else ()
        return replace(result, observation=replace(result.observation,
            screenshot=ImageFrame(10, 10, bytes(300)) if request.include_screenshot else None,
            ocr_texts=texts if request.include_screenshot else ()))

    session.observe = observe
    assert NavigationController(spec).go_home(context)
    assert session.backs == 1
    assert session.taps == 0


@pytest.mark.parametrize('scene', ['player', 'no_tabs', 'one_tab', 'body_tabs', 'weak_tabs', 'foreign', 'body_arrow'])
def test_embedded_player_return_requires_arrow_and_both_footer_buttons(scene):
    cv2 = pytest.importorskip('cv2')
    np = pytest.importorskip('numpy')
    root = Path(__file__).resolve().parents[1]
    context, session, spec = setup(lambda _: (), spec_factory=baidu_lite_spec)
    pixels = cv2.imread(str(root / 'resource/baidu_lite/player_back.png'))
    frame = np.zeros((2340, 1080, 3), dtype=np.uint8)
    x, y = (500, 1000) if scene == 'body_arrow' else (60, 2248)
    frame[y:y + pixels.shape[0], x:x + pixels.shape[1]] = pixels
    context.actions.locator = HybridLocator(context.random, image_matcher=OpenCvTemplateMatcher(root / 'resource'))
    texts = () if scene == 'no_tabs' else tuple(
        OcrText(word, Rect(left, .60, right, .63) if scene == 'body_tabs'
                else Rect(left, .96, right, .98), .5 if scene == 'weak_tabs' else 1., 'vision')
        for word, left, right in [('选集', .25, .37), ('下一集', .65, .79)]
        if scene != 'one_tab' or word == '选集')
    observation = Observation(context.device_id,
        ActivityInfo('foreign.app' if scene == 'foreign' else spec.identity.package_name, 'MainActivity'),
        screenshot=ImageFrame(1080, 2340, frame.tobytes()), ocr_texts=texts)
    close = BaiduLiteNavigationController.find_popup_close_in(context, spec.navigation.task_intercepts, observation)
    assert (close is not None) == (scene == 'player')
    if close:
        assert close.target_id == '百度极速版返回短剧来源页'
    assert BaiduLiteNavigationController.find_popup_close_in(context, spec.navigation.home_intercepts, observation) is None
    assert session.observations == session.taps == session.backs == 0
