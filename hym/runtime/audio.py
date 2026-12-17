from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from hym.apps.specs import AudioContentSpec
from hym.core.control import TaskScope
from hym.core.events import EventLevel
from hym.core.models import AppIdentity
from hym.runtime.context import AppContext
from hym.runtime.navigation import NavigationController
from hym.runtime.reward_policy import content_budget
from hym.core.models import WorkflowStatus
from hym.runtime.workflow import StepDefinition, StepOutcome


class AudioPlayback(Protocol):
    """音频播放入口策略，App 可以注入自己的加载与恢复规则。"""

    def ensure_playing(self, context: AppContext, spec: AudioContentSpec) -> bool: ...


@dataclass(frozen=True, slots=True)
class DefaultAudioPlayback:
    """接受正在播放状态，否则点击一次恢复播放。"""

    def ensure_playing(self, context: AppContext, spec: AudioContentSpec) -> bool:
        observation = context.actions.observe_for(
            (spec.resume_target, spec.playing_target, spec.session_marker),
            include_screenshot=False,
        )
        if observation is None or not context.actions.resolve_in(
            spec.session_marker,
            observation,
        ).found:
            return False
        if context.actions.resolve_in(spec.playing_target, observation).found:
            return True
        resume = context.actions.resolve_in(spec.resume_target, observation)
        if not resume.found or resume.target is None:
            return False
        if not context.actions.tap_resolved(resume.target):
            return False
        context.timing.operation_delay()
        return True


@dataclass(frozen=True, slots=True)
class AudioContentTask:
    """运行长时音频会话，并按低频检查点恢复播放。"""

    app: AppIdentity
    spec: AudioContentSpec
    navigation: NavigationController
    playback: AudioPlayback

    def run(self, context: AppContext) -> StepOutcome:
        budget = content_budget(context)
        if not self.navigation.go_home(context, select_tab=True):
            return StepOutcome.failure("音频播放前无法进入首页")
        if not self.playback.ensure_playing(context, self.spec):
            return StepOutcome.failure("没有识别到可播放的音频会话")

        progress = context.step_progress("浏览内容")
        if "target_seconds" not in progress:
            progress.update(
                {
                    "content_kind": "audio",
                    "target_seconds": context.sample_seconds(
                        "audio_session_seconds",
                        600.0,
                        1800.0,
                    ),
                    "elapsed_seconds": 0.0,
                    "recovery_count": 0,
                }
            )
        duration = float(progress["target_seconds"])
        check_interval = max(
            15.0,
            float(context.option("audio_check_interval_seconds", 60.0)),
        )
        context.emit(
            "content.audio.session.started",
            "音频会话开始",
            "音频已开始播放，进入低频状态确认",
            workflow_id="daily",
            step_id="浏览内容",
            status="running",
            data={
                "planned_seconds": round(duration, 2),
                "check_interval_seconds": check_interval,
            },
        )
        elapsed = float(progress.get("elapsed_seconds", 0.0))
        recoveries = int(progress.get("recovery_count", 0))
        while elapsed < duration:
            if not budget.allows():
                break
            wait_seconds = min(check_interval, duration - elapsed)
            if bool(context.option("reward_efficiency_enabled", True)):
                wait_seconds = min(wait_seconds, budget.remaining)
            context.timing.clock.sleep(wait_seconds)
            # 长时任务只检查前台包名，不在正常路径持续解析 UI。
            current = context.actions.observe(include_ui_tree=False, include_screenshot=False)
            playback_state = context.session.media_playback_state(self.app.package_name)
            playback_active = playback_state == 3
            if playback_state is None:
                # 后端不支持媒体状态时，仅在检查点读取一次播放标记。
                playback_active = context.actions.exists(self.spec.playing_target, timeout=1.0)
            if (
                current is not None
                and current.activity.package_name == self.app.package_name
                and playback_active
            ):
                elapsed += wait_seconds
                progress["elapsed_seconds"] = elapsed
                context.reach_safe_point(
                    "content.audio.checkpoint",
                    elapsed_seconds=round(elapsed, 2),
                    target_seconds=round(duration, 2),
                )
                continue
            recoveries += 1
            if recoveries > int(context.option("audio_recovery_limit", 2)):
                context.clear_step_progress("浏览内容")
                return StepOutcome(
                    WorkflowStatus.PARTIAL if elapsed > 0 else WorkflowStatus.NO_PROGRESS,
                    "音频持续未播放，停止恢复并继续其他奖励",
                    {"listened_seconds": round(elapsed, 2), "recovery_count": recoveries},
                )
            context.emit(
                "content.audio.session.recovering",
                "音频会话恢复",
                "音频会话离开目标应用，尝试恢复播放",
                level=EventLevel.WARNING,
                workflow_id="daily",
                step_id="浏览内容",
                status="recovering",
                data={
                    "recovery_count": recoveries,
                    "foreground_package": current.activity.package_name if current else "",
                    "foreground_activity": current.activity.activity_name if current else "",
                },
            )
            if not self.navigation.go_home(context, select_tab=True):
                return StepOutcome.failure("音频会话离开应用且恢复失败")
            if not self.playback.ensure_playing(context, self.spec):
                return StepOutcome.failure("音频会话恢复后无法继续播放")
            progress["elapsed_seconds"] = elapsed
            progress["recovery_count"] = recoveries
            context.reach_safe_point(
                "content.audio.checkpoint",
                elapsed_seconds=round(elapsed, 2),
                target_seconds=round(duration, 2),
            )

        context.clear_step_progress("浏览内容")
        return StepOutcome(
            WorkflowStatus.SUCCESS if elapsed >= duration else WorkflowStatus.PARTIAL,
            "音频浏览会话完成" if elapsed >= duration else "音频浏览达到时间预算，转去领取奖励",
            {"listened_seconds": round(elapsed, 2), "requested_seconds": round(duration, 2),
             "recovery_count": recoveries},
        )


def stop_audio_step(app: AppIdentity, label: str) -> StepDefinition:
    """音频 App 主动选择收尾步骤，确保正常流程结束后停止后台播放。"""
    def stop(context: AppContext) -> StepOutcome:
        result = context.session.stop_app(app)
        if not result.succeeded:
            return StepOutcome.failure(f"停止{label}失败: {result.message}")
        return StepOutcome.success(f"{label}已停止，后台音频已结束")

    return StepDefinition(
        "停止应用", f"停止{label}", stop, max_attempts=2,
        capture_on_failure=False, allow_interruption_after=False, task_scope=TaskScope.CLEANUP,
    )
