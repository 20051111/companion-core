"""35k/15k active-window paging and episodic-memory purification."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from threading import RLock
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import tiktoken

from app.embedder import Embedder
from app.hard_facts import HardFactStore
from app.llm import NON_RETRYABLE_KINDS, ChatClient, LLMError, parse_json_lenient
from app.media_descriptions import render_purify_media_line
from app.profile_queue import ProfileQueue
from app.profile_settlement import settle_profiles
from app.purify_v8 import ACTIVE_LIMIT, V8Batch, parse_batch, render_context, v8_enabled
from app.rawlog import RawLog, RawLogError, RawMessage
from app.retrieval import cosine
from app.store import Store

logger = logging.getLogger(__name__)

PENDING_ALERT_COUNT = 5
# C6d②：可选按龄期清扫的模块级默认阈值（不落配置，缺省即关闭）。
HYGIENE_EXPIRE_DAYS = 180
HYGIENE_MAX_IMPORTANCE = 3
PENDING_ALERT_AGE_SECONDS = 24 * 3600
PURIFY_DRAIN_INTERVAL_SECONDS = 600
PROBE_TIMEOUT_SECONDS = 10.0


def default_connectivity_probe() -> bool:
    """Check transport reachability without authenticating or calling a model."""
    request = urllib.request.Request(
        "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist",
        data=b"{}", headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=PROBE_TIMEOUT_SECONDS):
            return True
    except urllib.error.HTTPError as exc:
        exc.close()
        return True
    except (urllib.error.URLError, OSError, TimeoutError):
        return False
    except Exception as exc:
        logger.warning("purification connectivity probe failed: %s", exc)
        return False


class PagerError(Exception):
    """Raised when paging or purification cannot be completed."""


@lru_cache(maxsize=None)
def _encoding(name: str) -> Any:
    try:
        return tiktoken.get_encoding(name)
    except Exception as exc:
        raise PagerError(f"cannot load tokenizer {name!r}: {exc}") from exc


def estimate_tokens(text: str, *, token_estimator: str, tiktoken_encoding: str) -> int:
    """Estimate text tokens using the configured offline tokenizer."""
    if not isinstance(text, str):
        raise PagerError("text must be a string")
    if token_estimator != "tiktoken":
        raise PagerError(f"unsupported token estimator: {token_estimator!r}")
    try:
        return len(_encoding(tiktoken_encoding).encode(text))
    except PagerError:
        raise
    except Exception as exc:
        raise PagerError(f"cannot estimate tokens: {exc}") from exc


_MEDIA_TILE_PIXELS = 768
_MEDIA_TILE_TOKENS = 258
_MEDIA_AUDIO_TOKENS_PER_SECOND = 32


def estimate_media_tokens(record: Any) -> int:
    """Estimate the paging weight of one indexed media record; never opens media.

    Images cost 258 tokens per 768x768 tile (a partial tile counts as one); audio
    costs 32 tokens per second rounded up. Any other kind, missing field or
    non-finite/non-numeric value weighs zero. Index metadata only: this is a page
    rotation weight, not an exact billing figure.
    """
    kind = _media_field(record, "kind")
    if kind == "image":
        width = _media_number(_media_field(record, "width"))
        height = _media_number(_media_field(record, "height"))
        if width is None or height is None:
            return 0
        tiles = max(1, math.ceil(width / _MEDIA_TILE_PIXELS)) * max(1, math.ceil(height / _MEDIA_TILE_PIXELS))
        return _MEDIA_TILE_TOKENS * tiles
    if kind == "audio":
        seconds = _media_number(_media_field(record, "duration_seconds"))
        if seconds is None:
            return 0
        return math.ceil(seconds * _MEDIA_AUDIO_TOKENS_PER_SECOND)
    return 0


def _media_field(record: Any, name: str) -> Any:
    """Read one index field by attribute first, then by key; missing is ``None``."""
    try:
        return getattr(record, name)
    except AttributeError:
        pass
    try:
        return record[name]
    except (TypeError, KeyError, IndexError):
        return None


def _media_number(value: Any) -> float | None:
    """Accept only real int/float (bool counts as 1) as a positive finite number, else ``None``.

    Strings, ``None`` and every other type are never coerced: a value that is not
    already numeric weighs zero rather than being parsed into a number.
    """
    if isinstance(value, bool):
        return 1.0
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        return None
    return number


class TokenEstimator:
    """Callable adapter carrying the window tokenizer configuration."""

    def __init__(self, *, token_estimator: str, tiktoken_encoding: str) -> None:
        self.token_estimator = token_estimator
        self.tiktoken_encoding = tiktoken_encoding

    def __call__(self, text: str) -> int:
        return estimate_tokens(
            text,
            token_estimator=self.token_estimator,
            tiktoken_encoding=self.tiktoken_encoding,
        )


@dataclass(frozen=True, slots=True)
class Boundary:
    cut_index: int
    score: float
    cut_msg_id: int


@dataclass(frozen=True, slots=True)
class EvictResult:
    cut: Boundary | None
    evicted_count: int
    inserted_ids: tuple[str, ...]
    updated_ids: tuple[str, ...]
    skipped: bool
    reason: str
    backup_path: str | None
    deferred: bool = False
    hard_fact_count: int = 0
    profile_count: int = 0


class _V8Stores:
    """The two non-vector destinations must use the pager transaction's connection."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.hard_facts = HardFactStore(conn)
        self.profiles = ProfileQueue(conn)


@dataclass(frozen=True, slots=True)
class _PurifyOutcome:
    ok: bool
    facts: list[dict[str, Any]] | V8Batch
    raw: str | None
    attempts: int
    last_error: str = ""
    last_error_detail: str = ""
    kind: str = ""


@dataclass(frozen=True, slots=True)
class _PendingArchive:
    path: Path
    payload: dict[str, Any]
    archived_at: int
    name_key: tuple[int, int]


_REDATED_FACT = re.compile(r"^\[\d{4}-\d{2}-\d{2}\]\s*")
_ARCHIVE_NAME = re.compile(r"(\d+)(?:-(\d+))?\.json")
_ASSISTANT_SPEECH = re.compile(
    r"(?:^|[，,；;、。：:（(])\s*(?:assistant|助手|AI)\s*(?:表示|承诺|说|说到|提到|回应|回答|保证|宣称|附和|吐槽|答应|开玩笑|补充)",
    re.IGNORECASE,
)
_ASSISTANT_SUBJECT = re.compile(r"^\s*(?:assistant|助手|AI)\s*(?!时代|技术|工具|模型|发展)", re.IGNORECASE)


def boundary_score(dt_seconds: float, cosine_adj: float, *, gap_cap_seconds: int) -> float:
    """Compute the time/semantic natural-boundary score."""
    if gap_cap_seconds <= 0:
        raise PagerError("gap_cap_seconds must be positive")
    return 0.5 * min(dt_seconds / gap_cap_seconds, 1.0) + 0.5 * (1.0 - cosine_adj)


@lru_cache(maxsize=None)
def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except Exception as exc:
        raise PagerError(f"invalid timezone {name!r}: {exc}") from exc


_DEFAULT_REDLINE = object()


class MemoryPager:
    def __init__(
        self,
        *,
        raw_log: RawLog,
        store: Store,
        embedder: Embedder,
        client: ChatClient,
        config: Any,
        clock: Callable[[], int],
        purify_instruction: str,
        alert_callback: Callable[[str], None] | None = None,
        probe: Callable[[], bool] | None = None,
        sleep: Callable[[float], None] | None = None,
        redline: Any = _DEFAULT_REDLINE,
        media_library: Any | None = None,
        descriptions: Any | None = None,
        host_active: Callable[[], bool] | None = None,
        suppress_threshold_evict: Callable[[], bool] | None = None,
    ) -> None:
        self._raw_log = raw_log
        self._store = store
        self._embedder = embedder
        self._client = client
        self._config = config
        self._clock = clock
        self._purify_instruction = purify_instruction
        self._v8 = _V8Stores(store._require_open()) if v8_enabled(config) else None
        self._commit_memory: Callable[[], None] | None = None
        self._alert_callback = alert_callback
        self._probe = default_connectivity_probe if probe is None else probe
        self._sleep = time.sleep if sleep is None else sleep
        if redline is _DEFAULT_REDLINE:
            from app.async_worker import scan_redline

            self._redline: Callable[[str], str | None] | None = scan_redline
        else:
            self._redline = redline
        # Optional injected predicate for "host/gate currently open". ``None`` keeps the pure
        # attribute read on ``config.mod_host`` below; either way the check costs no IO.
        self._host_active = host_active
        # Optional predicate: when True, automatic per-turn threshold eviction is suppressed
        # in favor of nightly eviction triggered after night_digest finishes (manual force=True unaffected).
        self._suppress_threshold_evict = suppress_threshold_evict
        # The timer, manual drain and eviction must not process the same archive concurrently.
        self._paging_lock = RLock()
        self._purify_instruction_sha = hashlib.sha256(purify_instruction.encode("utf-8")).hexdigest()[:12]
        self._last_purify_raw: str | None = None
        self._last_purify_error: str | None = None
        self._estimator = TokenEstimator(
            token_estimator=config.window.token_estimator,
            tiktoken_encoding=config.window.tiktoken_encoding,
        )
        # Disabled media keeps the pager byte-identical to a media-free build:
        # the library is dropped here so no code path below can touch the index.
        media_config = getattr(config, "media", None)
        enabled = media_config is not None and getattr(media_config, "enabled", False) is True
        self._media_library = media_library if enabled and media_library is not None else None
        # Same rule for the C3 short-description log: with media disabled the pager stays
        # byte-identical to a media-free build and never touches the description file.
        self._descriptions = descriptions if enabled and descriptions is not None else None

    def set_redline(self, checker: Callable[[str], str | None] | None) -> None:
        self._redline = checker

    def window_tokens(self) -> int:
        cursor = self._store.get_active_cursor()
        return sum(self._message_tokens(self._raw_log.active_window(cursor)))

    def should_evict(self) -> bool:
        return self.window_tokens() >= self._config.window.hard_limit_tokens

    def _message_tokens(self, messages: Sequence[RawMessage]) -> list[int]:
        """Text tokens plus the media weight charged to each message.

        With no user media, or media disabled, this equals the text-only counts.
        """
        media_tokens = self._media_tokens(messages)
        return [
            self._estimator(message.text) + media_tokens[index]
            for index, message in enumerate(messages)
        ]

    def _media_tokens(self, messages: Sequence[RawMessage]) -> list[int]:
        """Media weight per message from index metadata only.

        Only ``user`` media_refs are charged. The same indexed media is charged
        once per active window, on the first message that references it. Lookup
        misses and lookup failures weigh zero and never propagate.
        """
        counts = [0] * len(messages)
        for index, weight in self._media_weights(messages, self._media_records_by_ref(messages))[0]:
            counts[index] += weight
        return counts

    def _resolved_message_tokens(
        self, messages: Sequence[RawMessage],
    ) -> tuple[list[int], dict[str, tuple[str | None, int]]]:
        """Per-message tokens plus the resolved media map, from one index lookup."""
        media_by_ref = self._media_records_by_ref(messages)
        counts = [0] * len(messages)
        for index, weight in self._media_weights(messages, media_by_ref)[0]:
            counts[index] += weight
        token_counts = [
            self._estimator(message.text) + counts[index]
            for index, message in enumerate(messages)
        ]
        return token_counts, media_by_ref

    @staticmethod
    def _media_weights(
        messages: Sequence[RawMessage], media_by_ref: dict[str, tuple[str | None, int]],
    ) -> tuple[list[tuple[int, int]], list[tuple[str | None, int]]]:
        """Spread resolved media weight over the user messages that reference it.

        ``media_by_ref`` comes from ``_media_records_by_ref``. The first view is
        a list of ``(message index, tokens)`` in window order, each message
        charged only for the media it is the first to reference in the window;
        the second is ``(identity, tokens)`` per charged reference in that same
        order. A medium without a usable identity cannot be de-duplicated and
        is charged on every reference.
        """
        charged: set[str] = set()
        per_message: list[tuple[int, int]] = []
        per_ref: list[tuple[str | None, int]] = []
        for index, message in enumerate(messages):
            if message.role != "user" or not message.media_refs:
                continue
            total = 0
            for ref in message.media_refs:
                entry = media_by_ref.get(ref)
                if entry is None:
                    continue
                identity, weight = entry
                if identity is not None:
                    if identity in charged:
                        continue
                    charged.add(identity)
                total += weight
                per_ref.append((identity, weight))
            if total:
                per_message.append((index, total))
        return per_message, per_ref

    @staticmethod
    def _media_identity(record: Any) -> str | None:
        """Stable identity of an indexed record: full sha256, else canonical path.

        ``None`` marks a record without a usable identity; such a weight is
        charged on every reference because it cannot be de-duplicated.
        """
        try:
            digest = record.sha256
        except AttributeError:
            digest = None
        if isinstance(digest, str) and digest:
            return digest
        try:
            path = record.path
        except AttributeError:
            path = None
        return path if isinstance(path, str) and path else None

    def _media_records_by_ref(self, messages: Sequence[RawMessage]) -> dict[str, tuple[str | None, int]]:
        """Map every user ref in ``messages`` to ``(identity, weight)`` via one index lookup.

        Refs the index does not know, and every ref when the lookup fails or
        media is disabled, are simply absent. Nothing here opens media; the
        result is derived from the same batch lookup the per-message charging
        uses so the pager never reads the index twice per window.
        """
        library = self._media_library
        if library is None:
            return {}
        refs: list[str] = []
        for message in messages:
            if message.role == "user" and message.media_refs:
                refs.extend(message.media_refs)
        if not refs:
            return {}
        try:
            records = library.lookup_many(refs)
        except Exception:
            return {}
        resolved: dict[str, tuple[str | None, int]] = {}
        for ref in refs:
            if ref in resolved:
                continue
            record = records.get(ref) if isinstance(records, dict) else None
            if record is None:
                continue
            try:
                weight = estimate_media_tokens(record)
            except Exception:
                continue
            if weight > 0:
                resolved[ref] = (self._media_identity(record), weight)
        return resolved

    def find_boundary(self, messages: list[RawMessage]) -> Boundary | None:
        """Score feasible cuts near the target, or cut the most tokens within the band."""
        if not messages:
            return None

        # Media is charged once per active window, on its first user reference.
        # A cut drops the prefix, but a medium referenced again in the kept
        # suffix must stay charged there. The kept window is therefore
        # re-weighed per candidate from the records resolved once above, never
        # as "total minus prefix", which would let a shared medium vanish with
        # the prefix and understate the retained weight.
        token_counts, media_by_ref = self._resolved_message_tokens(messages)
        prefix_tokens: list[int] = []
        total = 0
        for count in token_counts:
            total += count
            prefix_tokens.append(total)

        def remaining_weight(cut: int) -> int:
            """Weight of the kept window ``messages[cut:]`` as charged after the cut.

            Exactly what ``window_tokens`` will report once the cursor moves to
            ``cut``: the text of the kept messages plus the media the kept window
            charges, i.e. every resolved medium referenced by a user message at
            or after the cut, each counted once. The window before the cut
            already charged the media that first appears in the kept suffix, so
            the prefix sums are not reused here; a medium shared across the cut
            stays in the kept weight instead of vanishing with the prefix, and
            one that only appears in the kept suffix is not charged twice.
            """
            kept = 0
            seen: set[str] = set()
            for index in range(cut, len(messages)):
                message = messages[index]
                kept += self._estimator(message.text)
                if message.role != "user":
                    continue
                for ref in message.media_refs:
                    entry = media_by_ref.get(ref)
                    if entry is None:
                        continue
                    identity, weight = entry
                    if identity is not None:
                        if identity in seen:
                            continue
                        seen.add(identity)
                    kept += weight
            return kept

        # A candidate is the position after an assistant immediately followed by
        # a user.  Keeping the position in this form makes the cut prefix clear.
        candidates = [
            index + 1
            for index in range(len(messages) - 1)
            if messages[index].role == "assistant" and messages[index + 1].role == "user"
        ]
        if not candidates:
            return None

        target = self._config.window.evict_target_tokens
        target_cut = min(candidates, key=lambda cut: (abs(prefix_tokens[cut - 1] - target), cut))
        target_ordinal = candidates.index(target_cut)
        buffer = self._config.pager.boundary_buffer_turns
        band = candidates[
            max(0, target_ordinal - buffer):min(len(candidates), target_ordinal + buffer + 1)
        ]
        if not band:
            return None

        limit = self._config.window.hard_limit_tokens
        # The prefix is measured as charged in this window; the kept suffix is
        # measured as it will be charged after the cut (media still referenced
        # from the suffix stays charged there).
        feasible = [
            cut for cut in band if remaining_weight(cut) < limit
        ]
        if not feasible:
            # The leftmost cut viewed from the newest end leaves the shortest suffix.
            feasible = [min(band, key=lambda cut: len(messages) - cut)]
            logger.warning("buffer band exhausted, cutting at earliest feasible hard boundary")

        vector_cache: dict[str, np.ndarray] = {}

        def vector_for(text: str) -> np.ndarray:
            if text not in vector_cache:
                vector_cache[text] = np.asarray(self._embedder.embed([text])[0], dtype=np.float32)
            return vector_cache[text]

        best: tuple[float, int, int] | None = None
        for cut in feasible:
            left = messages[cut - 1]
            right = messages[cut]
            score = boundary_score(
                right.ts - left.ts,
                cosine(vector_for(left.text), vector_for(right.text)),
                gap_cap_seconds=self._config.pager.boundary_gap_cap_seconds,
            )
            key = (-score, abs(cut - target_cut), cut)
            if best is None or key < best:
                best = key

        if best is None:
            return None
        cut_index = best[2]
        return Boundary(
            cut_index=cut_index,
            score=-best[0],
            cut_msg_id=messages[cut_index - 1].msg_id,
        )

    def _purify(self, chunk: list[RawMessage]) -> tuple[list[dict[str, Any]] | V8Batch, str | None] | None:
        outcome = self._purify_with_attempts(chunk)
        return (outcome.facts, outcome.raw) if outcome.ok else None

    def _purify_material(self, chunk: list[RawMessage]) -> str:
        """Serialize one chunk into the purify material.

        With no description log (the closed state) this is byte-identical to the
        text-only form and performs no IO at all. With one, every row that carries
        ``media_refs`` is followed by one placeholder line per reference: the media
        original is never re-sent, and the short description is labelled
        machine-generated so it can never be read as the user's own words. A chunk
        without media references never queries the log.
        """
        descriptions = self._descriptions
        if descriptions is None:
            return "\n".join(f"[{message.role}] {message.text}" for message in chunk)
        refs = [ref for message in chunk for ref in message.media_refs]
        known: dict[str, str] = {}
        if refs:
            try:
                found = descriptions.lookup_many(refs)
            except Exception:
                found = None
            if isinstance(found, dict):
                known = {
                    ref: text for ref, text in found.items()
                    if isinstance(ref, str) and isinstance(text, str)
                }
        lines: list[str] = []
        for message in chunk:
            lines.append(f"[{message.role}] {message.text}")
            for ref in message.media_refs:
                lines.append(render_purify_media_line(ref, known.get(ref)))
        return "\n".join(lines)

    def _validate_episode(self, item: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(item, dict):
            raise ValueError("purification item must be an object")
        channel = item.get("channel")
        is_glossary = channel == "glossary"
        fact = item.get("fact", "" if is_glossary else None)
        category = item.get("category")
        importance = item.get("importance")
        if is_glossary:
            if not isinstance(fact, str):
                raise ValueError("glossary fact must be a string")
        elif not isinstance(fact, str) or not fact.strip():
            raise ValueError("fact must be a non-empty string")
        if any(0xD800 <= ord(char) <= 0xDFFF for char in fact):
            raise ValueError(f"fact contains lone surrogate: {fact!r}")
        checked_fact = _REDATED_FACT.sub("", fact).strip()
        if not is_glossary and not checked_fact:
            raise ValueError("fact must contain text after its date prefix")
        if _ASSISTANT_SPEECH.search(checked_fact) or _ASSISTANT_SUBJECT.search(checked_fact):
            raise ValueError(f"assistant speech in fact: {checked_fact}")
        if category not in self._config.pager.categories:
            raise ValueError("invalid fact category")
        if isinstance(importance, bool) or not isinstance(importance, int) or not 1 <= importance <= 5:
            raise ValueError("importance must be an integer from 1 to 5")
        if channel not in ("event", "glossary"):
            raise ValueError(f"invalid channel: {channel!r}")
        ts_raw = item.get("ts", "")
        if is_glossary or not isinstance(ts_raw, str):
            ts_raw = ""
        entry = {
            "channel": channel, "fact": fact if is_glossary else checked_fact,
            "category": category, "importance": importance, "ts": ts_raw,
        }
        if is_glossary:
            term, definition = item.get("term"), item.get("definition")
            if not isinstance(term, str) or not term.strip():
                raise ValueError("glossary term must be a non-empty string")
            if not isinstance(definition, str) or not definition.strip():
                raise ValueError("glossary definition must be a non-empty string")
            aliases = item.get("aliases", [])
            if not isinstance(aliases, list) or any(
                not isinstance(alias, str) or not alias.strip() for alias in aliases
            ):
                raise ValueError("glossary aliases must be a list of non-empty strings")
            for field, values in (("term", (term,)), ("definition", (definition,)), ("aliases", aliases)):
                if any(0xD800 <= ord(char) <= 0xDFFF for value in values for char in value):
                    raise ValueError(f"glossary {field} contains lone surrogate")
            entry.update(term=term, aliases=list(dict.fromkeys(aliases)), definition=definition)
        return entry

    def _read_active_hard_facts(self, *, separate_conn: bool) -> list[Any]:
        assert self._v8 is not None
        store_path = getattr(self._store, "path", None)
        if separate_conn and store_path is not None and str(store_path) != ":memory:":
            with closing(sqlite3.connect(store_path, timeout=15.0)) as conn:
                return HardFactStore(conn).list_active(limit=ACTIVE_LIMIT)
        lock = getattr(self._store, "_lock", None)
        with (lock if lock is not None else nullcontext()):
            return self._v8.hard_facts.list_active(limit=ACTIVE_LIMIT)

    def _purify_with_attempts(self, chunk: list[RawMessage], *, separate_conn: bool = False) -> _PurifyOutcome:
        serialized = self._purify_material(chunk)
        context = None
        if self._v8 is not None:
            # Freeze both the prompt and its ID allowlist across all attempts for this chunk.
            context = render_context(
                self._read_active_hard_facts(separate_conn=separate_conn),
                now=datetime.fromtimestamp(self._clock(), _zone(self._config.timezone)),
            )
            serialized = f"{context.text}\n\n{serialized}"
        backend = self._config.purify_backend
        self._last_purify_raw = self._last_purify_error = None
        for attempt in range(1, backend.max_attempts + 1):
            response = None
            try:
                response = self._client.chat(
                    system_instruction=self._purify_instruction,
                    history=[],
                    user_text=serialized,
                )
                parsed = parse_json_lenient(response)
                if not isinstance(parsed, list):
                    raise ValueError("purification response must be a JSON array")
                if context is None:
                    normalized = [self._validate_episode(item) for item in parsed]
                else:
                    normalized = parse_batch(
                        parsed, active_ids=context.active_ids,
                        source_msg_ids=[message.msg_id for message in chunk],
                        validate_episode=self._validate_episode,
                    )
                self._last_purify_raw = response
                self._last_purify_error = None
                outcome = _PurifyOutcome(True, normalized, response, attempt)
                break
            except Exception as exc:
                if isinstance(exc, (json.JSONDecodeError, TypeError, ValueError, KeyError)):
                    logger.warning("memory purification attempt failed: %s", exc)
                else:
                    logger.warning("memory purification call failed: %s", exc)
                detail = str(exc)
                self._last_purify_raw = response
                self._last_purify_error = f"{type(exc).__name__}: {detail}"
                kind = exc.kind if isinstance(exc, LLMError) else ""
                if kind in NON_RETRYABLE_KINDS or attempt == backend.max_attempts:
                    error = f"{type(exc).__name__}: {kind}" if kind else type(exc).__name__
                    outcome = _PurifyOutcome(False, [], response, attempt, error, detail[:500], kind)
                    break
                backoff = backend.backoff_seconds
                self._sleep(backoff[min(attempt - 1, len(backoff) - 1)])
        else:
            raise PagerError("purification max_attempts must be positive")

        if context is not None:
            # Successful routes are counted only after the transaction commits.
            if not outcome.ok:
                self._log_v8_dispatch(outcome)
            return outcome

        event_count = sum(fact["channel"] == "event" for fact in outcome.facts)
        log_summary = logger.info if outcome.ok else logger.warning
        log_summary(
            "memory purification summary: facts=%d event=%d glossary=%d attempts=%d deferred=%s chunk_messages=%d",
            len(outcome.facts), event_count, len(outcome.facts) - event_count,
            outcome.attempts, not outcome.ok, len(chunk),
        )
        return outcome

    @staticmethod
    def _log_v8_dispatch(outcome: _PurifyOutcome, *, blocked: bool = False) -> None:
        counts = outcome.facts.counts if isinstance(outcome.facts, V8Batch) and not blocked else {}
        log = logger.info if outcome.ok else logger.warning
        log(
            "memory purification v8: hard_fact=%d profile=%d episode=%d defer=%d attempts=%d blocked=%s",
            counts.get("hard_fact", 0), counts.get("profile", 0), counts.get("episode", 0),
            int(not outcome.ok), outcome.attempts, blocked,
        )

    def _scan_outcome(self, outcome: _PurifyOutcome) -> str | None:
        checker = self._redline
        if checker is None or not outcome.ok:
            return None
        if outcome.raw is not None and (rule := checker(outcome.raw)) is not None:
            return rule
        facts = outcome.facts
        if isinstance(facts, V8Batch):
            for hard in facts.hard_facts:
                if "text" in hard and (rule := checker(hard["text"])) is not None:
                    return rule
            for delta in facts.profiles:
                for text in (delta.entry, delta.previous):
                    if text is not None and (rule := checker(text)) is not None:
                        return rule
            facts = facts.episodes
        for fact in facts:
            for field in ("fact", "term", "definition"):
                if field in fact and (rule := checker(fact[field])) is not None:
                    return rule
            for alias in fact.get("aliases", ()):
                if (rule := checker(alias)) is not None:
                    return rule
        return None

    def _stamp_date(self, fact: str, ts: int) -> str:
        local_date = datetime.fromtimestamp(ts, _zone(self._config.timezone)).strftime("%Y-%m-%d")
        return f"[{local_date}] {fact}"

    @staticmethod
    def _insert_sql(
        conn: sqlite3.Connection,
        *,
        fact_text: str,
        embedding: np.ndarray,
        category: str,
        importance: int,
        created_at: int,
        chunk_id: str,
        ts: int,
    ) -> str:
        identifier = uuid.uuid4().hex
        vector = np.asarray(embedding, dtype=np.float32)
        if vector.ndim != 1 or vector.size == 0:
            raise PagerError("embedding must be a non-empty one-dimensional array")
        conn.execute(
            "INSERT INTO memories (id, fact_text, embedding, category, importance, created_at, last_accessed, "
            "access_count, channel, chunk_id, ts) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'event', ?, ?)",
            (identifier, fact_text, vector.tobytes(), category, importance, created_at, created_at, chunk_id, ts),
        )
        return identifier

    @staticmethod
    def _atomic_write_json(path: Path, payload: dict[str, Any], *, replace_existing: bool) -> bool:
        tmp = path.with_name(path.name + ".tmp")
        if not replace_existing and os.path.lexists(path):
            return False
        try:
            handle = tmp.open("x", encoding="utf-8", newline="\n", errors="backslashreplace")
        except FileExistsError:
            if not replace_existing:
                return False
            raise

        published = False
        try:
            with handle:
                # Recheck under the exclusive temp name in case another writer just published.
                if not replace_existing and os.path.lexists(path):
                    return False
                json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
            published = True
            return True
        finally:
            if not published:
                tmp.unlink(missing_ok=True)

    def _write_backup(self, chunk: list[RawMessage], *, cut_msg_id: int) -> Path:
        archive = Path(self._config.paths.memory_dir).absolute() / "archive"
        archive.mkdir(parents=True, exist_ok=True)
        timestamp = self._clock()
        payload = {
            "archived_at": timestamp,
            "cut_msg_id": cut_msg_id,
            "evicted_count": len(chunk),
            "model": getattr(self._client, "model", None) or getattr(self._client, "name", None) or "unknown",
            "purify_instruction_sha": self._purify_instruction_sha,
            "messages": [
                {"msg_id": message.msg_id, "ts": message.ts, "role": message.role,
                 "text": message.text, "media_refs": list(message.media_refs)}
                for message in chunk
            ],
            "purify_raw": None,
            "facts": [],
            "purify_error": None,
        }
        for n in range(1001):  # Try the unsuffixed name, then -1 through -1000.
            suffix = f"-{n}" if n else ""
            path = archive / f"{timestamp}{suffix}.json"
            if self._atomic_write_json(path, payload, replace_existing=False):
                return path
        raise PagerError(f"cannot write archive backup: all names for timestamp {timestamp} are in use")

    def _backfill(
        self, path: Path, *, purify_raw: str | None, facts: list[dict[str, Any]], purify_error: str | None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        try:
            with path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
            if not isinstance(payload, dict):
                raise ValueError("archive must be a JSON object")
            payload.update(purify_raw=purify_raw, facts=facts, purify_error=purify_error)
            payload.update(extra or {})
            self._atomic_write_json(path, payload, replace_existing=True)
        except (OSError, ValueError, RecursionError) as exc:
            raise PagerError(f"cannot backfill archive backup: {exc}") from exc

    def _backfill_redline(self, path: Path, rule: str, *, drained: bool = False) -> None:
        extra = {"pending": False, "redline": rule}
        if drained:
            extra["drained_at"] = self._clock()
        # Keep the raw conversation backup, but never persist the blocked model output.
        self._backfill(path, purify_raw=None, facts=[], purify_error=None, extra=extra)
        logger.warning("%s batch=purify:%s", rule, path.stem)

    @staticmethod
    def _read_archives(archive: Path) -> Iterator[tuple[tuple[int, int], Path, dict[str, Any]]]:
        for path in archive.iterdir():
            match = _ARCHIVE_NAME.fullmatch(path.name)
            if not match or not path.is_file():
                continue
            try:
                with path.open("r", encoding="utf-8") as handle:
                    payload = json.load(handle)
                if not isinstance(payload, dict):
                    raise ValueError("archive must be a JSON object")
            except (OSError, ValueError, RecursionError) as exc:
                logger.warning("cannot read archive %s: %s", path, exc)
                continue
            yield (int(match[1]), int(match[2] or 0)), path, payload

    def _prune_backups(self, archive: Path, *, keep_path: Path) -> None:
        backups = []
        has_pending = False
        for key, path, payload in self._read_archives(archive):
            if payload.get("pending") is True:
                has_pending = True
            else:
                backups.append((key, path))
        backups.sort(key=lambda item: item[0], reverse=True)
        limit = self._config.window.archive_backups
        if has_pending:
            # With a deferred queue, retain the N newest completed backups plus this one.
            kept = [path for _, path in backups if path != keep_path][:limit] + [keep_path]
        else:
            kept = [path for _, path in backups[:limit]]
            if kept and keep_path not in kept:
                kept[-1] = keep_path  # Preserve the existing limit on clock rollback.
        keep = set(kept)
        for _, path in backups:
            if path not in keep:
                path.unlink(missing_ok=True)

    def _pending_archives(self) -> list[_PendingArchive]:
        archive = Path(self._config.paths.memory_dir).absolute() / "archive"
        pending = []
        try:
            for key, path, payload in self._read_archives(archive):
                if payload.get("pending") is True:
                    archived_at = payload.get("archived_at")
                    if type(archived_at) is not int:
                        logger.warning("invalid archived_at in %s; using filename timestamp", path)
                        archived_at = key[0]
                    pending.append(_PendingArchive(path, payload, archived_at, key))
        except FileNotFoundError:
            pass  # No archived evictions yet.
        except OSError as exc:
            logger.warning("cannot scan archives in %s: %s", archive, exc)
        return pending

    def pending_count(self) -> int:
        """Count archives still awaiting purification."""
        return len(self._pending_archives())

    def _check_pending_alert(self) -> None:
        pending = self._pending_archives()
        if not pending:
            return
        oldest = min(
            at if type(at := entry.payload.get("deferred_at")) is int else entry.archived_at
            for entry in pending
        )
        age = max(0, self._clock() - oldest)
        if len(pending) >= PENDING_ALERT_COUNT or age > PENDING_ALERT_AGE_SECONDS:
            message = f"记忆提纯仍有 {len(pending)} 条归档待补齐，最老已等待 {age / 3600:.1f} 小时。"
            logger.warning("%s", message)
            if self._alert_callback is not None:
                try:
                    self._alert_callback(message)
                except Exception as exc:
                    logger.warning("purification alert callback failed: %s", exc)

    def bind_profile_backup(self, commit_memory: Callable[[], None]) -> None:
        if self._v8 is not None:
            self._commit_memory = commit_memory

    def periodic_drain(self) -> tuple[int, int]:
        """Only purification needs connectivity; local settlement also runs offline."""
        try:
            return self._drain_if_reachable()
        finally:
            # settle_profiles serializes timer/worker polls on its own connection.
            if self._commit_memory is not None:
                try:
                    settle_profiles(self._config, commit_memory=self._commit_memory, clock=self._clock)
                except Exception as exc:
                    logger.warning("profile settlement poll failed: %s", type(exc).__name__)

    def _drain_if_reachable(self) -> tuple[int, int]:
        if not self._pending_archives():
            return (0, 0)
        if (
            self._probe is default_connectivity_probe
            and getattr(getattr(self._config, "purify_backend", None), "kind", "") == "openai"
        ):
            return self.drain_pending()
        try:
            reachable = self._probe()
        except Exception as exc:
            logger.warning("purification connectivity probe failed: %s", exc)
            reachable = False
        if not reachable:
            self._check_pending_alert()
            return (0, 0)
        return self.drain_pending()

    def drain_pending(self) -> tuple[int, int]:
        """Process queued archives in order, without changing the active cursor."""
        with self._paging_lock:
            pending = sorted(self._pending_archives(), key=lambda entry: (entry.archived_at, entry.name_key))
            succeeded = failed = 0
            for entry in pending:
                try:
                    if self._drain_archive(entry):
                        succeeded += 1
                    else:
                        failed += 1
                except (PagerError, RawLogError, sqlite3.Error, KeyError, TypeError, ValueError) as exc:
                    logger.warning("cannot drain pending archive %s: %s", entry.path, exc)
                    failed += 1
            self._check_pending_alert()
            return (succeeded, failed)

    def _drain_archive(self, entry: _PendingArchive) -> bool:
        payload = entry.payload
        chunk = [
            RawMessage(msg_id=msg["msg_id"], ts=msg["ts"], role=msg["role"],
                       text=msg["text"], media_refs=tuple(msg["media_refs"]))
            for msg in payload["messages"]
        ]
        if not chunk:
            raise PagerError("pending archive contains no messages")
        outcome = self._purify_with_attempts(chunk, separate_conn=True)
        if not outcome.ok:
            self._backfill(
                entry.path, purify_raw=outcome.raw, facts=payload.get("facts", []),
                purify_error=self._last_purify_error,
                extra={
                    "attempts": payload.get("attempts", 0) + outcome.attempts,
                    "last_error": outcome.last_error,
                    "last_error_detail": outcome.last_error_detail,
                },
            )
            return False

        if self._store.closed:
            raise PagerError("store is closed")
        if (rule := self._scan_outcome(outcome)) is not None:
            self._backfill_redline(entry.path, rule, drained=True)
            if self._v8 is not None:
                self._log_v8_dispatch(outcome, blocked=True)
            return True
        vectors = self._precompute_embeddings(outcome.facts, chunk)
        # The timer may run during a turn. Do not share that turn's SQLite
        # transaction (e.g. Store.mark_accessed could otherwise commit it early).
        with closing(sqlite3.connect(self._store.path, timeout=15.0)) as conn:
            with self._transaction(conn, begin="BEGIN IMMEDIATE"):
                _, _, fact_records = self._dispatch_facts(conn, outcome.facts, chunk, vectors=vectors)
        if self._v8 is not None:
            self._log_v8_dispatch(outcome)
        self._backfill(
            entry.path, purify_raw=outcome.raw, facts=fact_records, purify_error=None,
            extra={"pending": False, "drained_at": self._clock()},
        )
        return True

    def evict(self, *, force: bool = False) -> EvictResult:
        with self._paging_lock:
            return self._evict(force=force)

    def evict_up_to(self, max_msg_id: int) -> EvictResult:
        """Purify and evict completed turns up to ``max_msg_id`` (nightly paging entry).

        Thread-safe for background invocation (e.g. right after ``on_night_digest_done``):
        honors ``pending_floor`` so unanswered user messages stay in the active window,
        always cuts on an ``assistant`` boundary, and commits via an isolated SQLite
        transaction when backed by an on-disk database.
        """
        with self._paging_lock:
            return self._evict_up_to(max_msg_id)

    def _cursor_and_pending_floor(self) -> tuple[int, int]:
        """Read the active cursor and the earliest unanswered input id.

        A real store answers both in one query, so the closed state (no pending input) pays
        no extra IO. A store double that predates the combined read keeps the old behaviour
        and simply reports no floor.
        """
        reader = getattr(self._store, "get_active_cursor_and_pending_floor", None)
        if callable(reader):
            return reader()
        return self._store.get_active_cursor(), 0

    def _pending_floor_may_defer(self) -> bool:
        """Whether a persisted ``pending_inbox`` watermark may still defer paging.

        Pure attribute reads only — no store/file/network IO, no log line, no state write,
        so the closed state stays byte-identical. A missing ``mod_host`` section, a missing
        field or a non-true ``enabled`` / ``gate_enabled`` counts as closed: with the host or
        the gate off nobody will ever answer the backlog, so a stale watermark must never keep
        paging deferred forever. An injected predicate (if any) is authoritative instead.
        """
        if self._host_active is not None:
            return bool(self._host_active())
        host_cfg = getattr(self._config, "mod_host", None)
        if host_cfg is None:
            return False
        return bool(
            getattr(host_cfg, "enabled", False) and getattr(host_cfg, "gate_enabled", False)
        )

    def _evict(self, *, force: bool) -> EvictResult:
        if not force:
            tokens = self.window_tokens()
            hard_limit = self._config.window.hard_limit_tokens
            if self._suppress_threshold_evict is not None:
                if tokens >= 2 * hard_limit:
                    logger.warning(
                        "active window (%d tokens) exceeded 2x hard limit (%d); forcing threshold eviction",
                        tokens, hard_limit,
                    )
                else:
                    try:
                        if self._suppress_threshold_evict():
                            return EvictResult(None, 0, (), (), True, "nightly_managed", None)
                    except Exception:
                        logger.warning("nightly eviction suppression check failed", exc_info=True)
            if tokens < hard_limit:
                return EvictResult(None, 0, (), (), True, "below_threshold", None)

        try:
            self.drain_pending()
        except Exception as exc:
            logger.warning("pending memory drain failed before eviction: %s", exc)

        cursor, pending_floor = self._cursor_and_pending_floor()
        window = self._raw_log.active_window(cursor)
        cut = self.find_boundary(window)
        if cut is None:
            return EvictResult(None, 0, (), (), True, "no_boundary", None)
        if pending_floor and cut.cut_msg_id >= pending_floor and self._pending_floor_may_defer():
            # C6b: an unanswered input must stay inside the active window. A catch-up request
            # can only be built from rows that are still in that window, so advancing the
            # cursor past the earliest unanswered row would make the backlog permanently
            # unanswerable after a restart. Defer paging instead; nothing is written, archived
            # or purified, and the next eviction retries once the backlog is answered.
            # Only while the host/gate is open: a residual watermark left behind by a closed
            # host would otherwise defer paging forever (see ``_pending_floor_may_defer``).
            return EvictResult(None, 0, (), (), True, "pending_floor", None)

        return self._commit_evict(window[: cut.cut_index], cut, separate_conn=False)

    def _evict_up_to(self, max_msg_id: int) -> EvictResult:
        if isinstance(max_msg_id, bool) or not isinstance(max_msg_id, int) or max_msg_id <= 0:
            return EvictResult(None, 0, (), (), True, "invalid_boundary", None)

        try:
            self.drain_pending()
        except Exception as exc:
            logger.warning("pending memory drain failed before nightly eviction: %s", exc)

        cursor, pending_floor = self._cursor_and_pending_floor()
        if max_msg_id <= cursor:
            return EvictResult(None, 0, (), (), True, "no_boundary", None)
        window = self._raw_log.active_window(cursor)
        if not window:
            return EvictResult(None, 0, (), (), True, "no_boundary", None)

        ceiling = max_msg_id
        if pending_floor and self._pending_floor_may_defer():
            ceiling = min(ceiling, pending_floor - 1)
            if ceiling <= cursor:
                return EvictResult(None, 0, (), (), True, "pending_floor", None)

        cut_index = 0
        for index, message in enumerate(window):
            if message.msg_id > ceiling:
                break
            if message.role == "assistant":
                cut_index = index + 1
        if cut_index == 0:
            return EvictResult(None, 0, (), (), True, "no_boundary", None)

        cut = Boundary(cut_index=cut_index, score=1.0, cut_msg_id=window[cut_index - 1].msg_id)
        return self._commit_evict(window[:cut_index], cut, separate_conn=True)

    def _commit_evict(self, chunk: list[RawMessage], cut: Boundary, *, separate_conn: bool) -> EvictResult:
        try:
            backup_path = self._write_backup(chunk, cut_msg_id=cut.cut_msg_id)
        except (OSError, UnicodeError) as exc:
            raise PagerError(f"cannot write archive backup: {exc}") from exc
        try:
            self._prune_backups(backup_path.parent, keep_path=backup_path)
        except OSError as exc:
            raise PagerError(f"cannot prune archive backups: {exc}") from exc

        outcome = (
            self._purify_with_attempts(chunk, separate_conn=True)
            if separate_conn
            else self._purify_with_attempts(chunk)
        )
        rule = self._scan_outcome(outcome)
        if rule is not None:
            self._backfill_redline(backup_path, rule)
        if not outcome.ok:
            # Publish the pending chunk before advancing the cursor: a crash may
            # replay this chunk but must never drop it from both window and queue.
            self._backfill(
                backup_path, purify_raw=outcome.raw, facts=[], purify_error=self._last_purify_error,
                extra={
                    "pending": True,
                    "attempts": outcome.attempts,
                    "last_error": outcome.last_error,
                    "last_error_detail": outcome.last_error_detail,
                    "deferred_at": self._clock(),
                },
            )

        vectors = self._precompute_embeddings(outcome.facts, chunk) if (outcome.ok and rule is None) else None
        store_path = getattr(self._store, "path", None)
        use_separate = separate_conn and store_path is not None and str(store_path) != ":memory:"
        inserted: list[str] = []
        updated: list[str] = []
        fact_records: list[dict[str, Any]] = []
        if use_separate:
            if getattr(self._store, "closed", False):
                raise PagerError("store is closed")
            with closing(sqlite3.connect(store_path, timeout=15.0)) as conn:
                with self._transaction(conn, begin="BEGIN IMMEDIATE"):
                    if outcome.ok and rule is None:
                        inserted, updated, fact_records = self._dispatch_facts(
                            conn, outcome.facts, chunk, vectors=vectors,
                        )
                    conn.execute(
                        "INSERT OR REPLACE INTO system_state (key, value) VALUES ('active_cursor_id', ?)",
                        (str(cut.cut_msg_id),),
                    )
        else:
            lock = getattr(self._store, "_lock", None)
            with (lock if lock is not None else nullcontext()):
                conn = self._store._conn
                if conn is None:
                    raise PagerError("store is closed")
                with self._transaction(conn):
                    if outcome.ok and rule is None:
                        inserted, updated, fact_records = self._dispatch_facts(
                            conn, outcome.facts, chunk, vectors=vectors,
                        )
                    conn.execute(
                        "INSERT OR REPLACE INTO system_state (key, value) VALUES ('active_cursor_id', ?)",
                        (str(cut.cut_msg_id),),
                    )

        if not outcome.ok:
            self._check_pending_alert()
            return EvictResult(cut, len(chunk), (), (), False, "deferred", str(backup_path), deferred=True)
        if self._v8 is not None:
            self._log_v8_dispatch(outcome, blocked=rule is not None)
        if rule is not None:
            return EvictResult(cut, len(chunk), (), (), False, "redline_blocked", str(backup_path))

        self._backfill(backup_path, purify_raw=outcome.raw, facts=fact_records, purify_error=None)
        self._archive_expired_safely()
        hard_fact_count = len(outcome.facts.hard_facts) if isinstance(outcome.facts, V8Batch) else 0
        profile_count = len(outcome.facts.profiles) if isinstance(outcome.facts, V8Batch) else 0
        return EvictResult(
            cut,
            len(chunk),
            tuple(inserted),
            tuple(updated),
            False,
            "ok",
            str(backup_path),
            hard_fact_count=hard_fact_count,
            profile_count=profile_count,
        )

    def archive_expired(
        self,
        *,
        enabled: bool = False,
        expire_days: int = HYGIENE_EXPIRE_DAYS,
        max_importance: int = HYGIENE_MAX_IMPORTANCE,
    ) -> tuple[str, ...]:
        """Archive stale low-importance event memories; a no-op unless explicitly enabled.

        C6d②. The sweep is opt-in and driven purely by explicit arguments: with
        ``enabled=False`` (the default) this returns immediately — no SQL, no write,
        no log line — so the closed state stays byte-identical and no configuration
        field is involved. When enabled, rows that are still active, of channel
        ``event``, no more important than ``max_importance`` and last accessed before
        ``now - expire_days`` are archived in one store transaction.
        """
        if enabled is not True:
            return ()
        if getattr(self._store, "closed", False):
            return ()
        if isinstance(expire_days, bool) or not isinstance(expire_days, int) or expire_days < 1:
            logger.warning("expired memory archive skipped: invalid expire_days %r", expire_days)
            return ()
        if isinstance(max_importance, bool) or not isinstance(max_importance, int) or not 0 <= max_importance <= 5:
            logger.warning("expired memory archive skipped: invalid max_importance %r", max_importance)
            return ()
        cutoff = self._clock() - expire_days * 86400
        conn = self._store._conn
        if conn is None:
            return ()
        try:
            identifiers = [
                row[0] for row in conn.execute(
                    "SELECT m.id FROM memories AS m LEFT JOIN memory_archive AS a ON a.memory_id = m.id "
                    "WHERE a.memory_id IS NULL AND m.channel = 'event' "
                    "AND m.last_accessed < ? AND m.importance <= ? ORDER BY m.created_at ASC, m.id ASC",
                    (cutoff, max_importance),
                )
            ]
            if not identifiers:
                return ()
            self._store.archive_memories(identifiers, reason="expired")
        except Exception as exc:
            logger.warning("expired memory archive skipped: %s", exc)
            return ()
        logger.info("archived %d expired memories", len(identifiers))
        return tuple(identifiers)

    def _archive_expired_safely(self) -> None:
        """Run the optional hygiene sweep after a successful purification."""
        try:
            self.archive_expired()
        except Exception as exc:  # never let hygiene break paging
            logger.warning("expired memory archive failed: %s", exc)

    @staticmethod
    @contextmanager
    def _transaction(conn: sqlite3.Connection, *, begin: str = "BEGIN") -> Iterator[None]:
        try:
            conn.execute(begin)
            yield
            conn.commit()
        except Exception as exc:
            conn.rollback()
            if isinstance(exc, PagerError):
                raise
            raise PagerError(f"memory paging transaction failed: {exc}") from exc

    @staticmethod
    def _fact_ts(chunk: list[RawMessage]) -> int:
        return next((message.ts for message in reversed(chunk) if message.role == "user"), chunk[-1].ts)

    @staticmethod
    def _glossary_text(fact: dict[str, Any]) -> tuple[str, str]:
        term = fact["term"].strip()
        aliases_text = "、".join(fact["aliases"]) or "（无）"
        return term, f"词条：{term}｜别名：{aliases_text}｜定义：{fact['definition']}".strip()

    def _precompute_embeddings(
        self, facts: list[dict[str, Any]] | V8Batch, chunk: list[RawMessage],
    ) -> list[np.ndarray]:
        """Compute all episode/glossary embeddings before opening any SQLite write transaction."""
        episodes = facts.episodes if isinstance(facts, V8Batch) else facts
        if not episodes:
            return []
        fact_ts = self._fact_ts(chunk)
        vectors: list[np.ndarray] = []
        for fact in episodes:
            if fact["channel"] == "glossary":
                _, text = self._glossary_text(fact)
            else:
                text = self._stamp_date(fact["fact"], fact_ts)
            try:
                vector = np.asarray(self._embedder.embed([text])[0], dtype=np.float32)
            except PagerError:
                raise
            except Exception as exc:
                raise PagerError(f"memory paging embedding failed: {exc}") from exc
            if vector.ndim != 1 or vector.size == 0:
                raise PagerError("embedding must be a non-empty one-dimensional array")
            vectors.append(vector)
        return vectors

    def _upsert_glossary(
        self, conn: sqlite3.Connection, fact: dict[str, Any], fact_ts: int,
        *, vector: np.ndarray | None = None,
    ) -> tuple[str, str, str]:
        term, text = self._glossary_text(fact)
        if vector is None:
            vector = np.asarray(self._embedder.embed([text])[0], dtype=np.float32)
        if vector.ndim != 1 or vector.size == 0:
            raise PagerError("embedding must be a non-empty one-dimensional array")
        aliases_json = json.dumps(fact["aliases"], ensure_ascii=False)
        values = (text, vector.tobytes(), aliases_json, term, fact["category"], fact["importance"])
        term_key = term.casefold()
        pager = self._config.pager
        threshold = max(pager.glossary_upsert_threshold, pager.glossary_upsert_cross_term_threshold)
        # Read the current rows for each glossary item so later items can cover earlier ones.
        existing = conn.execute(
            "SELECT m.id, m.term, m.embedding FROM memories AS m "
            "LEFT JOIN memory_archive AS a ON a.memory_id = m.id "
            "WHERE m.channel = 'glossary' AND a.memory_id IS NULL "
            "ORDER BY m.created_at ASC, m.id ASC"
        )
        for identifier, stored_term, embedding in existing:
            same_term = stored_term is not None and stored_term.strip().casefold() == term_key
            if same_term or cosine(vector, np.frombuffer(embedding, dtype=np.float32)) > threshold:
                if conn.execute(
                    "UPDATE memories SET fact_text = ?, embedding = ?, aliases = ?, term = ?, category = ?, "
                    "importance = ?, last_accessed = ?, chunk_id = NULL, ts = NULL WHERE id = ?",
                    (*values, self._clock(), identifier),
                ).rowcount != 1:
                    raise PagerError(f"memory not found: {identifier}")
                return identifier, text, "update"

        identifier = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO memories (fact_text, embedding, aliases, term, category, importance, created_at, "
            "last_accessed, id, channel, chunk_id, ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'glossary', NULL, NULL)",
            (*values, fact_ts, fact_ts, identifier),
        )
        return identifier, text, "insert"

    def _dispatch_facts(
        self, conn: sqlite3.Connection, facts: list[dict[str, Any]] | V8Batch, chunk: list[RawMessage],
        *, vectors: Sequence[np.ndarray] | None = None,
    ) -> tuple[list[str], list[str], list[dict[str, Any]]]:
        """Write a validated batch inside the caller's cursor or pending-drain transaction."""
        if not isinstance(facts, V8Batch):
            return self._store_facts(conn, facts, self._fact_ts(chunk), vectors=vectors)

        # A pending drain owns a separate connection; never write through the foreground store there.
        stores = self._v8 if conn is self._store._conn else _V8Stores(conn)
        assert stores is not None
        now = self._clock()
        records = []
        for hard in facts.hard_facts:
            fields = hard.copy()
            action = fields.pop("action")
            if action == "upsert":
                saved = stores.hard_facts.upsert(**fields, now=now)
            else:  # parse_batch allows only upsert and invalidate.
                saved = stores.hard_facts.invalidate(fields["fact_id"], now=now)
            records.append({"route": "hard_fact", **hard, "fact_id": saved.fact_id})
        if facts.profiles:
            stores.profiles.enqueue(
                facts.profiles, source_msg_ids=[message.msg_id for message in chunk], created_at=now,
            )
            records.extend({"route": "profile", **asdict(delta)} for delta in facts.profiles)

        # EvictResult IDs still refer exclusively to the vector store.
        if not facts.episodes:
            return [], [], records
        inserted, updated, episodes = self._store_facts(conn, facts.episodes, self._fact_ts(chunk), vectors=vectors)
        records.extend({"route": "episode", **record} for record in episodes)
        return inserted, updated, records

    def _store_facts(
        self, conn: sqlite3.Connection, facts: list[dict[str, Any]], fact_ts: int,
        *, vectors: Sequence[np.ndarray] | None = None,
    ) -> tuple[list[str], list[str], list[dict[str, Any]]]:
        inserted: list[str] = []
        updated: list[str] = []
        fact_records: list[dict[str, Any]] = []
        chunk_id = uuid.uuid4().hex
        for index, fact in enumerate(facts):
            precomputed = vectors[index] if vectors is not None else None
            if fact["channel"] == "glossary":
                identifier, text, dedup = self._upsert_glossary(conn, fact, fact_ts, vector=precomputed)
                (inserted if dedup == "insert" else updated).append(identifier)
                fact_records.append({**fact, "stamped": text, "inserted_id": identifier, "dedup": dedup, "chunk_id": None})
                continue
            ts_raw = fact.get("ts", "")
            ts = None
            if isinstance(ts_raw, str) and ts_raw:
                for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M"):
                    try:
                        dt = datetime.strptime(ts_raw, fmt)
                    except ValueError:
                        continue
                    ts = int(dt.replace(tzinfo=_zone(self._config.timezone)).timestamp())
                    break
            if ts is None:
                ts = fact_ts
                logger.warning("invalid or missing memory fact ts %r; using chunk timestamp %d", ts_raw, fact_ts)
            text = self._stamp_date(fact["fact"], fact_ts)
            vector = (
                precomputed
                if precomputed is not None
                else np.asarray(self._embedder.embed([text])[0], dtype=np.float32)
            )
            existing = conn.execute(
                "SELECT m.id, m.embedding FROM memories AS m "
                "LEFT JOIN memory_archive AS a ON a.memory_id = m.id "
                "WHERE m.channel = 'event' AND a.memory_id IS NULL "
                "ORDER BY m.created_at ASC, m.id ASC"
            ).fetchall()
            best_id = None
            best_similarity = 0.0
            for identifier, embedding in existing:
                similarity = cosine(vector, np.frombuffer(embedding, dtype=np.float32))
                if best_id is None or similarity > best_similarity:
                    best_similarity = similarity
                    best_id = identifier
            if best_id is not None and best_similarity > self._config.pager.dedup_threshold:
                if conn.execute(
                    "UPDATE memories SET fact_text = ?, embedding = ?, last_accessed = ?, chunk_id = ?, ts = ? "
                    "WHERE id = ?",
                    (text, vector.tobytes(), self._clock(), chunk_id, ts, best_id),
                ).rowcount != 1:
                    raise PagerError(f"memory not found: {best_id}")
                identifier = best_id
                updated.append(identifier)
                dedup = "update"
            else:
                identifier = self._insert_sql(
                    conn,
                    fact_text=text,
                    embedding=vector,
                    category=fact["category"],
                    importance=fact["importance"],
                    created_at=fact_ts,
                    chunk_id=chunk_id,
                    ts=ts,
                )
                inserted.append(identifier)
                dedup = "insert"
            fact_records.append({**fact, "stamped": text, "inserted_id": identifier, "dedup": dedup, "chunk_id": chunk_id})
        return inserted, updated, fact_records
