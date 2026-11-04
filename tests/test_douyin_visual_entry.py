"""Real header pixels: an obscured earning label must not require a blind tap."""
from pathlib import Path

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
