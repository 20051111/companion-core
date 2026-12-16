"""CC-01: exercise real host/worker scheduling without threads or wall-clock waits."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import async_worker
from app.config import AsyncWorkerCfg, ModHostCfg
from app.mod_host import ModHost, Peer


def _host(tmp_path, *, enabled=True):
    return ModHost(tmp_path, SimpleNamespace(mod_host=ModHostCfg(enabled=enabled)))


def _worker(monkeypatch, host, *, enabled=True):
    core = SimpleNamespace(
        config=SimpleNamespace(async_worker=AsyncWorkerCfg(enabled=enabled)),
        mod_host=host,
        pager=SimpleNamespace(periodic_drain=lambda: None),
    )
    worker = async_worker.AsyncWorker(core, is_busy=lambda: True)
    # Run through t=1s inclusive: every one-second job is due exactly once.
    now = 0

    def wait(seconds):
        nonlocal now
        delta = round(seconds * 1_000_000_000)
        assert delta > 0
        now += delta
        return now > 1_000_000_000

    monkeypatch.setattr(async_worker, 'time', SimpleNamespace(monotonic_ns=lambda: now))
    monkeypatch.setattr(worker._stop_event, 'wait', wait)
    return worker


def _mod(callback, **hooks):
    return SimpleNamespace(scheduled_jobs=lambda: ((1, callback),), **hooks)


@pytest.mark.parametrize('partial_failure', [False, True])
def test_same_tick_peer_reads_new_snapshot(tmp_path, monkeypatch, caplog, partial_failure):
    host = _host(tmp_path)
    peer = Peer(host, 'reader')
    live = {'items': []}
    seen = []

    def update():
        live['items'].append('new')
        if partial_failure:
            raise RuntimeError('after write')

    def read():
        snapshot = peer.peer_state('writer')
        seen.append(snapshot)
        snapshot['items'].append('reader only')
        seen.append(peer.peer_state('writer'))

    host._modules.update(writer=_mod(update, exposed_state=lambda: live), reader=_mod(read))
    host.call_hook('on_process_start')
    assert peer.peer_state('writer') == {'items': []}
    first, second = host.scheduled_jobs()
    assert first[1] is update and second[1] is read
    _worker(monkeypatch, host)._run()

    # Worker enablement belongs to the worker, not the mod_host-only config.
    assert 'mod state refresh after scheduled job failed' not in caplog.text
    assert seen == [{'items': ['new', 'reader only']}, {'items': ['new']}]
    assert live == {'items': ['new']}
    live['items'].clear()
    assert peer.peer_state('writer') == {'items': ['new']}


def test_failed_exposure_keeps_previous_snapshot_and_other_mod_refreshes(tmp_path, monkeypatch):
    host = _host(tmp_path)
    live = {'version': 0}
    seen = []

    def flaky():
        if live['version']:
            raise ValueError('unavailable')
        return live

    def observe():
        seen.append((host.peer_state('flaky'), host.peer_state('healthy')))

    host._modules.update(
        flaky=SimpleNamespace(exposed_state=flaky),
        healthy=_mod(lambda: live.update(version=1), exposed_state=lambda: live),
        reader=_mod(observe),
    )
    host.call_hook('on_process_start')
    _worker(monkeypatch, host)._run()
    assert seen == [({'version': 0}, {'version': 1})]
    assert host.peer_state('flaky') == {'version': 0}


def test_refresh_failure_does_not_stop_next_job(tmp_path, monkeypatch):
    host = _host(tmp_path)
    order = []
    host._modules.update(first=_mod(lambda: order.append(1)), second=_mod(lambda: order.append(2)))

    def fail(*args, **kwargs):
        order.append('refresh')
        raise RuntimeError('refresh failed')

    monkeypatch.setattr(host, '_refresh_after_job', fail)
    _worker(monkeypatch, host)._run()
    assert order == [1, 'refresh', 2, 'refresh']


@pytest.mark.parametrize('mode', ['host_off', 'worker_off', 'empty', 'no_jobs', 'direct'])
def test_inactive_paths_do_not_refresh(tmp_path, monkeypatch, caplog, mode):
    host = _host(tmp_path, enabled=mode != 'host_off')
    expose = Mock(return_value={})
    collect = Mock(return_value=((1, Mock()),) if mode in ('host_off', 'worker_off') else ())
    if mode != 'empty':
        host._modules['idle'] = SimpleNamespace(exposed_state=expose, scheduled_jobs=collect)
    refresh = Mock(wraps=host._refresh_after_job)
    monkeypatch.setattr(host, '_refresh_after_job', refresh)
    worker = _worker(monkeypatch, host, enabled=mode != 'worker_off')
    if mode == 'direct':
        direct = Mock()
        assert worker.register_mod_job(1, direct) is True
    if mode == 'worker_off':
        worker.start()
        assert worker._thread is None
    else:
        worker._run()
    if mode in ('host_off', 'worker_off'):
        collect.assert_not_called()
    if mode == 'direct':
        direct.assert_called_once_with()
    assert worker.mod_job_count == int(mode == 'direct')
    refresh.assert_not_called()
    expose.assert_not_called()
    assert not caplog.records
    assert not list(tmp_path.iterdir())


def test_legacy_host_without_refresh_hook(monkeypatch, caplog):
    callback = Mock()
    _worker(monkeypatch, _mod(callback))._run()
    callback.assert_called_once_with()
    assert not caplog.records


def test_older_job_snapshot_cannot_overwrite_nested_turn_refresh(tmp_path, monkeypatch):
    host = _host(tmp_path)
    live = {'version': 0}
    nested = []

    def expose():
        snapshot = live.copy()
        if snapshot['version'] == 1:
            # Complete a newer sample before the scheduled refresh returns its old one.
            live['version'] = 2
            host.call_hook('on_turn_end')
            nested.append(host.peer_state('writer'))
        return snapshot

    host._modules['writer'] = _mod(lambda: live.update(version=1), exposed_state=expose)
    _worker(monkeypatch, host)._run()
    assert nested == [{'version': 2}]
    assert host.peer_state('writer') == {'version': 2}


def test_reload_during_exposure_cannot_restore_unloaded_state(tmp_path, monkeypatch):
    host = _host(tmp_path)
    events = []

    def expose():
        # Interleave a reload between reading the old module and committing its result.
        host.set_capabilities(frozenset({'changed'}))
        events.append('reloaded')
        return {'stale': True}

    host._modules['old'] = _mod(lambda: events.append('job'), exposed_state=expose)
    _worker(monkeypatch, host)._run()
    assert events == ['job', 'reloaded']
    assert not host._modules
    assert host.peer_state('old') == {}
