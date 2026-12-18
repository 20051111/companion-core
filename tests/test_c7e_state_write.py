"""C7e Stage 1：确定性状态直写入口（``app/deterministic_state.py``）契约测试。

全部离线：``tmp_path`` 内的独立 SQLite、既有 ``system_state(key TEXT PRIMARY KEY,
value TEXT NOT NULL)`` 结构，零真实网络 / LLM / embedding，零触碰真实 ``memory/`` 与
``data/``。钉死本 Stage 的契约：

1. 默认关闭（模块常量 + 配置可选 ``c7e_enabled``）：关闭态不创建数据库、写入返回假值；
2. 物理键 = ``c7e:state:`` + ``json.dumps([namespace, key], ensure_ascii=False,
   separators=(',', ':'))``，不同命名空间 / 含分隔符与引号的键互不冲突；
3. 存储 JSON 含 ``value`` 与 ``expires_at``；有效 JSON 标量与嵌套值可往返；
4. 相同输入重复写成功且记录不变（幂等）；同键覆盖只留一行；
5. 空白键名、不可 JSON 序列化对象、非有限数、非法 ``expires_at`` 一律拒绝且不落行；
6. 数据库不可用时返回 ``False``、不抛异常，日志不含原始业务内容。

本 Stage 不接入主对话与 Mod 生命周期，因此这里不构造宿主，也不读取任何 Mod 语义。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

import app.deterministic_state as deterministic_state
from app.deterministic_state import C7E_ENABLED, DeterministicState, c7e_enabled

NOW = 1765121400
PREFIX = "c7e:state:"
# 凭据哨兵一律运行期拼接，避免字面量落进源码。
_SENTINEL = "".join(("c7e", "-sentinel-", "d41d8cd98f00b204"))


def _config(db_path, *, enabled=True):
    return SimpleNamespace(c7e_enabled=enabled, paths=SimpleNamespace(db_path=db_path))


def _physical_key(namespace, key):
    return PREFIX + json.dumps([namespace, key], ensure_ascii=False, separators=(",", ":"))


def _rows(db_path):
    with closing(sqlite3.connect(db_path)) as conn:
        return conn.execute("SELECT key, value FROM system_state ORDER BY key").fetchall()


def _payload(raw):
    data = json.loads(raw)
    assert isinstance(data, dict)
    return data


@pytest.fixture
def db_path(tmp_path):
    """独立 SQLite，只预置既有 ``system_state`` 结构。"""
    path = tmp_path / "c7e_state.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS system_state ("
            "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.commit()
    return path


@pytest.fixture
def enabled(monkeypatch):
    """把模块级总开关与配置开关同时打开，兼容两种门控实现。"""
    monkeypatch.setattr(deterministic_state, "C7E_ENABLED", True, raising=False)


@pytest.fixture
def state(enabled, db_path):
    return DeterministicState(_config(db_path), clock=lambda: NOW)


# ---------------------------------------------------------------- 默认关闭


def test_module_default_is_off():
    assert not C7E_ENABLED
    assert not c7e_enabled(SimpleNamespace(paths=SimpleNamespace(db_path="unused.db")))
    assert not c7e_enabled(_config("unused.db", enabled=False))


def test_enabled_flag_is_read_from_config(enabled):
    assert c7e_enabled(_config("unused.db"))
    assert not c7e_enabled(_config("unused.db", enabled=False))


def test_missing_config_flag_does_not_create_database(tmp_path):
    path = tmp_path / "default_off.db"
    state = DeterministicState(
        SimpleNamespace(paths=SimpleNamespace(db_path=path)), clock=lambda: NOW
    )
    assert state.write_state("demo", "k", {"v": 1}) is False
    assert not path.exists()


def test_explicitly_disabled_does_not_create_database(enabled, tmp_path):
    path = tmp_path / "explicit_off.db"
    state = DeterministicState(_config(path, enabled=False), clock=lambda: NOW)
    assert state.write_state("demo", "k", {"v": 1}) is False
    assert not path.exists()


# ---------------------------------------------------------------- 往返


@pytest.mark.parametrize(
    "value",
    [
        1,
        -3,
        2.5,
        "文本",
        True,
        False,
        None,
        [],
        {},
        {"a": [1, {"b": "c"}]},
        ["x", 1, None],
    ],
)
def test_valid_values_round_trip(state, db_path, value):
    assert state.write_state("demo", "k", value) is True
    rows = _rows(db_path)
    assert len(rows) == 1
    key, raw = rows[0]
    assert key == _physical_key("demo", "k")
    payload = _payload(raw)
    assert payload["value"] == value
    assert payload["expires_at"] is None


def test_valid_expires_at_is_stored(state, db_path):
    assert state.write_state("demo", "k", {"v": 1}, expires_at=NOW + 60) is True
    rows = _rows(db_path)
    assert len(rows) == 1
    payload = _payload(rows[0][1])
    assert payload["value"] == {"v": 1}
    assert payload["expires_at"] == NOW + 60


# ---------------------------------------------------------------- 幂等 / 覆盖


def test_identical_repeat_is_idempotent(state, db_path):
    assert state.write_state("demo", "k", {"n": 1}, expires_at=NOW + 60) is True
    first = _rows(db_path)
    assert state.write_state("demo", "k", {"n": 1}, expires_at=NOW + 60) is True
    assert _rows(db_path) == first
    assert len(first) == 1
    assert first[0][0].startswith(PREFIX)


def test_same_key_overwrites_in_place(state, db_path):
    assert state.write_state("demo", "k", "v1") is True
    assert state.write_state("demo", "k", "v2", expires_at=NOW + 60) is True
    rows = _rows(db_path)
    assert len(rows) == 1
    key, raw = rows[0]
    assert key == _physical_key("demo", "k")
    payload = _payload(raw)
    assert payload["value"] == "v2"
    assert payload["expires_at"] == NOW + 60


def test_namespaces_and_separator_keys_do_not_collide(state, db_path):
    cases = [
        ("alpha", "beta", 1),
        ("alpha", "beta:gamma", 2),
        ("alpha:beta", "gamma", 3),
        ("alpha", 'beta","gamma', 4),
        ('alpha","beta', "gamma", 5),
        ("alpha", "beta\\gamma", 6),
        ("日程", "状态", 7),
    ]
    assert len({_physical_key(ns, key) for ns, key, _ in cases}) == len(cases)

    for namespace, key, value in cases:
        assert state.write_state(namespace, key, value) is True

    rows = dict(_rows(db_path))
    assert len(rows) == len(cases)
    for namespace, key, value in cases:
        assert _payload(rows[_physical_key(namespace, key)])["value"] == value


# ---------------------------------------------------------------- 拒绝


@pytest.mark.parametrize("key", ["", " ", "   ", "\t", "\n", " \t\n "])
def test_blank_key_is_rejected(state, db_path, key):
    assert state.write_state("demo", key, 1) is False
    assert _rows(db_path) == []


@pytest.mark.parametrize(
    "value",
    [
        object(),
        {1, 2},
        float("nan"),
        float("inf"),
        float("-inf"),
        {"a": [1.0, float("nan")]},
    ],
)
def test_unserializable_or_non_finite_value_is_rejected(state, db_path, value):
    assert state.write_state("demo", "k", value) is False
    assert _rows(db_path) == []


@pytest.mark.parametrize(
    "expires_at", ["soon", [NOW], float("nan"), float("inf"), float("-inf")]
)
def test_invalid_expires_at_is_rejected(state, db_path, expires_at):
    assert state.write_state("demo", "k", {"v": 1}, expires_at=expires_at) is False
    assert _rows(db_path) == []


# ---------------------------------------------------------------- 失败隔离


def test_database_unavailable_returns_false_and_logs_no_business_content(enabled, tmp_path, caplog):
    path = tmp_path / "missing_dir" / "c7e_state.db"  # 父目录不存在：连接必然失败
    state = DeterministicState(_config(path), clock=lambda: NOW)
    caplog.set_level(logging.DEBUG)
    assert state.write_state("demo", _SENTINEL, {"secret": _SENTINEL}) is False
    assert not path.exists()

    assert caplog.records  # 失败必须留下脱敏日志
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert _SENTINEL not in text
