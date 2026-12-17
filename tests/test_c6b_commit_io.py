"""C6b：普通链路提交完成后不得再扫描日志取回复 ID（关闭态零额外 IO 回归）。

回归目标（独立审查 ①）：零防抖 + 始终放行的 gate、无积压、无宿主请求时，甲生成期间提交的
乙会让甲提交后的 ``_record_reply_locked`` 重新读取整份日志（``max_msg_id`` / ``read_all``）。
本文件用哨兵区分「``RawLog.append`` 自身取号所需的必要读取」与「提交完成后的额外扫描」：
前者必须照常放行（否则就是假失败），后者一律记录并抛错。任何额外扫描都会让甲的回复
虽然落盘却跳过 ``on_reply``，因此「恰一次 on_reply」「无异常通知」是硬断言。
"""

import json
import logging
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

from app.mod_host import PENDING_INBOX_KEY
from app.rawlog import RawLogError
from app.session import TurnCoordinator
from tests.test_core import _clock, make_core  # noqa: F401


WAIT = 5
PROACTIVE_IDS_KEY = f"{PENDING_INBOX_KEY}.proactive_ids"
EMPTY_STATES = (None, "", "0")


def _rows(core):
    """直接读文件取行：绝不经过被哨兵接管的 RawLog 读取接口。"""
    text = core.raw_log.path.read_text(encoding="utf-8")
    return [
        (row["msg_id"], row["role"], row["text"])
        for row in map(json.loads, text.splitlines())
    ]


class _ScanSentinel:
    """接管 RawLog 的读取接口，区分 append 内部取号与提交后的额外扫描。"""

    def __init__(self, raw_log, *, failure=None):
        self._raw_log = raw_log
        self._local = threading.local()
        self._lock = threading.Lock()
        self._armed_id = None
        self.armed_ids = []
        self.reply_windows = []
        self.extra = []      # 提交完成后窗口内的额外扫描：必须为空
        self.necessary = []  # append 自身取号所需的读取：必须照常发生
        self._failure = failure or (
            lambda name: AssertionError(f"提交完成后出现多余日志扫描：{name}")
        )

    def record_reply(self, text):
        with self._lock:
            self.reply_windows.append((self._armed_id, text))
            self._armed_id = None

    def install(self, monkeypatch):
        raw_log = self._raw_log
        append, max_msg_id, read_all = raw_log.append, raw_log.max_msg_id, raw_log.read_all

        def guarded_append(*args, **kwargs):
            depth = getattr(self._local, "depth", 0)
            self._local.depth = depth + 1
            try:
                row = append(*args, **kwargs)
            finally:
                self._local.depth = depth
            # commit 和交错提交的 _commit_reply 都经过这里；仅 on_reply 解除监测。
            if row.role == "assistant":
                with self._lock:
                    self._armed_id = row.msg_id
                    self.armed_ids.append(row.msg_id)
            return row

        def guard(name, original):
            def call(*args, **kwargs):
                if getattr(self._local, "depth", 0):
                    # append 内部取号：必要读取，绝不拦截，否则会造成假失败。
                    self.necessary.append(name)
                    return original(*args, **kwargs)
                with self._lock:
                    armed = self._armed_id is not None
                if armed:
                    self.extra.append(name)
                    raise self._failure(name)
                return original(*args, **kwargs)
            return call

        monkeypatch.setattr(raw_log, "append", guarded_append)
        monkeypatch.setattr(raw_log, "max_msg_id", guard("max_msg_id", max_msg_id))
        monkeypatch.setattr(raw_log, "read_all", guard("read_all", read_all))


@contextmanager
def _interleaved(make_core, monkeypatch, *, failure=None):
    """零防抖、始终放行、无积压、无宿主请求；甲生成期间提交乙。"""
    core = make_core(replies=("答甲", "答乙"), clock=_clock)
    sentinel = _ScanSentinel(core.raw_log, failure=failure)
    sentinel.install(monkeypatch)

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    replies, errors, generated = [], [], []
    generate = core.generate

    def guarded_generate(ctx, *, cancel=None):
        generated.append(ctx)
        if len(generated) == 1:
            entered.set()
            if not release.wait(WAIT):
                raise TimeoutError("甲生成未获放行")
        return generate(ctx, cancel=cancel)

    monkeypatch.setattr(core, "generate", guarded_generate)

    def on_reply(text):
        sentinel.record_reply(text)
        replies.append(text)
        if len(replies) == 2:
            finished.set()

    coordinator = TurnCoordinator(
        core, base_window=0, gate=lambda turn: True,
        on_reply=on_reply, on_error=errors.append,
    )
    try:
        yield SimpleNamespace(
            core=core, sentinel=sentinel, coordinator=coordinator, entered=entered,
            release=release, finished=finished, replies=replies, errors=errors,
        )
    finally:
        release.set()
        coordinator.close()


def _drive(scene):
    scene.coordinator.submit("输入甲")
    assert scene.entered.wait(WAIT), "甲未进入生成阶段"
    scene.coordinator.submit("输入乙")
    # 乙已正式落盘且排队，甲仍在生成：零防抖下不得取消甲。
    assert [(role, text) for _, role, text in _rows(scene.core)] == [
        ("user", "输入甲"), ("user", "输入乙"),
    ]
    assert not scene.replies and not scene.errors
    scene.release.set()
    deadline = time.monotonic() + WAIT
    while not scene.finished.is_set() and not scene.errors and time.monotonic() < deadline:
        time.sleep(0.01)


def _assert_closed_state(scene):
    assert scene.coordinator._pending == {}
    assert not scene.coordinator._host_jobs
    assert scene.core.store.get_state(PENDING_INBOX_KEY) in EMPTY_STATES
    assert scene.core.store.get_state(PROACTIVE_IDS_KEY) in EMPTY_STATES


def test_commit_does_not_rescan_log_for_reply_id(make_core, monkeypatch, caplog):
    """甲提交后不得为取回复 ID 再扫描日志；两轮回复按序落盘并各恰一次 on_reply。"""
    with _interleaved(make_core, monkeypatch) as scene:
        with caplog.at_level(logging.WARNING):
            _drive(scene)
        assert scene.finished.is_set(), scene.errors
        _assert_closed_state(scene)

    assert not scene.errors
    assert scene.replies == ["答甲", "答乙"]
    assert _rows(scene.core) == [
        (1, "user", "输入甲"), (2, "user", "输入乙"),
        (3, "assistant", "答甲"), (4, "assistant", "答乙"),
    ]
    assert scene.sentinel.armed_ids == [3, 4]
    assert scene.sentinel.reply_windows == [(3, "答甲"), (4, "答乙")]
    assert scene.sentinel.extra == []
    # append 自身取号未被拦截：四行都拿到了连续 ID。
    assert scene.sentinel.necessary.count("max_msg_id") == 4
    assert scene.core.client.calls == 2
    assert [record for record in caplog.records if record.levelno >= logging.WARNING] == []


def test_post_commit_read_failure_cannot_swallow_reply(make_core, monkeypatch):
    """即便提交后读取日志失败，甲的回复也必须已落盘并恰一次派发，且不产生异常通知。"""
    def failure(name):
        return RawLogError(f"unexpected post-commit scan: {name}")

    with _interleaved(make_core, monkeypatch, failure=failure) as scene:
        _drive(scene)
        assert scene.finished.is_set(), scene.errors
        _assert_closed_state(scene)

    assert not scene.errors
    assert scene.replies == ["答甲", "答乙"]
    assert _rows(scene.core) == [
        (1, "user", "输入甲"), (2, "user", "输入乙"),
        (3, "assistant", "答甲"), (4, "assistant", "答乙"),
    ]
    assert scene.sentinel.armed_ids == [3, 4]
    assert scene.sentinel.reply_windows == [(3, "答甲"), (4, "答乙")]
    assert scene.sentinel.extra == []
    assert scene.sentinel.necessary.count("max_msg_id") == 4
    assert scene.core.client.calls == 2
