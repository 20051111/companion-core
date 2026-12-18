"""显式日结与自动轮询共享队列、写前备份和本地自然日标记。"""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.async_worker import AsyncWorker
from app.profile_settlement import SettlementResult, settle_profiles, settle_requested_profiles
from tests.test_profile_settlement import ADD, ORIGINAL, OTHER, env


def test_requested_defaults_off_even_when_polling_enabled():
    def unexpected():
        pytest.fail("disabled request invoked callback")

    cfg = SimpleNamespace(c7_enabled=True, purify_backend=SimpleNamespace(kind="agy_cli"))
    assert settle_requested_profiles(cfg, commit_memory=unexpected, clock=unexpected).status == "disabled"


@pytest.fixture
def requested(env):
    cfg = SimpleNamespace(
        c7e_enabled=True, c7_enabled=False, purify_backend=SimpleNamespace(kind="agy_cli"),
        timezone="Asia/Shanghai",
        paths=SimpleNamespace(memory_dir=env.user.parent, db_path=env.user.parent.parent / "queue.db"),
    )
    worker = AsyncWorker(SimpleNamespace(config=cfg))

    def run(entry=settle_requested_profiles):
        return entry(cfg, commit_memory=worker._commit_memory, clock=env.clock.now.timestamp)

    return run


def test_request_outside_window_without_v8_and_shared_local_day(env, requested):
    env.clock.now -= timedelta(hours=2)  # 本地 01:00，UTC 仍为前一天。
    env.enqueue(ADD)
    assert requested(settle_profiles).status == "disabled"
    assert env.poll().status == "outside_window"
    assert requested() == SettlementResult("updated", 1, 1)
    assert env.git.head == ORIGINAL
    assert ADD.entry.encode() in env.user.read_bytes()
    assert env.queue.pending() == []

    env.enqueue(OTHER, source=2)
    env.clock.now += timedelta(hours=2)
    assert env.poll().status == "already_settled"
    assert [row.delta for row in env.queue.pending()] == [OTHER]
    env.clock.now += timedelta(days=1)
    assert env.poll() == SettlementResult("updated", 1, 1)
    env.clock.now += timedelta(hours=9)
    assert requested().status == "already_settled"


def test_unconfirmed_commit_keeps_file_and_queue_for_retry(env, requested):
    env.enqueue(ADD)
    pending = env.queue.pending()
    env.git.head = b"older revision"
    env.git.fail_commit = True
    assert requested() == SettlementResult("backup_failed", 1, 0)
    assert env.git.staged == ORIGINAL
    assert env.user.read_bytes() == ORIGINAL
    assert env.queue.pending() == pending
    env.git.fail_commit = False
    assert requested() == SettlementResult("updated", 1, 1)
    assert env.git.head == ORIGINAL
    assert env.queue.pending() == []
