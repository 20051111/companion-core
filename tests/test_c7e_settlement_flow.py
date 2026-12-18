"""C7e 后台日结：真实 SQLite 状态、画像队列及写前 Git 核验串联。"""

from threading import current_thread
from types import SimpleNamespace

import pytest

from app.async_worker import AsyncWorker
from app.daily_settlement import DailySettlement
from app.deterministic_state import DeterministicState
from tests.test_c7e_state_cleanup import physical_key, rows
from tests.test_profile_settlement import ADD, ORIGINAL, env


@pytest.fixture
def flow(env, tmp_path):
    cfg = SimpleNamespace(
        c7e_enabled=True, c7_enabled=False, timezone="Asia/Shanghai",
        purify_backend=SimpleNamespace(kind="agy_cli"),
        paths=SimpleNamespace(memory_dir=env.user.parent, db_path=tmp_path / "queue.db"),
    )
    clock = env.clock.now.timestamp
    worker = AsyncWorker(SimpleNamespace(config=cfg))
    backups = []

    def commit_memory():
        # 用独立连接观察清理是否已在备份前提交，不跨线程使用队列连接。
        backups.append((current_thread(), rows(cfg.paths.db_path)))
        worker._commit_memory()

    service = DailySettlement(cfg, commit_memory=commit_memory, clock=clock)
    try:
        yield service, DeterministicState(cfg, clock=clock), cfg.paths.db_path, backups
    finally:
        assert service.close(timeout=5)


def test_background_cleanup_then_profile_backup_write_and_ack(env, flow):
    service, state, db_path, backups = flow
    now = env.clock.now.timestamp()
    assert state.write_state("alpha", "flag", 1, expires_at=now - 1)
    assert state.write_state("beta", "flag", 2, expires_at=now + 60)
    expired = physical_key("alpha", "flag")
    live = physical_key("beta", "flag")
    before = rows(db_path)
    assert expired in before
    env.enqueue(ADD)

    assert service.request_settlement()
    assert service.wait(timeout=5)
    thread, at_backup = backups[0]
    assert thread is not current_thread()
    for snapshot in (at_backup, rows(db_path)):
        assert expired not in snapshot
        assert snapshot[live] == before[live]
    assert env.git.head == ORIGINAL
    assert env.user.read_bytes() == ORIGINAL + f"- {ADD.entry}\n".encode()
    assert env.queue.pending() == []
    assert not service.request_settlement()


def test_failed_backup_preserves_batch_and_allows_same_window_retry(env, flow):
    service, _, _, _ = flow
    env.enqueue(ADD)
    pending = env.queue.pending()
    assert [row.delta for row in pending] == [ADD]
    env.git.head = b"older revision"
    env.git.fail_commit = True

    assert service.request_settlement()
    assert service.wait(timeout=5)
    assert env.git.staged == ORIGINAL
    assert env.git.head == b"older revision"
    assert env.user.read_bytes() == ORIGINAL
    assert env.queue.pending() == pending

    env.git.fail_commit = False
    assert service.request_settlement()
    assert service.wait(timeout=5)
    assert env.git.head == ORIGINAL
    assert env.user.read_bytes() == ORIGINAL + f"- {ADD.entry}\n".encode()
    assert env.queue.pending() == []
    assert not service.request_settlement()
