import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from hym.apps.flow_preview import preview_app_flow
from hym.adapters.local import AtomicJsonStateStore
from hym.apps.registry import create_default_registry
from hym.cli import main
from hym.core.app_flow import FlowStepSettings, load_app_flows
from hym.core.config import AppRunSettings, BehaviorSettings, DeviceRunSettings, InterruptionSettings, load_runtime_settings
from hym.core.control import TaskScope
from hym.core.events import InMemoryEventSink
from hym.core.models import ActionResult, AppIdentity, DeviceDescriptor
from hym.runtime.behavior import BehaviorTiming
from hym.runtime.context import AppContext
from hym.runtime.flow_plan import apply_app_flow
from hym.runtime.lease import DeviceLease
from hym.runtime.runner import DeviceWorker
from hym.runtime.workflow import StepDefinition, StepOutcome, WorkflowDefinition, WorkflowExecutor
from hym.testing import DeterministicRandom, FakeClock, InMemoryStateStore


@pytest.fixture
def registry():
    return create_default_registry()


def _write_config(root, flows):
    (root / "flows.json").write_text(json.dumps(flows, ensure_ascii=False), encoding="utf-8")
    raw = {
        "paths": {"app_flows": "flows.json"},
        "devices": [
            {"device_id": name, "options": {"page_wait_seconds": 25, "content_time_budget_seconds": 300},
             "apps": [{"app_id": "kuaishou", "options": {"content_time_budget_seconds": 240}}]}
            for name in ("fast", "slow")
        ],
    }
    config = root / "automation.json"
    config.write_text(json.dumps(raw), encoding="utf-8")
    return config


def test_clear_risk_uses_worker_lease_and_preserves_other_actions(tmp_path, capsys):
    path = _write_config(tmp_path, {"apps": {}})
    data = json.loads(path.read_text())
    data["paths"]["state"] = str(tmp_path / "state")
    path.write_text(json.dumps(data))
    root = load_runtime_settings(path).state_dir
    state = AtomicJsonStateStore(root / "fast.json")
    state.set("fast:kuaishou", "runtime:risk_block", {"kind": "activity_busy"})
    args = ["--config", str(path), "--device", "fast", "--app", "kuaishou", "--clear-risk-block"]
    with DeviceLease(root / ".locks" / "fast.lock"):
        assert main(args) == 3
        assert "已有任务" in capsys.readouterr().out
        assert state.get("fast:kuaishou", "runtime:risk_block")["kind"] == "activity_busy"
        state.set("fast:other", "daily:2026-12-21:action:check_in", {"status": "pending_confirmation"})
    assert main(args) == 0
    assert state.get("fast:kuaishou", "runtime:risk_block") is None
    assert state.get("fast:other", "daily:2026-12-21:action:check_in") == {"status": "pending_confirmation"}


def test_exact_order_and_disabled_steps_preserve_handlers_and_scopes(registry):
    plugin = registry.get("kuaishou")
    original = preview_app_flow(plugin, AppRunSettings("kuaishou")).definition
    settings = AppRunSettings("kuaishou", flow_steps=(
        FlowStepSettings("记录余额"), FlowStepSettings("浏览内容", enabled=False),
        FlowStepSettings("每日签到", max_attempts=2, on_failure="stop"),
    ))
    result = preview_app_flow(plugin, settings).definition

    assert [step.step_id for step in result.steps] == ["启动应用", "处理启动弹窗", "记录余额", "每日签到"]
    before = next(step for step in original.steps if step.step_id == "每日签到")
    after = result.steps[-1]
    assert after.handler == before.handler
    assert after.recovery == before.recovery
    assert after.task_scope is TaskScope.CHECK_IN
    assert after.max_attempts == 2
    assert after.required and not after.continue_on_failure
    assert [step.step_id for step in result.for_scope(TaskScope.CHECK_IN).steps] == [
        "启动应用", "处理启动弹窗", "每日签到",
    ]
    with pytest.raises(ValueError, match="不支持"):
        result.for_scope(TaskScope.MAIN)


@pytest.mark.parametrize("plan", [(), (FlowStepSettings("浏览内容", enabled=False),)])
def test_empty_plan_does_not_launch_or_clean_up_audio(registry, plan):
    assert preview_app_flow(registry.get("fanqie_audio"), AppRunSettings("fanqie_audio", flow_steps=plan)).definition.steps == ()


def test_setup_login_and_audio_cleanup_stay_at_boundaries(registry):
    audio = preview_app_flow(registry.get("baidu_audio"), AppRunSettings(
        "baidu_audio", flow_steps=(FlowStepSettings("每日签到"),),
    )).definition
    assert [step.step_id for step in audio.steps[:3]] == ["启动应用", "处理启动弹窗", "检查登录状态"]
    assert audio.steps[2].required and not audio.steps[2].continue_on_failure
    plugin = registry.get("fanqie_audio")
    original = preview_app_flow(plugin, AppRunSettings("fanqie_audio")).definition
    planned = preview_app_flow(plugin, AppRunSettings("fanqie_audio", flow_steps=(FlowStepSettings("记录余额"),))).definition
    cleanup = tuple(step for step in original.steps if step.task_scope is TaskScope.CLEANUP)
    assert cleanup
    assert planned.steps[-len(cleanup):] == cleanup
    assert [step.step_id for step in planned.steps if step.task_scope not in {TaskScope.SETUP, TaskScope.CLEANUP}] == ["记录余额"]


@pytest.mark.parametrize("name", ["每日签倒", "启动应用", "检查登录状态"])
def test_invalid_or_fixed_step_fails_even_when_disabled(registry, name):
    with pytest.raises(ValueError, match="不支持业务步骤.*可用步骤"):
        preview_app_flow(registry.get("baidu_audio"), AppRunSettings(
            "baidu_audio", flow_steps=(FlowStepSettings(name, enabled=False),),
        ))


def test_explicit_ad_and_post_content_reward_ignore_legacy_probability_gate(registry):
    plugin = registry.get("kuaishou")
    options = {"reward_efficiency_enabled": False, "execute_ad_probability": 0}
    settings = AppRunSettings("kuaishou", options=options, flow_steps=(
        FlowStepSettings("领取浏览后时段奖励"), FlowStepSettings("广告奖励"),
    ))
    result = preview_app_flow(plugin, settings).definition
    assert [step.step_id for step in result.steps][2:] == ["领取浏览后时段奖励", "广告奖励"]
    legacy = preview_app_flow(plugin, replace(settings, flow_steps=None)).definition
    assert "广告奖励" not in [step.step_id for step in legacy.steps]
    assert "领取浏览后时段奖励" not in [step.step_id for step in legacy.steps]


def test_device_options_and_step_inheritance_are_independent(tmp_path):
    flows = {
        "apps": {"kuaishou": {"steps": ["每日签到", "记录余额"], "options": {"content_time_budget_seconds": 60}}},
        "devices": {"slow": {"apps": {"kuaishou": {"options": {"optional_ad_time_budget_seconds": 0}}}}},
    }
    config = _write_config(tmp_path, flows)
    first, second = (device.apps[0] for device in load_runtime_settings(config).devices)
    assert first.flow_steps == second.flow_steps
    assert first.options["content_time_budget_seconds"] == second.options["content_time_budget_seconds"] == 60
    assert "optional_ad_time_budget_seconds" not in first.options
    assert second.options["optional_ad_time_budget_seconds"] == 0
    assert second.options["page_wait_seconds"] == 25

    flows["devices"]["slow"]["apps"]["kuaishou"] = {"steps": [], "options": {"content_time_budget_seconds": 30}}
    _write_config(tmp_path, flows)
    first, second = (device.apps[0] for device in load_runtime_settings(config).devices)
    assert first.flow_steps == (FlowStepSettings("每日签到"), FlowStepSettings("记录余额"))
    assert second.flow_steps == () and second.options["content_time_budget_seconds"] == 30


def test_no_flow_path_keeps_existing_config_compatible(tmp_path):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"devices": [{"device_id": "old", "apps": [{"app_id": "kuaishou"}]}]}))
    assert load_runtime_settings(config).devices[0].apps[0].flow_steps is None


def test_relative_flow_path_uses_same_base_as_other_paths(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "flows.json").write_text('{"apps":{"kuaishou":{"steps":["每日签到"]}}}')
    config = tmp_path / "config" / "automation.json"
    config.write_text(json.dumps({
        "paths": {"app_flows": "config/flows.json"},
        "devices": [{"device_id": "device", "apps": [{"app_id": "kuaishou"}]}],
    }))
    assert load_runtime_settings(config).devices[0].apps[0].flow_steps == (FlowStepSettings("每日签到"),)


@pytest.mark.parametrize("body, message", [
    ({"steps": ["每日签到", "每日签到"]}, "步骤重复"),
    ({"steps": [{"step": "每日签到", "enabled": "false"}]}, "true 或 false"),
    ({"steps": [{"step": "每日签到", "max_attempts": True}]}, "大于零的整数"),
    ({"steps": [{"step": "每日签到", "max_attempts": 0}]}, "大于零的整数"),
    ({"steps": [{"step": "每日签到", "max_attempts": None}]}, "大于零的整数"),
    ({"steps": [{"step": "每日签到", "on_failure": "ignore"}]}, "continue 或 stop"),
    ({"steps": [{"step": "每日签到", "enabeld": False}]}, "未知字段"),
    ({"stpes": ["每日签到"]}, "未知字段"),
    ({"steps": None}, "必须是列表"),
    ({"steps": [""]}, "非空步骤名"),
    ({"options": []}, "JSON 对象"),
    ({"options": {"content_time_budget_seconds": -1}}, "非负有限数"),
])
def test_malformed_flow_rejected_while_loading(tmp_path, body, message):
    with pytest.raises(ValueError, match=message):
        load_runtime_settings(_write_config(tmp_path, {"apps": {"kuaishou": body}}))


@pytest.mark.parametrize("flows, message", [
    ({"apps": {"kuaisou": {"steps": []}}}, "未配置的应用"),
    ({"devices": {"sloow": {"apps": {}}}}, "未配置的设备"),
    ({"devices": {"slow": {"apps": {"douyin": {}}}}}, "未配置应用"),
    ({"app": {}}, "未知字段"),
])
def test_typo_in_device_or_app_never_silently_ignored(tmp_path, flows, message):
    with pytest.raises(ValueError, match=message):
        load_runtime_settings(_write_config(tmp_path, flows))


def test_missing_flow_file_is_an_error_instead_of_running_defaults(tmp_path):
    config = _write_config(tmp_path, {})
    config_path = tmp_path / "flows.json"
    config_path.unlink()
    with pytest.raises(ValueError, match="无法读取 App 流程文件"):
        load_runtime_settings(config)


def test_reorder_stop_and_retry_options_reach_actual_executor():
    calls = []

    def failed(_):
        calls.append("签到")
        return StepOutcome.failure("入口未找到")

    definition = WorkflowDefinition("daily", "测试", (
        StepDefinition("余额", "余额", lambda _: calls.append("余额") or StepOutcome.success()),
        StepDefinition("签到", "签到", failed, capture_on_failure=False),
    ))
    context = AppContext(
        app=AppIdentity("app", "com.example", "测试"), settings=AppRunSettings("app"),
        session=SimpleNamespace(descriptor=DeviceDescriptor("device")),
        timing=BehaviorTiming(BehaviorSettings(), FakeClock(), DeterministicRandom()),
        random_source=DeterministicRandom(), state=InMemoryStateStore(),
        events=InMemoryEventSink(), diagnostics=SimpleNamespace(),
    )
    plan = (FlowStepSettings("签到", max_attempts=2, on_failure="stop"), FlowStepSettings("余额"))
    workflow = apply_app_flow(definition, plan)
    result = WorkflowExecutor().run(context, workflow.workflow_id, workflow.display_name, workflow.steps)
    assert calls == ["签到", "签到"]
    assert [step.step_id for step in result.steps] == ["签到"]
    calls.clear()
    workflow = apply_app_flow(definition, (replace(plan[0], on_failure="continue"), plan[1]))
    WorkflowExecutor().run(context, workflow.workflow_id, workflow.display_name, workflow.steps)
    assert calls == ["签到", "签到", "余额"]


def test_duplicate_steps_rejected_for_programmatic_settings():
    definition = WorkflowDefinition("daily", "测试", (StepDefinition("签到", "签到", Mock()),))
    with pytest.raises(ValueError, match="步骤重复"):
        apply_app_flow(definition, (FlowStepSettings("签到"), FlowStepSettings("签到")))


def test_cli_preview_uses_final_device_override_and_never_starts_workers(tmp_path, capsys):
    config = _write_config(tmp_path, {
        "apps": {"kuaishou": {"steps": ["每日签到", "记录余额"]}},
        "devices": {"slow": {"apps": {"kuaishou": {"steps": ["记录余额"]}}}},
    })
    with patch("hym.cli.run_device_from_config") as direct, patch("hym.cli.run_supervised") as supervised:
        assert main(["--config", str(config), "--show-flows", "--device", "slow", "--app", "kuaishou"]) == 0
    direct.assert_not_called()
    supervised.assert_not_called()
    output = capsys.readouterr().out
    assert "slow / kuaishou" in output and "fast / kuaishou" not in output
    assert "执行: 启动应用 → 处理启动弹窗 → 记录余额" in output
    assert "浏览预算: 240 秒/轮" in output


@pytest.mark.parametrize("mode", [["--check-config"], ["--once"], ["--once", "--direct"]])
def test_cli_invalid_step_fails_before_dispatch(tmp_path, mode):
    config = _write_config(tmp_path, {"apps": {"kuaishou": {"steps": ["每日签倒"]}}})
    with patch("hym.cli.run_device_from_config") as direct, patch("hym.cli.run_supervised") as supervised:
        with pytest.raises(ValueError, match="每日签倒"):
            main(["--config", str(config), *mode])
    direct.assert_not_called()
    supervised.assert_not_called()


def test_worker_preflight_fails_before_event_sink_or_device_session(registry):
    device = DeviceRunSettings(DeviceDescriptor("slow"), (AppRunSettings("kuaishou", flow_steps=(FlowStepSettings("写错了"),)),))
    with patch("hym.runtime.runner.create_worker_event_sink") as sink, patch("hym.runtime.runner.DeviceSession") as session:
        with pytest.raises(ValueError, match="写错了"):
            DeviceWorker(SimpleNamespace(), device, registry)
    sink.assert_not_called()
    session.assert_not_called()


def test_direct_default_device_preflight_ignores_other_devices_flow(tmp_path):
    config = _write_config(tmp_path, {
        "apps": {"kuaishou": {"steps": ["每日签到"]}},
        "devices": {"slow": {"apps": {"kuaishou": {"steps": ["写错了"]}}}},
    })
    with patch("hym.cli.run_device_from_config", return_value=0) as run:
        assert main(["--config", str(config), "--once", "--direct"]) == 0
    assert run.call_args.args[1] == "fast"


def test_all_shipped_reward_flows_preserve_current_default_steps(registry):
    root = Path(__file__).resolve().parents[1]
    raw = json.loads((root / "config" / "app-flows.json").read_text(encoding="utf-8"))
    assert set(raw["apps"]) == set(registry.app_ids())
    configured = {"device": set(registry.app_ids())}
    configured.update({
        device.descriptor.device_id: {app.app_id for app in device.apps}
        for device in load_runtime_settings(root / "config" / "automation.json").devices
    })
    flows = load_app_flows(root / "config" / "app-flows.json", configured)
    for app_id in registry.app_ids():
        plugin = registry.get(app_id)
        flow = flows.for_app("device", app_id)
        old = preview_app_flow(plugin, AppRunSettings(app_id, options=flow.options)).definition
        new = preview_app_flow(plugin, AppRunSettings(app_id, options=flow.options, flow_steps=flow.steps)).definition
        def signature(step):
            return (step.step_id, step.task_scope, step.required, step.max_attempts,
                    step.continue_on_failure, step.handler.__qualname__)

        assert [signature(step) for step in new.steps] == [signature(step) for step in old.steps], app_id


def test_empty_flow_skips_worker_job_and_does_not_consume_daily_run_limit():
    worker = object.__new__(DeviceWorker)
    worker.settings = SimpleNamespace(interruptions=InterruptionSettings(enabled=False))
    worker.clock, worker.random = FakeClock(), DeterministicRandom()
    worker.device_settings = SimpleNamespace(apps=(AppRunSettings("kuaishou", flow_steps=()),))
    worker.session = SimpleNamespace(descriptor=DeviceDescriptor("device"), unlock=lambda: ActionResult.success("unlock"))
    worker.state, worker.registry, worker._create_context = Mock(), Mock(), Mock()
    worker._pending_risk_blocks = {}
    worker._emit_worker_event = Mock()
    worker._finish_cycle = Mock(return_value=0)

    assert worker._run_cycle() == "success"
    worker.state.get.assert_not_called()
    worker.state.set.assert_not_called()
    worker.registry.get.assert_not_called()
    worker._create_context.assert_not_called()
    assert worker._finish_cycle.call_args.args[0] == []
    events = worker._emit_worker_event.call_args_list
    assert events[-1].kwargs["data"]["app_skipped"] == 1


def test_independent_plugin_does_not_silently_ignore_requested_flow():
    plugin = SimpleNamespace(build_workflow=Mock())
    with pytest.raises(ValueError, match="独立流程配置"):
        preview_app_flow(plugin, AppRunSettings("independent", flow_steps=()))
    plugin.build_workflow.assert_not_called()
