"""C7e Stage 1：通用确定性状态直写与过期清理（默认关闭，零 Mod 语义）。

约定（与实现契约一致）：
- 物理键 = ``c7e:state:`` + ``json.dumps([namespace, key], ensure_ascii=False, separators=(",", ":"))``；
- 值为含 ``value`` 与 ``expires_at`` 的 JSON 对象；
- ``cleanup()`` 判定口径：``expires_at <= now`` 视为已过期（含恰好到期），``None`` 为永久；
- 关闭态不读时钟、不碰数据库；数据库故障返回 ``None`` 且不抛异常。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from app.deterministic_state import DeterministicState


NOW = 1_800_000_000
PREFIX = "c7e:state:"


def physical_key(namespace: str, key: str) -> str:
    return PREFIX + json.dumps([namespace, key], ensure_ascii=False, separators=(",", ":"))


def rows(db_path) -> dict[str, str]:
    with closing(sqlite3.connect(db_path)) as conn:
        return dict(conn.execute("SELECT key, value FROM system_state").fetchall())


@pytest.fixture
def db_path(tmp_path):
    """调用方自建最小库：只有 system_state KV，无任何业务语义。"""
    path = tmp_path / "state.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE system_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.commit()
    conn.close()
    return path


def build(db_path, *, enabled: bool = True, now: int = NOW) -> DeterministicState:
    config = SimpleNamespace(c7e_enabled=enabled, paths=SimpleNamespace(db_path=db_path))
    return DeterministicState(config, clock=lambda: now)


def payload(raw: str) -> dict:
    decoded = json.loads(raw)
    assert isinstance(decoded, dict)
    return decoded


def test_physical_key_and_value_shape(db_path):
    state = build(db_path)
    value = {"阶段": "收尾", "计数": 3}
    assert state.write_state("示例命名空间", "当前标记", value)
    assert state.write_state("demo", "flag", ["a", 1, None], expires_at=NOW + 60)

    stored = rows(db_path)
    assert set(stored) == {physical_key("示例命名空间", "当前标记"), physical_key("demo", "flag")}
    # ensure_ascii=False：中文命名空间/键名在物理键里保持可读。
    assert "示例命名空间" in physical_key("示例命名空间", "当前标记")

    first = payload(stored[physical_key("示例命名空间", "当前标记")])
    assert first["value"] == value and first["expires_at"] is None
    second = payload(stored[physical_key("demo", "flag")])
    assert second["value"] == ["a", 1, None] and second["expires_at"] == NOW + 60


def test_cleanup_removes_expired_and_exactly_due_only(db_path):
    state = build(db_path)
    assert state.write_state("ns", "expired", 1, expires_at=NOW - 1)
    assert state.write_state("ns", "due", 2, expires_at=NOW)
    assert state.write_state("ns", "fresh", 3, expires_at=NOW + 3600)
    assert state.write_state("ns", "permanent", 4)

    assert state.cleanup() == 2
    assert set(rows(db_path)) == {physical_key("ns", "fresh"), physical_key("ns", "permanent")}
    assert payload(rows(db_path)[physical_key("ns", "fresh")])["value"] == 3


def test_cleanup_uses_injected_clock(db_path):
    state = build(db_path)
    assert state.write_state("ns", "later", 1, expires_at=NOW + 10)
    assert state.cleanup() == 0

    later = build(db_path, now=NOW + 10)
    assert later.cleanup() == 1
    assert rows(db_path) == {}


def test_overwrite_is_idempotent_and_keeps_the_latest_value(db_path):
    state = build(db_path)
    assert state.write_state("ns", "k", {"v": 1}, expires_at=NOW - 1)
    assert state.write_state("ns", "k", {"v": 2}, expires_at=NOW + 60)
    # 幂等：同键重复写同一份内容不新增行。
    assert state.write_state("ns", "k", {"v": 2}, expires_at=NOW + 60)

    stored = rows(db_path)
    assert set(stored) == {physical_key("ns", "k")}
    assert payload(stored[physical_key("ns", "k")]) == {"value": {"v": 2}, "expires_at": NOW + 60}
    # 覆盖成有效值后不得被清理误删。
    assert state.cleanup() == 0
    assert set(rows(db_path)) == {physical_key("ns", "k")}

    # 覆盖成永久值同样保留。
    assert state.write_state("ns", "k", {"v": 3})
    assert state.cleanup() == 0
    assert payload(rows(db_path)[physical_key("ns", "k")])["value"] == {"v": 3}


def test_namespaces_with_same_key_are_independent(db_path):
    state = build(db_path)
    assert state.write_state("alpha", "same", "A", expires_at=NOW - 5)
    assert state.write_state("beta", "same", "B", expires_at=NOW + 5)

    assert state.cleanup() == 1
    stored = rows(db_path)
    assert set(stored) == {physical_key("beta", "same")}
    assert payload(stored[physical_key("beta", "same")])["value"] == "B"


def test_repeated_cleanup_returns_zero_and_keeps_unrelated_keys(db_path):
    conn = sqlite3.connect(db_path)
    conn.executemany(
        "INSERT INTO system_state (key, value) VALUES (?, ?)",
        [("active_cursor_id", "42"), ("pending_inbox", "7"), ("profile_settlement_last_day", "2026-12-19")],
    )
    conn.commit()
    conn.close()

    state = build(db_path)
    assert state.write_state("ns", "gone", 1, expires_at=NOW - 1)
    assert state.cleanup() == 1
    assert state.cleanup() == 0

    assert rows(db_path) == {
        "active_cursor_id": "42",
        "pending_inbox": "7",
        "profile_settlement_last_day": "2026-12-19",
    }


def test_cleanup_on_empty_store_returns_zero(db_path):
    assert build(db_path).cleanup() == 0


@pytest.mark.parametrize("config_extra", [{}, {"c7e_enabled": False}])
def test_disabled_never_reads_clock_or_database(tmp_path, config_extra):
    db = tmp_path / "never.db"

    def unexpected_clock():
        pytest.fail("disabled state must not read the clock")

    config = SimpleNamespace(paths=SimpleNamespace(db_path=db), **config_extra)
    state = DeterministicState(config, clock=unexpected_clock)

    assert not state.write_state("ns", "k", 1)
    assert state.cleanup() == 0
    assert not db.exists()


def test_database_failure_returns_none_without_raising(tmp_path, caplog):
    broken = tmp_path / "not_a_db"
    broken.mkdir()
    state = build(broken)

    with caplog.at_level(logging.WARNING):
        assert not state.write_state("ns", "k", "值")
        assert state.cleanup() is None
    assert caplog.records  # 失败留痕，但不抛异常


def test_unserializable_value_is_rejected_without_writing(db_path, caplog):
    state = build(db_path)
    with caplog.at_level(logging.WARNING):
        assert not state.write_state("ns", "k", {"不可序列化"})

    assert rows(db_path) == {}
    assert state.cleanup() == 0
