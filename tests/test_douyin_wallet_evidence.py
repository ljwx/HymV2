"""钱包页身份、提交复核与回执回放。除注明的裁片和 OCR 记录外，页面变化均为模拟。"""
import shutil
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from hym.apps.app_specs.douyin import DouyinCheckInTask, DouyinRegularCheckInTask, douyin_spec
from hym.core.models import ActivityInfo, ImageFrame, Observation, OcrText, Rect, WorkflowStatus
from hym.runtime.context import DailyActionStatus
from hym.runtime.navigation import NavigationController
from tests.test_slow_navigation_and_signin import completed_wallet_nodes, label, pending_wallet_nodes, setup


@pytest.mark.parametrize('submitted,receipt,valid', [
    ('抖音钱包今日领取', '明日签到+2900金币', False),
    ('抖音新人签到弹窗提交', '明日签到+2900金币', True),
    ('抖音新人签到弹窗提交', '今日已领', False),
    ('抖音钱包今日领取', '今日已领', True),
    ('抖音钱包今日领取', '明天领', False),
    ('抖音新人签到弹窗提交', '明天领', True),
])
@pytest.mark.parametrize('stage_only', [False, True])
def test_pending_receipt_must_belong_to_the_submitted_reward(submitted, receipt, valid, stage_only):
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec, check_in_state_timeout_seconds=0)
    stage = '领取今日签到金币' if submitted == '抖音钱包今日领取' else '提交新人签到'
    details = {'stage_id': stage} if stage_only else {'target_id': submitted}
    context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION, **details)
    before = session.observe

    def observe(request):
        result = before(request)
        if receipt == '今日已领':
            return replace(result, observation=replace(result.observation, ui_nodes=completed_wallet_nodes()))
        bounds = Rect(.35, .62, .58, .67) if receipt == '明天领' else Rect(.25, .26, .75, .30)
        evidence = OcrText(receipt, bounds, 1, 'vision')
        panel = label('title', '新人签到 领大额金币')
        return replace(result, observation=replace(result.observation, ui_nodes=(panel,), ocr_texts=(evidence,)))

    session.observe = observe
    DouyinCheckInTask(spec, lambda _: True).run(context)
    assert (context.daily_action_status('check_in') is DailyActionStatus.CONFIRMED) is valid
    assert session.backs == int(valid)
    assert session.taps == 0


@pytest.mark.parametrize('panel', [False, True])
def test_generic_tomorrow_label_requires_newcomer_panel(panel):
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec)
    observation = Observation(
        context.device_id, session.activity,
        ui_nodes=(label('panel', '新人签到 领大额金币'),) if panel else (),
        ocr_texts=(OcrText('明天领', Rect(.35, .62, .58, .67), 1, 'vision'),),
    )
    state = DouyinCheckInTask(spec, lambda _: True)._match_state(
        context, spec.check_in, (), observation, committed=False,
    )
    assert (state is not None and state[0] == 'success') is panel


def test_wallet_cannot_authorize_a_retry_for_a_pending_newcomer_claim():
    context, session, spec = setup(lambda _: pending_wallet_nodes(), spec_factory=douyin_spec,
                                   check_in_state_timeout_seconds=0)
    context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION,
                              target_id='抖音新人签到弹窗提交', stage_id='提交新人签到')
    session.clock.sleep(1900)
    DouyinCheckInTask(spec, lambda _: True).run(context)
    record = context.action_records.read('check_in')
    assert record['submission_attempts'] == 1 and record['correction_attempts'] == 0
    assert session.taps == 0


@pytest.mark.parametrize('text', ['明天再来', '明日再来'])
@pytest.mark.parametrize('on_panel', [True, False])
def test_regular_sign_in_generic_receipt_needs_its_own_panel(text, on_panel):
    nodes = (label('message', text),)
    if on_panel:
        nodes += (label('panel', '连续签到赚大钱'),)
    context, session, spec = setup(lambda _: nodes, spec_factory=douyin_spec)
    context.mark_daily_action('regular_check_in', DailyActionStatus.PENDING_CONFIRMATION)
    result = DouyinRegularCheckInTask(spec, lambda _: True).run(context)
    assert session.taps == 0
    assert session.backs == int(on_panel)
    if on_panel:
        assert result.outputs['reward_state'] == 'confirmed'
        assert result.outputs['evidence_target_id'] == '抖音常规签到独立回执'
    else:
        assert result.outputs['reward_state'] == 'unconfirmed'
        assert context.daily_action_status('regular_check_in') is DailyActionStatus.UNCERTAIN


def test_regular_sign_in_does_not_submit_a_matching_panel_opened_in_a_foreign_app():
    def nodes(s):
        if s.taps:
            return (label('panel', '连续签到赚大钱'),
                    replace(label('claim', '签到领40'), bounds=Rect(.35, .60, .55, .62)))
        return (replace(label('row', '签到'), bounds=Rect(.16, .52, .24, .54)),
                replace(label('entry', '去签到'), bounds=Rect(.80, .52, .92, .54)))

    context, session, spec = setup(nodes, spec_factory=douyin_spec)
    before = session.observe

    def observe(request):
        if session.taps:
            session.activity = ActivityInfo('other.app', 'PromotionActivity')
        return before(request)

    session.observe = observe
    DouyinRegularCheckInTask(spec, lambda _: True).run(context)
    assert session.taps == 1  # 仅允许打开目标应用里的常规签到面板。
    assert context.daily_action_status('regular_check_in') is DailyActionStatus.NOT_STARTED


@pytest.mark.parametrize('scene', ['unrelated_claim', 'unrelated_done', 'zero', 'other_activity', 'receipt_after_switch'])
def test_wallet_recheck_cannot_borrow_a_generic_claim_or_receipt(scene):
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec, check_in_state_timeout_seconds=0)
    original = session.observe

    def observe(request):
        if session.observations and scene in {'other_activity', 'receipt_after_switch'}:
            session.activity = ActivityInfo(spec.identity.package_name, 'PromotionActivity')
        return original(request)

    def nodes(s):
        if s.observations == 1:
            return pending_wallet_nodes()
        if scene == 'unrelated_claim':
            return tuple(node for node in pending_wallet_nodes() if node.node_id in {'pending', 'claim'})
        if scene == 'unrelated_done':
            return completed_wallet_nodes()[-1:]
        if scene == 'zero':
            return tuple(replace(node, text='0') if node.node_id == 'amount' else node for node in pending_wallet_nodes())
        return completed_wallet_nodes() if scene == 'receipt_after_switch' else pending_wallet_nodes()

    session.observe = observe
    session.nodes = nodes
    DouyinCheckInTask(spec, lambda _: True).run(context)

    assert session.taps == session.backs == 0
    assert context.daily_action_status('check_in') is DailyActionStatus.NOT_STARTED
    assert context.daily_value('check_in') is None


@pytest.mark.parametrize('layout', ['valid', 'missing_page', 'unrelated_receipt'])
def test_wallet_late_receipt_requires_page_and_current_reward(layout):
    def nodes(_):
        if layout == 'missing_page':
            return completed_wallet_nodes()[-1:]
        if layout == 'unrelated_receipt':
            return (*completed_wallet_nodes()[:2], replace(completed_wallet_nodes()[-1], bounds=Rect(.72, .61, .87, .63)))
        return completed_wallet_nodes()

    context, session, spec = setup(nodes, spec_factory=douyin_spec, check_in_state_timeout_seconds=0)
    context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION,
                              stage_id='领取今日签到金币', target_id='抖音钱包今日领取')
    context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN)
    session.clock.sleep(1900)
    outcome = DouyinCheckInTask(spec, lambda _: True).run(context)

    assert (outcome.status is WorkflowStatus.SUCCESS) is (layout == 'valid')
    assert context.daily_action_status('check_in') is (
        DailyActionStatus.CONFIRMED if layout == 'valid' else DailyActionStatus.UNCERTAIN
    )
    assert context.action_records.read('check_in')['submission_attempts'] == 1
    assert session.taps == 0


@pytest.mark.parametrize('foreign,visible_close,expected', [(False, False, 0), (True, True, 0), (False, True, 1)])
def test_launch_coupon_requires_app_and_visible_close(foreign, visible_close, expected):
    def nodes(s):
        if s.taps:
            return ()
        items = [label('coupon', '恭喜获得团购超值券')]
        if visible_close:
            items.append(replace(label('close', '×'), bounds=Rect(.47, .74, .53, .78)))
        return items

    context, session, spec = setup(nodes, spec_factory=douyin_spec)
    if foreign:
        session.activity = ActivityInfo('other.app', 'OtherActivity')
    assert NavigationController(spec).dismiss_launch(context) == expected
    assert session.taps == expected


@pytest.mark.parametrize('package', ['other.app', 'com.huawei.android.launcher', ''])
def test_foreign_popup_is_ignored_during_home_and_task_recovery(package):
    def nodes(_):
        return (
            label('coupon', '恭喜获得团购超值券', class_name='android.app.Dialog'),
            replace(label('close', '×'), bounds=Rect(.47, .74, .53, .78)),
            label('generic-close', '关闭弹窗'),
        )

    context, session, spec = setup(nodes, spec_factory=douyin_spec, page_ready_timeout_seconds=0)
    session.activity = ActivityInfo(package, 'OtherActivity')
    navigation = NavigationController(spec)
    with patch.object(NavigationController, 'restart_app', return_value=True):
        assert not navigation.go_home(context)
    result = navigation._dismiss_then_match_task_page(context, spec.navigation.task_page)
    assert not result.matched
    assert session.taps == session.backs == 0


@pytest.mark.skipif(sys.platform != 'darwin' or not shutil.which('swiftc'),
                    reason='Vision 实图识别需要 macOS 和 Swift 编译器')
def test_wallet_receipt_from_huawei_crop_requires_wallet_identity():
    # 12 月 19 日华为真机仅保留了无用户信息的回执行，按原屏比例放回钱包卡片。
    # 标题来自 compact 布局现场 OCR 记录，组合回放不代表完整原帧。
    cv2 = pytest.importorskip('cv2')
    from hym.locators.vision import create_ocr_engine

    pixels = cv2.imread(str(Path(__file__).parent / 'fixtures/douyin/wallet_receipt_20261219.png'))
    frame = ImageFrame(pixels.shape[1], pixels.shape[0], pixels.tobytes())
    receipt = create_ocr_engine('macos_vision', 'zh-Hans').recognize(frame, None)

    def on_screen(item):
        b = item.bounds
        return replace(item, bounds=Rect(
            (56 + b.left * frame.width) / 720, (400 + b.top * frame.height) / 1440,
            (56 + b.right * frame.width) / 720, (400 + b.bottom * frame.height) / 1440,
        ))

    receipt = tuple(map(on_screen, receipt))
    assert {'今日已领', '明日再领'} <= {item.text for item in receipt}
    headers = (OcrText('我的钱包', Rect(.122, .052, .311, .077), 1, 'macos_vision'),
               OcrText('累计金币收益', Rect(.094, .183, .364, .207), 1, 'macos_vision'))
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec)
    task = DouyinCheckInTask(spec, lambda _: True)
    for titles in ((), headers):
        observation = Observation(context.device_id, session.activity, ocr_texts=(*titles, *receipt))
        state = task._match_state(context, spec.check_in, (), observation, committed=True)
        assert (state is not None and state[0] == 'success') is bool(titles)
