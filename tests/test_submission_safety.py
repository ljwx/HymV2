"""不可重复点击的设备输入、回执和补交边界。"""
from dataclasses import replace
from unittest.mock import Mock

import pytest

from hym.apps.app_specs.common import text_target
from hym.apps.app_specs.fanqie_novel import fanqie_novel_spec
from hym.apps.app_specs.kuaishou import KuaishouCheckInTask
from hym.apps.specs import CheckInStageSpec
from hym.core.models import ActivityInfo, WorkflowStatus
from hym.runtime.context import DailyActionStatus, SafetyLimitExceeded
from hym.runtime.navigation_budget import NavigationDeadlineExceeded
from hym.runtime.rewards import CheckInTask
from hym.runtime.rewards.direct import submit_daily_once
from tests.test_slow_navigation_and_signin import label, setup


def _correction_spec(spec):
    return replace(spec, check_in=replace(
        spec.check_in, close_target=None,
        stages=(CheckInStageSpec("提交", (text_target("claim", "提交签到"),)),),
        not_done_targets=(text_target("eligible", "今日可签到"),),
        success_targets=(text_target("done", "今日已签到"),),
    ))


def test_confirmed_submission_survives_a_stale_page_and_preserves_receipt():
    context, session, spec = setup(lambda s: (
        (label("done", "今日已签到"),) if s.taps else (label("claim", "立即签到"),)
    ), check_in_state_timeout_seconds=0)
    navigate = Mock(return_value=True)
    task = KuaishouCheckInTask(spec, navigate)
    assert task.run(context).status is WorkflowStatus.SUCCESS
    confirmed = context.action_records.read("check_in")
    assert confirmed["details"]["evidence"] == "今日已签到"
    assert confirmed["submission_attempts"] == session.taps == 1

    session.nodes = lambda _: (label("stale", "已签到0/14天"), label("claim", "立即签到"))
    assert task.run(context).status is WorkflowStatus.ALREADY_DONE
    assert context.action_records.read("check_in") == confirmed
    assert session.taps == navigate.call_count == 1


@pytest.mark.parametrize("elapsed,cooldown,allowed", [
    (59, None, False), (60, None, True), (61, 120, False), (120, 120, True),
])
def test_first_correction_needs_grace_cooldown_and_fresh_evidence(elapsed, cooldown, allowed):
    context, session, spec = setup(lambda s: (
        (label("done", "今日已签到"),) if s.taps else
        (label("eligible", "今日可签到"), label("claim", "提交签到"))
    ), spec_factory=fanqie_novel_spec, check_in_state_timeout_seconds=0)
    context.mark_daily_action("check_in", DailyActionStatus.PENDING_CONFIRMATION)
    if cooldown is not None:
        context.mark_daily_action("check_in", DailyActionStatus.UNCERTAIN,
                                  confirmation_retry_after=session.clock.now().timestamp() + cooldown)
    session.clock.sleep(elapsed)
    result = CheckInTask(_correction_spec(spec), lambda _: True).run(context)
    record = context.action_records.read("check_in")
    assert session.taps == record["correction_attempts"] == int(allowed)
    assert record["submission_attempts"] == 1 + int(allowed)
    assert (result.status is WorkflowStatus.SUCCESS) == allowed
    if allowed:
        assert result.outputs["evidence_target_id"] == "done"


def test_unknown_legacy_count_cannot_authorize_a_third_input():
    context, session, spec = setup(lambda _: (
        label("eligible", "今日可签到"), label("claim", "提交签到"),
    ), spec_factory=fanqie_novel_spec, check_in_state_timeout_seconds=0)
    context.state.set(context.namespace, context.daily_key("action:check_in"), {
        "status": "uncertain", "updated_at": session.clock.now().isoformat(),
        "details": {"stage_id": "提交", "target_id": "claim"},
    })
    session.clock.sleep(61)
    task = CheckInTask(_correction_spec(spec), lambda _: True)
    assert task.run(context).status is WorkflowStatus.RETRYABLE_FAILURE
    assert session.taps == 0
    session.clock.sleep(1801)
    session.nodes = lambda _: (label("done", "今日已签到"),)
    assert task.run(context).status is WorkflowStatus.SUCCESS
    assert session.taps == 0


@pytest.mark.parametrize("has_receipt", [False, True])
def test_previous_version_interrupted_correction_can_only_read_a_receipt(has_receipt):
    context, session, spec = setup(lambda _: (
        (label("done", "今日已签到"),) if has_receipt else (label("claim", "提交签到"),)
    ), spec_factory=fanqie_novel_spec, check_in_state_timeout_seconds=0)
    context.state.set(context.namespace, context.daily_key("action:check_in"), {
        "schema_version": 1, "status": "not_started", "submission_attempts": 1,
        "correction_attempts": 1, "updated_at": session.clock.now().isoformat(),
    })
    session.clock.sleep(61)
    result = CheckInTask(_correction_spec(spec), lambda _: True).run(context)
    assert session.taps == 0
    assert (result.status is WorkflowStatus.SUCCESS) == has_receipt
    record = context.action_records.read("check_in")
    assert record["submission_attempts"] == record["correction_attempts"] == 1
    assert record["status"] == ("confirmed" if has_receipt else "uncertain")


@pytest.mark.parametrize("after_proof", ["gone", "late_receipt", "limit", "submit"])
def test_correction_is_consumed_only_with_a_new_submission(after_proof):
    def nodes(session):
        if session.observations <= 2:
            return (label("eligible", "今日可签到"),)
        if after_proof == "gone":
            return ()
        if after_proof == "late_receipt" or session.taps:
            return (label("done", "今日已签到"),)
        return (label("claim", "提交签到"),)

    context, session, spec = setup(nodes, spec_factory=fanqie_novel_spec, check_in_state_timeout_seconds=0)
    context.mark_daily_action("check_in", DailyActionStatus.PENDING_CONFIRMATION,
                              stage_id="提交", target_id="claim")
    session.clock.sleep(61)
    task = CheckInTask(_correction_spec(spec), lambda _: True)
    context.start_run_budget()
    writes = []
    save = context.state.set

    def save_state(namespace, key, value):
        if key == context.daily_key("action:check_in"):
            writes.append((value["status"], value["submission_attempts"], value["correction_attempts"]))
        save(namespace, key, value)

    context.state.set = save_state
    if after_proof == "limit":
        context.tap_count = context.safety.max_taps_per_run
        with pytest.raises(SafetyLimitExceeded):
            task.run(context)
    else:
        result = task.run(context)
        if after_proof != "gone":
            assert result.status is WorkflowStatus.SUCCESS
    submitted = int(after_proof == "submit")
    record = context.action_records.read("check_in")
    assert record["submission_attempts"] == 1 + submitted
    assert record["correction_attempts"] == session.taps == submitted
    if submitted:
        assert writes == [("pending_confirmation", 2, 1), ("confirmed", 2, 1)]
        assert record["last_correction"]["evidence_target_id"] == "eligible"
    if after_proof in {"gone", "limit"}:
        assert record["status"] in {"pending_confirmation", "uncertain"}
        context.start_run_budget()
        session.clock.sleep(1900)
        session.nodes = lambda _: (label("claim", "提交签到"),)
        task.run(context)
        assert session.taps == 0


@pytest.mark.parametrize("stage_id,target_id", [("新人签到", "claim"), ("提交", "other")])
def test_correction_cannot_switch_to_another_stage_or_target(stage_id, target_id):
    context, session, spec = setup(lambda s: (
        (label("eligible", "今日可签到"),) if s.observations <= 2 else
        (label("claim", "提交签到"),)
    ), spec_factory=fanqie_novel_spec, check_in_state_timeout_seconds=0)
    context.mark_daily_action("check_in", DailyActionStatus.PENDING_CONFIRMATION,
                              stage_id=stage_id, target_id=target_id)
    session.clock.sleep(61)
    CheckInTask(_correction_spec(spec), lambda _: True).run(context)
    record = context.action_records.read("check_in")
    assert session.taps == record["correction_attempts"] == 0
    assert record["submission_attempts"] == 1
    assert record["details"]["stage_id"] == stage_id
    assert record["details"]["target_id"] == target_id


def test_failed_confirmation_navigation_preserves_submission_identity():
    context, session, spec = setup(lambda _: (label("open", "查看日历"),), check_in_state_timeout_seconds=0)
    spec = replace(spec, check_in=replace(
        spec.check_in, stages=(CheckInStageSpec(
            "打开结果", (text_target("open", "查看日历"),), commit_action=False, reopen_for_confirmation=True,
        ),),
    ))
    context.mark_daily_action("check_in", DailyActionStatus.PENDING_CONFIRMATION,
                              stage_id="原始提交", target_id="claim")
    context.actions.tap_resolved = Mock(return_value=False)
    CheckInTask(spec, lambda _: True).run(context)
    context.actions.tap_resolved.assert_called_once()
    record = context.action_records.read("check_in")
    assert record["details"]["stage_id"] == "原始提交"
    assert record["details"]["target_id"] == "claim"


def test_tap_limit_before_signin_does_not_block_next_run():
    context, session, spec = setup(lambda s: (
        (label("entry", "任务中心"),) if not s.taps else
        (label("claim", "立即签到"),) if s.taps == 1 else (label("done", "今日已签到"),)
    ), max_taps_per_run=1, check_in_state_timeout_seconds=0)
    assert context.actions.tap_target(text_target("entry", "任务中心"))
    task = KuaishouCheckInTask(spec, lambda _: True)
    with pytest.raises(SafetyLimitExceeded):
        task.run(context)
    assert session.taps == 1
    assert context.action_records.read("check_in")["submission_attempts"] == 0

    context.start_run_budget()
    assert task.run(context).status is WorkflowStatus.SUCCESS
    assert session.taps == 2
    assert context.action_records.read("check_in")["submission_attempts"] == 1


def test_expired_navigation_does_not_consume_daily_claim():
    context, session, _ = setup(lambda _: (label("claim", "领取"),))
    button = context.actions.resolve(text_target("claim", "领取"), timeout=0).target
    with context.navigation_budget.scope("任务页", 1):
        session.clock.sleep(1)
        with pytest.raises(NavigationDeadlineExceeded):
            submit_daily_once(context, "claim", button)
    assert session.taps == 0
    assert context.action_records.read("claim")["submission_attempts"] == 0
    assert submit_daily_once(context, "claim", button)
    assert session.taps == 1


@pytest.mark.parametrize("second", ["立即签到", "今日已签到"])
def test_recheck_rejects_another_activity_in_the_same_app(second):
    context, session, spec = setup(lambda s: (
        label("state", "立即签到" if s.observations == 1 else second),
    ), check_in_state_timeout_seconds=0)
    spec = replace(spec, check_in=replace(
        spec.check_in, stages=(CheckInStageSpec(
            "提交", (text_target("claim", "立即签到"),), recheck_before_submit=True,
        ),),
    ))
    observe = session.observe

    def switched(request):
        if session.observations:
            session.activity = ActivityInfo(spec.identity.package_name, "OtherActivity")
        return observe(request)

    session.observe = switched
    result = CheckInTask(spec, lambda _: True).run(context)
    assert result.status is WorkflowStatus.NO_PROGRESS
    assert session.taps == 0
    assert context.daily_action_status("check_in") is DailyActionStatus.NOT_STARTED
