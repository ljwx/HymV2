"""The two real close assets must locate their visible cross instead of an offset."""
from pathlib import Path
import random
from types import SimpleNamespace

import pytest

from hym.apps.app_specs.kuaishou import kuaishou_spec
from hym.core.models import ActivityInfo, ImageFrame, Observation, OcrText, Rect
from hym.locators.hybrid import HybridLocator
from hym.locators.vision import OpenCvTemplateMatcher


@pytest.mark.parametrize('asset,size,center', [
    ('product_card_close_bkl.png', (720, 1440), (.875, .315)),
    ('product_card_close_ana.png', (1080, 2340), (.833, .349)),
])
def test_product_close_matches_the_visible_cross_in_both_device_layouts(asset, size, center):
    cv2 = pytest.importorskip('cv2')
    np = pytest.importorskip('numpy')
    resources = Path(__file__).resolve().parents[1] / 'resource'
    template = cv2.imread(str(resources / 'kuaishou' / asset))
    assert template is not None
    width, height = size
    pixels = np.full((height, width, 3), 255, dtype=np.uint8)
    h, w = template.shape[:2]
    left, top = round(center[0] * width - w / 2), round(center[1] * height - h / 2)
    pixels[top:top + h, left:left + w] = template
    frame = ImageFrame(width, height, pixels.tobytes())
    spec = kuaishou_spec()
    popup = spec.navigation.home_intercepts[0]
    locator = HybridLocator(random.Random(0), image_matcher=OpenCvTemplateMatcher(resources),
        ocr_engine=SimpleNamespace(recognize=lambda *args: ()))
    observation = Observation('test', ActivityInfo(spec.identity.package_name, 'HomeActivity'), screenshot=frame)

    result = locator.resolve(popup.close_target, observation)

    assert result.found and result.target.confidence >= .90
    assert abs(result.target.point.x - center[0]) < .01
    assert abs(result.target.point.y - center[1]) < .01
    blank = Observation('test', observation.activity, screenshot=ImageFrame(width, height,
        np.full_like(pixels, 255).tobytes()))
    assert not locator.resolve(popup.close_target, blank).found
