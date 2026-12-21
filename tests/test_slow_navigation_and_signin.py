"""使用真实定位器和延迟页面验证弹窗、慢加载与签到反证。"""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from hym.apps.app_specs.common import TaskPagePopupNavigator, text_target
from hym.apps.app_specs.kuaishou import KuaishouCheckInTask, KuaishouChestRewardTask, KuaishouNavigationController, kuaishou_spec
from hym.apps.app_specs.fanqie_novel import FanqieNovelBalancePageNavigator, FanqieNovelCheckInTask, FanqieNovelContentTask, FanqieNovelMealSubsidyTask, fanqie_novel_spec, _chest_choice_panel, _jump_game_popup, _sign_in_panel
from hym.apps.app_specs.hema_theater import HemaCheckInPageNavigator, HemaCheckInTask, HemaNavigationController, hema_theater_spec
from hym.apps.app_specs.douyin import DouyinBalancePageNavigator, DouyinCheckInTask, DouyinPendingWatchRewardTask, DouyinRegularCheckInTask, douyin_spec
from hym.apps.app_specs.baidu_audio import BaiduAudioCheckInTask, BaiduAudioPendingRewardTask, BaiduAudioTaskPageNavigator, check_login, baidu_audio_spec
from hym.apps.app_specs.baidu_lite import BaiduCheckInNavigator, BaiduChestRewardTask, BaiduCoinPoolRewardTask, BaiduLiteNavigationController, BaiduPendingRewardTask, baidu_lite_spec, create_plugin as create_baidu_lite_plugin
from hym.apps.specs import AdSpec, BalanceAssetSpec, CheckInStageSpec, InteractionSpec, PopupDismissSpec
from hym.apps.targets import ocr_locator, target, text_locator
from hym.core.config import AppRunSettings, BehaviorSettings
from hym.core.events import InMemoryEventSink
from hym.core.models import ActionResult, ActionStatus, ActivityInfo, ArtifactRef, DeviceDescriptor, ImageFrame, Observation, ObservationResult, OcrText, Point, Rect, UiNode, WorkflowStatus
from hym.core.navigation import NavigationResult, NavigationStatus
from hym.locators.hybrid import HybridLocator
from hym.core.pages import PageSpec
from hym.runtime.actions import ActionController
from hym.runtime.behavior import BehaviorTiming
from hym.runtime.context import AppContext, DailyActionStatus
from hym.runtime.navigation import NavigationController
from hym.runtime.rewards import BalanceTask, CheckInTask
from hym.runtime.ads import AdStateMachine
from hym.runtime.video import VideoContentClassifier, VideoContentKind, VideoContentTask
from hym.runtime.workflow import StepOutcome
from hym.testing import DeterministicRandom, FakeClock, InMemoryStateStore


@pytest.mark.parametrize('scene', ['ended', 'playing', 'replay_only', 'foreign', 'reward_activity', 'low_confidence'])
def test_kuaishou_leaves_only_confirmed_private_message_ad_end(scene):
    context, session, spec = setup(lambda _: ())
    observation = Observation(session.descriptor.device_id,
        ActivityInfo('foreign.app' if scene == 'foreign' else spec.identity.package_name,
                     'KwaiRnActivity' if scene == 'reward_activity' else 'com.yxcorp.gifshow.HomeActivity'),
        ocr_texts=tuple(item for item in (
            OcrText('私信咨询', Rect(.4, .52, .6, .56), .5 if scene == 'low_confidence' else .99, 'test')
            if scene != 'replay_only' else None,
            OcrText('点击重播', Rect(.4, .64, .6, .68), .99, 'test') if scene != 'playing' else None,
        ) if item is not None))
    close = KuaishouNavigationController(spec).dismiss_popup_in(context, (), observation)
    assert close == ('快手返回私信推广结束页' if scene == 'ended' else None)
    assert session.backs == int(scene == 'ended')
    assert session.taps == session.observations == 0


@pytest.mark.parametrize('scene', ['coupon', 'signin', 'no_close', 'wrong_close_region', 'low_title_confidence'])
def test_douyin_large_group_coupon_requires_visible_name_and_matching_close(scene):
    from hym.apps.app_specs.douyin import _expanded_group_coupon_popup
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec)
    observation = Observation(session.descriptor.device_id, ActivityInfo(spec.identity.package_name),
        ocr_texts=tuple(item for item in (
            OcrText('连续签到赚大钱' if scene == 'signin' else '团购超值券', Rect(.54, .264, .76, .287),
                    .5 if scene == 'low_title_confidence' else 1., 'test'),
            OcrText('X', Rect(.475, .73, .528, .75) if scene == 'wrong_close_region'
                    else Rect(.475, .821, .528, .843), .3, 'test') if scene != 'no_close' else None,
        ) if item is not None))
    close = NavigationController.find_popup_close_in(context, (_expanded_group_coupon_popup(),), observation)
    assert (close is not None) == (scene == 'coupon')
    if close:
        assert close.target_id == '抖音关闭大卡片团购超值券'
        assert .82 <= close.point.y <= .845
    assert session.backs == session.taps == session.observations == 0


@pytest.mark.parametrize('scene', ['leave', 'signin', 'no_close', 'body_title', 'low_confidence'])
def test_baidu_lite_leave_overlay_requires_its_title_and_explicit_decline(scene):
    context, session, spec = setup(lambda _: (), spec_factory=baidu_lite_spec)
    popup = next(p for p in spec.navigation.task_intercepts
                 if p.close_target.target_id == '百度极速版取消离开挽留')
    observation = Observation(session.descriptor.device_id, session.activity,
        ocr_texts=tuple(item for item in (
            OcrText('今日签到' if scene == 'signin' else '确定要离开吗',
                    Rect(.33, .50, .67, .53) if scene == 'body_title' else Rect(.33, .36, .67, .388),
                    .5 if scene == 'low_confidence' else 1., 'test'),
            OcrText('残忍离开', Rect(.42, .636, .58, .656), 1., 'test') if scene != 'no_close' else None,
            OcrText('立即领取', Rect(.40, .57, .60, .60), 1., 'test'),
        ) if item is not None))
    closed = NavigationController(spec).dismiss_popup_in(context, (popup,), observation)
    assert closed == ('百度极速版取消离开挽留' if scene == 'leave' else None)
    assert session.taps == int(scene == 'leave')
    assert session.backs == session.observations == 0
    assert popup in spec.navigation.home_intercepts and popup in spec.navigation.launch_intercepts
    if scene == 'leave':
        assert .63 <= context.recent_input_actions[-1]['point']['y'] <= .66


@pytest.mark.parametrize('scene', ['coupon', 'signin', 'no_close', 'background_close', 'low_title', 'body_title'])
def test_kuaishou_livestream_coupon_closes_only_its_visible_bottom_cross(scene):
    context, session, spec = setup(lambda _: ())
    observation = Observation(context.device_id, session.activity,
        ocr_texts=tuple(item for item in (
            OcrText('今日签到可领' if scene == 'signin' else '双11购物节消费券',
                    Rect(.27, .50, .73, .53) if scene == 'body_title' else Rect(.27, .365, .73, .394),
                    .5 if scene == 'low_title' else 1., 'test'),
            OcrText('X', Rect(.93, .07, .97, .10) if scene == 'background_close'
                    else Rect(.482, .732, .514, .747), .3, 'test') if scene != 'no_close' else None,
            OcrText('立即领取', Rect(.40, .635, .60, .66), 1., 'test'),
        ) if item is not None))
    for popups in (spec.navigation.launch_intercepts, spec.navigation.home_intercepts,
                   spec.navigation.task_intercepts):
        close = NavigationController.find_popup_close_in(context, popups, observation)
        assert (close is not None) == (scene == 'coupon')
        if close:
            assert close.target_id == '快手关闭双十一直播消费券'
            assert .73 <= close.point.y <= .75
    assert session.taps == session.backs == session.observations == 0


@pytest.mark.parametrize('scene', ['boost', 'signin', 'no_close', 'background_close', 'low_title', 'body_title'])
def test_hema_content_boost_closes_only_the_front_promotion(scene):
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    popup = next(p for p in spec.navigation.task_intercepts
                 if p.close_target.target_id == '河马关闭内容翻倍推广')
    observation = Observation(context.device_id, session.activity,
        ocr_texts=tuple(item for item in (
            OcrText('今日签到可领' if scene == 'signin' else '翻倍任务开启',
                    Rect(.32, .50, .68, .53) if scene == 'body_title' else Rect(.32, .403, .68, .433),
                    .5 if scene == 'low_title' else 1., 'test'),
            OcrText('x', Rect(.83, .19, .89, .22) if scene == 'background_close'
                    else Rect(.814, .257, .872, .284), .3, 'test') if scene != 'no_close' else None,
            OcrText('去看内容', Rect(.41, .68, .59, .70), 1., 'test'),
        ) if item is not None))
    close = NavigationController.find_popup_close_in(context, (popup,), observation)
    assert (close is not None) == (scene == 'boost')
    if close:
        assert close.target_id == '河马关闭内容翻倍推广'
        assert .25 <= close.point.y <= .29
    assert session.taps == session.backs == session.observations == 0


@pytest.mark.parametrize('scene', ['ad', 'foreign', 'wrong_activity', 'one_prompt', 'body_prompts', 'weak_prompts', 'signin'])
@pytest.mark.parametrize('layout', ['original', 'lowered'])
def test_hema_shake_ad_requires_owned_sdk_and_both_exact_prompts(scene, layout):
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    observation = Observation(context.device_id, ActivityInfo(
        'foreign.app' if scene == 'foreign' else spec.identity.package_name,
        'MainActivity' if scene == 'wrong_activity' else 'com.maplehaze.adsdk.video.MHRewardVideoNewActivity'),
        ocr_texts=tuple(
            OcrText(word, Rect(.32, .40, .68, .43) if scene == 'body_prompts' else bounds,
                    .5 if scene == 'weak_prompts' else 1., 'vision')
            for word, bounds in (
                ('今日签到' if scene == 'signin' else '摇动手机',
                 Rect(.42, .709, .58, .729) if layout == 'lowered' else Rect(.42, .684, .58, .702)),
                ('跳转详情页或第三方应用',
                 Rect(.32, .740, .68, .757) if layout == 'lowered' else Rect(.32, .715, .68, .731)),
            ) if scene != 'one_prompt' or word == '摇动手机'))
    for popups in (spec.navigation.home_intercepts, spec.navigation.task_intercepts):
        close = HemaNavigationController.find_popup_close_in(context, popups, observation)
        assert (close is not None) == (scene == 'ad')
        if close:
            assert close.target_id == '河马关闭摇动跳转广告'
            assert close.point == Point(.925, .095)
    assert session.observations == session.taps == session.backs == 0


def label(name, text=None, description=None, class_name=None):
    return UiNode(name, None, text=text, description=description, class_name=class_name,
                  bounds=Rect(0.2, 0.3, 0.8, 0.7), visible=True)


class ChangingSession:
    descriptor = DeviceDescriptor('slow-device')
    activity = ActivityInfo('com.kuaishou.nebula', 'KwaiRnActivity')

    def __init__(self, clock, nodes):
        self.clock = clock
        self.nodes = nodes
        self.phase = 0
        self.taps = 0
        self.backs = 0
        self.observations = 0
        self.screenshots = 0
        self.action_at = None
        self.requests = []
        self.swipe_gestures = []

    def observe(self, request):
        self.requests.append(request)
        self.observations += 1
        self.screenshots += int(request.include_screenshot)
        return ObservationResult(ActionStatus.SUCCESS, Observation(
            self.descriptor.device_id,
            self.activity,
            ui_nodes=tuple(self.nodes(self)),
        ))

    def tap(self, point, duration):
        self.taps += 1
        self.phase += 1
        self.action_at = self.clock.now()
        return ActionResult.success('tap')

    def press(self, key):
        self.backs += 1
        self.phase += 1
        return ActionResult.success('press')

    def swipe(self, gesture):
        self.swipe_gestures.append(gesture)
        self.phase += 1
        return ActionResult.success('swipe')


def setup(nodes, *, spec_factory=kuaishou_spec, **options):
    clock = FakeClock()
    session = ChangingSession(clock, nodes)
    spec = spec_factory()
    if spec.identity.app_id != 'kuaishou':
        session.activity = ActivityInfo(spec.identity.package_name, 'MainActivity')
    random = DeterministicRandom()
    context = AppContext(
        app=spec.identity, settings=AppRunSettings(spec.identity.app_id, options=options),
        session=session, timing=BehaviorTiming(BehaviorSettings(), clock, random),
        random_source=random, state=InMemoryStateStore(), events=InMemoryEventSink(),
        diagnostics=SimpleNamespace(capture=lambda *args, **kwargs: ()),
    )
    context.actions = ActionController(context, HybridLocator(random))
    return context, session, spec


def show_native_labels_on_screen(context, session):
    """这些场景的标签确实可见，同时提供独立的截图/OCR 观察。"""
    if not context.actions.needs_screenshot((baidu_lite_spec().navigation.home_marker,)):
        context.actions.locator = HybridLocator(context.random,
            ocr_engine=SimpleNamespace(recognize=lambda *args: ()))
    original = session.observe

    def observe(request):
        result = original(request)
        if not request.include_screenshot:
            return result
        current = result.observation
        texts = tuple(OcrText(node.text, node.bounds, 1., 'vision')
                      for node in current.ui_nodes if node.text and node.bounds)
        return replace(result, observation=replace(current,
            screenshot=current.screenshot or ImageFrame(1, 1, b'123'),
            ocr_texts=(*current.ocr_texts, *texts)))

    session.observe = observe


@pytest.mark.parametrize('mode', ['ready', 'animation', 'missing', 'disjoint', 'foreign'])
def test_balance_waits_only_for_incomplete_fields_and_records_one_complete_frame(mode):
    context, session, spec = setup(lambda _: (label('page', '账户'),), record_balance_each_run=True)
    assets = (
        BalanceAssetSpec('coin', '金币', target('coin', ocr_locator(
            'coin OCR', r'^\d+$', mode='regex', region=Rect(.05, .10, .40, .30))), unit='金币'),
        BalanceAssetSpec('cash', '现金', target('cash', ocr_locator(
            'cash OCR', r'^\d+\.\d{2}$', mode='regex', region=Rect(.55, .10, .95, .30))), scale=2, unit='元'),
    )
    spec = replace(spec, balance=replace(spec.balance, assets=assets, page_marker=text_target('account', '账户')))
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=lambda *_: ()))
    original = session.observe
    def observe(request):
        result = original(request)
        if not request.include_screenshot:
            return result
        index = session.screenshots
        if mode == 'foreign' and index > 1:
            session.activity = ActivityInfo('other.app', 'MainActivity')
        complete = mode == 'ready' or mode in {'animation', 'foreign'} and index > 1
        texts = []
        if not (mode == 'disjoint' and index > 1):
            texts.append(OcrText('123' if index == 1 else '124', Rect(.1, .15, .3, .2), 1, 'test'))
        if complete or mode == 'disjoint' and index > 1:
            texts.append(OcrText('4.56', Rect(.6, .15, .8, .2), 1, 'test'))
        return replace(result, observation=replace(result.observation,
            activity=session.activity, screenshot=ImageFrame(1, 1, b'123'), ocr_texts=tuple(texts)))
    session.observe = observe

    outcome = BalanceTask(spec, lambda _: True).run(context)

    success = mode in {'ready', 'animation'}
    assert (outcome.status is WorkflowStatus.SUCCESS) == success
    balances = [e for e in context.events.events if e.event_type == 'reward.balance.recorded']
    assert len(balances) == int(success)
    if success:
        assert [v['amount_minor'] for v in balances[0].data['balances']] == [123 if mode == 'ready' else 124, 456]
    if mode == 'ready':
        assert session.screenshots == 1
    assert session.taps == session.backs == 0


@pytest.mark.parametrize('last_status', [None, NavigationStatus.REACHED, NavigationStatus.EXHAUSTED])
def test_balance_failure_cap_allows_revalidation_only_after_another_task_recovered(last_status):
    context, session, spec = setup(lambda _: (label('coin', '123'), label('cash', '4.56')),
                                  record_balance_each_run=True)
    original = session.observe
    def observe(request):
        result = original(request)
        return replace(result, observation=replace(result.observation, screenshot=ImageFrame(1, 1, b'123')))
    session.observe = observe
    context.mark_daily('balance_navigation_failed', 3)
    if last_status is not None:
        context.step_progress('navigation.task')['last_result'] = NavigationResult(last_status)
    spec = replace(spec, balance=replace(spec.balance, assets=(
        BalanceAssetSpec('coin', '金币', text_target('coin', '123'), unit='金币'),
        BalanceAssetSpec('cash', '现金', text_target('cash', '4.56'), scale=2, unit='元'),
    ), enter_target=None, close_with_back=False, page_marker=None))
    navigate = Mock(return_value=True)
    outcome = BalanceTask(spec, navigate).run(context)
    recovered = last_status is NavigationStatus.REACHED
    assert outcome.status is (WorkflowStatus.SUCCESS if recovered else WorkflowStatus.SKIPPED)
    assert navigate.call_count == int(recovered)
    assert context.daily_value('balance_navigation_failed')['value'] == 3
    assert len([e for e in context.events.events if e.event_type == 'reward.balance.recorded']) == int(recovered)
    assert session.taps == session.backs == 0


def test_balance_revalidation_failure_restores_cap_without_resetting_daily_history():
    context, _, spec = setup(lambda _: (), record_balance_each_run=True)
    context.mark_daily('balance_navigation_failed', 3)
    context.step_progress('navigation.task')['last_result'] = NavigationResult(NavigationStatus.REACHED)
    navigate = Mock(return_value=False)
    task = BalanceTask(spec, navigate)
    assert task.run(context).status is WorkflowStatus.RETRYABLE_FAILURE
    assert context.daily_value('balance_navigation_failed')['value'] == 4
    assert task.run(context).status is WorkflowStatus.SKIPPED
    assert navigate.call_count == 1
    assert context.daily_value('balance') is None


@pytest.mark.parametrize('scene', ['unrelated', 'misaligned', 'signin', 'foreign'])
def test_fanqie_meal_entry_does_not_click_unrelated_rows_or_behind_preserved_panels(scene):
    context, session, spec = setup(lambda _: (
        replace(label('row', '其他推广' if scene == 'unrelated' else '吃饭补贴'),
                bounds=Rect(.1, .64, .5, .68)),
        replace(label('entry', '去领取'), bounds=Rect(.75, .59 if scene == 'misaligned' else .64,
                                                        .9, .61 if scene == 'misaligned' else .68)),
        *((label('signin', '今日签到可领'),) if scene == 'signin' else ()),
    ), spec_factory=fanqie_novel_spec)
    if scene == 'foreign':
        session.activity = ActivityInfo('other.app', 'MainActivity')

    result = FanqieNovelMealSubsidyTask(spec, lambda _: True).run(context)

    assert result.status is WorkflowStatus.SKIPPED
    assert session.taps == session.backs == 0


def test_unknown_submitted_signin_defers_repeated_reads_and_accepts_late_receipt():
    context, session, spec = setup(lambda _: (), check_in_state_timeout_seconds=0,
                                    check_in_confirmation_cooldown_seconds=60)
    context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION)
    navigate = Mock(return_value=True)
    first = CheckInTask(spec, navigate).run(context)
    assert first.status is WorkflowStatus.RETRYABLE_FAILURE
    observations = session.observations
    record = context.action_records.read('check_in')
    assert record['submission_attempts'] == 1
    assert record['correction_attempts'] == 0
    second = CheckInTask(spec, navigate).run(context)
    assert second.status is WorkflowStatus.RETRYABLE_FAILURE
    assert second.outputs['reward_state'] == 'unconfirmed'
    assert session.observations == observations
    assert navigate.call_count == 1
    assert session.taps == 0

    session.nodes = lambda _: (label('done', '今日已签到'),)
    context.timing.clock.sleep(61)
    final = CheckInTask(spec, navigate).run(context)
    assert final.status is WorkflowStatus.SUCCESS
    assert navigate.call_count == 2
    assert session.taps == 0
    assert context.action_records.read('check_in')['submission_attempts'] == 1
    assert context.daily_action_status('check_in') is DailyActionStatus.CONFIRMED


def test_one_cached_frame_cannot_authorize_a_signin_correction():
    context, session, spec = pending_signin_context(lambda _: (
        label('eligible', '今日签到可领'), label('submit', '看视频签到'),
    ))
    original = context.actions.observe_for
    def same_frame(*args, **kwargs):
        return replace(original(*args, **kwargs), observation_id='one-frame')
    with patch.object(context.actions, 'observe_for', side_effect=same_frame):
        result = CheckInTask(spec, lambda _: True).run(context)
    assert result.status is WorkflowStatus.RETRYABLE_FAILURE
    assert session.taps == 0
    assert context.action_records.read('check_in')['correction_attempts'] == 0


def test_signin_submission_is_not_clicked_when_journal_write_fails():
    context, session, spec = setup(lambda _: (label('claim', '立即签到'),),
                                    check_in_state_timeout_seconds=0)
    with patch.object(context.state, 'set', side_effect=OSError('磁盘写入失败')):
        with pytest.raises(OSError):
            CheckInTask(spec, lambda _: True).run(context)
    assert session.taps == 0


@pytest.mark.parametrize('cooling_down', [False, True])
def test_old_panel_open_checkpoint_does_not_consume_a_real_submission(cooling_down):
    context, session, spec = setup(lambda current: (
        (label('submit', '提交签到'),) if not current.taps else (label('done', '今日已签到'),)
    ), spec_factory=fanqie_novel_spec, check_in_state_timeout_seconds=0)
    spec = replace(spec, navigation=replace(spec.navigation, task_intercepts=()), check_in=replace(
        spec.check_in, pre_ad_attempts=0, close_target=None, post_ad_target=None,
        stages=(CheckInStageSpec('打开面板', (text_target('open', '打开签到'),), commit_action=False),
                CheckInStageSpec('提交', (text_target('submit', '提交签到'),))),
        success_targets=(text_target('done', '今日已签到'),),
    ))
    context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION,
                              stage_id='打开面板', target_id='open')
    if cooling_down:
        context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN,
                                  confirmation_retry_after=context.timing.clock.now().timestamp() + 1800)
    result = CheckInTask(spec, lambda _: True).run(context)
    assert result.status is WorkflowStatus.SUCCESS
    assert session.taps == 1
    assert context.action_records.read('check_in')['submission_attempts'] == 1
    assert context.action_records.read('check_in')['correction_attempts'] == 0


@pytest.mark.parametrize('previous_stage', [None, '领取新人签到金币', '提交新人签到'])
def test_douyin_newcomer_modal_submits_only_the_actual_claim_and_migrates_old_panel_record(previous_stage):
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec,
                                    check_in_state_timeout_seconds=0)
    spec = replace(spec, check_in=replace(spec.check_in, close_with_back=False))
    session.nodes = lambda s: () if s.taps else (
        replace(label('title', '新人签到 领大额金币'), bounds=Rect(.28, .27, .80, .30)),
        replace(label('claim', '立即签到+5900金币'), bounds=Rect(.31, .65, .69, .68)),
    )
    original = session.observe

    def observe(request):
        result = original(request)
        if not session.taps:
            return result
        receipt = OcrText('明日签到+2900金币', Rect(.25, .26, .75, .30), 1, 'vision')
        return replace(result, observation=replace(result.observation, ocr_texts=(receipt,)))

    session.observe = observe
    if previous_stage is not None:
        context.mark_daily_action(
            'check_in', DailyActionStatus.PENDING_CONFIRMATION, stage_id=previous_stage,
            target_id='抖音新人签到直接领取' if previous_stage == '领取新人签到金币' else '抖音新人签到弹窗提交',
        )
        context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN,
                                  confirmation_retry_after=context.timing.clock.now().timestamp() + 1800)

    result = DouyinCheckInTask(spec, lambda _: True).run(context)

    actual_submission_pending = previous_stage == '提交新人签到'
    assert result.status is (WorkflowStatus.RETRYABLE_FAILURE if actual_submission_pending else WorkflowStatus.SUCCESS)
    assert session.taps == (0 if actual_submission_pending else 1)
    assert context.action_records.read('check_in')['submission_attempts'] == 1
    assert context.action_records.read('check_in')['correction_attempts'] == 0
    if actual_submission_pending:
        assert session.observations == 0
    else:
        assert context.daily_action_status('check_in') is DailyActionStatus.CONFIRMED
        DouyinCheckInTask(spec, lambda _: True).run(context)
        assert session.taps == 1


@pytest.mark.parametrize('panel,button,submits', [
    (True, '立即签到+14900金币', True),
    (False, '立即签到+14900金币', False),
    (True, '签到提醒', False),
])
def test_douyin_newcomer_uses_local_button_ocr_only_with_its_panel(panel, button, submits):
    context, session, spec = setup(lambda s: (
        (label('done', '签到成功'),) if s.taps else
        (label('title', '新人签到 领大额金币'),) if panel else ()
    ), spec_factory=douyin_spec, check_in_state_timeout_seconds=0)
    stage = next(s for s in spec.check_in.stages if s.stage_id == '提交新人签到')
    spec = replace(spec, check_in=replace(
        spec.check_in, stages=(stage,), success_targets=(text_target('done', '签到成功'),),
        passive_success_targets=(), close_with_back=False,
    ))
    original = session.observe
    def observe(request):
        result = original(request)
        return replace(result, observation=replace(
            result.observation, screenshot=ImageFrame(1, 1, b'\0\0\0', 'BGR'),
        ))
    session.observe = observe
    def recognize(frame, region):
        # 同一完整文案在大区域只有 .5，局部达到 1；保持实际匹配门槛。
        return (OcrText(button, Rect(.30, .65, .70, .673),
                        1.0 if region == Rect(.22, .64, .76, .685) else .5, 'test'),)
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    result = CheckInTask(spec, lambda _: True).run(context)
    assert session.taps == int(submits)
    assert (result.status is WorkflowStatus.SUCCESS) == submits
    if submits:
        assert context.action_records.read('check_in')['submission_attempts'] == 1
        CheckInTask(spec, lambda _: True).run(context)
        assert session.taps == 1


def test_contradictory_completion_cache_cannot_allow_a_third_submission():
    context, session, spec = pending_signin_context(lambda _: (
        label('eligible', '今日签到可领'), label('submit', '看视频签到'),
    ))
    context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION)
    context.action_records.correct('check_in')
    context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION)
    context.mark_daily_action('check_in', DailyActionStatus.CONFIRMED)
    spec = replace(spec, check_in=replace(spec.check_in, revalidate_cached=True))
    result = CheckInTask(spec, lambda _: True).run(context)
    assert result.status is WorkflowStatus.ALREADY_DONE
    assert context.daily_action_status('check_in') is DailyActionStatus.CONFIRMED
    assert context.action_records.read('check_in')['submission_attempts'] == 2
    assert session.taps == 0


def test_navigation_reports_not_ready_and_does_not_repeat_entry():
    from hym.core.navigation import NavigationStatus
    from hym.runtime.task_navigation import navigate_task_page
    context, session, spec = setup(lambda _: TASK[:1], page_ready_timeout_seconds=1)
    result = navigate_task_page(context, NavigationController(spec).go_task_page)
    assert result.status is NavigationStatus.NOT_READY
    assert session.taps == session.backs == 0


def test_navigation_keeps_unknown_page_before_back_changes_it_to_task_page():
    def nodes(s):
        if s.backs:
            return TASK
        return (label('entry', '去赚钱'), label('unknown', '待关闭的未知页面'))
    context, session, spec = setup(nodes, page_ready_timeout_seconds=0)
    spec = replace(spec, navigation=replace(spec.navigation, task_entry=text_target('entry', '去赚钱')))
    captured = []
    def capture(*args, **kwargs):
        assert session.backs == 0
        captured.append(kwargs['observation'])
        return ()
    context.diagnostics.capture = Mock(side_effect=capture)
    with patch.object(NavigationController, 'go_home', return_value=True):
        assert NavigationController(spec).go_task_page(context)
    context.diagnostics.capture.assert_called_once()
    assert any(n.node_id == 'unknown' for n in captured[0].ui_nodes)
    event = next(e for e in context.events.events if e.event_type == 'navigation.page.back_recovery')
    assert event.data['observation_id'] == captured[0].observation_id
    assert session.backs == 1


def test_failed_app_validation_cannot_reuse_inner_navigation_success():
    from hym.core.navigation import NavigationResult, NavigationStatus
    from hym.runtime.task_navigation import navigate_task_page, record_navigation
    context, _, _ = setup(lambda _: TASK)
    def app_validation(current):
        record_navigation(current, NavigationResult(NavigationStatus.REACHED))
        return False
    result = navigate_task_page(context, app_validation)
    assert result.status is NavigationStatus.UNKNOWN
    assert not result.reached


def test_navigation_passes_only_remaining_time_to_device_reads():
    context, session, _ = setup(lambda _: (), observation_timeout_seconds=20)
    started = context.timing.clock.now()
    original = session.observe
    def slow_read(request):
        context.timing.clock.sleep(.6)
        return original(request)
    session.observe = slow_read
    with context.navigation_budget.scope('任务页', 3):
        context.actions.wait_until((), lambda _: None, timeout=2, poll_interval=.2)
    timeouts = [request.timeout_seconds for request in session.requests]
    assert timeouts[0] == 3
    assert timeouts[-1] < timeouts[0]
    assert (context.timing.clock.now() - started).total_seconds() <= 2.2


def test_slow_first_observation_can_finish_even_when_poll_window_is_shorter():
    context, session, _ = setup(lambda _: (label('claim', '领取'),))
    original = session.observe
    def capture(request):
        context.timing.clock.sleep(3)
        return original(request)
    session.observe = capture
    found = context.actions.wait_for_any((text_target('claim', '领取'),), timeout=2)
    assert found is not None
    assert session.observations == 1
    assert session.requests[0].timeout_seconds == 12


@pytest.mark.parametrize('reported', [WorkflowStatus.SKIPPED, WorkflowStatus.SUCCESS])
def test_daily_workflow_does_not_hide_a_checkin_without_a_completion_record(reported):
    from hym.apps.daily import DailyTaskSet, DailyWorkflowBuilder
    from hym.runtime.workflow import WorkflowExecutor
    context, session, spec = setup(lambda _: TASK)
    builder = DailyWorkflowBuilder(spec, NavigationController(spec), DailyTaskSet(
        check_in=lambda _: StepOutcome(reported, '入口暂未识别'),
    ))
    result = WorkflowExecutor().run(context, 'daily', '签到', builder.build_business_steps(context))
    assert result.status is WorkflowStatus.NO_PROGRESS
    assert result.outputs['reward_states'] == {'每日签到': 'unconfirmed'}
    assert session.observations == session.taps == 0


def test_locator_query_typo_is_rejected_before_any_device_action():
    from hym.core.targets import LocatorKind, LocatorSpec
    with pytest.raises(ValueError, match='content_desc'):
        LocatorSpec('关闭按钮', LocatorKind.UI_QUERY, options={'content_desc': 'close', 'clickable': True})


TASK = (label('title', '任务中心'), label('content', '日常任务'))


@pytest.mark.parametrize('row_y', [.428, .64, .80])
@pytest.mark.parametrize('native', [True, False])
@pytest.mark.parametrize('day', ['今日', '明日'])
def test_douyin_wallet_entry_follows_signin_row_and_ignores_neighbor_claim_buttons(row_y, native, day):
    context, _, spec = setup(lambda _: (), spec_factory=douyin_spec)
    nodes = [replace(label('meal', '去领取'), bounds=Rect(.77, row_y - .16, .95, row_y - .10))]
    if native:
        nodes.append(replace(label('signin-description', description=f'{day}签到立即领11金币，做任务最高领34461金币'),
                             bounds=Rect(.16, row_y + .005, .71, row_y + .045)))
    observation = Observation(
        context.device_id, ActivityInfo(spec.identity.package_name, 'SplashActivity'),
        ui_nodes=tuple(nodes), ocr_texts=() if native else (
            OcrText('天天领金币', Rect(.16, row_y - .035, .40, row_y - .015), 1, 'vision'),
            OcrText('去领取', Rect(.77, row_y - .16, .95, row_y - .10), 1, 'vision'),
        ),
    )

    state = CheckInTask(spec, lambda _: True)._match_state(
        context, spec.check_in, spec.check_in.stages, observation, committed=False,
    )

    assert state is not None and state[0] == 'action'
    assert state[1].stage_id == '打开钱包签到页'
    assert not state[1].commit_action
    point = state[3].target.point
    assert .8 < point.x < .92 and abs(point.y - row_y) < .03


def test_douyin_other_claim_rows_cannot_become_wallet_signin_entry():
    context, _, spec = setup(lambda _: (), spec_factory=douyin_spec)
    observation = Observation(
        context.device_id, ActivityInfo(spec.identity.package_name, 'SplashActivity'),
        ui_nodes=(label('meal', '吃饭打卡赚金币'), label('claim', '去领取')),
        ocr_texts=(OcrText('去领取', Rect(.77, .77, .95, .82), 1, 'vision'),),
    )
    assert CheckInTask(spec, lambda _: True)._match_state(
        context, spec.check_in, spec.check_in.stages, observation, committed=False,
    ) is None


def test_douyin_wallet_reopen_uses_title_crop_when_full_row_ocr_merges_amount():
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec)
    def recognize(frame, region):
        if region == Rect(.12, .45, .41, .92):
            return (OcrText('天天领金币', Rect(.161, .767, .371, .786), .5, 'vision'),)
        return (OcrText('天天领金币 ¥ 最高35935', Rect(.159, .765, .641, .790), .3, 'vision'),)
    context.actions = ActionController(context, HybridLocator(
        context.random, ocr_engine=SimpleNamespace(recognize=recognize),
    ))
    observation = Observation(context.device_id, session.activity,
                              screenshot=ImageFrame(1, 1, b'\x00\x00\x00'))
    stages = tuple(s for s in spec.check_in.stages if s.reopen_for_confirmation and not s.commit_action)

    state = CheckInTask(spec, lambda _: True)._match_state(
        context, spec.check_in, stages, observation, committed=True,
    )

    assert state is not None and state[0] == 'action'
    assert state[1].stage_id == '打开钱包签到页'
    assert .8 < state[3].target.point.x < .90
    assert .79 < state[3].target.point.y < .82
    assert session.taps == 0


@pytest.mark.parametrize('evidence', ['今日已领', '明日再领'])
def test_douyin_wallet_completion_uses_local_crop_without_lowering_confidence(evidence):
    context, _, spec = setup(lambda _: (), spec_factory=douyin_spec)
    local = Rect(.68, .29, .91, .35) if evidence == '今日已领' else Rect(.04, .28, .40, .37)
    bounds = Rect(.72, .31, .87, .328) if evidence == '今日已领' else Rect(.108, .309, .278, .329)
    def recognize(frame, region):
        if region == local:
            return (OcrText(evidence, bounds, .5 if evidence == '今日已领' else 1, 'vision'),)
        # 当天原图大区域的真实输出：浅色“已”误作“己”，另一行与金额合并且置信度不足。
        return (
            OcrText('今日己领', Rect(.72, .31, .87, .328), .3, 'vision'),
            OcrText('明日再领 ¥12', Rect(.108, .31, .38, .329), .3, 'vision'),
        )
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    observation = Observation(context.device_id, ActivityInfo(spec.identity.package_name, 'CJLiveDummyActivity'),
                              ui_nodes=pending_wallet_nodes()[:2],
                              screenshot=ImageFrame(1, 1, b'\0\0\0'))
    target = spec.check_in.success_targets[0]
    old = replace(target, locators=tuple(l for l in target.locators if '局部OCR' not in l.strategy_id))

    assert not context.actions.resolve_in(old, observation).found
    state = DouyinCheckInTask(spec, lambda _: True)._match_state(
        context, spec.check_in, (), observation, committed=True,
    )
    assert state is not None and state[0] == 'success'
    assert state[3].target.strategy_id == f'钱包{evidence}局部OCR'


def test_douyin_pending_signin_reopens_wallet_for_confirmation_without_resubmitting():
    def nodes(current):
        if current.phase:
            return completed_wallet_nodes()
        return (
            label('title', '天天领金币'),
            replace(label('description', description='今日签到立即领11金币，做任务最高领34461金币'),
                    bounds=Rect(.16, .80, .71, .84)),
        )
    context, session, spec = setup(nodes, spec_factory=douyin_spec, check_in_state_timeout_seconds=0)
    context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION,
                              stage_id='领取今日签到金币', target_id='抖音钱包今日领取')
    context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN,
                              stage_id='领取今日签到金币', target_id='抖音钱包今日领取')

    outcome = DouyinCheckInTask(spec, lambda _: True).run(context)

    assert outcome.status is WorkflowStatus.SUCCESS
    assert session.taps == 1  # 唯一点击是重新打开结果页。
    assert session.backs == 1
    assert context.daily_action_status('check_in') is DailyActionStatus.CONFIRMED
    stages = [e.data['stage_id'] for e in context.events.events
              if e.event_type == 'reward.check_in.stage.matched']
    assert stages == ['打开钱包签到页']


def pending_wallet_nodes():
    return tuple(replace(label(name, text), bounds=rect) for name, text, rect in (
        ('wallet', '我的钱包', Rect(.10, .05, .32, .08)),
        ('earnings', '累计金币收益', Rect(.10, .24, .40, .27)),
        ('pending', '今日可领', Rect(.10, .37, .27, .39)),
        ('amount', '10', Rect(.32, .37, .38, .39)),
        ('claim', '领取', Rect(.75, .37, .83, .39)),
    ))


def completed_wallet_nodes():
    return (*pending_wallet_nodes()[:2], replace(label('done', '今日已领'), bounds=Rect(.72, .31, .87, .33)))


@pytest.mark.parametrize('case', ['pending', 'young', 'zero', 'foreign', 'wallet', 'earnings', 'pending_caption', 'amount', 'claim'])
def test_douyin_wallet_pending_requires_a_complete_fresh_wallet_frame(case):
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec)
    context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION)
    session.clock.sleep(5 if case == 'young' else 61)
    nodes = pending_wallet_nodes()
    if case in {'wallet', 'earnings', 'amount', 'claim', 'pending_caption'}:
        nodes = tuple(n for n in nodes if n.node_id != ('pending' if case == 'pending_caption' else case))
    if case == 'zero':
        nodes = tuple(replace(n, text='0') if n.node_id == 'amount' else n for n in nodes)
    activity = ActivityInfo('other.app') if case == 'foreign' else session.activity
    observation = Observation(context.device_id, activity, ui_nodes=nodes)
    state = DouyinCheckInTask(spec, lambda _: True)._match_state(
        context, spec.check_in, (), observation, committed=True,
    )
    assert (state is not None and state[0] == 'not_done') is (case == 'pending')
    assert context.action_records.read('check_in')['correction_attempts'] == 0
    assert session.taps == 0


@pytest.mark.parametrize('layout', ['tall', 'compact'])
@pytest.mark.parametrize('missing', [None, 'wallet', 'earnings', 'pending', 'amount', 'claim'])
def test_douyin_wallet_crop_reads_complete_titles_without_accepting_merged_labels(missing, layout):
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec)
    context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION)
    session.clock.sleep(61)
    # 真机宽区域将去实名／箭头拼进标题；局部识别保留完整文字且置信度为 1。
    records = {
        Rect(.05, .03, .55, .12): ('merged_wallet', '＜我的钱包 去实名', Rect(.048, .047, .434, .086), .3),
        Rect(.10, .045, .32, .085): ('wallet', '我的钱包', Rect(.122, .052, .311, .077), 1),
        Rect(.05, .15, .50, .32): ('merged_earnings', '累计金币收益＞', Rect(.094, .245, .406, .272), .5),
        Rect(.08, .21, .37, .29): ('earnings', '累计金币收益', Rect(.094, .247, .364, .271), 1),
        Rect(.05, .20, .46, .43): ('pending', '今日可领', Rect(.105, .370, .274, .394), 1),
        Rect(.28, .20, .46, .43): ('amount', '10', Rect(.327, .372, .377, .390), 1),
        Rect(.65, .20, .95, .43): ('claim', '领取', Rect(.756, .372, .833, .392), 1),
    }
    if layout == 'compact':
        # 2026-11-02 旧机实图：收益标题与领取按钮都上移，宽按钮区无 OCR 结果。
        records.update({
            Rect(.08, .21, .37, .29): ('total', '21', Rect(.094, .226, .169, .253), 1),
            Rect(.08, .175, .37, .215): ('earnings', '累计金币收益', Rect(.094, .183, .364, .207), 1),
            Rect(.05, .20, .46, .43): ('pending', '今日可领', Rect(.105, .305, .277, .329), 1),
            Rect(.28, .20, .46, .43): ('amount', '12', Rect(.327, .307, .377, .325), 1),
            Rect(.68, .29, .91, .35): ('claim', '领取', Rect(.758, .307, .832, .326), 1),
        })
        records.pop(Rect(.65, .20, .95, .43))
    def recognize(frame, region):
        row = records.get(region)
        return () if row is None or row[0] == missing else (OcrText(row[1], row[2], row[3], 'vision'),)
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    observation = Observation(context.device_id, session.activity, screenshot=ImageFrame(1, 1, b'\0\0\0', 'BGR'))

    state = DouyinCheckInTask(spec, lambda _: True)._match_state(
        context, spec.check_in, (), observation, committed=True,
    )

    assert (state is not None and state[0] == 'not_done') is (missing is None)
    assert session.observations == session.taps == 0
    assert context.action_records.read('check_in')['correction_attempts'] == 0


@pytest.mark.parametrize('claim_succeeds', [True, False])
def test_douyin_wallet_corrects_pending_once_and_never_replays_again(claim_succeeds):
    def nodes(session):
        if claim_succeeds and session.taps:
            return completed_wallet_nodes()
        return pending_wallet_nodes()
    context, session, spec = setup(nodes, spec_factory=douyin_spec, check_in_state_timeout_seconds=0)
    context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION,
                              stage_id='领取今日签到金币', target_id='抖音钱包今日领取')
    context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN,
                              stage_id='领取今日签到金币', target_id='抖音钱包今日领取')
    session.clock.sleep(61)
    task = DouyinCheckInTask(spec, lambda _: True)
    outcome = task.run(context)
    assert (outcome.status is WorkflowStatus.SUCCESS) is claim_succeeds
    assert session.taps == 1
    assert context.action_records.read('check_in')['submission_attempts'] == 2
    assert context.action_records.read('check_in')['correction_attempts'] == 1
    session.clock.sleep(1900)
    task.run(context)
    assert session.taps == 1
    assert context.action_records.read('check_in')['submission_attempts'] == 2


@pytest.mark.parametrize('title', ['7天签到得32816金币', '7天签到得100金币', '领取购物优惠券', None])
def test_fanqie_weekly_signin_claim_requires_its_own_coin_panel(title):
    context, session, spec = setup(lambda _: (), spec_factory=fanqie_novel_spec)
    texts = [OcrText('立即领取', Rect(.420, .628, .583, .648), 1, 'vision')]
    if title:
        texts.append(OcrText(title, Rect(.231, .244, .761, .272), 1, 'vision'))
    observation = Observation(context.device_id, session.activity, ocr_texts=tuple(texts))

    state = FanqieNovelCheckInTask(spec, lambda _: True)._match_state(
        context, spec.check_in, spec.check_in.stages, observation, committed=False,
    )

    if title and title.startswith('7天签到得'):
        assert state is not None and state[0] == 'action'
        assert state[1].stage_id == '领取七日签到金币'
        assert state[1].commit_action and not state[1].ad_after_action
        assert state[3].target.evidence == '立即领取'
        assert NavigationController.find_preserved_layer(context, spec.navigation.task_preserve, observation)
        assert NavigationController.find_popup_close_in(context, spec.navigation.task_intercepts, observation) is None
    else:
        assert state is None
    assert session.observations == session.taps == 0
    assert context.action_records.read('check_in')['submission_attempts'] == 0


@pytest.mark.parametrize('confirm_visible', [True, False])
@pytest.mark.parametrize('kind', ['standard', 'full', 'early', 'browse'])
def test_hema_ad_exit_confirmation_takes_priority_over_the_ad_behind_it(confirm_visible, kind):
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    texts = [OcrText('15秒更快拿奖', Rect(.20, .29, .80, .33), 1, 'vision')]
    if confirm_visible:
        texts.extend((
            OcrText('确认要离开吗？' if kind == 'browse' else
                    '完整观看即可获得奖励' if kind == 'full' else '观看满15秒即可获得奖励',
                    Rect(.35, .472, .64, .497) if kind == 'browse' else Rect(.261, .449, .737, .470),
                    1, 'vision'),
            OcrText('放弃奖励离开', Rect(.170, .557, .428, .578), 1, 'vision'),
            OcrText('抓住奖励机会', Rect(.57, .557, .83, .578), 1, 'vision'),
        ) if kind != 'early' else (
            OcrText('点击进入浏览5秒 提前领奖', Rect(.104, .318, .896, .349), .5, 'vision'),
            OcrText('残忍离开', Rect(.425, .767, .575, .785), 1, 'vision'),
            OcrText('提前领奖', Rect(.40, .59, .61, .62), 1, 'vision'),
        ))
    observation = Observation(context.device_id, session.activity, ocr_texts=tuple(texts))

    close = NavigationController.find_popup_close_in(context, spec.navigation.home_intercepts, observation)

    assert close is not None
    if confirm_visible:
        assert close.target_id == '河马剧场确认放弃奖励离开'
        if kind != 'early':
            assert close.point.x < .48 and .54 < close.point.y < .59
        else:
            assert .34 < close.point.x < .66 and .76 < close.point.y < .80
        assert context.actions.resolve_in(spec.ad.exit_prompt_markers[0], observation).found
        assert context.actions.resolve_in(spec.ad.exit_prompt_close_targets[0], observation).found
    else:
        assert close.target_id == '河马剧场关闭更快拿奖广告'
    assert session.observations == session.taps == 0


@pytest.mark.parametrize('scene', ['receipt', 'claim', 'still_pending', 'stuck'])
def test_douyin_pending_confirmation_returns_from_scrolled_list_before_opening_wallet(scene):
    def nodes(s):
        if not s.taps or scene == 'stuck':
            return (replace(label('top', '返回顶部'), bounds=Rect(.80, .07, .95, .10)),)
        if s.taps == 1:
            return (
                label('title', '天天领金币'),
                replace(label('description', description='今日签到立即领10金币，做任务最高领34461金币'),
                        bounds=Rect(.16, .80, .71, .84)),
            )
        if scene == 'receipt' or scene == 'claim' and s.taps >= 3:
            return completed_wallet_nodes()
        return pending_wallet_nodes()
    context, session, spec = setup(nodes, spec_factory=douyin_spec, check_in_state_timeout_seconds=0)
    context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION,
                              stage_id='领取今日签到金币', target_id='抖音钱包今日领取')
    context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN)
    session.clock.sleep(61)

    outcome = DouyinCheckInTask(spec, lambda _: True).run(context)

    assert (outcome.status is WorkflowStatus.SUCCESS) is (scene in {'receipt', 'claim'})
    assert session.taps == {'receipt': 2, 'claim': 3, 'still_pending': 3, 'stuck': 1}[scene]
    record = context.action_records.read('check_in')
    assert record['submission_attempts'] == (2 if scene in {'claim', 'still_pending'} else 1)
    assert record['correction_attempts'] == int(scene in {'claim', 'still_pending'})
    stages = [e.data['stage_id'] for e in context.events.events
              if e.event_type == 'reward.check_in.stage.matched']
    assert stages[:2] == (['回到任务页顶部'] if scene == 'stuck' else ['回到任务页顶部', '打开钱包签到页'])


@pytest.mark.parametrize('popup_factory', [_jump_game_popup, _sign_in_panel])
@pytest.mark.parametrize('close_present', [True, False])
def test_fanqie_close_description_never_resolves_an_unrelated_clickable_button(popup_factory, close_present):
    context, _, _ = setup(lambda _: (), spec_factory=fanqie_novel_spec)
    # 两个控件均在关闭区域，只有描述区分“继续签到”与真正的关闭按钮。
    nodes = [replace(label('submit', description='继续签到'), clickable=True,
                     bounds=Rect(.40, .73, .60, .80))]
    if close_present:
        nodes.append(replace(label('close', description='close button'), clickable=True,
                             bounds=Rect(.46, .75, .54, .79)))
    popup = popup_factory()
    observation = Observation(context.device_id, context.session.activity, ui_nodes=tuple(nodes))

    resolved = context.actions.resolve_in(popup.close_target, observation)

    if close_present:
        assert resolved.found and resolved.target.metadata['node_id'] == 'close'
    else:
        # 已有受标题保护的坐标兜底可以保留，但绝不能把无关原生按钮当关闭按钮。
        assert not resolved.found or '坐标' in resolved.target.strategy_id


@pytest.mark.parametrize('popup_visible', [True, False])
def test_fanqie_meal_campaign_close_requires_its_title(popup_visible):
    context, session, spec = setup(lambda _: (), spec_factory=fanqie_novel_spec)
    popup = next(item for item in spec.navigation.task_intercepts
                 if item.marker.target_id == '番茄小说限时加餐活动弹窗')
    observation = Observation(context.device_id, session.activity, ocr_texts=(
        OcrText('吃饭还能赚金币', Rect(.30, .186, .70, .219), 1, 'vision'),
    ) if popup_visible else ())

    closed = NavigationController.dismiss_popup_in(context, (popup,), observation)

    assert bool(closed) is popup_visible
    assert session.taps == int(popup_visible)
    assert context.daily_value('check_in') is None


@pytest.mark.parametrize('tap_changes_page', [True, False])
def test_ad_prompt_uses_current_visual_target_and_only_confirms_observed_exit(tap_changes_page):
    start = target('广告播放', text_locator('播放文本', '广告播放'))
    strong = target('坚持退出', ocr_locator('退出OCR', '坚持退出', mode='exact'))
    weak = target('关闭结构', text_locator('弱结构替身', '关闭结构'))
    exit_target = target('任务页', text_locator('任务文本', '任务中心'))
    context, session, _ = setup(lambda s: (
        (label('playing', '广告播放'),) if s.phase == 0 else
        (label('weak', '关闭结构'),) if s.phase == 1 else TASK
    ), ad_fallback_wait_seconds=0)
    # 真正的截图 OCR 位于明确的退出按钮；原生观察只剩另一个结构关闭点。
    context.actions.locator = HybridLocator(
        context.random, ocr_engine=SimpleNamespace(recognize=lambda *args: ()),
    )
    original_observe = session.observe
    def observe(request):
        result = original_observe(request)
        if session.phase == 1 and request.include_screenshot:
            return replace(result, observation=replace(result.observation, ocr_texts=(
                OcrText('坚持退出', Rect(.3, .65, .7, .75), 1, 'vision'),
            )))
        return result
    session.observe = observe
    clicked = []
    def tap(point, duration):
        clicked.append(point)
        if tap_changes_page and point.y > .6:
            session.phase = 2
        return ActionResult.success('tap')
    session.tap = tap
    spec = AdSpec(
        start_markers=(start,), continue_targets=(), next_sequences=(),
        close_targets=(), final_close_targets=(), exit_targets=(exit_target,),
        exit_prompt_markers=(strong, weak), exit_prompt_close_targets=(strong, weak),
        exit_after_wait_with_back=True, max_cycles=3, max_back_attempts=0,
    )

    outcome = AdStateMachine().run(context, spec)

    assert clicked and all(point.y > .6 for point in clicked)
    # 入场一帧、状态循环三帧；失败时另有最终退出检查，点击不重新读取。
    assert session.observations == (4 if tap_changes_page else 5)
    events = [event.event_type for event in context.events.events]
    assert 'ad.exit.prompt.close.requested' in events
    assert ('ad.exit.prompt.closed' in events) is tap_changes_page
    assert outcome.status is (WorkflowStatus.PARTIAL if tap_changes_page else WorkflowStatus.RETRYABLE_FAILURE)


@pytest.mark.parametrize('pending', [False, True])
def test_unrecognized_signin_keeps_the_judged_observation_without_more_device_reads(pending):
    context, session, spec = setup(lambda _: TASK, check_in_state_timeout_seconds=0)
    if pending:
        context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION,
                                  stage_id='领取签到奖励')
    artifact = ArtifactRef('unknown-signin', '页面结构', '/evidence.json', 'application/json')
    context.diagnostics.capture = Mock(return_value=(artifact,))
    with patch.object(context.actions, 'observe_for', wraps=context.actions.observe_for) as observe:
        outcome = CheckInTask(spec, lambda _: True).run(context)

    assert session.observations == observe.call_count == 1
    assert session.taps == session.backs == 0
    assert outcome.status is (WorkflowStatus.RETRYABLE_FAILURE if pending else WorkflowStatus.NO_PROGRESS)
    assert outcome.outputs['reward_state'] == 'unconfirmed'
    assert outcome.artifacts == (artifact,)
    snapshot = context.diagnostics.capture.call_args.kwargs['observation']
    assert snapshot.ui_nodes == TASK
    assert context.daily_value('check_in') is None
    event = next(e for e in context.events.events if e.event_type == 'reward.check_in.unrecognized')
    assert event.artifacts == (artifact,)
    assert event.data['committed'] is pending
    assert event.status == 'uncertain'


@pytest.mark.parametrize('top', [.746, .80])
def test_hema_recommendation_and_fullscreen_episode_rows_are_countable(top):
    context, _, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    observation = Observation(
        context.device_id, ActivityInfo(spec.identity.package_name, 'MainActivity'),
        ocr_texts=(OcrText('第1集 苏晚一岁时被遗弃…展开', Rect(.03, top, .81, top + .024), .5, 'vision'),),
    )
    result = VideoContentClassifier().classify(context, spec.video, observation)
    assert result.kind is VideoContentKind.NORMAL
    assert result.matched_target_id == spec.video.feed_marker.target_id
    identity = context.actions.resolve_in(spec.video.item_identity_targets[1], observation)
    assert identity.found
    assert identity.target.evidence == '第1集 苏晚一岁时被遗弃…展开'


def test_task_entry_waits_through_transient_launcher_without_backing_out():
    context, session, spec = setup(lambda _: (), page_ready_timeout_seconds=12)
    def nodes(current):
        if current.phase == 0:
            current.activity = ActivityInfo(spec.identity.package_name, 'HomeActivity')
            return (replace(label('home', '首页'), bounds=Rect(0, .9, .2, 1)),)
        ready = (current.clock.now() - current.action_at).total_seconds() >= 6
        current.activity = (ActivityInfo(spec.identity.package_name, 'KwaiRnActivity') if ready
                            else ActivityInfo('com.huawei.android.launcher', 'NewSimpleLauncher'))
        return TASK if ready else ()
    session.nodes = nodes
    session.activity = ActivityInfo(spec.identity.package_name, 'HomeActivity')
    with patch.object(NavigationController, 'go_home', return_value=True):
        assert NavigationController(spec).go_task_page(context)
    assert session.backs == 0
    assert session.taps == 1


def test_novel_task_navigation_preserves_pending_signin_panel():
    context, session, spec = setup(lambda _: (
        label('task', '福利中心'), label('panel', '今日签到可领'),
    ), spec_factory=fanqie_novel_spec)
    context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN,
                              workflow_id='daily', step_id='每日签到')

    assert NavigationController(spec).go_task_page(context)
    assert session.taps == session.backs == 0
    assert context.daily_action_status('check_in') is DailyActionStatus.UNCERTAIN


def test_novel_home_navigation_closes_pending_signin_panel_without_claiming_it():
    def nodes(session):
        if session.phase == 0:
            return (label('task', '福利中心'), label('panel', '今日签到可领'))
        return (
            replace(label('home', '书城'), bounds=Rect(0, .91, .2, .99)),
            UiNode('book', None, resource_id='com.dragon.read:id/gb1', clickable=True,
                   bounds=Rect(.1, .3, .9, .7)),
        )

    context, session, spec = setup(nodes, spec_factory=fanqie_novel_spec)
    context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN,
                              workflow_id='daily', step_id='每日签到')
    with patch.object(session, 'tap', wraps=session.tap) as tap:
        assert NavigationController(spec).go_home(context, select_tab=True)

    assert session.taps == 1 and session.backs == 0
    assert .73 < tap.call_args.args[0].y < .82
    assert context.daily_value('check_in') is None
    assert context.daily_action_status('check_in') is DailyActionStatus.UNCERTAIN


def test_novel_canvas_bookstore_is_recognized_without_backing_out_of_the_app():
    context, session, spec = setup(lambda _: (), spec_factory=fanqie_novel_spec)
    context.actions = ActionController(context, HybridLocator(
        DeterministicRandom(), ocr_engine=SimpleNamespace(),
    ))
    original_observe = session.observe
    def observe(request):
        result = original_observe(request)
        return replace(result, observation=replace(result.observation, ocr_texts=(
            OcrText('书城', Rect(.05, .95, .16, .99), .95, 'test'),
            OcrText('推荐榜', Rect(.08, .19, .24, .23), .95, 'test'),
        ) if request.include_screenshot else ()))
    session.observe = observe

    assert NavigationController(spec).go_home(context, select_tab=True)
    assert session.screenshots >= 1
    assert session.taps == session.backs == 0


def test_novel_bookstore_footer_alone_does_not_prove_home_page():
    context, _, spec = setup(lambda _: (), spec_factory=fanqie_novel_spec)
    observation = Observation('slow-device', ActivityInfo('com.dragon.read', 'MainActivity'),
                              ocr_texts=(OcrText('书城', Rect(.05, .95, .16, .99), .95, 'test'),))
    assert context.actions.locator.resolve(spec.navigation.home_tab, observation).target is not None
    assert context.actions.locator.resolve(spec.navigation.home_marker, observation).target is None


def test_baidu_video_tab_with_bottom_bar_can_enter_rewards_without_back_recovery():
    def nodes(session):
        if session.taps:
            return (label('task', '金币收益'),)
        return (replace(label('bottom', '百度'), bounds=Rect(.02, .94, .2, .99)),
                replace(label('entry', '任务'), bounds=Rect(.42, .94, .58, .99)))
    context, session, spec = setup(nodes, spec_factory=baidu_lite_spec)
    session.activity = ActivityInfo(spec.identity.package_name, 'VideoTabActivity')
    show_native_labels_on_screen(context, session)
    assert BaiduLiteNavigationController(spec).go_task_page(context)
    assert session.taps == 1 and session.backs == 0


def test_baidu_video_activity_without_bottom_bar_is_not_a_task_source():
    context, session, spec = setup(lambda _: (label('video', '全屏观看'),), spec_factory=baidu_lite_spec)
    session.activity = ActivityInfo(spec.identity.package_name, 'VideoTabActivity')
    assert not context.actions.match_page(spec.navigation.home_page).matched


def test_baidu_audio_helper_campaign_is_closed_before_accepting_background_tasks():
    def nodes(session):
        page = (label('task', '金币收益'),)
        return page if session.taps else (*page,
            replace(label('helper', '添加赚钱助手 提醒您每日赚金币'), bounds=Rect(.15, .47, .9, .51)))
    context, session, spec = setup(nodes, spec_factory=baidu_audio_spec)
    assert NavigationController(spec).go_task_page(context)
    assert session.taps == 1 and session.backs == 0
    assert context.daily_action_status('check_in') is DailyActionStatus.NOT_STARTED


@pytest.mark.parametrize('text,bounds', [
    ('微信登录领取', Rect(.2, .6, .8, .66)), ('登录秒提现', Rect(.3, .14, .7, .18)),
])
def test_baidu_audio_stops_at_new_login_panels(text, bounds):
    context, session, _ = setup(lambda _: (replace(label('login', text), bounds=bounds),),
                                spec_factory=baidu_audio_spec)
    outcome = check_login(context)
    assert outcome.status is WorkflowStatus.FATAL
    assert session.taps == session.backs == 0


@pytest.mark.parametrize('native_home_visible', [False, True])
def test_home_navigation_checks_canvas_intercept_even_with_native_only_home_markers(native_home_visible):
    book = UiNode('book', None, resource_id='com.dragon.read:id/gb1', clickable=True,
                  bounds=Rect(.1, .3, .9, .7))
    home = replace(label('home', '书城'), bounds=Rect(0, .91, .2, .99))
    def nodes(session):
        if session.phase or native_home_visible:
            return (home, book)
        return (label('task', '福利中心'),)

    context, session, spec = setup(nodes, spec_factory=fanqie_novel_spec)
    context.actions = ActionController(context, HybridLocator(
        DeterministicRandom(), ocr_engine=SimpleNamespace(),
    ))
    original_observe = session.observe
    def observe(request):
        result = original_observe(request)
        if request.include_screenshot and session.phase == 0:
            return replace(result, observation=replace(result.observation, ocr_texts=(
                OcrText('今日签到可领', Rect(.10, .31, .35, .35), .95, 'test'),
            )))
        return result
    session.observe = observe
    context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN)

    assert NavigationController(spec).go_home(context, select_tab=True)
    assert session.screenshots >= 1
    assert session.taps == 1 and session.backs == 0
    assert context.daily_action_status('check_in') is DailyActionStatus.UNCERTAIN


def test_native_home_without_declared_canvas_intercept_needs_no_screenshot():
    context, session, spec = setup(lambda _: (
        replace(label('home', '书城'), bounds=Rect(0, .91, .2, .99)),
        UiNode('book', None, resource_id='com.dragon.read:id/gb1', clickable=True,
               bounds=Rect(.1, .3, .9, .7)),
    ), spec_factory=fanqie_novel_spec)
    spec = replace(spec, navigation=replace(spec.navigation, home_intercepts=()))

    assert NavigationController(spec).go_home(context, select_tab=True)
    assert session.screenshots == session.taps == session.backs == 0


def test_hema_signin_navigation_scrolls_until_entry_is_visible_without_submitting():
    def nodes(session):
        return (label('task', '福利中心'),) + (
            (replace(label('entry', '去签到'), bounds=Rect(.75, .35, .95, .45)),)
            if session.phase else ()
        )

    context, session, spec = setup(nodes, spec_factory=hema_theater_spec)
    context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN,
                              workflow_id='daily', step_id='每日签到')
    with patch.object(session, 'swipe', wraps=session.swipe) as swipe:
        assert HemaCheckInPageNavigator(spec, NavigationController(spec))(context)

    swipe.assert_called_once()
    assert swipe.call_args.args[0].start.y < swipe.call_args.args[0].end.y
    assert session.taps == 0
    assert context.daily_action_status('check_in') is DailyActionStatus.UNCERTAIN


def test_hema_signin_navigation_leaves_existing_claim_panel_in_place():
    context, session, spec = setup(lambda _: (
        label('task', '福利中心'),
        replace(label('panel', '立即签到+988金币'), bounds=Rect(.2, .65, .8, .72)),
    ), spec_factory=hema_theater_spec)
    with patch.object(session, 'swipe', wraps=session.swipe) as swipe:
        assert HemaCheckInPageNavigator(spec, NavigationController(spec))(context)

    swipe.assert_not_called()
    assert session.taps == session.backs == 0


def test_canvas_promotion_is_closed_before_accepting_native_task_page_behind_it():
    context, session, spec = setup(lambda _: (label('task', '福利中心'),),
                                    spec_factory=fanqie_novel_spec)
    context.actions = ActionController(context, HybridLocator(
        context.random, ocr_engine=SimpleNamespace(recognize=lambda *args: ()),
    ))
    original = context.actions.observe
    def visual(observation):
        current = original(include_ui_tree=False, include_screenshot=True)
        return replace(current, ocr_texts=(
            OcrText('玩跳一跳', Rect(.25, .16, .59, .22), .5, 'test'),
            OcrText('×', Rect(.47, .778, .53, .804), .3, 'test'),
        ) if session.phase == 0 else ())
    points = []
    tap = session.tap
    def record_tap(point, duration):
        points.append(point)
        return tap(point, duration)
    session.tap = record_tap
    with patch.object(context.actions, 'with_screenshot', side_effect=visual):
        assert NavigationController(spec).go_task_page(context)
    assert session.taps == 1
    assert .77 < points[0].y < .81
    assert session.backs == 0


def test_audio_boost_overlay_is_closed_before_accepting_task_page():
    context, session, spec = setup(lambda _: (label('task', '精选福利'),),
                                    spec_factory=baidu_audio_spec)
    context.actions = ActionController(context, HybridLocator(
        context.random, ocr_engine=SimpleNamespace(recognize=lambda *args: ()),
    ))
    original = context.actions.observe
    def visual(observation):
        current = original(include_ui_tree=False, include_screenshot=True)
        return replace(current, ocr_texts=(
            OcrText('送你一个翻倍特权', Rect(.31, .284, .69, .307), 1.0, 'test'),
            OcrText('X', Rect(.809, .26, .846, .279), .3, 'test'),
        ) if session.phase == 0 else ())
    points = []
    tap = session.tap
    def record_tap(point, duration):
        points.append(point)
        return tap(point, duration)
    session.tap = record_tap
    with patch.object(context.actions, 'with_screenshot', side_effect=visual):
        assert NavigationController(spec).go_task_page(context)
    assert session.taps == 1
    assert .80 < points[0].x < .85 and .26 < points[0].y < .28
    assert session.backs == 0


@pytest.mark.parametrize('visible', [True, False])
def test_audio_thirty_day_challenge_is_closed_only_with_its_own_title(visible):
    context, session, spec = setup(lambda _: (label('task', '精选福利'),),
                                  spec_factory=baidu_audio_spec)
    context.actions.locator = HybridLocator(
        context.random, ocr_engine=SimpleNamespace(recognize=lambda *args: ()),
    )
    original = context.actions.observe
    def visual(observation):
        current = original(include_ui_tree=False, include_screenshot=True)
        return replace(current, ocr_texts=(
            OcrText('连续签到30天，必得20元', Rect(.20, .23, .80, .26), 1, 'vision'),
        ) if visible and session.phase == 0 else ())
    points = []
    original_tap = session.tap
    def tap(point, duration):
        points.append(point)
        return original_tap(point, duration)
    session.tap = tap
    with patch.object(context.actions, 'with_screenshot', side_effect=visual):
        assert NavigationController(spec).go_task_page(context)
    assert session.taps == int(visible)
    assert not points or (.88 < points[0].x < .90 and .13 < points[0].y < .14)
    assert session.backs == 0
    assert context.daily_value('check_in') is None


def test_hema_expected_signin_dialog_is_kept_for_business_state_machine():
    dialog = UiNode('signin-dialog', None, class_name='android.app.Dialog',
                    bounds=Rect(.05, .3, .95, .8), visible=True)
    submit = UiNode('submit', 'signin-dialog', text='立即签到 +988金币',
                    bounds=Rect(.15, .64, .85, .72), visible=True)
    context, session, spec = setup(lambda _: (dialog, submit), spec_factory=hema_theater_spec)

    assert NavigationController(spec).go_task_page(context)

    assert session.taps == 0


def test_hema_signin_navigation_does_not_scroll_again_when_already_at_top():
    context, session, spec = setup(lambda _: (
        replace(label('top', '金币余额(币)'), bounds=Rect(.04, .12, .28, .16)),
    ), spec_factory=hema_theater_spec)
    with patch.object(NavigationController, 'go_task_page', return_value=True):
        assert HemaCheckInPageNavigator(spec, NavigationController(spec))(context)
    assert session.phase == 0
    assert session.observations == 1
    assert session.taps == 0


def hema_receipt(context, *, date=None, package=None, amount='+1888', heading='账户明细'):
    return Observation(context.device_id, ActivityInfo(package or context.app.package_name), ocr_texts=(
        OcrText(heading, Rect(.3, .06, .6, .09), .99, 'fake'),
        OcrText('签到任务赠送', Rect(.05, .60, .40, .62), .99, 'fake'),
        OcrText(date or context.business_date.isoformat(), Rect(.05, .63, .25, .65), .99, 'fake'),
        OcrText(amount, Rect(.8, .60, .95, .62), .99, 'fake'),
    ))


@pytest.mark.parametrize('date,package,amount,heading', [
    (None, None, '+1888', '账户明细'),
    ('2000-01-01', None, '+1888', '账户明细'),
    (None, 'com.other', '+1888', '账户明细'),
    (None, None, '-1888', '账户明细'),
    (None, None, '+1888', '其他页面'),
])
def test_hema_receipt_requires_today_same_app_ledger_and_positive_amount(date, package, amount, heading):
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    observation = hema_receipt(context, date=date, package=package, amount=amount, heading=heading)
    result = HemaCheckInTask(spec, lambda _: True)._receipt_in(context, observation)
    assert bool(result) == (date is package is None and amount == '+1888' and heading == '账户明细')


def test_hema_receipt_cannot_borrow_today_date_or_amount_from_another_row():
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    old = hema_receipt(context, date='2000-01-01')
    observation = replace(old, ocr_texts=old.ocr_texts + (
        OcrText(context.business_date.isoformat(), Rect(.05, .76, .25, .78), .99, 'fake'),
    ))
    assert HemaCheckInTask(spec, lambda _: True)._receipt_in(context, observation) is None
    other_row_amount = replace(hema_receipt(context), ocr_texts=tuple(
        replace(item, bounds=Rect(.8, .76, .95, .78)) if item.text == '+1888' else item
        for item in hema_receipt(context).ocr_texts
    ))
    assert HemaCheckInTask(spec, lambda _: True)._receipt_in(context, other_row_amount) is None


def test_hema_reconciles_pending_from_receipt_without_committing_again():
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION, stage_id='提交今日签到')
    observation = hema_receipt(context)
    task = HemaCheckInTask(spec, lambda _: True)
    evidence = task._receipt_in(context, observation)
    with patch.object(HemaCheckInTask, '_find_receipt', return_value=(observation, evidence)):
        result = task.run(context)
    assert result.status is WorkflowStatus.ALREADY_DONE
    assert session.taps == 0
    assert context.daily_action_status('check_in') is DailyActionStatus.CONFIRMED
    assert context.daily_value('action:check_in')['details']['evidence_kind'] == 'dated_receipt'


def test_hema_missing_receipt_keeps_pending_without_false_confirmation():
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN, stage_id='提交今日签到')
    with patch.object(HemaCheckInTask, '_find_receipt', return_value=None):
        result = HemaCheckInTask(spec, lambda _: True).run(context)
    assert result.status is WorkflowStatus.RETRYABLE_FAILURE
    assert context.daily_action_status('check_in') is DailyActionStatus.UNCERTAIN
    assert session.taps == 0
    assert session.backs == 0


def test_promotion_arriving_after_navigation_does_not_receive_background_signin_tap():
    context, session, spec = setup(lambda s: (
        (replace(label('open', '签到领金币'), bounds=Rect(.10, .40, .50, .44)),) if s.phase < 2 else
        (label('video', '看视频签到'),) if s.phase == 2 else
        (label('done', '今日已签到'),)
    ), spec_factory=fanqie_novel_spec)
    context.actions = ActionController(context, HybridLocator(
        context.random, ocr_engine=SimpleNamespace(recognize=lambda *args: ()),
    ))
    original = session.observe
    def visual(request):
        current = original(request)
        if not request.include_screenshot:
            return current
        return replace(current, observation=replace(current.observation, ocr_texts=(
            OcrText('玩跳一跳', Rect(.25, .16, .59, .22), .5, 'test'),
            OcrText('×', Rect(.47, .778, .53, .804), .3, 'test'),
        ) if session.phase == 0 else (OcrText('清晰页面', Rect(0, 0, .1, .1), 1, 'test'),)))
    taps = []
    tap = session.tap
    def record_tap(point, duration):
        taps.append((point, context.daily_action_status('check_in')))
        return tap(point, duration)
    session.tap = record_tap
    with patch.object(session, 'observe', side_effect=visual), patch(
        'hym.runtime.ads.AdStateMachine.run', return_value=StepOutcome.success('广告结束'),
    ):
        outcome = FanqieNovelCheckInTask(spec, lambda _: True).run(context)
    assert outcome.status is WorkflowStatus.SUCCESS
    assert len(taps) == 4
    assert .77 < taps[0][0].y < .81
    assert [status for _, status in taps] == [
        DailyActionStatus.NOT_STARTED, DailyActionStatus.NOT_STARTED,
        DailyActionStatus.PENDING_CONFIRMATION, DailyActionStatus.CONFIRMED,
    ]


def test_failed_navigation_is_not_replayed_by_the_next_task_but_recovers_when_ready():
    context, session, spec = setup(lambda _: (), task_navigation_retry_cooldown_seconds=45)
    navigation = NavigationController(spec)
    with patch.object(NavigationController, 'go_home', return_value=False) as home:
        assert not navigation.go_task_page(context)
        assert not navigation.go_task_page(context)
        assert home.call_count == 1
        # 失败缓存不会阻止已经加载完成的真实任务页。
        session.nodes = lambda _: TASK
        assert navigation.go_task_page(context)
        assert home.call_count == 1
    assert session.backs == session.taps == 0


def test_failed_navigation_retry_window_expires_without_being_extended_by_callers():
    context, session, spec = setup(lambda _: (), task_navigation_retry_cooldown_seconds=45)
    navigation = NavigationController(spec)
    with patch.object(NavigationController, 'go_home', return_value=False) as home:
        assert not navigation.go_task_page(context)
        context.timing.clock.sleep(30)
        assert not navigation.go_task_page(context)
        assert home.call_count == 1
        context.timing.clock.sleep(16)
        assert not navigation.go_task_page(context)
        assert home.call_count == 2


def hema_signin_nodes(session):
    if session.phase == 0:
        return (replace(label('entry', '去签到'), bounds=Rect(.8, .36, .95, .45)),)
    if session.phase == 1:
        return (replace(label('submit', '立即签到 +988金币'), bounds=Rect(.2, .66, .8, .72)),)
    return (replace(label('done', '已签到'), bounds=Rect(.8, .36, .95, .45)),)


@pytest.mark.parametrize('tap_delivers', [True, False])
def test_hema_explicit_not_done_panel_allows_one_correction_and_keeps_history(tap_delivers):
    def nodes(s):
        if s.taps and tap_delivers:
            return (replace(label('done', '明日签到可领'), bounds=Rect(.10, .38, .50, .42)),)
        return (
            replace(label('eligible', '今日签到可领'), bounds=Rect(.10, .38, .50, .42)),
            replace(label('submit', '立即签到+1888金币'), bounds=Rect(.20, .67, .80, .71)),
        )
    context, session, spec = setup(nodes, spec_factory=hema_theater_spec, check_in_state_timeout_seconds=3)
    context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION,
                              stage_id='提交今日签到', target_id='河马剧场立即签到')
    session.clock.sleep(61)
    clicked = []
    original_tap = session.tap
    def tap(point, duration):
        clicked.append(point)
        return original_tap(point, duration)
    session.tap = tap

    outcome = HemaCheckInTask(spec, lambda _: True).run(context)

    assert outcome.status is (WorkflowStatus.SUCCESS if tap_delivers else WorkflowStatus.RETRYABLE_FAILURE)
    record = context.action_records.read('check_in')
    assert record['submission_attempts'] == 2
    assert record['correction_attempts'] == 1
    assert len([p for p in clicked if p.y > .6]) == 1


def test_hema_opens_panel_before_committing_signin():
    context, session, spec = setup(hema_signin_nodes, spec_factory=hema_theater_spec)
    outcome = CheckInTask(spec, lambda _: True).run(context)
    assert outcome.status is WorkflowStatus.SUCCESS
    assert session.taps == 2
    assert context.daily_action_status('check_in') is DailyActionStatus.CONFIRMED


def test_hema_preserves_pending_panel_and_submits_when_only_local_ocr_reads_button():
    context, session, spec = setup(lambda s: (
        (replace(label('done', '明日签到可领'), bounds=Rect(.15, .39, .36, .41)),)
        if s.taps else ()
    ), spec_factory=hema_theater_spec, check_in_state_timeout_seconds=0)
    spec = replace(spec, check_in=replace(spec.check_in, close_with_back=False))
    original = session.observe
    def observe(request):
        result = original(request)
        return replace(result, observation=replace(
            result.observation, screenshot=ImageFrame(1, 1, b'\0\0\0', 'BGR'),
        ))
    session.observe = observe
    def recognize(frame, region):
        if session.taps:
            return ()
        if region == Rect(.10, .35, .55, .46):
            return (OcrText('今日签到可领', Rect(.16, .39, .36, .41), 1, 'test'),)
        if region == Rect(.28, .66, .74, .69):
            return (OcrText('立即签到+3888金币', Rect(.32, .663, .68, .683), .5, 'test'),)
        return (OcrText('止线8888+ 唱至', Rect(.32, .664, .68, .682), .3, 'test'),)
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    with patch.object(HemaNavigationController, 'go_home', side_effect=AssertionError('不应退出待签到面板')):
        assert HemaNavigationController(spec).go_task_page(context)
    assert session.taps == session.backs == 0
    assert context.daily_action_status('check_in') is DailyActionStatus.NOT_STARTED
    result = CheckInTask(spec, lambda _: True).run(context)
    assert result.status is WorkflowStatus.SUCCESS
    assert session.taps == 1
    assert session.backs == 0
    assert context.action_records.read('check_in')['submission_attempts'] == 1
    CheckInTask(spec, lambda _: True).run(context)
    assert session.taps == 1


def test_hema_new_completion_panel_reconciles_pending_signin_without_another_tap():
    context, session, spec = setup(lambda _: (
        replace(label('tomorrow', '明日签到可领'), bounds=Rect(.15, .38, .38, .42)),
        label('calendar', '已连续签到1/7天'),
    ), spec_factory=hema_theater_spec)
    context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN,
                              stage_id='提交今日签到', target_id='河马剧场立即签到')
    assert CheckInTask(spec, lambda _: True).run(context).status is WorkflowStatus.SUCCESS
    assert session.taps == 0
    assert context.daily_action_status('check_in') is DailyActionStatus.CONFIRMED


@pytest.mark.parametrize('panel', ['completed', 'pending', 'none'])
def test_hema_closes_only_confirmed_result_panel_before_other_rewards(panel):
    nodes = {
        'completed': (replace(label('done', '明日签到可领'), bounds=Rect(.15, .38, .38, .42)),),
        'pending': (replace(label('claim', '立即签到 +988金币'), bounds=Rect(.2, .66, .8, .72)),),
        'none': (replace(label('done', '已签到'), bounds=Rect(.8, .36, .95, .45)),),
    }
    context, session, spec = setup(lambda _: nodes[panel], spec_factory=hema_theater_spec)
    context.mark_daily_action('check_in', DailyActionStatus.CONFIRMED)
    assert HemaCheckInTask(spec, lambda _: True).run(context).status is WorkflowStatus.ALREADY_DONE
    assert session.taps == int(panel == 'completed')
    assert context.daily_action_status('check_in') is DailyActionStatus.CONFIRMED


def test_pending_hema_can_reopen_result_panel_without_resubmitting():
    def nodes(session):
        if session.phase == 0:
            return (replace(label('entry', '去签到'), bounds=Rect(.8, .36, .95, .45)),)
        return (replace(label('done', '明日签到可领'), bounds=Rect(.15, .38, .38, .42)),)
    context, session, spec = setup(nodes, spec_factory=hema_theater_spec)
    context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN,
                              stage_id='提交今日签到', target_id='河马剧场立即签到')
    assert CheckInTask(spec, lambda _: True).run(context).status is WorkflowStatus.SUCCESS
    assert session.taps == 1


def test_pending_signin_does_not_repeat_other_noncommit_actions():
    context, session, spec = setup(hema_signin_nodes, spec_factory=hema_theater_spec,
                                    check_in_state_timeout_seconds=0)
    stages = tuple(replace(s, reopen_for_confirmation=False) for s in spec.check_in.stages)
    spec = replace(spec, check_in=replace(spec.check_in, stages=stages))
    context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN,
                              stage_id='提交今日签到', target_id='河马剧场立即签到')
    assert CheckInTask(spec, lambda _: True).run(context).status is WorkflowStatus.RETRYABLE_FAILURE
    assert session.taps == 0


def test_old_panel_open_checkpoint_can_continue_but_actual_submission_is_not_replayed():
    for stage, target_id, should_submit in (
        ('领取新人签到', '河马剧场签到领取按钮', True),
        ('提交今日签到', '河马剧场立即签到', False),
    ):
        context, session, spec = setup(hema_signin_nodes, spec_factory=hema_theater_spec)
        session.phase = 1
        context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN,
                                  stage_id=stage, target_id=target_id)
        outcome = CheckInTask(spec, lambda _: True).run(context)
        assert session.taps == int(should_submit)
        assert (outcome.status is WorkflowStatus.SUCCESS) is should_submit


def test_douyin_shared_activity_and_viewpager_are_not_proof_of_video_feed():
    context, session, spec = setup(lambda _: (
        replace(label('pager', class_name='ViewPager'), resource_id='com.ss.android.ugc.aweme.lite:id/viewpager'),
    ), spec_factory=douyin_spec)
    session.activity = ActivityInfo(spec.identity.package_name, 'SplashActivity')
    current = context.actions.observe(include_ui_tree=True, include_screenshot=False)
    assert not context.actions.resolve_in(spec.video.feed_marker, current).found
    assert not context.actions.resolve_in(spec.navigation.home_marker, current).found


@pytest.mark.parametrize('left', [.22, .45, .68])
def test_douyin_requires_visible_bottom_reward_label_and_supports_moved_tab(left):
    node = replace(label('reward', '赚钱'), bounds=Rect(left, .953, left + .10, .975))
    context, session, spec = setup(lambda _: (node,), spec_factory=douyin_spec)
    assert context.actions.tap_target(spec.navigation.task_entry, timeout=0)
    observation = Observation(session.descriptor.device_id, session.activity, ui_nodes=(node,))
    result = context.actions.resolve_in(spec.navigation.task_entry, observation)
    assert result.target.strategy_id == '赚钱底栏文本'
    assert .95 < result.target.point.y < .98
    assert not context.actions.resolve_in(spec.navigation.task_entry, replace(observation, ui_nodes=())).found


@pytest.mark.parametrize('text,bounds,found', [
    ('赚钱', Rect(.68, .953, .78, .975), True),
    ('赚钱', Rect(.738, .063, .805, .081), True),
    ('赚钱', Rect(.45, .40, .55, .43), False),
    ('+', Rect(.45, .953, .55, .975), False),
])
def test_douyin_visual_task_entry_does_not_tap_camera_or_body_copy(text, bounds, found):
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec)
    observation = Observation(context.device_id, session.activity,
                              ocr_texts=(OcrText(text, bounds, 1, 'vision'),))
    result = context.actions.resolve_in(spec.navigation.task_entry, observation)
    assert result.found is found
    if found:
        assert result.target.strategy_id == ('顶部赚钱入口OCR' if bounds.bottom < .10 else '赚钱入口OCR')
        assert result.target.point.x > .65
    assert session.taps == session.backs == 0


def test_douyin_uses_top_reward_entry_when_bottom_center_is_camera():
    node = replace(label('reward', '赚钱'), bounds=Rect(.738, .063, .805, .081))
    context, session, spec = setup(lambda _: (
        node, replace(label('camera', '+'), bounds=Rect(.45, .953, .55, .975)),
    ), spec_factory=douyin_spec)

    with patch.object(session, 'tap', wraps=session.tap) as tap:
        assert context.actions.tap_target(spec.navigation.task_entry, timeout=0)

    assert session.taps == 1
    assert tap.call_args.args[0].y < .10
    assert tap.call_args.args[0].x > .65


def baidu_pool_nodes(session):
    if session.phase:
        return (label('receipt', '领取成功'),)
    return (
        replace(label('pool', '574金币已备好！'), bounds=Rect(.18, .225, .78, .26)),
        replace(label('free', '直接领取'), bounds=Rect(.38, .70, .62, .73)),
    )


def test_baidu_pool_claims_free_option_once_and_requires_a_receipt():
    context, session, spec = setup(baidu_pool_nodes, spec_factory=baidu_lite_spec)
    task = BaiduCoinPoolRewardTask(spec, Mock())
    assert task.run(context).status is WorkflowStatus.SUCCESS
    assert task.run(context).status is WorkflowStatus.ALREADY_DONE
    assert session.taps == 1 and session.backs == 0
    assert context.daily_action_status('coin_pool_reward') is DailyActionStatus.CONFIRMED
    assert context.action_records.read('coin_pool_reward')['submission_attempts'] == 1


@pytest.mark.parametrize('title_confidence,expected', [(.5, True), (.3, False)])
def test_baidu_pool_accepts_observed_complete_title_only_with_reliable_free_button(title_confidence, expected):
    context, session, spec = setup(lambda _: (), spec_factory=baidu_lite_spec)
    observation = Observation(context.device_id, session.activity, ocr_texts=(
        OcrText('574金币已备好！', Rect(.16, .222, .775, .265), title_confidence, 'macos_vision'),
        OcrText('直接领取', Rect(.378, .701, .632, .730), 1, 'macos_vision'),
    ))
    assert BaiduCoinPoolRewardTask(spec, Mock())._visible(context, observation) is expected
    assert session.taps == session.backs == 0


@pytest.mark.parametrize('variant', ['no_title', 'no_free', 'foreign'])
def test_baidu_pool_requires_its_own_title_free_button_and_app(variant):
    def nodes(session):
        all_nodes = baidu_pool_nodes(session)
        return all_nodes[1:] if variant == 'no_title' else all_nodes[:1] if variant == 'no_free' else all_nodes
    context, session, spec = setup(nodes, spec_factory=baidu_lite_spec)
    if variant == 'foreign':
        session.activity = ActivityInfo('another.app', 'MainActivity')
    assert BaiduCoinPoolRewardTask(spec, Mock()).run(context).status is WorkflowStatus.SKIPPED
    assert session.taps == session.backs == 0


@pytest.mark.parametrize('false_receipt', [False, True])
def test_baidu_pool_unchanged_panel_is_not_success_and_is_not_submitted_again(false_receipt):
    def nodes(session):
        panel = baidu_pool_nodes(SimpleNamespace(phase=0))
        return (*panel, label('other-receipt', '领取成功')) if false_receipt else panel
    context, session, spec = setup(nodes, spec_factory=baidu_lite_spec)
    task = BaiduCoinPoolRewardTask(spec, Mock())
    assert task.run(context).status is WorkflowStatus.NO_PROGRESS
    observations = session.observations
    assert task.run(context).status is WorkflowStatus.NO_PROGRESS
    assert session.observations == observations
    assert session.taps == 1
    assert context.daily_action_status('coin_pool_reward') is DailyActionStatus.UNCERTAIN


def test_baidu_ad_recovery_preserves_only_the_identified_free_pool_panel():
    context, session, spec = setup(baidu_pool_nodes, spec_factory=baidu_lite_spec)
    navigation = Mock()
    task = BaiduCoinPoolRewardTask(spec, navigation)
    task.recover_after_ad(context)
    navigation.recover_home.assert_not_called()
    assert session.taps == session.backs == 0
    session.phase = 1
    task.recover_after_ad(context)
    navigation.recover_home.assert_called_once_with(context)


@pytest.mark.parametrize('title,expected', [('送你一个翻倍特权', True), ('阅读奖励已到账', False)])
def test_baidu_closes_reading_boost_promotion_without_starting_the_ad(title, expected):
    context, session, spec = setup(lambda _: (
        replace(label('boost', title), bounds=Rect(.30, .28, .70, .30)),
        replace(label('ad', '看广告立即领特权'), bounds=Rect(.25, .61, .75, .67)),
    ), spec_factory=baidu_lite_spec)
    popup = next(p for p in spec.navigation.task_intercepts if p.marker.target_id == '百度极速版阅读翻倍推广面板')
    observation = context.actions.observe_for((popup.marker, popup.close_target), include_screenshot=True)
    with patch.object(session, 'tap', wraps=session.tap) as tap:
        closed = NavigationController.dismiss_popup_in(context, (popup,), observation)
    assert bool(closed) is expected
    assert session.taps == int(expected)
    if expected:
        assert .79 < tap.call_args.args[0].x < .86
        assert .25 < tap.call_args.args[0].y < .29


def test_baidu_free_pool_step_is_after_ads_before_balance_and_can_be_selected_by_user():
    from hym.core.config import FlowStepSettings
    from hym.core.control import TaskScope
    context, _, _ = setup(baidu_pool_nodes, spec_factory=baidu_lite_spec)
    plugin = create_baidu_lite_plugin()
    ids = [step.step_id for step in plugin.build_workflow(context).steps]
    assert ids.index('广告奖励') < ids.index('领取聚财基础金币') < ids.index('记录余额')
    context.settings = replace(context.settings, flow_steps=(FlowStepSettings('领取聚财基础金币'),))
    steps = plugin.build_workflow(context).steps
    assert [step.step_id for step in steps if step.task_scope is not TaskScope.SETUP] == ['领取聚财基础金币']


def test_douyin_centered_task_title_is_not_cut_off_or_confused_with_feed():
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec)
    title = OcrText('赚钱任务', Rect(.411, .077, .589, .098), 1, 'vision')
    clipped = replace(title, text='赚')
    def recognize(frame, region):
        return (title,) if region == Rect(.25, .03, .80, .14) else (clipped,)
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    observation = Observation(context.device_id, session.activity, screenshot=ImageFrame(1, 1, b'\0\0\0'))
    result = context.actions.resolve_in(spec.navigation.task_marker, observation)
    assert result.found and result.target.strategy_id == '赚钱任务标题OCR'
    assert session.observations == 0
    assert not context.actions.resolve_in(
        spec.navigation.task_marker, replace(observation, screenshot=None, ocr_texts=(clipped,)),
    ).found


def test_douyin_dimmed_feed_label_is_recognized_only_in_header():
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec)
    current = context.actions.observe(include_ui_tree=True, include_screenshot=False)
    header = OcrText('推荐', Rect(.566, .057, .683, .084), .3, 'macos_vision')
    assert context.actions.resolve_in(spec.video.feed_marker, replace(current, ocr_texts=(header,))).found
    body = replace(header, bounds=Rect(.566, .55, .683, .58))
    assert not context.actions.resolve_in(spec.video.feed_marker, replace(current, ocr_texts=(body,))).found


@pytest.mark.parametrize('button_text,submitted', [('立即签到', True), ('签到', False)])
def test_kuaishou_centered_signin_button_requires_complete_ocr_before_submission(button_text, submitted):
    context, session, spec = setup(
        lambda s: (label('done', '今日已签到'),) if s.taps else (),
        check_in_state_timeout_seconds=0,
    )
    frame = ImageFrame(1, 1, b'\0\0\0', 'BGR')
    complete = OcrText(button_text, Rect(.419, .711, .581, .734), 1, 'test')
    clipped = OcrText('签到', Rect(.5, .711, .581, .734), 1, 'test')
    def recognize(image, region):
        return (complete,) if region == Rect(.20, .55, .80, .85) else (clipped,)
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    with patch.object(context.actions, 'with_screenshot', side_effect=lambda observation: replace(observation, screenshot=frame)):
        outcome = CheckInTask(spec, lambda _: True).run(context)
    assert session.taps == int(submitted)
    assert (outcome.status is WorkflowStatus.SUCCESS) is submitted
    record = context.action_records.read('check_in')
    assert (record['submission_attempts'] if record else 0) == int(submitted)


@pytest.mark.parametrize('receipt', [True, False])
def test_kuaishou_calendar_entry_reopens_confirmation_without_replaying_submission(receipt):
    context, session, spec = setup(lambda s: (
        (label('done', '明日签到可领'),) if receipt and s.taps else (
            label('title', '连续签到14天得11.4元'),
            label('streak', '已签到3/14天'),
            replace(label('calendar', '查看日历'), bounds=Rect(.81, .56, .94, .59)),
        )
    ), check_in_state_timeout_seconds=0)
    spec = replace(spec, check_in=replace(spec.check_in, close_target=None, post_ad_target=None))
    context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION,
                              stage_id='领取签到奖励', target_id='快手立即签到')

    result = CheckInTask(spec, lambda _: True).run(context)

    assert session.taps == 1
    assert (result.status is WorkflowStatus.SUCCESS) is receipt
    assert context.action_records.read('check_in')['submission_attempts'] == 1
    assert context.action_records.read('check_in')['correction_attempts'] == 0
    assert (context.daily_action_status('check_in') is DailyActionStatus.CONFIRMED) is receipt


@pytest.mark.parametrize('title', ['瓜分百亿金币', '翻倍任务开启'])
def test_kuaishou_signin_closes_promotion_arriving_after_navigation(title):
    def nodes(s):
        if s.taps >= 2:
            return (label('done', '今日已签到'),)
        if s.taps:
            return (label('signin', '立即签到'),)
        return (label('task', '任务中心'),
                replace(label('promotion', title), bounds=Rect(.3, .37, .7, .40)),
                label('behind', '立即签到'))
    context, session, spec = setup(nodes, check_in_state_timeout_seconds=0)
    spec = replace(spec, check_in=replace(spec.check_in, close_target=None, post_ad_target=None))
    result = KuaishouCheckInTask(spec, lambda _: True).run(context)
    assert result.status is WorkflowStatus.SUCCESS
    assert session.taps == 2
    assert session.swipe_gestures == []
    assert context.action_records.read('check_in')['submission_attempts'] == 1


@pytest.mark.parametrize('reveal_after', [0, 1, 2])
@pytest.mark.parametrize('receipt', [True, False])
def test_kuaishou_finds_offscreen_calendar_without_replaying_submission(reveal_after, receipt):
    def nodes(current):
        if current.phase < reveal_after:
            return (label('task', '任务中心'), label('other', '连续看视频7天13.01元必到账'))
        if current.taps:
            return (label('done', '明日签到可领'),) if receipt else (label('calendar', '签到日历'),)
        return (
            label('title', '连续签到14天得11.4元'), label('streak', '已签到3/14天'),
            replace(label('entry', '查看日历'), bounds=Rect(.81, .79, .94, .82)),
        )
    context, session, spec = setup(nodes, check_in_state_timeout_seconds=0)
    spec = replace(spec, navigation=replace(spec.navigation, task_intercepts=()),
                   check_in=replace(spec.check_in, close_target=None, post_ad_target=None))
    context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION,
                              stage_id='领取签到奖励', target_id='快手立即签到')
    with patch.object(session, 'swipe', wraps=session.swipe) as swipe:
        result = KuaishouCheckInTask(spec, lambda _: True).run(context)

    assert swipe.call_count == reveal_after
    assert session.taps == 1
    assert (result.status is WorkflowStatus.SUCCESS) is receipt
    assert context.action_records.read('check_in')['submission_attempts'] == 1
    assert context.action_records.read('check_in')['correction_attempts'] == 0


@pytest.mark.parametrize('page', ['task', 'unknown', 'foreign'])
def test_kuaishou_signin_search_stops_at_bound_and_requires_task_page(page):
    context, session, spec = setup(lambda _: (label('task', '任务中心' if page != 'unknown' else '其他页面'),))
    if page == 'foreign':
        session.activity = ActivityInfo('other.app', 'MainActivity')
    with patch.object(session, 'swipe', wraps=session.swipe) as swipe:
        assert not KuaishouCheckInTask(spec, lambda _: True)._find_check_in_row(context, spec.check_in)
    assert swipe.call_count == (2 if page == 'task' else 0)
    assert session.taps == 0
    assert context.action_records.read('check_in')['submission_attempts'] == 0


def test_douyin_merged_header_ocr_uses_a_precise_crop_without_another_device_read():
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec)
    frame = ImageFrame(1, 1, b'\0\0\0', 'BGR')
    broad = OcrText('城 推荐', Rect(.55, .077, .72, .101), .3, 'macos_vision')
    selected = OcrText('推荐', Rect(.618, .078, .719, .101), 1.0, 'macos_vision')
    def recognize(image, region):
        return (selected,) if region is not None and region.right - region.left < .2 else (broad,)
    locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    observation = Observation(session.descriptor.device_id, session.activity, screenshot=frame)
    result = locator.resolve(spec.video.feed_marker, observation)
    assert result.found
    assert result.target.evidence == '推荐'
    assert session.observations == 0


@pytest.mark.parametrize('panel_present', [True, False])
@pytest.mark.parametrize('button', ['签到领', '签到领 40'])
def test_douyin_regular_signin_claim_requires_its_panel_title(panel_present, button):
    def nodes(s):
        if s.taps:
            return (label('done', '签到成功'),)
        return (
            label('title', '连续签到赚大钱' if panel_present else '商品优惠'),
            replace(label('claim', button), bounds=Rect(.35, .60, .55, .62)),
        )

    context, session, spec = setup(nodes, spec_factory=douyin_spec,
                                    check_in_state_timeout_seconds=0)
    spec = replace(spec, navigation=replace(spec.navigation, task_intercepts=()),
                   check_in=replace(spec.check_in, close_with_back=False))

    outcome = DouyinRegularCheckInTask(spec, lambda _: True).run(context)

    assert session.taps == int(panel_present)
    assert (outcome.status is WorkflowStatus.SUCCESS) is panel_present
    assert context.action_records.read('regular_check_in')['submission_attempts'] == int(panel_present)
    assert context.action_records.read('check_in')['submission_attempts'] == 0


@pytest.mark.parametrize('hidden_swipes', [0, 2])
def test_douyin_regular_signin_row_opens_its_panel_before_wallet_reward_row(hidden_swipes):
    def nodes(s):
        if s.taps >= 2:
            return (label('done', '签到成功'),)
        if s.taps:
            return (label('panel', '连续签到赚大钱'),
                    replace(label('claim', '签到领40'), bounds=Rect(.35, .60, .55, .62)))
        if len(s.swipe_gestures) < hidden_swipes:
            return (label('wallet', '天天领金币'),)
        return (
            replace(label('regular', '签到'), bounds=Rect(.16, .535, .24, .555)),
            replace(label('entry', '去签到'), bounds=Rect(.80, .549, .92, .567)),
            replace(label('wallet', '天天领金币'), bounds=Rect(.16, .74, .37, .76)),
            label('wallet-description', '明日签到立即领36金币'),
        )
    context, session, spec = setup(nodes, spec_factory=douyin_spec,
                                    check_in_state_timeout_seconds=0)
    spec = replace(spec, check_in=replace(spec.check_in, close_with_back=False))
    context.mark_daily_action('check_in', DailyActionStatus.CONFIRMED, evidence='今日已领')
    wallet = context.action_records.read('check_in')
    with patch.object(session, 'tap', wraps=session.tap) as tap:
        task = DouyinRegularCheckInTask(spec, lambda _: True)
        result = task.run(context)
        task.run(context)
    assert result.status is WorkflowStatus.SUCCESS
    assert session.taps == 2
    assert len(session.swipe_gestures) == hidden_swipes
    assert tap.call_args_list[0].args[0].y < .60
    assert context.action_records.read('regular_check_in')['submission_attempts'] == 1
    assert context.action_records.read('check_in') == wallet


def test_douyin_unconfirmed_regular_signin_does_not_replay_or_change_wallet_record():
    context, session, spec = setup(lambda s: (
        label('panel', '连续签到赚大钱'),
        replace(label('claim', '签到领40'), bounds=Rect(.35, .60, .55, .62)),
    ) if not s.taps else (label('unknown', '处理中'),), spec_factory=douyin_spec)
    task = DouyinRegularCheckInTask(spec, lambda _: True)
    assert task.run(context).status is WorkflowStatus.NO_PROGRESS
    task.run(context)
    assert session.taps == 1
    assert context.daily_action_status('regular_check_in') is DailyActionStatus.UNCERTAIN
    assert context.action_records.read('check_in')['submission_attempts'] == 0


@pytest.mark.parametrize('row_present', [False, True])
def test_douyin_regular_signin_search_is_bounded_and_rejects_other_rows_button(row_present):
    context, session, spec = setup(lambda _: (
        *((replace(label('regular', '签到'), bounds=Rect(.16, .52, .24, .54)),) if row_present else ()),
        replace(label('other-entry', '去签到'), bounds=Rect(.80, .70, .92, .72)),
    ), spec_factory=douyin_spec)

    result = DouyinRegularCheckInTask(spec, lambda _: True).run(context)

    assert result.status is WorkflowStatus.SKIPPED
    assert len(session.swipe_gestures) == (0 if row_present else 3)
    assert session.taps == 0
    assert context.action_records.read('regular_check_in')['submission_attempts'] == 0


@pytest.mark.parametrize('new_visible_entry', [False, True])
def test_douyin_absent_regular_signin_has_a_cross_run_search_cooldown(new_visible_entry):
    context, session, spec = setup(lambda _: (label('wallet', '天天领金币'),), spec_factory=douyin_spec)
    task = DouyinRegularCheckInTask(spec, lambda _: True)
    assert task.run(context).status is WorkflowStatus.SKIPPED
    assert len(session.swipe_gestures) == 3

    def nodes(current):
        if current.taps >= 2:
            return (label('receipt', '签到成功'),)
        if current.taps:
            return (label('panel', '连续签到赚大钱'),
                    replace(label('claim', '签到领40'), bounds=Rect(.35, .60, .55, .62)))
        if new_visible_entry:
            return (replace(label('row', '签到'), bounds=Rect(.16, .52, .24, .54)),
                    replace(label('entry', '去签到'), bounds=Rect(.80, .52, .92, .54)))
        return (label('wallet', '天天领金币'),)

    next_context, next_session, _ = setup(nodes, spec_factory=douyin_spec)
    next_context.state = context.state
    next_context.timing.clock.sleep(
        (context.timing.clock.now() - next_context.timing.clock.now()).total_seconds() + 1)
    result = task.run(next_context)
    assert result.status is (WorkflowStatus.SUCCESS if new_visible_entry else WorkflowStatus.SKIPPED)
    assert next_session.swipe_gestures == []
    assert next_session.taps == (2 if new_visible_entry else 0)
    if not new_visible_entry:
        assert next_context.daily_action_status('regular_check_in') is DailyActionStatus.NOT_STARTED
        next_context.timing.clock.sleep(3601)
        assert task.run(next_context).status is WorkflowStatus.SKIPPED
        assert len(next_session.swipe_gestures) == 3


def test_douyin_failed_search_swipe_does_not_start_the_search_cooldown():
    context, session, spec = setup(lambda _: (label('wallet', '天天领金币'),), spec_factory=douyin_spec)
    task = DouyinRegularCheckInTask(spec, lambda _: True)
    with patch.object(context.actions, 'swipe_up', return_value=False):
        assert task.run(context).status is WorkflowStatus.SKIPPED
    assert context.daily_value('regular_check_in_absent_search') is None
    assert task.run(context).status is WorkflowStatus.SKIPPED
    assert len(session.swipe_gestures) == 3


def test_douyin_regular_signin_restores_top_before_searching_a_remembered_list():
    def nodes(s):
        if not s.taps:
            return (replace(label('top', '返回顶部'), bounds=Rect(.8, .06, .95, .10)),)
        if s.taps == 1:
            return (replace(label('row', '签到'), bounds=Rect(.16, .52, .24, .54)),
                    replace(label('entry', '去签到'), bounds=Rect(.80, .52, .92, .54)))
        if s.taps == 2:
            return (label('panel', '连续签到赚大钱'),
                    replace(label('claim', '签到领40'), bounds=Rect(.35, .60, .55, .62)))
        return (label('receipt', '签到成功'),)
    context, session, spec = setup(nodes, spec_factory=douyin_spec)

    outcome = DouyinRegularCheckInTask(spec, lambda _: True).run(context)

    assert outcome.status is WorkflowStatus.SUCCESS
    assert session.swipe_gestures == []
    assert context.action_records.read('regular_check_in')['submission_attempts'] == 1
    assert context.action_records.read('check_in')['submission_attempts'] == 0


def test_douyin_regular_signin_waits_for_a_delayed_receipt_instead_of_stopping_on_false():
    def nodes(s):
        if not s.taps:
            return (label('panel', '连续签到赚大钱'),
                    replace(label('claim', '签到领40'), bounds=Rect(.35, .60, .55, .62)))
        if (s.clock.now() - s.action_at).total_seconds() < 3:
            return (label('loading', '处理中'),)
        return (label('done', '签到成功'),)
    context, session, spec = setup(nodes, spec_factory=douyin_spec)

    result = DouyinRegularCheckInTask(spec, lambda _: True).run(context)

    assert result.status is WorkflowStatus.SUCCESS
    assert session.taps == 1
    assert context.daily_action_status('regular_check_in') is DailyActionStatus.CONFIRMED


def test_douyin_pending_regular_signin_reconciles_an_existing_receipt_without_submitting():
    context, session, spec = setup(lambda _: (label('done', '签到成功'),), spec_factory=douyin_spec)
    context.mark_daily_action('regular_check_in', DailyActionStatus.PENDING_CONFIRMATION)
    attempts = context.action_records.read('regular_check_in')['submission_attempts']

    result = DouyinRegularCheckInTask(spec, lambda _: True).run(context)

    assert result.status is WorkflowStatus.SUCCESS
    assert session.taps == 0
    assert context.daily_action_status('regular_check_in') is DailyActionStatus.CONFIRMED
    assert context.action_records.read('regular_check_in')['submission_attempts'] == attempts


@pytest.mark.parametrize('crop,bounds', [
    (Rect(.50, .145, .635, .165), Rect(.50, .146, .63, .163)),
    (Rect(.49, .125, .65, .15), Rect(.49, .1255, .636, .147)),
])
def test_douyin_dimmed_account_header_uses_a_precise_crop_without_closing_signin(crop, bounds):
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec)
    frame = ImageFrame(1, 1, b'\0\0\0', 'BGR')

    def recognize(image, region):
        confidence = 1.0 if region == crop else .3
        return (OcrText('现金收益', bounds, confidence, 'macos_vision'),)

    locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    observation = Observation(session.descriptor.device_id, session.activity, screenshot=frame)

    assert locator.resolve(spec.balance.page_marker, observation).found
    assert session.observations == session.taps == session.backs == 0


@pytest.mark.parametrize('source', ['native', 'low_confidence_ocr'])
def test_fanqie_signin_prefers_the_free_left_choice_over_video_reward(source):
    def nodes(s):
        if s.taps:
            return (label('done', '今日已签到'),)
        return (
            label('title', '今日签到可领'),
            *((replace(label('free', '领 302 金币'), bounds=Rect(.16, .63, .37, .65)),)
              if source == 'native' else ()),
            replace(label('ad', '看视频领687金币'), bounds=Rect(.52, .62, .87, .66)),
        )

    context, session, spec = setup(nodes, spec_factory=fanqie_novel_spec,
                                    check_in_state_timeout_seconds=0)
    spec = replace(spec, navigation=replace(spec.navigation, task_intercepts=()),
                   check_in=replace(spec.check_in, close_target=None))
    original = session.observe
    def observe(request):
        result = original(request)
        if source == 'low_confidence_ocr' and not session.taps:
            return replace(result, observation=replace(result.observation, ocr_texts=(
                OcrText('领352 金币', Rect(.1597, .6284, .3746, .6494), .3, 'macos_vision'),
            )))
        return result
    session.observe = observe
    with patch.object(session, 'tap', wraps=session.tap) as tap:
        result = CheckInTask(spec, lambda _: True).run(context)

    assert result.status is WorkflowStatus.SUCCESS
    assert session.taps == 1
    assert tap.call_args.args[0].x < .45
    assert context.action_records.read('check_in')['submission_attempts'] == 1
    assert context.daily_value('optional_ad_effort_seconds') is None


@pytest.mark.parametrize('response', ['busy', 'immediate_success', 'delayed_success', 'foreign_busy', 'unrelated'])
def test_fanqie_observes_transient_submission_result_before_waiting(response):
    def nodes(s):
        elapsed = (s.clock.now() - s.action_at).total_seconds() if s.action_at else 0
        if s.taps and response in {'immediate_success', 'delayed_success'}:
            if response == 'immediate_success' or elapsed >= 2:
                return (label('done', '今日已签到'),)
            return ()
        return (label('panel', '今日签到可领'),
                replace(label('free', '领294金币'), bounds=Rect(.16, .63, .37, .65)))

    context, session, spec = setup(nodes, spec_factory=fanqie_novel_spec,
                                   check_in_state_timeout_seconds=0)
    spec = replace(spec, navigation=replace(spec.navigation, task_intercepts=()),
                   check_in=replace(spec.check_in, close_target=None))
    frames = []
    original = session.observe
    def observe(request):
        result = original(request)
        observation = replace(result.observation, screenshot=ImageFrame(1, 1, b'123'))
        if session.taps and response == 'foreign_busy':
            observation = replace(observation, activity=ActivityInfo('other.app', 'Main'))
        frames.append(observation)
        return replace(result, observation=observation)
    session.observe = observe

    def recognize(image, region):
        elapsed = (session.clock.now() - session.action_at).total_seconds() if session.action_at else 0
        if session.taps and elapsed < 1 and response in {'busy', 'foreign_busy', 'unrelated'}:
            return (OcrText('活动繁忙，请稍后再试' if response != 'unrelated' else '活动奖励已领取',
                            Rect(.25, .16, .74, .19), 1, 'test'),)
        return ()
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    capture = Mock(return_value=())
    context.diagnostics = SimpleNamespace(capture=capture)
    outcome = CheckInTask(spec, lambda _: True).run(context)
    rejected = [event for event in context.events.events if event.event_type == 'reward.check_in.rejected']
    if response == 'busy':
        assert outcome.outputs['reason_code'] == 'request_rejected'
        assert outcome.outputs['reward_state'] == 'unconfirmed'
        assert len(rejected) == 1
        assert capture.call_args.kwargs['observation'] is frames[-1]
        assert context.action_records.read('check_in')['correction_attempts'] == 0
        observations = session.observations
        assert CheckInTask(spec, lambda _: True).run(context).status is WorkflowStatus.RETRYABLE_FAILURE
        assert session.observations == observations
    elif response in {'immediate_success', 'delayed_success'}:
        assert outcome.status is WorkflowStatus.SUCCESS
        assert context.daily_action_status('check_in') is DailyActionStatus.CONFIRMED
        capture.assert_not_called()
    else:
        assert rejected == []
        assert context.daily_value('check_in') is None
        post_submission = [call.kwargs['observation'] for call in capture.call_args_list
                           if call.kwargs.get('metadata', {}).get('phase') == 'post_submission']
        assert len(post_submission) == session.taps
        assert all(any(observation is frame for frame in frames) for observation in post_submission)
        assert len({observation.observation_id for observation in post_submission}) == session.taps
    assert session.taps <= 2
    if response != 'unrelated':
        assert session.taps == 1


@pytest.mark.parametrize('page', ['scrolled', 'preserved', 'foreign', 'unknown'])
def test_fanqie_balance_only_scrolls_known_task_content_and_preserves_reward_panels(page):
    def nodes(s):
        if page == 'unknown':
            return ()
        if page == 'preserved':
            return (label('task', '福利中心'), label('panel', '今日签到可领'))
        return (label('task', '福利中心'),) + ((label('account', '现金收益'),) if s.phase >= 2 else ())

    context, session, spec = setup(nodes, spec_factory=fanqie_novel_spec)
    if page == 'foreign':
        session.activity = ActivityInfo('other.app', 'MainActivity')
    result = FanqieNovelBalancePageNavigator(spec, lambda _: True)(context)

    assert result is (page in {'scrolled', 'preserved'})
    assert len(session.swipe_gestures) == (2 if page == 'scrolled' else 0)
    assert session.taps == session.backs == 0
    assert all(g.end.y > g.start.y for g in session.swipe_gestures)


def test_fanqie_account_title_excludes_the_arrow_without_lowering_the_header_threshold():
    context, session, spec = setup(lambda _: (), spec_factory=fanqie_novel_spec)
    def recognize(image, region):
        confidence = .5 if region == Rect(.38, .13, .56, .15) else .3
        return (OcrText('现金收益（元）', Rect(.382, .133, .558, .148), confidence, 'macos_vision'),)
    locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    observation = Observation(session.descriptor.device_id, session.activity,
                              screenshot=ImageFrame(1, 1, b'\0\0\0', 'BGR'))

    result = locator.resolve(spec.balance.page_marker, observation)

    assert result.found
    assert result.target.strategy_id == '现金收益标题排除箭头OCR'
    assert session.taps == session.backs == 0


def test_baidu_lite_task_tab_requires_visible_label_and_rejects_body_text():
    context, session, spec = setup(lambda _: (), spec_factory=baidu_lite_spec)
    observation = Observation(session.descriptor.device_id, session.activity,
                              ocr_texts=(OcrText('任务', Rect(.47, .98, .53, .995), 1, 'test'),))
    result = context.actions.resolve_in(spec.navigation.task_entry, observation)
    assert result.found
    assert result.target.strategy_id == '任务底栏OCR'
    assert result.target.point.y > .98
    floating_coin = replace(label('floating', description='金币'), bounds=Rect(.85, .14, .98, .22))
    result = context.actions.resolve_in(spec.navigation.task_entry, replace(observation, ui_nodes=(floating_coin,)))
    assert result.target.strategy_id == '任务底栏OCR'
    body = replace(observation, ocr_texts=(OcrText('任务', Rect(.47, .5, .53, .52), 1, 'test'),))
    result = context.actions.resolve_in(spec.navigation.task_entry, body)
    assert not result.found


def test_lite_returns_from_fullscreen_collection_before_waiting_for_main_page():
    context, session, spec = setup(lambda s: (
        (replace(label('main', '百度'), bounds=Rect(.02, .94, .18, .98)),) if s.backs else
        (label('player', '全屏观看'), label('selector', '选集·更新至29集'))
    ), spec_factory=baidu_lite_spec)
    session.activity = ActivityInfo(spec.identity.package_name, 'CollectionFlowActivity')
    show_native_labels_on_screen(context, session)
    original = session.press
    def press(key):
        result = original(key)
        session.activity = ActivityInfo(spec.identity.package_name, 'MainActivity')
        return result
    with patch.object(session, 'press', side_effect=press):
        assert BaiduLiteNavigationController(spec).go_home(context)
    assert session.taps == 0
    assert session.backs == 1
    assert context.timing.clock.now().timestamp() - FakeClock().now().timestamp() < 10


def test_lite_task_navigation_preserves_signin_panel_over_collection_player():
    context, session, spec = setup(lambda _: (label('signin', '领取今日奖励'),), spec_factory=baidu_lite_spec)
    session.activity = ActivityInfo(spec.identity.package_name, 'CollectionFlowActivity')
    assert BaiduLiteNavigationController(spec).go_task_page(context)
    assert session.taps == session.backs == 0


def test_lite_late_reward_popup_resumes_signin_with_plugin_intercepts():
    from hym.apps.app_specs.baidu_lite import create_plugin
    context, session, spec = setup(lambda s: (
        (label('entry', '去签到'),) if s.phase in (0, 2) else
        (label('reward', '恭喜获得'), label('amount', '+151金币'), label('entry', '去签到')) if s.phase == 1 else
        (label('submit', '领取今日奖励'),) if s.phase == 3 else
        (label('done', '今日已签到'),)
    ), spec_factory=baidu_lite_spec, check_in_state_timeout_seconds=0)
    task = replace(create_plugin().workflow.tasks.check_in.__self__, go_task_page=lambda _: True)
    result = task.run(context)
    assert result.status is WorkflowStatus.SUCCESS
    assert session.taps == 4
    assert context.action_records.read('check_in')['submission_attempts'] == 1
    assert context.action_records.read('check_in')['correction_attempts'] == 0


@pytest.mark.parametrize('diagnostic_failure', [False, True])
def test_video_keeps_one_pre_recovery_frame_without_extra_reads(diagnostic_failure):
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec,
                                   content_count_min=4, content_count_max=4,
                                   video_content_ready_timeout_seconds=0)
    video = replace(spec.video, feed_marker=text_target('播放控件', '播放中'),
                    item_identity_targets=(), ad_markers=(), long_markers=(), normal_markers=(), interaction=InteractionSpec())
    spec = replace(spec, content=video, navigation=replace(spec.navigation, home_intercepts=()))
    sequence = []
    def capture(*args, **kwargs):
        sequence.append(('capture', session.phase))
        if diagnostic_failure:
            raise OSError('写图失败')
        return ()
    context.diagnostics.capture = Mock(side_effect=capture)
    with patch.object(NavigationController, 'go_home', return_value=True), patch.object(
        NavigationController, 'recover_home', side_effect=lambda _: sequence.append(('recover', session.phase)),
    ):
        result = VideoContentTask(spec.identity, video, NavigationController(spec)).run(context)
    assert result.status is WorkflowStatus.NO_PROGRESS
    assert session.observations == 8
    assert context.diagnostics.capture.call_count == 1
    assert sequence == [('capture', 2), ('recover', 2)]
    assert sum(e.event_type == 'content.recovery.no_progress' for e in context.events.events) == 1
    assert sum(e.event_type == 'content.diagnostic.failed' for e in context.events.events) == int(diagnostic_failure)


@pytest.mark.parametrize('ready', [False, True])
def test_budget_before_first_ready_video_is_skipped_but_unknown_content_is_not(ready):
    context, session, spec = setup(lambda _: (label('playing', '播放中'),) if ready else (),
                                   spec_factory=douyin_spec, content_count_min=2, content_count_max=2,
                                   content_time_budget_seconds=1, video_content_ready_timeout_seconds=0)
    marker = text_target('播放控件', '播放中')
    video = replace(spec.video, feed_marker=marker, item_identity_targets=(), ad_markers=(),
                    long_markers=(), normal_markers=(marker,), interaction=InteractionSpec())
    spec = replace(spec, content=video, navigation=replace(spec.navigation, home_intercepts=()))
    with patch.object(NavigationController, 'go_home', return_value=True):
        result = VideoContentTask(spec.identity, video, NavigationController(spec)).run(context)
    assert result.status is (WorkflowStatus.SKIPPED if ready else WorkflowStatus.NO_PROGRESS)
    assert not any(e.event_type == 'content.item.finished' for e in context.events.events)
    if ready:
        assert result.outputs['reason_code'] == 'time_budget'
        assert result.outputs['viewed'] == 0


@pytest.mark.parametrize('seconds,viewed', [(3, 1), (100, 3)])
def test_video_budget_stop_preserves_partial_progress_and_explains_why(seconds, viewed):
    context, session, spec = setup(lambda _: (label('playing', '播放中'),),
                                   spec_factory=douyin_spec, content_count_min=3, content_count_max=3,
                                   content_time_budget_seconds=seconds, normal_duration_min=2,
                                   normal_duration_max=2, normal_post_classification_min_seconds=0,
                                   uninterested_video_probability=0, full_watch_attempt_probability=0)
    marker = text_target('播放控件', '播放中')
    video = replace(spec.video, feed_marker=marker, item_identity_targets=(), ad_markers=(),
                    long_markers=(), normal_markers=(marker,), interaction=InteractionSpec())
    spec = replace(spec, content=video, navigation=replace(spec.navigation, home_intercepts=()))
    with patch.object(NavigationController, 'go_home', return_value=True):
        result = VideoContentTask(spec.identity, video, NavigationController(spec)).run(context)
    assert result.outputs['viewed'] == viewed
    assert sum(e.event_type == 'content.item.finished' for e in context.events.events) == viewed
    assert result.status is (WorkflowStatus.PARTIAL if viewed < 3 else WorkflowStatus.SUCCESS)
    if viewed < 3:
        assert result.outputs['reason_code'] == 'time_budget'
        assert '时间预算' in result.message
    else:
        assert 'reason_code' not in result.outputs


def test_successful_video_progress_allows_a_later_independent_recovery():
    context, session, spec = setup(lambda s: (label('playing', '播放中'),) if s.phase == 3 else (),
                                   spec_factory=douyin_spec, content_count_min=7, content_count_max=7,
                                   video_content_ready_timeout_seconds=0)
    marker = text_target('播放控件', '播放中')
    video = replace(spec.video, feed_marker=marker, item_identity_targets=(),
                    ad_markers=(), long_markers=(), normal_markers=(marker,), interaction=InteractionSpec())
    spec = replace(spec, content=video, navigation=replace(
        spec.navigation, home_intercepts=(), task_marker=None, task_entry=None,
    ))
    with patch.object(NavigationController, 'go_home', return_value=True), patch.object(
        NavigationController, 'recover_home', return_value=None,
    ) as recover:
        result = VideoContentTask(spec.identity, video, NavigationController(spec)).run(context)
    assert result.status is WorkflowStatus.PARTIAL
    assert result.outputs['viewed'] == 1
    assert recover.call_count == 2


@pytest.mark.parametrize('scene,expected_taps', [('player', 1), ('home', 0), ('overlay', 0), ('unknown', 0)])
def test_hema_screen_back_is_gated_by_fullscreen_episode_without_overlays(scene, expected_taps):
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    session.activity = ActivityInfo(spec.identity.package_name, 'NewPlayDetailActivity' if scene != 'home' else 'MainActivity')
    header = replace(label('episode', '第3集'), bounds=Rect(.10, .045, .21, .075))
    overlay_marker = text_target('待处理领奖弹层', '领取弹层')
    spec = replace(spec, navigation=replace(spec.navigation, task_preserve=(overlay_marker,)))
    session.nodes = lambda _: ((header,) if scene == 'player' else
                               (header, label('overlay', '领取弹层')) if scene == 'overlay' else ())
    with patch.object(NavigationController, 'go_home', return_value=True):
        assert HemaNavigationController(spec).go_home(context)
    assert session.taps == expected_taps
    if scene == 'overlay':
        assert session.clock.sleeps == []


@pytest.mark.parametrize('scene', ['home', 'task', 'unrelated'])
def test_hema_navigation_declines_only_the_known_ad_limited_offer(scene):
    def nodes(s):
        page = ((label('task', '福利中心'),) if scene == 'task' else (
            replace(label('recommend', '推荐'), bounds=Rect(.2, .05, .4, .10)),
            replace(label('home', '首页'), bounds=Rect(.02, .93, .15, .97)),
        ))
        if s.phase:
            return page
        return (*page, label('offer', '其他奖励' if scene == 'unrelated' else '恭喜获得限时福利'),
                label('decline', '放弃福利'))
    context, session, spec = setup(nodes, spec_factory=hema_theater_spec)
    navigation = HemaNavigationController(spec)

    assert (navigation.go_task_page(context) if scene == 'task' else navigation.go_home(context))

    assert session.taps == int(scene != 'unrelated')
    assert session.backs == 0
    assert context.daily_value('check_in') is None


@pytest.mark.parametrize('scene', ['home', 'task', 'unrelated'])
def test_hema_navigation_closes_faster_reward_ad_without_accepting_the_offer(scene):
    def nodes(s):
        page = ((label('task', '福利中心'),) if scene == 'task' else (
            replace(label('recommend', '推荐'), bounds=Rect(.2, .05, .4, .10)),
            replace(label('home', '首页'), bounds=Rect(.02, .93, .15, .97)),
        ))
        if s.phase:
            return page
        title = replace(label('offer', '其他奖励' if scene == 'unrelated' else '15秒更快拿奖'),
                        bounds=Rect(.2, .29, .8, .33))
        return (*page, title, label('accept', '我要更快拿奖'))
    context, session, spec = setup(nodes, spec_factory=hema_theater_spec)
    tapped = []
    original = session.tap
    def tap(point, duration):
        tapped.append(point)
        return original(point, duration)
    session.tap = tap
    navigation = HemaNavigationController(spec)

    assert (navigation.go_task_page(context) if scene == 'task' else navigation.go_home(context))

    assert tapped == ([] if scene == 'unrelated' else [Point(.91, .102)])
    assert session.backs == 0
    assert context.daily_value('check_in') is None


def test_hema_episode_ocr_excludes_back_arrow_before_using_player_return():
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    session.activity = ActivityInfo(spec.identity.package_name, 'NewPlayDetailActivity')
    frame = ImageFrame(1, 1, b'\0\0\0', 'BGR')
    episode = OcrText('第3集', Rect(.09, .047, .21, .071), 1, 'test')
    def recognize(image, region):
        return (episode,) if region == Rect(.08, .03, .38, .12) else ()
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    def visual_once(targets, predicate, **kwargs):
        observation = Observation(session.descriptor.device_id, session.activity, screenshot=frame)
        return predicate(observation)
    with patch.object(context.actions, 'wait_until', side_effect=visual_once), patch.object(
        NavigationController, 'go_home', return_value=True,
    ):
        assert HemaNavigationController(spec).go_home(context)
    assert session.taps == 1
    assert any(e.event_type == 'navigation.player.back' for e in context.events.events)


@pytest.mark.parametrize('header_bounds', [Rect(.1, .045, .21, .075), Rect(.1, .078, .21, .098)])
def test_hema_player_return_tracks_the_current_episode_header_height(header_bounds):
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    session.activity = ActivityInfo(spec.identity.package_name, 'NewPlayDetailActivity')
    session.nodes = lambda _: (replace(label('episode', '第4集'), bounds=header_bounds),)
    tapped = []
    original = session.tap
    def tap(point, duration):
        tapped.append(point)
        return original(point, duration)
    session.tap = tap
    with patch.object(NavigationController, 'go_home', return_value=True):
        assert HemaNavigationController(spec).go_home(context)
    assert tapped == [Point(.06, header_bounds.center.y)]


@pytest.mark.parametrize('scene', ['header', 'body', 'missing'])
def test_hema_completed_ad_close_requires_the_reward_header_in_the_top_toolbar(scene):
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    popup = next(p for p in spec.navigation.home_intercepts
                 if p.close_target.target_id == '河马关闭已发奖广告')
    texts = (OcrText('关闭', Rect(.85, .108, .93, .123), .99, 'test'),)
    if scene != 'missing':
        bounds = Rect(.59, .108, .81, .123) if scene == 'header' else Rect(.59, .51, .81, .53)
        texts += (OcrText('已经获得奖励', bounds, .99, 'test'),)
    observation = Observation(context.device_id, session.activity, ocr_texts=texts)
    result = NavigationController(spec).dismiss_popup_in(context, (popup,), observation)
    assert result == ('河马关闭已发奖广告' if scene == 'header' else None)
    assert session.taps == int(scene == 'header')
    assert popup in spec.navigation.task_intercepts
    assert popup.marker in spec.ad.completion_markers
    assert popup.close_target in spec.ad.close_targets


@pytest.mark.parametrize('scene', ['task', 'body', 'foreign'])
def test_hema_task_header_ocr_separates_adjacent_tabs_without_accepting_body_copy(scene):
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    if scene == 'foreign':
        session.activity = ActivityInfo('other.app', 'MainActivity')
    header = OcrText('福利中心', Rect(.04, .076, .256, .103), 1, 'test')
    joined = OcrText('福利中心 福利商城', Rect(.04, .076, .489, .103), .5, 'test')
    body = OcrText('福利中心', Rect(.04, .40, .256, .43), 1, 'test')
    def recognize(image, region):
        item = body if scene == 'body' else joined if region is None or region.right > .45 else header
        return (item,) if region is None or (
            region.left <= item.bounds.center.x <= region.right
            and region.top <= item.bounds.center.y <= region.bottom
        ) else ()
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    original = session.observe
    def observe(request):
        result = original(request)
        if request.include_screenshot:
            return replace(result, observation=replace(result.observation, screenshot=ImageFrame(1, 1, b'123')))
        return result
    session.observe = observe
    if scene == 'task':
        assert HemaNavigationController(spec).go_task_page(context)
        assert session.clock.sleeps == []
    else:
        assert not context.actions.match_page(spec.navigation.task_page).matched
    assert session.taps == session.backs == 0


def test_hema_fullscreen_return_waits_for_delayed_episode_controls():
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    session.activity = ActivityInfo(spec.identity.package_name, 'NewPlayDetailActivity')
    started = session.clock.now()
    header = replace(label('episode', '第1集'), bounds=Rect(.10, .045, .21, .075))
    session.nodes = lambda s: ((header,) if (s.clock.now() - started).total_seconds() >= 2 else ())
    with patch.object(NavigationController, 'go_home', return_value=True):
        assert HemaNavigationController(spec).go_home(context)
    assert session.taps == 1
    assert 2 <= (session.action_at - started).total_seconds() <= 5
    assert session.backs == 0


@pytest.mark.parametrize('overlay', [False, True])
def test_hema_rechecks_fullscreen_that_opens_during_home_recovery(overlay):
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    header = replace(label('episode', '第1集'), bounds=Rect(.10, .045, .21, .075))
    blocker = text_target('待领奖面板', '领取弹层')
    spec = replace(spec, navigation=replace(spec.navigation, task_preserve=(blocker,)))
    calls = []
    def recover(*args, **kwargs):
        calls.append(session.taps)
        session.activity = ActivityInfo(spec.identity.package_name, 'NewPlayDetailActivity')
        session.nodes = lambda _: (header, label('overlay', '领取弹层')) if overlay else (header,)
        return len(calls) == 2
    with patch.object(NavigationController, 'go_home', side_effect=recover):
        assert HemaNavigationController(spec).go_home(context) is (not overlay)
    assert session.taps == int(not overlay)
    assert len(calls) == (1 if overlay else 2)


def test_hema_handles_late_player_inside_home_recovery_before_budget_expires():
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec,
                                   navigation_timeout_seconds=20)
    header = replace(label('episode', '第1集'), bounds=Rect(.10, .045, .21, .075))
    home = (replace(label('recommend', '推荐'), bounds=Rect(.2, .05, .4, .10)),
            replace(label('home', '首页'), bounds=Rect(.02, .93, .15, .97)))
    original_observe = session.observe
    def observe(request):
        # The first activity-only read still reports MainActivity. Each subsequent
        # observation costs five seconds; a second check after the base loop is too late.
        if session.observations:
            session.clock.sleep(5)
            session.activity = ActivityInfo(spec.identity.package_name,
                'MainActivity' if session.taps else 'NewPlayDetailActivity')
        session.nodes = lambda _: home if session.taps else (header,)
        return original_observe(request)
    session.observe = observe
    assert HemaNavigationController(spec).go_home(context)
    assert session.taps == 1
    assert session.backs == 0
    assert any(e.event_type == 'navigation.player.back' for e in context.events.events)


@pytest.mark.parametrize('scene', ['player', 'overlay', 'ad', 'home', 'foreign', 'missing_header'])
def test_hema_current_frame_source_recovery_preserves_business_and_ad_layers(scene):
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    blocker = text_target('待领奖面板', '领取弹层')
    ad = text_target('播放中广告', '奖励倒计时')
    spec = replace(spec, navigation=replace(spec.navigation, task_preserve=(blocker,)),
                   ad=replace(spec.ad, start_markers=(ad,)))
    header = replace(label('episode', '第1集'), bounds=Rect(.10, .045, .21, .075))
    nodes = (() if scene == 'missing_header' else (header,))
    if scene == 'overlay':
        nodes += (label('overlay', '领取弹层'),)
    if scene == 'ad':
        nodes += (label('ad', '奖励倒计时'),)
    observation = Observation(session.descriptor.device_id,
        ActivityInfo('foreign.app' if scene == 'foreign' else spec.identity.package_name,
                     'MainActivity' if scene == 'home' else 'NewPlayDetailActivity'),
        ui_nodes=nodes)
    assert HemaNavigationController(spec).recover_home_in(context, observation) is (scene == 'player')
    assert session.taps == int(scene == 'player')
    assert session.backs == session.observations == 0


def test_novel_chest_title_crop_excludes_dimmed_background_text():
    context, session, _ = setup(lambda _: (), spec_factory=fanqie_novel_spec)
    correct = OcrText('请选择宝箱奖励', Rect(.21, .29, .79, .32), 1, 'vision')
    garbled = replace(correct, text='谏清选择宝箱奖励', confidence=.3)
    def recognize(frame, region):
        return (correct,) if region == Rect(.20, .28, .80, .33) else (garbled,)
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    observation = Observation(context.device_id, session.activity, screenshot=ImageFrame(1, 1, b'\0\0\0'))
    assert context.actions.resolve_in(_chest_choice_panel(), observation).found
    assert session.observations == session.taps == 0


@pytest.mark.parametrize('scene', ['ready', 'late_coupon', 'persistent_coupon', 'unknown', 'foreign'])
def test_novel_retries_reading_entry_only_after_closing_a_known_late_popup(scene):
    coupon = replace(label('coupon', '番茄送你惊喜电商券'), bounds=Rect(.25, .33, .75, .36))
    reader = label('reader', '章节正文')
    def nodes(s):
        if scene == 'ready' or scene == 'late_coupon' and s.phase >= 3:
            return (reader,)
        return () if scene == 'unknown' else (coupon,)
    context, session, spec = setup(nodes, spec_factory=fanqie_novel_spec)
    spec = replace(spec, content=replace(spec.news, detail_marker=text_target('reader', '章节正文')))
    if scene == 'foreign':
        session.activity = ActivityInfo('other.app', 'MainActivity')
    tapped = []
    original = session.tap
    def tap(point, duration):
        tapped.append(point)
        return original(point, duration)
    session.tap = tap
    with patch.object(NavigationController, 'go_home', return_value=True) as home:
        result = FanqieNovelContentTask(spec, NavigationController(spec)).run(context)

    assert (result.status is WorkflowStatus.SUCCESS) == (scene in {'ready', 'late_coupon'})
    expected_taps = 3 if scene in {'late_coupon', 'persistent_coupon'} else 1
    assert session.taps == expected_taps
    assert home.call_count == (2 if expected_taps == 3 else 1)
    if expected_taps == 3:
        assert tapped[1] == Point(.50, .75)
    assert session.backs == int(scene in {'ready', 'late_coupon'})
    assert context.daily_value('check_in') is None


@pytest.mark.parametrize('promotion_text', ['恭喜获得预约礼包', '送你10个红包'])
def test_novel_signin_handles_canvas_reservation_arriving_after_navigation(promotion_text):
    context, session, spec = setup(lambda s: (
        (label('done', '今日已签到'),) if s.taps >= 2 else (label('signin', '签到领金币'),)
    ), spec_factory=fanqie_novel_spec, check_in_state_timeout_seconds=0)
    original = session.observe
    def observe(request):
        result = original(request)
        texts = (OcrText(promotion_text, Rect(.34, .24, .66, .25), 1, 'vision'),) if not session.taps else ()
        return replace(result, observation=replace(result.observation, ocr_texts=texts))
    spec = replace(spec, check_in=replace(spec.check_in, close_target=None))
    with patch.object(session, 'observe', side_effect=observe):
        result = FanqieNovelCheckInTask(spec, lambda _: True).run(context)
    assert result.status is WorkflowStatus.ALREADY_DONE
    assert session.taps == 2
    assert session.backs == 0


def test_audio_inserted_feed_ad_remains_a_recognizable_feed_without_episode_text():
    context, session, spec = setup(lambda _: (), spec_factory=baidu_audio_spec)
    header = OcrText('找剧', Rect(.16, .077, .26, .10), 1, 'vision')
    ad_label = OcrText('广告', Rect(.645, .819, .72, .843), 1, 'vision')
    observation = Observation(context.device_id, session.activity, ocr_texts=(header, ad_label))
    assert context.actions.resolve_in(spec.video.feed_marker, observation).found
    classification = VideoContentClassifier().classify(context, spec.video, observation)
    assert classification.kind is VideoContentKind.AD
    assert not classification.allow_interactions
    assert session.observations == session.taps == 0


def test_video_waits_for_delayed_feed_controls_after_swipe():
    from hym.apps.app_specs.common import text_target
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec,
                                   content_count_min=1, content_count_max=1,
                                   video_content_ready_timeout_seconds=3)
    session.activity = ActivityInfo(spec.identity.package_name, 'SplashActivity')
    started = session.clock.now()
    session.nodes = lambda s: ((label('feed', '播放中'),)
                               if (s.clock.now() - started).total_seconds() >= 2 else ())
    video = replace(spec.video, feed_marker=text_target('播放控件', '播放中'),
                    ad_markers=(), long_markers=(), normal_markers=(), interaction=None)
    spec = replace(spec, content=video, navigation=replace(spec.navigation, task_marker=None, task_entry=None))
    navigation = NavigationController(spec)
    with patch.object(NavigationController, 'go_home', return_value=True):
        outcome = VideoContentTask(spec.identity, video, navigation).run(context)
    assert outcome.status is WorkflowStatus.SUCCESS
    assert outcome.outputs['viewed'] == 1
    assert not any(e.event_type == 'content.item.skipped' for e in context.events.events)


@pytest.mark.parametrize('text,bounds,matched', [
    ('现金：29.78', Rect(.331, .062, .532, .081), True),
    ('金币：2124', Rect(.076, .062, .267, .081), False),
    ('提醒签到', Rect(.331, .062, .532, .081), False),
    ('现金：29.78', Rect(.331, .30, .532, .32), False),
])
@pytest.mark.parametrize('spec_factory', [baidu_audio_spec, baidu_lite_spec])
def test_baidu_scrolled_task_page_uses_its_sticky_cash_header(text, bounds, matched, spec_factory):
    context, session, spec = setup(lambda _: (), spec_factory=spec_factory)
    observation = Observation(context.device_id, session.activity,
                              ocr_texts=(OcrText(text, bounds, 1, 'vision'),))

    assert context.actions.match_page(spec.navigation.task_page, observation=observation).matched is matched
    assert all(not context.actions.resolve_in(t, observation).found for t in spec.check_in.success_targets)
    assert session.taps == session.backs == 0


@pytest.mark.parametrize('spec_factory', [baidu_audio_spec, baidu_lite_spec])
def test_baidu_sticky_task_header_avoids_reentering_or_back_recovery(spec_factory):
    context, session, spec = setup(lambda _: (), spec_factory=spec_factory)
    original = session.observe
    def observe(request):
        result = original(request)
        return replace(result, observation=replace(result.observation, ocr_texts=(
            OcrText('现金：29.78', Rect(.331, .062, .532, .081), 1, 'vision'),
        )))

    with patch.object(session, 'observe', side_effect=observe):
        assert NavigationController(spec).go_task_page(context)

    assert session.taps == session.backs == 0
    assert not any(e.event_type == 'navigation.task_entry.retrying' for e in context.events.events)
    assert context.daily_value('check_in') is None


@pytest.mark.parametrize('spec_factory', [baidu_audio_spec, baidu_lite_spec])
def test_baidu_sticky_cash_crop_keeps_the_first_character_when_header_shifts_left(spec_factory):
    context, session, spec = setup(lambda _: (), spec_factory=spec_factory)
    def recognize(image, region):
        if region is None or not (.055 <= region.top <= .065):
            return ()
        text = '现金：31.23' if region.left <= .307 else '见金：31.23'
        return (OcrText(text, Rect(.3072, .0619, .5076, .0813), 1, 'macos_vision'),)
    locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    observation = Observation(session.descriptor.device_id, session.activity,
                              screenshot=ImageFrame(1, 1, b'\0\0\0', 'BGR'))

    assert locator.resolve(spec.navigation.task_marker, observation).found
    assert session.taps == session.backs == 0


def test_lite_sticky_task_list_scrolls_to_the_account_card_without_reentering():
    context, session, spec = setup(lambda _: (), spec_factory=baidu_lite_spec)
    original = session.observe
    def observe(request):
        result = original(request)
        text = (OcrText('现金：31.69', Rect(.331, .062, .532, .081), 1, 'vision')
                if not session.swipe_gestures else
                OcrText('现金收益', Rect(.4, .08, .6, .105), 1, 'vision'))
        return replace(result, observation=replace(result.observation, ocr_texts=(text,)))
    session.observe = observe

    assert BaiduLiteNavigationController(spec).go_task_page(context)
    assert len(session.swipe_gestures) == 1
    assert session.swipe_gestures[0].start.y < session.swipe_gestures[0].end.y
    assert session.taps == session.backs == 0
    assert context.action_records.read('check_in')['submission_attempts'] == 0


@pytest.mark.parametrize('protected', [False, True])
@pytest.mark.parametrize('sticky', [False, True])
def test_audio_reward_navigation_restores_scrolled_rewards_but_preserves_signin(protected, sticky):
    context, session, spec = setup(lambda _: (), spec_factory=baidu_audio_spec)
    base = TaskPagePopupNavigator(NavigationController(spec), ())
    navigator = BaiduAudioTaskPageNavigator(base)
    original = session.observe
    def observe(request):
        result = original(request)
        texts = [] if session.swipe_gestures else [
            OcrText('现金：30.28', Rect(.331, .062, .532, .081), 1, 'vision') if sticky else
            OcrText('精选福利', Rect(.08, .11, .30, .14), 1, 'vision')]
        if protected:
            texts.append(OcrText('今日签到+1188金币', Rect(.2, .18, .8, .21), 1, 'vision'))
        return replace(result, observation=replace(result.observation, ocr_texts=tuple(texts)))
    with patch.object(session, 'observe', side_effect=observe):
        navigator._restore_rewards_header(context)
    assert len(session.swipe_gestures) == int(not protected)
    if not protected:
        assert session.swipe_gestures[0].end.y > session.swipe_gestures[0].start.y
    assert session.taps == session.backs == 0


def test_baidu_audio_video_rewards_are_not_signin_evidence():
    context, session, spec = setup(lambda _: (
        label('offer', '连续看视频奖励'), label('tomorrow', '明日500金币已备好'),
    ), spec_factory=baidu_audio_spec)
    observation = context.actions.observe(include_ui_tree=True, include_screenshot=False)
    assert all(not context.actions.resolve_in(t, observation).found for t in spec.check_in.success_targets)


def test_audio_coin_pool_offer_is_closed_without_submitting_investment():
    from hym.apps.app_specs.baidu_audio import create_plugin
    context, session, spec = setup(lambda _: (), spec_factory=baidu_audio_spec)
    popups = create_plugin().workflow.tasks.check_in.__self__.go_task_page.base.popups
    observation = Observation(context.device_id, session.activity, ocr_texts=(
        OcrText('首次投币 免费送您', Rect(.20, .205, .79, .234), .5, 'vision'),
        OcrText('瓜分百亿金币', Rect(.21, .11, .81, .16), 1, 'vision'),
        OcrText('立即投币', Rect(.36, .58, .64, .64), 1, 'vision'),
    ))
    close = NavigationController.find_popup_close_in(context, popups, observation)
    assert close is not None and close.target_id == '百度畅听版关闭首次投币赠送'
    assert close.point.x > .8 and close.point.y < .26
    assert session.taps == session.backs == 0


@pytest.mark.parametrize('stuck', [False, True])
def test_baidu_lite_hidden_native_footer_cannot_skip_fullscreen_source_recovery(stuck):
    context, session, spec = setup(lambda _: (
        replace(label('hidden-footer', '百度'), bounds=Rect(.02, .94, .20, .99)),
    ), spec_factory=baidu_lite_spec)
    original = session.observe
    def observe(request):
        result = original(request)
        text = OcrText('全屏观看', Rect(.3, .60, .6, .65), 1, 'vision')
        if session.backs and not stuck:
            text = OcrText('百度', Rect(.02, .94, .20, .99), 1, 'vision')
        return replace(result, observation=replace(result.observation, ocr_texts=(text,)))
    navigation = BaiduLiteNavigationController(spec)
    with patch.object(session, 'observe', side_effect=observe), \
            patch.object(NavigationController, 'go_home', return_value=True) as native_home, \
            patch.object(NavigationController, 'hard_restart_app') as restart:
        assert navigation.go_home(context, select_tab=False)
    assert session.backs == 1 and session.taps == 0
    assert restart.call_count == int(stuck)
    assert native_home.call_count == int(stuck)  # 已取得可见底栏时不再读一次慢树。


@pytest.mark.parametrize('blocker', [None, 'task', 'signin', 'ad', 'foreign', 'changed'])
def test_baidu_lite_content_accepts_visible_immersive_feed_without_home_footer(blocker):
    context, session, spec = setup(lambda _: (), spec_factory=baidu_lite_spec)
    from hym.apps.app_specs.baidu_lite import _signin_panel
    spec = replace(spec, navigation=replace(spec.navigation,
        home_intercepts=(*spec.navigation.home_intercepts, _signin_panel())))
    session.activity = ActivityInfo('com.other' if blocker == 'foreign' else spec.identity.package_name,
                                    'MainActivity')
    texts = [OcrText('全屏观看', Rect(.38, .58, .62, .62), 1, 'vision')]
    if blocker == 'task':
        texts.append(OcrText('金币收益', Rect(.08, .12, .25, .15), 1, 'vision'))
    elif blocker == 'signin':
        texts.append(OcrText('领取今日奖励', Rect(.28, .67, .72, .72), 1, 'vision'))
    elif blocker == 'ad':
        texts.append(OcrText('18s后可领144金币', Rect(.02, .07, .36, .10), 1, 'vision'))
    original = session.observe
    def observe(request):
        result = original(request)
        activity = (ActivityInfo('com.other', 'MainActivity')
                    if blocker == 'changed' and session.observations > 1 else result.observation.activity)
        return replace(result, observation=replace(result.observation, ocr_texts=tuple(texts), activity=activity))
    with patch.object(session, 'observe', side_effect=observe), patch.object(
        NavigationController, 'go_home', return_value=False,
    ) as base:
        assert BaiduLiteNavigationController(spec).go_home(context, select_tab=True) is (blocker is None)
    assert base.call_count == int(blocker is not None)
    assert session.taps == session.backs == 0


@pytest.mark.parametrize('receipt', [True, False])
def test_fanqie_reading_reward_claims_free_option_and_never_repeats_pending_submit(receipt):
    from hym.apps.app_specs.fanqie_novel import FanqieNovelReadingRewardTask
    def nodes(session):
        if session.taps == 0:
            return (label('challenge', '读书挑战赛'),
                    replace(label('claim', '立即领取'), bounds=Rect(.76, .60, .88, .62)))
        if session.taps == 1 or not receipt:
            return (label('reward', '恭喜你获得阅读奖励'),
                    replace(label('free', '直接领取297金币'), bounds=Rect(.34, .62, .65, .64)),
                    replace(label('ad', '看视频领706金币'), bounds=Rect(.3, .56, .7, .58)))
        return (label('challenge', '读书挑战赛'),
                replace(label('next', '去阅读'), bounds=Rect(.76, .60, .88, .62)))
    context, session, spec = setup(nodes, spec_factory=fanqie_novel_spec)
    task = FanqieNovelReadingRewardTask(lambda _: True)
    with patch.object(AdStateMachine, 'run', side_effect=AssertionError('基础奖励不得观看广告')):
        result = task.run(context)
        assert result.status is (WorkflowStatus.SUCCESS if receipt else WorkflowStatus.NO_PROGRESS)
        assert task.run(context).status is WorkflowStatus.SKIPPED
    assert session.taps == 2
    assert len([e for e in context.events.events if e.event_type == 'reward.claim.confirmed']) == int(receipt)


def test_fanqie_reading_reward_ignores_other_immediate_claim_without_challenge_title():
    from hym.apps.app_specs.fanqie_novel import FanqieNovelReadingRewardTask
    context, session, spec = setup(lambda _: (
        replace(label('other', '立即领取'), bounds=Rect(.76, .60, .88, .62)),
    ), spec_factory=fanqie_novel_spec)
    assert FanqieNovelReadingRewardTask(lambda _: True).run(context).status is WorkflowStatus.SKIPPED
    assert session.taps == 0


@pytest.mark.parametrize('receipt', [True, False])
@pytest.mark.parametrize('receipt_source', ['native', 'ocr'])
def test_fanqie_free_chest_is_independent_of_uncertain_ad_and_requires_receipt(receipt, receipt_source):
    from hym.apps.app_specs.fanqie_novel import FanqieNovelChestRewardTask
    def nodes(session):
        if session.taps and receipt:
            return (label('receipt', '恭喜获得开宝箱奖励'),) if receipt_source == 'native' else ()
        return (label('choice', '请选择宝箱奖励'),
                replace(label('free', '选107金币'), bounds=Rect(.17, .58, .39, .60)),
                replace(label('ad', '选516金币'), bounds=Rect(.61, .58, .83, .60)))
    context, session, spec = setup(nodes, spec_factory=fanqie_novel_spec)
    original = session.observe
    def observe(request):
        result = original(request)
        texts = ((OcrText('恭喜获得开宝箱奖励', Rect(.25, .28, .75, .32), 1, 'vision'),)
                 if receipt_source == 'ocr' and session.taps and receipt else ())
        return replace(result, observation=replace(result.observation, ocr_texts=texts))
    context.mark_daily_action('optional_ad:番茄任务页宝箱', DailyActionStatus.UNCERTAIN)
    task = FanqieNovelChestRewardTask(spec, lambda _: True)
    with patch.object(session, 'observe', side_effect=observe), patch.object(
        AdStateMachine, 'run', side_effect=AssertionError('免费宝箱不得观看广告'),
    ):
        result = task.run(context)
        assert result.status is (WorkflowStatus.SUCCESS if receipt else WorkflowStatus.NO_PROGRESS)
        if not receipt:
            assert task.run(context).status is WorkflowStatus.NO_PROGRESS
    assert session.taps == (2 if receipt else 1)
    assert len([e for e in context.events.events if e.event_type == 'reward.claim.confirmed']) == int(receipt)


@pytest.mark.parametrize('scene', ['choice', 'no_close', 'wrong_close', 'signin', 'foreign'])
def test_fanqie_unconfirmed_free_chest_clears_only_its_choice_and_keeps_submission(scene):
    from hym.apps.app_specs.fanqie_novel import FanqieNovelChestRewardTask
    def nodes(current):
        if current.taps and scene == 'signin':
            return (label('signin', '今日签到可领'),)
        return (label('choice', '请选择宝箱奖励'),
                replace(label('free', '选109金币'), bounds=Rect(.17, .58, .39, .60)))
    context, session, spec = setup(nodes, spec_factory=fanqie_novel_spec)
    original = session.observe
    def observe(request):
        result = original(request)
        texts = (() if scene == 'no_close' else (
            OcrText('X', Rect(.48, .38, .52, .40) if scene == 'wrong_close'
                    else Rect(.48, .68, .52, .70), .3, 'vision'),))
        observation = replace(result.observation, ocr_texts=texts)
        if session.taps and scene == 'foreign':
            observation = replace(observation, activity=ActivityInfo('other.app', 'WebActivity'))
        return replace(result, observation=observation)
    context.diagnostics.capture = Mock(return_value=())
    task = FanqieNovelChestRewardTask(spec, lambda _: True)
    with patch.object(session, 'observe', side_effect=observe), patch.object(
        AdStateMachine, 'run', side_effect=AssertionError('未确认免费奖励不得转广告'),
    ):
        result = task._claim_direct(context)
        assert result.status is WorkflowStatus.NO_PROGRESS
        assert '已提交' in result.message
        if scene != 'signin':
            assert task._claim_direct(context).status is WorkflowStatus.NO_PROGRESS
    assert session.taps == (2 if scene == 'choice' else 1)
    assert context.step_progress('fanqie_novel.chest_direct')['submitted'] is True
    assert context.diagnostics.capture.call_count == 1
    assert not [e for e in context.events.events if e.event_type == 'reward.claim.confirmed']


@pytest.mark.parametrize('late_receipt', [False, True])
def test_fanqie_pending_free_chest_survives_a_new_run_without_replaying(late_receipt):
    from hym.apps.app_specs.fanqie_novel import FanqieNovelChestRewardTask

    choice = (label('choice', '请选择宝箱奖励'),
              replace(label('free', '选109金币'), bounds=Rect(.17, .58, .39, .60)))
    context, session, spec = setup(lambda _: choice, spec_factory=fanqie_novel_spec)
    task = FanqieNovelChestRewardTask(spec, lambda _: True)
    assert task.run(context).status is WorkflowStatus.NO_PROGRESS
    assert session.taps == 1

    # 新的运行上下文共享落盘状态，但不共享任何本轮 progress。
    next_context, next_session, _ = setup(
        lambda _: (label('receipt', '恭喜获得开宝箱奖励'),) if late_receipt else choice,
        spec_factory=fanqie_novel_spec,
    )
    next_context.state = context.state
    with patch.object(AdStateMachine, 'run', side_effect=AssertionError('待确认免费奖励不得转广告')):
        result = task.run(next_context)
    assert result.status is (WorkflowStatus.SUCCESS if late_receipt else WorkflowStatus.NO_PROGRESS)
    assert next_session.taps == int(late_receipt)  # 只允许关闭已经确认的回执。
    rewards = [e for e in next_context.events.events if e.event_type == 'reward.claim.confirmed']
    assert len(rewards) == int(late_receipt)
    if late_receipt:
        # 确认解除待核对状态后，未来新成熟的宝箱仍可按正常额度领取。
        next_session.nodes = lambda _: choice
        assert task.run(next_context).status is WorkflowStatus.NO_PROGRESS
        assert next_session.taps == 2


@pytest.mark.parametrize('input_result', ['failed', 'interrupted'])
def test_fanqie_free_chest_checkpoints_before_an_ambiguous_input(input_result):
    from hym.apps.app_specs.fanqie_novel import FanqieNovelChestRewardTask

    choice = (label('choice', '请选择宝箱奖励'),
              replace(label('free', '选109金币'), bounds=Rect(.17, .58, .39, .60)))
    context, session, spec = setup(lambda _: choice, spec_factory=fanqie_novel_spec)
    task = FanqieNovelChestRewardTask(spec, lambda _: True)

    def ambiguous_input(_):
        assert context.daily_value('fanqie_novel.chest_direct_pending')['value'] is True
        if input_result == 'interrupted':
            raise RuntimeError('输入后连接中断')
        return False

    with patch.object(context.actions, 'tap_resolved', side_effect=ambiguous_input):
        if input_result == 'interrupted':
            with pytest.raises(RuntimeError):
                task.run(context)
        else:
            assert task.run(context).status is WorkflowStatus.NO_PROGRESS
    next_context, next_session, _ = setup(lambda _: choice, spec_factory=fanqie_novel_spec)
    next_context.state = context.state
    assert task.run(next_context).status is WorkflowStatus.NO_PROGRESS
    assert next_session.taps == 0
    assert not any(e.event_type == 'reward.claim.confirmed' for e in next_context.events.events)


def test_fanqie_pending_free_chest_does_not_accept_a_foreign_receipt():
    from hym.apps.app_specs.fanqie_novel import FanqieNovelChestRewardTask

    context, session, spec = setup(lambda _: (label('receipt', '恭喜获得开宝箱奖励'),),
                                   spec_factory=fanqie_novel_spec)
    context.mark_daily('fanqie_novel.chest_direct_pending', True)
    session.activity = ActivityInfo('foreign.app', 'MainActivity')
    assert FanqieNovelChestRewardTask(spec, lambda _: True).run(context).status is WorkflowStatus.NO_PROGRESS
    assert session.taps == 0
    assert context.daily_value('fanqie_novel.chest_direct_pending')['value'] is True
    assert not any(e.event_type == 'reward.claim.confirmed' for e in context.events.events)


@pytest.mark.parametrize('stuck', [True, False])
def test_audio_player_source_returns_first_and_restarts_only_if_still_stuck(stuck):
    def nodes(current):
        if current.phase and not stuck:
            return (replace(label('tab', '百度'), bounds=Rect(0, .92, .18, .98)),)
        return (label('episode', '第7集共115集'),)
    context, session, spec = setup(nodes, spec_factory=baidu_audio_spec)
    navigator = BaiduAudioTaskPageNavigator(TaskPagePopupNavigator(NavigationController(spec), ()))

    with patch.object(NavigationController, 'hard_restart_app') as restart:
        navigator._restore_player_source(context)
        navigator._restore_player_source(context)

    assert session.backs == (2 if stuck else 1)
    assert session.taps == 0
    assert restart.call_count == int(stuck)
    assert context.daily_value('check_in') is None


@pytest.mark.parametrize('scene', ['player', 'wrong_position', 'unrelated', 'foreign', 'reward'])
def test_audio_restores_new_player_with_bottom_episode_selector(scene):
    context, session, spec = setup(lambda _: (), spec_factory=baidu_audio_spec)
    if scene == 'foreign':
        session.activity = ActivityInfo('other.app', 'PlayerActivity')
    bounds = Rect(.21, .955, .63, .978) if scene != 'wrong_position' else Rect(.21, .7, .63, .73)
    selector = OcrText('选集•更新至125集' if scene != 'unrelated' else '更新至125集', bounds, .5, 'test')
    original = session.observe
    def observe(request):
        result = original(request)
        texts = ((OcrText('金币到账', Rect(.3, .4, .6, .45), 1, 'test'), selector)
                 if scene == 'reward' else (selector,))
        return replace(result, observation=replace(result.observation,
            screenshot=ImageFrame(1, 1, b'123') if request.include_screenshot else None,
            ocr_texts=texts))
    session.observe = observe
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=lambda *_: ()))
    popups = (PopupDismissSpec(text_target('close', '关闭'), text_target('reward', '金币到账')),)
    navigator = BaiduAudioTaskPageNavigator(TaskPagePopupNavigator(NavigationController(spec), popups))

    with patch.object(NavigationController, 'hard_restart_app') as restart:
        navigator._restore_player_source(context)

    assert session.backs == int(scene == 'player')
    assert restart.call_count == int(scene == 'player')
    assert session.taps == 0


@pytest.mark.parametrize('scene', ['player', 'foreign', 'reward', 'unknown_activity'])
def test_audio_restores_collection_player_when_episode_footer_changes(scene):
    context, session, spec = setup(lambda _: (), spec_factory=baidu_audio_spec)
    activity = 'com.baidu.searchbox.video.collectionflow.CollectionFlowActivity'
    session.activity = ActivityInfo('other.app' if scene == 'foreign' else spec.identity.package_name,
                                    'OtherActivity' if scene == 'unknown_activity' else activity)
    session.nodes = lambda _: (label('reward', '金币到账'),) if scene == 'reward' else ()
    popups = (PopupDismissSpec(text_target('close', '关闭'), text_target('reward', '金币到账')),)
    navigator = BaiduAudioTaskPageNavigator(TaskPagePopupNavigator(NavigationController(spec), popups))
    with patch.object(NavigationController, 'hard_restart_app') as restart:
        navigator._restore_player_source(context)

    assert session.backs == int(scene == 'player')
    assert restart.call_count == int(scene == 'player')
    assert session.taps == 0


@pytest.mark.parametrize('scene', ['player', 'foreign', 'unknown', 'ad', 'activity_unavailable'])
def test_audio_recovers_known_player_when_visual_capture_is_unavailable(scene):
    context, session, spec = setup(lambda _: (), spec_factory=baidu_audio_spec)
    activity = {
        'unknown': 'MainActivity',
        'ad': 'NadRewardVideoActivityV2',
    }.get(scene, 'com.baidu.searchbox.video.collectionflow.CollectionFlowActivity')
    session.activity = ActivityInfo('other.app' if scene == 'foreign' else spec.identity.package_name, activity)
    original = session.observe
    def observe(request):
        if request.include_ui_tree or request.include_screenshot or scene == 'activity_unavailable':
            return ObservationResult(ActionStatus.UNAVAILABLE, message='screencap returned no image')
        return original(request)
    navigator = BaiduAudioTaskPageNavigator(TaskPagePopupNavigator(NavigationController(spec), ()))
    with patch.object(session, 'observe', side_effect=observe), patch.object(
        NavigationController, 'hard_restart_app',
    ) as restart:
        navigator._restore_player_source(context)
        navigator._restore_player_source(context)

    # 看不见广告时只允许返回，不将其当成播放器重启；未知或外部 Activity 不操作。
    assert session.backs == (2 if scene in {'player', 'ad'} else 0)
    assert restart.call_count == int(scene == 'player')
    assert session.taps == 0
    assert context.daily_value('check_in') is None


def test_audio_can_return_from_a_later_player_after_using_its_one_restart():
    context, session, spec = setup(lambda s: (
        (label('episode', '第7集共115集'),) if not s.backs else
        (replace(label('tab', '百度'), bounds=Rect(0, .92, .18, .98)),)
    ), spec_factory=baidu_audio_spec)
    context.step_progress('baidu_audio.player_restore')['restarted'] = True
    navigator = BaiduAudioTaskPageNavigator(TaskPagePopupNavigator(NavigationController(spec), ()))

    with patch.object(NavigationController, 'hard_restart_app') as restart:
        navigator._restore_player_source(context)

    assert session.backs == 1
    assert session.taps == 0
    restart.assert_not_called()


@pytest.mark.parametrize('scene', ['task_tab', 'cash_tab', 'player', 'wrong_position'])
def test_audio_task_entry_requires_a_visible_bottom_tab(scene):
    context, session, spec = setup(lambda _: (), spec_factory=baidu_audio_spec)
    bounds = Rect(.47, .98, .53, .995) if scene != 'wrong_position' else Rect(.47, .70, .53, .73)
    texts = () if scene == 'player' else (
        OcrText('领现金' if scene == 'cash_tab' else '任务', bounds, 1, 'vision'),
    )
    observation = Observation(session.descriptor.device_id, session.activity, ocr_texts=texts)
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=lambda *_: ()))
    resolved = context.actions.resolve_in(spec.navigation.task_entry, observation)

    assert resolved.found is (scene == 'cash_tab')
    if resolved.found:
        assert resolved.target.point == bounds.center


@pytest.mark.parametrize('scene', ['short_drama', 'cash_home', 'reward', 'foreign', 'unrelated', 'ad_card'])
def test_audio_returns_to_baidu_before_using_shared_wallet_entry(scene):
    def nodes(s):
        source = replace(label('source', '百度'), bounds=Rect(.03, .97, .15, .995))
        if s.taps or scene == 'cash_home':
            return (source, replace(label('cash', '领现金'), bounds=Rect(.45, .97, .55, .995)))
        result = (source, replace(label('task', '任务'), bounds=Rect(.47, .97, .53, .995)))
        if scene == 'ad_card':
            result += (replace(label('ad', '查看详情'), bounds=Rect(.4, .87, .64, .90)),)
        elif scene != 'unrelated':
            result += (label('player', '全屏观看'),)
        if scene == 'reward':
            result += (label('reward', '金币到账'),)
        return result
    context, session, spec = setup(nodes, spec_factory=baidu_audio_spec)
    if scene == 'foreign':
        session.activity = ActivityInfo('other.app', 'MainActivity')
    popups = (PopupDismissSpec(text_target('close', '关闭'), text_target('reward', '金币到账')),)
    navigator = BaiduAudioTaskPageNavigator(TaskPagePopupNavigator(NavigationController(spec), popups))
    with patch.object(NavigationController, 'hard_restart_app') as restart:
        navigator._restore_player_source(context)
        navigator._restore_player_source(context)
    assert session.taps == int(scene in {'short_drama', 'ad_card'})
    assert session.backs == 0
    restart.assert_not_called()


def test_audio_ignores_hidden_home_nodes_when_the_current_frame_is_a_player():
    context, session, spec = setup(lambda _: (
        replace(label('home', '百度'), bounds=Rect(.03, .95, .15, .99)),
    ), spec_factory=baidu_audio_spec)
    original = session.observe
    def observe(request):
        result = original(request)
        texts = (OcrText('百度', Rect(.03, .95, .15, .99), 1., 'vision'),) if session.backs else (
            OcrText('找剧', Rect(.16, .075, .28, .104), 1., 'vision'),
        )
        return replace(result, observation=replace(result.observation,
            screenshot=ImageFrame(1, 1, b'123'), ocr_texts=texts))
    session.observe = observe
    navigator = BaiduAudioTaskPageNavigator(TaskPagePopupNavigator(NavigationController(spec), ()))
    with patch.object(NavigationController, 'hard_restart_app') as restart:
        navigator._restore_player_source(context)
    assert session.backs == 1
    assert session.taps == 0
    restart.assert_not_called()


def test_audio_restores_cash_source_after_returning_from_the_player():
    def nodes(s):
        if not s.backs:
            return (label('player', '全屏观看'),)
        source = replace(label('source', '百度'), bounds=Rect(.03, .97, .15, .995))
        if not s.taps:
            return (source, label('player', '全屏观看'),
                    replace(label('task', '任务'), bounds=Rect(.47, .97, .53, .995)))
        return (source, replace(label('cash', '领现金'), bounds=Rect(.45, .97, .55, .995)))
    context, session, spec = setup(nodes, spec_factory=baidu_audio_spec)
    navigator = BaiduAudioTaskPageNavigator(TaskPagePopupNavigator(NavigationController(spec), ()))
    with patch.object(NavigationController, 'hard_restart_app') as restart:
        navigator._restore_player_source(context)
    assert session.backs == session.taps == 1
    restart.assert_not_called()


@pytest.mark.parametrize('stuck', [True, False])
def test_audio_rechecks_source_after_ignored_tab_click_and_stops_after_one_correction(stuck):
    def nodes(s):
        source = replace(label('source', '百度'), bounds=Rect(.03, .97, .15, .995))
        if s.taps >= 2 and not stuck:
            return (source, replace(label('cash', '领现金'), bounds=Rect(.45, .97, .55, .995)))
        return (source, label('player', '全屏观看'),
                replace(label('task', '任务'), bounds=Rect(.47, .97, .53, .995)))
    context, session, spec = setup(nodes, spec_factory=baidu_audio_spec)
    navigator = BaiduAudioTaskPageNavigator(TaskPagePopupNavigator(NavigationController(spec), ()))
    with patch.object(NavigationController, 'hard_restart_app') as restart:
        navigator._restore_player_source(context)
    assert restart.call_count == int(stuck)
    assert session.taps == 2
    assert session.backs == 0
    assert any(e.event_type == 'navigation.task.source_restored' for e in context.events.events) is not stuck
    assert any(e.event_type == 'navigation.task.source_unconfirmed' for e in context.events.events) is stuck


def test_audio_source_stall_shares_the_player_restart_allowance():
    context, session, spec = setup(lambda _: (
        replace(label('source', '百度'), bounds=Rect(.03, .97, .15, .995)),
        label('player', '全屏观看'),
        replace(label('task', '任务'), bounds=Rect(.47, .97, .53, .995)),
    ), spec_factory=baidu_audio_spec)
    context.step_progress('baidu_audio.player_restore')['restarted'] = True
    navigator = BaiduAudioTaskPageNavigator(TaskPagePopupNavigator(NavigationController(spec), ()))
    with patch.object(NavigationController, 'hard_restart_app') as restart:
        navigator._restore_player_source(context)
    assert session.taps == 2
    restart.assert_not_called()


def test_audio_source_tab_taps_its_icon_only_when_the_footer_label_is_visible():
    from hym.apps.app_specs.baidu_audio import _BAIDU_SOURCE_TAB
    context, session, spec = setup(lambda _: (), spec_factory=baidu_audio_spec)
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=lambda *_: ()))
    bounds = Rect(.087, .983, .137, .995)
    for text, expected in [('百度', True), ('任务', False)]:
        observation = Observation(session.descriptor.device_id, session.activity,
                                  ocr_texts=(OcrText(text, bounds, 1, 'vision'),))
        result = context.actions.resolve_in(_BAIDU_SOURCE_TAB, observation)
        assert result.found is expected
        if expected:
            assert result.target.point == Point(bounds.center.x, bounds.center.y - .024)


def test_audio_does_not_scroll_another_apps_page_with_the_same_rewards_title():
    context, session, spec = setup(lambda _: (label('task', '精选福利'),),
                                    spec_factory=baidu_audio_spec)
    session.activity = ActivityInfo('other.app', 'MainActivity')
    navigator = BaiduAudioTaskPageNavigator(TaskPagePopupNavigator(NavigationController(spec), ()))

    navigator._restore_rewards_header(context)

    assert session.swipe_gestures == []
    assert session.taps == session.backs == 0


@pytest.mark.parametrize('protected', ['task', 'reward', 'ad', 'unknown'])
def test_audio_player_source_never_restarts_task_reward_ad_or_unknown_pages(protected):
    node = {
        'task': label('task', '精选福利'),
        'reward': label('reward', '金币到账'),
        'ad': label('episode', '第7集共115集'),
        'unknown': label('unknown', '小说详情'),
    }[protected]
    nodes = (node,) if protected == 'unknown' else (node, label('underlying-player', '第7集共115集'))
    context, session, spec = setup(lambda _: nodes, spec_factory=baidu_audio_spec)
    if protected == 'ad':
        session.activity = ActivityInfo(spec.identity.package_name, 'NadRewardVideoActivityV2')
    popups = (PopupDismissSpec(text_target('close', '关闭'), text_target('reward', '金币到账')),)
    navigator = BaiduAudioTaskPageNavigator(TaskPagePopupNavigator(NavigationController(spec), popups))

    with patch.object(NavigationController, 'hard_restart_app') as restart:
        navigator._restore_player_source(context)

    assert session.backs == int(protected == 'ad')
    assert session.taps == 0
    restart.assert_not_called()


def test_audio_navigation_does_not_back_out_of_another_apps_ad_activity():
    context, session, spec = setup(lambda _: (), spec_factory=baidu_audio_spec)
    session.activity = ActivityInfo('other.app', 'NadRewardVideoActivityV2')
    navigator = BaiduAudioTaskPageNavigator(TaskPagePopupNavigator(NavigationController(spec), ()))
    with patch.object(NavigationController, 'hard_restart_app') as restart:
        navigator._restore_player_source(context)
    assert session.backs == session.taps == 0
    restart.assert_not_called()


@pytest.mark.parametrize('page', ['own_ad', 'foreign_ad', 'wrong_position'])
def test_audio_task_navigation_closes_only_its_own_ads_visible_top_right_cross(page):
    bounds = Rect(.915, .078, .945, .095) if page != 'wrong_position' else Rect(.40, .40, .45, .45)
    context, session, spec = setup(lambda _: (replace(label('cross', 'X'), bounds=bounds),),
                                    spec_factory=baidu_audio_spec)
    session.activity = ActivityInfo('other.app' if page == 'foreign_ad' else spec.identity.package_name,
                                    'NadRewardVideoActivityV2')
    navigator = BaiduAudioTaskPageNavigator(TaskPagePopupNavigator(NavigationController(spec), ()))

    navigator._restore_player_source(context)

    assert session.taps == int(page == 'own_ad')
    assert session.backs == int(page == 'wrong_position')


def test_audio_navigation_closes_canvas_ad_when_the_wider_cross_crop_is_empty():
    context, session, spec = setup(lambda _: (), spec_factory=baidu_audio_spec)
    session.activity = ActivityInfo(spec.identity.package_name, 'NadRewardVideoActivityV2')
    cross = OcrText('×', Rect(.915, .078, .945, .095), .3, 'vision')
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(
        recognize=lambda frame, region: (cross,) if region == Rect(.90, .07, .96, .10) else (),
    ))
    navigator = BaiduAudioTaskPageNavigator(TaskPagePopupNavigator(NavigationController(spec), ()))
    original = session.observe
    def observe(request):
        result = original(request)
        return replace(result, observation=replace(result.observation,
            screenshot=ImageFrame(1, 1, b'123') if request.include_screenshot else None))
    with patch.object(session, 'observe', side_effect=observe):
        navigator._restore_player_source(context)
    assert session.taps == 1
    assert session.backs == 0


@pytest.mark.parametrize('native_retention', [False, True])
def test_audio_navigation_declines_ad_retention_before_clicking_its_background_cross(native_retention):
    def nodes(s):
        if s.taps < 2:
            cross = replace(label('cross', 'X'), bounds=Rect(.915, .078, .945, .095))
            leave = replace(label('leave', '残忍离开'), bounds=Rect(.266, .714, .424, .734))
            return (cross, leave) if s.taps == 1 and native_retention else (cross,)
        if s.taps == 2:
            return (replace(label('home', '百度'), bounds=Rect(.02, .94, .2, .99)),
                    replace(label('entry', '领现金'), bounds=Rect(.45, .95, .55, .97)))
        return (label('task', '金币收益'),)
    context, session, spec = setup(nodes, spec_factory=baidu_audio_spec)
    session.activity = ActivityInfo(spec.identity.package_name, 'NadRewardVideoActivityV2')
    leave_ocr = OcrText('残忍离开', Rect(.266, .714, .424, .734), 1, 'vision')
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(
        recognize=lambda frame, region: (leave_ocr,) if session.taps == 1 else (),
    ))
    original_observe, original_tap = session.observe, session.tap
    points = []
    def observe(request):
        result = original_observe(request)
        return replace(result, observation=replace(result.observation,
            screenshot=ImageFrame(1, 1, b'123') if request.include_screenshot else None))
    def tap(point, duration):
        points.append(point)
        result = original_tap(point, duration)
        if session.taps >= 2:
            session.activity = ActivityInfo(spec.identity.package_name, 'MainActivity')
        return result
    session.observe, session.tap = observe, tap
    navigator = BaiduAudioTaskPageNavigator(TaskPagePopupNavigator(NavigationController(spec), ()))

    assert navigator(context)
    assert len(points) == 3
    assert [v for p in points for v in (p.x, p.y)] == pytest.approx(
        [.93, .0865, .345, .724, .50, .96])
    assert session.backs == 0
    assert context.action_records.read('check_in')['submission_attempts'] == 0
    assert context.action_records.read('content_reward')['submission_attempts'] == 0


@pytest.mark.parametrize('result_page', ['receipt', 'unknown', 'ad', 'preserved', 'wrong_section'])
@pytest.mark.parametrize('spec_factory', [baidu_audio_spec, baidu_lite_spec])
def test_baidu_pending_red_packet_requires_its_section_and_a_receipt_without_repeating(result_page, spec_factory):
    def nodes(s):
        if s.taps:
            if result_page == 'receipt' and s.backs:
                return (label('section', '看文章视频最高43200金币'), label('claimed', '已领取'))
            if result_page == 'ad':
                s.activity = ActivityInfo(spec.identity.package_name, 'NadRewardVideoActivityV2')
            return (label('result', '金币到账' if result_page == 'receipt' else '领取处理中'),)
        return (label('section', '商品优惠' if result_page == 'wrong_section' else '看文章视频最高43200金币'),
                replace(label('pending', '待领取'), bounds=Rect(.08, .414, .18, .438))) + (
                    (replace(label('signin', '今日签到+100金币' if spec_factory is baidu_audio_spec
                                   else '领取今日奖励'), bounds=Rect(.2, .65, .8, .70)),)
                    if result_page == 'preserved' else ())
    context, session, spec = setup(nodes, spec_factory=spec_factory)
    navigator = Mock(return_value=True)
    navigator.navigation = NavigationController(spec)
    task = (BaiduAudioPendingRewardTask(spec, navigator) if spec_factory is baidu_audio_spec
            else BaiduPendingRewardTask(navigator))

    outcome = task.run(context)
    task.run(context)

    assert session.taps == int(result_page not in {'preserved', 'wrong_section'})
    assert (outcome.status is WorkflowStatus.SUCCESS) is (result_page == 'receipt')
    assert len([e for e in context.events.events if e.event_type == 'reward.claim.confirmed']) == int(result_page == 'receipt')
    if result_page in {'unknown', 'ad'}:
        assert context.daily_action_status('content_reward:0') is DailyActionStatus.UNCERTAIN
    if result_page in {'preserved', 'wrong_section'}:
        assert outcome.status is WorkflowStatus.NO_PROGRESS
        assert outcome.outputs['reason_code'] == ('preserved_panel' if result_page == 'preserved' else 'section_not_visible')
        assert context.daily_action_status('content_reward:0') is DailyActionStatus.NOT_STARTED
    assert context.daily_value('optional_ad_effort_seconds') is None


@pytest.mark.parametrize('spec_factory', [baidu_audio_spec, baidu_lite_spec])
@pytest.mark.parametrize('stuck', [True, False])
def test_baidu_pending_red_packet_realigns_the_carousel_once_without_resetting_claims(spec_factory, stuck):
    def nodes(s):
        if s.taps:
            if s.backs:
                return (label('section', '看文章视频最高43200金币'), label('claimed', '已领取'))
            return (label('receipt', '金币到账'),)
        bounds = Rect(.354, .414, .360, .438) if not s.phase or stuck else Rect(.23, .414, .34, .438)
        return (label('section', '看文章视频最高43200金币'),
                replace(label('pending', '待领取'), bounds=bounds))
    context, session, spec = setup(nodes, spec_factory=spec_factory)
    context.mark_daily_action('content_reward:0', DailyActionStatus.CONFIRMED)
    navigator = Mock(return_value=True)
    navigator.navigation = NavigationController(spec)
    task = (BaiduAudioPendingRewardTask(spec, navigator) if spec_factory is baidu_audio_spec
            else BaiduPendingRewardTask(navigator))
    result = task.run(context)
    assert len(session.swipe_gestures) == 1
    assert session.taps == int(not stuck)
    assert result.status is (WorkflowStatus.SKIPPED if stuck else WorkflowStatus.SUCCESS)
    assert context.daily_action_status('content_reward:0') is DailyActionStatus.CONFIRMED
    assert context.daily_action_status('content_reward:1') is (
        DailyActionStatus.NOT_STARTED if stuck else DailyActionStatus.CONFIRMED)


@pytest.mark.parametrize('spec_factory', [baidu_audio_spec, baidu_lite_spec])
def test_baidu_pending_red_packet_keeps_confirmed_receipt_when_later_navigation_fails(spec_factory):
    context, session, spec = setup(lambda s: (
        (label('receipt', '金币到账'),) if s.taps else
        (label('section', '看文章视频最高43200金币'),
         replace(label('pending', '待领取'), bounds=Rect(.23, .414, .34, .438)))
    ), spec_factory=spec_factory)
    navigator = Mock(side_effect=[True, False])
    navigator.navigation = NavigationController(spec)
    task = (BaiduAudioPendingRewardTask(spec, navigator) if spec_factory is baidu_audio_spec
            else BaiduPendingRewardTask(navigator))

    outcome = task.run(context)

    assert outcome.status is WorkflowStatus.PARTIAL
    assert outcome.outputs['claimed_count'] == 1
    assert session.taps == session.backs == 1
    assert context.daily_action_status('content_reward:1') is DailyActionStatus.CONFIRMED


@pytest.mark.parametrize('spec_factory', [baidu_audio_spec, baidu_lite_spec])
def test_baidu_pending_red_packet_does_not_report_no_rewards_when_section_disappears(spec_factory):
    context, session, spec = setup(lambda s: (
        (label('receipt', '金币到账'),) if s.taps else
        (label('section', '看文章视频最高43200金币'),
         replace(label('pending', '待领取'), bounds=Rect(.08, .414, .18, .438)))
    ), spec_factory=spec_factory)
    navigator = Mock(return_value=True)
    navigator.navigation = NavigationController(spec)
    captured = []
    context.diagnostics.capture = Mock(side_effect=lambda *a, **kw: captured.append(kw['observation']) or ())
    task = (BaiduAudioPendingRewardTask(spec, navigator) if spec_factory is baidu_audio_spec
            else BaiduPendingRewardTask(navigator))
    outcome = task.run(context)
    assert outcome.status is WorkflowStatus.PARTIAL
    assert outcome.outputs['claimed_count'] == 1
    assert outcome.outputs['reason_code'] == 'section_not_visible'
    assert session.taps == session.backs == 1
    assert context.daily_action_status('content_reward:0') is DailyActionStatus.CONFIRMED
    assert len(captured) == 1
    assert any(n.text == '金币到账' for n in captured[0].ui_nodes)


@pytest.mark.parametrize('reveal_after', [0, 1, 2])
def test_audio_finds_offscreen_signin_row_and_confirms_only_its_result(reveal_after):
    def nodes(current):
        if current.phase < reveal_after:
            return (label('task', '精选福利'), label('reminder', '提醒签到'))
        if current.taps:
            return (replace(label('tomorrow', '明日签到'), bounds=Rect(.05, .30, .45, .38)),)
        return (
            replace(label('signin-title', '今日签到'), bounds=Rect(.05, .30, .45, .38)),
            replace(label('signin-submit', '去签到'), bounds=Rect(.70, .30, .95, .38)),
        )
    context, session, spec = setup(nodes, spec_factory=baidu_audio_spec,
                                    check_in_state_timeout_seconds=0)
    spec = replace(spec, navigation=replace(spec.navigation, task_intercepts=()))
    with patch.object(session, 'swipe', wraps=session.swipe) as swipe:
        outcome = BaiduAudioCheckInTask(spec, lambda _: True).run(context)

    # 打开任务行后应用直接显示已完成时，不伪造一次领取提交。
    assert outcome.status is WorkflowStatus.ALREADY_DONE
    assert swipe.call_count == reveal_after
    assert session.taps == 1
    assert context.action_records.read('check_in')['submission_attempts'] == 0
    assert context.daily_action_status('check_in') is DailyActionStatus.CONFIRMED


@pytest.mark.parametrize('task_page', [True, False])
def test_audio_signin_search_is_bounded_and_does_not_scroll_an_unknown_page(task_page):
    context, session, spec = setup(lambda _: (
        label('task', '精选福利' if task_page else '小说详情'), label('reminder', '提醒签到'),
    ), spec_factory=baidu_audio_spec)
    spec = replace(spec, navigation=replace(spec.navigation, task_intercepts=()))

    with patch.object(session, 'swipe', wraps=session.swipe) as swipe:
        assert not BaiduAudioCheckInTask(spec, lambda _: True)._find_check_in_row(context, spec.check_in)

    assert swipe.call_count == (2 if task_page else 0)
    assert session.taps == 0
    assert context.daily_value('check_in') is None


@pytest.mark.parametrize('reward_panel', [True, False])
def test_audio_signin_finish_closes_only_an_actual_reward_panel(reward_panel):
    context, session, spec = setup(lambda _: (
        (label('success', '签到成功'), label('collect', '开心收下')) if reward_panel else
        (replace(label('tomorrow', '明日签到'), bounds=Rect(.05, .30, .45, .38)),)
    ), spec_factory=baidu_audio_spec, check_in_state_timeout_seconds=0)
    spec = replace(spec, navigation=replace(spec.navigation, task_intercepts=()))

    outcome = BaiduAudioCheckInTask(spec, lambda _: True).run(context)

    assert outcome.status is WorkflowStatus.ALREADY_DONE
    assert session.taps == int(reward_panel)


def test_closing_baidu_audio_coin_popup_does_not_commit_daily_signin():
    context, session, spec = setup(lambda current: (
        (label('received', '恭喜获得'), label('coins', '+100金币')) if current.phase == 0 else ()
    ), spec_factory=baidu_audio_spec, check_in_state_timeout_seconds=0)

    outcome = CheckInTask(spec, lambda _: True).run(context)

    assert session.taps == 1
    assert outcome.status is WorkflowStatus.NO_PROGRESS
    assert context.daily_action_status('check_in') is DailyActionStatus.NOT_STARTED
    assert context.daily_value('check_in') is None


def test_baidu_lite_streak_and_tomorrow_calendar_are_not_daily_completion():
    context, session, spec = setup(lambda _: (label('streak', '已连续签到5天'),),
                                    spec_factory=baidu_lite_spec)
    current = context.actions.observe(include_ui_tree=True, include_screenshot=False)
    current = replace(current, ocr_texts=(OcrText('明天', Rect(.25, .45, .4, .5), 1.0, 'test'),))
    assert all(not context.actions.resolve_in(t, current).found for t in spec.check_in.success_targets)


def test_fanqie_finds_signin_below_reading_cards_before_submitting_once():
    context, session, spec = setup(lambda s: (
        (label('page', '福利中心'),) if s.phase == 0 else
        (label('entry', '签到领金币'),) if s.phase == 1 else
        (label('submit', '看视频签到'),) if s.phase == 2 else
        (label('done', '今日已签到'),)
    ), spec_factory=fanqie_novel_spec, check_in_state_timeout_seconds=0)
    spec = replace(spec, check_in=replace(spec.check_in, pre_ad_attempts=0, close_target=None,
        stages=tuple(replace(stage, ad_after_action=False) for stage in spec.check_in.stages)))

    outcome = FanqieNovelCheckInTask(spec, lambda _: True).run(context)

    assert outcome.status is WorkflowStatus.SUCCESS
    assert len(session.swipe_gestures) == 1
    assert session.taps == 2
    assert context.action_records.read('check_in')['submission_attempts'] == 1


def test_fanqie_missing_signin_stops_after_bounded_search_without_submitting():
    context, session, spec = setup(lambda _: (label('page', '福利中心'),),
        spec_factory=fanqie_novel_spec, check_in_state_timeout_seconds=0, check_in_search_swipes=2)

    outcome = FanqieNovelCheckInTask(spec, lambda _: True).run(context)

    assert outcome.status is WorkflowStatus.NO_PROGRESS
    assert len(session.swipe_gestures) == 2
    assert session.taps == 0
    assert context.action_records.read('check_in')['submission_attempts'] == 0


def test_fanqie_postpones_the_preview_update_without_tapping_install():
    context, session, spec = setup(lambda s: () if s.taps else (
        label('title', '新版本邀请你来抢先体验'),
        replace(label('later', '以后再说'), bounds=Rect(.20, .70, .40, .74)),
        replace(label('install', '优先体验'), bounds=Rect(.60, .70, .80, .74)),
    ), spec_factory=fanqie_novel_spec)
    with patch.object(session, 'tap', wraps=session.tap) as tap:
        assert NavigationController(spec).dismiss_launch(context) == 1
    assert session.taps == 1
    assert tap.call_args.args[0].x < .5
    assert session.backs == 0
    for phase in (spec.navigation.home_intercepts, spec.navigation.task_intercepts):
        assert any(p.marker.target_id == '番茄小说抢先体验更新提示' for p in phase if p.marker)


def test_fanqie_restores_a_remembered_lower_list_before_searching_for_signin():
    context, session, spec = setup(lambda s: (
        (label('page', '福利中心'), label('lower', '支付宝庄园逛逛')) if s.phase == 0 else
        (label('page', '福利中心'), label('header', '现金收益')) if s.phase == 1 else
        (label('entry', '签到领金币'),) if s.phase == 2 else
        (label('submit', '看视频签到'),) if s.phase == 3 else
        (label('done', '今日已签到'),)
    ), spec_factory=fanqie_novel_spec, check_in_state_timeout_seconds=0)
    spec = replace(spec, check_in=replace(spec.check_in, pre_ad_attempts=0, close_target=None,
        stages=tuple(replace(stage, ad_after_action=False) for stage in spec.check_in.stages)))

    outcome = FanqieNovelCheckInTask(spec, lambda _: True).run(context)

    assert outcome.status is WorkflowStatus.SUCCESS
    assert len(session.swipe_gestures) == 2
    assert session.swipe_gestures[0].end.y > session.swipe_gestures[0].start.y
    assert session.swipe_gestures[1].end.y < session.swipe_gestures[1].start.y
    assert session.taps == 2
    assert context.action_records.read('check_in')['submission_attempts'] == 1


def test_pending_fanqie_signin_is_not_confirmed_when_entry_disappears():
    context, session, spec = setup(lambda _: (), spec_factory=fanqie_novel_spec)
    context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION)
    outcome = FanqieNovelCheckInTask(spec, lambda _: True).run(context)
    assert outcome.status is WorkflowStatus.RETRYABLE_FAILURE
    assert context.daily_value('check_in') is None
    assert context.daily_action_status('check_in') is DailyActionStatus.UNCERTAIN
    assert session.taps == 0


def test_partial_fanqie_ad_requires_real_signin_completion():
    context, session, spec = setup(lambda s: (
        (label('open', '签到领金币'),) if s.phase == 0 else
        (label('video', '看视频签到'),) if s.phase == 1 else ()
    ), spec_factory=fanqie_novel_spec)
    with patch('hym.runtime.ads.AdStateMachine.run', return_value=StepOutcome(
        WorkflowStatus.PARTIAL, '广告退出但奖励未确认',
    )):
        outcome = FanqieNovelCheckInTask(spec, lambda _: True).run(context)
    assert outcome.status is WorkflowStatus.RETRYABLE_FAILURE
    assert context.daily_value('check_in') is None
    assert session.taps == 2


@pytest.mark.parametrize('scene', ['panel', 'absent', 'foreign'])
def test_fanqie_leaves_uncertain_signin_panel_without_replaying_or_confirming_claim(scene):
    context, session, spec = setup(lambda s: (
        (label('panel', '今日签到可领'),) if scene != 'absent' and not s.taps
        else (label('task', '福利中心'),)
    ), spec_factory=fanqie_novel_spec)
    context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION)
    context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN)
    before = context.action_records.read('check_in')
    if scene == 'foreign':
        session.activity = ActivityInfo('other.app', 'MainActivity')
    failure = StepOutcome.failure('签到已提交但仍未确认')
    with patch.object(CheckInTask, 'run', return_value=failure), patch.object(
        session, 'tap', wraps=session.tap,
    ) as tap:
        result = FanqieNovelCheckInTask(spec, lambda _: True).run(context)

    assert result is failure
    assert context.action_records.read('check_in') == before
    assert context.daily_value('check_in') is None
    assert session.backs == 0
    assert session.taps == int(scene == 'panel')
    if scene == 'panel':
        assert tap.call_args.args[0] == Point(.50, .767)
        current = context.actions.observe(include_ui_tree=True, include_screenshot=False)
        assert not context.actions.resolve_in(_sign_in_panel().marker, current).found
    assert not any(e.event_type == 'reward.check_in.recorded' for e in context.events.events)


def test_fanqie_promotion_and_streak_are_not_completion_evidence():
    context, session, spec = setup(lambda _: (
        label('streak', '已连续签到3天'), label('offer', '今日签到领300金币'),
        label('promotion', '奖励加倍惊喜'),
    ), spec_factory=fanqie_novel_spec)
    context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN)
    outcome = FanqieNovelCheckInTask(spec, lambda _: True).run(context)
    assert outcome.status is WorkflowStatus.RETRYABLE_FAILURE
    assert context.daily_value('check_in') is None
    assert session.taps == 0


def test_background_task_title_does_not_hide_generic_popup_close():
    context, session, spec = setup(lambda s: TASK + (
        (label('close', description='关闭弹窗'),) if s.phase == 0 else ()
    ))
    assert NavigationController(spec).go_task_page(context)
    assert session.taps == 1
    assert session.backs == 0
    assert session.observations == 2
    assert session.screenshots == 0


def test_standalone_task_page_does_not_tap_missing_bottom_tab_coordinate():
    context, session, spec = setup(lambda s: TASK if s.phase == 0 else (
        replace(label('home', '首页'), bounds=Rect(.02, .93, .22, .98)),
    ))
    original_press = session.press
    def press(key):
        result = original_press(key)
        session.activity = ActivityInfo(spec.identity.package_name, 'HomeActivity')
        return result
    session.press = press
    assert NavigationController(spec).go_home(context)
    assert session.taps == 0
    assert session.backs == 1


@pytest.mark.parametrize('minutes', [1, 2])
def test_expected_video_signin_popup_is_preserved(minutes):
    context, session, spec = setup(lambda s: TASK + (
        label('close', description='关闭弹窗'),
        label('signin', description=f'看视频{minutes}分钟签到'),
    ))
    assert NavigationController(spec).go_task_page(context)
    assert session.taps == session.backs == 0
    assert session.observations == 1


def test_expected_signin_popup_does_not_require_background_title():
    context, session, spec = setup(lambda s: (
        label('close', description='关闭弹窗'), label('entry', description='看视频1分钟签到'),
    ))
    assert NavigationController(spec).go_task_page(context)
    assert session.taps == session.backs == 0


def test_unknown_native_modal_uses_one_back_then_reobserves():
    context, session, spec = setup(lambda s: TASK + (
        (label('dialog', class_name='android.app.Dialog'),) if s.phase == 0 else ()
    ))
    assert NavigationController(spec).go_task_page(context)
    assert session.backs == 1
    assert session.observations == 2


def test_system_shortcut_prompt_is_cancelled_before_returning_to_app():
    context, session, spec = setup(lambda s: TASK)
    original_observe = session.observe
    def observe(request):
        if session.phase == 0:
            session.activity = ActivityInfo('com.huawei.android.launcher', 'RequestPinAppWidgetActivity')
            session.nodes = lambda _: (label('title', '添加到主屏幕'), label('cancel', '取消'))
        else:
            session.activity = ActivityInfo(spec.identity.package_name, 'KwaiRnActivity')
            session.nodes = lambda _: TASK
        return original_observe(request)
    session.observe = observe
    assert NavigationController(spec).go_task_page(context)
    assert session.taps == 1
    assert session.backs == 0


@pytest.mark.parametrize('source', ['native', 'ocr', 'foreign'])
def test_task_restoration_accepts_already_arrived_wallet_without_missing_entry_retries(source):
    context, session, spec = setup(lambda s: (
        (label('wallet', '精选福利'),) if s.phase and source != 'ocr' else ()
    ), spec_factory=baidu_audio_spec, page_ready_timeout_seconds=0)
    spec = replace(spec, navigation=replace(spec.navigation, home_intercepts=(),
                   task_intercepts=(), task_preserve=()))
    original = session.observe
    def observe(request):
        result = original(request)
        if source == 'ocr' and request.include_screenshot:
            return replace(result, observation=replace(result.observation, screenshot=ImageFrame(1, 1, b'123')))
        return result
    session.observe = observe
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=lambda *_: (
        (OcrText('精选福利', Rect(.1, .2, .4, .25), 1, 'test'),) if session.phase else ()
    )))
    def restore(*args, **kwargs):
        session.phase = 1
        if source == 'foreign':
            session.activity = ActivityInfo('other.app', 'Main')
        return True
    with patch.object(NavigationController, 'go_home', side_effect=restore) as home:
        assert NavigationController(spec).go_task_page(context) is (source != 'foreign')
    assert session.taps == session.backs == 0
    if source != 'foreign':
        assert home.call_count == 1
        assert not any(e.event_type == 'navigation.task_entry.retrying' for e in context.events.events)


@pytest.mark.parametrize('persistent', [False, True])
def test_last_home_attempt_rechecks_after_cancelling_shortcut_but_stays_bounded(persistent):
    context, session, spec = setup(lambda s: (
        (label('title', '添加到主屏幕'), label('cancel', '取消'))
        if persistent or s.taps == 0 else (label('home', '明确首页'),)
    ))
    marker = text_target('test home', '明确首页')
    spec = replace(spec, navigation=replace(spec.navigation, home_attempts=1,
                   home_marker=marker, home_page=PageSpec('test.home', spec.identity.package_name, (marker,))))
    assert NavigationController(spec).go_home(context) is not persistent
    assert session.taps == (4 if persistent else 1)
    assert session.observations == (4 if persistent else 2)
    assert session.backs == 0


@pytest.mark.parametrize('foreground', ['app', 'launcher', 'foreign'])
def test_kuaishou_final_header_handles_late_shortcut_before_business_layer(foreground):
    context, session, spec = setup(lambda s: (
        TASK + (label('title', '添加到主屏幕'), label('cancel', '取消'),
                label('signin', description='看视频1分钟签到')) if not s.taps else TASK
    ))
    original = session.observe
    def observe(request):
        session.activity = ActivityInfo(
            spec.identity.package_name if session.taps or foreground == 'app'
            else 'com.huawei.android.launcher' if foreground == 'launcher' else 'other.app', 'Main')
        return original(request)
    session.observe = observe
    with patch.object(NavigationController, 'go_task_page', return_value=True):
        assert KuaishouNavigationController(spec).go_task_page(context) is (foreground != 'foreign')
    assert session.taps == int(foreground != 'foreign')
    assert session.backs == 0


def test_background_signin_does_not_preserve_an_unrelated_modal():
    context, session, spec = setup(lambda s: TASK + (
        label('entry', description='看视频1分钟签到'),
    ) + ((label('overlay', class_name='android.app.Dialog'),) if s.phase == 0 else ()))
    assert NavigationController(spec).go_task_page(context)
    assert session.backs == 1


def test_signin_inside_the_foreground_modal_is_preserved():
    context, session, spec = setup(lambda s: TASK + (
        label('overlay', class_name='android.app.Dialog'),
        replace(label('entry', description='看视频1分钟签到'), parent_id='overlay'),
    ))
    assert NavigationController(spec).go_task_page(context)
    assert session.backs == session.taps == 0


def test_multiple_popup_layers_are_drained_before_accepting_background():
    context, session, spec = setup(lambda s: TASK + (
        (label('close', description='关闭弹窗'),) if s.phase < 3 else ()
    ))
    assert NavigationController(spec).go_task_page(context)
    assert session.taps == 3
    assert session.observations == 4


def test_popup_limit_does_not_return_old_background_success():
    context, session, spec = setup(
        lambda s: TASK + (label('close', description='关闭弹窗'),), task_popup_limit=2,
    )
    result = NavigationController(spec)._dismiss_then_match_task_page(context, spec.navigation.task_page)
    assert not result.matched
    assert session.taps == 2


def test_final_allowed_popup_close_can_succeed_after_fresh_acceptance():
    context, session, spec = setup(lambda s: TASK + (
        (label('close', description='关闭弹窗'),) if s.phase == 0 else ()
    ), task_popup_limit=1)
    assert NavigationController(spec).go_task_page(context)
    assert session.taps == 1
    assert session.observations == 2


def test_signin_completion_layer_is_preserved_until_business_confirmation():
    context, session, spec = setup(lambda s: TASK + (
        label('close', description='关闭弹窗'), label('done', '明日签到可领'),
    ))
    assert NavigationController(spec).go_task_page(context)
    assert session.taps == session.backs == 0


def test_slow_task_contents_wait_without_back_or_unnecessary_screenshot():
    context, session, spec = setup(lambda s: TASK[:1], page_ready_timeout_seconds=4)
    started = context.timing.clock.now()
    session.nodes = lambda s: TASK if (s.clock.now() - started).total_seconds() >= 3 else TASK[:1]
    assert NavigationController(spec).go_task_page(context)
    assert (context.timing.clock.now() - started).total_seconds() == 3
    assert session.taps == session.backs == session.screenshots == 0


def test_failed_final_page_check_is_not_overridden_by_previous_arrival():
    context, session, spec = setup(lambda s: TASK[:1], page_ready_timeout_seconds=0)
    # 已有任务页标题但实际内容没有就绪，外层不能凭旧标题写回成功。
    assert not TaskPagePopupNavigator(NavigationController(spec), ())(context)
    assert session.taps == session.backs == 0


@pytest.mark.parametrize('title', ['瓜分百亿金币', '翻倍任务开启', '连续签到14天得11.4元'])
def test_kuaishou_campaign_is_closed_but_signin_is_preserved(title):
    def nodes(s):
        if s.phase == 0:
            return TASK + (replace(label('title', title), bounds=Rect(.2, .35, .8, .42)),
                           label('signin', '立即签到'))
        return TASK + (label('signin', '立即签到'),)
    context, session, spec = setup(nodes)
    assert NavigationController(spec).go_task_page(context)
    assert session.taps == int(title != '连续签到14天得11.4元')
    assert session.backs == 0


@pytest.mark.parametrize('mode', ['native', 'ocr'])
def test_kuaishou_upper_floating_chest_uses_its_visible_label_and_checks_cooldown(mode):
    def nodes(current):
        if mode == 'ocr':
            return TASK
        if current.taps:
            return TASK + (replace(label('cooldown', '04:59领684'), bounds=Rect(.78, .45, .97, .47)),)
        return TASK + (replace(label('chest', '点击领684'), bounds=Rect(.78, .45, .97, .47)),)
    context, session, spec = setup(nodes)
    original = session.observe
    def observe(request):
        result = original(request)
        if mode != 'ocr':
            return result
        text = '04:59领684' if session.taps else '点击领684'
        return replace(result, observation=replace(result.observation,
            ocr_texts=(OcrText(text, Rect(.78, .45, .97, .47), 1, 'vision'),)))
    with patch.object(session, 'observe', side_effect=observe), patch.object(session, 'tap', wraps=session.tap) as tap:
        result = KuaishouChestRewardTask(spec, NavigationController(spec)).run(context)
    assert result.status is WorkflowStatus.SUCCESS
    assert session.taps == 1
    assert .38 < tap.call_args.args[0].y < .48
    assert sum(e.event_type == 'reward.claim.confirmed' for e in context.events.events) == 1


@pytest.mark.parametrize('word,bounds', [
    ('584金币待领取', Rect(.78, .45, .97, .47)),
    ('点击领684', Rect(.2, .45, .4, .47)),
    ('点击领684', Rect(.78, .55, .97, .57)),
])
def test_kuaishou_upper_chest_does_not_use_watch_amounts_or_other_body_labels(word, bounds):
    context, session, spec = setup(lambda _: ())
    observation = Observation(context.device_id, session.activity,
                              ocr_texts=(OcrText(word, bounds, 1, 'vision'),))
    assert not context.actions.resolve_in(spec.duration_reward.reward_target, observation).found
    assert session.taps == 0


@pytest.mark.parametrize('mode', ['old', 'delayed_choice', 'choice_already_open', 'delayed_receipt', 'missing_receipt'])
def test_kuaishou_chest_selects_direct_reward_and_requires_a_receipt(mode):
    def nodes(session):
        if mode == 'choice_already_open' and session.taps == 0:
            return TASK + (label('choose', '请选择宝箱奖励'),
                           replace(label('direct', '直接领'), bounds=Rect(.15, .64, .4, .7)))
        required_taps = 1 if mode in {'old', 'choice_already_open'} else 2
        if session.taps >= required_taps:
            if mode == 'missing_receipt' or (mode == 'delayed_receipt'
                    and (session.clock.now() - session.action_at).total_seconds() < 3):
                return TASK
            return TASK + (replace(label('cooldown', '00:55领925'), bounds=Rect(.8, .88, .98, .93)),)
        if session.taps == 1:
            if (session.clock.now() - session.action_at).total_seconds() < 3:
                return TASK
            return TASK + (label('choose', '请选择宝箱奖励'),
                           replace(label('direct', '直接领'), bounds=Rect(.15, .64, .4, .7)))
        return TASK + (replace(label('chest', '点击领925'), bounds=Rect(.8, .88, .98, .93)),)
    context, session, spec = setup(nodes)
    outcome = KuaishouChestRewardTask(spec, NavigationController(spec)).run(context)
    assert (outcome.status is WorkflowStatus.SUCCESS) is (mode != 'missing_receipt')
    assert session.taps == (1 if mode in {'old', 'choice_already_open'} else 2)
    assert any(e.event_type == 'reward.claim.confirmed' for e in context.events.events) is (mode != 'missing_receipt')


def test_kuaishou_unresponsive_chest_keeps_judged_frame_without_retapping_or_reading_again():
    context, session, spec = setup(lambda _: TASK + (
        replace(label('chest', '点击领925'), bounds=Rect(.8, .88, .98, .93)),
    ))
    observed = []
    original = session.observe
    def observe(request):
        result = original(request)
        observed.append(result.observation)
        return result
    def capture(*args, **kwargs):
        assert kwargs['observation'] is observed[-1]
        assert len(observed) == session.observations
        return ()
    context.diagnostics.capture = Mock(side_effect=capture)
    session.observe = observe

    result = KuaishouChestRewardTask(spec, NavigationController(spec)).run(context)

    assert result.status is WorkflowStatus.RETRYABLE_FAILURE
    assert session.taps == 1
    context.diagnostics.capture.assert_called_once()
    assert not any(e.event_type == 'reward.claim.confirmed' for e in context.events.events)

    # 流程的“浏览后时段奖励”复用同一任务；未确认时不能再次提交。
    KuaishouChestRewardTask(spec, NavigationController(spec)).run(context)
    assert session.taps == 1
    context.diagnostics.capture.assert_called_once()


def test_kuaishou_chest_late_receipt_confirms_without_replaying_then_allows_new_chest():
    context, session, spec = setup(lambda _: TASK + (
        replace(label('chest', '点击领925'), bounds=Rect(.8, .88, .98, .93)),
    ))
    task = KuaishouChestRewardTask(spec, NavigationController(spec))
    assert task.run(context).status is WorkflowStatus.RETRYABLE_FAILURE
    assert session.taps == 1
    session.nodes = lambda _: TASK + (
        replace(label('cooldown', '00:55领925'), bounds=Rect(.8, .88, .98, .93)),
    )
    assert task.run(context).status is WorkflowStatus.SUCCESS
    assert session.taps == 1
    assert task.run(context).status is WorkflowStatus.SKIPPED
    assert sum(e.event_type == 'reward.claim.confirmed' for e in context.events.events) == 1
    session.nodes = lambda _: TASK + (
        replace(label('chest', '点击领925'), bounds=Rect(.8, .88, .98, .93)),
    )
    assert task.run(context).status is WorkflowStatus.RETRYABLE_FAILURE
    assert session.taps == 2


def test_kuaishou_chest_does_not_repeat_unconfirmed_direct_claim_on_stale_choice():
    context, session, spec = setup(lambda _: TASK + (
        label('choose', '请选择宝箱奖励'),
        replace(label('direct', '直接领'), bounds=Rect(.15, .64, .4, .7)),
    ))
    task = KuaishouChestRewardTask(spec, NavigationController(spec))
    assert task.run(context).status is WorkflowStatus.RETRYABLE_FAILURE
    assert session.taps == 1
    task.run(context)
    assert session.taps == 1
    assert not any(e.event_type == 'reward.claim.confirmed' for e in context.events.events)


@pytest.mark.parametrize('stuck', [False, True])
def test_kuaishou_chest_waits_for_retained_signin_receipt_to_disappear(stuck):
    def nodes(s):
        if s.taps == 0 or (s.taps == 1 and (stuck
                or (s.clock.now() - s.action_at).total_seconds() < 2)):
            return TASK + (
                replace(label('receipt', '明日签到可领'), bounds=Rect(.40, .352, .60, .368)),
                replace(label('behind', '点击领296'), bounds=Rect(.8, .88, .98, .93)),
            )
        text = '00:55领296' if s.taps >= 2 else '点击领296'
        return TASK + (replace(label('chest', text), bounds=Rect(.8, .88, .98, .93)),)
    context, session, spec = setup(nodes)
    check_in_before = context.action_records.read('check_in')
    points = []
    original_tap = session.tap
    def tap(point, duration):
        points.append(point)
        return original_tap(point, duration)
    session.tap = tap

    outcome = KuaishouChestRewardTask(spec, NavigationController(spec)).run(context)

    assert outcome.status is (WorkflowStatus.RETRYABLE_FAILURE if stuck else WorkflowStatus.SUCCESS)
    assert len(points) == (1 if stuck else 2)
    assert points[0] == Point(.929, .195)  # 先关闭签到结果，不能点背后的宝箱。
    assert sum(e.event_type == 'reward.claim.confirmed' for e in context.events.events) == int(not stuck)
    assert context.action_records.read('check_in') == check_in_before  # 不消费或重放签到提交。


def test_kuaishou_signin_receipt_close_matches_actual_canvas_and_preserves_pending_signin():
    from hym.apps.app_specs.kuaishou import _signin_receipt_popup
    context, _, spec = setup(lambda _: ())
    popup = _signin_receipt_popup()
    observation = Observation(context.device_id, ActivityInfo(spec.identity.package_name), ocr_texts=(
        OcrText('明日签到可领', Rect(.402, .352, .602, .368), 1, 'vision'),
        OcrText('×', Rect(.913, .188, .943, .203), .3, 'vision'),
    ))
    assert context.actions.resolve_in(popup.marker, observation).found
    close = context.actions.resolve_in(spec.check_in.close_target, observation)
    assert close.found and close.target.strategy_id == '签到结果关闭局部OCR'
    pending = replace(observation, ocr_texts=(
        OcrText('立即签到', Rect(.4, .7, .6, .74), 1, 'vision'),
    ))
    assert not context.actions.resolve_in(popup.marker, pending).found
    assert popup not in spec.navigation.task_intercepts  # 签到先读取凭据，不能被公共导航抢先关闭。


@pytest.mark.parametrize('text,y,confidence,found', [
    ('京东登录注册', .088, 1, True), ('京东登录注册', .088, .5, False),
    ('京东登录注册', .14, 1, False), ('今日签到可领', .088, 1, False),
])
def test_hema_closes_sdk_login_header_without_tapping_form_or_signin(text, y, confidence, found):
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    observation = Observation(context.device_id, ActivityInfo(spec.identity.package_name, 'com.qq.e.ads.PortraitADActivity'),
        ocr_texts=(OcrText(text, Rect(.38, y - .008, .62, y + .008), confidence, 'vision'),))
    close = NavigationController.find_popup_close_in(context, spec.navigation.home_intercepts, observation)
    assert (close is not None) is found
    if found:
        assert close.target_id == '河马关闭京东广告登录页'
        assert .93 < close.point.x < .95 and .08 < close.point.y < .10
        assert any(p.close_target.target_id == close.target_id for p in spec.navigation.task_intercepts)
    assert session.taps == session.backs == session.observations == 0


@pytest.mark.parametrize('text,y,found', [
    ('查看商品详情＞', .675, True), ('查看商品详情', .675, True),
    ('立即签到', .675, False), ('查看商品详情', .85, False), ('查看商品详情＞', .55, False),
])
def test_kuaishou_product_promotion_targets_close_and_preserves_business_panels(text, y, found):
    from hym.core.models import ImageMatch
    context, session, spec = setup(lambda _: ())
    observation = Observation(context.device_id, session.activity, ocr_texts=(
        OcrText(text, Rect(.336, y - .012, .661, y + .012), .5, 'vision'),
    ), image_matches=(ImageMatch('kuaishou/product_card_close_bkl.png', Rect(.86, .30, .89, .33), .99, 'opencv'),))
    close = NavigationController.find_popup_close_in(context, spec.navigation.home_intercepts, observation)
    assert (close is not None) is found
    if found:
        assert close.target_id == '快手关闭商品详情推广'
        assert .86 < close.point.x < .89 and .30 < close.point.y < .33
        marker = spec.navigation.home_intercepts[0].marker
        assert marker in spec.navigation.home_page.forbidden_markers
        assert spec.navigation.home_intercepts[0] in spec.navigation.task_intercepts
        assert spec.navigation.home_intercepts[0] in spec.navigation.launch_intercepts
    assert session.taps == session.backs == session.observations == 0


def test_kuaishou_product_title_without_visible_close_does_not_use_a_coordinate_guess():
    context, session, spec = setup(lambda _: ())
    observation = Observation(context.device_id, session.activity, ocr_texts=(
        OcrText('查看商品详情', Rect(.336, .66, .661, .69), 1, 'vision'),
    ))
    assert NavigationController.find_popup_close_in(context, spec.navigation.home_intercepts, observation) is None
    assert session.taps == session.backs == session.observations == 0


def test_kuaishou_download_upsell_can_be_closed_without_accepting_the_extra_reward():
    context, _, spec = setup(lambda _: ())
    observation = Observation('slow-device', ActivityInfo(spec.identity.package_name, 'AwardVideoPlayActivity'),
        ui_nodes=(label('download', '领取额外金币'),), ocr_texts=(
            OcrText('本次有额外4500金币', Rect(.18, .44, .8, .48), 1, 'test'),
            OcrText('×', Rect(.79, .36, .83, .39), .3, 'test'),
            OcrText('已成功领取13金币', Rect(.1, .08, .5, .11), 1, 'test'),
        ))
    ad = spec.ad
    assert any(context.actions.resolve_in(t, observation).found for t in ad.exit_prompt_markers)
    assert any(context.actions.resolve_in(t, observation).found for t in ad.exit_prompt_close_targets)
    assert any(context.actions.resolve_in(t, observation).found for t in ad.completion_markers)
    assert not any(context.actions.resolve_in(t, observation).found for t in ad.exit_prompt_continue_targets)


@pytest.mark.parametrize('receipt_after_close', [False, True])
def test_kuaishou_chest_recovers_one_late_promotion_and_checks_receipt_before_replay(receipt_after_close):
    def nodes(s):
        if s.phase == 1:
            return TASK + (replace(label('promotion', '翻倍任务开启'), bounds=Rect(.2, .36, .8, .40)),)
        if s.phase >= (2 if receipt_after_close else 3):
            return TASK + (replace(label('cooldown', '00:55领69'), bounds=Rect(.8, .88, .98, .93)),)
        return TASK + (replace(label('chest', '点击领69'), bounds=Rect(.8, .88, .98, .93)),)
    context, session, spec = setup(nodes)

    outcome = KuaishouChestRewardTask(spec, NavigationController(spec)).run(context)

    assert outcome.status is WorkflowStatus.SUCCESS
    assert session.taps == (2 if receipt_after_close else 3)  # 一次关闭，最多补点一次。
    assert sum(e.event_type == 'reward.claim.confirmed' for e in context.events.events) == 1


def test_kuaishou_existing_chest_cooldown_is_not_counted_as_another_claim():
    context, session, spec = setup(lambda _: TASK + (
        replace(label('cooldown', '00:55领69'), bounds=Rect(.8, .88, .98, .93)),
    ))

    outcome = KuaishouChestRewardTask(spec, NavigationController(spec)).run(context)

    assert outcome.status is WorkflowStatus.SKIPPED
    assert session.taps == 0
    assert not any(e.event_type == 'reward.claim.confirmed' for e in context.events.events)


@pytest.mark.parametrize('after_close', ['ready', 'receipt', 'stuck'])
def test_kuaishou_chest_waits_for_dismissal_before_reading_or_replaying(after_close):
    def nodes(s):
        closing = s.taps == 2 and (after_close == 'stuck'
            or (s.clock.now() - s.action_at).total_seconds() < 2)
        if s.taps == 1 or closing:
            return TASK + (replace(label('promotion', '翻倍任务开启'), bounds=Rect(.2, .36, .8, .40)),)
        if s.taps >= (2 if after_close == 'receipt' else 3):
            return TASK + (replace(label('cooldown', '00:55领69'), bounds=Rect(.8, .88, .98, .93)),)
        return TASK + (replace(label('chest', '点击领69'), bounds=Rect(.8, .88, .98, .93)),)
    context, session, spec = setup(nodes)
    context.diagnostics.capture = Mock(return_value=())

    outcome = KuaishouChestRewardTask(spec, NavigationController(spec)).run(context)

    assert outcome.status is (WorkflowStatus.RETRYABLE_FAILURE if after_close == 'stuck' else WorkflowStatus.SUCCESS)
    assert session.taps == (3 if after_close == 'ready' else 2)
    assert sum(e.event_type == 'reward.claim.confirmed' for e in context.events.events) == int(after_close != 'stuck')
    assert context.diagnostics.capture.call_count == int(after_close == 'stuck')


def test_kuaishou_chest_checks_canvas_overlay_before_accepting_background_cooldown():
    context, session, spec = setup(lambda _: TASK + (
        replace(label('cooldown', '00:55领69'), bounds=Rect(.8, .88, .98, .93)),
    ))
    promotion = OcrText('翻倍任务开启', Rect(.2, .36, .8, .40), 1, 'vision')
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(
        recognize=lambda frame, region: () if session.taps else (promotion,),
    ))
    navigation = NavigationController(spec)
    with patch.object(NavigationController, 'go_task_page', return_value=True), patch.object(
        context.actions, 'with_screenshot', side_effect=lambda observation: replace(
            observation, screenshot=ImageFrame(1, 1, b'123')),
    ):
        outcome = KuaishouChestRewardTask(spec, navigation).run(context)
    assert outcome.status is WorkflowStatus.SKIPPED
    assert session.taps == 1  # 仅关闭推广，不把背后的已有冷却当作新领取。
    assert not any(e.event_type == 'reward.claim.confirmed' for e in context.events.events)


@pytest.mark.parametrize('title', ['今日预约 明日领奖', '今日预约明日领奖', '出今日预约明日领奖.'])
def test_douyin_reservation_is_closed_without_booking_or_submitting_signin(title):
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec)
    observation = Observation(context.device_id, session.activity, ocr_texts=(
        OcrText(title, Rect(.08, .292, .85, .345), .3, 'vision'),
        OcrText('立即预约领金币', Rect(.30, .71, .70, .74), 1, 'vision'),
        OcrText('×', Rect(.472, .796, .532, .824), .3, 'vision'),
    ))
    for popups in (spec.navigation.launch_intercepts, spec.navigation.home_intercepts,
                   spec.navigation.task_intercepts):
        close = NavigationController.find_popup_close_in(context, popups, observation)
        assert close is not None and close.target_id == '抖音关闭预约礼包'
        assert .79 < close.point.y < .83
    state = CheckInTask(spec, lambda _: True)._match_state(
        context, spec.check_in, spec.check_in.stages, observation, committed=False,
    )
    assert state[0] == 'intercept'
    assert all(stage.stage_id != '领取预约礼包' for stage in spec.check_in.stages)
    assert session.taps == 0
    assert context.action_records.read('check_in')['submission_attempts'] == 0


@pytest.mark.parametrize('title', ['恭喜获得团购超值券', '恭喜获碍团购超值券', '连续签到赚大钱'])
def test_douyin_group_coupon_is_dismissed_without_accepting_it_or_closing_signin(title):
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec)
    observation = Observation(context.device_id, session.activity, ocr_texts=(
        OcrText(title, Rect(.10, .17, .92, .22), 1, 'vision'),
        OcrText('立即使用', Rect(.33, .60, .67, .64), 1, 'vision'),
        OcrText('×', Rect(.47, .75, .53, .79), 1, 'vision'),
    ))
    for popups in (spec.navigation.launch_intercepts, spec.navigation.home_intercepts,
                   spec.navigation.task_intercepts):
        close = NavigationController.find_popup_close_in(context, popups, observation)
        if title != '连续签到赚大钱':
            assert close is not None and close.target_id == '抖音关闭团购超值券'
            assert .74 < close.point.y < .80
        else:
            assert close is None
    assert session.taps == session.backs == 0


@pytest.mark.parametrize('cash,confidence,accepted', [('35', 1, False), ('16.35', 1, True),
                                                    ('5.55', .5, False)])
def test_douyin_cash_requires_the_complete_two_decimal_account_amount(cash, confidence, accepted):
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec)
    observation = Observation(context.device_id, session.activity, ocr_texts=(
        OcrText(cash, Rect(.49, .16, .70, .19), confidence, 'vision'),
    ))
    cash_target = next(asset.target for asset in spec.balance.assets if asset.asset_key == 'cash')
    assert context.actions.resolve_in(cash_target, observation).found is accepted
    assert session.observations == session.taps == 0


def test_kuaishou_dismisses_confirmed_chest_receipt_on_task_navigation():
    context, session, spec = setup(lambda s: TASK + ((label('receipt', '开宝箱奖励已到账'),)
                                                    if not s.taps else ()))
    assert NavigationController(spec).go_task_page(context)
    assert session.taps == 1
    assert session.backs == 0
    assert not any(e.event_type == 'reward.claim.confirmed' for e in context.events.events)


def test_kuaishou_chest_receipt_title_crop_excludes_the_treasure_graphic():
    context, session, spec = setup(lambda _: ())
    receipt = OcrText('开宝箱奖励已到账', Rect(.30, .28, .70, .303), 1, 'vision')
    def recognize(frame, region):
        return (receipt,) if region == Rect(.20, .27, .80, .32) else ()
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    observation = Observation(context.device_id, session.activity, screenshot=ImageFrame(1, 1, b'\0\0\0'))
    close = NavigationController.find_popup_close_in(context, spec.navigation.task_intercepts, observation)
    assert close is not None and close.target_id == '快手关闭宝箱已到账结果'
    assert session.taps == session.backs == 0


@pytest.mark.parametrize('receipt', ['04:59后开', '04:52', None])
def test_baidu_free_chest_works_after_uncertain_ad_and_needs_a_receipt(receipt):
    def nodes(s):
        if s.taps:
            return (replace(label('cooldown', receipt), bounds=Rect(.8, .85, .98, .9)),) if receipt else ()
        return (label('choice', '请选择宝箱奖励'),
                replace(label('free', '选25金币'), bounds=Rect(.12, .55, .42, .58)),
                replace(label('ad', '选999金币'), bounds=Rect(.58, .55, .88, .58)))
    context, session, spec = setup(nodes, spec_factory=baidu_lite_spec)
    navigation = Mock(return_value=True)
    with patch('hym.apps.app_specs.baidu_lite.run_optional_ad') as ad:
        outcome = BaiduChestRewardTask(spec, navigation).run(context)
        ad.assert_not_called()
    assert outcome.status is (WorkflowStatus.SUCCESS if receipt else WorkflowStatus.NO_PROGRESS)
    assert session.taps == 1
    navigation.assert_not_called()
    assert sum(e.event_type == 'reward.claim.confirmed' for e in context.events.events) == int(bool(receipt))
    if not receipt:
        session.nodes = nodes
        session.taps = 0  # 下一轮仍有按钮，也不能重放待确认提交。
        BaiduChestRewardTask(spec, navigation).run(context)
        assert session.taps == 0


@pytest.mark.parametrize('receipt_delay', [3, None])
def test_douyin_waits_for_delayed_watch_reward_without_repeating_claim(receipt_delay):
    def nodes(s):
        if s.phase == 0:
            return (replace(label('claim', '立即领取'), bounds=Rect(.7, .28, .9, .34)),)
        if s.phase == 1 and receipt_delay is not None and (s.clock.now() - s.action_at).total_seconds() >= receipt_delay:
            return (label('receipt', '恭喜获得看视频奖励'), label('collect', '开心收下'))
        return ()
    context, session, _ = setup(nodes, spec_factory=douyin_spec)
    outcome = DouyinPendingWatchRewardTask(lambda _: True).run(context)
    assert session.taps == (2 if receipt_delay is not None else 1)
    assert outcome.status is (WorkflowStatus.SUCCESS if receipt_delay is not None else WorkflowStatus.RETRYABLE_FAILURE)
    rewards = [event for event in context.events.events if event.event_type == 'reward.claim.confirmed']
    assert len(rewards) == int(receipt_delay is not None)


def test_douyin_watch_receipt_uses_title_crop_when_vision_confuses_the_large_panel():
    def nodes(s):
        if s.phase == 0:
            return (replace(label('claim', '立即领取'), bounds=Rect(.7, .28, .9, .34)),)
        return (replace(label('collect', '开心收下'), bounds=Rect(.3, .64, .7, .68)),)
    context, session, _ = setup(nodes, spec_factory=douyin_spec)
    observe = session.observe
    def with_image(request):
        result = observe(request)
        return replace(result, observation=replace(
            result.observation, screenshot=ImageFrame(1, 1, b'\0\0\0'),
        ))
    session.observe = with_image
    def recognize(frame, region):
        if session.phase != 1:
            return ()
        # 2026-10-22 新设备实图：大区域把标题误认成下方的宣传文案。
        if region == Rect(.18, .32, .82, .39):
            return (OcrText('恭喜获得看视频奖励', Rect(.237, .340, .761, .366), 1, 'vision'),)
        return (OcrText('今日看视频还可再赚17', Rect(.233, .339, .776, .368), 1, 'vision'),)
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))

    outcome = DouyinPendingWatchRewardTask(lambda _: True).run(context)

    assert outcome.status is WorkflowStatus.SUCCESS
    assert session.taps == 2
    assert sum(e.event_type == 'reward.claim.confirmed' for e in context.events.events) == 1


def test_douyin_cash_uses_local_crop_when_wide_ocr_has_low_confidence():
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec)
    def recognize(frame, region):
        # 同一张老设备实图的 13.90，大区域置信度 0.3，局部区域为 1.0。
        confidence = 1 if region == Rect(.47, .15, .73, .20) else .3
        return (OcrText('13.90', Rect(.497, .161, .717, .199), confidence, 'vision'),)
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    observation = Observation(context.device_id, session.activity,
                              screenshot=ImageFrame(1, 1, b'\0\0\0'))
    cash = next(asset.target for asset in spec.balance.assets if asset.asset_key == 'cash')
    previous = replace(cash, locators=tuple(l for l in cash.locators if '局部OCR' not in l.strategy_id))

    assert not context.actions.resolve_in(previous, observation).found
    resolved = context.actions.resolve_in(cash, observation)
    assert resolved.found and resolved.target.evidence == '13.90'
    assert resolved.target.strategy_id == '顶部现金数字局部OCR'


@pytest.mark.parametrize('text,confidence,found', [
    ('5.46', 1, True), ('5.46', .5, False), ('546', 1, False), ('5.4', 1, False),
])
def test_hema_cash_crop_preserves_decimal_and_confidence_requirements(text, confidence, found):
    context, session, spec = setup(lambda _: (), spec_factory=hema_theater_spec)
    def recognize(frame, region):
        if region == Rect(.49, .152, .68, .20):
            return (OcrText(text, Rect(.51, .16, .67, .19), confidence, 'vision'),)
        # 2026-11-01 新机原图：金额和相邻标题、按钮置信度均为 .3。
        return (OcrText('5.46', Rect(.51, .16, .67, .19), .3, 'vision'),)
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    observation = Observation(context.device_id, session.activity, screenshot=ImageFrame(1, 1, b'\0\0\0'))
    cash = next(asset.target for asset in spec.balance.assets if asset.asset_key == 'cash')
    result = context.actions.resolve_in(cash, observation)
    assert result.found is found
    if found:
        assert result.target.evidence == '5.46'
        assert result.target.strategy_id == '现金余额数字局部OCR'
    assert session.taps == session.backs == 0


@pytest.mark.parametrize('text,confidence,found', [('17.63', 1, True), ('17.63', .5, False), ('1763', 1, False)])
def test_douyin_cash_compact_crop_keeps_amount_format_and_confidence_requirements(text, confidence, found):
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec)
    def recognize(frame, region):
        if region == Rect(.49, .16, .71, .195):
            return (OcrText(text, Rect(.4903, .1611, .7069, .1938), confidence, 'vision'),)
        return (OcrText('17.65', Rect(.497, .161, .714, .20), .3, 'vision'),)
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    observation = Observation(context.device_id, session.activity, screenshot=ImageFrame(1, 1, b'\0\0\0'))
    cash = next(asset.target for asset in spec.balance.assets if asset.asset_key == 'cash')
    result = context.actions.resolve_in(cash, observation)
    assert result.found == found
    if found:
        assert result.target.evidence == '17.63'
    assert session.taps == session.backs == 0


@pytest.mark.parametrize('text,confidence,found', [
    ('5.96', 1, True), ('6.01', 1, True), ('6.01', .5, False),
    ('5.96', .5, False), ('596', 1, False), ('5.9', 1, False),
])
def test_douyin_lower_account_amount_keeps_decimal_and_confidence_requirements(text, confidence, found):
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec)
    def recognize(frame, region):
        if region == Rect(.48, .17, .69, .215):
            return (OcrText(text, Rect(.483, .178, .669, .210), confidence, 'vision'),)
        # 新机原图：宽区域完整金额置信度仅 .5，旧局部区域截断金额。
        if region == Rect(.42, .14, .72, .21):
            return (OcrText('5.96', Rect(.497, .178, .669, .210), .5, 'vision'),)
        return ()
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    observation = Observation(context.device_id, session.activity, screenshot=ImageFrame(1, 1, b'\0\0\0'))
    cash = next(asset.target for asset in spec.balance.assets if asset.asset_key == 'cash')

    result = context.actions.resolve_in(cash, observation)

    assert result.found is found
    if found:
        assert result.target.evidence == text
        assert result.target.strategy_id == '下移账户现金数字局部OCR'
    assert session.observations == session.taps == session.backs == 0


@pytest.mark.parametrize('text,confidence,bounds,found', [
    ('6.16', 1., Rect(.498, .178, .669, .211), True),
    ('6.16', .5, Rect(.498, .178, .669, .211), False),
    ('616', 1., Rect(.498, .178, .669, .211), False),
    ('6.1', 1., Rect(.498, .178, .669, .211), False),
    ('6.16', 1., Rect(.498, .60, .669, .64), False),
])
def test_douyin_cash_narrow_fallback_rejects_weak_partial_and_task_amounts(text, confidence, bounds, found):
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec)
    def recognize(frame, region):
        if region == Rect(.47, .17, .68, .212):
            return (OcrText(text, bounds, confidence, 'vision'),)
        return (OcrText('6.16', Rect(.498, .178, .669, .211), .3, 'vision'),)
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    observation = Observation(context.device_id, session.activity, screenshot=ImageFrame(1, 1, b'\0\0\0'))
    cash = next(asset.target for asset in spec.balance.assets if asset.asset_key == 'cash')
    result = context.actions.resolve_in(cash, observation)
    assert result.found is found
    if found:
        assert result.target.evidence == '6.16'
        assert result.target.strategy_id == '下移现金数字窄边备用OCR'
    assert session.observations == session.taps == session.backs == 0


@pytest.mark.parametrize('close_to_home', [False, True])
def test_lite_closes_episode_picker_before_back_to_task_source(close_to_home):
    home_phase = 1 if close_to_home else 2
    context, session, spec = setup(lambda s: (
        (replace(label('home', '百度'), bounds=Rect(.06, .95, .16, .99)),) if s.phase >= home_phase else ()
    ), spec_factory=baidu_lite_spec)
    original = session.observe

    def observe(request):
        session.activity = ActivityInfo(spec.identity.package_name,
            'MainActivity' if session.phase >= home_phase else 'CollectionFlowActivity')
        result = original(request)
        texts = (
            OcrText('简介', Rect(.04, .42, .12, .44), 1, 'vision'),
            OcrText('选集', Rect(.17, .42, .26, .44), 1, 'vision'),
        ) if session.phase == 0 and request.include_screenshot else ()
        return replace(result, observation=replace(result.observation, ocr_texts=texts))

    session.observe = observe
    show_native_labels_on_screen(context, session)
    with patch.object(session, 'tap', wraps=session.tap) as tap:
        reached = BaiduLiteNavigationController(spec).go_home(context)

    assert reached
    assert session.taps == 1
    assert session.backs == int(not close_to_home)
    assert tap.call_args.args[0] == Point(.95, .32)


def test_lite_closes_episode_picker_that_appears_after_task_entry_click():
    def nodes(current):
        if current.phase >= 2:
            return (label('task', '金币收益'),)
        return ()
    context, session, spec = setup(nodes, spec_factory=baidu_lite_spec)
    context.actions.locator = HybridLocator(context.random,
        ocr_engine=SimpleNamespace(recognize=lambda *args: ()))
    original = session.observe
    def observe(request):
        session.activity = ActivityInfo(spec.identity.package_name,
            'CollectionFlowActivity' if session.phase == 1 else 'MainActivity')
        result = original(request)
        texts = ((OcrText('简介', Rect(.04, .42, .12, .44), 1, 'vision'),
                  OcrText('选集', Rect(.17, .42, .26, .44), 1, 'vision'))
                 if session.phase == 1 else
                 (OcrText('百度', Rect(.06, .95, .16, .99), 1, 'vision'),
                  OcrText('任务', Rect(.45, .97, .55, .99), 1, 'vision')))
        return replace(result, observation=replace(result.observation,
            ocr_texts=texts if request.include_screenshot else ()))
    session.observe = observe
    navigator = BaiduLiteNavigationController(spec)
    def swallowed_back(key):
        session.backs += 1
        return ActionResult.success('press')
    with patch.object(session, 'press', side_effect=swallowed_back), patch.object(
        navigator.__class__, 'hard_restart_app', side_effect=AssertionError('可关闭面板不应重启'),
    ):
        assert navigator.go_task_page(context)
    assert session.taps == 2
    assert session.backs == 0
    assert sum(e.event_type == 'navigation.popup.dismissed' and '关闭选集面板' in e.message
               for e in context.events.events) == 1


@pytest.mark.parametrize('scene', ['player_footer', 'missing_intro', 'foreign', 'activity_changed'])
def test_lite_episode_picker_close_requires_owned_activity_and_both_visible_tabs(scene):
    context, session, spec = setup(lambda _: (), spec_factory=baidu_lite_spec)
    package = 'other.app' if scene == 'foreign' else spec.identity.package_name
    current = Observation(context.device_id, ActivityInfo(package, 'CollectionFlowActivity'))
    texts = (OcrText('选集', Rect(.17, .42, .26, .44), 1, 'vision'),)
    if scene != 'missing_intro':
        texts += (OcrText('简介', Rect(.04, .42, .12, .44), 1, 'vision'),)
    if scene == 'player_footer':
        texts = tuple(replace(text, bounds=Rect(.2, .94, .3, .97)) for text in texts)
    visual = replace(current, ocr_texts=texts)
    if scene == 'activity_changed':
        visual = replace(visual, activity=ActivityInfo(spec.identity.package_name, 'MainActivity'))
    context.actions.with_screenshot = Mock(return_value=visual)

    assert not BaiduLiteNavigationController(spec)._dismiss_episode_picker(context, current)
    assert session.taps == session.backs == 0
    if scene == 'foreign':
        context.actions.with_screenshot.assert_not_called()


def test_douyin_balance_returns_to_account_card_before_reading_scrolled_task_numbers():
    def nodes(s):
        if not s.taps:
            return (
                replace(label('top', '返回顶部'), bounds=Rect(.8, .04, .95, .08)),
                replace(label('date', '距10月29日签：'), bounds=Rect(.08, .16, .35, .20)),
                replace(label('days', '结束还剩7天'), bounds=Rect(.45, .16, .70, .20)),
            )
        return (
            replace(label('header', '现金收益'), bounds=Rect(.48, .13, .65, .145)),
            replace(label('coin', '83'), bounds=Rect(.12, .16, .30, .20)),
            replace(label('cash', '14.23'), bounds=Rect(.48, .16, .70, .20)),
        )
    context, session, spec = setup(nodes, spec_factory=douyin_spec)
    navigator = DouyinBalancePageNavigator(lambda _: True)
    observe_for = context.actions.observe_for
    context.actions.observe_for = lambda *args, **kwargs: replace(
        observe_for(*args, **kwargs), screenshot=ImageFrame(1, 1, b'\0\0\0'),
    )

    result = BalanceTask(spec, navigator).run(context)

    assert result.status is WorkflowStatus.SUCCESS
    assert session.taps == 1
    records = [e for e in context.events.events if e.event_type == 'reward.balance.recorded']
    assert [v['amount_minor'] for v in records[0].data['balances']] == [83, 1423]


def test_douyin_balance_clears_a_coupon_that_arrives_after_task_navigation():
    from hym.apps.app_specs.douyin import DouyinTaskPageNavigator
    context, session, spec = setup(lambda s: (() if not s.taps else (
        replace(label('header', '现金收益'), bounds=Rect(.48, .13, .65, .145)),
        replace(label('coin', '99'), bounds=Rect(.12, .16, .30, .20)),
        replace(label('cash', '19.42'), bounds=Rect(.48, .16, .70, .20)),
    )), spec_factory=douyin_spec)
    observe = session.observe
    def visual(request):
        result = observe(request)
        return replace(result, observation=replace(result.observation,
            screenshot=ImageFrame(1, 1, b'\0\0\0'),
            ocr_texts=() if session.taps else (
                OcrText('团购超值券', Rect(.54, .264, .76, .287), 1., 'test'),
                OcrText('X', Rect(.475, .821, .528, .843), .3, 'test'),
            )))
    session.observe = visual
    task_page = DouyinTaskPageNavigator(spec, SimpleNamespace(go_task_page=lambda _: True))

    result = BalanceTask(spec, DouyinBalancePageNavigator(task_page)).run(context)

    assert result.status is WorkflowStatus.SUCCESS
    assert session.taps == 1 and session.backs == 0
    assert .82 < context.recent_input_actions[0]['point']['y'] < .845
    records = [e for e in context.events.events if e.event_type == 'reward.balance.recorded']
    assert [v['amount_minor'] for v in records[0].data['balances']] == [99, 1942]
    assert any(e.event_type == 'navigation.popup.dismissed' for e in context.events.events)


@pytest.mark.parametrize('scene', ['signin', 'no_close', 'foreign', 'persistent', 'clear'])
def test_douyin_top_restore_preserves_signin_and_bounds_late_popup_recovery(scene):
    from hym.apps.app_specs.douyin import _restore_task_list_top
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec)
    observe = session.observe
    def visual(request):
        result = observe(request)
        texts = [OcrText('返回顶部', Rect(.80, .04, .95, .08), 1., 'test')]
        if scene == 'signin':
            texts.append(OcrText('连续签到赚大钱', Rect(.20, .31, .75, .36), 1., 'test'))
        elif scene != 'clear':
            texts.append(OcrText('团购超值券', Rect(.54, .264, .76, .287), 1., 'test'))
            if scene != 'no_close':
                texts.append(OcrText('X', Rect(.475, .821, .528, .843), .3, 'test'))
        return replace(result, observation=replace(result.observation, ocr_texts=tuple(texts),
            activity=ActivityInfo('other.app') if scene == 'foreign' else session.activity))
    session.observe = visual

    _restore_task_list_top(context, spec)

    assert session.taps == (3 if scene == 'persistent' else 1 if scene == 'clear' else 0)
    assert session.observations == (3 if scene == 'persistent' else 1)
    assert session.backs == 0
    assert context.daily_action_status('check_in') is DailyActionStatus.NOT_STARTED


def test_douyin_fresh_claim_button_corrects_yesterday_cached_tomorrow_label_without_replaying_submission():
    def nodes(s):
        if s.phase == 0:
            return (replace(label('entry', '去签到'), bounds=Rect(.75, .55, .95, .59)),)
        if s.phase == 1:
            return (
                replace(label('title', '新人签到 领大额金币'), bounds=Rect(.25, .27, .75, .31)),
                replace(label('claim', '立即签到+14900金币'), bounds=Rect(.25, .64, .75, .69)),
            )
        return ()
    context, session, spec = setup(nodes, spec_factory=douyin_spec)
    observe = session.observe
    def with_ocr(request):
        result = observe(request)
        evidence = (
            (OcrText('新人签到领金币', Rect(.12, .54, .54, .58), 1, 'vision'),) if session.phase == 0 else
            (OcrText('明日签到+2900金币', Rect(.25, .26, .75, .30), 1, 'vision'),) if session.phase >= 2 else ()
        )
        return replace(result, observation=replace(result.observation, ocr_texts=evidence))
    session.observe = with_ocr
    context.mark_daily('check_in', True)
    context.mark_daily_action('check_in', DailyActionStatus.CONFIRMED,
                              evidence='明天领', evidence_target_id='抖音签到成功')

    result = CheckInTask(spec, lambda _: True).run(context)

    assert result.status is WorkflowStatus.SUCCESS
    assert session.taps == 2  # 打开面板、提交，昨日缓存没有实际提交次数。
    record = context.action_records.read('check_in')
    assert record['submission_attempts'] == 1 and record['correction_attempts'] == 0
    assert record['status'] == DailyActionStatus.CONFIRMED.value


@pytest.mark.parametrize('asset,text,bounds', [
    ('coin', '距10月29日签：', Rect(.08, .16, .35, .20)),
    ('cash', '吉束还剩7天', Rect(.45, .16, .70, .20)),
])
def test_douyin_balance_rejects_date_and_remaining_days_in_numeric_regions(asset, text, bounds):
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec)
    observation = Observation(context.device_id, session.activity,
                              ocr_texts=(OcrText(text, bounds, 1, 'vision'),))
    goal = next(item.target for item in spec.balance.assets if item.asset_key == asset)

    assert not context.actions.resolve_in(goal, observation).found
    assert not context.actions.resolve_in(spec.balance.page_marker, observation).found


@pytest.mark.parametrize('factory', [baidu_lite_spec, baidu_audio_spec])
def test_baidu_balance_rejects_promotional_amounts_after_account_card_scrolls_away(factory):
    context, session, spec = setup(lambda _: (), spec_factory=factory)
    bad = Observation(context.device_id, session.activity, ocr_texts=(
        OcrText('看满20分钟，最高得', Rect(.04, .14, .36, .16), 1, 'vision'),
        OcrText('43200金币', Rect(.39, .13, .65, .15), 1, 'vision'),
    ))
    assert not context.actions.resolve_in(spec.balance.page_marker, bad).found
    for asset in spec.balance.assets:
        assert not context.actions.resolve_in(asset.target, bad).found
    good = replace(bad, ocr_texts=(
        OcrText('现金收益(元)', Rect(.4, .08, .65, .10), 1, 'vision'),
        OcrText('2583', Rect(.04, .12, .30, .15), 1, 'vision'),
        OcrText('30.8', Rect(.4, .12, .62, .15), 1, 'vision'),
    ))
    assert context.actions.resolve_in(spec.balance.page_marker, good).found
    assert all(context.actions.resolve_in(asset.target, good).found for asset in spec.balance.assets)


def test_fanqie_balance_header_remains_recognizable_behind_expected_signin_panel():
    context, session, spec = setup(lambda _: (), spec_factory=fanqie_novel_spec)
    def recognize(frame, region):
        if region == Rect(.36, .12, .62, .16):
            return (OcrText('现金收益（元）＞', Rect(.380, .133, .583, .148), .5, 'vision'),)
        return ()  # 当天带签到面板的全屏 OCR 未返回账户卡片标题。
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(recognize=recognize))
    observation = Observation(context.device_id, session.activity,
                              screenshot=ImageFrame(1, 1, b'\0\0\0'))
    marker = spec.balance.page_marker
    previous = replace(marker, locators=tuple(l for l in marker.locators if '局部OCR' not in l.strategy_id))

    assert not context.actions.resolve_in(previous, observation).found
    resolved = context.actions.resolve_in(marker, observation)
    assert resolved.found and resolved.target.strategy_id == '现金收益标题局部OCR'
    assert session.taps == session.backs == 0


@pytest.mark.parametrize('popup_present', [True, False])
def test_popup_rules_use_one_navigation_and_verify_after_closing_a_layer(popup_present):
    context, session, spec = setup(lambda s: (
        TASK + ((label('modal', '遮挡活动'), label('close', '关闭活动'))
        if popup_present and s.phase == 0 else ())
    ))
    navigation = NavigationController(spec)
    popup = PopupDismissSpec(marker=text_target('遮挡', '遮挡活动'),
                             close_target=text_target('取消活动', '关闭活动'))

    with patch.object(NavigationController, '_go_task_page', autospec=True,
                      side_effect=NavigationController._go_task_page) as enter:
        assert TaskPagePopupNavigator(navigation, (popup,))(context)
    assert enter.call_count == 1
    assert session.taps == int(popup_present)
    assert session.backs == 0


def test_arrived_but_loading_task_page_is_not_reentered():
    context, session, spec = setup(lambda s: (
        (replace(label('home', '首页'), bounds=Rect(.0, .9, .2, 1)),)
        if s.phase == 0 else TASK[:1]
    ), page_ready_timeout_seconds=2)
    # The entry leads to the right page, whose contents never finish loading.
    navigation = NavigationController(spec)
    with patch.object(NavigationController, 'go_home', return_value=True):
        assert not navigation.go_task_page(context)
    assert session.taps == 1
    assert session.backs == 0
    assert any(event.event_type == 'navigation.task_page.not_ready' for event in context.events.events)


def test_kuaishou_wallet_header_alone_does_not_prove_contents_loaded():
    context, session, spec = setup(lambda _: TASK[:1] + (label('wallet', '我的金币'),),
                                    page_ready_timeout_seconds=2)
    assert not NavigationController(spec).go_task_page(context)
    assert session.taps == session.backs == 0


def test_signin_waits_for_late_entry_and_result_without_duplicate_click():
    context, session, spec = setup(lambda s: (), check_in_state_timeout_seconds=4)
    started = context.timing.clock.now()

    def nodes(s):
        if s.phase == 0:
            return (label('claim', '立即签到'),) if (s.clock.now() - started).total_seconds() >= 2 else ()
        if (s.clock.now() - s.action_at).total_seconds() >= 2:
            return (label('done', '签到成功'),)
        return ()

    session.nodes = nodes
    checkin = replace(spec.check_in, stages=(replace(spec.check_in.stages[0], wait_seconds=0),),
                      post_ad_target=None, close_target=None)
    spec = replace(spec, check_in=checkin)
    outcome = CheckInTask(spec, lambda _: True).run(context)
    assert outcome.status.value == 'success'
    assert session.taps == 1
    assert context.daily_action_status('check_in') is DailyActionStatus.CONFIRMED
    assert 4 <= (context.timing.clock.now() - started).total_seconds() < 5
    evidence = context.daily_value('action:check_in')['details']
    assert evidence['evidence'] == '签到成功'


def test_unfinished_signin_blocks_success_from_background():
    context, session, spec = setup(lambda s: (
        label('calendar', '查看日历'), label('done', '明日签到可领'),
        label('entry', description='看视频1分钟签到'), label('zero', '已连签0/14天'),
    ))
    observation = context.actions.observe_for(spec.check_in.not_done_targets, include_screenshot=False)
    result = CheckInTask(spec, lambda _: True)._match_state(
        context, spec.check_in, (), observation, committed=True,
    )
    assert result is None
    assert context.daily_value('check_in') is None


def test_cached_success_is_corrected_only_when_page_proves_unfinished():
    context, session, spec = setup(lambda s: (label('claim', '立即签到'),), check_in_state_timeout_seconds=2)
    context.mark_daily('check_in', True)
    context.mark_daily_action('check_in', DailyActionStatus.CONFIRMED)
    session.nodes = lambda s: (label('done', '签到成功'),) if s.phase else (label('claim', '立即签到'),)
    spec = replace(spec, check_in=replace(spec.check_in, post_ad_target=None, close_target=None))
    assert CheckInTask(spec, lambda _: True).run(context).status.value == 'success'
    assert session.taps == 1
    assert context.daily_value('action:check_in')['details']['evidence'] == '签到成功'


def test_verified_completion_does_not_wait_for_a_disappeared_result_popup():
    context, session, spec = setup(lambda s: TASK, check_in_state_timeout_seconds=25)
    context.mark_daily('check_in', True)
    context.mark_daily_action('check_in', DailyActionStatus.CONFIRMED,
                              evidence_target_id='快手签到成功', evidence='明日签到可领')
    started = session.clock.now()
    assert CheckInTask(spec, lambda _: True).run(context).status.value == 'already_done'
    assert session.clock.now() == started
    assert session.taps == session.backs == 0


def test_wait_for_any_uses_one_observation_and_no_wait_for_ready_candidates():
    context, session, spec = setup(lambda s: (label('done', '签到成功'),))
    started = session.clock.now()
    result = context.actions.wait_for_any((*spec.check_in.not_done_targets, *spec.check_in.success_targets), timeout=25)
    assert result[0].target_id == '快手签到成功'
    assert session.observations == 1
    assert session.screenshots == 0
    assert session.clock.now() == started


@pytest.mark.parametrize('options, delay, read_seconds', [
    ({'page_ready_timeout_seconds': 5}, 3, 0),
    # 真机首帧读取耗时 8 秒、播放器更晚出现，不能沿用 6 秒默认值提前退出。
    ({'ad_entry_timeout_seconds': 25}, 10, 8),
])
def test_ad_entry_waits_for_delayed_player_before_starting_reward_wait(options, delay, read_seconds):
    from hym.apps.specs import AdSpec
    from hym.apps.app_specs.common import text_target
    context, session, _ = setup(lambda _: (), **options)
    started = session.clock.now()
    original_observe = session.observe
    def slow_observe(request):
        session.clock.sleep(read_seconds)
        return original_observe(request)
    session.observe = slow_observe
    wait_started = []
    original_emit = context.emit
    def emit(event_type, *args, **kwargs):
        if event_type == 'ad.wait.started':
            wait_started.append((session.clock.now() - started).total_seconds())
        return original_emit(event_type, *args, **kwargs)
    context.emit = emit
    session.nodes = lambda s: (
        () if (s.clock.now() - started).total_seconds() < delay else
        (label('ad', '广告倒计时'),) if s.phase == 0 else (label('done', '任务中心'),)
    )
    ad = AdSpec(start_markers=(text_target('广告播放', '广告倒计时'),),
                exit_targets=(text_target('已退出', '任务中心'),),
                continue_targets=(), next_sequences=(), close_targets=(), final_close_targets=(),
                exit_after_wait_with_back=True, completion_wait_seconds=1)
    outcome = AdStateMachine().run(context, ad)
    assert outcome.status is WorkflowStatus.PARTIAL
    assert outcome.outputs['completion_verified'] is False
    assert len(wait_started) == 1
    # 使用同一个模拟时钟核对入场等待；事件默认时间戳来自真实时钟。
    assert delay <= wait_started[0] <= 25


def test_ad_entry_timeout_preserves_last_judged_frame_without_another_device_read():
    context, session, _ = setup(lambda _: (), ad_entry_timeout_seconds=2)
    original = session.observe
    observed = []

    def observe(request):
        result = original(request)
        observed.append(result.observation)
        return result

    session.observe = observe
    saved = object()
    counts_at_capture = []

    def capture(name, *, observation):
        counts_at_capture.append(session.observations)
        assert observation is observed[-1]
        return (saved,)

    context.diagnostics.capture = capture
    ad = AdSpec(start_markers=(text_target('广告播放', '广告倒计时'),),
                exit_targets=(), continue_targets=(), next_sequences=(),
                close_targets=(), final_close_targets=())

    outcome = AdStateMachine().run(context, ad)

    assert outcome.status is WorkflowStatus.RETRYABLE_FAILURE
    assert outcome.artifacts == (saved,)
    assert counts_at_capture == [session.observations]
    assert len(observed) > 1
    assert outcome.outputs['observation_id'] == observed[-1].observation_id
    event = next(e for e in context.events.events if e.event_type == 'ad.entry.unconfirmed')
    assert event.artifacts == outcome.artifacts
    assert event.data['observation_id'] == observed[-1].observation_id
    assert session.taps == session.backs == 0


def test_ad_entry_timeout_without_observation_does_not_trigger_fresh_capture():
    context, session, _ = setup(lambda _: ())
    context.actions.wait_until = Mock(return_value=None)
    context.diagnostics.capture = Mock()
    ad = AdSpec(start_markers=(text_target('广告播放', '广告倒计时'),),
                exit_targets=(), continue_targets=(), next_sequences=(),
                close_targets=(), final_close_targets=())

    outcome = AdStateMachine().run(context, ad)

    assert outcome.status is WorkflowStatus.RETRYABLE_FAILURE
    assert outcome.outputs['observation_id'] is None
    assert outcome.artifacts == ()
    context.diagnostics.capture.assert_not_called()
    assert session.observations == session.taps == session.backs == 0


def test_wait_timeout_is_bounded_and_visual_fallback_is_throttled():
    context, session, spec = setup(lambda s: ())
    context.actions = ActionController(context, HybridLocator(
        context.random, ocr_engine=SimpleNamespace(recognize=lambda *args: ()),
    ))
    started = session.clock.now()
    assert context.actions.wait_for_any(spec.check_in.not_done_targets, timeout=5) is None
    assert (session.clock.now() - started).total_seconds() == 5
    # 在 0、3 秒补图，到期不再启动设备读取。
    assert session.screenshots == 2  # 到期后不再追加一轮视觉采集。
    assert sum(request.include_ui_tree for request in session.requests) == 5


def test_known_interference_is_closed_even_when_signin_is_visible_behind_it():
    context, session, spec = setup(lambda s: TASK + (label('entry', description='看视频1分钟签到'),) + (
        (label('location', '开启位置服务'), label('later', '暂不开启')) if s.phase == 0 else ()
    ))
    # Use an explicit popup declaration to exercise priority independently of App wording.
    from hym.apps.specs import PopupDismissSpec
    from hym.apps.app_specs.common import text_target
    popup = PopupDismissSpec(marker=text_target('位置干扰', '开启位置服务'),
                             close_target=text_target('稍后关闭', '暂不开启'))
    spec = replace(spec, navigation=replace(spec.navigation, task_intercepts=(popup,)))
    assert NavigationController(spec).go_task_page(context)
    assert session.taps == 1
    assert session.backs == 0


@pytest.mark.parametrize('title', ['朋友推荐', '可能认识的人'])
def test_kuaishou_closes_friend_recommendation_without_following_anyone(title):
    def nodes(s):
        if not s.taps:
            return TASK + (label('popup', title), label('follow', '关注'), label('contacts', '查看'))
        return TASK
    context, session, spec = setup(nodes)
    popup = next(p for p in spec.navigation.task_intercepts
                 if p.marker.target_id == '快手朋友推荐弹窗')
    observation = context.actions.observe_for((popup.marker, popup.close_target), include_screenshot=False)

    result = NavigationController.dismiss_popup_in(context, (popup,), observation)

    assert (result is not None) is (title == '朋友推荐')
    assert session.taps == (1 if title == '朋友推荐' else 0)
    assert session.backs == 0
    assert context.action_records.read('check_in')['submission_attempts'] == 0


def test_video_checks_canvas_popup_before_counting_background_feed_and_reuses_frame():
    context, session, spec = setup(lambda _: (), content_count_min=2, content_count_max=2)
    session.activity = ActivityInfo(spec.identity.package_name, 'HomeActivity')
    frame = ImageFrame(1, 1, b'\0\0\0', 'BGR')
    original = session.observe

    def observe(request):
        result = original(request)
        if request.include_screenshot:
            return replace(result, observation=replace(result.observation, screenshot=frame))
        return result

    def recognize(image, region):
        if not session.taps and region == Rect(.25, .15, .75, .30):
            return (OcrText('朋友推荐', Rect(.39, .20, .61, .23), 1, 'vision'),)
        return ()

    session.observe = observe
    context.actions = ActionController(context, HybridLocator(
        context.random, ocr_engine=SimpleNamespace(recognize=recognize),
    ))
    with patch.object(NavigationController, 'go_home', return_value=True):
        result = VideoContentTask(spec.identity, spec.video, NavigationController(spec)).run(context)

    assert result.outputs['viewed'] == 1
    assert session.taps == 1
    assert session.backs == 0
    assert session.screenshots == 2


@pytest.mark.parametrize('duration,required_seconds', [(70, 60), (230, 120)])
def test_video_signin_uses_remaining_countdown_instead_of_fixed_sleep(duration, required_seconds):
    context, session, spec = setup(lambda s: ())
    started = session.clock.now()
    feed = replace(label('feed'), resource_id='com.kuaishou.nebula:id/follow_avatar_view')

    def nodes(s):
        elapsed = (s.clock.now() - started).total_seconds()
        timer = replace(label('timer', '00:00' if elapsed >= duration else '02:00'),
                        bounds=Rect(.80, .48, .96, .53))
        return feed, timer

    session.nodes = nodes
    assert KuaishouCheckInTask(spec, lambda _: True)._watch_signin_video(
        context, spec.check_in, required_seconds=required_seconds,
    )
    assert (session.clock.now() - started).total_seconds() >= duration
    assert context.daily_value('check_in') is None
    assert session.screenshots == 0


@pytest.mark.parametrize('entry_kind', ['text', 'description'])
def test_signin_search_preserves_visible_video_prerequisite(entry_kind):
    def nodes(s):
        entry = label('entry', **{entry_kind: '看视频1分钟签到'})
        return TASK + ((entry,) if not s.swipe_gestures else ())

    context, session, spec = setup(nodes)

    assert KuaishouCheckInTask(spec, lambda _: True)._find_check_in_row(context, spec.check_in)
    assert session.swipe_gestures == []
    assert session.taps == 0
    assert context.action_records.read('check_in')['submission_attempts'] == 0


def test_two_minute_signin_honors_explicit_watch_timeout_without_confirming():
    context, session, spec = setup(lambda s: (), check_in_video_timeout_seconds=20)
    feed = replace(label('feed'), resource_id='com.kuaishou.nebula:id/follow_avatar_view')
    session.nodes = lambda s: (feed, replace(label('timer', '01:50'), bounds=Rect(.80, .48, .96, .53)))
    started = session.clock.now()
    assert not KuaishouCheckInTask(spec, lambda _: True)._watch_signin_video(
        context, spec.check_in, required_seconds=120,
    )
    assert (session.clock.now() - started).total_seconds() == 20
    assert context.daily_value('check_in') is None
    assert context.action_records.read('check_in')['submission_attempts'] == 0


@pytest.mark.parametrize('failed_reads,timeout,expected_reads,completed,swipes', [
    ({1}, 60, 2, True, 0),
    ({2}, 60, 3, True, 1),
    ({1, 2}, 60, 2, False, 0),
    ({1, 3}, 60, 3, False, 1),
    ({1}, 3, 1, False, 0),
    ({1}, 4, 1, False, 0),
])
def test_kuaishou_signin_rechecks_one_failed_read_without_input_or_extending_deadline(
        failed_reads, timeout, expected_reads, completed, swipes):
    context, session, spec = setup(lambda _: (), check_in_video_timeout_seconds=timeout)
    original = session.observe
    started = session.clock.now()
    reads = 0
    failed_read_inputs = None
    feed = replace(label('feed'), resource_id='com.kuaishou.nebula:id/follow_avatar_view')

    def observe(request):
        nonlocal reads, failed_read_inputs
        reads += 1
        current_inputs = (session.taps, session.backs, len(session.swipe_gestures))
        if reads - 1 in failed_reads:
            assert current_inputs == failed_read_inputs
        if reads in failed_reads:
            failed_read_inputs = current_inputs
            session.clock.sleep(min(3, request.timeout_seconds))
            return ObservationResult(ActionStatus.TIMEOUT, message='activity read timeout')
        timer = '00:00' if reads == expected_reads and completed else '00:10'
        session.nodes = lambda _: (feed, replace(label('timer', timer), bounds=Rect(.80, .48, .96, .53)))
        return original(request)

    session.observe = observe
    assert KuaishouCheckInTask(spec, lambda _: True)._watch_signin_video(
        context, spec.check_in,
    ) is completed
    assert reads == expected_reads
    assert (session.clock.now() - started).total_seconds() <= timeout
    assert len(session.swipe_gestures) == swipes
    assert session.taps == session.backs == 0
    assert context.daily_value('check_in') is None
    assert context.action_records.read('check_in')['submission_attempts'] == 0


@pytest.mark.parametrize('caption', ['看视频1分钟领取今天奖励', '看视频2分钟领取今天奖励',
                                     '看视频20分钟领取今天奖励', '连续签到14天得11.4元', '去看视频'])
def test_kuaishou_task_row_signin_requires_the_explicit_today_prerequisite(caption):
    from hym.apps.app_specs.kuaishou import _video_signin_entry
    bounds = Rect(.352, .808, .750, .824)
    context, session, spec = setup(lambda _: TASK + (
        replace(label('caption', caption), bounds=bounds),
    ))
    observation = Observation(session.descriptor.device_id, session.activity,
                              ui_nodes=tuple(session.nodes(session)))
    result = context.actions.resolve_in(_video_signin_entry(), observation)
    assert result.found is (caption in {'看视频1分钟领取今天奖励', '看视频2分钟领取今天奖励'})
    if result.found:
        assert .80 < result.target.point.x < .94
        assert .78 < result.target.point.y < .83
        assert not context.actions.resolve_in(_video_signin_entry(task_row=False), observation).found
        assert KuaishouCheckInTask(spec, lambda _: True)._find_check_in_row(context, spec.check_in)
        assert session.swipe_gestures == []
    assert session.taps == 0


@pytest.mark.parametrize('caption_y', [.9034, .9604])
def test_kuaishou_new_chest_taps_the_icon_above_its_noninteractive_caption(caption_y):
    context, session, spec = setup(lambda _: ())
    observation = Observation(session.descriptor.device_id, session.activity, ocr_texts=(
        OcrText('点击领967', Rect(.7906, caption_y - .008, .9520, caption_y + .008), 1, 'macos_vision'),
    ))

    result = context.actions.resolve_in(spec.duration_reward.reward_target, observation)

    assert result.found
    assert .78 < result.target.point.x < .96
    assert abs(result.target.point.y - (caption_y - .04)) < .001
    assert session.taps == session.backs == 0


@pytest.mark.parametrize('title,y', [('翻倍任务开启', .37), ('翻信任务开启', .3925)])
def test_kuaishou_boost_popup_close_tracks_its_title_in_both_device_layouts(title, y):
    context, session, spec = setup(lambda _: ())
    popup = next(p for p in spec.navigation.task_intercepts
                 if p.marker.target_id == '快手翻倍任务推广弹窗')
    observation = Observation(session.descriptor.device_id, session.activity, ocr_texts=(
        OcrText(title, Rect(.331, y - .014, .667, y + .014), .5, 'macos_vision'),
    ))

    close = NavigationController.find_popup_close_in(context, (popup,), observation)

    assert close is not None
    assert abs(close.point.x - .904) < .005
    assert abs(close.point.y - (y - .187)) < .005
    assert session.taps == session.backs == 0


@pytest.mark.parametrize('popup_stuck', [False, True])
def test_signin_search_continues_after_known_popup_without_consuming_scroll_allowance(popup_stuck):
    def nodes(s):
        if not s.taps or popup_stuck:
            return TASK + (label('popup', '活动推荐'), label('close', '关闭活动'))
        if len(s.swipe_gestures) < 2:
            return TASK
        return TASK + (label('entry', '看视频1分钟签到'),)
    context, session, spec = setup(nodes)
    popup = PopupDismissSpec(close_target=text_target('close', '关闭活动'),
                             marker=text_target('popup', '活动推荐'))
    spec = replace(spec, navigation=replace(spec.navigation, task_intercepts=(popup,)))

    result = KuaishouCheckInTask(spec, lambda _: True)._find_check_in_row(context, spec.check_in)

    assert result is not popup_stuck
    assert session.taps == (3 if popup_stuck else 1)
    assert len(session.swipe_gestures) == (0 if popup_stuck else 2)
    assert context.action_records.read('check_in')['submission_attempts'] == 0


def test_fanqie_closes_auto_chest_then_finds_and_claims_free_signin():
    def nodes(s):
        if not s.taps:
            return (label('task', '福利中心'), label('chest', '请选择宝箱奖励'))
        if s.taps > 1:
            return (label('done', '今日已签到'),)
        if len(s.swipe_gestures) < 2:
            return (label('task', '福利中心'),)
        return (label('task', '福利中心'), label('panel', '今日签到可领'),
                replace(label('free', '领302金币'), bounds=Rect(.16, .63, .37, .65)))
    context, session, spec = setup(nodes, spec_factory=fanqie_novel_spec,
                                    check_in_state_timeout_seconds=0)
    spec = replace(spec, check_in=replace(spec.check_in, close_target=None),
                   navigation=replace(spec.navigation, task_intercepts=()))

    result = FanqieNovelCheckInTask(spec, lambda _: True).run(context)

    assert result.status is WorkflowStatus.SUCCESS
    assert session.taps == 2
    assert len(session.swipe_gestures) == 2
    assert context.action_records.read('check_in')['submission_attempts'] == 1


@pytest.mark.parametrize('title', ['每日领金币', '连续签到领现金188元'])
def test_fanqie_does_not_treat_other_daily_coin_or_cash_campaigns_as_basic_signin(title):
    def nodes(s):
        return (label('task', '福利中心'), label('claim', '去领取'))
    context, session, spec = setup(nodes, spec_factory=fanqie_novel_spec,
                                    check_in_state_timeout_seconds=0)
    spec = replace(spec, check_in=replace(spec.check_in, close_target=None))
    original = session.observe
    def observe(request):
        result = original(request)
        top = .90 - .19 * len(session.swipe_gestures)
        texts = () if session.taps else (OcrText(title, Rect(.08, top, .31, top + .02), 1, 'vision'),)
        return replace(result, observation=replace(result.observation, ocr_texts=texts))
    session.observe = observe
    result = FanqieNovelCheckInTask(spec, lambda _: True).run(context)
    assert result.status is WorkflowStatus.NO_PROGRESS
    assert session.taps == 0


@pytest.mark.parametrize('visual', [False, True])
@pytest.mark.parametrize('title', ['连续签到领现金188元', '连续签到领金币和现金', '每日领金币'])
def test_fanqie_rejects_generic_signin_buttons_on_other_campaign_rows(visual, title):
    entries = (
        replace(label('campaign', title), bounds=Rect(.08, .52, .60, .55)),
        replace(label('open', '去签到'), bounds=Rect(.78, .549, .89, .567)),
    )
    context, session, spec = setup(lambda _: (label('task', '福利中心'),) + (() if visual else entries),
                                    spec_factory=fanqie_novel_spec, check_in_state_timeout_seconds=0)
    if visual:
        original = session.observe
        def observe(request):
            result = original(request)
            return replace(result, observation=replace(result.observation, ocr_texts=tuple(
                OcrText(node.text, node.bounds, 1, 'vision') for node in entries
            )))
        session.observe = observe

    outcome = FanqieNovelCheckInTask(spec, lambda _: True).run(context)

    assert outcome.status is WorkflowStatus.NO_PROGRESS
    assert session.taps == session.backs == 0
    assert len(session.swipe_gestures) == 2
    assert context.action_records.read('check_in')['submission_attempts'] == 0


@pytest.mark.parametrize('visual', [False, True])
@pytest.mark.parametrize('title', ['每日签到', '签到领金币'])
def test_fanqie_opens_only_the_identified_basic_signin_row(visual, title):
    basic = replace(label('basic', title), bounds=Rect(.08, .44, .45, .47))
    campaign = replace(label('cash-open', '去签到'), bounds=Rect(.78, .55, .90, .57))
    def nodes(s):
        if s.taps >= 2:
            return (label('done', '今日已签到'),)
        if s.taps:
            return (label('panel', '今日签到可领'),
                    replace(label('free', '领302金币'), bounds=Rect(.16, .63, .37, .65)))
        return (label('task', '福利中心'), campaign) + (() if visual else (basic,))
    context, session, spec = setup(nodes, spec_factory=fanqie_novel_spec,
                                    check_in_state_timeout_seconds=0)
    spec = replace(spec, check_in=replace(spec.check_in, close_target=None))
    if visual:
        original = session.observe
        def observe(request):
            result = original(request)
            texts = () if session.taps else (OcrText(title, basic.bounds, 1, 'vision'),)
            return replace(result, observation=replace(result.observation, ocr_texts=texts))
        session.observe = observe
    with patch.object(session, 'tap', wraps=session.tap) as tap:
        outcome = FanqieNovelCheckInTask(spec, lambda _: True).run(context)

    assert outcome.status is WorkflowStatus.SUCCESS
    assert session.taps == 2
    assert tap.call_args_list[0].args[0].x < .5
    assert tap.call_args_list[0].args[0].y < .5
    assert context.action_records.read('check_in')['submission_attempts'] == 1


def test_scrolled_kuaishou_task_list_does_not_trigger_home_recovery():
    context, session, spec = setup(lambda _: ())
    session.activity = ActivityInfo(spec.identity.package_name, 'KwaiYodaWebViewActivity')
    frame = ImageFrame(1, 1, b'\0\0\0', 'BGR')
    header = OcrText('金币：92', Rect(.04, .071, .18, .088), .5, 'macos_vision')
    row = OcrText('到饭点领饭补', Rect(.15, .35, .47, .38), 1, 'macos_vision')
    original = session.observe

    def observe(request):
        result = original(request)
        return replace(result, observation=replace(result.observation, screenshot=frame))

    def recognize(image, region):
        return (header,) if region == Rect(0, .06, .28, .10) else (row,)

    session.observe = observe
    context.actions = ActionController(context, HybridLocator(
        context.random, ocr_engine=SimpleNamespace(recognize=recognize),
    ))

    assert NavigationController(spec).go_task_page(context)
    assert session.backs == session.taps == 0
    assert session.swipe_gestures == []


@pytest.mark.parametrize('page', ['scrolled', 'preserved', 'foreign', 'stuck'])
def test_kuaishou_restores_list_top_without_dismissing_expected_signin(page):
    def nodes(s):
        if page == 'preserved':
            return (label('task', '任务中心'), label('entry', '看视频1分钟签到'))
        if s.phase >= 2 and page != 'stuck':
            return (label('task', '任务中心'), label('ready', '日常任务'))
        return (
            replace(label('sticky', '金币：92'), bounds=Rect(.04, .071, .18, .088)),
            label('ready', '看短剧领金币'),
        )
    context, session, spec = setup(nodes)
    session.activity = ActivityInfo(spec.identity.package_name, 'KwaiYodaWebViewActivity')
    if page == 'foreign':
        session.activity = ActivityInfo('other.app', 'MainActivity')
    if page == 'foreign':
        with patch.object(NavigationController, 'go_task_page', return_value=True):
            result = KuaishouNavigationController(spec).go_task_page(context)
    else:
        result = KuaishouNavigationController(spec).go_task_page(context)
    assert result is (page in {'scrolled', 'preserved'})
    assert len(session.swipe_gestures) == {'scrolled': 2, 'preserved': 0, 'foreign': 0, 'stuck': 4}[page]
    assert session.backs == session.taps == 0
    assert all(g.end.y > g.start.y for g in session.swipe_gestures)


@pytest.mark.parametrize('stuck', [False, True])
def test_kuaishou_can_restore_scrolled_list_before_top_task_rows_are_visible(stuck):
    def nodes(s):
        if not stuck and len(s.swipe_gestures) >= 2:
            return (label('task', '任务中心'), label('ready', '日常任务'))
        return (
            replace(label('sticky', '金币：11402'), bounds=Rect(.04, .071, .25, .088)),
            label('body', '浏览内容领金币'),
        )
    context, session, spec = setup(nodes)
    session.activity = ActivityInfo(spec.identity.package_name, 'KwaiYodaWebViewActivity')

    result = KuaishouNavigationController(spec).go_task_page(context)

    assert result is not stuck
    assert len(session.swipe_gestures) == (4 if stuck else 2)
    assert session.taps == session.backs == 0
    assert all(g.end.y > g.start.y for g in session.swipe_gestures)


@pytest.mark.parametrize('old_record', [False, True])
def test_kuaishou_video_entry_cannot_reset_a_submitted_or_unknown_claim(old_record):
    def nodes(s):
        if not s.taps:
            return TASK + (label('entry', description='看视频1分钟签到'),)
        return (replace(label('feed'), resource_id='com.kuaishou.nebula:id/follow_avatar_view'),
                label('claim', '立即签到'))

    context, session, spec = setup(nodes, check_in_state_timeout_seconds=0)
    if old_record:
        context.state.set(context.namespace, context.daily_key('action:check_in'),
                          {'status': 'uncertain', 'details': {'stage_id': '领取签到奖励'}})
    else:
        context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION,
                                  stage_id='领取签到奖励', target_id='快手立即签到')
    with patch.object(KuaishouCheckInTask, '_watch_signin_video', return_value=True):
        outcome = KuaishouCheckInTask(spec, lambda _: True).run(context)
    assert session.taps == 0
    assert outcome.status is WorkflowStatus.RETRYABLE_FAILURE
    record = context.action_records.read('check_in')
    assert record['status'] == 'uncertain'
    assert record['submission_attempts'] == int(not old_record)
    assert record['details']['stage_id'] == '领取签到奖励'


@pytest.mark.parametrize('minutes', [1, 2])
def test_interrupted_video_can_resume_without_replaying_claim_action(minutes):
    context, session, spec = setup(lambda s: ())
    context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN)
    started = session.clock.now()
    feed = replace(label('feed'), resource_id='com.kuaishou.nebula:id/follow_avatar_view')

    def nodes(s):
        if s.taps == 0:
            return TASK + (label('entry', description=f'看视频{minutes}分钟签到'),)
        if s.taps >= 2:
            return TASK + (label('done', '签到成功'),)
        if (s.clock.now() - started).total_seconds() >= 10:
            return TASK + (label('claim', '立即签到'),
                           replace(label('timer', '00:00'), bounds=Rect(.80, .48, .96, .53)))
        return feed, replace(label('timer', '00:10'), bounds=Rect(.80, .48, .96, .53))

    session.nodes = nodes
    spec = replace(spec, check_in=replace(spec.check_in, post_ad_target=None, close_target=None))
    outcome = KuaishouCheckInTask(spec, lambda _: True).run(context)
    assert outcome.status.value == 'success'
    assert session.taps == 2  # 恢复观看一次，然后首次真正提交签到。
    assert context.daily_action_status('check_in') is DailyActionStatus.CONFIRMED


@pytest.mark.parametrize('completion_badge', [True, False])
def test_video_signin_returns_through_its_completed_badge_before_claiming(completion_badge):
    feed = replace(label('feed'), resource_id='com.kuaishou.nebula:id/follow_avatar_view')

    def nodes(s):
        if s.taps == 0:
            return TASK + (label('entry', description='看视频1分钟签到'),)
        if s.taps == 1:
            bounds = Rect(.80, .48, .96, .53) if completion_badge else Rect(.20, .48, .35, .53)
            return feed, replace(label('completed', '已完成'), bounds=bounds)
        if s.taps == 2:
            return TASK + (label('claim', '立即签到'),)
        return TASK + (label('done', '签到成功'),)

    context, session, spec = setup(nodes, check_in_state_timeout_seconds=0)
    spec = replace(spec, check_in=replace(spec.check_in, close_target=None, post_ad_target=None))
    navigate = Mock(side_effect=lambda _: session.taps == 0 or session.taps >= 2)
    with patch.object(KuaishouCheckInTask, '_watch_signin_video', return_value=True):
        result = KuaishouCheckInTask(spec, navigate).run(context)

    assert session.taps == (3 if completion_badge else 1)
    assert (result.status is WorkflowStatus.SUCCESS) is completion_badge
    assert context.action_records.read('check_in')['submission_attempts'] == int(completion_badge)


def pending_signin_context(nodes):
    context, session, spec = setup(nodes, spec_factory=fanqie_novel_spec)
    spec = replace(spec, navigation=replace(spec.navigation, task_intercepts=()),
                   check_in=replace(spec.check_in, close_target=None,
                                    not_done_targets=(text_target('今日未签到反证', '今日签到可领'),)))
    context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN)
    session.clock.sleep(61)
    return context, session, spec


def test_pending_signin_can_submit_once_after_two_fresh_not_done_observations():
    context, session, spec = pending_signin_context(lambda s: (
        (label('done', '已签到'),) if s.taps else
        (label('eligible', '今日签到可领'), label('submit', '看视频签到'))
    ))
    observed_before_tap = []
    original_tap = session.tap
    session.tap = lambda point, duration: (
        observed_before_tap.append(session.observations) or original_tap(point, duration)
    )
    with patch.object(AdStateMachine, 'run', return_value=StepOutcome.success('广告已完成')):
        outcome = CheckInTask(spec, lambda _: True).run(context)
    assert outcome.status is WorkflowStatus.SUCCESS
    assert session.taps == 1
    assert observed_before_tap[0] >= 3  # 两次独立未签到观察，随后重新定位提交按钮。
    assert context.daily_action_status('check_in') is DailyActionStatus.CONFIRMED


@pytest.mark.parametrize('retry_succeeds', [True, False])
def test_signin_can_use_its_only_correction_after_grace_in_the_same_run(retry_succeeds):
    def nodes(current):
        if retry_succeeds and current.taps >= 2:
            return (label('done', '今日已签到'),)
        return (label('eligible', '今日可签到'), label('submit', '提交签到'))
    context, session, spec = setup(nodes, spec_factory=fanqie_novel_spec,
                                    check_in_state_timeout_seconds=0)
    spec = replace(
        spec, navigation=replace(spec.navigation, task_intercepts=()),
        check_in=replace(
            spec.check_in, close_target=None,
            stages=(CheckInStageSpec('提交', (text_target('submit', '提交签到'),), wait_seconds=61),),
            success_targets=(text_target('done', '今日已签到'),),
            not_done_targets=(text_target('eligible', '今日可签到'),),
        ),
    )
    task = CheckInTask(spec, lambda _: True)

    outcome = task.run(context)

    assert outcome.status is (WorkflowStatus.SUCCESS if retry_succeeds else WorkflowStatus.RETRYABLE_FAILURE)
    assert session.taps == 2
    assert context.daily_value('action:check_in')['correction_attempts'] == 1
    assert len([e for e in context.events.events if e.event_type == 'reward.check_in.stage.matched']) == 2
    task.run(context)
    assert session.taps == 2


def test_unconfirmed_pending_retry_cannot_loop_across_runs():
    context, session, spec = pending_signin_context(lambda s: (
        label('eligible', '今日签到可领'), label('submit', '看视频签到'),
    ))
    with patch.object(AdStateMachine, 'run', return_value=StepOutcome.success('广告已退出')):
        task = CheckInTask(spec, lambda _: True)
        assert task.run(context).status is WorkflowStatus.RETRYABLE_FAILURE
        assert task.run(context).status is WorkflowStatus.RETRYABLE_FAILURE
    assert session.taps == 1
    assert context.daily_action_status('check_in') is DailyActionStatus.UNCERTAIN


def test_pending_signin_completion_during_recheck_prevents_another_submit():
    context, session, spec = pending_signin_context(lambda s: (
        (label('eligible', '今日签到可领'),) if s.observations == 1 else
        (label('done', '已签到'),)
    ))
    assert CheckInTask(spec, lambda _: True).run(context).status is WorkflowStatus.SUCCESS
    assert session.taps == 0
    assert context.daily_value('check_in_pending_retried') is None


@pytest.mark.parametrize('old_panel_record', [False, True])
def test_audio_preserves_signin_modal_and_submits_its_direct_claim(old_panel_record):
    from hym.apps.app_specs.baidu_audio import create_plugin
    context, session, spec = setup(lambda s: (
        (label('done', '明日签到'),) if s.taps else (
            label('header', '今日签到+1088金币'),
            replace(label('claim', '直接领取'), bounds=Rect(.17, .73, .37, .76)),
        )
    ), spec_factory=baidu_audio_spec, check_in_state_timeout_seconds=0)
    if old_panel_record:
        context.mark_daily_action('check_in', DailyActionStatus.PENDING_CONFIRMATION,
                                  stage_id='执行今日签到', target_id='百度畅听版去签到')
        context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN,
                                  confirmation_retry_after=context.timing.clock.now().timestamp() + 1800)

    # 使用插件真实组合的导航，包括金币到账弹窗规则，不能只测裸导航。
    result = create_plugin().workflow.tasks.check_in(context)

    assert result.status is WorkflowStatus.SUCCESS
    assert session.taps == 1 and session.backs == 0
    assert context.action_records.read('check_in')['submission_attempts'] == 1
    assert context.action_records.read('check_in')['correction_attempts'] == 0
    assert context.daily_action_status('check_in') is DailyActionStatus.CONFIRMED


def test_audio_signin_claim_requires_its_specific_panel_header():
    context, session, spec = setup(lambda s: (), spec_factory=baidu_audio_spec)
    observation = Observation(context.device_id, session.activity, ui_nodes=(
        replace(label('claim', '直接领取'), bounds=Rect(.17, .73, .37, .76)),
    ))
    assert CheckInTask(spec, lambda _: True)._match_state(
        context, spec.check_in, spec.check_in.stages, observation, committed=False,
    ) is None


@pytest.mark.parametrize('text', ['已领取', '明日'])
def test_audio_generic_claim_or_calendar_text_does_not_prove_daily_signin(text):
    context, session, spec = setup(lambda _: (), spec_factory=baidu_audio_spec)
    bounds = Rect(.75, .78, .88, .82)
    observation = Observation(context.device_id, session.activity,
                              ui_nodes=(replace(label('other-reward', text), bounds=bounds),),
                              ocr_texts=(OcrText(text, bounds, 1, 'vision'),))
    assert CheckInTask(spec, lambda _: True)._match_state(
        context, spec.check_in, spec.check_in.stages, observation, committed=False,
    ) is None
    assert context.daily_action_status('check_in') is DailyActionStatus.NOT_STARTED


def test_audio_unclaimed_signin_amount_is_not_a_received_reward_popup():
    from hym.apps.app_specs.baidu_audio import create_plugin
    context, session, spec = setup(lambda s: (label('title', '今日签到+1088金币'),),
                                    spec_factory=baidu_audio_spec)
    task = create_plugin().workflow.tasks.check_in.__self__
    observation = context.actions.observe(include_ui_tree=True, include_screenshot=False)
    assert NavigationController.find_popup_close_in(
        context, task.go_task_page.base.popups, observation,
    ) is None
    state = task._match_state(context, spec.check_in, spec.check_in.stages, observation, committed=False)
    assert state is None  # 只有金额标题，不能领取、关闭结果或标记完成。
    assert session.taps == 0


@pytest.mark.parametrize('spec_factory', (baidu_lite_spec, baidu_audio_spec))
def test_baidu_delayed_update_dialog_is_closed_before_navigating_to_tasks(spec_factory):
    def nodes(s):
        if s.taps == 0:
            return (replace(label('close', description='关闭'), bounds=Rect(.447, .746, .553, .795)),)
        if s.taps == 1:
            return (
                replace(label('home', '百度'), bounds=Rect(.02, .95, .20, .99)),
                replace(label('tasks', '领现金' if spec_factory is baidu_audio_spec else '任务'),
                        bounds=Rect(.45, .95, .55, .99)),
            )
        return (label('task-title', '金币收益'),)
    context, session, spec = setup(nodes, spec_factory=spec_factory,
                                    page_ready_timeout_seconds=0)
    if spec_factory is baidu_lite_spec:
        show_native_labels_on_screen(context, session)
    session.activity = ActivityInfo(spec.identity.package_name, 'com.baidu.searchbox.update.UpdateDialogActivity')
    original_tap = session.tap
    def tap(point, duration):
        result = original_tap(point, duration)
        session.activity = ActivityInfo(spec.identity.package_name, 'MainActivity')
        return result
    session.tap = tap

    assert NavigationController(spec).go_task_page(context)
    assert session.taps == 2
    assert session.backs == 0
    assert any(e.event_type == 'navigation.popup.dismissed'
               and e.data.get('target_id') == f'{spec.display_name}取消版本更新' for e in context.events.events)


@pytest.mark.parametrize('spec_factory', (baidu_lite_spec, baidu_audio_spec))
def test_baidu_update_dialog_handler_does_not_close_a_signin_panel(spec_factory):
    context, session, spec = setup(lambda _: (label('close', description='关闭'),),
                                    spec_factory=spec_factory)
    popup = next(p for p in spec.navigation.home_intercepts
                 if p.marker.target_id == f'{spec.display_name}版本更新弹窗')
    observation = context.actions.observe(include_ui_tree=True, include_screenshot=False)
    assert NavigationController(spec).dismiss_popup_in(context, (popup,), observation) is None
    assert session.taps == 0


def test_lite_embedded_update_without_dialog_activity_is_closed_before_background_navigation():
    def nodes(s):
        if s.taps == 0:
            return (
                replace(label('update', 'V7.24升级啦'), bounds=Rect(.35, .455, .65, .48)),
                label('close', description='关闭'), label('upgrade', '抢先体验'),
                label('behind', '金币收益'),
            )
        return (label('task', '金币收益'),)
    context, session, spec = setup(nodes, spec_factory=baidu_lite_spec)

    assert NavigationController(spec).go_task_page(context)
    assert session.taps == 1
    assert session.backs == 0
    assert any(e.event_type == 'navigation.popup.dismissed'
               and e.data.get('target_id') == '百度极速版取消版本更新' for e in context.events.events)


def test_lite_update_actual_ocr_title_and_close_work_without_a_native_tree():
    context, session, spec = setup(lambda _: (), spec_factory=baidu_lite_spec)
    popup = next(p for p in spec.navigation.task_intercepts
                 if p.marker.target_id == '百度极速版版本更新弹窗')
    observation = Observation(context.device_id, session.activity, ocr_texts=(
        OcrText('V7.24升级啦', Rect(.356, .455, .650, .479), 1, 'vision'),
        OcrText('X', Rect(.4704, .7599, .5278, .7791), .3, 'vision'),
    ))
    assert context.actions.resolve_in(popup.marker, observation).found
    close = context.actions.resolve_in(popup.close_target, observation)
    assert close.found and close.target.strategy_id == '版本更新底部关闭局部OCR'
    assert not context.actions.resolve_in(popup.marker, replace(observation, ocr_texts=(
        OcrText('今日签到', Rect(.3, .45, .7, .48), 1, 'vision'),
    ))).found


@pytest.mark.parametrize('ad_at_start', [False, True])
@pytest.mark.parametrize('native_retention', [False, True])
def test_lite_navigation_exits_interfering_ad_and_declines_retention_before_accepting_tasks(ad_at_start, native_retention):
    def nodes(s):
        ad_tap = 0 if ad_at_start else 1
        if s.phase == ad_tap:
            return ()
        if s.phase == ad_tap + 1:
            return ((replace(label('leave', '残忍离开'), bounds=Rect(.266, .714, .424, .734)),)
                    if native_retention else ())
        if s.phase < 3:
            return (replace(label('home', '百度'), bounds=Rect(.02, .94, .2, .99)),
                    replace(label('entry', '任务'), bounds=Rect(.45, .97, .55, .99)))
        return (label('task', '金币收益'),)
    context, session, spec = setup(nodes, spec_factory=baidu_lite_spec)
    session.activity = ActivityInfo(spec.identity.package_name,
                                    'NadRewardVideoActivityV2' if ad_at_start else 'MainActivity')
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(
        recognize=lambda frame, region: (
            (OcrText('残忍离开', Rect(.266, .714, .424, .734), 1, 'vision'),)
            if session.phase == (1 if ad_at_start else 2) else ()
        ),
    ))
    original_observe = session.observe
    def observe(request):
        result = original_observe(request)
        return replace(result, observation=replace(result.observation,
            screenshot=ImageFrame(1, 1, b'123') if request.include_screenshot else None))
    session.observe = observe
    show_native_labels_on_screen(context, session)
    points = []
    original_tap = session.tap
    def tap(point, duration):
        points.append(point)
        result = original_tap(point, duration)
        session.activity = ActivityInfo(spec.identity.package_name,
            'NadRewardVideoActivityV2' if session.phase < (2 if ad_at_start else 3) else 'MainActivity')
        return result
    session.tap = tap

    assert NavigationController(spec).go_task_page(context)
    exits = [Point(.93, .085), Point(.345, .724)]
    assert points == (exits + [Point(.50, .98)] if ad_at_start else [Point(.50, .98)] + exits)
    assert session.backs == 0
    assert context.action_records.read('check_in')['submission_attempts'] == 0
    assert context.action_records.read('content_reward')['submission_attempts'] == 0


@pytest.mark.parametrize('package,activity', [
    ('com.baidu.searchbox.lite', 'MainActivity'),
    ('another.app', 'NadRewardVideoActivityV2'),
])
def test_lite_navigation_ad_close_coordinate_is_guarded_by_owned_ad_activity(package, activity):
    context, session, spec = setup(lambda _: (), spec_factory=baidu_lite_spec)
    observation = Observation(context.device_id, ActivityInfo(package, activity))
    popup = next(p for p in spec.navigation.task_intercepts
                 if p.marker.target_id == '百度极速版新版激励广告页')
    assert NavigationController(spec).dismiss_popup_in(context, (popup,), observation) is None
    assert session.taps == 0


def test_launch_resolves_a_known_upper_layers_canvas_close_before_a_native_background_close():
    context, session, spec = setup(lambda s: (() if s.taps else (
        label('upper', '广告退出确认'),
        replace(label('behind', '关闭'), bounds=Rect(.90, .07, .96, .10)),
    )), spec_factory=baidu_lite_spec)
    upper = PopupDismissSpec(
        marker=text_target('退出确认层', '广告退出确认'),
        close_target=target('明确放弃', ocr_locator('放弃OCR', '残忍离开',
                            region=Rect(.25, .58, .75, .76), confidence=.4)),
    )
    background = PopupDismissSpec(marker=upper.marker, close_target=text_target('背景关闭', '关闭'))
    spec = replace(spec, navigation=replace(spec.navigation, launch_intercepts=(upper, background)))
    context.actions.locator = HybridLocator(context.random, ocr_engine=SimpleNamespace(
        recognize=lambda frame, region: (OcrText('残忍离开', Rect(.266, .714, .424, .734), 1, 'vision'),),
    ))
    original_observe = session.observe
    def observe(request):
        result = original_observe(request)
        return replace(result, observation=replace(result.observation,
            screenshot=ImageFrame(1, 1, b'123') if request.include_screenshot else None))
    session.observe = observe
    with patch.object(session, 'tap', wraps=session.tap) as tap:
        assert NavigationController(spec).dismiss_launch(context) == 1
    assert tap.call_args.args[0] == Point(.345, .724)
    assert session.screenshots == 1
    assert session.backs == 0


@pytest.mark.parametrize('spec_factory', (baidu_lite_spec, baidu_audio_spec))
@pytest.mark.parametrize('initial_y, expected_swipes', ((.78, 1), (.45, 0)))
def test_baidu_search_moves_low_signin_opener_away_from_floating_chest(spec_factory, initial_y, expected_swipes):
    def nodes(s):
        y = .45 if s.phase else initial_y
        return (
            label('tasks', '金币收益'), label('signin', '今日签到'),
            replace(label('open', '去签到'), bounds=Rect(.78, y - .01, .89, y + .01)),
        )
    context, session, spec = setup(nodes, spec_factory=spec_factory)

    assert CheckInTask(spec, lambda _: True)._find_check_in_row(context, spec.check_in, action_max_y=.70)
    assert session.phase == expected_swipes
    assert session.taps == 0
    assert all(gesture.start.y - gesture.end.y <= .25 and gesture.duration_seconds >= .60
               for gesture in session.swipe_gestures)


@pytest.mark.parametrize('initial_y, expected_swipes', ((.78, 1), (.45, 0)))
def test_lite_signin_navigator_moves_only_a_low_opener(initial_y, expected_swipes):
    context, session, spec = setup(lambda s: (
        label('task', '精选福利'),
        replace(label('open', '去签到'), bounds=Rect(.78, (.45 if s.phase else initial_y) - .01,
                                                      .89, (.45 if s.phase else initial_y) + .01)),
    ), spec_factory=baidu_lite_spec)

    assert BaiduCheckInNavigator(spec, Mock(return_value=True, popups=()))(context)
    assert session.phase == expected_swipes
    assert session.taps == 0
    assert all(gesture.start.y - gesture.end.y <= .25 and gesture.duration_seconds >= .60
               for gesture in session.swipe_gestures)


@pytest.mark.parametrize('reveal_after', [0, 1, 2])
def test_lite_signin_navigator_rechecks_each_scroll_until_the_row_is_visible(reveal_after):
    context, session, spec = setup(lambda s: (
        (label('task', '精选福利'), replace(label('open', '去签到'), bounds=Rect(.75, .45, .95, .49)))
        if s.phase >= reveal_after else (label('task', '精选福利'), label('reminder', '提醒签到'))
    ), spec_factory=baidu_lite_spec)

    assert BaiduCheckInNavigator(spec, Mock(return_value=True, popups=()))(context)

    assert len(session.swipe_gestures) == reveal_after
    assert session.taps == session.backs == 0
    assert context.action_records.read('check_in')['submission_attempts'] == 0


@pytest.mark.parametrize('known_page', [True, False])
def test_lite_signin_navigator_search_is_bounded_and_preserves_unknown_pages(known_page):
    context, session, spec = setup(lambda _: (
        label('task', '精选福利' if known_page else '其他页面'), label('reminder', '提醒签到'),
    ), spec_factory=baidu_lite_spec)

    assert BaiduCheckInNavigator(spec, Mock(return_value=True, popups=()))(context)

    assert len(session.swipe_gestures) == (2 if known_page else 0)
    assert session.taps == session.backs == 0
    assert context.daily_value('check_in') is None


@pytest.mark.parametrize('spec_factory', (baidu_lite_spec, baidu_audio_spec))
def test_baidu_safe_position_search_preserves_direct_signin_claim_panel(spec_factory):
    context, session, spec = setup(lambda _: (
        label('panel', '今日签到+1088金币'),
        replace(label('claim', '领取今日奖励' if spec_factory is baidu_lite_spec else '直接领取'),
                bounds=Rect(.15, .73, .35, .77)),
    ), spec_factory=spec_factory)

    assert CheckInTask(spec, lambda _: True)._find_check_in_row(context, spec.check_in, action_max_y=.70)
    assert session.phase == 0
    assert session.taps == 0


def test_audio_treasure_campaign_is_closed_without_joining_the_game():
    context, session, spec = setup(lambda s: (
        (label('title', '寻宝得现金'), label('join-game', '开始寻宝')) if not s.taps else ()
    ), spec_factory=baidu_audio_spec)
    clicked = []
    original_tap = session.tap
    def tap(point, duration):
        clicked.append(point)
        return original_tap(point, duration)
    session.tap = tap

    assert NavigationController(spec).dismiss_launch(context) == 1
    assert clicked == [Point(.87, .195)]
    assert session.backs == 0


def test_douyin_coupon_obstruction_is_closed_before_the_background_signin_action():
    context, session, spec = setup(lambda s: (
        (label('coupon', '恭喜获得优惠券'), label('shopping', '立即使用'), label('behind', '立即签到'),
         replace(label('close', '×'), bounds=Rect(.47, .71, .53, .75)))
        if not s.taps else completed_wallet_nodes()
    ), spec_factory=douyin_spec)
    clicked = []
    original_tap = session.tap
    def tap(point, duration):
        clicked.append(point)
        return original_tap(point, duration)
    session.tap = tap

    result = DouyinCheckInTask(spec, lambda _: True).run(context)

    assert result.status is WorkflowStatus.ALREADY_DONE
    assert clicked == [Point(.50, .73)]
    assert context.action_records.read('check_in')['submission_attempts'] == 0


def test_lite_completed_signin_panel_is_closed_without_tapping_meal_or_reward_buttons():
    context, session, spec = setup(lambda s: (
        replace(label('tomorrow', '明日签到+1088金币'), bounds=Rect(.25, .17, .75, .21)),
        replace(label('meal', '领吃饭补贴'), bounds=Rect(.20, .70, .80, .78)),
    ), spec_factory=baidu_lite_spec)

    result = CheckInTask(spec, lambda _: True).run(context)

    assert result.status is WorkflowStatus.ALREADY_DONE
    assert context.daily_action_status('check_in') is DailyActionStatus.CONFIRMED
    assert session.backs == 1
    assert session.taps == 0


@pytest.mark.parametrize('scene', ['completed', 'pending', 'task_preview'])
def test_lite_reward_navigation_closes_only_the_completed_signin_modal(scene):
    from hym.apps.app_specs.baidu_lite import create_plugin, _completed_signin_panel
    caption = ('领取今日奖励' if scene == 'pending' else '明日签到+888金币')
    bounds = Rect(.25, .70, .75, .74) if scene == 'task_preview' else Rect(.25, .18, .75, .21)
    context, session, spec = setup(lambda s: (
        label('task', '任务系统'), label('section', '看文章视频'),
        *((replace(label('caption', caption), bounds=bounds),) if not s.taps else ()),
    ), spec_factory=baidu_lite_spec)
    plugin = create_plugin()
    navigator = plugin.workflow.tasks.balance.__self__.go_task_page
    clicked = []
    original = session.tap
    def tap(point, duration):
        clicked.append(point)
        return original(point, duration)
    session.tap = tap

    assert navigator(context)

    assert clicked == ([Point(.857, .164)] if scene == 'completed' else [])
    assert session.backs == 0
    assert context.action_records.read('check_in')['submission_attempts'] == 0
    # 签到自身要先读取完成凭据，不能把结果层当干扰提前吞掉。
    signin = plugin.workflow.tasks.check_in.__self__
    assert _completed_signin_panel().marker.target_id not in {
        p.marker.target_id for p in signin.go_task_page.task_page.popups
    }


def test_fanqie_chest_obstruction_is_closed_before_signin_without_submitting_an_ad():
    context, session, spec = setup(lambda s: (
        (label('done', '明日再来'),) if s.taps >= 3 else
        (label('submit', '看视频签到'),) if s.taps == 2 else
        (label('open', '签到领金币'),) if s.taps == 1 else (
            label('choice', '请选择宝箱奖励'), label('background-signin', '签到领金币'),
        )
    ), spec_factory=fanqie_novel_spec, check_in_state_timeout_seconds=0)
    # 广告等待另有测试；这里只验证遮挡、导航与真实提交的次序。
    spec = replace(spec, check_in=replace(spec.check_in, pre_ad_attempts=0, close_target=None,
        stages=tuple(replace(stage, ad_after_action=False) for stage in spec.check_in.stages)))
    clicked = []
    original_tap = session.tap
    def tap(point, duration):
        clicked.append(point)
        return original_tap(point, duration)
    session.tap = tap

    result = FanqieNovelCheckInTask(spec, lambda _: True).run(context)

    assert result.status is WorkflowStatus.SUCCESS
    assert clicked[0] == Point(.50, .69)
    assert session.taps == 3
    assert context.action_records.read('check_in')['submission_attempts'] == 1
    assert all(p.marker.target_id != '番茄小说宝箱基础奖励选择面板'
               for p in spec.navigation.task_intercepts)


def test_lite_chest_choice_obstruction_is_closed_before_background_signin_is_clicked():
    context, session, spec = setup(lambda s: (
        (label('done', '今日已签到'),) if s.taps >= 3 else (
            (label('panel-claim', '领取今日奖励'),) if s.taps == 2 else (
                (label('claim', '去签到'),) if s.taps == 1 else (
                    label('choice', '请选择宝箱奖励'), label('background-signin', '去签到'),
                    replace(label('close', description='关闭'), bounds=Rect(.86, .21, .90, .24)),
                )
            )
        )
    ), spec_factory=baidu_lite_spec, check_in_state_timeout_seconds=0)
    clicked = []
    original_tap = session.tap
    def tap(point, duration):
        clicked.append(point)
        return original_tap(point, duration)
    session.tap = tap

    result = CheckInTask(spec, lambda _: True).run(context)

    assert result.status is WorkflowStatus.SUCCESS
    assert clicked[0].x > .8 and .17 < clicked[0].y < .27
    assert session.taps == 3
    assert context.action_records.read('check_in')['submission_attempts'] == 1


@pytest.mark.parametrize('interference_repeats', [False, True])
def test_lite_intercepted_panel_open_can_retry_once_without_replaying_claim(interference_repeats):
    def nodes(s):
        if s.taps == 1 or interference_repeats and s.taps == 3:
            return (
                label('choice', '请选择宝箱奖励'),
                replace(label('close', description='关闭'), bounds=Rect(.86, .21, .90, .24)),
            )
        if s.taps >= 4 and not interference_repeats:
            return (label('done', '今日已签到'),)
        if s.taps == 3:
            return (label('actual-claim', '领取今日奖励'),)
        return (label('open', '去签到'),)
    context, session, spec = setup(nodes, spec_factory=baidu_lite_spec,
                                    check_in_state_timeout_seconds=0)

    result = CheckInTask(spec, lambda _: True).run(context)

    assert session.taps == 4
    assert (result.status is WorkflowStatus.SUCCESS) is not interference_repeats
    assert context.action_records.read('check_in')['submission_attempts'] == int(not interference_repeats)
    assert context.action_records.read('check_in')['correction_attempts'] == 0


def test_lite_late_signin_panel_is_closed_only_by_content_navigation_and_is_not_counted():
    from hym.apps.app_specs.baidu_lite import create_plugin
    context, session, spec = setup(lambda s: (
        replace(label('feed'), resource_id='com.baidu.searchbox.lite:id/video_flow_cmp_list'),
        label('claim', '领取今日奖励'),
        replace(label('close', description='关闭'), bounds=Rect(.83, .26, .87, .29)),
    ), spec_factory=baidu_lite_spec, content_count_min=1, content_count_max=1)
    plugin = create_plugin()
    content = plugin.workflow.tasks.content.__self__.handler.__self__
    observation = context.actions.observe(include_ui_tree=True, include_screenshot=False)
    normal_navigation = plugin.workflow.navigation
    assert normal_navigation.dismiss_popup_in(
        context, normal_navigation.spec.navigation.home_intercepts, observation,
    ) is None
    assert context.actions.resolve_in(spec.navigation.task_preserve[0], observation).found
    with patch.object(BaiduLiteNavigationController, 'go_home', return_value=True):
        outcome = content.run(context)
    assert session.taps == 1
    assert outcome.status is WorkflowStatus.NO_PROGRESS
    assert context.action_records.read('check_in')['submission_attempts'] == 0
    assert not any(e.event_type == 'content.item.finished' for e in context.events.events)


def test_lite_waits_for_delayed_video_instead_of_tapping_episode_selector():
    context, session, spec = setup(lambda s: (), spec_factory=baidu_lite_spec,
                                    page_ready_timeout_seconds=5)
    started = session.clock.now()
    session.nodes = lambda s: (
        () if (s.clock.now() - started).total_seconds() < 3 else
        (label('player', '全屏观看'),)
    )
    with patch.object(NavigationController, 'go_home', return_value=True):
        assert BaiduLiteNavigationController(spec).go_home(context, select_tab=True)
    assert session.taps == 0
    assert (session.clock.now() - started).total_seconds() >= 3


def test_lite_missing_video_and_bottom_tab_does_not_tap_blind_coordinates():
    context, session, spec = setup(lambda s: (), spec_factory=baidu_lite_spec,
                                    page_ready_timeout_seconds=1)
    with patch.object(NavigationController, 'go_home', return_value=True):
        assert not BaiduLiteNavigationController(spec).go_home(context, select_tab=True)
    assert session.taps == 0


@pytest.mark.parametrize('state', ['video', 'signin', 'foreign', 'missing'])
def test_lite_checks_actual_video_destination_after_home_footer_was_not_reached(state):
    context, session, spec = setup(lambda _: (), spec_factory=baidu_lite_spec,
                                    page_ready_timeout_seconds=1)
    def enter_player(*args, **kwargs):
        session.nodes = lambda _: () if state == 'missing' else (
            label('player', '全屏观看'),
            *((label('signin', '今日签到+888金币'),) if state == 'signin' else ()),
        )
        if state == 'foreign':
            session.activity = ActivityInfo('other.app', 'MainActivity')
        return False
    with patch.object(NavigationController, 'go_home', side_effect=enter_player):
        assert BaiduLiteNavigationController(spec).go_home(context, select_tab=True) is (state == 'video')
    assert session.taps == session.backs == 0


def test_task_page_ad_row_cannot_start_reward_timer_for_priority_apps():
    for factory, activity in (
        (fanqie_novel_spec, 'ExcitingVideoActivity'),
        (baidu_audio_spec, 'NadRewardVideoActivityV2'),
        (baidu_lite_spec, 'NadRewardVideoActivityV2'),
    ):
        context, session, spec = setup(lambda s: (label('task-ad', '广告'),), spec_factory=factory)
        assert context.actions.wait_for_any(spec.ad.start_markers, timeout=0) is None
        session.activity = ActivityInfo(spec.identity.package_name, activity)
        assert context.actions.wait_for_any(spec.ad.start_markers, timeout=0) is not None


def test_lite_inline_ad_in_video_container_is_classified_without_interaction():
    context, session, spec = setup(lambda s: (
        replace(label('video-list'), resource_id='com.baidu.searchbox.lite:id/video_flow_cmp_list'),
        label('promotion', '价格表公开，广告'),
    ), spec_factory=baidu_lite_spec, content_count_min=1, content_count_max=1,
       like_probability=1, follow_probability=1, comment_probability=1, works_probability=1)
    with patch.object(NavigationController, 'go_home', return_value=True):
        outcome = VideoContentTask(spec.identity, spec.video, NavigationController(spec)).run(context)
    assert outcome.status is WorkflowStatus.SUCCESS
    assert outcome.outputs['normal'] == 0
    event = next(e for e in context.events.events if e.event_type == 'content.item.finished')
    assert event.data['classification_kind'] == 'ad'
    assert session.taps == 0


def test_lite_ad_word_without_video_container_is_not_counted_as_content():
    context, session, spec = setup(lambda s: (label('task-ad', '广告'),),
                                    spec_factory=baidu_lite_spec,
                                    content_count_min=1, content_count_max=1)
    with patch.object(NavigationController, 'go_home', return_value=True):
        outcome = VideoContentTask(spec.identity, spec.video, NavigationController(spec)).run(context)
    assert outcome.status is WorkflowStatus.NO_PROGRESS


def test_pending_retry_budget_does_not_skip_delayed_completion_confirmation():
    context, session, spec = pending_signin_context(lambda s: ())
    context.mark_daily('check_in_pending_retried', True)
    started = session.clock.now()
    session.nodes = lambda s: (
        (label('eligible', '今日签到可领'),) if (s.clock.now() - started).total_seconds() < 3 else
        (label('done', '已签到'),)
    )
    assert CheckInTask(spec, lambda _: True).run(context).status is WorkflowStatus.SUCCESS
    assert session.taps == 0
    assert (session.clock.now() - started).total_seconds() >= 3


def test_exhausted_old_signin_stops_waiting_and_next_run_respects_confirmation_cooldown():
    context, session, spec = pending_signin_context(lambda _: (label('not-done', '今日签到可领'),))
    artifact = ArtifactRef('not-done', '页面结构', '/not-done.json', 'application/json')
    context.diagnostics.capture = Mock(return_value=(artifact,))
    context.mark_daily('check_in_pending_retried', True)
    context.timing.clock.sleep(61)
    started = context.timing.clock.now()
    task = CheckInTask(spec, lambda _: True)
    result = task.run(context)
    assert result.status is WorkflowStatus.RETRYABLE_FAILURE
    assert result.artifacts == (artifact,)
    context.diagnostics.capture.assert_called_once()
    snapshot = context.diagnostics.capture.call_args.kwargs['observation']
    assert snapshot.ui_nodes[0].text == '今日签到可领'
    assert (context.timing.clock.now() - started).total_seconds() < 5
    assert session.taps == 0
    record = context.daily_value('action:check_in')
    assert record['correction_attempts'] == 1
    assert record['status'] == 'uncertain'
    assert record['details']['confirmation_retry_after'] > context.timing.clock.now().timestamp()
    observed = session.observations
    with patch.object(CheckInTask, '_run_states', side_effect=AssertionError('冷却期间不观察或提交')):
        assert task.run(context).status is WorkflowStatus.RETRYABLE_FAILURE
    assert session.observations == observed
    context.diagnostics.capture.assert_called_once()


def test_signin_confirmation_cooldown_allows_readonly_recheck_after_expiry():
    context, session, spec = pending_signin_context(lambda _: (label('done', '已签到'),))
    context.mark_daily_action('check_in', DailyActionStatus.UNCERTAIN,
                              confirmation_retry_after=context.timing.clock.now().timestamp() + 10)
    context.timing.clock.sleep(11)
    result = CheckInTask(spec, lambda _: True).run(context)
    assert result.status is WorkflowStatus.SUCCESS
    assert session.taps == 0


def test_fanqie_completed_ad_uses_visible_close_button_before_back():
    context, session, spec = setup(lambda s: (), spec_factory=fanqie_novel_spec)
    session.activity = ActivityInfo(spec.identity.package_name, 'ExcitingVideoActivity')
    def nodes(current):
        if current.phase == 0:
            return label('ad-done', '领取成功'), label('ad-close', '关闭')
        return (label('task', '福利中心'),)
    session.nodes = nodes
    original_tap = session.tap
    def close_ad(point, duration):
        result = original_tap(point, duration)
        session.activity = ActivityInfo(spec.identity.package_name, 'MainActivity')
        return result
    session.tap = close_ad
    outcome = AdStateMachine().run(context, spec.ad)
    assert outcome.status is WorkflowStatus.SUCCESS
    assert session.taps == 1
    assert session.backs == 0


@pytest.mark.parametrize('scene,swipes,opens', [
    ('visible', 0, 1), ('below_fold', 1, 1), ('stuck', 1, 0),
    ('no_header', 0, 0), ('no_section', 0, 0), ('foreign', 0, 0),
])
def test_douyin_wallet_search_never_taps_section_or_returns_past_visible_row(scene, swipes, opens):
    def nodes(s):
        if s.taps:
            return completed_wallet_nodes()
        if scene == 'visible' or scene == 'below_fold' and s.swipe_gestures:
            return (
                replace(label('top', '返回顶部'), bounds=Rect(.80, .05, .95, .08)),
                replace(label('row', '天天领金币'), bounds=Rect(.16, .54, .37, .57)),
                replace(label('desc', description='今日签到立即领10金币，做任务最高领1000金币'),
                        bounds=Rect(.16, .57, .71, .61)),
            )
        return (
            replace(label('header', '首页' if scene == 'no_header' else '赚钱任务'),
                    bounds=Rect(.4, .05, .6, .08)),
            replace(label('section', '其他任务' if scene == 'no_section' else '日常任务'),
                    bounds=Rect(.04, .91, .22, .94)),
        )

    context, session, spec = setup(nodes, spec_factory=douyin_spec, check_in_state_timeout_seconds=0)
    if scene == 'foreign':
        session.activity = ActivityInfo('other.package', 'MainActivity')
    outcome = DouyinCheckInTask(spec, lambda _: True).run(context)
    assert (outcome.status is WorkflowStatus.ALREADY_DONE) is bool(opens)
    assert len(session.swipe_gestures) == swipes
    assert session.taps == opens
    assert context.action_records.read('check_in')['submission_attempts'] == 0


def test_check_in_swipe_cannot_commit():
    stage = next(stage for stage in douyin_spec().check_in.stages if stage.swipe)
    with pytest.raises(ValueError, match='滑动'):
        replace(stage, commit_action=True, reopen_for_confirmation=False)


@pytest.mark.parametrize('second', ['moved', 'gone', 'receipt', 'foreign'])
def test_douyin_wallet_revalidates_after_card_moves_before_writing_ledger(second):
    context, session, spec = setup(lambda _: (), spec_factory=douyin_spec, check_in_state_timeout_seconds=0)
    def nodes(s):
        if s.taps or s.observations > 1 and second == 'receipt':
            return completed_wallet_nodes()
        if s.observations == 1:
            return tuple(replace(node, bounds=Rect(.75, .33, .83, .35)) if node.node_id == 'claim'
                         else node for node in pending_wallet_nodes())
        if second == 'gone':
            return pending_wallet_nodes()[:-1]
        return pending_wallet_nodes()
    session.nodes = nodes
    original_observe = session.observe
    def observe(request):
        if second == 'foreign' and session.observations:
            session.activity = ActivityInfo('other.package', 'OtherActivity')
        return original_observe(request)
    session.observe = observe
    # 关闭初始缓存复核，第一帧即为提交前的动态钱包卡片。
    spec = replace(spec, check_in=replace(spec.check_in, revalidate_cached=False))
    with patch.object(session, 'tap', wraps=session.tap) as tap:
        outcome = DouyinCheckInTask(spec, lambda _: True).run(context)
    assert tap.call_count == int(second == 'moved')
    assert context.action_records.read('check_in')['submission_attempts'] == tap.call_count
    if second == 'moved':
        assert outcome.status is WorkflowStatus.SUCCESS
        assert .36 < tap.call_args.args[0].y < .40
    elif second == 'receipt':
        assert outcome.status is WorkflowStatus.ALREADY_DONE


def test_kuaishou_meal_exit_dismissed_before_restarting_same_activity():
    def nodes(s):
        if s.taps:
            return (replace(label('home', '首页'), bounds=Rect(.04, .93, .16, .99)),)
        if s.backs:
            return (
                replace(label('title', '现在能领晚饭补贴哦！'), bounds=Rect(.4, .55, .91, .58)),
                replace(label('leave', '狠心离开'), bounds=Rect(.19, .85, .4, .89)),
                replace(label('claim', '立即领取'), bounds=Rect(.62, .85, .85, .89)),
            )
        return (label('title', '任务中心'),)
    context, session, spec = setup(nodes)
    original_tap = session.tap
    def leave(point, duration):
        assert point.x < .5 and point.y > .81
        session.activity = ActivityInfo(spec.identity.package_name, 'HomeActivity')
        return original_tap(point, duration)
    session.tap = leave
    with patch.object(NavigationController, 'hard_restart_app') as restart:
        assert KuaishouNavigationController(spec).go_home(context)
    restart.assert_not_called()
    assert session.taps == session.backs == 1


@pytest.mark.parametrize('moves', [True, False])
def test_hema_floating_chest_cannot_receive_signin_tap(moves):
    def nodes(s):
        if not s.swipe_gestures or not moves:
            return (
                replace(label('daily', '今日签到'), bounds=Rect(.05, .76, .26, .79)),
                replace(label('entry', '去签到'), bounds=Rect(.78, .77, .91, .81)),
            )
        if not s.taps:
            return (replace(label('entry', '去签到'), bounds=Rect(.78, .40, .91, .44)),)
        return (replace(label('receipt', '明日签到可领'), bounds=Rect(.10, .38, .50, .42)),)
    context, session, spec = setup(nodes, spec_factory=hema_theater_spec, check_in_state_timeout_seconds=0)
    with patch.object(session, 'tap', wraps=session.tap) as tap:
        CheckInTask(spec, lambda _: True).run(context)
    assert len(session.swipe_gestures) == 1
    assert tap.call_count == int(moves)
    if moves:
        assert tap.call_args.args[0].y < .5
    assert context.action_records.read('check_in')['submission_attempts'] == 0


@pytest.mark.parametrize('scene', ['gift', 'missing_close', 'unrelated', 'wrong_corner'])
def test_audio_return_gift_never_uses_the_withdrawal_button(scene):
    context, session, spec = setup(lambda _: (), spec_factory=baidu_audio_spec)
    popup = next(p for p in spec.navigation.launch_intercepts if p.marker.target_id == '百度畅听版回归礼包')
    assert popup in spec.navigation.home_intercepts and popup in spec.navigation.task_intercepts
    texts = [OcrText('回归大礼包' if scene != 'unrelated' else '红包已入账',
                     Rect(.38, .295, .63, .32), 1., 'vision'),
             OcrText('立即提现', Rect(.32, .61, .67, .68), 1., 'vision')]
    if scene != 'missing_close':
        texts.append(OcrText('X', Rect(.81, .31, .86, .33) if scene != 'wrong_corner'
                             else Rect(.81, .18, .86, .20), .3, 'vision'))
    observation = Observation(context.device_id, ActivityInfo(spec.identity.package_name, 'RedPacketTaskGuideActivity'),
                              ocr_texts=tuple(texts))
    close = NavigationController.find_popup_close_in(context, (popup,), observation)
    assert (close is not None) == (scene == 'gift')
    if close:
        assert close.point.y < .36 and close.point.x > .79


@pytest.mark.parametrize('case', ['both', 'caption', 'missing_total', 'weak_total', 'misplaced', 'other_frame'])
def test_audio_split_episode_title_requires_both_parts_in_one_observation(case):
    context, session, spec = setup(lambda _: (), spec_factory=baidu_audio_spec)
    episode = OcrText('第1集', Rect(.75, .82, .91, .86), 1, 'vision')
    total = OcrText('共69集', Rect(.25, .86, .42, .90), 1, 'vision')
    if case == 'caption':
        episode = replace(episode, text='推荐第1集')
    if case == 'weak_total':
        total = replace(total, confidence=.4)
    if case == 'misplaced':
        total = replace(total, bounds=Rect(.2, .6, .4, .63))
    def match(texts):
        observation = Observation(context.device_id, session.activity, ocr_texts=texts)
        return context.actions.resolve_in(spec.video.feed_marker, observation)
    if case == 'other_frame':
        assert not match((total,)).found
    result = match((episode,) if case in {'other_frame', 'missing_total'} else (episode, total))
    assert result.found is (case == 'both')
    if result.found:
        assert result.target.point == episode.bounds.center


def test_douyin_wallet_does_not_submit_using_only_total_or_a_missing_button():
    for missing in ('pending', 'claim'):
        context, session, spec = setup(
            lambda _: tuple(x for x in pending_wallet_nodes() if x.node_id != missing),
            spec_factory=douyin_spec, check_in_state_timeout_seconds=0,
        )
        DouyinCheckInTask(spec, lambda _: True).run(context)
        assert session.taps == context.action_records.read('check_in')['submission_attempts'] == 0
