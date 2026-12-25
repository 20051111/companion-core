"""Client entry point for one active Companion workspace at a time."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app import cli_chat, fast_worker_queue, session_digest
from app.async_worker import AsyncWorker
from app.core import CompanionCore
from app.embedder import Embedder
from app.media import MediaLibrary
from app.session import TurnCoordinator

logger = logging.getLogger(__name__)


def _cleanup(step: str, action: Callable, *args: object) -> None:
    try:
        action(*args)
    except Exception:
        logger.warning("Workspace shutdown failed at %s", step, exc_info=True)


class Runtime:
    """Resources owned by build_runtime. Close before opening the next workspace."""

    def __init__(self, core: CompanionCore) -> None:
        self.core = core
        # Record resources as they start so failed startup uses the same teardown.
        self.coordinator: TurnCoordinator | None = None
        self.worker: AsyncWorker | None = None
        self.digest_stop: session_digest.IdleDigestStop | None = None
        self.timer_stop: cli_chat._PurifyDrainStop | None = None
        self._commit_on_close = False
        self._close_lock = threading.RLock()
        self._closed = False

    def close(self, abort_in_flight: bool = False) -> None:
        """Drain accepted work and release the workspace. Concurrent callers wait for completion.

        Pass ``abort_in_flight=True`` to immediately cancel any in-flight turn rather than waiting
        for it to finish; underlying HTTP clients are also closed to release connection pools.
        """
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            if self.coordinator is not None:
                if abort_in_flight:
                    _cleanup("coordinator", lambda: self.coordinator.close(abort=True))
                else:
                    _cleanup("coordinator", self.coordinator.close)

            timers = (("idle digest", self.digest_stop), ("purify drain", self.timer_stop))
            for name, stop in timers:
                if stop is not None:
                    _cleanup(f"stop {name}", stop.set)
            for name, stop in timers:
                if stop is not None:
                    _cleanup(f"join {name}", stop.join)
            if self.worker is not None:
                _cleanup("stop worker", self.worker.stop)
                _cleanup("join worker", self.worker.join)

            # A queued poll can itself launch a digest call that outlives its timeout.
            _cleanup("fast worker queue", fast_worker_queue.shutdown_shared_queue)
            _cleanup("digest calls", session_digest.wait_for_digest_threads)

            host = getattr(self.core, "mod_host", None)
            if host is not None:
                lifecycle = getattr(self.core, "lifecycle", None) or cli_chat._CoreLifecycle(host)
                _cleanup("session end", lifecycle, "on_session_end", ())
                _cleanup("process stop", lifecycle, "on_process_stop", ())
                # C7e's lifecycle closes the host in a finally block, even on hook failure.
                if not (isinstance(lifecycle, cli_chat._CoreLifecycle) and lifecycle._close_on_stop):
                    _cleanup("mod host", host.close)
            for label, attr in (
                ("main client", "client"),
                ("fallback client", "fallback_client"),
                ("purify client", "purify_client"),
                ("describer client", "_media_describer_client"),
            ):
                client = getattr(self.core, attr, None)
                closer = getattr(client, "close", None)
                if callable(closer):
                    _cleanup(label, closer)
            _cleanup("store", self.core.store.close)
            if self._commit_on_close and self.worker is not None:
                _cleanup("memory commit", self.worker._commit_memory)


def build_runtime(
    config_path: str | Path,
    *,
    mods_root: str | Path | None = None,
    embedder: Embedder | None = None,
    base_window: float = 2.0,
    on_user_message: Callable[[str], None] | None = None,
    on_reply: Callable[[str], None] | None = None,
    on_error: Callable[[str], None] | None = None,
    on_outbound_media: Callable[[str, tuple[str, ...]], None] | None = None,
    now: Callable[[], int] | None = None,
    media_library: MediaLibrary | None = None,
    delegate_read: Callable[[Any], tuple[str, ...]] | None = None,
    delegate_timeout: float | None = None,
) -> Runtime:
    """Start a workspace without configuring terminal IO or process-wide logging.

    Pass an absolute config.yaml path and, for packaged Mods, their source directory.
    Call close() from the owning client before switching workspaces: background queues
    are process-wide.
    """
    if not Path(config_path).is_absolute():
        raise ValueError("config_path must be an absolute workspace path")
    core = cli_chat.build_core(config_path, embedder=embedder, mods_root=mods_root)
    runtime = Runtime(core)
    try:
        host = getattr(core, "mod_host", None)
        if host is not None:
            host.call_hook("on_process_start")
        runtime.coordinator = TurnCoordinator(
            core, base_window=base_window, on_user_message=on_user_message,
            on_reply=on_reply, on_error=on_error, on_outbound_media=on_outbound_media,
            gate=getattr(core, "gate", None), inject=getattr(core, "inject", None),
            host=host, lifecycle=getattr(core, "lifecycle", None), now=now,
            media_library=media_library, delegate_read=delegate_read, delegate_timeout=delegate_timeout,
        )
        is_busy = runtime.coordinator.is_busy
        # The CLI factory also binds explicit profile/settlement backups, even when
        # automatic scheduling is off. Only a scheduled worker needs stop/join.
        worker = cli_chat.AsyncWorker(core, is_busy=is_busy)
        cfg = core.config.async_worker
        if not cfg.enabled:
            runtime.timer_stop = cli_chat._start_purify_drain_timer(core.pager)
        if cfg.enabled or cfg.mod_jobs_enabled:
            runtime.worker = worker
            worker.start()
        if not cfg.enabled and not session_digest.digest_disabled_for(core.config):
            runtime.digest_stop = session_digest.start_idle_digest(core, is_busy=is_busy)
        runtime._commit_on_close = cfg.enabled and cfg.git_commit_interval_seconds > 0
        return runtime
    except Exception:
        runtime.close()
        raise
