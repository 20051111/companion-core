"""35k/15k active-window paging and episodic-memory purification."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import tiktoken

from app.embedder import Embedder
from app.llm import ChatClient
from app.rawlog import RawLog, RawMessage
from app.retrieval import cosine
from app.store import Store

logger = logging.getLogger(__name__)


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


_REDATED_FACT = re.compile(r"^\[\d{4}-\d{2}-\d{2}\]\s*")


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
    ) -> None:
        self._raw_log = raw_log
        self._store = store
        self._embedder = embedder
        self._client = client
        self._config = config
        self._clock = clock
        self._purify_instruction = purify_instruction
        self._estimator = TokenEstimator(
            token_estimator=config.window.token_estimator,
            tiktoken_encoding=config.window.tiktoken_encoding,
        )

    def window_tokens(self) -> int:
        cursor = self._store.get_active_cursor()
        return sum(self._estimator(message.text) for message in self._raw_log.active_window(cursor))

    def should_evict(self) -> bool:
        return self.window_tokens() >= self._config.window.hard_limit_tokens

    def _message_tokens(self, messages: Sequence[RawMessage]) -> list[int]:
        return [self._estimator(message.text) for message in messages]

    def find_boundary(self, messages: list[RawMessage]) -> Boundary | None:
        """Score feasible cuts near the target, or cut the most tokens within the band."""
        if not messages:
            return None

        token_counts = self._message_tokens(messages)
        prefix_tokens: list[int] = []
        total = 0
        for count in token_counts:
            total += count
            prefix_tokens.append(total)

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
        feasible = [cut for cut in band if total - prefix_tokens[cut - 1] < limit]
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

    def _purify(self, chunk: list[RawMessage]) -> list[dict[str, Any]] | None:
        serialized = "\n".join(f"[{message.role}] {message.text}" for message in chunk)
        attempts = 1 + self._config.pager.purify_max_retries
        for _ in range(attempts):
            try:
                response = self._client.chat(
                    system_instruction=self._purify_instruction,
                    history=[],
                    user_text=serialized,
                )
                parsed = json.loads(response)
                if not isinstance(parsed, list):
                    raise ValueError("purification response must be a JSON array")
                normalized: list[dict[str, Any]] = []
                for item in parsed:
                    if not isinstance(item, dict):
                        raise ValueError("purification item must be an object")
                    fact = item.get("fact")
                    category = item.get("category")
                    importance = item.get("importance")
                    if not isinstance(fact, str) or not fact.strip():
                        raise ValueError("fact must be a non-empty string")
                    fact = _REDATED_FACT.sub("", fact).strip()
                    if not fact:
                        raise ValueError("fact must contain text after its date prefix")
                    if category not in self._config.pager.categories:
                        raise ValueError("invalid fact category")
                    if isinstance(importance, bool) or not isinstance(importance, int) or not 1 <= importance <= 5:
                        raise ValueError("importance must be an integer from 1 to 5")
                    normalized.append({"fact": fact, "category": category, "importance": importance})
                return normalized
            except (json.JSONDecodeError, TypeError, ValueError, KeyError) as exc:
                logger.warning("memory purification attempt failed: %s", exc)
            except Exception as exc:
                logger.warning("memory purification call failed: %s", exc)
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
    ) -> str:
        identifier = uuid.uuid4().hex
        vector = np.asarray(embedding, dtype=np.float32)
        if vector.ndim != 1 or vector.size == 0:
            raise PagerError("embedding must be a non-empty one-dimensional array")
        conn.execute(
            "INSERT INTO memories (id, fact_text, embedding, category, importance, created_at, last_accessed, access_count) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
            (identifier, fact_text, vector.tobytes(), category, importance, created_at, created_at),
        )
        return identifier

    def evict(self) -> EvictResult:
        if not self.should_evict():
            return EvictResult(None, 0, (), (), True, "below_threshold")

        cursor = self._store.get_active_cursor()
        window = self._raw_log.active_window(cursor)
        cut = self.find_boundary(window)
        if cut is None:
            return EvictResult(None, 0, (), (), True, "no_boundary")

        chunk = window[: cut.cut_index]
        facts = self._purify(chunk)
        if facts is None:
            return EvictResult(cut, 0, (), (), True, "purify_failed")

        conn = self._store._conn
        if conn is None:
            raise PagerError("store is closed")
        inserted: list[str] = []
        updated: list[str] = []
        fact_ts = next((message.ts for message in reversed(chunk) if message.role == "user"), chunk[-1].ts)
        try:
            conn.execute("BEGIN")
            for fact in facts:
                text = self._stamp_date(fact["fact"], fact_ts)
                vector = np.asarray(self._embedder.embed([text])[0], dtype=np.float32)
                existing = self._store.all_memories()
                best_memory = None
                best_similarity = 0.0
                for memory in existing:
                    similarity = cosine(vector, memory.embedding)
                    if best_memory is None or similarity > best_similarity:
                        best_similarity = similarity
                        best_memory = memory
                if best_memory is not None and best_similarity > self._config.pager.dedup_threshold:
                    if conn.execute(
                        "UPDATE memories SET fact_text = ?, embedding = ?, last_accessed = ? WHERE id = ?",
                        (text, vector.tobytes(), self._clock(), best_memory.id),
                    ).rowcount != 1:
                        raise PagerError(f"memory not found: {best_memory.id}")
                    updated.append(best_memory.id)
                else:
                    inserted.append(
                        self._insert_sql(
                            conn,
                            fact_text=text,
                            embedding=vector,
                            category=fact["category"],
                            importance=fact["importance"],
                            created_at=fact_ts,
                        )
                    )
            conn.execute(
                "INSERT OR REPLACE INTO system_state (key, value) VALUES ('active_cursor_id', ?)",
                (str(cut.cut_msg_id),),
            )
            conn.commit()
        except Exception as exc:
            conn.rollback()
            if isinstance(exc, PagerError):
                raise
            raise PagerError(f"memory paging transaction failed: {exc}") from exc

        return EvictResult(cut, len(chunk), tuple(inserted), tuple(updated), False, "ok")
