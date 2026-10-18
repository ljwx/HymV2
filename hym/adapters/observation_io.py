"""单次只读采集共用截止时间，不启动无法取消的后台读线程。"""
from __future__ import annotations

from contextlib import contextmanager
from time import monotonic


class ObservationReadTimeout(TimeoutError):
    pass


class ReadDeadline:
    def __init__(self, seconds):
        self.deadline = monotonic() + max(0.0, seconds)

    def remaining(self, limit=None):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise ObservationReadTimeout("设备观察读取预算已用完")
        return remaining if limit is None else min(remaining, limit)


class _BoundedTransport:
    def __init__(self, transport, deadline):
        self.transport = transport
        self.deadline = deadline

    def __getattr__(self, key):
        return getattr(self.transport, key)

    def send(self, request, timeout=None):
        from requests.exceptions import Timeout
        try:
            return self.transport.send(request, timeout=self.deadline.remaining(timeout))
        except ObservationReadTimeout:
            raise
        except Timeout as error:
            raise ObservationReadTimeout("应用 UI 树 RPC 读取超时") from error
        except Exception as error:
            # Poco 的 TransportDisconnected 装饰器还会自行重试并固定等 3 秒。
            # 交给适配器统一决定是否重试，不能在库内再次叠加等待。
            raise RuntimeError(f"应用 UI 树 RPC 失败: {error}") from error


@contextmanager
def bounded_poco_read(poco, deadline):
    client = getattr(getattr(poco, "agent", None), "client", None)
    if client is None:
        yield
        return
    transport, timeout = client.transport, client._timeout
    bounded_timeout = deadline.remaining(timeout)
    client.transport = _BoundedTransport(transport, deadline)
    client._timeout = bounded_timeout
    try:
        yield
    finally:
        client.transport, client._timeout = transport, timeout
