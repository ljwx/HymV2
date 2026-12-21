"""跨应用复用的行为约束，全部使用离线替身。"""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from hym.apps.daily import StepInsertion
from hym.apps.registry import create_default_registry
from hym.apps.targets import ocr_locator, regex_locator, region_text_target, target, text_locator
from hym.core.config import AppRunSettings
from hym.core.control import TaskScope
from hym.core.models import ActionResult, AppIdentity, Rect, SystemKey, WorkflowStatus
from hym.runtime.audio import stop_audio_step
from hym.runtime.context import DailyActionStatus
from hym.runtime.rewards import TimedRewardTask
from hym.runtime.rewards.direct import submit_daily_once
from hym.runtime.workflow import StepDefinition
from tests.test_slow_navigation_and_signin import label, setup


@pytest.mark.parametrize("mode", ["exact", "contains", "regex"])
def test_region_text_shares_area_and_preserves_logging_names(mode):
    area = Rect(.1, .2, .4, .5)
    text = r"领取\d+" if mode == "regex" else "领取"
    native = (regex_locator("按钮文本", text, region=area) if mode == "regex" else
              text_locator("按钮文本", text, region=area, contains=mode == "contains"))
    assert region_text_target("领取入口", text, area, strategy="按钮", mode=mode, confidence=.55) == target(
        "领取入口", native, ocr_locator("按钮OCR", text, region=area, mode=mode, confidence=.55),
    )


@pytest.mark.parametrize("app,limit,mode", [("toutiao_lite", 2, "contains"), ("wukong_browser", 4, "exact")])
def test_timed_rewards_reenter_each_time_and_keep_app_specific_matching(app, limit, mode):
    plugin = create_default_registry().get(app)
    task = plugin.workflow.extra_steps(None)[0].handler.__self__
    assert isinstance(task, TimedRewardTask)
    assert task.pending.locators[-1].options["mode"] == mode
    context = Mock()
    navigate = Mock(return_value=True)
    result = replace(task, task_page=navigate).run(context)
    assert result.outputs == {"claimed_count": limit, "reward_state": "unconfirmed"}
    assert navigate.call_count == limit
    assert context.actions.press.call_args_list == [call(SystemKey.BACK)] * limit
    context.record_reward.assert_not_called()


@pytest.mark.parametrize("navigation,taps,status", [
    ([False], [], WorkflowStatus.RETRYABLE_FAILURE),
    ([True], [False], WorkflowStatus.SKIPPED),
    ([True, False], [True], WorkflowStatus.PARTIAL),
])
def test_timed_reward_distinguishes_failure_from_no_entry(navigation, taps, status):
    context = Mock()
    context.actions.tap_target.side_effect = taps
    result = TimedRewardTask(Mock(side_effect=navigation), Mock(), 4, "计时红包").run(context)
    assert result.status is status
    assert context.actions.press.call_count == sum(taps)


@pytest.mark.parametrize("tap", [True, False, RuntimeError("设备中断")])
def test_daily_submission_is_saved_before_input_and_cannot_be_replayed(tap):
    context, session, _ = setup(lambda _: (label("claim", "领取"),))
    button = context.actions.resolve(target("claim", text_locator("按钮", "领取")), timeout=0).target

    def press(point, duration):
        assert context.daily_action_status("claim") is DailyActionStatus.PENDING_CONFIRMATION
        if isinstance(tap, Exception):
            raise tap
        return ActionResult.success("tap") if tap else ActionResult.failure("tap", "未确认")

    session.tap = Mock(side_effect=press)
    if isinstance(tap, Exception):
        with pytest.raises(RuntimeError, match="设备中断"):
            submit_daily_once(context, "claim", button)
    else:
        assert submit_daily_once(context, "claim", button) is tap
    expected = DailyActionStatus.UNCERTAIN if tap is False else DailyActionStatus.PENDING_CONFIRMATION
    assert context.daily_action_status("claim") is expected
    assert not submit_daily_once(context, "claim", button)
    session.tap.assert_called_once()


def test_failed_daily_persistence_prevents_input():
    context, session, _ = setup(lambda _: (label("claim", "领取"),))
    button = context.actions.resolve(target("claim", text_locator("按钮", "领取")), timeout=0).target
    context.state.set = Mock(side_effect=OSError("写入失败"))
    with pytest.raises(OSError):
        submit_daily_once(context, "claim", button)
    assert session.taps == 0


def test_audio_cleanup_preserves_app_and_reports_failure():
    app = AppIdentity("example", "org.example", "示例")
    step = stop_audio_step(app, app.display_name)
    context = Mock()
    context.session.stop_app.return_value = ActionResult.failure("stop", "offline")
    assert step.task_scope is TaskScope.CLEANUP
    assert step.max_attempts == 2 and not step.allow_interruption_after
    assert step.handler(context).status is WorkflowStatus.RETRYABLE_FAILURE
    context.session.stop_app.assert_called_once_with(app)


def test_step_insertion_is_ordered_and_rejects_ambiguous_anchors():
    base = create_default_registry().get("ximalaya").workflow
    ctx = SimpleNamespace(settings=AppRunSettings("ximalaya"), option=lambda key, default: default)
    def add(name, anchor="浏览内容", after=False):
        return StepInsertion(anchor, StepDefinition(name, name, Mock()), after=after)
    workflow = replace(base, insertions=(add("甲"), add("乙"), add("丙", after=True))).build(ctx)
    assert [step.step_id for step in workflow.steps][2:] == ["甲", "乙", "浏览内容", "丙", "停止应用"]
    for insertion in (add("不存在", "未注册步骤"), add("浏览内容")):
        with pytest.raises(ValueError):
            replace(base, insertions=(insertion,)).build(ctx)
