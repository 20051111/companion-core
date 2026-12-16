"""Frontend-independent turn batching and cooperative cancellation."""

import hashlib
import logging
import re
import threading
import time
from collections.abc import Callable
from typing import Any

from app.capabilities import MEDIA_IN_AUDIO, declared_capabilities
from app.core import CompanionCore, CoreError, sanitize_reply
from app.media import (
    AUDIO_UNAVAILABLE_PLACEHOLDER, DIRECT_READ_AUDIO_MIMES, MediaCandidate, MediaError,
    MediaLibrary, MediaRejectionReason, audio_to_wav, gate_media,
)
from app.mod_host import PENDING_INBOX_KEY, OutboundMessage, TurnInfo
from app.outbound_guard import is_sensitive_caption

logger = logging.getLogger(__name__)

SHORT_WINDOW_FACTOR = 0.5
LONG_WINDOW_FACTOR = 2.0
DEFAULT_WINDOW_FACTOR = 1.0
INCOMPLETE_OPENERS = ("在吗", "等下", "等等", "顺便", "对了", "那个", "还有", "然后", "其实", "我想")
ENDING_PUNCTUATION = ("？", "?", "！", "!", "。")
TRAILING_INCOMPLETE = ("，", ",", "、", "：", ":", "…", "...")
LONG_TEXT_THRESHOLD = 15
_MEDIA_ONLY = re.compile(r"^(?:\[[^\]]*\]|【[^】]*】|\s)+$")


# The detector now lives in the cycle-free ``app.outbound_guard`` module so the commit path
# can reuse it. The private alias is kept for callers that still reference the old name.
_sensitive_caption = is_sensitive_caption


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
        gate: Callable[[Any], bool] | None = None,
        inject: Callable[[Any], tuple[str, ...]] | None = None,
        host: Any | None = None,
        lifecycle: Callable[[str, tuple[object, ...]], None] | None = None,
        now: Callable[[], int] | None = None,
        media_library: MediaLibrary | None = None,
        on_outbound_media: Callable[[str, tuple[str, ...]], None] | None = None,
    ) -> None:
        self._core = core
        # C2a: the library shared with the pager. Stored by reference only; constructing the
        # coordinator never touches the index or the filesystem. An explicit injection wins,
        # otherwise the core's own library is inherited. Missing library disables direct reads
        # only; history placeholders depend solely on the media config.
        self._media_library = (
            media_library if media_library is not None else getattr(core, "media_library", None)
        )
        self._base_window = base_window
        self._on_user_message = on_user_message
        self._on_reply = on_reply
        # C4': optional wiring entry for adapters. Keyword-only and defaulted to None, so every
        # existing construction (positional order, defaults, behaviour) is byte-identical; the
        # closed state still has no callback and therefore no dispatch and no extra IO.
        self._on_outbound_media: Callable[[str, tuple[str, ...]], None] | None = on_outbound_media
        self._on_error = on_error
        self._gate = gate
        self._inject = inject
        self._host = host
        self._lifecycle = lifecycle
        self._now = now if now is not None else (lambda: int(time.time()))
        self._pending: dict[int, tuple[str, list[str] | None]] = {}
        # C2b: request-only media notes (e.g. a degraded voice segment) keyed by the logged
        # message ID. They never enter raw_logs; they are forwarded to the context builder
        # through ``media_note`` and dropped once the turn that owns them has been prepared.
        self._notes: dict[int, str] = {}
        self._pending_max = 0  # Watermark is the FIRST unreplied user ID, not the latest ID.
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
        if gate is not None:
            self._restore_pending()
        self._worker = threading.Thread(target=self._run, name="companion-turn-worker", daemon=True)
        self._worker.start()

    @staticmethod
    def _notify(callback: Callable[[str], None] | None, name: str, message: str) -> None:
        if callback is not None:
            try:
                callback(message)
            except Exception:
                logger.exception("Turn coordinator %s callback failed", name)

    def submit(self, text: str, media: list[str] | None = None, media_note: str = "") -> None:
        """Queue one user message.

        ``media_note`` (C2b) is a request-only remark about media that could not be sent in
        this turn. It is never logged: it reaches the model through the context builder's
        ``media_note`` channel only, and only while media is enabled.
        """
        with self._log_lock:
            message = self._core.ingest_user(text, media)
            if self._media_enabled():
                # Queue the logged snapshot, never the caller's mutable, unfiltered list.
                media = list(message.media_refs)
        self._notify(self._on_user_message, "on_user_message", text)
        with self._lock:
            if self._state == "IN_FLIGHT" and self._cancel is not None and not self._legacy:
                self._cancel.set()
            self._buffer.append((text, media, message.msg_id))
            if media_note and self._media_enabled():
                self._notes[message.msg_id] = media_note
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

    def _notify_lifecycle(self, name: str, *args: object) -> None:
        if self._lifecycle is not None:
            try:
                self._lifecycle(name, args)
            except Exception:
                logger.exception("Turn coordinator lifecycle callback failed")

    def _restore_pending(self) -> None:
        try:
            get_state = getattr(getattr(self._core, "store", None), "get_state", None)
            if get_state is None or (level := int(get_state(PENDING_INBOX_KEY) or 0)) <= 0:
                return
            pending = {}
            for msg in reversed(self._core.raw_log.read_all()):
                if msg.msg_id < level:
                    break
                # Independent media sends do not answer the gated user batch.
                if msg.role == "assistant" and msg.media_refs:
                    continue
                if msg.role != "user":
                    break  # Never replay users across a completed reply.
                pending[msg.msg_id] = (msg.text, list(msg.media_refs))
            self._pending = dict(reversed(pending.items()))
            self._pending_max = min(self._pending, default=0)
        except Exception:
            logger.warning("pending inbox watermark not restored", exc_info=True)

    def _save_pending(self) -> None:
        try:
            set_state = getattr(getattr(self._core, "store", None), "set_state", None)
            if set_state is not None:
                set_state(PENDING_INBOX_KEY, str(self._pending_max))
        except Exception:
            logger.warning("pending inbox watermark not saved", exc_info=True)

    def _clear_pending(self) -> None:
        self._pending.clear()
        self._pending_max = 0
        self._save_pending()

    def _poll_outbound(self, cancel: threading.Event) -> None:
        try:
            collect = getattr(self._host, "collect_outbound", None)
            messages = collect() if collect is not None else ()
        except (Exception, SystemExit):
            # Do not raise the placeholder: that would chain the original exception.
            logger.error("Outbound poll failed", exc_info=RuntimeError("Poll details redacted"))
            return
        for message in messages:
            if cancel.is_set():
                return
            try:
                if not issubclass(type(message), OutboundMessage):
                    raise TypeError
                text, refs = message.text, message.media
                if type(text) is not str or not text or type(refs) is not tuple:
                    raise ValueError
                if not refs:
                    self.submit(text, None)
                    continue
                if (
                    type(message) is not OutboundMessage
                    or _sensitive_caption(text)
                    # The raw body may be clean while the sanitised one is not: ``commit``
                    # strips lone pipes before appending, which can splice ``r|key=`` back
                    # into a credential. Check what would actually be persisted, too.
                    or _sensitive_caption(self._sanitized_preview(text))
                    or self._host.media_service.validate_outbound(refs) is None
                ):
                    raise ValueError
            except (Exception, SystemExit):
                logger.warning("Outbound message rejected")
                continue

            # An attachment envelope is a finished reply, not input for another turn.
            try:
                with self._log_lock:
                    if cancel.is_set():
                        return
                    reply = self._core.commit(None, text, media_refs=list(refs))
            except (Exception, SystemExit):
                logger.warning("Outbound media commit failed")
                continue

            # Deliver only committed text, outside both locks. Never log transport details.
            try:
                if self._on_outbound_media is not None:
                    self._on_outbound_media(reply, refs)
                elif self._on_reply is not None:
                    self._on_reply(reply)
            except (Exception, SystemExit):
                logger.warning("Outbound media dispatch failed")

    def _sanitized_preview(self, text: str) -> str:
        """Return the caption as ``core.commit`` would persist it, without any side effect.

        Pure string work: no IO, no logging, no lock. It only runs for attachment envelopes
        (a plain-text outbound message never reaches it), and a failure to preview falls back
        to the raw text, which the caller has already checked.
        """
        try:
            return sanitize_reply(text, self._core.config.output)
        except Exception:
            return text

    def _take_batch(self) -> list[tuple[str, list[str] | None, int]]:
        # Caller owns _lock. A legacy turn keeps the one-message boundary.
        count = 1 if self._legacy else len(self._buffer)
        batch = self._buffer[:count]
        del self._buffer[:count]
        self._state = "IN_FLIGHT"
        return batch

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
                cancel = self._cancel = threading.Event()
                # Closing must drain the queue, not keep replenishing it with new work.
                poll = self._host is not None and not self._stop
                if poll:
                    self._state = "POLLING"
                else:
                    batch = self._take_batch()
            try:
                if poll:
                    # The polling hook calls submit(), so neither coordinator lock may be held.
                    self._poll_outbound(cancel)
                    with self._lock:
                        if cancel.is_set():
                            continue  # An abort may have cleared the buffer during the poll.
                        batch = self._take_batch()
                self._process_batch(batch, cancel)
            except Exception as exc:
                self._notify(self._on_error, "on_error", str(exc))
            finally:
                self._finish_batch()

    def _media_enabled(self) -> bool:
        """Whether the config enables media: a pure attribute read, never any IO."""
        return bool(getattr(getattr(self._core.config, "media", None), "enabled", False))

    @staticmethod
    def _local_reference(library: MediaLibrary, ref: object) -> object:
        """Rewrite a legacy ``<memory dir name>/media/...`` ref into the library's own form.

        The library only understands ``media/...``, absolute paths inside its root and the
        ``memory/media/...`` prefix, so a gateway that wrote refs under the real memory directory
        name must keep working. Pure string work: no filesystem access, and raw_logs are never
        rewritten — only the ref handed to the gate is normalized.
        """
        if not isinstance(ref, str) or not ref:
            return ref
        name = getattr(getattr(library, "memory_dir", None), "name", "")
        if not name or name == "memory":
            return ref
        text = ref.replace("\\", "/")
        prefix = f"{name}/media/"
        return "media/" + text[len(prefix):] if text.startswith(prefix) else ref

    def _media_gate(self, batch: list[tuple[str, list[str] | None, int]]) -> tuple[tuple[dict, ...], str]:
        """Gate the current batch's media and return ``(rich elements, audio note)``.

        Returns ``((), "")`` while media is disabled or no library is wired: no gate, lookup,
        index read or file IO happens in that state and no warning is logged. Only the rows of
        *this* batch are candidates; pending rows merged into the turn are history and never
        re-sent. A rejected or unusable item is stripped and the turn proceeds as plain text
        with one warning that carries counts and reason codes only — never a path, URL or bytes.

        C2a parity: while the audio modality is **not** declared, every ref is still declared as
        an image candidate and nothing is inspected beforehand — no index lookup, no pre-read, no
        kind guessing from the file name — so a config or capability rejection can never touch
        the filesystem.

        C2b: once audio is declared (``media.input ∩ models.main_chat_input``), the kind comes
        from the index metadata only (``lookup_many``, no payload IO) and an archived original
        is recognised by its string shape. Audio that the gate accepts is sent as its original
        bytes when its indexed mime is directly readable, otherwise it is transcoded to WAV in
        memory; anything that cannot be sent degrades and the shared
        ``AUDIO_UNAVAILABLE_PLACEHOLDER`` is returned as a request-only note (never ``raw_logs``,
        never a second placeholder). ``gate_media`` still decides in its own order
        (config declaration → main-model capability → real file check); its per-candidate
        WARNING is switched off here because the turn emits a single aggregate warning instead.
        """
        core = self._core
        library = self._media_library
        if library is None or not self._media_enabled():
            return (), ""
        refs = [self._local_reference(library, ref) for _, media, _ in batch for ref in media or ()]
        if not refs:
            return (), ""
        audio_declared = MEDIA_IN_AUDIO in declared_capabilities(core.config)
        known = library.lookup_many(refs) if audio_declared else {}
        candidates = []
        for ref in refs:
            record = known.get(ref)
            is_audio = audio_declared and (
                (record is not None and record.kind == "audio") or library.is_archived(ref)
            )
            candidates.append(MediaCandidate("audio" if is_audio else "image", ref))
        try:
            result = gate_media(
                candidates, config=core.config,
                main_input_capabilities=core.main_input_capabilities, library=library,
                log_rejections=False,
            )
        except Exception:
            # A media failure must never take the main chain down; fall back to plain text.
            logger.warning("Turn media could not be prepared (%d item(s) stripped)", len(candidates))
            degraded = any(candidate.kind == "audio" for candidate in candidates)
            return (), AUDIO_UNAVAILABLE_PLACEHOLDER if degraded else ""
        audio_degraded = any(
            candidates[item.index].kind == "audio" for item in result.rejected
        )
        elements = []
        stripped = 0
        for item in result.accepted:
            record = item.record
            if record.kind == "audio":
                if not audio_declared:
                    # C2a parity: audio is not declared, so it is stripped exactly as before.
                    stripped += 1
                    continue
                try:
                    data = library.read_bytes(record.path)
                    if hashlib.sha256(data).hexdigest() != record.sha256:
                        raise MediaError("media changed after the gate validated it")
                    if record.mime in DIRECT_READ_AUDIO_MIMES:
                        elements.append({"kind": "audio", "data": data, "mime": record.mime})
                    else:
                        elements.append({
                            "kind": "audio", "data": audio_to_wav(data), "mime": "audio/wav",
                        })
                except Exception:
                    # Unreadable, changed or undecodable audio: strip, never raise, tell the model.
                    stripped += 1
                    audio_degraded = True
                continue
            if record.kind != "image":
                # llm._validate_media only sends images and audio; anything else is stripped.
                stripped += 1
                continue
            try:
                data = library.read_bytes(record.path)
            except Exception:
                stripped += 1  # Accepted by the gate but unreadable now: strip, do not raise.
                continue
            if hashlib.sha256(data).hexdigest() != record.sha256:
                stripped += 1  # The file changed after the gate validated it: never send it.
                continue
            elements.append({"kind": "image", "data": data, "mime": record.mime})
        if result.rejected or stripped:
            reasons = sorted({item.reason.value for item in result.rejected})
            logger.warning(
                "Turn media stripped (%d rejected, %d non-image; reasons: %s)",
                len(result.rejected), stripped, ",".join(reasons) or "none",
            )
        return tuple(elements), AUDIO_UNAVAILABLE_PLACEHOLDER if audio_degraded else ""

    def _process_batch(
        self, batch: list[tuple[str, list[str] | None, int]], cancel: threading.Event,
    ) -> None:
        joined = "\n".join(text for text, _, _ in batch)
        last_msg_id = batch[-1][2]
        turn_msg_ids = tuple(msg_id for _, _, msg_id in batch)
        note_ids = turn_msg_ids
        turn = None
        blocks: tuple[str, ...] = ()
        if self._gate is not None or self._inject is not None or self._lifecycle is not None:
            turn = TurnInfo(msg_ids=turn_msg_ids, text=joined, now=self._now())
            self._notify_lifecycle("on_turn_start", turn)
            if self._gate is not None:
                try:
                    allowed = bool(self._gate(turn))
                except Exception:
                    logger.error("Turn gate failed; allowing turn", exc_info=True)
                    allowed = True
                if not allowed:
                    self._pending.update((msg_id, (text, media)) for text, media, msg_id in batch)
                    self._pending_max = min(self._pending)
                    self._save_pending()
                    return

            prompt_turn = turn
            if self._pending:
                # Rows are already in the active window; only the retrieval query and
                # injection hook need the combined batch. Never append these rows again.
                pending_ids = tuple(sorted(self._pending))
                joined = "\n".join([*(self._pending[msg_id][0] for msg_id in pending_ids), joined])
                prompt_turn = TurnInfo(msg_ids=(*pending_ids, *turn.msg_ids), text=joined, now=turn.now)
                note_ids = (*pending_ids, *turn_msg_ids)
                self._clear_pending()
            if self._inject is not None:
                try:
                    blocks = self._inject(prompt_turn)
                except Exception:
                    logger.exception("Turn coordinator inject callback failed")

        if blocks:
            self._core.injected_blocks = blocks
        # C2b: the gate runs before the context is built so a degraded voice segment can reach
        # the request text through media_note. It never depends on the built context.
        elements, gate_note = self._media_gate(batch)
        if self._media_enabled():
            # C2b: request-only notes of this batch (deduplicated, order preserved). They are
            # consumed here so a later turn can never inherit them.
            with self._lock:
                notes = [self._notes.pop(msg_id, "") for msg_id in note_ids]
            media_note = " ".join(dict.fromkeys(note for note in (*notes, gate_note) if note))
            # Only this batch is live. History and pending rows keep their placeholders
            # even when _media_gate has no library and can only return a text-only request.
            ctx = self._core._prepare_turn(
                joined, mark_accessed=False, cancel=cancel, last_msg_id=last_msg_id,
                turn_msg_ids=turn_msg_ids, media_placeholder=True, media_note=media_note,
            )
        else:
            # Closed state: the public C0 contract only, no C2a argument forwarded, so the built
            # prompt stays byte-identical to the pre-C2a turn.
            ctx = self._core.prepare(
                joined, mark_accessed=False, cancel=cancel, last_msg_id=last_msg_id,
            )
        if ctx is None:
            return
        self._core._rich_request = elements
        try:
            try:
                reply = self._core.generate(ctx, cancel=cancel)
            except CoreError:
                if cancel.is_set():
                    return
                raise
        finally:
            # Never leak this turn's bytes into the next one, whatever happened above.
            self._core._rich_request = ()

        with self._lock:
            # Passing this check is the commit point, ordered against submit/abort.
            # Later cancellation signals cannot interrupt the log write or reply.
            if cancel.is_set():
                return
        with self._log_lock:
            reply = self._core.commit(ctx, reply)
        if turn is not None:
            self._notify_lifecycle("on_turn_end", turn, reply)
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
