import ast
import logging
import math
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from app.config import load_config
from app.embedder import FakeEmbedder
from app.llm import FakeClient
from app.retrieval import _NOISE_TOKENS, Retriever, _is_noise, clean_text, cosine
from app.store import Store

NOW = 1_700_000_000
DIM = 8
DAY = 86400
# Its cleaned length clears the noise gate; the short "Q" alias stays fixture-only.
QUERY = "Query"


def fixed_clock():
    return NOW


def unit(i):
    vec = np.zeros(DIM, dtype=np.float32)
    vec[i] = 1
    return vec


def mix(c, i=0, j=1):
    return c * unit(i) + math.sqrt(1 - c * c) * unit(j)


@pytest.fixture
def cfg(example_yaml_path, tmp_path):
    return load_config(example_yaml_path, repo_root=tmp_path)


@pytest.fixture
def store(tmp_path, cfg):
    with Store(tmp_path / "db.sqlite", categories=cfg.pager.categories, clock=fixed_clock) as db:
        yield db


@pytest.fixture
def add(store):
    def add_memory(vec, *, cat="fact", imp=3, accessed_days_ago=10, ac=0, created_days_ago=None):
        created = accessed_days_ago if created_days_ago is None else created_days_ago
        memory_id = store.insert(
            "fixture memory", vec, category=cat, importance=imp, created_at=NOW - created * DAY,
        )
        with store._conn:
            store._conn.execute(
                "UPDATE memories SET last_accessed=?, access_count=? WHERE id=?",
                (NOW - accessed_days_ago * DAY, ac, memory_id),
            )
        return memory_id

    return add_memory


class CountingEmbedder:
    def __init__(self, backend: FakeEmbedder):
        self.backend = backend
        self.calls = []

    def embed(self, texts):
        self.calls.append(tuple(texts))
        if type(self.backend) is not FakeEmbedder:
            pytest.fail("retrieval tests must only use FakeEmbedder")
        return self.backend.embed(texts)


@pytest.fixture
def make_retriever(cfg):
    def make(db, *, query_vec, recall_vecs=(), decision_vecs=(), retrieval_cfg=None):
        recall = {f"R{i}": v for i, v in enumerate(recall_vecs)}
        decision = {f"D{i}": v for i, v in enumerate(decision_vecs)}
        vectors = {"Q": query_vec, QUERY: query_vec, **recall, **decision}
        embedder = CountingEmbedder(FakeEmbedder(dim=DIM, vectors=vectors))
        retriever = Retriever(
            store=db, embedder=embedder,
            retrieval_cfg=cfg.retrieval if retrieval_cfg is None else retrieval_cfg,
            clock=fixed_clock, anchor_phrases=(tuple(recall), tuple(decision)),
        )
        return retriever, embedder

    return make


def test_noise_gate_boundary(store, make_retriever, monkeypatch):
    retriever, embedder = make_retriever(store, query_vec=unit(0))
    assert isinstance(retriever.search("早啊你好呀"), list)
    assert embedder.calls[-1] == ("早啊你好呀",)
    embedder.calls.clear()

    def unexpected_store_call(*args, **kwargs):
        pytest.fail("noise gate should not touch the store")

    monkeypatch.setattr(store, "all_memories", unexpected_store_call)
    monkeypatch.setattr(store, "mark_accessed", unexpected_store_call)
    for text in ("早", "哈哈", "嗯嗯", "。", "👍", "", "   ", "！！！？？？", "……嗯！", "早！", "哈。"):
        assert retriever.search(text) == []
        assert embedder.calls == []

    examples = {
        "早": "早", "哈哈": "哈哈", "早啊你好": "早啊你好", "早啊你好呀": "早啊你好呀",
        "！！！？？？": "", "   ": "", "……嗯！": "嗯",
    }
    for raw, cleaned in examples.items():
        assert clean_text(raw) == cleaned


@pytest.fixture
def noise_gate_retriever(store, cfg, monkeypatch):
    store_calls = []
    all_memories = store.all_memories

    def record_all_memories():
        store_calls.append("all_memories")
        return all_memories()

    monkeypatch.setattr(store, "all_memories", record_all_memories)

    def make(*queries):
        vectors = {query: unit(0) for query in queries}
        embedder = CountingEmbedder(FakeEmbedder(dim=DIM, vectors=vectors))
        retriever = Retriever(
            store=store, embedder=embedder, retrieval_cfg=cfg.retrieval,
            clock=fixed_clock, anchor_phrases=((), ()),
        )
        embedder.calls.clear()
        return retriever, embedder, store_calls

    return make


@pytest.mark.parametrize("query", ("火星", "面馆", "git", "那个项目", "火星项目", "git rebase"))
def test_noise_gate_searches_meaningful_queries(query, noise_gate_retriever):
    retriever, embedder, store_calls = noise_gate_retriever(query)

    retriever.search(query)

    assert embedder.calls == [(query,)]
    assert store_calls == ["all_memories"]


@pytest.mark.parametrize("query", ("早", "哈哈", "嗯嗯", "。", "👍", "", "ok", "OK", "hmm"))
def test_noise_gate_skips_empty_and_filler_queries(query, store, make_retriever, monkeypatch):
    retriever, embedder = make_retriever(store, query_vec=unit(0))
    embedder.calls.clear()

    def unexpected_store_call(*args, **kwargs):
        pytest.fail("noise gate should not touch the store")

    monkeypatch.setattr(store, "all_memories", unexpected_store_call)
    monkeypatch.setattr(store, "mark_accessed", unexpected_store_call)
    assert retriever.search(query) == []
    assert embedder.calls == []


def test_noise_gate_ascii_uses_tokens_not_length(noise_gate_retriever):
    meaningful = ("hello world", "git", "python")
    retriever, embedder, store_calls = noise_gate_retriever(*meaningful)

    for query in ("ok", "OK", "Ok", "hmm", "hehe"):
        assert retriever.search(query) == []
    assert embedder.calls == []
    assert store_calls == []

    for query in meaningful:
        retriever.search(query)
    assert embedder.calls == [(query,) for query in meaningful]
    assert store_calls == ["all_memories"] * len(meaningful)

    assert _is_noise("ok", 4) is True
    assert _is_noise("OK", 4) is True
    assert _is_noise("git", 4) is False
    assert _is_noise("hello", 4) is False


@pytest.mark.parametrize(
    "query,max_len,expected",
    [
        ("", 4, True),
        ("。", 4, True),
        ("👍", 4, True),
        ("ok", 4, True),
        ("OK", 4, True),
        ("Ok!", 4, True),
        ("hmm", 4, True),
        ("hehe", 4, True),
        ("git", 4, False),
        ("hello", 4, False),
        ("xyz", 4, False),
        ("早", 4, True),
        ("哈哈", 4, True),
        ("嗯嗯", 4, True),
        ("早！", 4, True),
        ("火星", 4, False),
        ("那个项目", 4, False),
        ("早啊你好", 4, False),
        ("火星ok", 4, False),
        ("火星", 0, False),
        ("火星", 100, False),
        ("git", 0, False),
        ("ok", 100, True),
        ("早", 0, True),
    ],
)
def test_is_noise_boundary(query, max_len, expected):
    assert _is_noise(query, max_len) is expected


def test_is_noise_matches_whole_tokens_not_character_sets():
    assert _is_noise("行好", 4) is False
    assert _is_noise("好行", 4) is False


def test_noise_tokens_exclude_meaningful_words():
    for word in ("git", "火星", "面馆", "项目"):
        assert word not in _NOISE_TOKENS


def test_hard_threshold_boundary(cfg, store, add, make_retriever):
    assert cfg.retrieval.sim_threshold == 0.58
    add(mix(0.57))
    above = add(mix(0.59))
    retriever, _ = make_retriever(store, query_vec=unit(0))
    assert [hit.memory.id for hit in retriever.search(QUERY)] == [above]


def test_recent_channel_formula_matches_independent_recompute(cfg, store, make_retriever):
    retriever, _ = make_retriever(store, query_vec=unit(0))
    settings = cfg.retrieval
    for similarity, age, importance, accesses in ((0.56, 0, 1, 0), (0.8, 30, 3, 2), (1.0, 365, 5, 4)):
        time_term = math.exp(-(age / settings.recency_half_life_days) / (1 + accesses * settings.access_count_boost))
        expected = sum((similarity * settings.weight_sim, time_term * settings.weight_recency,
                        importance * settings.weight_importance / 5))
        actual = retriever.recent_score(
            cosine=similarity, dt_days=age, importance=importance, access_count=accesses,
        )
        assert abs(actual - expected) <= 1e-6
    scores = [
        retriever.recent_score(cosine=0.8, dt_days=age, importance=3, access_count=1)
        for age in (0, 1, 7, 30, 100, 365)
    ]
    assert scores == sorted(scores, reverse=True)


def test_access_count_resists_decay(store, add, make_retriever):
    lower = add(mix(0.8), accessed_days_ago=30, ac=0)
    higher = add(mix(0.8), accessed_days_ago=30, ac=3)
    retriever, _ = make_retriever(store, query_vec=unit(0))
    first, second = retriever.search(QUERY)
    assert first.channel == second.channel == "recent"
    assert (first.memory.id, second.memory.id) == (higher, lower)
    assert first.cosine == second.cosine
    assert first.score > second.score


def test_far_channel_ignores_time(cfg, store, add, make_retriever):
    for _ in range(cfg.retrieval.top_k_recent):
        add(mix(0.74), imp=5, accessed_days_ago=0)
    high = add(mix(0.85), imp=1, accessed_days_ago=400)
    low = add(mix(0.80), imp=1, accessed_days_ago=400)
    retriever, _ = make_retriever(store, query_vec=unit(0))

    def far_hits():
        return [(h.memory.id, h.score) for h in retriever.search(QUERY) if h.channel == "far"]

    before = far_hits()
    assert [mid for mid, _ in before] == [high, low]
    assert [score for _, score in before] == pytest.approx([0.85, 0.80])
    timestamp = NOW - 35 * DAY
    with store._conn:
        store._conn.execute(
            "UPDATE memories SET created_at=?, last_accessed=?, access_count=? WHERE id=?",
            (timestamp, timestamp, 0, high),
        )
    assert far_hits() == before


def test_quota_caps_and_no_duplicates(cfg, store, add, make_retriever):
    ids = [add(mix(0.70 + i / 100)) for i in range(10)]
    retriever, _ = make_retriever(store, query_vec=unit(0))
    hits = retriever.search(QUERY)
    # The two far choices overlap recent choices; no backfill after deduplication.
    assert [hit.memory.id for hit in hits] == ids[::-1][:cfg.retrieval.top_k_recent]
    assert sum(hit.channel == "recent" for hit in hits) <= cfg.retrieval.top_k_recent
    assert sum(hit.channel == "far" for hit in hits) <= cfg.retrieval.top_k_far
    assert len(hits) <= cfg.retrieval.top_k_recent + cfg.retrieval.top_k_far
    assert len({hit.memory.id for hit in hits}) == len(hits)

    for mid in ids[1:]:
        store.delete(mid)
    assert [hit.memory.id for hit in retriever.search(QUERY)] == ids[:1]


def test_recall_anchor_relaxes_threshold_and_expands_topk(cfg, store, add, make_retriever):
    query = mix(0.7)

    def candidate_at(sim):
        return sim * query + math.sqrt(1 - sim * sim) * unit(2)

    ids = [add(candidate_at(sim)) for sim in (0.46, 0.47, 0.48, 0.49, 0.50, 0.52, 0.54)]
    excluded = add(candidate_at(0.44))
    retriever, embedder = make_retriever(store, query_vec=query, recall_vecs=(unit(0),))
    assert embedder.calls == [("R0",), ()]
    hits = retriever.search(QUERY)
    assert embedder.calls == [("R0",), (), (QUERY,)]
    assert {hit.memory.id for hit in hits} == set(ids)
    assert len(hits) == len(ids) > cfg.retrieval.top_k_recent + cfg.retrieval.top_k_far
    assert len(hits) <= cfg.retrieval.recall_anchor_top_k

    no_anchor, _ = make_retriever(store, query_vec=query, recall_vecs=(unit(7),))
    assert no_anchor.search(QUERY) == []

    for sim in (0.53, 0.54, 0.54):
        add(candidate_at(sim))
    capped = retriever.search(QUERY)
    assert len(capped) == len({hit.memory.id for hit in capped}) == cfg.retrieval.recall_anchor_top_k
    assert excluded not in {hit.memory.id for hit in capped}
    assert [hit.score for hit in capped] == sorted((hit.score for hit in capped), reverse=True)


def test_decision_anchor_extra_query_and_dedup(cfg, store, add, make_retriever):
    query = mix(0.7)
    vec = 0.9 * query + math.sqrt(1 - 0.9**2) * unit(2)
    fact = add(vec, imp=5)
    principle = add(vec, cat="principle", imp=5)
    retriever, _ = make_retriever(store, query_vec=query, decision_vecs=(unit(0),))
    assert sorted(hit.memory.id for hit in retriever.search(QUERY)) == sorted([fact, principle])
    no_anchor, _ = make_retriever(store, query_vec=query, decision_vecs=(unit(7),))
    assert fact in {hit.memory.id for hit in no_anchor.search(QUERY)}

    # A qualifying non-fact outside both regular quotas must come from decision.
    for _ in range(cfg.retrieval.top_k_recent):
        add(vec, imp=5)
    extra_vec = 0.8 * query + 0.6 * unit(2)
    extra = add(extra_vec, cat="lesson", imp=1)
    ordinary = no_anchor.search(QUERY)
    assert any(hit.memory.category == "fact" for hit in ordinary)
    assert extra not in {hit.memory.id for hit in ordinary}
    routed = retriever.search(QUERY)
    assert len({hit.memory.id for hit in routed}) == len(routed)
    decision_hit = next(hit for hit in routed if hit.memory.id == extra)
    assert decision_hit.channel == "decision"
    assert decision_hit.score == decision_hit.cosine == pytest.approx(0.8)


def test_zero_llm_zero_network(store, add, make_retriever, monkeypatch):
    client = FakeClient(["never"])

    def unexpected_chat(*args, **kwargs):
        pytest.fail("retrieval must not call any chat client")

    monkeypatch.setattr(FakeClient, "chat", unexpected_chat)
    mid = add(unit(0))
    retriever, embedder = make_retriever(store, query_vec=unit(0))
    # conftest also blocks socket operations for the entire test.
    assert [hit.memory.id for hit in retriever.search(QUERY)] == [mid]
    assert embedder.calls == [(), (), (QUERY,)]
    assert client.calls == 0


def test_thresholds_come_from_config(repo_root):
    source = (repo_root / "app" / "retrieval.py").read_text(encoding="utf-8")
    constants = {
        node.value for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant) and type(node.value) in (int, float)
    }
    assert constants.isdisjoint({0.65, 0.2, 0.15, 0.55, 0.58, 0.62, 0.45, 30})


def test_search_read_only_when_mark_accessed_false(store, add, make_retriever):
    memory_id = add(unit(0))
    retriever, _ = make_retriever(store, query_vec=unit(0))
    before = store.get(memory_id)

    read_only_hits = retriever.search(QUERY, mark_accessed=False)
    after = store.get(memory_id)
    assert [hit.memory.id for hit in read_only_hits] == [memory_id]
    assert (after.access_count, after.last_accessed) == (before.access_count, before.last_accessed)

    write_hits = retriever.search(QUERY, mark_accessed=True)
    assert [(hit.memory.id, hit.cosine, hit.channel) for hit in read_only_hits] == [
        (hit.memory.id, hit.cosine, hit.channel) for hit in write_hits
    ]


def test_mark_accessed_called_on_hits(store, add, make_retriever, monkeypatch):
    first = add(unit(0), ac=3)
    second = add(mix(0.8), ac=1)
    missed = add(unit(7), ac=4)
    retriever, _ = make_retriever(store, query_vec=unit(0))
    original_mark_accessed = store.mark_accessed
    calls = []

    def record_access(ids, *, accessed_at):
        calls.append((list(ids), accessed_at))
        original_mark_accessed(ids, accessed_at=accessed_at)

    monkeypatch.setattr(store, "mark_accessed", record_access)
    hits = retriever.search(QUERY)
    assert calls == [([hit.memory.id for hit in hits], NOW)]
    for mid, expected in ((first, 4), (second, 2)):
        memory = store.get(mid)
        assert memory.access_count == expected
        assert memory.last_accessed == NOW
    assert store.get(missed).access_count == 4
    assert store.get(missed).last_accessed == NOW - 10 * DAY

    no_hits, _ = make_retriever(store, query_vec=unit(6))
    assert no_hits.search(QUERY) == []
    assert len(calls) == 1
    assert store.get(first).access_count == 4
    assert store.get(second).access_count == 2


def test_event_neighbors_match_chunk_or_time_and_reuse_search_work(cfg, store, add, make_retriever, monkeypatch):
    settings = replace(
        cfg.retrieval, event_neighbor_max=8, event_neighbor_window_seconds=75, event_neighbor_min_cosine=0,
    )
    window = settings.event_neighbor_window_seconds
    anchor = store.insert("anchor", unit(0), chunk_id="batch", ts=0)
    same_chunk = store.insert("same chunk", mix(-0.2), chunk_id="batch", ts=window * 3)
    nearby = store.insert("time boundary", mix(0.4), chunk_id="other", ts=-window)
    store.insert("outside window", unit(1), ts=window + 1)
    store.insert("other channel", unit(1), channel="glossary", chunk_id="batch", ts=0)
    add(unit(1))  # A legacy row must not fall back to created_at or last_accessed.
    retriever, embedder = make_retriever(store, query_vec=unit(0), retrieval_cfg=settings)
    all_memories = store.all_memories
    mark_accessed = store.mark_accessed
    scan_calls = []
    access_calls = []

    def record_scan():
        scan_calls.append("all_memories")
        return all_memories()

    def record_access(ids, *, accessed_at):
        access_calls.append((list(ids), accessed_at))
        mark_accessed(ids, accessed_at=accessed_at)

    monkeypatch.setattr(store, "all_memories", record_scan)
    monkeypatch.setattr(store, "mark_accessed", record_access)
    for mark in (False, True):
        scan_calls.clear()
        embedder.calls.clear()
        hits = retriever.search(QUERY, mark_accessed=mark)
        assert scan_calls == ["all_memories"]
        assert embedder.calls == [(QUERY,)]
        assert (hits[0].memory.id, hits[0].channel) == (anchor, "recent")
        assert len(hits) == 3
        for hit in hits[1:]:
            assert hit.channel == "neighbor"
            assert hit.score == hit.cosine
        assert {hit.memory.id: hit.cosine for hit in hits[1:]} == pytest.approx({
            same_chunk: -0.2, nearby: 0.4,
        })
        assert access_calls == ([([hit.memory.id for hit in hits], NOW)] if mark else [])
        if not mark:
            read_only_order = [(hit.memory.id, hit.channel) for hit in hits]
        else:
            assert [(hit.memory.id, hit.channel) for hit in hits] == read_only_order
    for mid in (anchor, same_chunk, nearby):
        assert store.get(mid).access_count == 1


@pytest.mark.parametrize("limit,expected", [
    (0, set()),
    (2, {"shared", "higher-only"}),
    (4, {"shared", "higher-only", "lower-only"}),
])
def test_event_neighbor_global_quota_seed_priority_and_dedup(limit, expected, cfg, store, make_retriever):
    settings = replace(cfg.retrieval, event_neighbor_max=limit, event_neighbor_min_cosine=0)
    window = settings.event_neighbor_window_seconds
    lower_ts = NOW + window * 4
    # Store order starts at the lower-scoring seed and its exclusive neighbor.
    lower = store.insert("lower seed", mix(0.8), chunk_id="batch", ts=lower_ts, created_at=NOW - DAY)
    store.insert("lower neighbor", unit(1), memory_id="lower-only", ts=lower_ts, created_at=NOW - DAY)
    higher = store.insert("higher seed", unit(0), chunk_id="batch", ts=NOW)
    store.insert("higher neighbor", unit(1), memory_id="higher-only", ts=NOW)
    store.insert("shared neighbor", unit(1), memory_id="shared", chunk_id="batch")
    retriever, _ = make_retriever(store, query_vec=unit(0), retrieval_cfg=settings)

    hits = retriever.search(QUERY, mark_accessed=False)

    assert [(hit.memory.id, hit.channel) for hit in hits[:2]] == [(higher, "recent"), (lower, "recent")]
    neighbors = hits[2:]
    assert len(neighbors) == len(expected) <= settings.event_neighbor_max
    assert {hit.memory.id for hit in neighbors} == expected
    assert all(hit.channel == "neighbor" for hit in neighbors)


@pytest.mark.parametrize("chunk_id", [None, ""])
def test_event_neighbors_require_nonempty_metadata(cfg, store, make_retriever, chunk_id):
    settings = replace(cfg.retrieval, event_neighbor_min_cosine=0)
    anchor = store.insert("unlinked anchor", unit(0), chunk_id=chunk_id)
    store.insert("unlinked candidate", unit(1), chunk_id=chunk_id)
    store.insert("timestamped candidate", unit(1), ts=NOW)
    retriever, _ = make_retriever(store, query_vec=unit(0), retrieval_cfg=settings)

    assert [hit.memory.id for hit in retriever.search(QUERY)] == [anchor]


def test_event_neighbors_append_after_regular_and_decision_quotas(cfg, store, make_retriever):
    settings = replace(cfg.retrieval, top_k_recent=1, top_k_far=1)
    old = NOW - 400 * DAY
    recent = store.insert("recent", mix(0.8), importance=5, chunk_id="batch")
    far = store.insert("far", mix(0.99), importance=1, created_at=old)
    decision = store.insert("decision", mix(0.9), category="lesson", importance=1, created_at=old)
    neighbor = store.insert("neighbor", mix(0.96), importance=1, created_at=old, chunk_id="batch")
    retriever, _ = make_retriever(
        store, query_vec=unit(0), decision_vecs=(unit(0),), retrieval_cfg=settings,
    )

    hits = retriever.search(QUERY)

    assert [(hit.memory.id, hit.channel) for hit in hits] == [
        (far, "far"), (decision, "decision"), (recent, "recent"), (neighbor, "neighbor"),
    ]
    assert hits[-1].score > hits[-2].score  # Appending neighbors must not re-sort all hits.


def test_event_neighbors_only_from_final_recall_hits(cfg, store, make_retriever):
    settings = replace(cfg.retrieval, recall_anchor_top_k=1, event_neighbor_min_cosine=0)
    kept = store.insert("kept seed", unit(0), chunk_id="kept")
    discarded = store.insert("decision seed", mix(0.9), category="lesson", chunk_id="discarded")
    neighbor = store.insert("kept neighbor", unit(1), chunk_id="kept", ts=NOW)
    store.insert("discarded neighbor", unit(1), chunk_id="discarded")
    store.insert("neighbor of neighbor", unit(1), ts=NOW)
    anchor_args = dict(query_vec=unit(0), recall_vecs=(unit(0),), decision_vecs=(unit(0),))
    uncapped, _ = make_retriever(store, **anchor_args)
    assert discarded in {hit.memory.id for hit in uncapped.search(QUERY, mark_accessed=False)}
    retriever, _ = make_retriever(store, retrieval_cfg=settings, **anchor_args)

    hits = retriever.search(QUERY)

    assert [(hit.memory.id, hit.channel) for hit in hits] == [(kept, "recent"), (neighbor, "neighbor")]


def test_glossary_scores_ignore_age_and_break_ties_by_id(cfg, store, make_retriever):
    fresh = store.insert("same term", mix(0.8), channel="glossary", importance=5, memory_id="a-fresh")
    old = store.insert(
        "same term", mix(0.8), channel="glossary", importance=5,
        memory_id="z-old", created_at=NOW - 30 * DAY,
    )
    # Higher cosine alone must not beat the weighted score.
    store.insert("low importance term", mix(0.9), channel="glossary", importance=1)
    retriever, _ = make_retriever(store, query_vec=unit(0))

    hits = retriever.search(QUERY, mark_accessed=False)

    assert [(hit.memory.id, hit.channel) for hit in hits] == [(fresh, "glossary"), (old, "glossary")]
    assert [hit.memory.last_accessed for hit in hits] == [NOW, NOW - 30 * DAY]
    assert hits[0].score == hits[1].score
    assert hits[0].cosine == hits[1].cosine == pytest.approx(0.8)
    settings = cfg.retrieval
    assert hits[0].score == pytest.approx(
        settings.weight_sim * 0.8 + settings.weight_recency + settings.weight_importance,
    )

    disabled, _ = make_retriever(store, query_vec=unit(0), retrieval_cfg=replace(settings, glossary_top_k=0))
    assert disabled.search(QUERY) == []


def test_glossary_appends_after_event_quotas_and_neighbors(cfg, store, make_retriever, monkeypatch):
    settings = replace(cfg.retrieval, top_k_recent=1, top_k_far=1, event_neighbor_max=4)
    old = NOW - 400 * DAY
    recent = store.insert("recent", mix(0.8), importance=5, chunk_id="event batch")
    far = store.insert("far", mix(0.99), importance=1, created_at=old)
    decision = store.insert("decision", mix(0.9), category="lesson", importance=1, created_at=old)
    neighbor = store.insert("neighbor", mix(0.4), chunk_id="event batch")
    retriever, _ = make_retriever(
        store, query_vec=unit(0), decision_vecs=(unit(0),), retrieval_cfg=settings,
    )
    baseline = [(hit.memory.id, hit.channel) for hit in retriever.search(QUERY, mark_accessed=False)]
    assert baseline == [(far, "far"), (decision, "decision"), (recent, "recent"), (neighbor, "neighbor")]

    glossary = store.insert(
        "high scoring glossary", unit(0), category="lesson", importance=5,
        channel="glossary", chunk_id="glossary batch",
    )
    store.insert("low scoring glossary", mix(0.4), channel="glossary", chunk_id="event batch")
    store.insert("linked only to glossary", mix(0.4), chunk_id="glossary batch")
    access_calls = []

    def record_access(ids, *, accessed_at):
        access_calls.append((list(ids), accessed_at))

    monkeypatch.setattr(store, "mark_accessed", record_access)
    hits = retriever.search(QUERY)

    assert [(hit.memory.id, hit.channel) for hit in hits] == baseline + [(glossary, "glossary")]
    assert hits[-1].score > max(hit.score for hit in hits[:-1])
    assert access_calls == [([hit.memory.id for hit in hits], NOW)]


def test_glossary_recall_anchor_keeps_its_own_threshold_and_quota(cfg, store, make_retriever):
    settings = replace(cfg.retrieval, recall_anchor_top_k=1, glossary_top_k=2)
    kept = store.insert("weak event", mix(0.53))
    store.insert("weaker event", mix(0.49))
    retriever, _ = make_retriever(store, query_vec=unit(0), recall_vecs=(unit(0),), retrieval_cfg=settings)
    baseline = [(hit.memory.id, hit.channel) for hit in retriever.search(QUERY, mark_accessed=False)]
    assert baseline == [(kept, "recent")]

    glossary = store.insert("strong glossary", unit(0), channel="glossary")
    store.insert("weak glossary", mix(0.55), channel="glossary")

    hits = retriever.search(QUERY, mark_accessed=False)

    assert [(hit.memory.id, hit.channel) for hit in hits] == baseline + [(glossary, "glossary")]


def test_event_neighbor_cosine_floor_is_inclusive_and_can_be_disabled(cfg, store, make_retriever):
    anchor = store.insert("anchor", unit(0), chunk_id="batch", ts=NOW)
    negative = store.insert("negative cosine", mix(-0.2), chunk_id="batch")
    below = store.insert("below default floor", mix(0.3), ts=NOW)
    between = store.insert("between floors", mix(0.37), ts=NOW)
    boundary = store.insert("exact configured floor", mix(0.4), chunk_id="batch")
    exact_floor = cosine(unit(0), store.get(boundary).embedding)
    settings = replace(cfg.retrieval, event_neighbor_max=5)

    for floor, expected in (
        (settings.event_neighbor_min_cosine, {between, boundary}),
        (exact_floor, {boundary}),
        (0, {negative, below, between, boundary}),
    ):
        retriever, _ = make_retriever(
            store, query_vec=unit(0), retrieval_cfg=replace(settings, event_neighbor_min_cosine=floor),
        )
        seed, *neighbors = retriever.search(QUERY, mark_accessed=False)
        assert (seed.memory.id, seed.channel) == (anchor, "recent")
        assert {hit.memory.id for hit in neighbors} == expected
        assert len(neighbors) == len(expected)
        assert all(hit.channel == "neighbor" for hit in neighbors)


def test_no_print_no_third_party_logging(repo_root):
    for file in ("embedder.py", "retrieval.py"):
        source = (repo_root / "app" / file).read_text(encoding="utf-8")
        assert not any(token in source for token in (
            "print(", "loguru", "structlog", "logbook", "bge-m3", "BAAI", "Hydrogen", "gemini-", "glm-",
        ))


def test_cosine_handles_non_unit_and_zero_vectors():
    assert cosine(unit(0) * 3, mix(0.8) * 7) == pytest.approx(0.8)
    assert cosine(unit(0), np.zeros(DIM)) == 0.0


def test_default_anchor_groups_are_preencoded(cfg, store):
    embedder = CountingEmbedder(FakeEmbedder(dim=DIM))
    Retriever(store=store, embedder=embedder, retrieval_cfg=cfg.retrieval, clock=fixed_clock)
    assert embedder.calls == [cfg.retrieval.anchor_phrases.recall, cfg.retrieval.anchor_phrases.decision]


def test_glossary_fts_matches_exact_term_below_vector_threshold(cfg, store, make_retriever):
    glossary = store.insert("project description", mix(0.4), channel="glossary", term=QUERY, importance=4)
    store.insert("unrelated entry with same cosine", mix(0.4), channel="glossary")
    retriever, _ = make_retriever(store, query_vec=unit(0))

    hits = retriever.search(QUERY)

    assert [(hit.memory.id, hit.channel) for hit in hits] == [(glossary, "glossary")]
    hit, = hits
    settings = cfg.retrieval
    assert settings.glossary_fts_min_cosine <= hit.cosine < settings.sim_threshold
    assert hit.score == pytest.approx(
        settings.weight_sim * 0.4 + settings.weight_recency + settings.weight_importance * (4 / 5),
    )
    assert store.get(glossary).access_count == 1


def test_glossary_fts_requires_minimum_cosine(cfg, store, make_retriever):
    below = store.insert("weak match", mix(0.2), term=QUERY, channel="glossary")
    boundary = store.insert("boundary match", mix(0.4), term=QUERY, channel="glossary")
    settings = replace(cfg.retrieval, glossary_fts_min_cosine=cosine(unit(0), store.get(boundary).embedding))
    assert store.fts_match_ids(QUERY) == {below, boundary}
    assert cosine(unit(0), store.get(below).embedding) < settings.glossary_fts_min_cosine < settings.sim_threshold
    retriever, _ = make_retriever(store, query_vec=unit(0), retrieval_cfg=settings)

    hits = retriever.search(QUERY, mark_accessed=False)

    assert [(hit.memory.id, hit.channel) for hit in hits] == [(boundary, "glossary")]
    assert hits[0].cosine == settings.glossary_fts_min_cosine


@pytest.mark.parametrize("enabled, reason", [(False, "disabled by config"), (True, "unsupported by store")])
def test_glossary_fts_falls_back_to_vector_only(cfg, store, make_retriever, monkeypatch, caplog, enabled, reason):
    event = store.insert("event memory", unit(0))
    vector = store.insert("vector-only glossary", mix(0.8), channel="glossary")
    lexical = store.insert("exact-term glossary", mix(0.4), term=QUERY, channel="glossary")
    assert store.fts_match_ids(QUERY) == {lexical}
    if enabled:
        monkeypatch.setattr(Store, "fts_available", property(lambda _: False))

    def unexpected_match(_):
        pytest.fail("vector-only retrieval must not query FTS")

    monkeypatch.setattr(store, "fts_match_ids", unexpected_match)
    settings = replace(cfg.retrieval, glossary_fts_enabled=enabled)
    with caplog.at_level("WARNING", logger="app.retrieval"):
        retriever, _ = make_retriever(store, query_vec=unit(0), retrieval_cfg=settings)
        for _ in range(2):
            hits = retriever.search(QUERY, mark_accessed=False)
            assert [(hit.memory.id, hit.channel) for hit in hits] == [(event, "recent"), (vector, "glossary")]
            assert [hit.cosine for hit in hits] == pytest.approx([1.0, 0.8])
            assert [hit.score for hit in hits] == pytest.approx([
                settings.weight_sim * sim + settings.weight_recency + settings.weight_importance * (3 / 5)
                for sim in (1.0, 0.8)
            ])
    assert caplog.record_tuples == [
        ("app.retrieval", logging.WARNING, f"Glossary FTS5 {reason}; using vector-only retrieval")
    ]


def test_glossary_fts_treats_match_syntax_as_literal_fragments(store, noise_gate_retriever):
    query = '(^"火星计划"* NEAR(other): AND OR -不存在_词)'
    entry = store.insert("项目定义", mix(0.4), term="火星计划", channel="glossary")
    alias = store.insert("词条定义", mix(0.4), aliases='["other"]', channel="glossary")
    retriever, _, _ = noise_gate_retriever(query)

    hits = retriever.search(query, mark_accessed=False)

    assert {hit.memory.id for hit in hits} == {entry, alias}
    assert all(hit.channel == "glossary" for hit in hits)


def test_glossary_fts_competes_for_glossary_quota_using_vector_score(cfg, store, make_retriever):
    lexical = store.insert(f"{QUERY} " * 20, mix(0.4), term=QUERY, channel="glossary")
    vector = store.insert("vector-only glossary", mix(0.8), channel="glossary")
    assert store.fts_match_ids(QUERY) == {lexical}

    for quota, expected in ((2, [vector, lexical]), (1, [vector])):
        settings = replace(cfg.retrieval, glossary_top_k=quota)
        retriever, _ = make_retriever(store, query_vec=unit(0), retrieval_cfg=settings)
        hits = retriever.search(QUERY, mark_accessed=False)
        assert [hit.memory.id for hit in hits] == expected
        assert all(hit.channel == "glossary" for hit in hits)


def test_glossary_fts_does_not_change_event_pools(cfg, store, make_retriever):
    settings = replace(cfg.retrieval, top_k_recent=1, top_k_far=1, event_neighbor_max=2)
    old = NOW - 400 * DAY
    recent = store.insert("recent", mix(0.8), importance=5, chunk_id="event batch")
    far = store.insert("far", mix(0.99), importance=1, created_at=old)
    decision = store.insert("decision", mix(0.9), category="lesson", importance=1, created_at=old)
    neighbor = store.insert("neighbor", mix(0.4), chunk_id="event batch")
    retriever, _ = make_retriever(
        store, query_vec=unit(0), decision_vecs=(unit(0),), retrieval_cfg=settings,
    )
    baseline = [(hit.memory.id, hit.channel) for hit in retriever.search(QUERY, mark_accessed=False)]
    assert baseline == [(far, "far"), (decision, "decision"), (recent, "recent"), (neighbor, "neighbor")]

    glossary = store.insert(
        "project description", mix(0.4), term=QUERY, category="lesson", channel="glossary",
        chunk_id="event batch", ts=NOW,
    )
    event = store.insert(QUERY, mix(0.4), category="lesson", ts=NOW)
    assert store.fts_match_ids(QUERY) == {glossary, event}

    hits = retriever.search(QUERY, mark_accessed=False)

    assert [(hit.memory.id, hit.channel) for hit in hits] == baseline + [(glossary, "glossary")]
