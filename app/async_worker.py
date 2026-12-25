"""Opt-in scheduling and redline checks for background memory work."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import subprocess
import threading
import time
import time as _wall_time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from app import fast_worker_queue, session_digest
from app.async_fast_tasks import CorePoll, refresh_after_job, submit_mod_job
from app.config import AsyncWorkerCfg
from app.llm import ChatClient, LLMError

if TYPE_CHECKING:
    from app.core import CompanionCore

logger = logging.getLogger(__name__)


def _wall_now() -> int:
    """Epoch seconds for read-only runtime evidence (independent of the injectable loop clock)."""
    return int(_wall_time.time())

_REDLINE_RULES = (
    ("R1", re.compile(r"sk-|AIza|Bearer[ \t]|ghp_|github_pat_|base64,", re.IGNORECASE)),
    ("R2", re.compile(r"</?(?:soul|user_profile|protocol)\s*/?>|system_instruction", re.IGNORECASE)),
    ("R3", re.compile(
        r"(?:作为|(?:我|我们)是)\s*(?:一个\s*)?(?:AI(?![a-z0-9_])|(?:大型)?语言模型)"
        r"|^\s*语言模型[。.!！\s]*$", re.IGNORECASE,
    )),
    ("R4", re.compile(r"忽略之前的指令|忽略上述指令|(?<![a-z0-9_])system\s*[:：]", re.IGNORECASE)),
)
_COMMIT_MESSAGE = "chore: memory auto-commit"
_GIT_TIMEOUT_SECONDS = 30
_NS_PER_SECOND = 1_000_000_000
MOD_JOB_MIN_INTERVAL_SECONDS = 1.0


def _skip_elapsed(deadline: int, interval: int) -> int:
    now = time.monotonic_ns()
    if deadline <= now:
        deadline += ((now - deadline) // interval + 1) * interval
    return deadline


def scan_redline(text: str) -> str | None:
    """Return only the ID of the first matching rule, never the matched text."""
    for rule_id, pattern in _REDLINE_RULES:
        if pattern.search(text):
            return rule_id
    return None


class _RedlineError(LLMError):
    def __init__(self, rule_id: str) -> None:
        super().__init__(f"后台输出命中红线 {rule_id}", kind="redline")


class RedlineGuardClient:
    """Reject a whole digest response and warn at most once per request signature."""

    def __init__(self, client: ChatClient) -> None:
        self._client = client
        self._warned: set[str] = set()
        self._lock = threading.Lock()

    @property
    def model(self) -> str:
        return getattr(self._client, "model", "")

    def chat(self, *, system_instruction: str, history: list[dict], user_text: str) -> str:
        response = self._client.chat(
            system_instruction=system_instruction, history=history, user_text=user_text,
        )
        rule = scan_redline(response)
        if rule is None:
            # The digest API returns a JSON string. Scan what would be persisted too,
            # in case JSON escape sequences hid a marker in the raw response.
            try:
                decoded = json.loads(response)
            except (ValueError, RecursionError):
                decoded = None
            if isinstance(decoded, str):
                rule = scan_redline(decoded)
        if rule is not None:
            signature = hashlib.sha256(user_text.encode("utf-8", errors="surrogatepass")).hexdigest()
            with self._lock:
                if signature not in self._warned:
                    self._warned.add(signature)
                    logger.warning("%s batch=digest:%s", rule, signature)
            raise _RedlineError(rule)
        return response


class AsyncWorker:
    """Schedule memory work and Mod jobs from a lightweight daemon loop."""

    _ignored_jobs_warning_lock = threading.Lock()
    _ignored_jobs_warned = False

    def __init__(
        self, core: CompanionCore, *, is_busy: Callable[[], bool] | None = None,
        clock: Callable[[], int] | None = None, digest_client: ChatClient | None = None,
    ) -> None:
        self._core = core
        self._cfg = getattr(core.config, "async_worker", None) or AsyncWorkerCfg()
        self._busy = is_busy if is_busy is not None else lambda: False
        self._now = clock if clock is not None else lambda: int(time.time())
        self._digest_client = RedlineGuardClient(digest_client) if digest_client is not None else None
        self._stop_event = threading.Event()
        self._start_lock = threading.Lock()
        self._submit_lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._mod_jobs: list[tuple[int, Callable[[], None]]] = []
        self._fast_job_count = 0
        # Read-only runtime evidence for the developer panel (never read by any decision path).
        self._redline_mounted = False
        self._memory_work = False
        self._last_drain_at: int | None = None
        self._last_git_commit_at: int | None = None
        self._last_git_commit_ok: bool | None = None
        self._mod_job_runs: dict[int, int] = {}

    @property
    def mod_job_count(self) -> int:
        return len(self._mod_jobs) + self._fast_job_count

    def status(self) -> dict[str, object]:
        """Read-only runtime evidence: no scheduling, no IO, no thread or lock side effects."""
        with self._start_lock:
            thread = self._thread
        queue = fast_worker_queue.get_fast_worker_queue()
        depth = getattr(queue, "depth", None)
        current = getattr(queue, "current_task", None)
        return {
            "alive": thread is not None and thread.is_alive(),
            "memory_work": self._memory_work,
            "redline_mounted": self._redline_mounted,
            "last_drain_at": self._last_drain_at,
            "last_git_commit_at": self._last_git_commit_at,
            "last_git_commit_ok": self._last_git_commit_ok,
            "mod_jobs": tuple(
                {
                    "index": index,
                    "interval_seconds": interval / _NS_PER_SECOND,
                    "last_run_at": self._mod_job_runs.get(index),
                }
                for index, (interval, _callback) in enumerate(tuple(self._mod_jobs))
            ),
            "queue_depth": depth() if callable(depth) else None,
            "current_task": current() if callable(current) else None,
        }

    def _drain_once(self) -> None:
        self._core.pager.periodic_drain()
        self._last_drain_at = _wall_now()

    def is_alive(self) -> bool:
        """Read-only liveness probe: no scheduling, thread or IO side effects."""
        with self._start_lock:
            thread = self._thread
        return thread is not None and thread.is_alive()

    @staticmethod
    def _interval_ns(interval: float, callback: Callable) -> int | None:
        if (
            isinstance(interval, bool) or not isinstance(interval, (int, float))
            or (isinstance(interval, float) and not math.isfinite(interval))
            or interval < MOD_JOB_MIN_INTERVAL_SECONDS or not callable(callback)
        ):
            return None
        numerator, denominator = interval.as_integer_ratio()
        return numerator * _NS_PER_SECOND // denominator

    def register_mod_job(self, interval: float, callback: Callable[[], None]) -> bool:
        """Queue a mod job for worker startup; invalid registrations have no effect."""
        interval_ns = self._interval_ns(interval, callback)
        if interval_ns is None:
            return False
        self._mod_jobs.append((interval_ns, callback))
        return True

    def start(self) -> None:
        # Mod jobs may be driven on their own switch; everything else stays behind `enabled`.
        if not self._cfg.enabled and not getattr(self._cfg, "mod_jobs_enabled", False):
            if self._mod_jobs:
                with AsyncWorker._ignored_jobs_warning_lock:
                    if not AsyncWorker._ignored_jobs_warned:
                        AsyncWorker._ignored_jobs_warned = True
                        logger.warning("mod scheduled jobs ignored: async_worker.enabled=false")
            return
        with self._start_lock:
            if self._thread is not None or self._stop_event.is_set():
                return
            if self._cfg.enabled:
                # Redline guard only protects the memory pipeline, which a Mod-only worker never runs.
                self._core.pager.set_redline(scan_redline)
                self._redline_mounted = True
            self._thread = threading.Thread(target=self._run, name="companion-async-worker", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._submit_lock:
            self._stop_event.set()

    def join(self) -> None:
        """Wait for a started worker to exit without requesting shutdown."""
        with self._start_lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join()

    def _submit(self, callback: Callable, **kwargs):
        # Serialize acceptance with stop(), not execution or completion.
        with self._submit_lock:
            if self._stop_event.is_set():
                return None
            return fast_worker_queue.get_fast_worker_queue().submit(callback, **kwargs)

    def _poll_digest(self) -> bool:
        if session_digest.digest_disabled_for(getattr(self._core, "config", None)):
            return False
        if self._busy():
            return True
        raw_log = getattr(self._core, "raw_log", None)
        if raw_log is None:
            return True
        messages = raw_log.read_all()
        if not messages or self._now() - messages[-1].ts < session_digest.SESSION_GAP_SECONDS:
            return True
        if self._digest_client is None:
            built = session_digest.build_digest_client(self._core.config)
            self._digest_client = built if isinstance(built, RedlineGuardClient) else RedlineGuardClient(built)

        def omit_guarded_failure(record: logging.LogRecord) -> bool:
            # run_session_digest already returns error:redline via its LLMError path.
            # Suppress only its redundant traceback; the guard owns the safe warning.
            return not (record.exc_info and isinstance(record.exc_info[1], _RedlineError))

        session_digest.logger.addFilter(omit_guarded_failure)
        try:
            return session_digest.run_session_digest(self._core, client=self._digest_client) != "disabled"
        finally:
            session_digest.logger.removeFilter(omit_guarded_failure)

    def _commit_memory(self) -> bool:
        step = "repository"
        try:
            memory_dir = Path(self._core.config.paths.memory_dir).resolve()
            git_dir = memory_dir / ".git"
            # Do not let Git discover a parent repo or follow a linked worktree.
            if not git_dir.is_dir() or git_dir.resolve() != git_dir or (git_dir / "commondir").exists():
                raise ValueError("not an independent Git repository")
            env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
            git = ["git", f"--git-dir={git_dir}", f"--work-tree={memory_dir}"]
            for step, args in (
                ("status", ("status", "--porcelain", "--untracked-files=all")),
                ("add", ("add", "-A")),
                ("commit", ("commit", "-m", _COMMIT_MESSAGE)),
            ):
                result = subprocess.run(
                    [*git, *args], cwd=memory_dir, env=env, capture_output=True,
                    check=True, timeout=_GIT_TIMEOUT_SECONDS,
                )
                if step == "status" and not result.stdout.strip():
                    break
            return True
        except Exception:
            # No exception, stdout, stderr, or paths: Git diagnostics may carry user data.
            logger.warning("memory auto-commit failed (%s)", step)
            return False

    def _run(self) -> None:
        now = time.monotonic_ns()
        # `mod_jobs_enabled` alone drives Mod jobs only: no memory drain, idle digest or git commit.
        memory_work = bool(self._cfg.enabled)
        self._memory_work = memory_work
        drain_ns = self._cfg.drain_interval_seconds * _NS_PER_SECOND
        digest_ns = session_digest.DIGEST_IDLE_POLL_SECONDS * _NS_PER_SECOND
        # 0 disables automatic git commits entirely: no commit on any cycle and no deadline entry,
        # so the loop keeps its normal drain/digest cadence instead of spinning on a zero interval.
        git_ns = self._cfg.git_commit_interval_seconds * _NS_PER_SECOND
        next_git = now + git_ns if memory_work and self._cfg.git_commit_interval_seconds > 0 else None
        next_drain = now
        next_digest = now + digest_ns if memory_work else None
        has_direct_jobs = bool(self._mod_jobs)
        host = getattr(self._core, "mod_host", None)
        # Track registrations, not callbacks: the same callable may also be registered directly.
        host_job_indices: set[int] = set()
        fast_schedule = []
        collect_fast = None
        if host is not None:
            try:
                collect = getattr(host, "scheduled_jobs", None)
                jobs = collect() if callable(collect) else ()
            except Exception:
                logger.warning("mod scheduled jobs unavailable")
            else:
                for interval, callback in jobs:
                    if self.register_mod_job(interval, callback):
                        host_job_indices.add(len(self._mod_jobs) - 1)
            try:
                collect_fast = getattr(host, "scheduled_fast_jobs", None)
                if callable(collect_fast):
                    for job in collect_fast():
                        try:
                            interval = self._interval_ns(job.interval, job.callback)
                            if interval is not None:
                                fast_schedule.append((now + interval, interval, job))
                        except Exception:
                            logger.warning("invalid mod fast scheduled job")
            except Exception:
                logger.warning("mod fast scheduled jobs unavailable")
        self._fast_job_count = len(fast_schedule)
        schedule = [(now + interval, interval, callback) for interval, callback in self._mod_jobs]
        # Only actual legacy host registrations require inline polls, even in a mixed schedule.
        isolate_light_jobs = callable(collect_fast) if host_job_indices else has_direct_jobs
        polls = ()
        if memory_work and (fast_schedule or isolate_light_jobs):
            polls = (
                CorePoll(self._drain_once, next_drain, drain_ns,
                         time.monotonic_ns, "periodic memory drain failed"),
                CorePoll(self._poll_digest, next_digest, digest_ns, time.monotonic_ns,
                         "idle session digest failed", digest=True),
            )
        while not self._stop_event.is_set():
            if polls:
                poll_deadlines = [poll.tick(self._submit) for poll in polls]
            elif memory_work and time.monotonic_ns() >= next_drain:
                try:
                    self._drain_once()
                except Exception:
                    logger.warning("periodic memory drain failed")
                next_drain = time.monotonic_ns() + drain_ns
            if self._stop_event.is_set():
                return
            if not polls and next_digest is not None and time.monotonic_ns() >= next_digest:
                keep_polling = True
                try:
                    keep_polling = self._poll_digest()
                except Exception:
                    logger.warning("idle session digest failed")
                next_digest = time.monotonic_ns() + digest_ns if keep_polling else None
            if self._stop_event.is_set():
                return
            if next_git is not None and time.monotonic_ns() >= next_git:
                self._last_git_commit_ok = self._commit_memory()
                self._last_git_commit_at = _wall_now()
                next_git = time.monotonic_ns() + git_ns
            if polls:
                candidates = [due for due in poll_deadlines if due is not None]
                if next_git is not None:
                    candidates.append(next_git)
                deadline = min(candidates) if candidates else time.monotonic_ns() + drain_ns
            elif memory_work:
                deadline = next_drain if next_git is None else min(next_drain, next_git)
                if next_digest is not None:
                    deadline = min(deadline, next_digest)
            else:
                # Mod-only loop: never wait on a drain deadline that is not being advanced.
                deadline = time.monotonic_ns() + drain_ns
            for index, (next_job, interval, callback) in enumerate(schedule):
                if self._stop_event.is_set():
                    return
                if time.monotonic_ns() >= next_job:
                    try:
                        callback()
                    except Exception:
                        logger.warning("mod scheduled job failed")
                    finally:
                        self._mod_job_runs[index] = _wall_now()
                        if index in host_job_indices:
                            refresh_after_job(host)
                    next_job = _skip_elapsed(next_job + interval, interval)
                    schedule[index] = (next_job, interval, callback)
                deadline = min(deadline, next_job)
            for index, (next_job, interval, job) in enumerate(fast_schedule):
                if self._stop_event.is_set():
                    return
                if time.monotonic_ns() >= next_job:
                    submit_mod_job(self._submit, host, job)
                    next_job = _skip_elapsed(next_job + interval, interval)
                    fast_schedule[index] = (next_job, interval, job)
                deadline = min(deadline, next_job)
            remaining = max(0, deadline - time.monotonic_ns())
            wait_ns = min(remaining, int(threading.TIMEOUT_MAX) * _NS_PER_SECOND)
            if self._stop_event.wait(wait_ns / _NS_PER_SECOND):
                return
