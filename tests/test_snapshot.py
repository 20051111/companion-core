import hashlib
import json
import logging
import shutil
import sqlite3
import subprocess
import threading
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from app import cli_chat
from app.adapters.qq_gateway import QQGateway
from app.config import load_config
from app.rawlog import RawLog
from app.snapshot import SnapshotConfig, SnapshotError, SnapshotService, _SECRET, load_snapshot_config
from app.store import Store
from tests.test_cli_input import terminal  # noqa: F401
from tests.test_core import make_core  # noqa: F401
from tests.test_qq_gateway import FakeWS, _event, _receive, _replies, _wait_for
from tests.test_qq_gateway import make_core as make_qq_core  # noqa: F401

_NOW = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
_TOKEN = "ghp_FAKE_TOKEN_FOR_TEST"
_MEDIA = "memory/media/2026-01-01/abc.jpg"
_CONFIG = SnapshotConfig("https://example.invalid/test/snapshots.git", "main")


def _put(root, name, content):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
    return path


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def fake_repo(tmp_path):
    root = tmp_path / "src"
    for name, content in {
        "memory/SOUL.md": "人设\r\n保留原始换行\r\n",
        "memory/USER.md": "画像",
        "memory/session_summaries.jsonl": '{"text":"session"}\n',
        "memory/archive/1700000000.json": "{}",
        "memory/archive/raw_logs.1700000000.jsonl": "not included",
        "memory/config.yaml.bak-m4": "sk-FAKE_BACKUP",
        "memory/raw_logs.test1.bak.jsonl": "not included",
        _MEDIA: b"fake image bytes",
        "config/mods/a.yaml": "mode: example\n",
        "modsdata/a/状态.json": "{}",
        "data/qq_bot.out.log": "not included",
        "config.yaml": "sk-FAKE_ROOT",
    }.items():
        _put(root, name, content)
    raw = RawLog(root / "memory" / "raw_logs.jsonl", clock=lambda: 1767225600)
    raw.append("user", "first", [_MEDIA])
    raw.append("assistant", "second")
    raw.append("user", "third", [_MEDIA.removeprefix("memory/")])
    with Store(root / "data" / "episodic.db", categories=("fact", "lesson")) as store:
        vector = np.ones(4, dtype=np.float32) / 2
        store.insert("sample 1", vector)
        store.insert("sample 2", vector, category="lesson")
        store.set_active_cursor(2)
        assert (root / "data" / "episodic.db-wal").stat().st_size > 0
        assert (root / "data" / "episodic.db-shm").exists()
        yield SimpleNamespace(root=root, raw=raw, store=store)


class FakeGit:
    def __init__(self, *, failure=None, before_push=None):
        self.calls = []
        self.failure = failure
        self.before_push = before_push
        self.askpass = []

    @property
    def commands(self):
        return [args[3] for args, _ in self.calls]

    def __call__(self, args, **kwargs):
        assert args[1:3] == ["-c", "credential.helper="]
        assert kwargs["timeout"] == 120 and kwargs["encoding"] == "utf-8"
        self.calls.append((args, kwargs))
        command = args[3]
        if command == "push":
            script = Path(kwargs["env"]["GIT_ASKPASS"])
            self.askpass.append((script, script.read_bytes()))
            if self.before_push:
                self.before_push()
        if self.failure and command == self.failure[0]:
            return subprocess.CompletedProcess(args, 128, "", self.failure[1])
        if command == "clone":
            (Path(args[-1]) / ".git").mkdir(parents=True)
        stdout = ""
        if command == "rev-parse":
            stdout = "abc1234\n" if "--short" in args else "abc1234" + "1" * 33 + "\n"
        elif command == "status":
            stdout = "?? file.txt\n"
        return subprocess.CompletedProcess(args, 0, stdout, "")


def _service(root, git, *, at=_NOW, config=_CONFIG, **kwargs):
    return SnapshotService(root, config=config, clock=lambda: at, subprocess_runner=git, **kwargs)


def _snapshot(root, at=_NOW):
    return root / "data" / "snapshot-repo" / "snapshots" / at.strftime("%Y%m%d-%H%M%S")


def _read_sources(repo):
    files = [p for p in (repo.root / "memory").rglob("*") if p.is_file()] + [repo.store.path]
    states = {}
    for path in files:
        contents = path.read_bytes()
        states[path.relative_to(repo.root)] = (contents, hashlib.sha256(contents).hexdigest())
    return states


@pytest.mark.parametrize("dry", [True, False])
def test_whitelist_read_only_and_wal_backup(fake_repo, monkeypatch, dry):
    for name in ("copy", "copyfile", "copy2"):
        monkeypatch.setattr(shutil, name, lambda *args, **kwargs: pytest.fail("do not copy a WAL database"))
    root = fake_repo.root
    connect = sqlite3.connect
    connections = []

    def observed_connect(path, *args, **kwargs):
        connections.append((path, kwargs))
        return connect(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", observed_connect)
    if not dry:
        _put(root, "data/snapshot_token.txt", _TOKEN)
    before = _read_sources(fake_repo)
    data_files = set((root / "data").iterdir())
    git = FakeGit()
    result = _service(root, git).run_sync(dry)
    assert result.startswith("dry-run 完成：" if dry else "已推送 abc1234"), result
    assert connections[0] == (fake_repo.store.path.as_uri() + "?mode=ro", {"uri": True})
    assert _read_sources(fake_repo) == before
    assert len(fake_repo.raw.read_all()) == 3
    assert set((root / "data").iterdir()) - data_files == {root / "data" / "snapshot-repo"}
    snapshot = _snapshot(root)
    assert {f.relative_to(snapshot).as_posix() for f in snapshot.rglob("*") if f.is_file()} == {
        "persona/SOUL.md", "persona/USER.md", "logs/raw_logs.jsonl", "logs/session_summaries.jsonl",
        "archive/1700000000.json", "db/episodic.sqlite", "manifest.json", "media-manifest.json",
        "config/mods/a.yaml", "modsdata/a/状态.json",
    }
    with closing(sqlite3.connect(snapshot / "db" / "episodic.sqlite")) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT count(*) FROM memories").fetchone() == (fake_repo.store.count(),)
    if dry:
        assert git.commands == ["rev-parse", "status"]
    else:
        assert git.commands.index("add") < git.commands.index("commit") < git.commands.index("push")


@pytest.mark.parametrize("secret,file", [
    ("sk-abc123", "config/mods/a.yaml"), ("AIzaSyA1b2C3", "modsdata/a/状态.json"),
    ("Bearer xyz", "memory/SOUL.md"), (_TOKEN, "config/mods/a.yaml"),
    ("base64,AAAA", "modsdata/a/状态.json"), ("api_key: 0123456789abcdef0123456789abcdef01234567", "memory/USER.md"),
    ("token=0123456789abcdef0123456789abcdef", "memory/archive/1700000000.json"),
])
@pytest.mark.parametrize("dry", [True, False])
def test_secret_stops_export_without_manifest_or_git(fake_repo, secret, file, dry, caplog):
    _put(fake_repo.root, file, f"value: {secret}\n")
    git = FakeGit()
    reply = _service(fake_repo.root, git).run_sync(dry)
    rel = file.removeprefix("memory/") if file.startswith("memory/archive/") else file.replace("memory/", "persona/")
    assert reply == f"密钥扫描命中：{rel}"
    assert secret not in reply and secret not in caplog.text
    assert git.calls == []
    assert not (_snapshot(fake_repo.root) / "manifest.json").exists()


@pytest.mark.parametrize("text", [
    "6bdad77bf4ee425480da682e535948f9",          # UUID inserted_id
    '"sha256": "' + "ab" * 32 + '"',          # media sha256
    "ab" * 32 + " " + "cd" * 32,               # bare digests side by side
])
def test_ids_and_digests_are_not_secrets(text):
    assert not _SECRET.search(text)


@pytest.mark.parametrize("text", [
    'api_key: "0123456789abcdef0123456789abcdef"',
    "token=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123",
    "SECRET = abcdefghijklmnopqrstuvwx1234",
])
def test_credential_shaped_long_values_are_secrets(text):
    assert _SECRET.search(text)


@pytest.mark.parametrize("file,mode,message", [
    ("config/mods/a.png", "binary", "扩展名不允许"),
    ("modsdata/a/big.bin", "big", "体积超限"),
    ("config/mods/a.yaml", "binary", "无法按 UTF-8 读取"),
])
def test_size_extension_and_encoding_stop_export(fake_repo, file, mode, message):
    path = _put(fake_repo.root, file, b"\xff")
    if mode == "big":
        with path.open("r+b") as handle:
            handle.truncate(20 * 1024 * 1024 + 1)
    git = FakeGit()
    reply = _service(fake_repo.root, git).run_sync(False)
    assert reply == f"{message}：{file}"
    assert not {"commit", "push"}.intersection(git.commands)
    assert not (_snapshot(fake_repo.root) / "manifest.json").exists()


def test_manifest_metadata_exclusions_hashes_and_media(fake_repo, example_yaml_path, monkeypatch):
    root = fake_repo.root
    cfg = load_config(example_yaml_path, repo_root=root)
    cfg = replace(cfg, api_keys=replace(cfg.api_keys, gemini="FAKE_PRIVATE_API_KEY"),
                  endpoints=replace(cfg.endpoints, gemini="https://not-for-manifest.invalid/"))
    _put(root, "data/snapshot.json", json.dumps({"repo": _CONFIG.repo, "branch": "main", "token_path": "unused.txt"}))
    _put(root, "config/mods/a.yaml", 'snapshot_exclude: ["modsdata/a/cache", "config/cache.yaml"]\n')
    _put(root, "modsdata/a/cache/large.bin", "ignored")
    _put(root, "modsdata/a/cache-other.txt", "not ignored")
    _put(root, "config/cache.yaml", "also ignored")
    git = FakeGit()
    monkeypatch.setattr("app.snapshot.subprocess.run", git)
    service = cli_chat.build_snapshot_service(SimpleNamespace(config=cfg, store=fake_repo.store), root)
    monkeypatch.setattr(service, "_clock", lambda: _NOW)
    fake_repo.store.set_active_cursor(3)  # Metadata is read at export, not at startup.
    offset_now = _NOW.astimezone(ZoneInfo(cfg.timezone))
    reply = service.run_sync(True)
    assert reply.startswith("dry-run 完成："), reply
    snapshot = _snapshot(root, offset_now)
    manifest_path = snapshot / "manifest.json"
    manifest = _read_json(manifest_path)
    assert set(manifest) == {
        "snapshot_id", "created_at", "timezone", "code_commit", "code_dirty", "models", "window",
        "purify_instruction_sha", "active_cursor_id", "retrieval", "qq", "raw_logs", "memories",
        "files", "media", "excluded", "secrets_scan",
    }
    assert manifest["snapshot_id"] == snapshot.name
    assert manifest["created_at"] == offset_now.isoformat() and manifest["timezone"] == cfg.timezone
    assert manifest["code_commit"].startswith("abc1234") and manifest["code_dirty"] is True
    assert manifest["models"] == {key: getattr(cfg.models, key) for key in ("main_chat", "fast_worker_a", "fast_worker_b", "embedding")}
    assert manifest["window"]["hard_limit_tokens"] == cfg.window.hard_limit_tokens
    assert manifest["active_cursor_id"] == 3
    assert manifest["retrieval"]["sim_threshold"] == cfg.retrieval.sim_threshold
    assert manifest["qq"] == {"enabled": cfg.qq.enabled}
    assert manifest["purify_instruction_sha"] == hashlib.sha256(cli_chat.PURIFY_INSTRUCTION.encode()).hexdigest()[:12]
    assert manifest["memories"] == {"count": 2, "channels": {"fact": 1, "lesson": 1}}
    assert manifest["raw_logs"] == {"lines": 3, "first_msg_id": 1, "last_msg_id": 3,
                                   "sha256": hashlib.sha256(fake_repo.raw.path.read_bytes()).hexdigest()}
    assert manifest["excluded"] == [{"path": name, "reason": "snapshot_exclude"} for name in
                                    ("config/cache.yaml", "modsdata/a/cache/large.bin")]
    assert manifest["media"] == {"count": 1, "includes_original": False, "refs": [_MEDIA]}
    media = _read_json(snapshot / "media-manifest.json")[0]
    assert media["path"] == _MEDIA and media["msg_id"] == 1 and media["ts"] == 1767225600
    assert [ref["msg_id"] for ref in media["references"]] == [1, 3]
    assert media["sha256"] == hashlib.sha256((root / _MEDIA).read_bytes()).hexdigest()
    assert media["bytes"] == (root / _MEDIA).stat().st_size
    assert manifest["secrets_scan"] == {"clean": True, "patterns": 8}
    assert "FAKE_PRIVATE_API_KEY" not in manifest_path.read_text(encoding="utf-8")
    assert "not-for-manifest.invalid" not in manifest_path.read_text(encoding="utf-8")
    paths = {item["path"] for item in manifest["files"]}
    assert "manifest.json" not in paths and "modsdata/a/cache-other.txt" in paths
    for item in manifest["files"]:
        data = (snapshot / item["path"]).read_bytes()
        assert item == {"path": item["path"], "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    assert hashlib.sha256(manifest_path.read_bytes()).hexdigest()[:8] in reply


def test_config_missing_invalid_and_token_not_read_in_dry_run(fake_repo, monkeypatch):
    root = fake_repo.root
    config_file = root / "data" / "snapshot.json"
    assert load_snapshot_config(config_file) is None
    assert _service(root, FakeGit(), config=None).run_sync(True) == "未配置：缺少 data/snapshot.json"
    for invalid in ([], {"repo": 42}, {"repo": _CONFIG.repo, "branch": "main", "token_path": "t", "keep_db": True},
                    {"repo": f"https://x-access-token:{_TOKEN}@example.invalid/repo", "branch": "main", "token_path": "t"}):
        _put(root, "data/snapshot.json", json.dumps(invalid))
        with pytest.raises(SnapshotError, match="格式无效") as error:
            load_snapshot_config(config_file)
        assert error.value.category == "未配置" and _TOKEN not in str(error.value)
    _put(root, "data/snapshot.json", json.dumps({"repo": _CONFIG.repo, "branch": "main", "token_path": "sub/tok.txt"}))
    loaded = load_snapshot_config(config_file)
    assert loaded == replace(_CONFIG, token_path=root / "data" / "sub" / "tok.txt")
    real_open = Path.open

    def no_token_open(path, *args, **kwargs):
        assert path != loaded.token_path, "dry-run inspected credentials"
        return real_open(path, *args, **kwargs)

    git = FakeGit()
    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", no_token_open)
        assert _service(root, git, config=loaded).run_sync(True).startswith("dry-run 完成：")
    at = _NOW + timedelta(seconds=1)
    assert _service(root, git, config=loaded, at=at).run_sync(False) == "未配置：缺少 data/snapshot_token.txt"
    assert (_snapshot(root, at) / "manifest.json").exists()
    assert set(git.commands) == {"rev-parse", "status"}


@pytest.mark.parametrize("stderr,category", [
    ("Could not resolve host", "网络不可达"), ("Connection refused", "网络不可达"),
    ("Authentication failed", "凭据被拒"), ("The requested URL returned error: 403", "凭据被拒"),
    ("repository 'something' not found", "仓库不存在"), ("GH006: protected branch", "分支保护"),
    ("[rejected] (non-fast-forward)", "分支保护"), ("[rejected] (fetch first)", "分支保护"),
    ("mysterious failure", "快照推送失败（git 退出码 128）"),
])
def test_push_failures_keep_local_export_and_remove_credentials(fake_repo, stderr, category, caplog):
    root = fake_repo.root
    _put(root, "data/snapshot_token.txt", _TOKEN)
    git = FakeGit(failure=("push", f"{stderr}\nremote: {_TOKEN}"))
    reply = _service(root, git).run_sync(False)
    assert reply.startswith(category) and _TOKEN not in reply
    assert git.commands.count("push") == 1 and git.commands[-1] == "reset"
    assert git.calls[-1][0][4] == "--mixed"
    manifest = _snapshot(root) / "manifest.json"
    assert manifest.is_file() and _TOKEN not in manifest.read_text(encoding="utf-8")
    assert _TOKEN not in caplog.text
    (script, contents), = git.askpass
    assert not script.exists() and _TOKEN.encode() not in contents and b"x-access-token:" not in contents
    assert b"\r" not in contents and b"$SNAPSHOT_TOKEN" in contents
    for args, kwargs in git.calls:
        assert _TOKEN not in " ".join(args)
        if args[3] in {"push", "clone", "fetch"}:
            assert kwargs["env"]["SNAPSHOT_TOKEN"] == _TOKEN
            assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"
        else:
            assert "SNAPSHOT_TOKEN" not in kwargs["env"]
        if kwargs["cwd"] == root / "data" / "snapshot-repo" and args[3] != "clone":
            assert kwargs["env"]["GIT_DIR"] == str(root / "data" / "snapshot-repo" / ".git")


@pytest.mark.parametrize("stage", ["clone", "reset", "add", "commit"])
def test_earlier_git_failure_does_not_push(fake_repo, stage):
    _put(fake_repo.root, "data/snapshot_token.txt", _TOKEN)
    git = FakeGit(failure=(stage, "unknown failure"))
    assert _service(fake_repo.root, git).run_sync(False).startswith("快照推送失败")
    assert "push" not in git.commands
    if stage != "commit":
        assert "commit" not in git.commands
    assert (_snapshot(fake_repo.root) / "manifest.json").is_file()


def test_reentry_starts_one_thread_and_calls_one_callback(fake_repo):
    _put(fake_repo.root, "data/snapshot_token.txt", _TOKEN)
    entered, release, done = (threading.Event() for _ in range(3))
    replies = []

    def pause_push():
        entered.set()
        assert release.wait(5)

    def finish(reply):
        replies.append(reply)
        done.set()

    git = FakeGit(before_push=pause_push)
    service = _service(fake_repo.root, git)
    assert service.run(False, on_done=finish) == "快照生成中…"
    try:
        assert entered.wait(5)
        assert service._snapshot_running
        assert service.run(False, on_done=finish) == "快照正在进行中，请稍候"
        assert git.commands.count("push") == 1
    finally:
        release.set()
    assert done.wait(5)
    assert len(replies) == 1 and replies[0].startswith("已推送 abc1234")
    assert not service._snapshot_running


def test_unexpected_worker_exception_is_reported_without_sensitive_details(tmp_path, monkeypatch, caplog):
    service = _service(tmp_path, FakeGit())
    done = threading.Event()
    replies = []

    def raises(dry):
        raise RuntimeError(_TOKEN)

    def finish(text):
        replies.append(text)
        done.set()

    monkeypatch.setattr(service, "run_sync", raises)
    assert service.run(False, on_done=finish) == "快照生成中…"
    assert done.wait(5)
    assert replies == ["快照生成失败，请查看日志"]
    assert not service._snapshot_running and _TOKEN not in caplog.text


@pytest.mark.skipif(shutil.which("git") is None, reason="local Git is unavailable")
def test_local_bare_publish_prunes_only_published_snapshots(fake_repo, tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    remote = tmp_path / "bare.git"
    seed = tmp_path / "seed"
    seed.mkdir()

    def git(*args, cwd=seed):
        return subprocess.run(["git", "-c", "credential.helper=", "-c", "user.name=Fixture", "-c", "user.email=fake@example.invalid",
                               *args], cwd=cwd, check=True, capture_output=True, encoding="utf-8", timeout=20).stdout

    git("init", "--bare", "--initial-branch=main", str(remote))
    git("init", "--initial-branch=main")
    _put(seed, "snapshots/.gitkeep", "")
    git("add", "--", "snapshots/.gitkeep")
    git("commit", "--no-gpg-sign", "-m", "seed")
    git("push", str(remote), "main")
    root = fake_repo.root
    config = replace(_CONFIG, repo=str(remote), keep_text=3, keep_db=2)
    _put(root, "data/snapshot_token.txt", _TOKEN)
    assert _service(root, None, config=config).run_sync(True).startswith("dry-run 完成：")
    _put(root, "data/snapshot-repo/snapshots/20260101-000008/partial.txt", "never published")
    for second in range(1, 8):
        at = _NOW + timedelta(seconds=second)
        reply = _service(root, None, at=at, config=config).run_sync(False)
        assert reply.startswith("已推送 ") and "失败" not in reply, reply
        tree_path = f"main:snapshots/{_snapshot(root, at).name}"
        assert json.loads(git("show", f"{tree_path}/manifest.json", cwd=remote)) == _read_json(_snapshot(root, at) / "manifest.json")
        assert int(git("cat-file", "-s", f"{tree_path}/persona/SOUL.md", cwd=remote)) == (root / "memory/SOUL.md").stat().st_size
    paths = git("ls-tree", "-r", "--name-only", "main", cwd=remote).splitlines()
    assert {path.split("/")[1] for path in paths} == {".gitkeep", "20260101-000005", "20260101-000006", "20260101-000007"}
    assert [path for path in paths if path.endswith("episodic.sqlite")] == [
        "snapshots/20260101-000006/db/episodic.sqlite", "snapshots/20260101-000007/db/episodic.sqlite",
    ]
    assert (_snapshot(root) / "manifest.json").is_file()
    assert (_snapshot(root, _NOW + timedelta(seconds=8)) / "partial.txt").is_file()


@pytest.fixture
def attach_snapshot_gateway():
    gateways = []
    try:
        def build(core, service=None):
            ws = FakeWS()
            gateway = QQGateway(core, core.config, snapshot_service=service, sleep=lambda _: None, ws_factory=lambda: ws)
            gateway._ws = ws
            gateways.append(gateway)
            return gateway, ws
        yield build
    finally:
        for gateway in gateways:
            _wait_for(gateway.stop)


def test_qq_dry_registration_barrier_and_reply_order(fake_repo, make_qq_core, attach_snapshot_gateway, monkeypatch, caplog):
    order = []
    complete = threading.Event()

    def git(*args, **kwargs):
        order.append("execute")
        return FakeGit()(*args, **kwargs)

    service = _service(fake_repo.root, git)
    with caplog.at_level(logging.INFO):
        gateway, ws = attach_snapshot_gateway(make_qq_core(), service)
    assert "snapshot: 已配置" in caplog.text
    assert gateway._commands.get("/snapshot").admin_only
    barrier, send = gateway.coordinator.barrier, ws.send

    def track_send(payload):
        send(payload)
        order.append("send")
        if len(ws.sent) == 2:
            complete.set()

    def track_barrier():
        order.append("barrier")
        return barrier()

    monkeypatch.setattr(gateway.coordinator, "barrier", track_barrier)
    monkeypatch.setattr(ws, "send", track_send)
    _receive(gateway, _event(text="/snapshot dry"))
    assert complete.wait(5)
    assert _replies(ws)[0] == "快照生成中…" and _replies(ws)[1].startswith("dry-run 完成：")
    assert [step for step in order if step != "execute"] == ["barrier", "send", "send"]
    assert order.index("barrier") < order.index("execute") < len(order) - 1


def test_qq_non_admin_snapshot_is_normal_chat(fake_repo, make_qq_core, attach_snapshot_gateway):
    core = make_qq_core(allow_group_ids=(7,))
    git = FakeGit()
    gateway, ws = attach_snapshot_gateway(core, _service(fake_repo.root, git))
    _receive(gateway, _event(user_id=2, text="/snapshot", message_type="group", group_id=7))
    _wait_for(gateway.coordinator.barrier)
    assert _replies(ws) == ["ok"]
    assert any(record.text == "/snapshot" for record in core.history())
    assert not git.calls


def test_qq_recv_continues_while_push_is_blocked(fake_repo, make_qq_core, attach_snapshot_gateway, monkeypatch):
    _put(fake_repo.root, "data/snapshot_token.txt", _TOKEN)
    entered, release, acknowledged, stats, reentry, done = (threading.Event() for _ in range(6))

    def wait_in_push():
        entered.set()
        assert release.wait(5)

    git = FakeGit(before_push=wait_in_push)
    core = make_qq_core()
    gateway, ws = attach_snapshot_gateway(core, _service(fake_repo.root, git))
    send = ws.send

    def track_send(payload):
        send(payload)
        reply = _replies(ws)[-1]
        if reply == "快照生成中…":
            acknowledged.set()
        elif reply == cli_chat.format_stats(core.stats()):
            stats.set()
        elif reply == "快照正在进行中，请稍候":
            reentry.set()
        elif reply.startswith("已推送"):
            done.set()

    monkeypatch.setattr(ws, "send", track_send)
    # Exercise the actual synchronous receive loop, not parallel handle_event calls.
    worker = threading.Thread(target=gateway._recv_loop, args=(ws,), daemon=True)
    worker.start()
    try:
        ws.recv_queue.put(json.dumps(_event(text="/snapshot")))
        assert acknowledged.wait(5) and entered.wait(5)
        ws.recv_queue.put(json.dumps(_event(text="/stats")))
        assert stats.wait(5)
        ws.recv_queue.put(json.dumps(_event(text="/snapshot")))
        assert reentry.wait(5) and git.commands.count("push") == 1
        release.set()
        assert done.wait(5)
    finally:
        release.set()
        ws.close()
        worker.join(6)
    assert not worker.is_alive()


def test_qq_unconfigured_and_usage(make_qq_core, attach_snapshot_gateway, caplog, tmp_path):
    # Inject an unconfigured service explicitly: the developer's real
    # <repo_root>/data/snapshot.json must not leak into this test.
    unconfigured = SnapshotService(tmp_path, config=None, metadata=None)
    with caplog.at_level(logging.INFO):
        gateway, ws = attach_snapshot_gateway(make_qq_core(), service=unconfigured)
    _receive(gateway, _event(text="/snapshot"))
    _receive(gateway, _event(text="/snapshot extra"))
    assert _replies(ws) == ["未配置：缺少 data/snapshot.json", "用法：/snapshot [dry]"]
    assert "snapshot: 未配置" in caplog.text


def test_qq_existing_command_branches_intact(repo_root):
    source = (repo_root / "app/adapters/qq_gateway.py").read_text(encoding="utf-8")
    assert 'logger.info("snapshot: %s"' in source
    command = source.split("    def _handle_command(")[1].split("    def _dispatch(")[0]
    for text in ('"用法：/search <关键词>"', '"用法：/history [正整数]，默认 20"', '"未知命令：{command}"',
                 '_EXIT_NOTICE', 'format_evict(self._core.evict(force=True))', 'format_stats(self._core.stats())',
                 'format_prompt(self._core.prompt_preview())', 'self._commands.get(command)'):
        assert text in command


def test_cli_snapshot_command_and_legacy_output(fake_repo, make_core, terminal):
    core = make_core()
    completed = threading.Event()

    def write(block):
        terminal.write(block)
        if "dry-run 完成：" in block:
            completed.set()

    def keys():
        yield from "/snapshot dry\r"
        assert completed.wait(5)
        yield from "/snapshot extra\r/stats\r/foo\r/exit\r"

    terminal.run(core, keys(), write_fn=write, snapshot_service=_service(fake_repo.root, FakeGit()))
    blocks = terminal.writes
    assert next(i for i, block in enumerate(blocks) if "快照生成中…" in block) < next(
        i for i, block in enumerate(blocks) if "dry-run 完成：" in block
    )
    for expected in ("用法：/snapshot [dry]", cli_chat.format_stats(core.stats()), "未知命令：/foo"):
        assert any(expected in block for block in blocks)
    terminal.run(core, "/snapshot\r/quit\r")
    assert any("快照功能未启用" in block for block in terminal.writes)
