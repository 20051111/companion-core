"""CC-07 (Stage 5): host contract for slow ``fast_worker`` tasks.

The host owns two slow-task entry points, both physically separated from the lightweight
minute-level scheduler (``app/async_worker.py``):

* ``ModHost.scheduled_fast_jobs()`` collects ``app.mod_fast_tasks.FastWorkerJob`` items from
  every loaded mod's optional ``scheduled_fast_jobs()`` hook (per-mod and per-item isolation);
* ``ModHost`` injects the optional ``bind_fast_worker(submit)`` hook into every loaded mod, where
  ``submit(callback, *, priority='normal', timeout=None)`` returns a ``concurrent.futures.Future``
  or ``None`` (rejected / stale handle / host or worker disabled).

Contract asserted here:

* a valid job keeps its interval, priority, timeout and callback behaviour;
* an invalid job item is rejected one by one and never stops the remaining items or mods;
* a hook that raises, or returns a non-tuple, never affects the other mods;
* an immediate submit passes priority and timeout through to the serial queue, keeps FIFO inside
  one priority level, never drops an accepted task and isolates failures and timeouts;
* states are refreshed before the future settles, so a peer mod reads the new ``exposed_state()``
  after both a successful and a failing task;
* handles from a closed or superseded generation are revoked and enqueue nothing;
* with ``mod_host.enabled=false``, ``async_worker.enabled=false`` or no hook at all, nothing is
  bound, no queue is taken, no thread is started and no log record is emitted;
* the legacy ``scheduled_jobs()`` two-tuple contract is untouched.

Everything is offline: an isolated :class:`app.fast_worker_queue.FastWorkerQueue` is injected
through the module accessors, every wait is bounded by an explicit gate or
``Future.result(timeout=...)``, and no real model, network, production data or sleep-based
assertion is used.
"""

from __future__ import annotations

import logging
import threading
from concurrent.futures import Future
from time import monotonic
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from app import fast_worker_queue, mod_fast_tasks, mod_host
from app.config import AsyncWorkerCfg, ModHostCfg
from app.fast_worker_queue import FastWorkerQueue, FastWorkerTimeoutError
from app.mod_fast_tasks import FastWorkerJob

# Every wait is bounded: a gate that is never reached fails the test instead of hanging the suite.
_WAIT = 10.0


# --------------------------------------------------------------------------- helpers


def _host(root, *, host_enabled: bool = True, worker_enabled: bool = True):
    config = SimpleNamespace(
        mod_host=ModHostCfg(enabled=host_enabled),
        async_worker=AsyncWorkerCfg(enabled=worker_enabled),
    )
    return mod_host.ModHost(root, config)


def _job(**fields):
    """Build a real ``FastWorkerJob`` when the contract allows it, else a duck-typed stand-in.

    A constructor that validates its own fields may refuse an intentionally invalid item; the
    stand-in carries the same attribute names so the host still has to reject it.
    """
    try:
        return FastWorkerJob(**fields)
    except Exception:
        return SimpleNamespace(**fields)


class _RecordingQueue:
    """A real, isolated serial queue that records how the host submitted to it."""

    def __init__(self) -> None:
        self._inner = FastWorkerQueue()
        self.submits: list[tuple[object, object, object]] = []
        self.taken = 0
        self.constructed = 0

    def submit(self, callback, *, priority=fast_worker_queue.DEFAULT_PRIORITY, timeout=None):
        self.submits.append((callback, priority, timeout))
        return self._inner.submit(callback, priority=priority, timeout=timeout)

    def shutdown(self, wait: bool = True) -> None:
        self._inner.shutdown(wait=wait)

    def pending(self) -> int:
        return self._inner.pending()

    def __getattr__(self, item):
        return getattr(self._inner, item)


@pytest.fixture
def queue(monkeypatch):
    """Inject one isolated queue wherever the host may resolve it (accessor or constructor)."""
    recorder = _RecordingQueue()

    def accessor(*args, **kwargs):
        recorder.taken += 1
        return recorder

    def factory(*args, **kwargs):
        recorder.constructed += 1
        return recorder

    for module in (fast_worker_queue, mod_fast_tasks, mod_host):
        if hasattr(module, "get_fast_worker_queue"):
            monkeypatch.setattr(module, "get_fast_worker_queue", accessor, raising=False)
        if hasattr(module, "FastWorkerQueue"):
            monkeypatch.setattr(module, "FastWorkerQueue", factory, raising=False)
    try:
        yield recorder
    finally:
        recorder.shutdown(wait=True)


@pytest.fixture
def thread_starts(monkeypatch):
    """Record every thread started while the fixture is active."""
    started: list[threading.Thread] = []
    original = threading.Thread.start

    def record(thread):
        started.append(thread)
        return original(thread)

    monkeypatch.setattr(threading.Thread, "start", record)
    return started


@pytest.fixture
def declare(tmp_path, monkeypatch):
    """Declare fake mods in tmp_path; imports resolve to the module object we hand back."""
    modules: dict[str, ModuleType] = {}
    directory = tmp_path / ModHostCfg(enabled=True).config_dir
    directory.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(mod_host, "_import_mod", lambda root, declaration: modules[declaration.name])

    def add(name: str, module: ModuleType | None = None, *, enabled: bool = True) -> ModuleType:
        if module is None:
            module = ModuleType(f"mods.{name}")
        modules[name] = module
        (directory / f"{name}.yaml").write_text(
            f"enabled: {str(enabled).lower()}\nmodule: mods.{name}\n", encoding="utf-8"
        )
        return module

    return add


def _bind_fast_worker(handles: list):
    def bind(submit):
        handles.append(submit)

    return bind


# --------------------------------------------------------------------------- collection


def test_scheduled_fast_jobs_collect_valid_jobs_without_enqueueing(tmp_path, declare, queue):
    ran: list[str] = []
    first = FastWorkerJob(60, lambda: ran.append("first"))
    second = FastWorkerJob(5, lambda: ran.append("second"), priority="high", timeout=30)
    module = declare("demo")
    module.scheduled_fast_jobs = lambda: (first, second)
    host = _host(tmp_path)

    jobs = host.scheduled_fast_jobs()
    assert len(jobs) == 2
    assert [job.interval for job in jobs] == [60, 5]
    assert [job.priority for job in jobs] == ["normal", "high"]
    assert [job.timeout for job in jobs] == [None, 30]
    # Collection must not run anything and must not touch the queue.
    assert ran == []
    assert queue.submits == [] and queue.taken == 0 and queue.constructed == 0
    for job, expected in zip(jobs, ("first", "second")):
        assert callable(job.callback)
        job.callback()
        assert ran[-1] == expected
    assert ran == ["first", "second"]


def test_scheduled_fast_jobs_keep_declaration_order_across_mods(tmp_path, declare, queue):
    order: list[str] = []
    declare("alpha").scheduled_fast_jobs = lambda: (
        FastWorkerJob(10, lambda: order.append("alpha-1")),
        FastWorkerJob(20, lambda: order.append("alpha-2")),
    )
    declare("beta").scheduled_fast_jobs = lambda: (FastWorkerJob(30, lambda: order.append("beta")),)
    host = _host(tmp_path)

    jobs = host.scheduled_fast_jobs()
    assert len(jobs) == 3
    for job in jobs:
        job.callback()
    assert order == ["alpha-1", "alpha-2", "beta"]
    assert queue.submits == []


def test_invalid_job_items_are_rejected_one_by_one(tmp_path, declare, queue):
    ran: list[str] = []
    good = FastWorkerJob(60, lambda: ran.append("good"))
    good_high = FastWorkerJob(15, lambda: ran.append("good-high"), priority="high", timeout=5)
    invalid = [
        _job(interval=0, callback=lambda: ran.append("zero")),
        _job(interval=-1, callback=lambda: ran.append("negative")),
        _job(interval=True, callback=lambda: ran.append("bool-interval")),
        _job(interval="60", callback=lambda: ran.append("str-interval")),
        _job(interval=float("inf"), callback=lambda: ran.append("inf")),
        _job(interval=float("nan"), callback=lambda: ran.append("nan")),
        _job(interval=60, callback=None),
        _job(interval=60, callback="not callable"),
        _job(interval=60, callback=lambda: ran.append("bad-priority"), priority="urgent"),
        _job(interval=60, callback=lambda: ran.append("none-priority"), priority=None),
        _job(interval=60, callback=lambda: ran.append("zero-timeout"), timeout=0),
        _job(interval=60, callback=lambda: ran.append("negative-timeout"), timeout=-5),
        _job(interval=60, callback=lambda: ran.append("bool-timeout"), timeout=True),
        _job(interval=60, callback=lambda: ran.append("str-timeout"), timeout="5"),
        None,
        "job",
        (60, lambda: ran.append("legacy-tuple")),
        {"interval": 60, "callback": lambda: ran.append("mapping")},
    ]
    module = declare("demo")
    module.scheduled_fast_jobs = lambda: (invalid[0], good, *invalid[1:], good_high)
    host = _host(tmp_path)

    jobs = host.scheduled_fast_jobs()  # must not raise
    assert len(jobs) == 2
    assert [job.interval for job in jobs] == [60, 15]
    assert [job.priority for job in jobs] == ["normal", "high"]
    assert [job.timeout for job in jobs] == [None, 5]
    for job in jobs:
        job.callback()
    assert ran == ["good", "good-high"]
    assert queue.submits == [] and queue.taken == 0


def test_broken_hook_and_bad_shape_do_not_stop_other_mods(tmp_path, declare, queue):
    ran: list[str] = []
    healthy = FastWorkerJob(45, lambda: ran.append("healthy"))

    broken = declare("broken")
    broken.scheduled_fast_jobs = Mock(side_effect=RuntimeError("hook failed"))

    shaped = declare("shaped")
    shaped.scheduled_fast_jobs = lambda: [healthy]  # a list is not a tuple

    declare("healthy").scheduled_fast_jobs = lambda: (healthy,)

    host = _host(tmp_path)
    jobs = host.scheduled_fast_jobs()
    assert len(jobs) == 1
    assert jobs[0].interval == 45
    jobs[0].callback()
    assert ran == ["healthy"]
    assert broken.scheduled_fast_jobs.called
    assert queue.submits == []


def test_broken_bind_fast_worker_does_not_stop_other_mods(tmp_path, declare, queue):
    handles: list = []
    broken = declare("broken")
    broken.bind_fast_worker = Mock(side_effect=RuntimeError("bind failed"))
    declare("working").bind_fast_worker = _bind_fast_worker(handles)

    host = _host(tmp_path)
    broken.bind_fast_worker.assert_called_once()
    assert len(handles) == 1
    assert callable(handles[0])


# --------------------------------------------------------------------------- immediate submit


def test_immediate_submit_is_serial_prioritised_and_never_drops(tmp_path, declare, queue):
    handles: list = []
    declare("demo").bind_fast_worker = _bind_fast_worker(handles)
    host = _host(tmp_path)
    assert len(handles) == 1
    submit = handles[0]

    started, release = threading.Event(), threading.Event()
    order: list[str] = []

    def blocker():
        started.set()
        assert release.wait(_WAIT)
        order.append("blocker")

    first = submit(blocker)
    assert isinstance(first, Future)
    assert started.wait(_WAIT)
    low = submit(lambda: order.append("low"), priority="low")
    high = submit(lambda: order.append("high"), priority="high")
    normal = submit(lambda: order.append("normal"))
    try:
        assert order == []  # strictly serial: nothing runs while the blocker holds the worker
    finally:
        release.set()
    for future in (first, low, high, normal):
        assert isinstance(future, Future)
        future.result(timeout=_WAIT)
    assert order == ["blocker", "high", "normal", "low"]
    assert [priority for _, priority, _ in queue.submits] == ["normal", "low", "high", "normal"]
    assert [timeout for _, _, timeout in queue.submits] == [None, None, None, None]
    assert queue.pending() == 0


def test_submit_passes_timeout_through_and_isolates_the_overrun(tmp_path, declare, queue):
    handles: list = []
    declare("demo").bind_fast_worker = _bind_fast_worker(handles)
    host = _host(tmp_path)
    submit = handles[0]

    def overrun(deadline=None):
        limit = deadline if deadline is not None else fast_worker_queue.current_task_deadline()
        while limit is not None and monotonic() < limit:
            pass
        return "late"

    late = submit(overrun, timeout=0.05)
    with pytest.raises(FastWorkerTimeoutError):
        late.result(timeout=_WAIT)
    assert queue.submits[-1][1] == "normal"
    assert queue.submits[-1][2] == 0.05
    # The timeout must not poison the queue: the next task still runs.
    assert submit(lambda: "ok").result(timeout=_WAIT) == "ok"


def test_submit_isolates_a_failing_task_and_keeps_the_queue_alive(tmp_path, declare, queue):
    handles: list = []
    declare("demo").bind_fast_worker = _bind_fast_worker(handles)
    host = _host(tmp_path)
    submit = handles[0]

    error = RuntimeError("task failed")

    def fail():
        raise error

    failed = submit(fail)
    survivor = submit(lambda: "survived")
    with pytest.raises(RuntimeError) as caught:
        failed.result(timeout=_WAIT)
    assert caught.value is error
    assert survivor.result(timeout=_WAIT) == "survived"


@pytest.mark.parametrize(
    "arguments",
    [
        {"callback": "not callable"},
        {"callback": None},
        {"callback": lambda: None, "priority": "urgent"},
        {"callback": lambda: None, "priority": None},
        {"callback": lambda: None, "timeout": 0},
        {"callback": lambda: None, "timeout": -1},
        {"callback": lambda: None, "timeout": True},
        {"callback": lambda: None, "timeout": "5"},
    ],
)
def test_submit_rejects_invalid_arguments_without_enqueueing(tmp_path, declare, queue, arguments):
    handles: list = []
    declare("demo").bind_fast_worker = _bind_fast_worker(handles)
    host = _host(tmp_path)
    submit = handles[0]

    callback = arguments["callback"]
    keywords = {key: value for key, value in arguments.items() if key != "callback"}
    assert submit(callback, **keywords) is None  # never raises into the mod
    assert queue.submits == []
    assert queue.pending() == 0


# --------------------------------------------------------------------------- state visibility


def test_state_is_visible_to_other_mods_after_success_and_failure(tmp_path, declare, queue):
    live = {"version": 0}
    handles: list = []
    writer = declare("writer")
    writer.exposed_state = lambda: dict(live)
    writer.bind_fast_worker = _bind_fast_worker(handles)
    declare("reader")
    host = _host(tmp_path)
    host.call_hook("on_process_start")
    reader = mod_host.Peer(host, "reader")
    assert reader.peer_state("writer") == {"version": 0}

    def succeed():
        live["version"] = 1
        return "done"

    def fail():
        live["version"] = 2
        raise RuntimeError("boom")

    submit = handles[0]
    assert submit(succeed).result(timeout=_WAIT) == "done"
    # The refresh must already be committed when the future settles.
    assert reader.peer_state("writer") == {"version": 1}

    failing = submit(fail)
    with pytest.raises(RuntimeError):
        failing.result(timeout=_WAIT)
    assert reader.peer_state("writer") == {"version": 2}


# --------------------------------------------------------------------------- handle lifetime


def test_handles_are_revoked_after_close_and_reload(tmp_path, declare, queue):
    handles: list = []
    declare("demo").bind_fast_worker = _bind_fast_worker(handles)
    host = _host(tmp_path)
    assert len(handles) == 1

    host.close()
    assert handles[0](lambda: "never") is None
    assert queue.submits == []

    host.set_capabilities(frozenset({"extra"}))
    assert len(handles) == 2
    assert handles[0](lambda: "stale") is None
    assert queue.submits == []
    assert handles[1](lambda: "fresh").result(timeout=_WAIT) == "fresh"
    assert len(queue.submits) == 1


def test_unloaded_mod_handle_is_revoked(tmp_path, declare, queue):
    handles: list = []
    declare("demo").bind_fast_worker = _bind_fast_worker(handles)
    host = _host(tmp_path)
    assert len(handles) == 1

    # A capability change is what triggers a reload; the first one keeps the mod loaded.
    host.set_capabilities(frozenset({"extra"}))
    declare("demo", enabled=False)
    host.set_capabilities(frozenset())
    assert "demo" not in host.mods()
    assert handles[0](lambda: "never") is None
    assert queue.submits == []


# --------------------------------------------------------------------------- closed / idle paths


@pytest.mark.parametrize("mode", ["host_off", "worker_off", "no_mods", "no_hooks"])
def test_idle_paths_take_no_queue_thread_or_log(
    tmp_path, declare, queue, thread_starts, caplog, mode
):
    caplog.set_level(logging.DEBUG)
    handles: list = []
    hook = Mock(return_value=(FastWorkerJob(60, lambda: None),))
    if mode != "no_mods":
        module = declare("demo")
        if mode != "no_hooks":
            module.scheduled_fast_jobs = hook
            module.bind_fast_worker = _bind_fast_worker(handles)

    host = _host(tmp_path, host_enabled=mode != "host_off", worker_enabled=mode != "worker_off")
    assert host.scheduled_fast_jobs() == ()
    assert handles == []
    hook.assert_not_called()
    assert queue.submits == [] and queue.taken == 0 and queue.constructed == 0
    assert thread_starts == []
    assert not caplog.records


# --------------------------------------------------------------------------- legacy compatibility


def test_legacy_scheduled_jobs_two_tuple_contract_is_untouched(tmp_path, declare, queue):
    legacy = lambda: None  # noqa: E731 - identity of the callback is part of the contract
    module = declare("demo")
    module.scheduled_jobs = lambda: ((30, legacy), (0, legacy), "bad")
    module.scheduled_fast_jobs = lambda: (FastWorkerJob(60, legacy),)
    host = _host(tmp_path)

    jobs = host.scheduled_jobs()
    assert len(jobs) == 1
    interval, callback = jobs[0]
    assert isinstance(interval, float) and interval == 30.0
    assert callback is legacy

    fast_jobs = host.scheduled_fast_jobs()
    assert len(fast_jobs) == 1 and fast_jobs[0].interval == 60
    # Collecting slow jobs must not run or enqueue anything.
    assert queue.submits == [] and queue.taken == 0 and queue.constructed == 0
