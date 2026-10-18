from dataclasses import replace

from hym.apps.targets import id_locator, ocr_locator, target
from hym.core.models import Observation, OcrText, Rect, UiNode
from hym.runtime.video_progress import VideoAdvanceGuard
from tests.test_slow_navigation_and_signin import setup


def node(text):
    return UiNode('caption', None, resource_id='caption', text=text, visible=True, bounds=Rect(.1, .7, .8, .8))


def guard_context(nodes):
    context, session, app = setup(nodes)
    spec = replace(app.video, item_identity_targets=(target('内容身份', id_locator('文案', 'caption')),))
    return context, session, VideoAdvanceGuard(spec)


def observe(context):
    return context.actions.observe(include_ui_tree=True, include_screenshot=False)


def test_slow_page_changes_before_retry_without_extra_swipe():
    context, session, guard = guard_context(lambda s: (node('A' if s.clock.now().second < 2 else 'B'),))
    first = observe(context)
    guard.accept(context, first, swiped=True)
    fresh = guard.accept(context, first, swiped=True)
    assert fresh is not None
    assert session.taps == 0
    assert session.phase == 0
    assert guard.previous == (('内容身份', 'B'),)


def test_swipe_retries_once_and_refuses_to_count_unchanged_content():
    context, session, guard = guard_context(lambda _: (node('A'),))
    current = observe(context)
    guard.accept(context, current, swiped=True)
    assert guard.accept(context, current, swiped=True) is None
    assert session.phase == 1
    assert session.screenshots == 0


def test_container_id_without_text_does_not_claim_content_identity():
    context, session, guard = guard_context(lambda _: (replace(node(None), class_name='VideoContainer'),))
    current = observe(context)
    assert guard.accept(context, current, swiped=True) is current
    assert guard.accept(context, current, swiped=True) is current
    assert guard.previous is None
    assert session.phase == 0


def test_reuses_declared_ocr_identity_without_requesting_another_screenshot():
    context, session, guard = guard_context(lambda _: ())
    guard.spec = replace(guard.spec, item_identity_targets=(
        target('集数身份', ocr_locator('集数OCR', r'第\d+集', mode='regex')),
    ))
    first = replace(observe(context), ocr_texts=(OcrText('第1集', Rect(.1, .7, .8, .8), .9, 'test'),))
    second = replace(first, ocr_texts=(replace(first.ocr_texts[0], text='第2集'),))
    assert guard.accept(context, first, swiped=True) is first
    assert guard.accept(context, second, swiped=True) is second
    assert guard.previous == (('集数身份', '第2集'),)
    assert session.phase == 0
    assert session.screenshots == 0
