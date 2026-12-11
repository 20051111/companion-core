"""Frontend-independent turn batching and cooperative cancellation."""

import logging
import re
import threading
import time
from collections.abc import Callable

from app.core import CompanionCore, CoreError

logger = logging.getLogger(__name__)

SHORT_WINDOW_FACTOR = 0.5
LONG_WINDOW_FACTOR = 2.0
DEFAULT_WINDOW_FACTOR = 1.0
INCOMPLETE_OPENERS = ("在吗", "等下", "等等", "顺便", "对了", "那个", "还有", "然后", "其实", "我想")
ENDING_PUNCTUATION = ("？", "?", "！", "!", "。")
TRAILING_INCOMPLETE = ("，", ",", "、", "：", ":", "…", "...")
LONG_TEXT_THRESHOLD = 15
_MEDIA_ONLY = re.compile(r"^(?:\[[^\]]*\]|【[^】]*】|\s)+$")


def compute_window(text: str, base_window: float) -> float:
    """按最新一条消息的表面特征选静默窗口（纯无状态字符串规则）。"""
    if base_window <= 0:
        return 0.0
    stripped = text.strip()
    if (
        not stripped
        or _MEDIA_ONLY.fullmatch(stripped)
        or stripped.endswith(TRAILING_INCOMPLETE)
        or stripped.startswith(INCOMPLETE_OPENERS)
    ):
        return LONG_WINDOW_FACTOR * base_window
    if stripped.endswith(ENDING_PUNCTUATION) or len(stripped) >= LONG_TEXT_THRESHOLD:
        return SHORT_WINDOW_FACTOR * base_window
    return DEFAULT_WINDOW_FACTOR * base_window


class TurnCoordinator:
    def __init__(
        self,
        core: CompanionCore,
        *,
        base_window: float = 2.0,
        on_user_message: Callable[[str], None] | None = None,
        on_reply: Callable[[str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self._core = core
        self._base_window = base_window
        self._on_user_message = on_user_message
        self._on_reply = on_reply
        self._on_error = on_error
        self._buffer: list[tuple[str, list[str] | None, int]] = []
        self._lock = threading.Lock()
        # RawLog allocates IDs by reading then appending; never nest these locks.
        self._log_lock = threading.Lock()
        self._deadline: float | None = None
        self._cancel: threading.Event | None = None
        self._state = "IDLE"
        self._wakeup = threading.Event()
        self._stop = False
        self._legacy = base_window <= 0
        self._idle = threading.Event()
        self._idle.set()
        self._worker = threading.Thread(target=self._run, name="companion-turn-worker", daemon=True)
        self._worker.start()

    @staticmethod
    def _notify(callback: Callable[[str], None] | None, name: str, message: str) -> None:
        if callback is not None:
            try:
                callback(message)
            except Exception:
                logger.exception("Turn coordinator %s callback failed", name)

    def submit(self, text: str, media: list[str] | None = None) -> None:
        with self._log_lock:
            message = self._core.ingest_user(text, media)
        self._notify(self._on_user_message, "on_user_message", text)
        with self._lock:
            if self._state == "IN_FLIGHT" and self._cancel is not None and not self._legacy:
                self._cancel.set()
            self._buffer.append((text, media, message.msg_id))
            self._deadline = time.monotonic() + (0.0 if self._legacy else compute_window(text, self._base_window))
            if self._state == "IDLE":
                self._state = "DEBOUNCING"
            self._idle.clear()
        self._wakeup.set()

    def flush(self) -> None:
        with self._lock:
            if not self._buffer and self._state == "IDLE":
                return
            self._deadline = time.monotonic()
        self._wakeup.set()

    def barrier(self, *, abort: bool = False) -> None:
        with self._lock:
            self._deadline = time.monotonic()
            if abort:
                if self._cancel is not None:
                    self._cancel.set()
                self._buffer.clear()
                if self._state == "DEBOUNCING":
                    self._state = "IDLE"
                    self._idle.set()
        self._wakeup.set()
        self._idle.wait()

    def close(self) -> None:
        with self._lock:
            self._stop = True
            self._deadline = time.monotonic()
        self._wakeup.set()
        self._worker.join()

    def is_busy(self) -> bool:
        with self._lock:
            return self._state != "IDLE" or bool(self._buffer)

    def _run(self) -> None:
        while True:
            with self._lock:
                timeout = None if self._deadline is None else max(0.0, self._deadline - time.monotonic())
            if timeout is None:
                self._wakeup.wait()
            else:
                self._wakeup.wait(timeout=timeout)
            self._wakeup.clear()
            with self._lock:
                if self._state == "IDLE" and not self._buffer:
                    if self._stop:
                        return
                    # An idle barrier may have set a deadline without queuing work.
                    self._deadline = None
                if (
                    self._state != "DEBOUNCING"
                    or self._deadline is None
                    or time.monotonic() < self._deadline
                ):
                    continue
                if self._legacy:
                    batch = self._buffer[:1]
                    del self._buffer[:1]
                else:
                    batch = self._buffer[:]
                    self._buffer.clear()
                cancel = self._cancel = threading.Event()
                self._state = "IN_FLIGHT"
            try:
                self._process_batch(batch, cancel)
            except Exception as exc:
                self._notify(self._on_error, "on_error", str(exc))
            finally:
                self._finish_batch()

    def _process_batch(
        self, batch: list[tuple[str, list[str] | None, int]], cancel: threading.Event,
    ) -> None:
        joined = "\n".join(text for text, _, _ in batch)
        last_msg_id = batch[-1][2]
        ctx = self._core.prepare(
            joined, mark_accessed=False, cancel=cancel, last_msg_id=last_msg_id,
        )
        if ctx is None:
            return
        try:
            reply = self._core.generate(ctx, cancel=cancel)
        except CoreError:
            if cancel.is_set():
                return
            raise

        with self._lock:
            # Passing this check is the commit point, ordered against submit/abort.
            # Later cancellation signals cannot interrupt the log write or reply.
            if cancel.is_set():
                return
        with self._log_lock:
            reply = self._core.commit(ctx, reply)
        self._notify(self._on_reply, "on_reply", reply)
        try:
            self._core.pager.evict()
        except Exception:
            logger.exception("Memory paging failed after reply")

    def _finish_batch(self) -> None:
        with self._lock:
            self._cancel = None
            if self._buffer:
                self._state = "DEBOUNCING"
            else:
                self._state = "IDLE"
                self._deadline = None
                self._idle.set()
        self._wakeup.set()
