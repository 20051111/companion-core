"""Schedule one anchored notice, persist it, and expose it via the host hook."""
from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from pathlib import Path
from queue import Empty, Queue
from zoneinfo import ZoneInfo

from app.mod_host import OutboundMessage

from .anchors import OUTBOUND_PREFIX, Anchor, Parameters, scan_anchors
from .sources import find_repo_root, input_paths, read_active_cursor, read_messages
from .store import AnchorRecord, append_anchor, load_anchors

logger = logging.getLogger(__name__)


def sanitize_outbound_text(text: str, max_chars: int = 200) -> str:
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
    return " ".join("".join(kept).split())[:max(0, min(max_chars, 200))]


def render_outbound(anchor: Anchor, params: Parameters) -> str:
    # Sanitize quoted material separately: the final parenthesized msg ID is
    # trusted provenance metadata, not text copied from the conversation.
    suffix = f"（msg {anchor.msg_id}）。"
    budget = min(params.max_text_chars, 200) - len(suffix)
    if anchor.kind == "open_topic":
        head = f"{OUTBOUND_PREFIX} 用户 {anchor.silence_sec // 60} 分钟前的消息尚未得到回应"
        excerpt = sanitize_outbound_text(anchor.excerpt, budget - len(head) - len("：「」"))
        if excerpt and not any(term in excerpt for term in ("我", "在干嘛", "好无聊")):
            head += f"：「{excerpt}」"
    else:
        keyword = sanitize_outbound_text(anchor.keyword)
        head = f"{OUTBOUND_PREFIX} 用户曾提到「{keyword}」，对应时间点已到"
    return head + suffix if len(head) <= budget else ""


class HeartbeatMind:
    def __init__(
        self, *, data_dir: Path, raw_log_path: Path, db_path: Path,
        timezone: ZoneInfo, clock: Callable[[], float] = time.time,
        params: Parameters = Parameters(),
    ) -> None:
        self._path = data_dir / "anchors.jsonl"
        self._raw = raw_log_path
        self._db = db_path
        self._tz = timezone
        self._clock = clock
        self._params = params
        self._pending: Queue[OutboundMessage] = Queue(maxsize=1)
        self._sent_ids: set[str] = set()
        self._last_sent: int | None = None
        for record in load_anchors(self._path):
            sent, anchor_id = record.get("sent_at"), record.get("anchor_id")
            if type(sent) is int and isinstance(anchor_id, str):
                self._remember_sent(anchor_id, sent)

    def _remember_sent(self, anchor_id: str, sent_at: int) -> None:
        self._sent_ids.add(anchor_id)
        if self._last_sent is None or sent_at > self._last_sent:
            self._last_sent = sent_at

    def poll_outbound(self) -> tuple[OutboundMessage, ...]:
        try:
            return (self._pending.get_nowait(),)
        except Empty:
            return ()

    def scheduled_jobs(self) -> tuple[tuple[float, Callable[[], None]], ...]:
        interval = float(self._params.scan_interval_sec)
        return ((max(60.0, interval) if math.isfinite(interval) else 1800.0, self.scan),)

    def scan(self) -> None:
        try:
            self._scan_once()
        except Exception:
            logger.exception("heartbeat scheduled scan failed")

    def _scan_once(self) -> None:
        # The host runs scans serially; the coordinator only drains this slot.
        if self._pending.full():
            return
        now = int(self._clock())
        if self._last_sent is not None and now - self._last_sent < self._params.min_outbound_gap_sec:
            return
        messages = read_messages(self._raw, read_active_cursor(self._db))
        for anchor in scan_anchors(messages, now, self._tz, self._params):
            if anchor.anchor_id in self._sent_ids:
                continue
            text = render_outbound(anchor, self._params)
            if not text:
                continue
            record: AnchorRecord = {
                "anchor_id": anchor.anchor_id, "kind": anchor.kind, "msg_id": anchor.msg_id,
                "ts": anchor.ts, "silence_sec": anchor.silence_sec, "excerpt": anchor.excerpt,
                "sent_at": now, "text": text,
            }
            if append_anchor(self._path, record):
                self._remember_sent(anchor.anchor_id, now)
                self._pending.put_nowait(OutboundMessage(text=text))
            return


_instance: HeartbeatMind | None = None


def on_process_start() -> None:
    global _instance
    _instance = None
    try:
        root = find_repo_root(Path(__file__))
        if root is not None:
            raw, db, tz = input_paths(root)
            data_dir = root / "modsdata" / "heartbeat_mind"
            path = data_dir / "anchors.jsonl"
            if path.resolve() != path:
                raise ValueError("linked heartbeat storage path")
            _instance = HeartbeatMind(data_dir=data_dir, raw_log_path=raw, db_path=db, timezone=tz)
    except Exception:
        logger.exception("heartbeat initialization failed")


def poll_outbound() -> tuple[OutboundMessage, ...]:
    mind = _instance
    return () if mind is None else mind.poll_outbound()


def scheduled_jobs() -> tuple[tuple[float, Callable[[], None]], ...]:
    mind = _instance
    return () if mind is None else mind.scheduled_jobs()
