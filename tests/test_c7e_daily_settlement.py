"""C7e Stage 2：通用异步日结服务（``app/daily_settlement.py``）契约测试。

全部离线：``tmp_path`` 内的独立 SQLite、注入的假时钟与假画像结算，零真实网络 /
LLM / embedding，零触碰真实 ``memory/`` 与 ``data/``。钉死本 Stage 的契约：

1. 默认关闭 / 关闭服务后零调度（不创建线程、不碰数据库）；
2. ``request_settlement()`` 只调度，不在调用线程执行清理、结算或 Git；
3. 同一自然日窗口并发与完成后都去重，跨自然日可再次执行；
4. 后台顺序固定：先 ``DeterministicState.cleanup()``，再画像结算；
5. ``updated`` / ``unchanged`` / ``empty`` / ``already_settled`` 视为成功；
   其余状态或任何异常释放窗口允许重试，且日志脱敏；
6. 内核不识别任何调用方语义：模块源码中不得出现业务状态名或事件名。
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import app.daily_settlement as daily_settlement
import app.deterministic_state as deterministic_state
from app import profile_settlement
from app.daily_settlement import DailySettlement
from app.deterministic_state import DeterministicState

TZ = "Asia/Shanghai"
DAY1 = datetime(2026, 12, 19, 12, 0, tzinfo=ZoneInfo(TZ)).timestamp()
DAY2 = DAY1 + 86400
THREAD_NAME = "c7e-daily-settlement"
# 凭据哨兵一律运行期拼接，避免字面量落进源码。
_SENTINEL = "".join(("c7e", "-sentinel-", "d41d8cd98f00b204"))


class Clock:
    def __init__(self, now: float = DAY1):
        self.now = now

    def __call__(self) -> float:
        return self.now


class Recorder:
    """假画像结算：记录调用、透传参数，可选阻塞与抛错。"""

    def __init__(self, result=SimpleNamespace(status="updated"), *, gate=None, error=None):
        self.result = result
        self.gate = gate
        self.error = error
        self.calls = []
        self.kwargs = None
        self.started = threading.Event()
        self.finished = threading.Event()

    def __call__(self, config, *, commit_memory, clock):
        self.calls.append(config)
        self.kwargs = {"commit_memory": commit_memory, "clock": clock}
        self.started.set()
        if self.gate is not None:
            self.gate.wait(10)
        self.finished.set()
        if self.error is not None:
            raise self.error
        return self.result


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "daily_settlement.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS system_state ("
            "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.commit()
    return path


@pytest.fixture
def config(db_path):
    return SimpleNamespace(
        c7e_enabled=True,
        timezone=TZ,
        paths=SimpleNamespace(db_path=db_path),
    )


@pytest.fixture
def install(monkeypatch):
    def _install(recorder):
        monkeypatch.setattr(
            profile_settlement, "settle_requested_profiles", recorder, raising=False
        )
        return recorder

    return _install


@pytest.fixture
def commit_calls():
    calls = []
    return calls, (lambda: calls.append("commit"))


def _threads():
    return [t for t in threading.enumerate() if t.name == THREAD_NAME]


def _service(config, clock, commit_memory):
    return DailySettlement(config, commit_memory=commit_memory, clock=clock)


# ---------------------------------------------------------------- 关闭态


def test_module_default_is_off(monkeypatch):
    monkeypatch.setattr(deterministic_state, "C7E_ENABLED", False, raising=False)
    service = DailySettlement(
        SimpleNamespace(paths=SimpleNamespace(db_path="unused.db")),
        commit_memory=lambda: None,
        clock=Clock(),
    )
    assert service.request_settlement() is False


def test_disabled_request_creates_no_thread_and_no_database(tmp_path, install, commit_calls):
    recorder = install(Recorder())
    _, commit = commit_calls
    db = tmp_path / "never.db"
    config = SimpleNamespace(
        c7e_enabled=False, timezone=TZ, paths=SimpleNamespace(db_path=db)
    )
    service = _service(config, Clock(), commit)

    assert service.request_settlement() is False
    assert service.wait(1) is True
    assert recorder.calls == []
    assert _threads() == []
    assert not db.exists()


def test_closed_service_rejects_new_requests(config, install, commit_calls):
    recorder = install(Recorder())
    _, commit = commit_calls
    service = _service(config, Clock(), commit)

    assert service.close(1) is True
    assert service.request_settlement() is False
    assert recorder.calls == []


# ---------------------------------------------------------------- 不阻塞主链路


def test_request_does_not_block_caller(config, install, commit_calls):
    gate = threading.Event()
    recorder = install(Recorder(gate=gate))
    _, commit = commit_calls
    service = _service(config, Clock(), commit)

    assert service.request_settlement() is True
    # 调用线程已返回，后台任务仍被闸门挡住：清理/结算/Git 都不在同步钩子内。
    assert not recorder.finished.is_set()
    assert not service.wait(0.05)

    gate.set()
    assert service.wait(10) is True
    assert recorder.finished.is_set()
    assert len(recorder.calls) == 1


def test_wait_reports_timeout_while_running(config, install, commit_calls):
    gate = threading.Event()
    install(Recorder(gate=gate))
    _, commit = commit_calls
    service = _service(config, Clock(), commit)

    assert service.request_settlement() is True
    assert service.wait(0.01) is False
    gate.set()
    assert service.wait(10) is True


# ---------------------------------------------------------------- 顺序


def test_cleanup_runs_before_settlement(config, monkeypatch, commit_calls):
    order = []
    _, commit = commit_calls

    class RecordingState:
        def __init__(self, cfg, *, clock=time.time):
            self._clock = clock

        def cleanup(self):
            order.append("cleanup")
            return 0

    def fake_settle(cfg, *, commit_memory, clock):
        order.append("settle")
        assert cfg is config
        return SimpleNamespace(status="updated")

    monkeypatch.setattr(daily_settlement, "DeterministicState", RecordingState)
    monkeypatch.setattr(
        profile_settlement, "settle_requested_profiles", fake_settle, raising=False
    )
    service = _service(config, Clock(), commit)

    assert service.request_settlement() is True
    assert service.wait(10) is True
    assert order == ["cleanup", "settle"]


def test_expired_state_is_cleaned_before_settlement(config, db_path, install, commit_calls):
    recorder = install(Recorder())
    _, commit = commit_calls
    clock = Clock()
    state = DeterministicState(config, clock=clock)
    assert state.write_state("ns", "expired", 1, expires_at=DAY1 - 1)
    assert state.write_state("ns", "fresh", 2, expires_at=DAY1 + 3600)

    service = DailySettlement(config, commit_memory=commit, clock=clock)
    assert service.request_settlement() is True
    assert service.wait(10) is True

    with closing(sqlite3.connect(db_path)) as conn:
        keys = [row[0] for row in conn.execute("SELECT key FROM system_state")]
    assert len(keys) == 1 and keys[0].startswith("c7e:state:")
    assert len(recorder.calls) == 1


def test_commit_memory_and_clock_are_passed_through(config, install, commit_calls):
    recorder = install(Recorder())
    calls, commit = commit_calls
    clock = Clock()
    service = _service(config, clock, commit)

    assert service.request_settlement() is True
    assert service.wait(10) is True
    assert recorder.kwargs["commit_memory"] is commit
    assert recorder.kwargs["clock"] is clock
    assert calls == []  # 写前 Git 由结算侧负责，本模块不自行提交


# ---------------------------------------------------------------- 去重


def test_concurrent_requests_are_deduped_to_one_run(config, install, commit_calls):
    gate = threading.Event()
    recorder = install(Recorder(gate=gate))
    _, commit = commit_calls
    service = _service(config, Clock(), commit)

    barrier = threading.Barrier(8)
    results = []
    lock = threading.Lock()

    def request():
        barrier.wait(10)
        accepted = service.request_settlement()
        with lock:
            results.append(accepted)

    workers = [threading.Thread(target=request) for _ in range(8)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(10)

    assert results.count(True) == 1
    assert len(results) == 8
    # 在途期间同窗口再次请求一律拒绝。
    assert service.request_settlement() is False

    gate.set()
    assert service.wait(10) is True
    assert len(recorder.calls) == 1


def test_same_window_after_completion_is_deduped(config, install, commit_calls):
    recorder = install(Recorder())
    _, commit = commit_calls
    service = _service(config, Clock(), commit)

    assert service.request_settlement() is True
    assert service.wait(10) is True
    assert service.request_settlement() is False
    assert service.wait(10) is True
    assert len(recorder.calls) == 1


def test_next_natural_day_runs_again(config, install, commit_calls):
    recorder = install(Recorder())
    _, commit = commit_calls
    clock = Clock()
    service = _service(config, clock, commit)

    assert service.request_settlement() is True
    assert service.wait(10) is True
    assert service.request_settlement() is False

    clock.now = DAY2
    assert service.request_settlement() is True
    assert service.wait(10) is True
    assert len(recorder.calls) == 2


def test_window_follows_configured_timezone(db_path, install, commit_calls):
    recorder = install(Recorder())
    _, commit = commit_calls
    # 同一瞬间：不同时区可能落在不同自然日，两个服务各执行一次。
    instant = datetime(2026, 12, 19, 20, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    kiritimati = SimpleNamespace(
        c7e_enabled=True,
        timezone="Pacific/Kiritimati",
        paths=SimpleNamespace(db_path=db_path),
    )
    utc = SimpleNamespace(
        c7e_enabled=True, timezone="UTC", paths=SimpleNamespace(db_path=db_path)
    )

    first = _service(kiritimati, Clock(instant), commit)
    second = _service(utc, Clock(instant), commit)
    assert first.request_settlement() is True
    assert second.request_settlement() is True
    assert first.wait(10) and second.wait(10)
    assert len(recorder.calls) == 2


# ---------------------------------------------------------------- 成功 / 失败


@pytest.mark.parametrize("status", ["updated", "unchanged", "empty", "already_settled"])
def test_success_statuses_close_the_window(config, install, commit_calls, status):
    install(Recorder(SimpleNamespace(status=status)))
    _, commit = commit_calls
    service = _service(config, Clock(), commit)

    assert service.request_settlement() is True
    assert service.wait(10) is True
    assert service.request_settlement() is False


def test_plain_string_status_is_accepted(config, install, commit_calls):
    install(Recorder("updated"))
    _, commit = commit_calls
    service = _service(config, Clock(), commit)

    assert service.request_settlement() is True
    assert service.wait(10) is True
    assert service.request_settlement() is False


def test_failed_status_releases_window_for_retry(config, install, commit_calls):
    recorder = install(Recorder(SimpleNamespace(status="database_failed")))
    _, commit = commit_calls
    service = _service(config, Clock(), commit)

    assert service.request_settlement() is True
    assert service.wait(10) is True
    # 明确失败：窗口释放，同一自然日可重试。
    assert service.request_settlement() is True
    assert service.wait(10) is True
    assert len(recorder.calls) == 2


def test_background_exception_is_isolated_and_log_desensitized(
    config, install, commit_calls, caplog
):
    recorder = install(Recorder(error=RuntimeError(_SENTINEL)))
    _, commit = commit_calls
    service = _service(config, Clock(), commit)

    with caplog.at_level(logging.WARNING):
        assert service.request_settlement() is True
        assert service.wait(10) is True

    assert recorder.finished.is_set()
    assert caplog.records
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert _SENTINEL not in text
    # 异常同样释放窗口。
    assert service.request_settlement() is True
    assert service.wait(10) is True


def test_missing_profile_hook_fails_gracefully(config, monkeypatch, commit_calls):
    monkeypatch.delattr(profile_settlement, "settle_requested_profiles", raising=False)
    _, commit = commit_calls
    service = _service(config, Clock(), commit)

    assert service.request_settlement() is True
    assert service.wait(10) is True
    # 能力缺失不抛异常、不锁定窗口。
    assert service.request_settlement() is True
    assert service.wait(10) is True


def test_invalid_timezone_returns_false_without_thread(config, install, commit_calls):
    recorder = install(Recorder())
    _, commit = commit_calls
    config.timezone = "Not/AZone"
    service = _service(config, Clock(), commit)

    assert service.request_settlement() is False
    assert service.wait(1) is True
    assert recorder.calls == []
    assert _threads() == []


def test_broken_clock_returns_false_without_thread(config, install, commit_calls):
    recorder = install(Recorder())
    _, commit = commit_calls

    def broken_clock():
        raise RuntimeError(_SENTINEL)

    service = _service(config, broken_clock, commit)
    assert service.request_settlement() is False
    assert service.wait(1) is True
    assert recorder.calls == []
    assert _threads() == []


# ---------------------------------------------------------------- 零语义


def test_module_carries_no_caller_semantics():
    source = Path(daily_settlement.__file__).read_text(encoding="utf-8").lower()
    for word in ("mood", "sleep", "情绪", "睡眠", "on_entering", "on_woke_up", "winding_down"):
        assert word not in source


def test_module_defaults_to_disabled():
    assert deterministic_state.C7E_ENABLED is False
    assert deterministic_state.c7e_enabled(SimpleNamespace()) is False


# ---------------------------------------------------------------- 清理失败与重试


def test_cleanup_failure_aborts_settlement_and_allows_same_day_retry(
    config, monkeypatch, commit_calls
):
    """清理返回 None：本次日结终止，不结算画像、不关闭当日窗口，可再次请求。"""
    order = []
    results = [None, 0]
    commits, commit = commit_calls

    class ScriptedState:
        def __init__(self, cfg, *, clock=time.time):
            self._clock = clock

        def cleanup(self):
            order.append("cleanup")
            return results.pop(0) if results else 0

    def fake_settle(cfg, *, commit_memory, clock):
        order.append("settle")
        assert cfg is config
        return SimpleNamespace(status="updated")

    monkeypatch.setattr(daily_settlement, "DeterministicState", ScriptedState)
    monkeypatch.setattr(
        profile_settlement, "settle_requested_profiles", fake_settle, raising=False
    )
    service = _service(config, Clock(), commit)

    # 第一次：清理失败 → 终止，不调用画像结算。
    assert service.request_settlement() is True
    assert service.wait(10) is True
    assert order == ["cleanup"]
    assert commits == []

    # 窗口未关闭：同一自然日可重新请求；第二次清理返回 0 → 正常结算。
    assert service.request_settlement() is True
    assert service.wait(10) is True
    assert order == ["cleanup", "cleanup", "settle"]

    # 成功结算后同窗口去重，不再重复执行。
    assert service.request_settlement() is False
    assert service.wait(10) is True
    assert order == ["cleanup", "cleanup", "settle"]


def test_cleanup_returning_zero_still_settles(config, install, commit_calls):
    """清理返回零条（无过期状态）不算失败：照常执行画像结算并关闭窗口。"""
    recorder = install(Recorder(SimpleNamespace(status="updated")))
    _, commit = commit_calls
    clock = Clock()
    state = DeterministicState(config, clock=clock)
    assert state.cleanup() == 0

    service = _service(config, clock, commit)
    assert service.request_settlement() is True
    assert service.wait(10) is True

    assert len(recorder.calls) == 1
    assert service.request_settlement() is False
