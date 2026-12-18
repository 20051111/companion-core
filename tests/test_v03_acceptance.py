"""v0.3 收口验收（B2 / B3 / B4）：tmp_path + Fake，零真实网络 / LLM / embedding。

本文件只做「可复现验证」，不改动任何生产代码：

* B2 —— 一份只含 v0.2 字段的 config.yaml 能被 v0.3 的 ``load_config`` 直接加载，
  且与全量 v0.3 模板在同一固定时钟 + Fake 客户端下跑同一条主链路，
  replies / system_instruction / raw_logs 追加字节序列三者逐字节一致。
* B3 —— 关闭态（media.enabled=false 等全部新开关默认关）零行为变更：
  不读媒体文件、不发额外模型请求、不起额外线程，主链路输出与基线逐字节一致。
* B4 —— 数据双向兼容：v0.3 能读 v0.2 形态的 raw_logs.jsonl / episodic.db（只加列），
  「只读旧字段」的最小 legacy 读取器也能读 v0.3 写出的数据且老字段零丢失，
  memory/media/* 只新增文件、不改动既有文件。

所有数据都在 pytest ``tmp_path`` 内构造，绝不读写仓库真实的 memory/ 与 data/。
"""

from __future__ import annotations

import base64
import builtins
import io
import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import core as core_module
from app.config import Config, load_config
from app.context_builder import ContextBuilder
from app.core import CompanionCore
from app.embedder import FakeEmbedder
from app.llm import FakeClient
from app.media import MediaLibrary
from app.memory_pager import MemoryPager
from app.prompts import PURIFY_INSTRUCTION
from app.rawlog import RawLog
from app.retrieval import Retriever
from app.store import Store

_CLOCK = 1765121400
_QUERY = "今天晚饭吃什么"


def _now() -> int:
    return _CLOCK


# --------------------------------------------------------------------------------------
# 只含 v0.2 字段的配置（无 media / main_chat_input / main_chat_thinking_effort /
# output / fallback / async_worker / mod_host / session_digest / mod_backend /
# main_chat_web_search* / logging.turn_diagnostics / logging.reasoning_debug 等 v0.3 新叶）
# --------------------------------------------------------------------------------------
_V02_YAML = """\
paths:
  memory_dir: memory
  db_path: data/episodic.db
api_keys:
  gemini: ""
  glm: ""
  minimax: ""
endpoints:
  gemini: ""
  glm: ""
  minimax: ""
models:
  main_chat: ""
  fast_worker_a: ""
  fast_worker_a_effort: high
  fast_worker_b: ""
  main_chat_protocol: google
  disable_thinking_kwargs: true
  embedding: Qwen/Qwen3-Embedding-0.6B
window:
  hard_limit_tokens: 35000
  evict_target_tokens: 15000
  token_estimator: tiktoken
  tiktoken_encoding: cl100k_base
  archive_backups: 5
retrieval:
  noise_gate_max_len: 4
  sim_threshold: 0.58
  top_k_recent: 3
  top_k_far: 2
  anchor_threshold: 0.62
  recall_anchor_sim_threshold: 0.45
  recall_anchor_top_k: 8
  event_neighbor_window_seconds: 1800
  event_neighbor_max: 2
  event_neighbor_min_cosine: 0.35
  glossary_top_k: 2
  glossary_fts_enabled: true
  glossary_fts_min_cosine: 0.30
  recency_half_life_days: 30
  access_count_boost: 0.2
  weight_sim: 0.65
  weight_recency: 0.20
  weight_importance: 0.15
  anchor_phrases:
    recall:
      - 上次那事怎么样了
      - 记得我之前提过吗
      - 之前说的那个
    decision:
      - 拿不准怎么选
      - 很纠结要不要做
      - 不知道该选哪个
pager:
  boundary_buffer_turns: 5
  boundary_gap_cap_seconds: 1800
  dedup_threshold: 0.88
  glossary_upsert_threshold: 0.88
  glossary_upsert_cross_term_threshold: 0.95
  purify_max_retries: 1
  categories: [fact, principle, lesson]
purify_backend:
  kind: agy_cli
  command: agy
  workdir: data/agy_workdir
  timeout_seconds: 330
  print_timeout: "5m"
  max_attempts: 3
  backoff_seconds: [5, 20]
logging:
  level: INFO
  format: "%(asctime)s %(levelname)s %(name)s %(message)s"
  file: ""
timezone: Asia/Shanghai
qq:
  enabled: false
  admin_user_ids: []
  allow_private: true
  allow_group_ids: []
  debounce_window: 2.0
  onebot_ws_url: "ws://127.0.0.1:3001"
  onebot_access_token: ""
  reply_delay_base: 0.6
  reply_delay_per_char: 0.04
  reply_delay_max: 4.0
"""

# v0.3 引入的新叶子：本文件构造的 v0.2 配置里一个都不许出现。
_V03_ONLY_LEAVES = (
    "main_chat_input",
    "main_chat_thinking_effort",
    "main_chat_web_search",
    "main_chat_web_search_form",
    "turn_diagnostics",
    "reasoning_debug",
    "output",
    "fallback",
    "async_worker",
    "mod_host",
    "session_digest",
    "mod_backend",
    "media",
    "c7_enabled",
    "c7e_enabled",
)


def _write_profiles(memory_dir: Path) -> None:
    memory_dir.mkdir(parents=True, exist_ok=True)
    (memory_dir / "SOUL.md").write_text("静态角色", encoding="utf-8")
    (memory_dir / "USER.md").write_text("静态档案", encoding="utf-8")


@contextmanager
def _assembled(root: Path, yaml_text: str | None, *, replies=("好的|||我在",), seed: bool = True):
    """按生产接线组装一个离线 core；``yaml_text=None`` 时加载仓库的 v0.3 模板。"""
    root.mkdir(parents=True, exist_ok=True)
    if yaml_text is None:
        cfg = load_config(Path(__file__).resolve().parent.parent / "config.example.yaml", repo_root=root)
    else:
        config_path = root / "config.yaml"
        config_path.write_text(yaml_text, encoding="utf-8")
        cfg = load_config(config_path, repo_root=root)

    memory_dir = Path(cfg.paths.memory_dir)
    _write_profiles(memory_dir)
    raw_log = RawLog(memory_dir / "raw_logs.jsonl", clock=_now)
    store = Store(cfg.paths.db_path, categories=cfg.pager.categories, clock=_now)
    try:
        embedder = FakeEmbedder(8)
        client = FakeClient(replies)
        purify_client = FakeClient(("[]",))
        if seed:
            store.insert("用户喜欢在睡前阅读", embedder.embed([_QUERY])[0])
        retriever = Retriever(store=store, embedder=embedder, retrieval_cfg=cfg.retrieval, clock=_now)
        context_builder = ContextBuilder(
            raw_log=raw_log, store=store, retriever=retriever, memory_dir=memory_dir,
            timezone_name=cfg.timezone, clock=_now,
            turn_diagnostics=cfg.logging.turn_diagnostics,
            # 与 app/cli_chat.py 的生产接线同口径。
            bubble_contract=cfg.models.main_chat_thinking_effort != "none",
            media_placeholder=cfg.media.enabled and cfg.media.inbound_enabled,
        )
        pager = MemoryPager(
            raw_log=raw_log, store=store, embedder=embedder, client=purify_client,
            config=cfg, clock=_now, purify_instruction=PURIFY_INSTRUCTION,
        )
        core = CompanionCore(
            config=cfg, raw_log=raw_log, store=store, retriever=retriever,
            context_builder=context_builder, client=client, pager=pager,
            purify_client=purify_client, clock=_now,
        )
        yield SimpleNamespace(
            core=core, cfg=cfg, raw_log=raw_log, store=store, client=client,
            purify_client=purify_client, memory_dir=memory_dir,
        )
    finally:
        store.close()


def _rawlog_bytes(raw_log: RawLog) -> bytes:
    path = Path(raw_log.path)
    return path.read_bytes() if path.exists() else b""


def _system_instruction(rig) -> str:
    return rig.client.call_log[-1][0]


@contextmanager
def _media_open_counter(monkeypatch):
    """记录所有经 builtins/io 打开的路径，用于断言「零媒体文件读取」。"""
    opened: list[str] = []
    real_open = builtins.open

    def counting_open(file, *args, **kwargs):
        try:
            opened.append(str(file))
        except Exception:  # pragma: no cover - 防御性，路径对象理论上都能 str()
            pass
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)
    monkeypatch.setattr(io, "open", counting_open)
    yield opened


# ======================================================================================
# B2：v0.2 的 config.yaml 直接拿到 v0.3 上跑，主链路输出逐字节一致
# ======================================================================================


def test_b2_v02_only_yaml_really_has_no_v03_leaves():
    for leaf in _V03_ONLY_LEAVES:
        assert leaf not in _V02_YAML, leaf


def test_b2_v02_only_config_loads_with_v03_defaults(tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(_V02_YAML, encoding="utf-8")
    cfg = load_config(config_path, repo_root=tmp_path)
    assert isinstance(cfg, Config)

    # 新开关一律默认关闭 / 默认保持现状。
    assert cfg.media.enabled is False
    assert cfg.fallback.enabled is False
    assert cfg.async_worker.enabled is False
    assert cfg.mod_host.enabled is False
    assert cfg.c7_enabled is False and cfg.c7e_enabled is False
    assert cfg.models.main_chat_web_search is False
    assert cfg.output.strip_bubbles is False
    assert cfg.output.collapse_inner_newlines is False
    assert cfg.output.drop_lone_pipes is False
    assert cfg.output.drop_cjk_inner_spaces is False
    assert cfg.output.drop_trailing_reminder is False
    assert cfg.output.strip_rich_media is False
    assert cfg.logging.turn_diagnostics is False
    assert cfg.logging.reasoning_debug is False
    # 带默认值的字段：缺字段也能跑。
    assert cfg.models.main_chat_thinking_effort == "low"
    assert cfg.models.main_chat_input == ("image", "audio")
    assert cfg.session_digest.enabled is True


def test_b2_v02_config_equals_v03_template(tmp_path):
    """v0.2 配置经 v0.3 默认值补全后，与全量 v0.3 模板逐叶相等。

    两个配置用同一个 ``repo_root`` 加载，路径类叶子（paths / purify_backend.workdir /
    mod_host.config_dir / mod_host.data_dir）解析结果一致，可以直接整体比较。
    """
    v02_path = tmp_path / "v02.yaml"
    v02_path.write_text(_V02_YAML, encoding="utf-8")
    cfg_v02 = load_config(v02_path, repo_root=tmp_path)
    cfg_v03 = load_config(
        Path(__file__).resolve().parent.parent / "config.example.yaml", repo_root=tmp_path
    )
    assert cfg_v02 == cfg_v03


def test_b2_module_level_handle_turn_is_byte_identical(tmp_path):
    with _assembled(tmp_path / "v02", _V02_YAML) as v02, _assembled(tmp_path / "v03", None) as v03:
        try:
            core_module.configure(v02.core)
            replies_v02 = core_module.handle_turn(_QUERY)
            core_module.configure(v03.core)
            replies_v03 = core_module.handle_turn(_QUERY)
        finally:
            core_module.configure(None)

        assert replies_v02 == replies_v03 == ["好的", "我在"]
        assert [b.encode("utf-8") for b in replies_v02] == [b.encode("utf-8") for b in replies_v03]
        assert _system_instruction(v02).encode("utf-8") == _system_instruction(v03).encode("utf-8")
        assert _rawlog_bytes(v02.raw_log) == _rawlog_bytes(v03.raw_log)
        assert len(v02.client.call_log) == len(v03.client.call_log) == 1
        assert v02.client.call_log == v03.client.call_log
        assert v02.purify_client.calls == v03.purify_client.calls == 0


def test_b2_core_handle_turn_is_byte_identical(tmp_path):
    with _assembled(tmp_path / "v02", _V02_YAML) as v02, _assembled(tmp_path / "v03", None) as v03:
        assert v02.core.handle_turn(_QUERY) == v03.core.handle_turn(_QUERY) == ["好的", "我在"]
        assert _system_instruction(v02).encode("utf-8") == _system_instruction(v03).encode("utf-8")
        assert _rawlog_bytes(v02.raw_log) == _rawlog_bytes(v03.raw_log)
        assert v02.client.call_log == v03.client.call_log


# ======================================================================================
# B3：关闭态零行为变更
# ======================================================================================


def test_b3_closed_state_reads_no_media_and_starts_no_thread(tmp_path, monkeypatch):
    with _assembled(tmp_path / "v02", _V02_YAML) as v02, _assembled(tmp_path / "v03", None) as v03:
        assert v03.cfg.media.enabled is False
        assert v03.core.media_library is None
        # 造一个媒体文件：关闭态下它必须一个字节都没被读过。
        media_dir = v03.memory_dir / "media"
        media_dir.mkdir(parents=True, exist_ok=True)
        media_file = media_dir / "sentinel.png"
        media_file.write_bytes(b"\x89PNG-sentinel")
        before_bytes = media_file.read_bytes()

        threads_before = sorted(thread.name for thread in threading.enumerate())
        # 直接拦截启动和联网入口，短命线程及被业务层捕获的连接尝试也不能漏过。
        with (
            _media_open_counter(monkeypatch) as opened,
            patch.object(threading.Thread, "start", side_effect=AssertionError("启动线程")) as start,
            patch("socket.getaddrinfo", side_effect=AssertionError("解析地址")) as resolve,
            patch("socket.socket.connect", side_effect=AssertionError("网络连接")) as connect,
            patch("socket.socket.connect_ex", side_effect=AssertionError("网络连接")) as connect_ex,
        ):
            assert v02.core.handle_turn(_QUERY) == v03.core.handle_turn(_QUERY)
            start.assert_not_called()
            resolve.assert_not_called()
            connect.assert_not_called()
            connect_ex.assert_not_called()
        threads_after = sorted(thread.name for thread in threading.enumerate())

        media_prefix = str(media_dir)
        assert [p for p in opened if media_prefix in p] == []
        assert media_file.read_bytes() == before_bytes
        # 不发额外模型请求：主模型各 1 次，提纯 0 次。
        assert v03.client.calls == v02.client.calls == 1
        assert v03.client.rich_calls == []
        assert v03.purify_client.calls == v02.purify_client.calls == 0
        # 不起额外线程。
        assert threads_after == threads_before
        # 主链路输出 / system_instruction / raw_logs 追加序列与基线逐字节一致。
        assert _system_instruction(v02).encode("utf-8") == _system_instruction(v03).encode("utf-8")
        assert _rawlog_bytes(v02.raw_log) == _rawlog_bytes(v03.raw_log)
        assert [row["media_refs"] for row in _read_jsonl(v03.raw_log)] == [[], []]


def _read_jsonl(raw_log: RawLog) -> list[dict]:
    text = Path(raw_log.path).read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()]


# ======================================================================================
# B4：数据双向兼容
# ======================================================================================

_LEGACY_COLUMNS = (
    "id", "fact_text", "category", "importance", "created_at", "last_accessed", "access_count",
)
_V02_MEMORIES_DDL = """
CREATE TABLE system_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE memories (
    id TEXT PRIMARY KEY,
    fact_text TEXT NOT NULL,
    embedding BLOB NOT NULL,
    category TEXT DEFAULT 'fact',
    importance INTEGER DEFAULT 3,
    created_at INTEGER NOT NULL,
    last_accessed INTEGER NOT NULL,
    access_count INTEGER DEFAULT 0
);
"""


def _legacy_read_rawlog(path: Path) -> list[dict]:
    """只读旧字段的最小 legacy 读取器：忽略任何未知键。"""
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        rows.append({key: record[key] for key in ("msg_id", "ts", "role", "text", "media_refs")})
    return rows


def _legacy_read_db(path: Path) -> list[dict]:
    """只读旧列的最小 legacy 读取器：SELECT 里没有任何 v0.3 新列。"""
    conn = sqlite3.connect(Path(path))
    try:
        rows = conn.execute(
            f"SELECT {', '.join(_LEGACY_COLUMNS)} FROM memories ORDER BY created_at, id"
        ).fetchall()
    finally:
        conn.close()
    return [dict(zip(_LEGACY_COLUMNS, row)) for row in rows]


def _write_v02_data(root: Path) -> tuple[Path, Path, bytes]:
    """造一份纯 v0.2 形态的数据（老 raw_logs 行 + 缺新列的 memories 表）。"""
    memory_dir = root / "memory"
    memory_dir.mkdir(parents=True, exist_ok=True)
    raw_path = memory_dir / "raw_logs.jsonl"
    old_rows = [
        {"msg_id": 1, "ts": _CLOCK - 60, "role": "user", "text": "老用户行", "media_refs": []},
        {"msg_id": 2, "ts": _CLOCK - 30, "role": "assistant", "text": "老助手行", "media_refs": []},
    ]
    raw_bytes = "".join(
        json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in old_rows
    ).encode("utf-8")
    raw_path.write_bytes(raw_bytes)

    db_path = root / "data" / "episodic.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(_V02_MEMORIES_DDL)
        conn.execute(
            "INSERT INTO memories (id, fact_text, embedding, category, importance, created_at, "
            "last_accessed, access_count) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("legacy-1", "老记忆", FakeEmbedder(8).embed(["老记忆"])[0].tobytes(),
             "fact", 4, _CLOCK - 120, _CLOCK - 120, 2),
        )
        conn.commit()
    finally:
        conn.close()
    return raw_path, db_path, raw_bytes


def test_b4_v03_reads_v02_data_without_loss(tmp_path):
    raw_path, db_path, old_bytes = _write_v02_data(tmp_path)

    raw_log = RawLog(raw_path, clock=_now)
    rows = raw_log.read_all()
    assert [(row.msg_id, row.role, row.text, row.media_refs) for row in rows] == [
        (1, "user", "老用户行", ()), (2, "assistant", "老助手行", ()),
    ]
    appended = raw_log.append("user", "v0.3 新行")
    assert appended.msg_id == 3
    # 只追加，老行字节零改动。
    assert raw_path.read_bytes().startswith(old_bytes)
    assert [row.msg_id for row in raw_log.read_all()] == [1, 2, 3]

    store = Store(db_path, categories=("fact", "principle", "lesson"), clock=_now)
    try:
        memories = store.all_memories()
        assert len(memories) == 1
        legacy = memories[0]
        assert (legacy.id, legacy.fact_text, legacy.category, legacy.importance) == (
            "legacy-1", "老记忆", "fact", 4,
        )
        assert (legacy.created_at, legacy.last_accessed, legacy.access_count) == (
            _CLOCK - 120, _CLOCK - 120, 2,
        )
        # 只加列：老行拿到 v0.3 的列默认值。
        assert legacy.channel == "event"
        assert legacy.aliases == "[]"
        assert legacy.term is None and legacy.chunk_id is None and legacy.ts is None
        assert legacy.archived_at is None and legacy.archive_reason is None
        # 老库可继续写。
        store.insert("v0.3 新记忆", FakeEmbedder(8).embed(["v0.3 新记忆"])[0])
        assert store.count() == 2
    finally:
        store.close()


def test_b4_legacy_reader_reads_v03_output(tmp_path):
    root = tmp_path / "v03"
    with _assembled(root, None) as rig:
        # v0.3 形态的既有媒体文件：后续只允许新增，不允许改动。
        media_dir = rig.memory_dir / "media"
        media_dir.mkdir(parents=True, exist_ok=True)
        existing = media_dir / "old.png"
        existing.write_bytes(b"old-media-bytes")
        before = {p.name: p.read_bytes() for p in media_dir.iterdir()}

        assert rig.core.handle_turn(_QUERY) == ["好的", "我在"]
        rig.store.insert(
            "v0.3 glossary 记忆", FakeEmbedder(8).embed(["v0.3 glossary 记忆"])[0],
            channel="glossary", term="词条", aliases='["别名"]',
        )

        raw_rows = _legacy_read_rawlog(rig.raw_log.path)
        assert [(row["msg_id"], row["role"], row["text"], row["media_refs"]) for row in raw_rows] == [
            (1, "user", _QUERY, []), (2, "assistant", "好的|||我在", []),
        ]
        assert [row.msg_id for row in rig.raw_log.read_all()] == [1, 2]

        legacy_rows = _legacy_read_db(rig.store.path)
        assert len(legacy_rows) == 2
        by_text = {row["fact_text"]: row for row in legacy_rows}
        assert set(by_text) == {"用户喜欢在睡前阅读", "v0.3 glossary 记忆"}
        for row in legacy_rows:
            assert row["category"] in ("fact", "principle", "lesson")
            assert isinstance(row["importance"], int)
            assert row["created_at"] == _CLOCK and row["last_accessed"] == _CLOCK

        after = {p.name: p.read_bytes() for p in media_dir.iterdir()}
        # 只新增文件，不改动既有文件。
        for name, payload in before.items():
            assert after[name] == payload
        assert set(after) >= set(before)


def test_b4_legacy_reader_keeps_old_values_after_v03_migration(tmp_path):
    raw_path, db_path, old_bytes = _write_v02_data(tmp_path)
    old_rows = _legacy_read_rawlog(raw_path)
    media_dir = raw_path.parent / "media"
    media_dir.mkdir()
    existing = media_dir / "old.png"
    existing.write_bytes(b"old-media-bytes")

    # 通过生产媒体库落盘一张 1×1 PNG，日志只追加其本地相对路径。
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    record = MediaLibrary(raw_path.parent, clock=_now).import_bytes(png)
    RawLog(raw_path, clock=_now).append("user", "新图片", media_refs=[record.path])
    assert raw_path.read_bytes().startswith(old_bytes)
    rows = _legacy_read_rawlog(raw_path)
    assert rows == old_rows + [
        {"msg_id": 3, "ts": _CLOCK, "role": "user", "text": "新图片", "media_refs": [record.path]},
    ]
    new_media = raw_path.parent / rows[-1]["media_refs"][0]
    assert new_media.is_relative_to(media_dir)
    assert new_media.read_bytes() == png
    assert existing.read_bytes() == b"old-media-bytes"

    before = {row["id"]: row for row in _legacy_read_db(db_path)}
    assert "legacy-1" in before

    store = Store(db_path, categories=("fact", "principle", "lesson"), clock=_now)
    try:
        store.insert("v0.3 新记忆", FakeEmbedder(8).embed(["v0.3 新记忆"])[0])
    finally:
        store.close()

    after = {row["id"]: row for row in _legacy_read_db(db_path)}
    assert after["legacy-1"] == before["legacy-1"]
    assert len(after) == 2
    assert {row["fact_text"] for row in after.values()} == {"老记忆", "v0.3 新记忆"}
    assert RawLog(raw_path, clock=_now).read_all()[0].text == "老用户行"
