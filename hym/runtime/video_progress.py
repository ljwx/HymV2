"""复用已有观察核对翻页，仅在同一内容未变化时等待和重试。"""

from dataclasses import dataclass

from hym.apps.specs import VideoContentSpec
from hym.core.events import EventLevel
from hym.core.models import Observation
from hym.core.targets import LocatorKind
from hym.runtime.context import AppContext


@dataclass(slots=True)
class VideoAdvanceGuard:
    spec: VideoContentSpec
    previous: tuple[tuple[str, str], ...] | None = None

    def identity(self, context: AppContext, observation: Observation):
        values = []
        nodes = {node.node_id: node for node in observation.ui_nodes}
        for target in self.spec.item_identity_targets:
            result = context.actions.resolve_in(target, observation)
            if not result.found or result.target is None:
                continue
            node = nodes.get(result.target.metadata.get("node_id"))
            # 容器 ID 本身不代表内容变化；无文本时不做虚假的翻页判断。
            text = (node.text or node.description) if node is not None else None
            if node is None and any(
                locator.strategy_id == result.target.strategy_id and locator.kind is LocatorKind.OCR_TEXT
                for locator in target.locators
            ):
                # 仅复用本次观察已有截图中的指定稳定文案，不额外截图或使用画面像素变化。
                text = result.target.evidence
            if text:
                values.append((target.target_id, text.strip()))
        return tuple(values) or None

    def accept(self, context: AppContext, observation: Observation, *, swiped: bool):
        current = self.identity(context, observation)
        if not swiped or current is None or self.previous is None or current != self.previous:
            self.previous = current
            return observation

        context.emit(
            "content.swipe.unchanged", "滑动后内容未变化",
            "滑动指令已发送，但内容身份未变化，等待加载后有限重试",
            level=EventLevel.WARNING, workflow_id="daily", step_id="浏览内容", status="recovering",
        )
        timeout = max(0.0, float(context.option("video_advance_timeout_seconds", 4.0)))

        def changed(fresh):
            if fresh.activity.package_name != context.app.package_name:
                return None
            identity = self.identity(context, fresh)
            return (fresh, identity) if identity is not None and identity != self.previous else None

        for attempt in range(2):
            result = context.actions.wait_until(self.spec.item_identity_targets, changed, timeout=timeout)
            if result is not None:
                self.previous = result[1]
                return result[0]
            if attempt == 0 and not context.actions.swipe_up():
                break
        context.emit(
            "content.swipe.no_progress", "滑动无进展",
            "等待和重试后仍是同一内容，本次不计入浏览数量",
            level=EventLevel.WARNING, workflow_id="daily", step_id="浏览内容", status="no_progress",
        )
        return None
