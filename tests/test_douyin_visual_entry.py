"""Real header pixels: an obscured earning label must not require a blind tap."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from hym.apps.app_specs.douyin import douyin_spec
from hym.core.models import ActivityInfo, ImageFrame, Observation, OcrText, Rect
from hym.locators.hybrid import HybridLocator
from hym.locators.vision import OpenCvTemplateMatcher
from hym.testing import DeterministicRandom


@pytest.mark.parametrize('sample,position,strategy', [
    ('top_entry_obscured.png', (490, 65), '顶部赚钱入口遮挡图片'),
    ('top_entry_obscured_bkl.png', (490, 65), '顶部赚钱入口旧机遮挡图片'),
    ('top_entry_obscured.png', (300, 700), None),
    ('top_entry_obscured_bkl.png', (300, 700), None),
    ('camera_header.png', (490, 65), None),
])
def test_obscured_entry_matches_real_header_but_not_body_or_camera(sample, position, strategy):
    cv2 = pytest.importorskip('cv2')
    np = pytest.importorskip('numpy')
    root = Path(__file__).resolve().parents[1]
    pixels = cv2.imread(str(root / 'tests/fixtures/douyin' / sample))
    image = np.zeros((1440, 720, 3), dtype=np.uint8)
    x, y = position
    image[y:y + pixels.shape[0], x:x + pixels.shape[1]] = pixels
    spec = douyin_spec()
    locator = HybridLocator(DeterministicRandom(), image_matcher=OpenCvTemplateMatcher(root / 'resource'))
    observation = Observation(
        'bkl', ActivityInfo(spec.identity.package_name, 'SplashActivity'),
        screenshot=ImageFrame(720, 1440, image.tobytes()),
        # Production Vision returned this wrong, low-confidence text on the real frame.
        ocr_texts=(OcrText('赚钳', Rect(.735, .061, .794, .080), .3, 'macos_vision'),),
    )

    result = locator.resolve(spec.navigation.task_entry, observation)

    assert result.found is (strategy is not None)
    if strategy:
        assert result.target.strategy_id == strategy
        assert .73 < result.target.point.x < .80
        assert .055 < result.target.point.y < .09


@pytest.mark.parametrize('text,bounds,confidence,found', [
    ('赚', Rect(.748, .068, .784, .086), 1.0, True),
    ('赚', Rect(.748, .068, .784, .086), .94, False),
    ('赚钳', Rect(.748, .068, .784, .086), 1.0, False),
    ('赚', Rect(.748, .40, .784, .42), 1.0, False),
    ('赚', Rect(.48, .94, .52, .97), 1.0, False),
    ('拍摄', Rect(.748, .068, .784, .086), 1.0, False),
])
def test_top_entry_accepts_only_clear_visible_half_label(text, bounds, confidence, found):
    spec = douyin_spec()
    observation = Observation(
        'bkl', ActivityInfo(spec.identity.package_name, 'SplashActivity'),
        ocr_texts=(OcrText(text, bounds, confidence, 'macos_vision'),),
    )

    result = HybridLocator(DeterministicRandom()).resolve(spec.navigation.task_entry, observation)

    assert result.found is found
    if found:
        assert result.target.strategy_id == '顶部赚钱入口半遮挡OCR'
        assert .74 <= result.target.point.x <= .795
        assert .06 <= result.target.point.y <= .09


def test_half_label_crop_excludes_the_occluded_second_character():
    # 11 月 6 日实图：旧区域把遮挡边缘拼成“赚主”，仅留第一个字可读“赚”。
    def recognize(frame, region):
        if region == Rect(.735, .06, .78, .09):
            return (OcrText('赚', Rect(.740, .065, .778, .082), 1., 'vision'),)
        return (OcrText('赚主', Rect(.740, .065, .792, .082), .3, 'vision'),)
    spec = douyin_spec()
    observation = Observation('bkl', ActivityInfo(spec.identity.package_name, 'SplashActivity'),
                              screenshot=ImageFrame(1, 1, b'123'))
    result = HybridLocator(DeterministicRandom(), ocr_engine=SimpleNamespace(recognize=recognize)).resolve(
        spec.navigation.task_entry, observation,
    )
    assert result.found
    assert result.target.strategy_id == '顶部赚钱入口半遮挡OCR'


@pytest.mark.parametrize('text,confidence,found', [
    ('赚', 1.0, True),
    ('赚', .94, False),
    ('赚主', 1.0, False),
    ('25', 1.0, False),
    ('拍摄', 1.0, False),
])
def test_shifted_half_label_needs_a_complete_glyph_and_strong_exact_text(text, confidence, found):
    # 11 月 7 日旧机原图：字形右侧到 .7833，原 .78 裁剪读不出；
    # 保留前一天的窄裁剪，再尝试略靠右的完整字形区域。
    regions = []
    def recognize(frame, region):
        regions.append(region)
        if region == Rect(.745, .06, .80, .09):
            return (OcrText(text, Rect(.7472, .0611, .7833, .0778), confidence, 'vision'),)
        return ()
    spec = douyin_spec()
    observation = Observation('bkl', ActivityInfo(spec.identity.package_name, 'SplashActivity'),
                              screenshot=ImageFrame(1, 1, b'123'))

    result = HybridLocator(DeterministicRandom(), ocr_engine=SimpleNamespace(recognize=recognize)).resolve(
        spec.navigation.task_entry, observation,
    )

    assert result.found is found
    if found:
        assert result.target.strategy_id == '顶部赚钱入口右移半遮挡OCR'
        assert .747 < result.target.point.x < .784
        assert result.target.point.y < .08
        assert regions.index(Rect(.735, .06, .78, .09)) < regions.index(Rect(.745, .06, .80, .09))


@pytest.mark.parametrize('text,bounds,confidence,found', [
    ('金币收益', Rect(.139, .079, .276, .095), 1., True),
    ('金币收益', Rect(.139, .079, .276, .095), .94, False),
    ('金币收益', Rect(.139, .40, .276, .42), 1., False),
    ('累计金币收益', Rect(.139, .079, .276, .095), 1., False),
    ('金币收益加载失败', Rect(.139, .079, .276, .095), 1., False),
    ('647', Rect(.139, .079, .276, .095), 1., False),
])
def test_scrolled_task_page_survives_missing_ui_tree_with_visible_sticky_header(
    text, bounds, confidence, found,
):
    # 11 月 7 日第三轮：任务列表滚动后“限时任务”落在屏幕底部，
    # UI 树为空，但固定页头仍清楚可见。正文文案和钱包累计收益不适用。
    spec = douyin_spec()
    observation = Observation(
        'ana', ActivityInfo(spec.identity.package_name, 'SplashActivity'),
        ocr_texts=(OcrText(text, bounds, confidence, 'macos_vision'),),
    )

    result = HybridLocator(DeterministicRandom()).resolve(spec.navigation.task_marker, observation)

    assert result.found is found
    if found:
        assert result.target.strategy_id == '滚动页头金币收益OCR'


def test_compact_task_header_and_silent_prompt_are_region_scoped():
    nav = douyin_spec().navigation
    locator = HybridLocator(DeterministicRandom())
    def observe(*texts):
        return Observation('bkl', ActivityInfo(douyin_spec().identity.package_name, 'SplashActivity'),
                           ocr_texts=texts)
    header = observe(OcrText('金币收益', Rect(.14, .05, .27, .07), 1, 'vision'))
    assert locator.resolve(nav.task_marker, header).target.strategy_id == '滚动紧凑页头金币收益OCR'
    popup = next(p for p in nav.launch_intercepts if p.marker.target_id == '抖音无声进入提示')
    assert popup in nav.home_intercepts and popup.marker in nav.home_page.forbidden_markers
    title = OcrText('设置无声进入抖音', Rect(.25, .79, .75, .83), 1, 'vision')
    settings = OcrText('去设置', Rect(.67, .93, .84, .96), 1, 'vision')
    reject = OcrText('拒绝', Rect(.20, .93, .32, .96), 1, 'vision')
    assert locator.resolve(popup.marker, observe(title, settings)).found
    assert not locator.resolve(popup.close_target, observe(title, settings)).found
    assert not locator.resolve(popup.marker, observe(reject)).found
    assert locator.resolve(popup.close_target, observe(title, reject, settings)).target.point.x < .47
