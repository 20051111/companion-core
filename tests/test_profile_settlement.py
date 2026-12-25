"""C7b 日结：真实队列、写入器与 Worker 提交回调，时钟和 Git 离线替身。"""

import hashlib
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.async_worker import AsyncWorker
from app.profile_queue import ProfileQueue
from app.profile_settlement import SettlementResult, settle_profiles
from app.profile_writer import ProfileDelta
from app.store import Store


ADD = ProfileDelta("Current_Context", "add", "准备搬家")
OTHER = ProfileDelta("Hard_Constraints", "add", "不吃辣")
ORIGINAL = "[Current_Context]\n- 在杭州\n".encode()


class FakeGit:
    """暂存区成功不代表 HEAD 已更新。"""

    def __init__(self, user):
        self.user = user
        self.head = None
        self.staged = None
        self.fail_commit = False
        self.commands = []

    def run(self, argv, *, cwd, check, **kwargs):
        assert cwd == self.user.parent.resolve()
        assert argv[:3] == ["git", f"--git-dir={cwd / '.git'}", f"--work-tree={cwd}"]
        assert check
        cmd = argv[3]
        self.commands.append(cmd)
        out = b""
        if cmd == "status":
            if self.head != self.user.read_bytes():
                out = b" M USER.md\n"
        elif cmd == "add":
            self.staged = self.user.read_bytes()
        elif cmd == "commit":
            if self.fail_commit:
                raise subprocess.CalledProcessError(1, argv)
            self.head = self.staged
        elif cmd == "rev-parse":
            assert argv[4:] == ["--verify", "HEAD:USER.md"]
            if self.head is None:
                raise subprocess.CalledProcessError(128, argv)
            out = hashlib.sha256(self.head).hexdigest().encode()
        elif cmd == "hash-object":
            assert argv[4:] == ["--path=USER.md", "--stdin"]
            out = hashlib.sha256(kwargs["input"]).hexdigest().encode()
        else:
            pytest.fail(f"unexpected Git command: {cmd}")
        return subprocess.CompletedProcess(argv, 0, stdout=out)


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "memory"
    (root / ".git").mkdir(parents=True)
    user = root / "USER.md"
    user.write_bytes(ORIGINAL)
    cfg = SimpleNamespace(
        c7_enabled=True, purify_backend=SimpleNamespace(kind="agy_cli"), timezone="Asia/Shanghai",
        paths=SimpleNamespace(memory_dir=root, db_path=tmp_path / "queue.db"),
    )
    git = FakeGit(user)
    monkeypatch.setattr(subprocess, "run", git.run)
    clock = SimpleNamespace(now=datetime(2026, 12, 19, 3, tzinfo=ZoneInfo(cfg.timezone)))

    def poll():
        # 每次都新建 worker 和日结连接，避免进程内标志掩盖持久化问题。
        worker = AsyncWorker(SimpleNamespace(config=cfg))
        return settle_profiles(cfg, commit_memory=worker._commit_memory, clock=clock.now.timestamp)

    with Store(cfg.paths.db_path, categories=["event"]) as store:
        queue = ProfileQueue(store._require_open())

        def enqueue(*items, source=1):
            with queue.conn:
                queue.enqueue(items, source_msg_ids=[source], created_at=int(clock.now.timestamp()))

        yield SimpleNamespace(user=user, git=git, clock=clock, poll=poll, enqueue=enqueue, queue=queue)


def test_default_skips_and_both_backends_reach_the_window_check(tmp_path):
    def unexpected():
        pytest.fail("disabled settlement invoked callback")

    cfg = SimpleNamespace(
        purify_backend=SimpleNamespace(kind="agy_cli"),
        paths=SimpleNamespace(memory_dir=tmp_path, db_path=tmp_path / "queue.db"),
        timezone="Asia/Shanghai",
    )
    # c7 关闭：两条后端都在读时钟之前短路。
    assert settle_profiles(cfg, commit_memory=unexpected, clock=unexpected).status == "disabled"
    cfg.purify_backend.kind = "openai"
    assert settle_profiles(cfg, commit_memory=unexpected, clock=unexpected).status == "disabled"
    # c7 开启：agy 与 API 通道等价，都会走到时段判断（epoch 0 在上海是 08:00，窗口外）。
    cfg.c7_enabled = True
    assert settle_profiles(cfg, commit_memory=unexpected, clock=lambda: 0.0).status == "outside_window"
    cfg.purify_backend.kind = "agy_cli"
    assert settle_profiles(cfg, commit_memory=unexpected, clock=lambda: 0.0).status == "outside_window"
    assert not cfg.paths.db_path.exists()


def test_local_window_persistent_daily_limit_and_next_day(env):
    env.enqueue(ADD, OTHER)
    env.clock.now -= timedelta(seconds=1)
    assert env.poll().status == "outside_window"
    assert env.git.commands == []
    env.clock.now += timedelta(seconds=1)
    assert env.poll() == SettlementResult("updated", 2, 2)
    assert env.git.head == ORIGINAL
    assert env.queue.pending() == []
    first = env.user.read_bytes()
    assert ADD.entry.encode() in first and OTHER.entry.encode() in first

    update = ProfileDelta("Current_Context", "update", "搬家完成", previous=ADD.entry)
    env.enqueue(update, source=2)
    assert env.poll().status == "already_settled"
    assert env.user.read_bytes() == first
    assert [r.delta for r in env.queue.pending()] == [update]
    env.clock.now += timedelta(days=1, hours=2)
    assert env.poll().status == "outside_window"
    env.clock.now -= timedelta(minutes=1)
    assert env.poll() == SettlementResult("updated", 1, 1)
    assert env.git.head == first
    assert update.entry.encode() in env.user.read_bytes()
    assert ADD.entry.encode() not in env.user.read_bytes()
    assert env.queue.pending() == []


def test_only_acknowledges_the_snapshot_taken_before_backup(env, monkeypatch):
    env.enqueue(ADD)
    commit = AsyncWorker._commit_memory

    def enqueue_during_backup(worker):
        env.enqueue(OTHER, source=2)
        commit(worker)

    monkeypatch.setattr(AsyncWorker, "_commit_memory", enqueue_during_backup)
    assert env.poll() == SettlementResult("updated", 1, 1)
    assert [r.delta for r in env.queue.pending()] == [OTHER]
    assert OTHER.entry.encode() not in env.user.read_bytes()


def test_empty_poll_does_not_consume_day_but_idempotent_batch_does(env):
    assert env.poll().status == "empty"
    env.enqueue(ProfileDelta("Current_Context", "add", "在杭州"))
    assert env.poll() == SettlementResult("unchanged", 1, 1)
    assert env.queue.pending() == []
    assert env.user.read_bytes() == ORIGINAL
    env.enqueue(ADD, source=2)
    assert env.poll().status == "already_settled"
    assert env.git.commands == []


def test_conflict_folds_tolerantly_without_poison_pill_deadlock(env):
    env.enqueue(ADD, ProfileDelta("Current_Context", "remove", "不存在"))
    assert env.poll() == SettlementResult("updated", 2, 2)
    assert env.queue.pending() == []
    assert env.git.head == ORIGINAL
    assert ADD.entry.encode() in env.user.read_bytes()
    assert env.git.commands.count("commit") == 1


@pytest.mark.parametrize("head", [None, b"previous revision"])
def test_swallowed_commit_failure_requires_matching_head_and_can_retry(env, head):
    env.enqueue(ADD)
    env.git.head = head
    env.git.fail_commit = True
    assert env.poll() == SettlementResult("backup_failed", 1, 0)
    assert env.git.staged == ORIGINAL and env.git.head == head
    assert env.user.read_bytes() == ORIGINAL
    assert [r.delta for r in env.queue.pending()] == [ADD]
    env.git.fail_commit = False
    assert env.poll() == SettlementResult("updated", 1, 1)
    assert env.git.head == ORIGINAL
    assert env.queue.pending() == []


def test_missing_independent_repository_blocks_write(env):
    env.enqueue(ADD)
    (env.user.parent / ".git").rmdir()
    assert env.poll().status == "backup_failed"
    assert env.git.commands == []
    assert env.user.read_bytes() == ORIGINAL
    assert [r.delta for r in env.queue.pending()] == [ADD]


def test_write_failure_retries_with_already_protected_head(env, monkeypatch):
    env.enqueue(ADD)

    def refuse_replace(self, target):
        raise PermissionError("USER.md busy")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", refuse_replace)
        assert env.poll() == SettlementResult("write_failed", 1, 0)
    assert env.git.head == env.user.read_bytes() == ORIGINAL
    assert [r.delta for r in env.queue.pending()] == [ADD]
    env.git.commands.clear()
    assert env.poll() == SettlementResult("updated", 1, 1)
    assert "status" in env.git.commands and "commit" not in env.git.commands
    assert env.queue.pending() == []
