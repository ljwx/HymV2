"""退出时送达尾部事件，服务器慢或离线时保留原始队列。"""
from contextlib import nullcontext
import json
import threading
from time import monotonic
from types import SimpleNamespace

import pytest

from hym.adapters.events import CompositeEventSink
from hym.adapters.reporting import DurableHttpEventSink
from hym.core.config import ReportingSettings
from hym.core.events import AutomationEvent
from hym.core.models import DeviceDescriptor
from hym.runtime.runner import DeviceWorker


def sink_for(queue, sender):
    return DurableHttpEventSink(ReportingSettings(enabled=True, server_url='http://server', ingest_key='test'),
                                queue, DeviceDescriptor('phone'), (), sender=sender)


def event(identifier):
    return AutomationEvent(event_type='runtime.cycle.finished', event_id=identifier,
                           trace_id='trace', device_id='phone', cycle_id='cycle')


def test_close_delivers_the_tail_after_an_inflight_upload(tmp_path):
    entered, release = threading.Event(), threading.Event()
    uploaded = []
    def send(method, url, headers, body):
        entered.set()
        assert release.wait(2)
        uploaded.extend(e['event_id'] for e in json.loads(body)['events'])
        return b'{}'
    queue = tmp_path / 'queue.jsonl'
    sink = sink_for(queue, send)
    sink.emit(event('first'))
    assert entered.wait(2)
    sink.emit(event('tail'))
    release.set()
    sink.close(timeout_seconds=2)
    assert uploaded == ['first', 'tail']
    assert not queue.exists()


def test_close_has_a_deadline_and_retains_unacknowledged_events(tmp_path):
    entered, release = threading.Event(), threading.Event()
    def send(*args):
        entered.set()
        assert release.wait(2)
        return b'{}'
    queue = tmp_path / 'queue.jsonl'
    sink = sink_for(queue, send)
    sink.emit(event('tail'))
    assert entered.wait(2)
    try:
        started = monotonic()
        sink.close(timeout_seconds=.01)
        assert monotonic() - started < 1
        assert json.loads(queue.read_text())['event_id'] == 'tail'
    finally:
        release.set()
        sink.flush()
        sink._worker.join(2)


def test_close_preserves_events_when_the_server_is_offline(tmp_path):
    def offline(*args):
        raise RuntimeError('offline')
    queue = tmp_path / 'queue.jsonl'
    sink = sink_for(queue, offline)
    sink.emit(event('tail'))
    sink.close(timeout_seconds=2)
    assert json.loads(queue.read_text())['event_id'] == 'tail'


@pytest.mark.parametrize('mode', ['success', 'connect_failed', 'cycle_failed'])
def test_worker_closes_reporting_after_device_cleanup_before_releasing_the_lease(mode):
    operations = []
    class Lease:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            operations.append('release_lease')
    worker = object.__new__(DeviceWorker)
    worker.lease = Lease()
    worker.session = SimpleNamespace(connect=lambda: mode != 'connect_failed',
                                     close=lambda: operations.append('device_closed'))
    worker.events = CompositeEventSink((SimpleNamespace(emit=lambda e: None), SimpleNamespace(
        close=lambda: operations.append('reporting_closed'),
    )))
    def cycle(**kwargs):
        if mode == 'cycle_failed':
            raise RuntimeError('cycle failed')
        return 'success'
    worker._run_cycle = cycle
    with pytest.raises(RuntimeError, match='cycle failed') if mode == 'cycle_failed' else nullcontext():
        result = worker.run(once=True)
        assert result == (2 if mode == 'connect_failed' else 0)
    assert operations == ([] if mode == 'connect_failed' else ['device_closed']) + [
        'reporting_closed', 'release_lease',
    ]
