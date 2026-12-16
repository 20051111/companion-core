"""CC-07: revoke scheduler snapshots, not work already accepted by the queue."""

import logging
from concurrent.futures import Future
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from app import async_worker, fast_worker_queue, mod_host
from app.config import AsyncWorkerCfg, ModHostCfg
from app.mod_fast_tasks import FastWorkerJob


class _HeldQueue:
    """Keep the initial core drain pending ahead of all scheduled submissions."""

    def __init__(self):
        self.pending = []
        self.options = []

    def submit(self, callback, **options):
        future = Future()
        self.options.append(options)
        self.pending.append((callback, future))
        return future

    def release(self):
        while self.pending:
            callback, future = self.pending.pop(0)
            assert future.set_running_or_notify_cancel()
            future.set_result(callback())
            future.result(timeout=1)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    config = SimpleNamespace(
        mod_host=ModHostCfg(enabled=True), async_worker=AsyncWorkerCfg(enabled=True),
        paths=SimpleNamespace(memory_dir=tmp_path),
    )
    directory = tmp_path / config.mod_host.config_dir
    directory.mkdir(parents=True)
    modules, calls = {}, []
    for name, interval in [('alpha', 2), ('beta', 3)]:
        (directory / f'{name}.yaml').write_text(
            f'enabled: true\nmodule: mods.{name}\n', encoding='utf-8',
        )
        module = modules[name] = ModuleType(f'mods.{name}')
        job = FastWorkerJob(interval, lambda key=name: calls.append(key), timeout=interval + 10)
        module.scheduled_fast_jobs = Mock(return_value=(job,))
        module.exposed_state = Mock(return_value={'name': name})

    # Reload deliberately returns the same module and job objects.
    monkeypatch.setattr(mod_host, '_import_mod', lambda root, declaration: modules[declaration.name])
    queue = _HeldQueue()
    monkeypatch.setattr(fast_worker_queue, 'get_fast_worker_queue', lambda: queue)
    clock = SimpleNamespace(seconds=0)
    monkeypatch.setattr(async_worker, 'time', SimpleNamespace(
        monotonic_ns=lambda: clock.seconds * 1_000_000_000,
    ))
    monkeypatch.setattr(async_worker.session_digest, 'DIGEST_IDLE_POLL_SECONDS', 60)
    host = mod_host.ModHost(tmp_path, config)
    refresh = Mock(wraps=host._refresh_after_job)
    monkeypatch.setattr(host, '_refresh_after_job', refresh)
    core = SimpleNamespace(config=config, mod_host=host, pager=SimpleNamespace(periodic_drain=Mock()))

    def run(end, checkpoint):
        clock.seconds = 0
        worker = async_worker.AsyncWorker(core, clock=lambda: clock.seconds)
        worker._poll_digest = Mock(return_value=True)
        worker._commit_memory = Mock()

        def wait(delay):
            checkpoint(clock.seconds)
            if clock.seconds == end:
                return True
            assert delay > 0
            clock.seconds = min(end, clock.seconds + delay)
            return False

        worker._stop_event.wait = wait
        try:
            worker._run()
            assert clock.seconds == end
        finally:
            worker.stop()

    try:
        yield SimpleNamespace(host=host, modules=modules, directory=directory, queue=queue,
                              calls=calls, refresh=refresh, run=run, drain=core.pager.periodic_drain)
    finally:
        host.close()
        for _, future in queue.pending:
            future.cancel()


@pytest.mark.parametrize('change', ['close', 'disable_alpha', 'reuse_both'])
def test_revoked_snapshot_stays_silent_across_repeated_deadlines(rig, change, caplog):
    caplog.set_level(logging.WARNING)
    ticks = []

    def revoke(now):
        ticks.append(now)
        if now == 0:
            for module in rig.modules.values():
                module.scheduled_fast_jobs.assert_called_once_with()
            assert len(rig.queue.pending) == 1  # core drain only
            if change == 'close':
                rig.host.close()
            else:
                if change == 'disable_alpha':
                    (rig.directory / 'alpha.yaml').write_text(
                        'enabled: false\nmodule: mods.alpha\n', encoding='utf-8',
                    )
                rig.host.set_capabilities(frozenset({'reloaded'}))

    rig.run(6, revoke)
    assert {0, 2, 3, 4, 6}.issubset(ticks)
    rig.queue.release()
    rig.drain.assert_called_once_with()
    assert len(rig.queue.options) == 1
    assert rig.calls == []
    rig.refresh.assert_not_called()
    for module in rig.modules.values():
        module.exposed_state.assert_not_called()
    assert not caplog.records

    if change != 'close':
        # A fresh worker collects only current declarations, with distinct callbacks.
        rig.run(3, lambda now: None)
        rig.queue.release()
        expected = ['beta'] if change == 'disable_alpha' else ['alpha', 'beta']
        assert rig.calls == expected
        assert rig.refresh.call_count == len(expected)
        assert rig.drain.call_count == 2
        assert len(rig.queue.options) == 2 + len(expected)
        assert not caplog.records


def test_close_preserves_one_accepted_job_but_blocks_later_submissions(rig, caplog):
    caplog.set_level(logging.WARNING)
    closed = []

    def close_after_acceptance(now):
        if now == 2:
            assert len(rig.queue.pending) == 2  # pending drain followed by alpha
            assert rig.queue.options[1]['timeout'] == 12
            assert rig.calls == []
            rig.refresh.assert_not_called()
            rig.host.close()
            closed.append(now)

    rig.run(6, close_after_acceptance)
    assert closed == [2]
    assert len(rig.queue.options) == 2
    rig.queue.release()
    rig.drain.assert_called_once_with()
    assert rig.calls == ['alpha']
    assert not caplog.records
