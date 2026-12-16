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
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from app import session_digest
from app.config import AsyncWorkerCfg
from app.llm import ChatClient, LLMError

if TYPE_CHECKING:
    from app.core import CompanionCore

logger = logging.getLogger(__name__)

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
    """Run pending drain, idle digest, and memory auto-commit in one daemon loop."""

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
        self._thread: threading.Thread | None = None
        self._mod_jobs: list[tuple[int, Callable[[], None]]] = []

    @property
    def mod_job_count(self) -> int:
        return len(self._mod_jobs)

    def register_mod_job(self, interval: float, callback: Callable[[], None]) -> bool:
        """Queue a mod job for worker startup; invalid registrations have no effect."""
        if (
            isinstance(interval, bool) or not isinstance(interval, (int, float))
            or (isinstance(interval, float) and not math.isfinite(interval))
            or interval < MOD_JOB_MIN_INTERVAL_SECONDS or not callable(callback)
        ):
            return False
        numerator, denominator = interval.as_integer_ratio()
        self._mod_jobs.append((numerator * _NS_PER_SECOND // denominator, callback))
        return True

    def start(self) -> None:
        if not self._cfg.enabled:
            if self._mod_jobs:
                with AsyncWorker._ignored_jobs_warning_lock:
                    if not AsyncWorker._ignored_jobs_warned:
                        AsyncWorker._ignored_jobs_warned = True
                        logger.warning("mod scheduled jobs ignored: async_worker.enabled=false")
            return
        with self._start_lock:
            if self._thread is not None or self._stop_event.is_set():
                return
            self._core.pager.set_redline(scan_redline)
            self._thread = threading.Thread(target=self._run, name="companion-async-worker", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _poll_digest(self) -> bool:
        if session_digest._digest_disabled():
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
            self._digest_client = RedlineGuardClient(session_digest.build_digest_client(self._core.config))

        def omit_guarded_failure(record: logging.LogRecord) -> bool:
            # run_session_digest already returns error:redline via its LLMError path.
            # Suppress only its redundant traceback; the guard owns the safe warning.
            return not (record.exc_info and isinstance(record.exc_info[1], _RedlineError))

        session_digest.logger.addFilter(omit_guarded_failure)
        try:
            return session_digest.run_session_digest(self._core, client=self._digest_client) != "disabled"
        finally:
            session_digest.logger.removeFilter(omit_guarded_failure)

    def _commit_memory(self) -> None:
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
        except Exception:
            # No exception, stdout, stderr, or paths: Git diagnostics may carry user data.
            logger.warning("memory auto-commit failed (%s)", step)

    def _run(self) -> None:
        now = time.monotonic_ns()
        drain_ns = self._cfg.drain_interval_seconds * _NS_PER_SECOND
        digest_ns = session_digest.DIGEST_IDLE_POLL_SECONDS * _NS_PER_SECOND
        git_ns = self._cfg.git_commit_interval_seconds * _NS_PER_SECOND
        next_drain, next_digest, next_git = now, now + digest_ns, now + git_ns
        host = getattr(self._core, "mod_host", None)
        # Track registrations, not callbacks: the same callable may also be registered directly.
        host_job_indices: set[int] = set()
        if host is not None:
            try:
                jobs = host.scheduled_jobs()
            except Exception:
                logger.warning("mod scheduled jobs unavailable")
            else:
                for interval, callback in jobs:
                    if self.register_mod_job(interval, callback):
                        host_job_indices.add(len(self._mod_jobs) - 1)
        schedule = [(now + interval, interval, callback) for interval, callback in self._mod_jobs]
        while not self._stop_event.is_set():
            if time.monotonic_ns() >= next_drain:
                try:
                    self._core.pager.periodic_drain()
                except Exception:
                    logger.warning("periodic memory drain failed")
                next_drain = time.monotonic_ns() + drain_ns
            if self._stop_event.is_set():
                return
            if next_digest is not None and time.monotonic_ns() >= next_digest:
                keep_polling = True
                try:
                    keep_polling = self._poll_digest()
                except Exception:
                    logger.warning("idle session digest failed")
                next_digest = time.monotonic_ns() + digest_ns if keep_polling else None
            if self._stop_event.is_set():
                return
            if time.monotonic_ns() >= next_git:
                self._commit_memory()
                next_git = time.monotonic_ns() + git_ns
            deadline = min(next_drain, next_git)
            if next_digest is not None:
                deadline = min(deadline, next_digest)
            for index, (next_job, interval, callback) in enumerate(schedule):
                if self._stop_event.is_set():
                    return
                if time.monotonic_ns() >= next_job:
                    try:
                        callback()
                    except Exception:
                        logger.warning("mod scheduled job failed")
                    finally:
                        if index in host_job_indices:
                            try:
                                refresh = getattr(host, "_refresh_after_job", None)
                                if callable(refresh):
                                    refresh()
                            except Exception:
                                logger.warning("mod state refresh after scheduled job failed")
                    next_job += interval
                    schedule[index] = (next_job, interval, callback)
                deadline = min(deadline, next_job)
            remaining = max(0, deadline - time.monotonic_ns())
            wait_ns = min(remaining, int(threading.TIMEOUT_MAX) * _NS_PER_SECOND)
            if self._stop_event.wait(wait_ns / _NS_PER_SECOND):
                return
