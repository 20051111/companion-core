"""Process-wide serial priority executor for slow background ``fast_worker`` (agy CLI) calls.

Why this module exists (CC-07 execution base)
---------------------------------------------
``AgyCliClient`` calls drive a real ``agy`` subprocess inside ONE persistent workdir that holds
``agy-settings.json`` and ``agy.log``.  Two concurrent runs would fight over that workdir and
interleave their log lines, so every queued job must run strictly one at a time.  At the same
time the lightweight minute-level scheduler (``app/async_worker.py``) must never be blocked by a
multi-minute agy call.

This module therefore provides a **single background worker thread** fed by an unbounded
priority queue:

* ``high`` > ``normal`` > ``low``; ties are strictly FIFO;
* a higher priority task only overtakes tasks that have **not started yet** — a running task is
  never preempted, so mutual exclusion is never broken;
* the queue is unbounded: accepted tasks are never dropped;
* the thread is created lazily on the first :meth:`FastWorkerQueue.submit` — importing this
  module and constructing a queue performs no IO, emits no log record and starts no thread;
* results and *every* exception (``Exception``, ``SystemExit``, ``KeyboardInterrupt`` …) are
  propagated through the returned :class:`concurrent.futures.Future`; a failing task never kills
  the worker and never affects the next task;
* per-task timeouts are **cooperative and non-abandoning**: the worker always waits for the
  callback to return, so no orphaned thread can run a second agy call in parallel.  Callbacks
  that need a hard kill must enforce it themselves (the agy client already uses a subprocess
  timeout).  When a task overruns its declared deadline the future receives
  :class:`FastWorkerTimeoutError` (the late result stays reachable as ``exc.late_result``).

This module depends on the standard library only and knows nothing about ``ModHost`` or
``AsyncWorker``; the next stage wires those on top.
"""

from __future__ import annotations

import heapq
import inspect
import logging
import math
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from threading import Thread
from typing import Any

__all__ = [
    "DEFAULT_PRIORITY",
    "PRIORITIES",
    "FastWorkerQueue",
    "FastWorkerQueueError",
    "FastWorkerTimeoutError",
    "current_task_deadline",
    "get_fast_worker_queue",
    "shutdown_shared_queue",
]

logger = logging.getLogger(__name__)

PRIORITIES: tuple[str, ...] = ("high", "normal", "low")
DEFAULT_PRIORITY = "normal"
_PRIORITY_RANK = {name: rank for rank, name in enumerate(PRIORITIES)}
_WORKER_THREAD_NAME = "fast-worker-queue"

# Per-thread view of the task currently executing on the worker thread.
_task_local = threading.local()


class FastWorkerQueueError(RuntimeError):
    """Raised for queue misuse (submitting after shutdown, bad arguments)."""


class FastWorkerTimeoutError(TimeoutError):
    """A task overran its declared per-task deadline.

    ``late_result`` keeps the value the callback eventually returned, so nothing is silently
    lost even though the future reports the timeout.
    """

    def __init__(self, message: str, *, late_result: Any = None) -> None:
        super().__init__(message)
        self.late_result = late_result


def current_task_deadline() -> float | None:
    """Return the ``time.monotonic()`` deadline of the running task, or ``None``.

    Only meaningful inside a callback executed by a :class:`FastWorkerQueue` worker thread that
    was submitted with ``timeout=...``.
    """
    return getattr(_task_local, "deadline", None)


def _accepts_deadline(callback: Callable[..., Any]) -> bool:
    """True when ``callback`` declares a keyword parameter named ``deadline``."""
    try:
        signature = inspect.signature(callback)
    except (TypeError, ValueError):  # builtins / C callables
        return False
    for parameter in signature.parameters.values():
        if parameter.name != "deadline":
            continue
        if parameter.kind in (parameter.POSITIONAL_OR_KEYWORD, parameter.KEYWORD_ONLY):
            return True
    return False


class _TaskFuture(Future):
    def add_done_callback(self, fn):
        # Future otherwise logs callback exceptions with a traceback, which can
        # include the original task failure when set_exception runs callbacks.
        def notify(future):
            try:
                fn(future)
            except Exception:
                logger.debug("fast worker completion notification failed")

        super().add_done_callback(notify)


def _sanitize_task_label(label: object, callback: Callable[..., Any]) -> str:
    raw = label if isinstance(label, str) and label.strip() else getattr(callback, "__name__", "task")
    cleaned = "".join(ch if (ch.isalnum() or ch in "._-:") else "_" for ch in str(raw)).strip("_")
    return (cleaned or "task")[:64]


class _Task:
    __slots__ = ("callback", "future", "timeout", "label")

    def __init__(
        self, callback: Callable[..., Any], future: Future, timeout: float | None, label: str = "task",
    ) -> None:
        self.callback = callback
        self.future = future
        self.timeout = timeout
        self.label = label


class FastWorkerQueue:
    """Serial, priority-ordered background executor shared by all fast-worker callers."""

    def __init__(self, *, extra_locks: Sequence[Any] = ()) -> None:
        """Create an idle queue.

        ``extra_locks`` is an optional sequence of additional lock objects (for example
        ``app.llm._AGY_RUN_LOCK``) that must also be held while a task runs, so direct
        synchronous callers and queued jobs stay mutually exclusive.  Nothing is started here.
        """
        self._condition = threading.Condition(threading.Lock())
        self._heap: list[tuple[int, int, _Task]] = []
        self._sequence = 0
        self._closed = False
        self._thread: Thread | None = None
        self._exec_lock = threading.Lock()
        self._extra_locks = tuple(extra_locks)
        self._current_task: str | None = None

    # ------------------------------------------------------------------ public API

    def depth(self) -> int:
        """Read-only count of accepted-but-not-yet-started tasks (no scheduling side effects)."""
        with self._condition:
            return len(self._heap)

    def current_task(self) -> str | None:
        """Read-only sanitized label of the currently executing task, or ``None`` when idle."""
        with self._condition:
            return self._current_task

    def submit(
        self,
        callback: Callable[..., Any],
        *,
        priority: str = DEFAULT_PRIORITY,
        timeout: float | None = None,
        label: str | None = None,
    ) -> Future:
        """Queue ``callback`` and return a :class:`concurrent.futures.Future`.

        ``callback`` is called with no arguments on the single worker thread.  When ``timeout``
        is given and the callback declares a ``deadline`` keyword parameter, the monotonic
        deadline is passed in so the callback can stop itself cooperatively.

        Because the executor is strictly serial, a callback must never submit another task and
        then block on that future (it would deadlock against itself); fire-and-forget nested
        submissions are fine.
        """
        if not callable(callback):
            raise TypeError("callback must be callable")
        rank = self._priority_rank(priority)
        if timeout is not None:
            # NaN/inf would poison every deadline comparison (``nan`` never expires and
            # ``Lock.acquire(timeout=inf)`` raises), so they are rejected before anything is queued.
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
                raise ValueError("timeout must be a positive finite number or None")
            try:
                timeout = float(timeout)
            except OverflowError:
                raise ValueError("timeout must be a positive finite number or None") from None
            if not math.isfinite(timeout) or timeout <= 0:
                raise ValueError("timeout must be a positive finite number or None")

        future: Future = _TaskFuture()
        task = _Task(callback, future, timeout, _sanitize_task_label(label, callback))
        with self._condition:
            if self._closed:
                raise FastWorkerQueueError("fast worker queue is shut down")
            # The worker cannot inspect the heap until we release the condition.
            self._ensure_worker_locked()
            self._sequence += 1
            heapq.heappush(self._heap, (rank, self._sequence, task))
            self._condition.notify()
        return future

    def shutdown(self, wait: bool = True) -> None:
        """Stop accepting new work and let the worker drain everything already accepted.

        Already accepted tasks are always executed (nothing is dropped).  ``wait=True`` blocks
        until the worker finished; calling it from the worker thread itself never deadlocks.
        """
        with self._condition:
            self._closed = True
            thread = self._thread
            self._condition.notify_all()
        if not wait or thread is None:
            return
        if threading.current_thread() is thread:
            # Self-join would deadlock; the drain continues on this very thread.
            return
        thread.join()

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """Block until no queued task is running, then hold the execution lock.

        Intended for direct synchronous callers that must not overlap a queued agy run.  On the
        worker thread itself this is a no-op, so a callback can never deadlock against itself.
        """
        if threading.current_thread() is self._thread:
            yield
            return
        with self._execution_locks(None):
            yield

    @contextmanager
    def _execution_locks(self, deadline: float | None) -> Iterator[None]:
        """Share one time budget across all locks and unwind partial acquisitions."""
        with ExitStack() as held:
            for lock in (self._exec_lock, *self._extra_locks):
                if deadline is None:
                    lock.acquire()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not lock.acquire(timeout=remaining):
                        raise FastWorkerTimeoutError("fast worker timed out waiting for a lock")
                held.callback(lock.release)
            yield

    @property
    def closed(self) -> bool:
        with self._condition:
            return self._closed

    def pending(self) -> int:
        """Number of accepted tasks that have not started yet."""
        with self._condition:
            return len(self._heap)

    # ------------------------------------------------------------------ internals

    @staticmethod
    def _priority_rank(priority: str) -> int:
        if not isinstance(priority, str):
            raise ValueError(f"priority must be one of {PRIORITIES}, got {priority!r}")
        try:
            return _PRIORITY_RANK[priority]
        except KeyError:
            raise ValueError(f"priority must be one of {PRIORITIES}, got {priority!r}") from None

    def _ensure_worker_locked(self) -> None:
        """Start the single worker thread on demand (caller holds ``self._condition``)."""
        thread = self._thread
        if thread is not None and thread.is_alive():
            return
        thread = Thread(target=self._run, name=_WORKER_THREAD_NAME, daemon=True)
        thread.start()
        self._thread = thread

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._heap and not self._closed:
                    self._condition.wait()
                if not self._heap:
                    # Closed and fully drained.
                    return
                _, _, task = heapq.heappop(self._heap)
            try:
                self._execute(task)
            except BaseException as exc:  # noqa: BLE001 - the sole worker must never die
                # A defect in the executor itself must never strand the tasks already accepted:
                # the loop keeps draining and the broken task still gets an outcome instead of
                # hanging its caller forever.  Nothing about the exception is logged.
                logger.debug("fast worker executor loop error")
                if not task.future.done():
                    self._settle_exception(task.future, exc)

    def _execute(self, task: _Task) -> None:
        future = task.future
        if not future.set_running_or_notify_cancel():
            return  # cancelled before it ever started
        deadline = None if task.timeout is None else time.monotonic() + task.timeout
        try:
            with self._execution_locks(deadline):
                _task_local.deadline = deadline
                with self._condition:
                    self._current_task = task.label
                try:
                    result = self._invoke(task.callback, deadline)
                    if deadline is not None and time.monotonic() >= deadline:
                        raise FastWorkerTimeoutError(
                            f"fast worker task exceeded its {task.timeout}s deadline",
                            late_result=result,
                        )
                finally:
                    with self._condition:
                        self._current_task = None
                    _task_local.deadline = None
        except BaseException as exc:  # noqa: BLE001 - isolate lock and callback failures
            self._settle_exception(future, exc)
            logger.debug("fast worker task failed")
        else:
            self._settle_result(future, result)

    @staticmethod
    def _invoke(callback: Callable[..., Any], deadline: float | None) -> Any:
        if deadline is not None:
            accepts_deadline = _accepts_deadline(callback)
            if time.monotonic() >= deadline:
                raise FastWorkerTimeoutError("fast worker deadline expired before invocation")
            if accepts_deadline:
                return callback(deadline=deadline)
        return callback()

    @staticmethod
    def _settle_result(future: Future, result: Any) -> None:
        try:
            future.set_result(result)
        except BaseException:  # Future invokes done callbacks inline after storing the result.
            logger.debug("fast worker result notification failed")

    @staticmethod
    def _settle_exception(future: Future, exc: BaseException) -> None:
        try:
            future.set_exception(exc)
        except BaseException:  # A done callback must not terminate the sole worker.
            logger.debug("fast worker exception notification failed")


_SHARED_LOCK = threading.Lock()
_SHARED_QUEUE: FastWorkerQueue | None = None


def get_fast_worker_queue() -> FastWorkerQueue:
    """Return the process-wide shared queue, creating an idle one on first use.

    Creating the shared instance starts no thread and performs no IO; the worker only appears
    once something is actually submitted.
    """
    global _SHARED_QUEUE
    with _SHARED_LOCK:
        if _SHARED_QUEUE is None:
            _SHARED_QUEUE = FastWorkerQueue()
        return _SHARED_QUEUE


def shutdown_shared_queue() -> None:
    """Detach and drain the shared queue after stopping the active workspace's producers.

    Wait outside the shared lock so callbacks can finish. Start the next workspace only
    after this returns. If no queue exists, do nothing.
    """
    global _SHARED_QUEUE
    with _SHARED_LOCK:
        queue, _SHARED_QUEUE = _SHARED_QUEUE, None
    if queue is not None:
        queue.shutdown(wait=True)


def _reset_shared_queue_for_tests() -> None:
    """Compatibility helper for tests that reset the process-wide queue."""
    shutdown_shared_queue()
