"""CC-01: fake-clock scheduling and event-ordered concurrent state refreshes."""

import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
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


class _CopyOnce:
    def __init__(self, error):
        self.error = error
        self.calls = 0

    def __deepcopy__(self, memo):
        self.calls += 1
        if self.calls > 1:
            raise self.error
        return self


class _FaultyExposure:
    def __init__(self, stage, error):
        self.stage = stage
        self.error = error
        self.armed = False
        self.failed_lookups = 0
        self.traps = []

    @property
    def exposed_state(self):
        if self.armed and self.stage == 'lookup':
            self.failed_lookups += 1
            raise self.error
        return self.sample

    def sample(self):
        if not self.armed:
            return {'version': 0}
        if self.stage == 'callback':
            raise self.error
        if self.stage == 'late_copy':
            trap = _CopyOnce(self.error)
            self.traps.append(trap)
            return {'nested': [({'item': trap},)]}
        return {'nested': self}

    def __deepcopy__(self, memo):
        raise self.error


@pytest.mark.parametrize('stage', ['lookup', 'callback', 'deepcopy', 'late_copy'])
@pytest.mark.parametrize('error_type', [RuntimeError, SystemExit, AttributeError])
def test_sample_failure_isolated_per_refresh(tmp_path, monkeypatch, caplog, stage, error_type):
    host = _host(tmp_path)
    secret = 'sk-' + 'sensitive' * 4
    faulty = _FaultyExposure(stage, error_type(secret))
    live = {'version': 0}
    seen = []

    def update():
        live['version'] = 1
        faulty.armed = True

    def observe():
        seen.append((host.peer_state('faulty'), host.peer_state('healthy')))
        assert host.peer_state('faulty') == {'version': 0}
        # The reader job also triggers a refresh; inject only one failure per run.
        faulty.armed = False

    host._modules.update(
        faulty=faulty,
        healthy=_mod(update, exposed_state=lambda: live, on_turn_end=lambda: 'continued'),
        reader=_mod(observe),
    )
    host.call_hook('on_process_start')
    assert host.peer_state('faulty') == {'version': 0}
    # The reader has no exposed_state hook and must be skipped silently.
    assert host.peer_state('reader') == {}
    assert not caplog.records

    def assert_single_failure():
        assert len(caplog.records) == 1
        record = caplog.records[0]
        assert record.levelno == logging.ERROR
        assert 'mods.faulty.exposed_state' in record.getMessage()
        assert secret not in caplog.text
        assert secret not in repr(record.args)
        assert record.args == ('faulty',)
        assert isinstance(record.exc_info, tuple) and len(record.exc_info) == 3
        kind, safe, trace = record.exc_info
        assert kind is type(safe) is Exception
        assert safe is not faulty.error
        assert trace is None and safe.__traceback__ is None
        assert safe.__cause__ is None and safe.__context__ is None
        assert safe.args == ('***',)
        assert secret not in repr(safe.args)
        assert secret not in logging.Formatter().format(record)

    caplog.clear()
    _worker(monkeypatch, host)._run()
    assert seen == [({'version': 0}, {'version': 1})]
    assert_single_failure()
    if stage == 'lookup':
        assert faulty.failed_lookups == 1
    if stage == 'late_copy':
        assert [trap.calls for trap in faulty.traps] == [1]

    caplog.clear()
    faulty.armed = True
    live['version'] = 2
    assert host.call_hook('on_turn_end') == ('continued',)
    assert host.peer_state('faulty') == {'version': 0}
    assert host.peer_state('healthy') == {'version': 2}
    assert_single_failure()
    if stage == 'lookup':
        assert faulty.failed_lookups == 2
    if stage == 'late_copy':
        assert host.peer_state('faulty') == {'version': 0}
        assert [trap.calls for trap in faulty.traps] == [1, 1]


@pytest.mark.parametrize('case', ['key', 'root', 'dict', 'list', 'tuple', 'scalar', 'cycle'])
def test_invalid_snapshot_preserves_last_good_value(tmp_path, caplog, case):
    host = _host(tmp_path)
    current = {'version': 1}
    host._modules['writer'] = SimpleNamespace(exposed_state=lambda: current)
    host.call_hook('on_process_start')
    assert host.peer_state('writer') == {'version': 1}

    class PretendScalar(type):
        __hash__ = type.__hash__

        def __eq__(cls, other):
            return True

    class UnsafeKey(metaclass=PretendScalar):
        __class__ = property(lambda self: str)

        def __deepcopy__(self, memo):
            return self

    if case == 'key':
        current = {'nested': {UnsafeKey(): 'value'}}
    elif case == 'cycle':
        current = {'nested': []}
        current['nested'].append((current,))
    else:
        base = {'root': dict, 'dict': dict, 'list': list, 'tuple': tuple, 'scalar': str}[case]
        subclass = type('Custom', (base,), {})
        current = subclass() if case == 'root' else {'nested': subclass()}

    host.call_hook('on_turn_end')
    assert host.peer_state('writer') == {'version': 1}
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelno == logging.ERROR and record.args == ('writer',)
    assert record.exc_info[1].args == ('***',) and record.exc_info[2] is None


def test_shared_nested_plain_values_are_detached(tmp_path, caplog):
    host = _host(tmp_path)
    shared = [None, True, 1, 2.5, 'text']

    class Borrowed:
        def __deepcopy__(self, memo):
            return shared  # A successful copy hook can still retain the returned list.

    borrowed = Borrowed()
    current = {'left': borrowed, 'right': ({'items': borrowed},)}
    host._modules['writer'] = SimpleNamespace(exposed_state=lambda: current)
    host.call_hook('on_process_start')
    shared.append(_CopyOnce(SystemExit()))
    first = host.peer_state('writer')
    assert first['left'] == [None, True, 1, 2.5, 'text']
    assert first['left'] is first['right'][0]['items']
    first['left'].clear()
    assert host.peer_state('writer')['right'][0]['items'] == [None, True, 1, 2.5, 'text']
    assert not caplog.records


def test_dynamic_exposed_state_is_sampled(tmp_path, caplog):
    host = _host(tmp_path)

    class Dynamic:
        def __getattr__(self, name):
            if name == 'exposed_state':
                return lambda: {'version': 1}
            raise AttributeError(name)

    host._modules['dynamic'] = Dynamic()
    host.call_hook('on_turn_end')
    assert host.peer_state('dynamic') == {'version': 1}
    assert not caplog.records


@pytest.mark.parametrize('stage', ['lookup', 'callback', 'deepcopy'])
def test_sample_propagates_keyboard_interrupt(tmp_path, stage):
    host = _host(tmp_path)
    faulty = _FaultyExposure(stage, KeyboardInterrupt())
    faulty.armed = True
    host._modules['faulty'] = faulty
    with pytest.raises(KeyboardInterrupt):
        host.call_hook('on_turn_end')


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


def test_disabled_host_skips_state_access_and_io(tmp_path, monkeypatch, caplog):
    host = _host(tmp_path, enabled=False)
    lookup = Mock(return_value=Mock())

    class Idle:
        exposed_state = property(lookup)

    host._modules['idle'] = Idle()
    refresh = Mock(wraps=host._state_cache.refresh)
    monkeypatch.setattr(host._state_cache, 'refresh', refresh)
    caplog.set_level(logging.DEBUG)
    io_calls = Mock()
    with monkeypatch.context() as guard:
        for method in ('open', 'stat', 'mkdir', 'iterdir'):
            guard.setattr(Path, method, getattr(io_calls, method))
        guard.setattr('builtins.open', io_calls.builtin_open)
        host._refresh_after_job()
        assert host.call_hook('on_turn_end') == ()
        assert host.peer_state('idle') == {}
        host.close()
    lookup.assert_not_called()
    refresh.assert_not_called()
    assert not io_calls.mock_calls
    assert not caplog.records
    assert not list(tmp_path.iterdir())


def test_close_suspends_sampling_but_keeps_hooks_until_reload(tmp_path, caplog):
    host = _host(tmp_path)
    expose = Mock(return_value={'version': 1})
    host._modules['writer'] = SimpleNamespace(exposed_state=expose, on_turn_end=lambda: 'continued')
    host.call_hook('on_process_start')
    assert host.peer_state('writer') == {'version': 1}

    host.close()
    assert host.peer_state('writer') == {}
    host._refresh_after_job()
    assert host.call_hook('on_turn_end') == ('continued',)
    expose.assert_called_once_with()
    assert host.peer_state('writer') == {}

    host.set_capabilities(frozenset({'changed'}))
    host._modules['writer'] = SimpleNamespace(exposed_state=lambda: {'version': 2})
    host._refresh_after_job()
    assert host.peer_state('writer') == {'version': 2}
    assert not caplog.records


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


@pytest.mark.parametrize('action', ['turn', 'reload', 'close'])
def test_late_worker_sample_cannot_repopulate_state(tmp_path, action):
    host = _host(tmp_path)
    entered, release = Event(), Event()
    live = {'version': 0}
    timed_out = Event()

    def expose():
        snapshot = live.copy()
        if snapshot['version'] == 1:
            entered.set()
            if not release.wait(timeout=5):
                timed_out.set()
        return snapshot

    host._modules['writer'] = SimpleNamespace(exposed_state=expose)
    host.call_hook('on_process_start')
    assert host.peer_state('writer') == {'version': 0}
    live['version'] = 1
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(host._refresh_after_job)
        try:
            assert entered.wait(timeout=5)
            if action == 'turn':
                live['version'] = 2
                host.call_hook('on_turn_end')
            elif action == 'reload':
                host.set_capabilities(frozenset({'changed'}))
            else:
                host.close()
            expected = {'version': 2} if action == 'turn' else {}
            assert host.peer_state('writer') == expected
        finally:
            release.set()
        pending.result(timeout=5)
    assert not timed_out.is_set()
    assert host.peer_state('writer') == expected
