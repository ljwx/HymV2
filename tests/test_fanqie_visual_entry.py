"""The coin badge must not become the task-entry tap point."""
from types import SimpleNamespace

import pytest

from hym.apps.app_specs.fanqie_novel import fanqie_novel_spec
from hym.core.models import ImageFrame, Observation, OcrText, Rect
from hym.locators.hybrid import HybridLocator
from test_slow_navigation_and_signin import setup


@pytest.mark.parametrize('text,confidence,expected', [
    ('赚钱', .5, True), ('赚钱', .3, False),
    ('3千币', 1., False), ('点击赚钱', 1., False),
])
def test_badged_footer_uses_visible_label_below_badge(text, confidence, expected):
    context, session, spec = setup(lambda _: (), spec_factory=fanqie_novel_spec)
    narrow = Rect(.42, .963, .56, .989)

    def recognize(frame, region):
        if region == narrow:
            return (OcrText(text, Rect(.453, .964, .542, .983), confidence, 'vision'),)
        return (OcrText('嗛铁', Rect(.463, .964, .535, .979), .3, 'vision'),)

    context.actions.locator = HybridLocator(context.random,
        ocr_engine=SimpleNamespace(recognize=recognize))
    observation = Observation(context.device_id, session.activity,
        screenshot=ImageFrame(10, 10, bytes(300)))
    result = context.actions.resolve_in(spec.navigation.task_entry, observation)
    assert result.found
    assert (result.target.strategy_id == '赚钱底栏标签窄区OCR') == expected
    if expected:
        assert .97 < result.target.point.y < .985
    assert session.observations == session.taps == session.backs == 0
