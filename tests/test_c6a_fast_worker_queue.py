"""CC-07: offline contract tests for the serial fast-worker executor."""

import logging
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from threading import Barrier, Event, Lock, Thread, current_thread
from time import monotonic
from types import SimpleNamespace

import pytest

from app import fast_worker_queue
from app.fast_worker_queue import (
    FastWorkerQueue,
    FastWorkerTimeoutError,
    current_task_deadline,
    get_fast_worker_queue,
)


_TIMEOUT = 5


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def queue():
    executor = FastWorkerQueue()
    try:
        yield executor
    finally:
        executor.shutdown(wait=True)


def test_process_queue_is_shared_across_callers():
    # Never submit to or shut down the process singleton in these tests.
    shared = get_fast_worker_queue()
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(get_fast_worker_queue).result(timeout=_TIMEOUT) is shared
    assert get_fast_worker_queue() is shared


def test_lazy_start_and_background_execution(monkeypatch):
    starts = []
    start = Thread.start

    def record_start(thread):
        starts.append(thread)
        return start(thread)

    monkeypatch.setattr(Thread, 'start', record_start)
    executor = FastWorkerQueue()
    try:
        assert not starts
        future = executor.submit(current_thread)
        assert isinstance(future, Future)
        worker = future.result(timeout=_TIMEOUT)
        assert worker is not current_thread()
        assert worker in starts
    finally:
        executor.shutdown(wait=True)
    assert not worker.is_alive()


@pytest.fixture
def fail_first_start(monkeypatch):
    start = Thread.start

    def fail_once(thread):
        monkeypatch.setattr(Thread, 'start', start)
        raise RuntimeError('fake thread start failure')

    monkeypatch.setattr(Thread, 'start', fail_once)


def test_failed_start_rolls_back_before_retry(queue, fail_first_start):
    calls = []
    with pytest.raises(RuntimeError, match='fake thread start failure'):
        queue.submit(lambda: calls.append('rejected'))
    assert queue.pending() == 0
    queue.submit(lambda: calls.append('accepted')).result(timeout=_TIMEOUT)
    queue.shutdown(wait=True)
    assert calls == ['accepted']


def test_shutdown_immediately_after_failed_start(queue, fail_first_start):
    rejected = Event()
    with pytest.raises(RuntimeError, match='fake thread start failure'):
        queue.submit(rejected.set)
    queue.shutdown(wait=True)
    assert queue.closed
    assert queue.pending() == 0
    assert not rejected.is_set()


def test_priority_is_non_preemptive_and_fifo_within_each_level(queue):
    started, release = Event(), Event()
    order = []

    def running():
        started.set()
        assert release.wait(_TIMEOUT)
        order.append('running')

    first = queue.submit(running)
    try:
        assert started.wait(_TIMEOUT)
        pending = [
            queue.submit(lambda: order.append('n1')),
            queue.submit(lambda: order.append('h1'), priority='high'),
            queue.submit(lambda: order.append('n2'), priority='normal'),
            queue.submit(lambda: order.append('h2'), priority='high'),
        ]
        assert not order
    finally:
        release.set()
    for future in [first, *pending]:
        future.result(timeout=_TIMEOUT)
    assert order == ['running', 'h1', 'h2', 'n1', 'n2']


def test_concurrent_submitters_lose_no_jobs_and_never_overlap(queue):
    count = 8
    ready = Barrier(count)
    entered, release = Event(), Event()
    lock = Lock()
    active = peak = 0
    calls = []

    def job(index):
        nonlocal active, peak
        with lock:
            calls.append(index)
            active += 1
            peak = max(peak, active)
        try:
            entered.set()
            assert release.wait(_TIMEOUT)
            return index
        finally:
            with lock:
                active -= 1

    def submit(index):
        ready.wait(timeout=_TIMEOUT)
        return queue.submit(lambda: job(index))

    with ThreadPoolExecutor(max_workers=count) as pool:
        try:
            submissions = [pool.submit(submit, i) for i in range(count)]
            jobs = [s.result(timeout=_TIMEOUT) for s in submissions]
            assert entered.wait(_TIMEOUT)
            with lock:
                assert len(calls) == 1
        finally:
            release.set()
    assert [f.result(timeout=_TIMEOUT) for f in jobs] == list(range(count))
    assert sorted(calls) == list(range(count))
    assert peak == 1


def test_invalid_priority_rejected_without_running_callback(queue):
    called = Event()
    with pytest.raises(ValueError):
        queue.submit(called.set, priority='urgent')
    assert queue.submit(lambda: 42).result(timeout=_TIMEOUT) == 42
    assert not called.is_set()


@pytest.mark.parametrize('error_type', [ValueError, TimeoutError, SystemExit, KeyboardInterrupt])
def test_failure_reaches_future_without_killing_worker(queue, error_type):
    error = error_type('fake worker failure')

    def fail():
        raise error

    failed = queue.submit(fail)
    next_job = queue.submit(lambda: {'ok': True})
    with pytest.raises(error_type) as caught:
        failed.result(timeout=_TIMEOUT)
    # A Future.result wait timeout is not the callback's TimeoutError.
    assert caught.value is error
    assert next_job.result(timeout=_TIMEOUT) == {'ok': True}


@pytest.mark.parametrize('fails', [False, True])
def test_done_callback_system_exit_preserves_outcome_and_drains_queue(queue, fails):
    started, release, callback_ran = Event(), Event(), Event()
    error = ValueError('original failure')
    result = object()

    def job():
        started.set()
        assert release.wait(_TIMEOUT)
        if fails:
            raise error
        return result

    def exit_callback(_future):
        callback_ran.set()
        raise SystemExit('done callback failure')

    first = queue.submit(job)
    try:
        assert started.wait(_TIMEOUT)
        first.add_done_callback(exit_callback)
        tail = queue.submit(current_thread)
        queue.shutdown(wait=False)
    finally:
        release.set()
    if fails:
        assert first.exception(timeout=_TIMEOUT) is error
    else:
        assert first.result(timeout=_TIMEOUT) is result
    worker = tail.result(timeout=_TIMEOUT)
    assert callback_ran.is_set()
    queue.shutdown(wait=True)
    assert not worker.is_alive()
    assert queue.pending() == 0


@pytest.mark.parametrize(
    'timeout',
    [float('nan'), float('inf'), float('-inf'), 10 ** 400, 0, -1, True, '5'],
)
def test_invalid_timeout_is_rejected_before_enqueueing(queue, timeout):
    called = Event()
    # A NaN/infinite budget would silently never expire (or break Lock.acquire), so it must be
    # refused before anything is queued and without touching the worker.
    with pytest.raises(ValueError):
        queue.submit(called.set, timeout=timeout)
    assert queue.pending() == 0
    assert not called.is_set()
    assert queue.submit(lambda: 'ok').result(timeout=_TIMEOUT) == 'ok'


def test_idle_queue_starts_no_thread_and_logs_nothing(monkeypatch, caplog):
    starts = []
    monkeypatch.setattr(Thread, 'start', lambda thread: starts.append(thread))
    caplog.set_level(logging.DEBUG)

    executor = FastWorkerQueue()
    assert not executor.closed
    assert executor.pending() == 0
    assert executor._thread is None
    executor.shutdown(wait=True)  # nothing was ever accepted: no thread to join
    assert executor.closed
    assert starts == []
    assert not caplog.records


def test_executor_internal_failure_never_strands_accepted_tasks(queue, monkeypatch):
    error = RuntimeError('fake executor defect')
    original = queue._execute
    seen = []

    def flaky(task):
        seen.append(task)
        if len(seen) == 1:
            raise error
        original(task)

    monkeypatch.setattr(queue, '_execute', flaky)
    broken = queue.submit(lambda: 'never')
    survivor = queue.submit(lambda: 'survived')
    with pytest.raises(RuntimeError) as caught:
        broken.result(timeout=_TIMEOUT)
    assert caught.value is error
    assert survivor.result(timeout=_TIMEOUT) == 'survived'
    assert len(seen) == 2


def test_shutdown_from_the_worker_thread_drains_accepted_tasks(queue):
    entered, release = Event(), Event()

    def shutdown_from_worker():
        entered.set()
        assert release.wait(_TIMEOUT)
        # wait=True on the worker thread itself must never self-join.
        queue.shutdown()
        return current_thread()

    first = queue.submit(shutdown_from_worker)
    assert entered.wait(_TIMEOUT)
    tail = queue.submit(lambda: 'tail')
    release.set()
    worker = first.result(timeout=_TIMEOUT)
    assert worker is not current_thread()
    assert tail.result(timeout=_TIMEOUT) == 'tail'
    assert queue.closed
    with pytest.raises(RuntimeError):
        queue.submit(lambda: None)


def test_execution_lock_wait_exhausts_task_timeout(queue):
    called = Event()
    with queue.exclusive():
        expired = queue.submit(called.set, timeout=0.05)
        with pytest.raises(FastWorkerTimeoutError):
            expired.result(timeout=_TIMEOUT)
    assert queue.submit(current_task_deadline, timeout=None).result(timeout=_TIMEOUT) is None
    assert not called.is_set()


@pytest.mark.parametrize('last_acquired', [False, True])
def test_extra_locks_share_budget_and_unwind_on_expiry(monkeypatch, last_acquired):
    now = 100.0
    monkeypatch.setattr(fast_worker_queue, 'time', SimpleNamespace(monotonic=lambda: now))
    attempts, releases = [], []
    called = Event()

    class BudgetLock:
        def __init__(self, name, cost):
            self.name = name
            self.cost = cost
            self.held = False

        def acquire(self, blocking=True, timeout=-1):
            nonlocal now
            assert not self.held
            attempts.append((self.name, timeout))
            now += self.cost
            if self.name == 'last' and len(attempts) == 3 and not last_acquired:
                return False
            self.held = True
            return True

        def release(self):
            assert self.held
            self.held = False
            releases.append(self.name)

    # The final lock either times out or succeeds just after the deadline.
    locks = [BudgetLock('first', 2), BudgetLock('middle', 3), BudgetLock('last', 6)]
    executor = FastWorkerQueue(extra_locks=locks)
    try:
        expired = executor.submit(called.set, timeout=10)
        with pytest.raises(FastWorkerTimeoutError):
            expired.result(timeout=_TIMEOUT)
        tail = executor.submit(lambda: (current_task_deadline(), releases.copy()), timeout=None)
        assert tail.result(timeout=_TIMEOUT) == (
            None, (['last'] if last_acquired else []) + ['middle', 'first']
        )
        executor.shutdown(wait=True)
        assert attempts[:3] == [('first', 10), ('middle', 8), ('last', 5)]
        assert releases[-3:] == ['last', 'middle', 'first']
        assert not any(lock.held for lock in locks)
        assert not called.is_set()
    finally:
        executor.shutdown(wait=True)


def test_overrun_keeps_late_result_and_clears_deadline(queue):
    value = object()
    timer = Event()

    def overrun(*, deadline):
        assert current_task_deadline() == deadline
        remaining = deadline - monotonic()
        assert remaining < _TIMEOUT
        timer.wait(max(0, remaining) + 0.01)
        return value

    late = queue.submit(overrun, timeout=0.1)
    tail = queue.submit(current_task_deadline)
    with pytest.raises(FastWorkerTimeoutError) as caught:
        late.result(timeout=_TIMEOUT)
    assert caught.value.late_result is value
    assert tail.result(timeout=_TIMEOUT) is None


def test_cancel_pending_job_but_not_running_job(queue):
    started, release, cancelled_ran = Event(), Event(), Event()

    def hold():
        started.set()
        assert release.wait(_TIMEOUT)

    running = queue.submit(hold)
    try:
        assert started.wait(_TIMEOUT)
        assert not running.cancel()
        pending = queue.submit(cancelled_ran.set)
        assert pending.cancel()
        tail = queue.submit(lambda: 'done')
    finally:
        release.set()
    running.result(timeout=_TIMEOUT)
    with pytest.raises(CancelledError):
        pending.result(timeout=_TIMEOUT)
    assert tail.result(timeout=_TIMEOUT) == 'done'
    assert not cancelled_ran.is_set()


def test_shutdown_drains_accepted_jobs_and_rejects_new_submissions(queue):
    started, release = Event(), Event()

    def hold():
        started.set()
        assert release.wait(_TIMEOUT)
        return current_thread()

    running = queue.submit(hold)
    try:
        assert started.wait(_TIMEOUT)
        normal = queue.submit(lambda: 'normal')
        high = queue.submit(lambda: 'high', priority='high')
        queue.shutdown(wait=False)
        with pytest.raises(RuntimeError):
            queue.submit(lambda: None)
    finally:
        release.set()
    queue.shutdown(wait=True)
    assert not running.result(timeout=0).is_alive()
    assert normal.result(timeout=0) == 'normal'
    assert high.result(timeout=0) == 'high'
    with pytest.raises(RuntimeError):
        queue.submit(lambda: None)
