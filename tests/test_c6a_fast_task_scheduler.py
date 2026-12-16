"""CC-07: exercise the scheduler against a private, real serial executor."""

import logging
from threading import Event, current_thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import async_worker, fast_worker_queue
from app.config import AsyncWorkerCfg
from app.mod_fast_tasks import FastWorkerJob


@pytest.fixture
def scheduler(tmp_path, monkeypatch):
    queue = fast_worker_queue.FastWorkerQueue()
    monkeypatch.setattr(fast_worker_queue, '_SHARED_QUEUE', queue)
    # Keep executor deadlines independent of the simulated scheduler clock.
    clock = SimpleNamespace(seconds=0)
    monkeypatch.setattr(async_worker, 'time', SimpleNamespace(
        monotonic_ns=lambda: clock.seconds * 1_000_000_000,
    ))
    monkeypatch.setattr(async_worker.session_digest, 'DIGEST_IDLE_POLL_SECONDS', 60)
    core = SimpleNamespace(
        config=SimpleNamespace(async_worker=AsyncWorkerCfg(enabled=True),
                               paths=SimpleNamespace(memory_dir=tmp_path)),
        pager=SimpleNamespace(periodic_drain=Mock(), set_redline=Mock()),
    )
    worker = async_worker.AsyncWorker(core, clock=lambda: clock.seconds)
    worker._poll_digest = Mock(return_value=True)
    worker._commit_memory = Mock()
    release = Event()
    try:
        yield core, worker, clock, queue, release
    finally:
        worker.stop()
        release.set()
        queue.shutdown(wait=True)


def _run_until(worker, clock, end, checkpoint=lambda now: None):
    """Run the actual loop; advance only at its sleep boundary, never spin."""
    def wait(delay):
        checkpoint(clock.seconds)
        if clock.seconds >= end:
            worker.stop()
            return True
        assert delay > 0, 'overdue job caused a catch-up loop'
        clock.seconds += delay
        assert clock.seconds <= end, 'missed scheduled wakeup'
        return False

    worker._stop_event.wait = wait
    worker._run()
    assert clock.seconds == end


def test_fast_jobs_serial_priority_refresh_and_drain_after_stop(scheduler):
    core, worker, clock, queue, release = scheduler
    entered = Event()
    ticks, calls, snapshots, threads = [], [], [], []
    state = ['initial']

    def job(name):
        def run():
            threads.append(current_thread())
            calls.append(name)
            if name == 'running':
                entered.set()
                if not release.wait(3):
                    calls.append('scheduler stalled')
            state[0] = name
        return run

    core.mod_host = SimpleNamespace(
        scheduled_jobs=lambda: (),
        scheduled_fast_jobs=lambda: (
            FastWorkerJob(2, job('running')),
            FastWorkerJob(3, job('first')),
            FastWorkerJob(3, job('second')),
            FastWorkerJob(3, job('urgent'), priority='high'),
        ),
        _refresh_after_job=lambda: snapshots.append(state[0]),
    )
    assert worker.register_mod_job(1, lambda: ticks.append(clock.seconds))

    def checkpoint(now):
        if now == 2:
            assert entered.wait(2)
        if now == 3:
            assert calls == ['running']
            assert snapshots == []
            assert ticks == [1, 2, 3]
            assert queue.pending() == 3

    _run_until(worker, clock, 3, checkpoint)
    release.set()
    queue.shutdown(wait=True)
    assert calls == ['running', 'urgent', 'first', 'second']
    assert snapshots == calls
    assert len(set(threads)) == 1 and current_thread() not in threads


def test_timeout_and_failure_are_isolated_and_redacted(scheduler, monkeypatch, caplog):
    core, worker, clock, queue, _ = scheduler
    elapsed = SimpleNamespace(seconds=10)
    monkeypatch.setattr(fast_worker_queue, 'time', SimpleNamespace(
        monotonic=lambda: elapsed.seconds,
    ))
    secret = 'sk-' + 'private-scheduler-payload'
    observed = []
    futures = []
    submit = queue.submit

    def record(*args, **kwargs):
        future = submit(*args, **kwargs)
        futures.append(future)
        return future

    monkeypatch.setattr(queue, 'submit', record)

    def late():
        observed.append(fast_worker_queue.current_task_deadline())
        elapsed.seconds += 2

    def fail():
        observed.append('failed')
        raise RuntimeError(secret)

    refresh = Mock()
    core.mod_host = SimpleNamespace(
        scheduled_jobs=lambda: (), _refresh_after_job=refresh,
        scheduled_fast_jobs=lambda: (
            FastWorkerJob(1, late, timeout=1), FastWorkerJob(1, fail),
            FastWorkerJob(1, lambda: observed.append('continued')),
        ),
    )
    caplog.set_level(logging.WARNING)
    _run_until(worker, clock, 1)
    queue.shutdown(wait=True)
    assert observed == [11, 'failed', 'continued']
    assert any(isinstance(f.exception(), fast_worker_queue.FastWorkerTimeoutError)
               for f in futures)
    assert refresh.call_count == 3
    assert len(caplog.records) >= 2 and secret not in caplog.text


def test_blocked_core_polls_coalesce_and_disabled_digest_stays_off(scheduler, monkeypatch):
    core, worker, clock, queue, release = scheduler
    monkeypatch.setattr(async_worker.session_digest, 'DIGEST_IDLE_POLL_SECONDS', 2)
    worker._cfg = AsyncWorkerCfg(enabled=True, drain_interval_seconds=2)
    draining, digesting, finish_digest = Event(), Event(), Event()
    ticks, stalled = [], []

    def drain():
        draining.set()
        if not release.wait(3):
            stalled.append('drain')

    def digest():
        digesting.set()
        if not finish_digest.wait(3):
            stalled.append('digest')
        return False

    core.pager.periodic_drain.side_effect = drain
    worker._poll_digest.side_effect = digest
    core.mod_host = SimpleNamespace(
        scheduled_jobs=lambda: ((1, lambda: ticks.append(clock.seconds)),),
        scheduled_fast_jobs=lambda: (),
    )

    def checkpoint(now):
        if now == 0:
            assert draining.wait(2)
        if now == 5:
            assert ticks == [1, 2, 3, 4, 5]
            assert queue.pending() == 1  # Only one digest behind the running drain.
            release.set()
            assert digesting.wait(2)
        if now == 10:
            assert ticks == list(range(1, 11))
            assert queue.pending() == 1  # Only one drain behind the running digest.
            finish_digest.set()
        if now >= 10:
            # Fence completion callbacks before advancing the simulated clock.
            queue.submit(lambda: None, priority='low').result(timeout=2)

    try:
        _run_until(worker, clock, 15, checkpoint)
    finally:
        finish_digest.set()
    assert not stalled
    assert ticks == list(range(1, 16))
    worker._poll_digest.assert_called_once_with()
    assert core.pager.periodic_drain.call_count == 4  # 0, 10, 12, 14


def test_mod_scheduler_skips_missed_light_and_fast_ticks(scheduler, caplog):
    core, worker, clock, queue, _ = scheduler
    slow = Mock()
    calls = []
    refresh = Mock()

    def delayed():
        calls.append(clock.seconds)
        if len(calls) == 1:
            clock.seconds += 30

    core.mod_host = SimpleNamespace(
        scheduled_jobs=lambda: ((1, delayed),),
        scheduled_fast_jobs=lambda: (FastWorkerJob(1, slow),),
        _refresh_after_job=refresh,
    )
    assert worker.register_mod_job(1, delayed)
    _run_until(worker, clock, 32)
    queue.shutdown(wait=True)
    assert calls == [1, 31, 32, 32]
    assert slow.call_count == 2
    assert refresh.call_count == 4
    assert worker.mod_job_count == 3
    assert not caplog.records


def test_legacy_host_and_direct_registration_share_callback(scheduler, caplog):
    core, worker, clock, queue, _ = scheduler
    callback, refresh = Mock(), Mock()
    core.mod_host = SimpleNamespace(scheduled_jobs=lambda: ((1, callback),),
                                    _refresh_after_job=refresh)
    assert worker.register_mod_job(1, callback)
    _run_until(worker, clock, 2)
    assert callback.call_count == 4
    assert queue._thread is None
    assert refresh.call_count == 2
    assert worker.mod_job_count == 2
    assert not caplog.records


@pytest.mark.parametrize('empty_host', [False, True])
def test_no_jobs_preserves_inline_polling_without_executor(scheduler, caplog, empty_host):
    core, worker, clock, queue, _ = scheduler
    if empty_host:
        core.mod_host = SimpleNamespace(scheduled_jobs=lambda: (), scheduled_fast_jobs=lambda: ())
    threads = []
    core.pager.periodic_drain.side_effect = lambda: threads.append(current_thread())
    worker._poll_digest.side_effect = lambda: threads.append(current_thread()) or False
    _run_until(worker, clock, 60)
    assert threads == [current_thread(), current_thread()]
    assert queue._thread is None
    assert not caplog.records


def test_disabled_worker_never_discovers_or_submits_jobs(scheduler, caplog):
    core, _, _, queue, _ = scheduler
    core.config.async_worker = AsyncWorkerCfg(enabled=False)
    core.mod_host = Mock()
    worker = async_worker.AsyncWorker(core)
    try:
        worker.start()
        assert worker._thread is None and queue._thread is None
        assert not core.mod_host.mock_calls
        core.pager.set_redline.assert_not_called()
        core.pager.periodic_drain.assert_not_called()
        assert not caplog.records
    finally:
        worker.stop()
        if worker._thread is not None:
            worker._thread.join(timeout=2)


@pytest.mark.parametrize('empty_host', [False, True])
@pytest.mark.parametrize('blocked', ['drain', 'digest'])
def test_direct_job_keeps_ticking_during_core_poll(scheduler, monkeypatch, empty_host, blocked):
    core, worker, clock, queue, release = scheduler
    if empty_host:
        core.mod_host = SimpleNamespace(scheduled_jobs=lambda: (), scheduled_fast_jobs=lambda: ())
    monkeypatch.setattr(async_worker.session_digest, 'DIGEST_IDLE_POLL_SECONDS', 2)
    worker._cfg = AsyncWorkerCfg(enabled=True, drain_interval_seconds=2)
    entered, stalled = Event(), Event()
    ticks = []
    drain, digest = core.pager.periodic_drain, worker._poll_digest

    def block():
        entered.set()
        if not release.wait(3):
            stalled.set()
        return True

    target = drain if blocked == 'drain' else digest
    target.side_effect = block
    assert worker.register_mod_job(1, lambda: ticks.append(clock.seconds))

    def checkpoint(now):
        if now == (0 if blocked == 'drain' else 2):
            assert entered.wait(2)
        if now == 7:
            assert ticks == list(range(1, 8))
            assert not stalled.is_set()
            target.assert_called_once_with()
            assert queue.pending() == 1  # Only the other poll can be waiting.
            release.set()
        if not entered.is_set() or release.is_set():
            queue.submit(lambda: None, priority='low').result(timeout=2)
        if now in (7, 8):
            target.assert_called_once_with()

    try:
        _run_until(worker, clock, 9, checkpoint)
    finally:
        release.set()
    assert not stalled.is_set()
    assert ticks == list(range(1, 10))
    assert target.call_count == 2
    assert drain.call_count >= 2 and digest.call_count >= 2


@pytest.mark.parametrize('empty_host', [False, True])
def test_direct_job_skips_expired_ticks_without_phase_drift(scheduler, empty_host):
    core, worker, clock, _, _ = scheduler
    if empty_host:
        core.mod_host = SimpleNamespace(scheduled_jobs=lambda: (), scheduled_fast_jobs=lambda: ())
    ticks = []

    def delayed():
        ticks.append(clock.seconds)
        if len(ticks) == 1:
            clock.seconds += 10  # Finish at 13; resume at 15, not 13 or 16.

    assert worker.register_mod_job(3, delayed)
    _run_until(worker, clock, 18)
    assert ticks == [3, 15, 18]


def test_invalid_direct_jobs_leave_core_polls_inline(scheduler, caplog):
    core, worker, clock, queue, _ = scheduler
    callback = Mock()
    assert not worker.register_mod_job(0, callback)
    assert not worker.register_mod_job(1, None)
    assert worker.mod_job_count == 0
    threads = []
    core.pager.periodic_drain.side_effect = lambda: threads.append(current_thread())
    worker._poll_digest.side_effect = lambda: threads.append(current_thread()) or False
    _run_until(worker, clock, 60)
    callback.assert_not_called()
    assert threads == [current_thread(), current_thread()]
    assert queue._thread is None
    assert not caplog.records
