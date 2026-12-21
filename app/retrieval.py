"""Local episodic memory retrieval with noise gating and anchor routing."""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import numpy as np

from app.config import RetrievalCfg
from app.embedder import Embedder
from app.store import Memory, Store

logger = logging.getLogger(__name__)
_MAX_IMPORTANCE = 5


class RetrievalError(Exception):
    """Raised when retrieval cannot be completed."""


@dataclass(frozen=True, slots=True)
class Hit:
    """Hit.channel is the recall channel; Memory.channel is the memory channel."""

    memory: Memory
    score: float
    cosine: float
    channel: str


def clean_text(text: str) -> str:
    return re.sub(r"[\W_]+", "", text, flags=re.UNICODE)


_NOISE_TOKENS: frozenset[str] = frozenset({
    "早", "嗯", "哈", "哈哈", "行", "好", "哦", "呵", "呵呵", "嘿", "嘿嘿",
    "呀", "啊", "呢", "吧", "嗯嗯", "好吧", "行吧", "嗯哼", "啦", "哒", "嘛",
    "咩", "欸", "嗯呢", "呀啊", "好嘞", "好的", "行啊", "可以的",
    "ok", "okay", "hmm", "mm", "hmmm", "hm", "aha", "wow", "yeah", "yep",
    "nope", "hehe", "haha", "lol", "omg", "uh", "um", "umm", "eh",
})


def _is_noise(text: str, max_len: int) -> bool:
    """Recognize empty input or whole filler tokens; max_len is kept for compatibility."""
    clean = clean_text(text)
    if not clean:
        return True
    if clean.isascii():
        return clean.casefold() in _NOISE_TOKENS
    return clean in _NOISE_TOKENS


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    a = np.asarray(a, dtype=np.float64)
    b = np.asarray(b, dtype=np.float64)
    denominator = np.linalg.norm(a) * np.linalg.norm(b)
    return float(np.dot(a, b) / denominator) if denominator else 0.0


class Retriever:
    def __init__(
        self,
        *,
        store: Store,
        embedder: Embedder,
        retrieval_cfg: RetrievalCfg,
        clock: Callable[[], int],
        anchor_phrases: tuple[Sequence[str], Sequence[str]] | None = None,
    ):
        self._store = store
        self._embedder = embedder
        self._cfg = retrieval_cfg
        self._clock = clock
        self._glossary_fts_enabled = retrieval_cfg.glossary_fts_enabled and store.fts_available
        if not self._glossary_fts_enabled:
            reason = "disabled by config" if not retrieval_cfg.glossary_fts_enabled else "unsupported by store"
            logger.warning("Glossary FTS5 %s; using vector-only retrieval", reason)
        if anchor_phrases is None:
            anchors = retrieval_cfg.anchor_phrases
            anchor_phrases = (anchors.recall, anchors.decision)
        recall_texts, decision_texts = anchor_phrases
        self._recall_vecs = embedder.embed(recall_texts)
        self._decision_vecs = embedder.embed(decision_texts)

    def recent_score(self, *, cosine: float, dt_days: float, importance: int, access_count: int) -> float:
        cfg = self._cfg
        decay_days = cfg.recency_half_life_days * (1 + cfg.access_count_boost * access_count)
        return (
            cfg.weight_sim * cosine
            + cfg.weight_recency * math.exp(-dt_days / decay_days)
            + cfg.weight_importance * (importance / _MAX_IMPORTANCE)
        )

    def _candidate_memories(self) -> list[Memory]:
        """Active (non-archived) rows in store order, from the single recall scan.

        C6d②: archived rows (``archived_at`` set) never take part in recall, so
        neither the vector pools, the neighbor expansion, the glossary pool nor an
        FTS hit can surface them. With no archived row this is the previous scan
        verbatim, so recall results and their order are unchanged.
        """
        return [
            memory for memory in self._store.all_memories()
            if getattr(memory, "archived_at", None) is None
        ]

    def search(
        self, query_text: str, *, mark_accessed: bool = True, trace: dict | None = None,
    ) -> list[Hit]:
        """Retrieve hits; ``trace`` (optional, caller-owned dict) receives diagnostic flags only.

        The trace dict is local to the caller: nothing is stored on ``self``, because search is
        called concurrently from the coordinator thread and worker threads. Only observation keys
        are written; hits, ordering, thresholds and mark_accessed are untouched.
        """
        cfg = self._cfg
        if _is_noise(query_text, cfg.noise_gate_max_len):
            if trace is not None:
                trace["recall_hit"] = False
                trace["decision_hit"] = False
                trace["glossary_fts_count"] = 0
            return []

        now = self._clock()
        user_vec = self._embedder.embed([query_text])[0]
        candidates = [(m, cosine(user_vec, m.embedding)) for m in self._candidate_memories()]
        recall_hit = any(cosine(user_vec, v) >= cfg.anchor_threshold for v in self._recall_vecs)
        decision_hit = any(cosine(user_vec, v) >= cfg.anchor_threshold for v in self._decision_vecs)
        if trace is not None:
            trace["recall_hit"] = recall_hit
            trace["decision_hit"] = decision_hit

        if recall_hit:
            threshold = cfg.recall_anchor_sim_threshold
            cap_recent = cap_far = cfg.recall_anchor_top_k
        else:
            threshold = cfg.sim_threshold
            cap_recent, cap_far = cfg.top_k_recent, cfg.top_k_far

        pool = [
            (memory, sim) for memory, sim in candidates
            if memory.channel != "glossary" and sim >= threshold
        ]
        recent = [
            Hit(
                memory,
                self.recent_score(
                    cosine=sim,
                    dt_days=(now - memory.last_accessed) / 86400.0,
                    importance=memory.importance,
                    access_count=memory.access_count,
                ),
                sim,
                "recent",
            )
            for memory, sim in pool
        ]
        recent.sort(key=lambda hit: hit.score, reverse=True)
        # Break cosine ties by ID rather than the store's creation-time order.
        far_pool = sorted(pool, key=lambda pair: (-pair[1], pair[0].id))[:cap_far]
        far = [Hit(memory, sim, sim, "far") for memory, sim in far_pool]

        decision = []
        if decision_hit:
            non_fact_categories = tuple(c for c in self._store.categories if c != "fact")
            decision_pool = [
                (memory, sim) for memory, sim in candidates
                if memory.channel != "glossary"
                and sim >= cfg.sim_threshold and memory.category in non_fact_categories
            ]
            decision_pool.sort(key=lambda pair: pair[1], reverse=True)
            decision = [
                Hit(memory, sim, sim, "decision")
                for memory, sim in decision_pool[:cfg.top_k_recent]
            ]

        unique: dict[str, Hit] = {}
        for hit in recent[:cap_recent] + far + decision:
            unique.setdefault(hit.memory.id, hit)
        hits = sorted(unique.values(), key=lambda hit: hit.score, reverse=True)
        if recall_hit:
            hits = hits[:cfg.recall_anchor_top_k]
        if hits and cfg.event_neighbor_max:
            hits.extend(self._event_neighbors(hits, candidates))

        fts_count = 0
        if cfg.glossary_top_k:
            fts_ids = self._store.fts_match_ids(query_text) if self._glossary_fts_enabled else set()
            fts_count = len(fts_ids)
            glossary = [
                Hit(
                    memory,
                    score=(
                        cfg.weight_sim * sim + cfg.weight_recency * 1.0
                        + cfg.weight_importance * (memory.importance / _MAX_IMPORTANCE)
                    ),
                    cosine=sim,
                    channel="glossary",
                )
                for memory, sim in candidates
                if memory.channel == "glossary" and (
                    sim >= cfg.sim_threshold
                    or (memory.id in fts_ids and sim >= cfg.glossary_fts_min_cosine)
                )
            ]
            glossary.sort(key=lambda hit: (-hit.score, hit.memory.id))
            hits.extend(glossary[:cfg.glossary_top_k])
        if trace is not None:
            trace["glossary_fts_count"] = fts_count
        if hits and mark_accessed:
            self._store.mark_accessed([hit.memory.id for hit in hits], accessed_at=now)
        logger.debug("Retrieved %d memories (recall=%s, decision=%s)", len(hits), recall_hit, decision_hit)
        return hits

    def _event_neighbors(
        self, hits: Sequence[Hit], candidates: Sequence[tuple[Memory, float]],
    ) -> list[Hit]:
        """Collect neighbors from the existing scan in final hit priority order."""
        seen = {hit.memory.id for hit in hits}
        neighbors: list[Hit] = []
        window = self._cfg.event_neighbor_window_seconds
        limit = self._cfg.event_neighbor_max
        min_cosine = self._cfg.event_neighbor_min_cosine
        for hit in hits:
            anchor = hit.memory
            if not anchor.chunk_id and anchor.ts is None:
                continue
            for memory, sim in candidates:
                if memory.id in seen or memory.channel != "event":
                    continue
                if min_cosine and not (sim >= min_cosine):
                    continue
                same_chunk = bool(anchor.chunk_id) and anchor.chunk_id == memory.chunk_id
                nearby_time = (
                    anchor.ts is not None and memory.ts is not None
                    and abs(anchor.ts - memory.ts) <= window
                )
                if same_chunk or nearby_time:
                    neighbors.append(Hit(memory, score=sim, cosine=sim, channel="neighbor"))
                    seen.add(memory.id)
                    if len(neighbors) == limit:
                        return neighbors
        return neighbors
