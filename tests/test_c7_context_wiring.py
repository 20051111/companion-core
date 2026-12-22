"""C7 Stage 6：硬事实双出口（出口① upcoming + C7c 全文检索）在 CLI 生产入口的装配接线。

只验证「app/cli_chat.py 构建 ContextBuilder 时，用与提纯客户端同一个 app.purify_v8.v8_enabled(cfg)
判断决定是否注入 hard_facts 关键字」这一层：

* 关闭态（无 ``c7_enabled`` 字段 / ``c7_enabled=False``）与 OpenAI 提纯通道：不转发
  ``hard_facts`` 关键字、不打开事实表（库里不存在 hard_facts / hard_fact_archive / hard_facts_fts）。
* 开启态（``c7_enabled=True`` 且 ``purify_backend.kind == "agy_cli"``）：注入的
  :class:`HardFactStore` 复用现有 ``Store`` 的连接（不额外开库），且提纯侧写入后消费端可读。
* 消费端契约沿用 Stage 1/2 已交付的 ``upcoming`` / ``search``：只出 ``status='active'``，
  invalidated 旧记录被屏蔽。

零真实网络 / LLM / embedding：除 ``Store`` 外的依赖全部替换为记录型 Fake，``Store`` 也只落在
``tmp_path`` 内的独立 SQLite，零触碰真实 ``memory/`` 与 ``data/``，凭据哨兵一律运行期拼接。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from app import cli_chat
from app import purify_v8 as v8
from app.hard_facts import HardFactStore
from app.store import Store

API_KEY = "sk-" + "abcdefghijklmnopqrstuvwxyz0123"  # 运行期拼接的假凭据哨兵
FACT_TABLES = {"hard_facts", "hard_fact_archive", "hard_facts_fts"}
NOW = 1765121400
HOUR = 3600
DAY = 86400


def _cfg(tmp_path, *, kind: str = "agy_cli", c7: bool | None = None) -> SimpleNamespace:
    cfg = SimpleNamespace(
        purify_backend=SimpleNamespace(
            kind=kind, command="agy", workdir=str(tmp_path / "agy"),
            timeout_seconds=30, print_timeout="5m",
        ),
        models=SimpleNamespace(
            main_chat="main", main_chat_protocol="openai", fast_worker_a="worker-a",
            fast_worker_a_effort="medium", fast_worker_b="worker-b", embedding="fake-embedder",
            disable_thinking_kwargs=True, main_chat_web_search=False,
            main_chat_web_search_form="", main_chat_thinking_effort="none",
        ),
        api_keys=SimpleNamespace(gemini=API_KEY, glm=API_KEY),
        endpoints=SimpleNamespace(gemini="https://example.invalid", glm="https://example.invalid"),
        paths=SimpleNamespace(
            memory_dir=str(tmp_path / "memory"), db_path=str(tmp_path / "data" / "episodic.db"),
        ),
        media=SimpleNamespace(enabled=False),
        mod_host=SimpleNamespace(backend="", enabled=False, gate_enabled=False, inject_enabled=False),
        pager=SimpleNamespace(categories=("fact", "principle", "lesson")),
        logging=SimpleNamespace(reasoning_debug=False, turn_diagnostics=False),
        retrieval=SimpleNamespace(
            sim_threshold=0.5, top_k_recent=3, top_k_far=3, anchor_threshold=0.5,
            recall_anchor_sim_threshold=0.5, recall_anchor_top_k=2,
        ),
        window=SimpleNamespace(hard_limit_tokens=35000, evict_target_tokens=15000),
        qq=SimpleNamespace(enabled=False),
        timezone="Asia/Shanghai",
    )
    if c7 is not None:
        cfg.c7_enabled = c7
    return cfg


class _Fake:
    """记录构造参数的无副作用替身。"""

    def __init__(self, *args, **kwargs) -> None:
        self.args = args
        self.kwargs = kwargs

    def close(self) -> None:
        pass

    def capabilities(self) -> frozenset:
        return frozenset()


class _FakeModHost(_Fake):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.backend_registry: dict = {}
        self.media_service = None
        self.declared: frozenset | None = None

    def set_capabilities(self, caps) -> None:
        self.declared = caps


def _assemble(monkeypatch, tmp_path, cfg, *, real_store: bool = True) -> dict:
    """跑一遍 build_core 装配；Store 默认用 tmp_path 内的真实 SQLite，其余全部 Fake。"""
    captured: dict[str, SimpleNamespace] = {}

    def capture(name):
        def factory(*args, **kwargs):
            captured[name] = SimpleNamespace(args=args, kwargs=kwargs)
            return _Fake(*args, **kwargs)

        return factory

    def store_factory(path, *, categories, clock=None):
        if not real_store:
            return _Fake()
        store = Store(path, categories=categories, clock=clock)
        captured["store_instance"] = store
        return store

    monkeypatch.setattr(cli_chat, "load_config", lambda _path: cfg)
    monkeypatch.setattr(cli_chat, "ModHost", _FakeModHost)
    monkeypatch.setattr(cli_chat, "_default_client_factory", lambda *a, **k: _Fake())
    monkeypatch.setattr(cli_chat, "build_fallback_client", lambda _cfg: _Fake())
    monkeypatch.setattr(cli_chat, "Store", store_factory)
    for name, key in (
        ("AgyCliClient", "agy"), ("OpenAICompatClient", "openai"),
        ("build_background_openai_client", "openai_v8"), ("RawLog", "raw_log"),
        ("Retriever", "retriever"), ("ContextBuilder", "context_builder"),
        ("MemoryPager", "pager"), ("CompanionCore", "core"),
    ):
        monkeypatch.setattr(cli_chat, name, capture(key))

    cli_chat.build_core(config_path=tmp_path / "config.yaml", embedder=_Fake())
    return captured


def _tables(db_path) -> set[str]:
    with closing(sqlite3.connect(db_path)) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _context_kwargs(captured) -> dict:
    return captured["context_builder"].kwargs


# ---------------------------------------------------------------- 关闭态 / OpenAI 分支


@pytest.mark.parametrize("c7", [None, False])
def test_closed_state_injects_no_hard_facts_and_creates_no_table(monkeypatch, tmp_path, c7):
    cfg = _cfg(tmp_path, kind="agy_cli", c7=c7)
    captured = _assemble(monkeypatch, tmp_path, cfg)

    assert v8.v8_enabled(cfg) is False
    kwargs = _context_kwargs(captured)
    assert "hard_facts" not in kwargs
    assert captured["context_builder"].args == ()  # 全部走关键字，不新增位置参数
    # 关闭态必须连事实表都不建：主链路与改动前逐字节一致。
    assert FACT_TABLES & _tables(cfg.paths.db_path) == set()


def test_openai_purify_backend_injects_hard_facts_when_c7_enabled(monkeypatch, tmp_path):
    """API 通道与 agy 等价：c7 开启时同样注入硬事实读口并建表。"""
    cfg = _cfg(tmp_path, kind="openai", c7=True)
    captured = _assemble(monkeypatch, tmp_path, cfg)

    assert v8.v8_enabled(cfg) is True
    assert "hard_facts" in _context_kwargs(captured)
    assert FACT_TABLES <= _tables(cfg.paths.db_path)


@pytest.mark.parametrize("c7", [None, False])
def test_closed_openai_backend_injects_nothing(monkeypatch, tmp_path, c7):
    cfg = _cfg(tmp_path, kind="openai", c7=c7)
    captured = _assemble(monkeypatch, tmp_path, cfg)

    assert v8.v8_enabled(cfg) is False
    assert "hard_facts" not in _context_kwargs(captured)
    assert FACT_TABLES & _tables(cfg.paths.db_path) == set()


# ---------------------------------------------------------------- 开启态


def test_enabled_state_injects_hard_facts_on_the_store_connection(monkeypatch, tmp_path):
    cfg = _cfg(tmp_path, kind="agy_cli", c7=True)
    captured = _assemble(monkeypatch, tmp_path, cfg)

    assert v8.v8_enabled(cfg) is True
    kwargs = _context_kwargs(captured)
    assert "hard_facts" in kwargs
    hard_facts = kwargs["hard_facts"]
    assert isinstance(hard_facts, HardFactStore)
    # 复用现有 Store 连接：不额外打开数据库句柄。
    assert hard_facts._conn is captured["store_instance"]._require_open()
    assert FACT_TABLES <= _tables(cfg.paths.db_path)


def test_enabled_state_only_adds_the_hard_facts_keyword(monkeypatch, tmp_path):
    closed_cfg = _cfg(tmp_path / "closed", kind="agy_cli", c7=False)
    (tmp_path / "closed").mkdir(exist_ok=True)
    closed = _context_kwargs(_assemble(monkeypatch, tmp_path / "closed", closed_cfg))

    open_cfg = _cfg(tmp_path / "open", kind="agy_cli", c7=True)
    (tmp_path / "open").mkdir(exist_ok=True)
    opened = _context_kwargs(_assemble(monkeypatch, tmp_path / "open", open_cfg))

    assert set(opened) - set(closed) == {"hard_facts"}
    assert set(closed) - set(opened) == set()


def test_enabled_state_without_a_usable_connection_skips_injection(monkeypatch, tmp_path):
    """只有 Store 的鸭子替身会走到这里：不崩、不注入、只告警。"""
    cfg = _cfg(tmp_path, kind="agy_cli", c7=True)
    captured = _assemble(monkeypatch, tmp_path, cfg, real_store=False)

    assert v8.v8_enabled(cfg) is True
    assert "hard_facts" not in _context_kwargs(captured)


def test_purified_hard_facts_are_readable_by_the_injected_consumer(monkeypatch, tmp_path):
    cfg = _cfg(tmp_path, kind="agy_cli", c7=True)
    captured = _assemble(monkeypatch, tmp_path, cfg)
    hard_facts = _context_kwargs(captured)["hard_facts"]

    # 提纯侧写入走同一数据库的独立连接（模拟 MemoryPager 的写入路径）。
    with closing(sqlite3.connect(cfg.paths.db_path, isolation_level=None)) as writer_conn:
        writer_conn.row_factory = sqlite3.Row
        writer = HardFactStore(writer_conn)
        soon = writer.upsert(
            kind="日程约定", text="周六上午去体检", target_time=NOW + 30 * HOUR,
            source_msg_ids=[1], now=NOW,
        )
        later = writer.upsert(
            kind="日程约定", text="下个月去复查", target_time=NOW + 20 * DAY,
            source_msg_ids=[2], now=NOW,
        )
        dropped = writer.upsert(
            kind="短期状态", text="今天在出差", source_msg_ids=[3], now=NOW,
        )
        writer.invalidate(dropped.fact_id, now=NOW + HOUR)

    # 出口①：只出 active 且 target_time 落在未来 48 小时窗口内的事实。
    upcoming = hard_facts.upcoming(now=NOW, horizon_hours=48)
    assert [fact.fact_id for fact in upcoming] == [soon.fact_id]
    assert upcoming[0].status == "active"

    # C7c 全文检索：命中有效事实，invalidated 旧记录被屏蔽。
    assert [fact.fact_id for fact in hard_facts.search("体检")] == [soon.fact_id]
    assert hard_facts.search("出差") == []
    assert [fact.fact_id for fact in hard_facts.search("复查")] == [later.fact_id]
    assert later.fact_id not in {fact.fact_id for fact in hard_facts.upcoming(now=NOW)}
