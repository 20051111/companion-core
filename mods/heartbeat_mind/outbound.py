"""Orchestrate model brainstorming, the durable idea pool and host delivery."""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from queue import Empty, Queue
from zoneinfo import ZoneInfo

from app.mod_host import OutboundMessage

from .anchors import OUTBOUND_PREFIX, Parameters, scan_anchors
from .brainstorm import BackgroundClient, brainstorm
from .ideas import has_credential, expire, merge, trim
from .params import DEFAULTS, Params, load_params
from .prompting import render_material
from .sources import find_repo_root, input_paths, read_active_cursor, read_messages
from .store import legacy_last_sent, load_pool, save_pool

logger = logging.getLogger(__name__)
_last_warn: dict[str, float] = {}
_background_client: BackgroundClient | None = None


def _warn(reason: str, rejected: int = 0) -> None:
    now = time.monotonic()
    last = _last_warn.get(reason)
    if last is not None and now - last < 600:
        return
    _last_warn[reason] = now
    if rejected:
        logger.warning("heartbeat: %s (rejected=%d)", reason, rejected)
    else:
        logger.warning("heartbeat: %s", reason)


def sanitize_outbound_text(text: str, max_chars: int = 120) -> str:
    """Remove untrusted asides, including nested actions and truncated tails."""
    pairs = {"(": ")", "（": "）", "*": "*"}
    end_markers = pairs.values()
    stack: list[str] = []
    kept: list[str] = []
    for char in text:
        if stack and char == stack[-1]:
            stack.pop()
        elif char in pairs:
            stack.append(pairs[char])
        elif not stack and char not in end_markers:
            kept.append(char)
    return " ".join("".join(kept).split())[:max_chars].rstrip()


def bind_background_client(client: BackgroundClient | None) -> None:
    global _background_client
    _background_client = client


class HeartbeatMind:
    def __init__(
        self, *, data_dir: Path, raw_log_path: Path, db_path: Path,
        timezone: ZoneInfo, clock: Callable[[], float] = time.time, params: Params = DEFAULTS,
    ) -> None:
        self._path = data_dir / "ideas.json"
        legacy = data_dir / "anchors.jsonl"
        if any(path.is_symlink() or path.is_junction() for path in (self._path, legacy, data_dir, data_dir.parent)):
            raise ValueError("linked heartbeat storage path")
        self._raw = raw_log_path
        self._db = db_path
        self._tz = timezone
        self._clock = clock
        self._params = params
        self._anchor_params = Parameters(recent_n=params.recent_n, silence_threshold_sec=params.silence_threshold_sec,
                                         time_mention_max_age_sec=params.time_mention_max_age_sec)
        self._pending: Queue[OutboundMessage] = Queue(maxsize=1)
        self._ideas = load_pool(self._path)
        self._last_brainstorm: int | None = None
        old_sent = legacy_last_sent(legacy)
        sent_times = [idea.sent_at for idea in self._ideas.values() if idea.sent_at is not None]
        if old_sent is not None:
            sent_times.append(old_sent)
        self._last_sent = max(sent_times, default=None)

    @property
    def _client(self) -> BackgroundClient | None:
        return _background_client

    def poll_outbound(self) -> tuple[OutboundMessage, ...]:
        try:
            return (self._pending.get_nowait(),)
        except Empty:
            return ()

    def scheduled_jobs(self) -> tuple[tuple[float, Callable[[], None]], ...]:
        return ((float(self._params.scan_interval_sec), self.scan),)

    def scan(self) -> None:
        try:
            self._scan_once()
        except Exception:
            logger.exception("heartbeat scheduled scan failed")

    def _scan_once(self) -> None:
        client = self._client
        if client is None:
            _warn("no_client")
            return
        now = int(self._clock())
        params = self._params
        if self._last_brainstorm is not None and now - self._last_brainstorm < params.min_brainstorm_gap_sec:
            return
        if not self._pending.empty():
            return

        # Stage expiry and all edits in a new pool: failed brainstorms never change durable state.
        pool = expire(self._ideas, now, params.idea_ttl_sec)
        messages = read_messages(self._raw, read_active_cursor(self._db))
        anchors = scan_anchors(messages, now, self._tz, self._anchor_params)
        local = datetime.fromtimestamp(now, self._tz)
        material = render_material(anchors=anchors, messages=messages, local=local, ideas=pool.values(),
                                   recent_n=params.recent_n, send_threshold=params.send_threshold)
        drafts, rejected, error = brainstorm(client, material, now=now, day=local.date().isoformat(),
                                              max_text_chars=params.max_text_chars)
        if error is not None:
            _warn(error)
            return
        if len(drafts) < params.min_ideas:
            _warn("too_few_ideas", rejected)
            return
        if rejected:
            _warn("invalid_ideas", rejected)
        self._last_brainstorm = int(self._clock())

        merge(pool, drafts)
        trim(pool, params.max_pool_size)
        message = None
        if (self._last_sent is None or now - self._last_sent >= params.min_outbound_gap_sec) and self._pending.empty():
            best = max((idea for idea in pool.values() if idea.state == "shelved" and idea.score >= params.send_threshold),
                       key=lambda idea: (idea.score, idea.created_at), default=None)
            if best is not None:
                text = sanitize_outbound_text(best.text, params.max_text_chars)
                if not text or has_credential(best.text) or has_credential(text):
                    del pool[best.idea_id]
                    _warn("unsafe_outbound", 1)
                else:
                    suffix = f"（msg {best.anchor_msg_id}）" if best.anchor_msg_id else ""
                    message = OutboundMessage(text=f"{OUTBOUND_PREFIX} {text}{suffix}")
                    pool[best.idea_id] = replace(best, state="sent", sent_at=now)
        if not save_pool(self._path, pool):
            _warn("pool_write_failed")
            return
        self._ideas = pool
        if message is not None:
            self._last_sent = now
            self._pending.put_nowait(message)


_instance: HeartbeatMind | None = None


def on_process_start() -> None:
    global _instance
    _instance = None
    try:
        root = find_repo_root(Path(__file__))
        if root is not None:
            raw, db, tz = input_paths(root)
            data_dir = root / "modsdata" / "heartbeat_mind"
            params = load_params(data_dir)
            _instance = HeartbeatMind(data_dir=data_dir, raw_log_path=raw, db_path=db, timezone=tz, params=params)
    except Exception:
        logger.exception("heartbeat initialization failed")


def poll_outbound() -> tuple[OutboundMessage, ...]:
    mind = _instance
    return () if mind is None else mind.poll_outbound()


def scheduled_jobs() -> tuple[tuple[float, Callable[[], None]], ...]:
    mind = _instance
    return () if mind is None else mind.scheduled_jobs()
