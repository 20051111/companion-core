"""Non-blocking scheduling helpers for the shared fast-worker queue."""

from __future__ import annotations

import logging
from collections.abc import Callable
from concurrent.futures import Future
from functools import wraps
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.mod_fast_tasks import FastWorkerJob

logger = logging.getLogger(__name__)


def refresh_after_job(host: object) -> None:
    try:
        refresh = getattr(host, "_refresh_after_job", None)
        if callable(refresh):
            refresh()
    except Exception:
        logger.warning("mod state refresh after scheduled job failed")


def _report_failure(done: Future) -> None:
    # Called only after settlement, including timeouts before callback entry.
    try:
        if done.exception(timeout=0) is None:
            return
    except Exception:
        pass
    logger.warning("mod fast scheduled job failed or timed out")


def submit_mod_job(submit: Callable, host: object, job: FastWorkerJob) -> None:
    try:
        callback = job.callback

        # Preserve the signature for the queue's optional deadline injection.
        @wraps(callback, updated=())
        def run(**kwargs):
            try:
                return callback(**kwargs)
            except BaseException:
                # Do not pass private Mod exceptions to the executor's debug log.
                logger.warning("mod fast scheduled job failed")
            finally:
                refresh_after_job(host)

        def deliver():
            return submit(run, priority=job.priority, timeout=job.timeout)

        guard = getattr(job, "guard", None)
        if guard is None:
            # Unbound job from a legacy host: keep the original submission path.
            future = deliver()
        else:
            # The host gate validates generation, enablement and module identity atomically
            # around the delivery call; a revoked snapshot returns None before anything ran.
            future = guard(deliver)
            if future is None:
                return  # silently revoked: no queue, no callback, no refresh, no log
        if future is not None:
            future.add_done_callback(_report_failure)
    except Exception:
        logger.warning("mod fast scheduled job submission failed")


class CorePoll:
    """One outstanding invocation; only completion starts the next interval."""

    def __init__(self, callback: Callable, first_ns: int, interval_ns: int,
                 clock: Callable[[], int], failure: str, *, digest: bool = False) -> None:
        self._callback = callback
        self._interval = interval_ns
        self._clock = clock
        self._failure = failure
        self._digest = digest
        self._disabled = False
        self._next: int | None = first_ns

    def _run(self) -> None:
        try:
            result = self._callback()
            if self._digest and result is False:
                self._disabled = True
        except BaseException:
            logger.warning(self._failure)

    def _completed(self, done: Future) -> None:
        if not self._disabled:
            self._next = self._clock() + self._interval

    def tick(self, submit: Callable) -> int | None:
        now = self._clock()
        due = self._next
        if due is not None and now >= due:
            self._next = None
            try:
                future = submit(self._run)
            except Exception:
                logger.warning(self._failure)
                self._next = self._clock() + self._interval
            else:
                if future is not None:
                    future.add_done_callback(self._completed)
        if self._disabled:
            return None
        # While pending, wake no later than one interval from now. Completion
        # cannot make the next poll due earlier, so no extra wake event is needed.
        due = self._next
        return now + self._interval if due is None else due
