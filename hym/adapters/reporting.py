from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from hym.core.config import ReportingSettings
from hym.core.events import AutomationEvent, EventFilter, to_jsonable
from hym.core.models import AppIdentity, DeviceDescriptor


RequestSender = Callable[[str, str, Mapping[str, str], bytes], bytes]


class DurableHttpEventSink:
    """先持久化再批量上报，网络异常不会阻断设备任务。"""

    def __init__(
        self,
        settings: ReportingSettings,
        queue_path: str | Path,
        device: DeviceDescriptor,
        apps: Iterable[AppIdentity],
        *,
        event_filter: EventFilter | None = None,
        sender: RequestSender | None = None,
        background: bool = True,
    ) -> None:
        self.settings = settings
        self.queue_path = Path(queue_path)
        self.device = device
        self.apps = tuple(apps)
        self._filter = event_filter
        self._sender = sender or self._send_request
        self._lock = threading.Lock()
        self._upload_lock = threading.Lock()
        self._background = background
        self._worker: threading.Thread | None = None
        self._last_error = ""
        self._next_retry_at = 0.0

    def emit(self, event: AutomationEvent) -> None:
        if self._filter is not None and not self._filter.accepts(event):
            return
        # 连接阶段尚未建立任务轮次，只保留在本地日志，不进入运行中心。
        if not event.cycle_id:
            return
        payload = json.dumps(to_jsonable(event), ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self.queue_path.parent.mkdir(parents=True, exist_ok=True)
            with self.queue_path.open("a", encoding="utf-8") as file:
                file.write(payload)
                file.write("\n")
                file.flush()
            if time.monotonic() < self._next_retry_at:
                return
            if self._background:
                if self._worker is None or not self._worker.is_alive():
                    self._worker = threading.Thread(target=self._try_flush, daemon=True)
                    self._worker.start()
                return
        self._try_flush()

    def _try_flush(self) -> None:
        try:
            self.flush()
            self._last_error = ""
            self._next_retry_at = 0.0
        except Exception as error:
            self._next_retry_at = time.monotonic() + self.settings.retry_interval_seconds
            message = str(error)
            if message != self._last_error:
                print(f"运行数据上报暂时失败，已保留本地队列: {message}", file=sys.stderr)
                self._last_error = message

    def flush(self) -> None:
        """供测试和退出钩子显式触发；失败时保留原队列。"""

        with self._upload_lock:
            self._flush()

    def close(self, timeout_seconds: float = 5.0) -> None:
        """退出前有界补传尾部；与已有上传串行，超时仍保留本地队列。"""
        # 不能只 join 旧线程：它可能刚读到空队列，最后一个 emit 随后才追加。
        # 新收尾线程经过同一上传锁，再检查一次队列，覆盖这个退出竞态。
        worker = threading.Thread(target=self._try_flush, daemon=True)
        with self._lock:
            self._worker = worker
            worker.start()
        worker.join(timeout=max(0.0, timeout_seconds))
        if worker.is_alive():
            print("运行数据上报收尾达到等待上限，未确认记录仍保留在本地队列", file=sys.stderr)

    def _flush(self) -> None:
        while True:
            with self._lock:
                lines = self._read_lines()
            if not lines:
                return
            batch_lines = lines[: self.settings.batch_size]
            events = [event for line in batch_lines if (event := json.loads(line)).get("cycle_id")]
            if events:
                self._upload_events(events)
                if self.settings.upload_artifacts:
                    self._upload_artifacts(events)
            # 网络请求期间仍允许业务线程追加事件；只移除已确认的队列前缀。
            with self._lock:
                current = self._read_lines()
                if current[:len(batch_lines)] != batch_lines:
                    raise RuntimeError("上报队列已被其他进程修改，保留本地数据")
                self._rewrite_lines(current[len(batch_lines):])

    def _upload_events(self, events: list[dict[str, Any]]) -> None:
        request = {
            "schema_version": "1.0",
            "source": "hym",
            "device": {
                "device_id": self.device.device_id,
                "platform": self.device.platform,
                "model": self.device.model,
                "metadata": to_jsonable(self.device.metadata),
            },
            "apps": [
                {
                    "app_id": app.app_id,
                    "display_name": app.display_name,
                    "package_name": app.package_name,
                    "capabilities": list(app.metadata.get("capabilities", ())),
                    "metadata": to_jsonable(app.metadata),
                }
                for app in self.apps
            ],
            "events": events,
        }
        self._sender(
            "POST",
            f"{self.settings.server_url.rstrip('/')}/api/v1/automation/ingest/events",
            self._headers("application/json"),
            json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        )

    def _upload_artifacts(self, events: list[dict[str, Any]]) -> None:
        for event in events:
            for artifact in event.get("artifacts", ()):
                path = Path(str(artifact.get("uri", "")))
                if not path.is_file():
                    continue
                headers = self._headers(str(artifact.get("media_type") or "application/octet-stream"))
                sha256 = artifact.get("sha256")
                if sha256:
                    headers["X-Content-SHA256"] = str(sha256)
                self._sender(
                    "PUT",
                    f"{self.settings.server_url.rstrip('/')}/api/v1/automation/ingest/artifacts/{artifact['artifact_id']}",
                    headers,
                    path.read_bytes(),
                )

    def _headers(self, content_type: str) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "Content-Type": content_type,
            "X-JDCR-Automation-Key": self.settings.ingest_key,
        }

    def _send_request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes,
    ) -> bytes:
        request = Request(url, data=body, headers=dict(headers), method=method)
        try:
            with urlopen(request, timeout=self.settings.timeout_seconds) as response:
                return response.read()
        except HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"服务器返回 HTTP {error.code}: {detail[:300]}") from error
        except URLError as error:
            raise RuntimeError(f"无法连接运行数据服务器: {error.reason}") from error

    def _read_lines(self) -> list[str]:
        if not self.queue_path.exists():
            return []
        return [line for line in self.queue_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _rewrite_lines(self, lines: list[str]) -> None:
        if not lines:
            self.queue_path.unlink(missing_ok=True)
            return
        temporary = self.queue_path.with_suffix(self.queue_path.suffix + ".tmp")
        temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(temporary, self.queue_path)
