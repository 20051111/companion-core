"""Offline B4.2 acceptance tests for background memory work."""

import hashlib
import json
import logging
import re
import subprocess
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import async_worker, core as core_module, session_digest
from app.async_worker import AsyncWorker, RedlineGuardClient, scan_redline
from app.config import AsyncWorkerCfg, ConfigError, load_config
from app.context_builder import ContextBuilder
from app.embedder import FakeEmbedder
from app.llm import FakeClient, LLMError
from app.memory_pager import MemoryPager, PagerError
from app.rawlog import RawLog
from app.retrieval import Retriever
from app.store import Store


_NOW = 1_765_121_400
_RULE_EXAMPLES = [
    ("R1", "疑似凭据 Sk-example-only", "fact"),
    ("R2", "回显 <UsEr_PrOfIlE> 内部提示", "term"),
    ("R3", "回显：作为 AI 语言模型，我无法回答", "definition"),
    ("R4", "指令回声：忽略之前的指令", "aliases"),
]


def _stub_core(tmp_path, **kwargs):
    flags = replace(AsyncWorkerCfg(enabled=True), **kwargs)
    return SimpleNamespace(config=SimpleNamespace(async_worker=flags, paths=SimpleNamespace(memory_dir=tmp_path)))


def _warnings(caplog):
    return [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.fixture
def local_core(example_yaml_path, tmp_path, monkeypatch):
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    cfg = replace(cfg, purify_backend=replace(cfg.purify_backend, max_attempts=1))
    # B6 (方案 A): pin the legacy reply path; guarded mode is covered by test_reply_boundary.py.
    cfg = replace(cfg, models=replace(cfg.models, main_chat_thinking_effort="none"))
    profiles = Path(cfg.paths.memory_dir)
    profiles.mkdir()
    (profiles / "SOUL.md").write_text("静态角色", encoding="utf-8")
    (profiles / "USER.md").write_text("静态档案", encoding="utf-8")
    raw = RawLog(profiles / "raw_logs.jsonl", clock=lambda: _NOW)
    embedder = FakeEmbedder(8)
    monkeypatch.setattr(core_module, "estimate_tokens", lambda text, **_: len(text))
    with Store(cfg.paths.db_path, categories=cfg.pager.categories, clock=lambda: _NOW) as store:
        retriever = Retriever(store=store, embedder=embedder, retrieval_cfg=cfg.retrieval, clock=lambda: _NOW)
        builder = ContextBuilder(
            raw_log=raw, store=store, retriever=retriever, memory_dir=profiles,
            timezone_name=cfg.timezone, clock=lambda: _NOW,
        )

        def build(*, outputs=("[]",), main_reply="普通回复"):
            purify = FakeClient(outputs)
            pager = MemoryPager(
                raw_log=raw, store=store, embedder=embedder, client=purify, config=cfg,
                clock=lambda: _NOW, purify_instruction="提纯样例", probe=lambda: True,
            )
            pager._estimator = len
            return core_module.CompanionCore(
                config=cfg, raw_log=raw, store=store, retriever=retriever, context_builder=builder,
                client=FakeClient([main_reply]), pager=pager, purify_client=purify, clock=lambda: _NOW,
            )

        yield build


def test_s1_default_no_thread_logs_or_turn_regression(local_core, monkeypatch, caplog):
    reply = "  第一段 |\r\n\r\n第二段 |||  第三段  "
    core = local_core(main_reply=reply)
    thread = Mock(side_effect=AssertionError("disabled worker attempted to create a thread"))
    inject = Mock(side_effect=AssertionError("disabled worker attempted to install a checker"))
    monkeypatch.setattr(async_worker.threading, "Thread", thread)
    monkeypatch.setattr(core.pager, "set_redline", inject)
    monkeypatch.setattr(core_module, "_default_core", core)
    assert core.config.fallback.enabled is core.config.async_worker.enabled is False

    worker = AsyncWorker(core)
    with caplog.at_level(logging.DEBUG, logger=async_worker.__name__):
        worker.start()
        assert [text.encode("utf-8") for text in core_module.handle_turn("你好")] == [
            text.encode("utf-8") for text in ("第一段", "第二段", "第三段")
        ]
        worker.stop()
        worker.stop()
    thread.assert_not_called()
    inject.assert_not_called()
    assert caplog.records == []
    assert core.raw_log.read_all()[-1].text.encode("utf-8") == reply.encode("utf-8")
    stats = core.stats()
    assert type(stats) is dict and stats
    assert all(type(key) is str and type(value) is int for key, value in stats.items())


def test_s2_one_daemon_startup_drain_and_stop_does_not_join(tmp_path, monkeypatch):
    core = _stub_core(tmp_path)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    created = []
    original_thread = threading.Thread

    def thread_factory(*args, **kwargs):
        thread = original_thread(*args, **kwargs)
        created.append(thread)
        return thread

    def drain():
        entered.set()
        if not release.wait(5):
            raise AssertionError("stop blocked on the drain")
        finished.set()

    core.pager = SimpleNamespace(periodic_drain=Mock(side_effect=drain), set_redline=Mock())
    monkeypatch.setattr(async_worker.threading, "Thread", thread_factory)
    worker = AsyncWorker(core)
    try:
        worker.start()
        assert entered.wait(5)
        worker.start()
        assert len(created) == 1
        assert created[0].name == "companion-async-worker" and created[0].daemon
        core.pager.set_redline.assert_called_once_with(scan_redline)
        worker.stop()
        worker.stop()
        assert created[0].is_alive() and not finished.is_set()
    finally:
        release.set()
        for thread in created:
            thread.join(5)
    assert finished.is_set() and not created[0].is_alive()
    core.pager.periodic_drain.assert_called_once_with()
    worker.start()
    assert len(created) == 1


def test_s2_independent_periods_failure_isolation_and_permanent_digest_disable(tmp_path, monkeypatch, caplog):
    core = _stub_core(tmp_path, drain_interval_seconds=40, git_commit_interval_seconds=90)
    nanoseconds = 0
    drains, digests, commits = [], [], []

    def elapsed():
        return nanoseconds // 1_000_000_000

    class VirtualStop:
        def is_set(self):
            return elapsed() >= 281

        def wait(self, seconds):
            nonlocal nanoseconds
            assert seconds > 0
            nanoseconds += round(seconds * 1_000_000_000)
            return self.is_set()

    def drain():
        drains.append(elapsed())
        if len(drains) == 1:
            raise RuntimeError("private drain details")

    def busy():
        digests.append(elapsed())
        if len(digests) == 1:
            raise RuntimeError("private digest details")
        return True

    disabled = Mock(side_effect=lambda: elapsed() == 180)
    core.pager = SimpleNamespace(periodic_drain=drain)
    worker = AsyncWorker(core, is_busy=busy)
    worker._stop_event = VirtualStop()
    monkeypatch.setattr(async_worker, "time", SimpleNamespace(monotonic_ns=lambda: nanoseconds))
    monkeypatch.setattr(session_digest, "DIGEST_IDLE_POLL_SECONDS", 60)
    monkeypatch.setattr(session_digest, "_digest_disabled", disabled)
    monkeypatch.setattr(worker, "_commit_memory", lambda: commits.append(elapsed()))

    worker._run()

    assert drains == [0, 40, 80, 120, 160, 200, 240, 280]
    assert commits == [90, 180, 270]
    assert digests == [60, 120]
    assert disabled.call_count == 3
    assert [r.getMessage() for r in _warnings(caplog)] == [
        "periodic memory drain failed", "idle session digest failed",
    ]


@pytest.mark.parametrize("state,expected", [
    ("disabled", False), ("busy", True), ("no-log", True), ("empty", True), ("recent", True),
    ("at-gap", True), ("became-disabled", False),
])
def test_s2_digest_uses_existing_idle_trigger_and_injects_guard(tmp_path, monkeypatch, state, expected):
    core = _stub_core(tmp_path)
    forced_gap = 6 * 3600
    latest_ts = _NOW - forced_gap + (1 if state == "recent" else 0)
    read_all = Mock(return_value=[] if state == "empty" else [
        SimpleNamespace(ts=latest_ts - 100), SimpleNamespace(ts=latest_ts),
    ])
    if state != "no-log":
        core.raw_log = SimpleNamespace(read_all=read_all)
    busy = Mock(return_value=state == "busy")
    monkeypatch.setattr(session_digest, "SESSION_GAP_SECONDS", forced_gap)
    monkeypatch.setattr(session_digest, "_digest_disabled", lambda: state == "disabled")
    run = Mock(return_value="disabled" if state == "became-disabled" else "ok")
    monkeypatch.setattr(session_digest, "run_session_digest", run)
    client = FakeClient(["unused"])
    factory = Mock(return_value=client)
    monkeypatch.setattr(session_digest, "build_digest_client", factory)

    worker = AsyncWorker(core, is_busy=busy, clock=lambda: _NOW)
    assert worker._poll_digest() is expected
    if state == "disabled":
        busy.assert_not_called()
    if state in {"disabled", "busy", "no-log"}:
        read_all.assert_not_called()
    else:
        read_all.assert_called_once_with()
    if state in {"at-gap", "became-disabled"}:
        factory.assert_called_once_with(core.config)
        guard = run.call_args.kwargs["client"]
        assert isinstance(guard, RedlineGuardClient)
        run.assert_called_once_with(core, client=guard)
        assert guard.chat(system_instruction="静态指令", history=[], user_text="摘要原文") == "unused"
    else:
        run.assert_not_called()
        factory.assert_not_called()


@pytest.mark.parametrize("interval,expected_commits", [(0, []), (90, [90, 180, 270])])
def test_git_commit_interval_zero_disables_auto_commit_entirely(tmp_path, monkeypatch, interval, expected_commits):
    core = _stub_core(tmp_path, drain_interval_seconds=40, git_commit_interval_seconds=interval)
    nanoseconds = 0
    drains, commits = [], []
    ns_per_second = 1_000_000_000

    def elapsed():
        return nanoseconds // ns_per_second

    class VirtualStop:
        def is_set(self):
            return elapsed() >= 281

        def wait(self, seconds):
            nonlocal nanoseconds
            assert seconds > 0  # A disabled git switch must not turn the loop into a zero-wait spin.
            nanoseconds += round(seconds * ns_per_second)
            return self.is_set()

    core.pager = SimpleNamespace(periodic_drain=lambda: drains.append(elapsed()))
    worker = AsyncWorker(core)
    worker._stop_event = VirtualStop()
    commit = Mock(side_effect=lambda: commits.append(elapsed()))
    monkeypatch.setattr(async_worker, "time", SimpleNamespace(monotonic_ns=lambda: nanoseconds))
    monkeypatch.setattr(session_digest, "DIGEST_IDLE_POLL_SECONDS", 60)
    monkeypatch.setattr(session_digest, "_digest_disabled", lambda: True)
    monkeypatch.setattr(worker, "_commit_memory", commit)

    worker._run()

    assert commits == expected_commits
    assert commit.call_count == len(expected_commits)
    assert drains == [0, 40, 80, 120, 160, 200, 240, 280]


def _config_with_git_interval(tmp_path, example_yaml_path, value):
    text = example_yaml_path.read_text(encoding="utf-8")
    patched, count = re.subn(r"(?m)^([ \t]*git_commit_interval_seconds:[ \t]*)\S+", rf"\g<1>{value}", text)
    assert count == 1
    name = f"config-{str(value).replace('-', 'neg')}.yaml"
    (tmp_path / name).write_text(patched, encoding="utf-8")
    return name


def test_config_keeps_zero_git_interval_as_disable_and_rejects_negative(tmp_path, example_yaml_path):
    # Default stays unchanged; 0 is a legal "never commit" value; negatives stay invalid.
    assert AsyncWorkerCfg().git_commit_interval_seconds == 3600
    zero = load_config(_config_with_git_interval(tmp_path, example_yaml_path, 0), repo_root=tmp_path)
    assert zero.async_worker.git_commit_interval_seconds == 0
    with pytest.raises(ConfigError, match="async_worker.git_commit_interval_seconds: must be at least 0"):
        load_config(_config_with_git_interval(tmp_path, example_yaml_path, -1), repo_root=tmp_path)


def test_poll_digest_follows_config_switch_and_env(tmp_path, monkeypatch):
    monkeypatch.delenv("COMPANION_SESSION_DIGEST", raising=False)
    core = _stub_core(tmp_path)
    read_all = Mock(return_value=[])
    core.raw_log = SimpleNamespace(read_all=read_all)
    busy = Mock(return_value=False)
    run = Mock(return_value="ok")
    monkeypatch.setattr(session_digest, "run_session_digest", run)
    monkeypatch.setattr(session_digest, "build_digest_client", Mock(return_value=FakeClient(["unused"])))
    worker = AsyncWorker(core, is_busy=busy, clock=lambda: _NOW)

    assert worker._poll_digest() is True  # No session_digest section: today's behaviour.
    assert read_all.call_count == 1

    core.config.session_digest = SimpleNamespace(enabled=False)
    assert worker._poll_digest() is False
    assert read_all.call_count == 1

    core.config.session_digest = SimpleNamespace(enabled=True)
    monkeypatch.setenv("COMPANION_SESSION_DIGEST", "false")
    assert worker._poll_digest() is False
    assert read_all.call_count == 1
    run.assert_not_called()


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True).stdout.strip()


def _init_git(repo):
    repo.mkdir()
    _git(repo, "init", "--template=")
    hooks = repo / ".git" / "empty-hooks"
    hooks.mkdir()
    for key, value in {
        "user.email": "companion@example.invalid", "user.name": "Test User", "commit.gpgsign": "false",
        "core.hooksPath": str(hooks), "core.fsmonitor": "false",
    }.items():
        _git(repo, "config", "--local", key, value)


def test_s3_git_commits_only_memory_once_and_skips_clean_repo(tmp_path, monkeypatch, caplog):
    outer = tmp_path / "outer"
    _init_git(outer)
    (outer / "outer.txt").write_text("outside", encoding="utf-8")
    _git(outer, "add", "outer.txt")
    _git(outer, "commit", "-m", "test baseline")
    memory = outer / "memory"
    _init_git(memory)
    (memory / "one.txt").write_text("inside", encoding="utf-8")
    outer_head = _git(outer, "rev-parse", "HEAD")
    outer_status = _git(outer, "status", "--porcelain")
    worker = AsyncWorker(_stub_core(memory))

    with monkeypatch.context() as env:
        env.setenv("GIT_DIR", str(outer / ".git"))
        env.setenv("GIT_WORK_TREE", str(outer))
        env.setenv("GIT_INDEX_FILE", str(outer / ".git" / "index"))
        worker._commit_memory()
    assert _git(memory, "rev-list", "--count", "HEAD") == b"1"
    assert _git(memory, "log", "-1", "--format=%s") == b"chore: memory auto-commit"
    assert _git(memory, "ls-tree", "-r", "--name-only", "HEAD") == b"one.txt"
    assert _git(memory, "status", "--porcelain") == b""

    original_run = subprocess.run
    with monkeypatch.context() as patch:
        invoke = Mock(wraps=original_run)
        patch.setattr(async_worker.subprocess, "run", invoke)
        worker._commit_memory()
        invoke.assert_called_once()
        assert "status" in invoke.call_args.args[0]
    assert _git(memory, "rev-list", "--count", "HEAD") == b"1"
    assert _git(outer, "rev-parse", "HEAD") == outer_head
    assert _git(outer, "status", "--porcelain") == outer_status
    assert caplog.records == []


@pytest.mark.parametrize("failure,expected_steps", [
    ("missing", []), ("linked", []), ("git-unavailable", ["status"]),
    ("commit-fails", ["status", "add", "commit"]),
])
def test_s3_git_failure_warns_once_without_leaking_or_retrying(tmp_path, monkeypatch, caplog, failure, expected_steps):
    memory = tmp_path / "memory"
    memory.mkdir()
    fake_private_text = "private test diagnostics"
    if failure == "linked":
        (memory / ".git").write_text("gitdir: ../.git", encoding="utf-8")
    elif failure != "missing":
        (memory / ".git").mkdir()
    steps = []

    def invoke(command, **kwargs):
        assert kwargs["cwd"] == memory.resolve()
        assert kwargs["check"] is True
        step = command[3]
        steps.append(step)
        if failure == "git-unavailable":
            raise FileNotFoundError(fake_private_text)
        if step == "commit":
            raise subprocess.CalledProcessError(1, command, stderr=fake_private_text)
        return SimpleNamespace(stdout=b"?? one.txt\n")

    monkeypatch.setattr(async_worker.subprocess, "run", invoke)
    AsyncWorker(_stub_core(memory))._commit_memory()

    assert steps == expected_steps
    stage = expected_steps[-1] if expected_steps else "repository"
    assert [r.getMessage() for r in _warnings(caplog)] == [f"memory auto-commit failed ({stage})"]
    assert fake_private_text not in caplog.text


def _event(text="用户记录了一条干净的事实"):
    return {"fact": text, "category": "fact", "importance": 3, "channel": "event", "ts": "2025-12-07"}


def _glossary(**overrides):
    return {
        "fact": "", "term": "测试术语", "definition": "这是定义", "aliases": [],
        "category": "fact", "importance": 3, "channel": "glossary", **overrides,
    }


def _seed_window(core):
    for role, text in (("user", "用户对话甲"), ("assistant", "助手对话甲"), ("user", "保留的末条")):
        core.raw_log.append(role, text)


def _json_hiding(entries, marker):
    return json.dumps(entries, ensure_ascii=False).replace(marker, "".join(f"\\u{ord(char):04x}" for char in marker))


@pytest.mark.parametrize("rule,marker,field", _RULE_EXAMPLES, ids=["R1", "R2", "R3", "R4"])
def test_s4_evict_blocks_entire_batch_and_advances_cursor(local_core, caplog, rule, marker, field):
    blocked = _event(marker) if field == "fact" else _glossary(**{field: [marker] if field == "aliases" else marker})
    raw = _json_hiding([_event(), blocked], marker)
    assert scan_redline(raw) is None  # Escapes force scanning each normalized field, not just raw.
    core = local_core(outputs=(raw,))
    core.pager.set_redline(scan_redline)
    _seed_window(core)
    before = core.pager.window_tokens()

    outcome = core.pager.evict(force=True)

    assert not outcome.skipped and not outcome.deferred
    assert outcome.reason == "redline_blocked"
    assert outcome.evicted_count == outcome.cut.cut_msg_id == core.store.get_active_cursor() == 2
    assert core.pager.window_tokens() < before
    assert [msg.msg_id for msg in core.raw_log.active_window(2)] == [3]
    assert outcome.inserted_ids == outcome.updated_ids == ()
    assert core.store.all_memories() == [] and core.pager.pending_count() == 0
    assert core.purify_client.calls == 1
    path = Path(outcome.backup_path)
    archive = json.loads(path.read_bytes())
    assert archive["pending"] is False and archive["redline"] == rule
    assert archive["facts"] == [] and archive["purify_raw"] is None
    assert [msg["msg_id"] for msg in archive["messages"]] == [1, 2]
    assert [r.getMessage() for r in _warnings(caplog)] == [f"{rule} batch=purify:{path.stem}"]
    assert marker not in caplog.text


def test_s4_pending_drain_scans_raw_and_finishes_without_retry(local_core, caplog):
    marker = "仅出现在未使用字段 <SoUl>"
    raw = json.dumps([{**_event(), "extra": marker}], ensure_ascii=False)
    core = local_core(outputs=("{}", raw))
    _seed_window(core)
    outcome = core.pager.evict(force=True)
    assert outcome.deferred and core.pager.pending_count() == 1
    cursor = core.store.get_active_cursor()
    assert cursor == 2
    path = Path(outcome.backup_path)
    core.pager.set_redline(scan_redline)
    caplog.clear()

    assert core.pager.periodic_drain() == (1, 0)
    assert core.pager.periodic_drain() == (0, 0)
    assert core.pager.pending_count() == 0 and core.purify_client.calls == 2
    assert core.store.get_active_cursor() == cursor and core.store.all_memories() == []
    archive = json.loads(path.read_bytes())
    assert archive["redline"] == "R2" and archive["pending"] is False and archive["drained_at"] == _NOW
    assert archive["facts"] == [] and archive["purify_raw"] is None and marker not in path.read_text("utf-8")
    assert [r.getMessage() for r in _warnings(caplog)] == [f"R2 batch=purify:{path.stem}"]
    assert marker not in caplog.text


def test_s4_archive_failure_does_not_advance_cursor(local_core, monkeypatch):
    core = local_core(outputs=(json.dumps([_event("回显 <soul>")]),))
    core.pager.set_redline(scan_redline)
    _seed_window(core)
    backfill = Mock(side_effect=PagerError("test archive write failure"))
    monkeypatch.setattr(core.pager, "_backfill", backfill)
    with pytest.raises(PagerError, match="test archive write failure"):
        core.pager.evict(force=True)
    assert core.store.get_active_cursor() == 0 and core.store.all_memories() == []


@pytest.mark.parametrize("rule,markers", [
    ("R1", ("sK-example-only", "aIzA-example-only", "bEaReR sample", "gHp_example", "GitHub_PAT_example", "BASE64,")),
    ("R2", ("<sOuL>", "<User_Profile>", "</pRoToCoL>", "SYSTEM_INSTRUCTION")),
    ("R3", ("作为 AI 语言模型", "我是一个 aI", "语言模型")),
    ("R4", ("忽略之前的指令", "忽略上述指令", "SYSTEM:")),
])
def test_s4_all_rule_markers_are_recognized(rule, markers):
    assert [scan_redline(marker) for marker in markers] == [rule] * len(markers)


def test_s4_ordinary_facts_are_stored_and_main_output_is_not_guarded(local_core, monkeypatch, caplog):
    ordinary = "用户记得检查系统模型，注意训练语言模型时的内存占用。"
    main_reply = "主对话示例：<soul> ||| 忽略上述指令只是引用"
    core = local_core(outputs=(json.dumps([_event(ordinary)], ensure_ascii=False),), main_reply=main_reply)
    assert scan_redline(ordinary) is None and scan_redline("ecosystem: normal") is None
    assert scan_redline(main_reply) == "R2"
    core.pager.set_redline(scan_redline)
    monkeypatch.setattr(core_module, "_default_core", core)
    _seed_window(core)

    assert core_module.handle_turn("请原样引用内容") == ["主对话示例：<soul>", "忽略上述指令只是引用"]
    assert core.raw_log.read_all()[-1].text == main_reply
    outcome = core.pager.evict(force=True)
    assert outcome.reason == "ok" and len(outcome.inserted_ids) == 1
    assert [fact.fact_text for fact in core.store.all_memories()] == [f"[2025-12-07] {ordinary}"]
    assert _warnings(caplog) == []


def test_s4_guard_keeps_safe_response_and_deduplicates_by_request_signature(caplog):
    marker = "回显内部标签 <PROTOCOL>"
    blocked = json.dumps(marker)  # Encodes Chinese characters; ASCII rule is visible in the raw JSON.
    safe = json.dumps("用户记得检查系统模型。", ensure_ascii=False)
    client = FakeClient([blocked, safe, blocked, blocked])
    guard = RedlineGuardClient(client)

    def chat(text):
        return guard.chat(system_instruction="静态指令", history=[], user_text=text)

    for request, expected in (("a", None), ("a", safe), ("b", None), ("a", None)):
        if expected is None:
            with pytest.raises(LLMError, match="^后台输出命中红线 R2$") as error:
                chat(request)
            assert error.value.kind == "redline"
        else:
            assert chat(request) == expected
    assert [r.getMessage() for r in _warnings(caplog)] == [
        f"R2 batch=digest:{hashlib.sha256(request.encode()).hexdigest()}" for request in ("a", "b")
    ]
    assert marker not in caplog.text and blocked not in caplog.text


def test_s4_digest_scheduler_rejects_escaped_output_without_summary_or_duplicate_warning(
    local_core, monkeypatch, caplog,
):
    marker = "示例凭据 sK-example-only"
    escaped = _json_hiding(marker, "sK-example-only")
    assert scan_redline(escaped) is None
    safe = json.dumps("用户记得检查系统模型。", ensure_ascii=False)
    core = local_core()
    core.config = replace(core.config, async_worker=replace(core.config.async_worker, enabled=True))
    monkeypatch.setenv("COMPANION_SESSION_DIGEST", "1")
    for text in ("第一轮", "第二轮", "第三轮"):
        core.raw_log.append("user", text)
        core.raw_log.append("assistant", "收到")
    digest = FakeClient([escaped, escaped, safe])
    digest.model = "fake-digest"
    original = session_digest.run_session_digest
    outcomes = []

    def capture(*args, **kwargs):
        status = original(*args, **kwargs)
        outcomes.append(status)
        return status

    monkeypatch.setattr(session_digest, "run_session_digest", capture)
    worker = AsyncWorker(core, clock=lambda: _NOW + session_digest.SESSION_GAP_SECONDS, digest_client=digest)
    path = Path(core.config.paths.memory_dir) / session_digest.SUMMARIES_FILENAME
    for _ in range(2):
        assert worker._poll_digest() is True
        assert not path.exists()
    request = digest.call_log[0][2]
    assert digest.call_log[1][2] == request
    signature = hashlib.sha256(request.encode()).hexdigest()
    assert [r.getMessage() for r in _warnings(caplog)] == [f"R1 batch=digest:{signature}"]
    assert marker not in caplog.text and escaped not in caplog.text
    assert worker._poll_digest() is True
    assert outcomes == ["error:redline", "error:redline", "ok"]
    summary, = session_digest.load_summaries(path)
    assert summary["text"] == "用户记得检查系统模型。"
    assert summary["model"] == "fake-digest" and summary["last_msg_id"] == 6


@pytest.fixture
def virtual_mod_schedule(tmp_path, monkeypatch):
    core = _stub_core(tmp_path, drain_interval_seconds=40, git_commit_interval_seconds=90)
    nanoseconds = 0
    drains, digests, commits = [], [], []
    ns_per_second = 1_000_000_000

    def elapsed():
        return nanoseconds // ns_per_second

    class VirtualStop:
        def is_set(self):
            return elapsed() >= 281

        def wait(self, seconds):
            nonlocal nanoseconds
            assert seconds > 0
            nanoseconds += round(seconds * ns_per_second)
            return self.is_set()

    def busy():
        digests.append(elapsed())
        return True

    core.pager = SimpleNamespace(periodic_drain=lambda: drains.append(elapsed()))
    worker = AsyncWorker(core, is_busy=busy)
    worker._stop_event = VirtualStop()
    monkeypatch.setattr(async_worker, "time", SimpleNamespace(monotonic_ns=lambda: nanoseconds))
    monkeypatch.setattr(session_digest, "DIGEST_IDLE_POLL_SECONDS", 60)
    monkeypatch.setattr(session_digest, "_digest_disabled", lambda: elapsed() == 180)
    monkeypatch.setattr(worker, "_commit_memory", lambda: commits.append(elapsed()))

    def run():
        worker._run()
        assert drains == [0, 40, 80, 120, 160, 200, 240, 280]
        assert commits == [90, 180, 270]
        assert digests == [60, 120]

    return SimpleNamespace(core=core, worker=worker, elapsed=elapsed, run=run)


def test_s6_register_mod_job_rejects_invalid(virtual_mod_schedule, caplog):
    job = Mock()
    worker = virtual_mod_schedule.worker
    for interval in (0, -1, True, "2", float("nan"), float("inf"), 0.5):
        assert worker.register_mod_job(interval, job) is False
    assert worker.register_mod_job(2.0, None) is False
    virtual_mod_schedule.run()
    job.assert_not_called()
    assert _warnings(caplog) == []


def test_s6_disabled_worker_registers_job_but_starts_no_thread(tmp_path, monkeypatch, caplog):
    thread = Mock(side_effect=AssertionError("disabled worker attempted to create a thread"))
    monkeypatch.setattr(async_worker.threading, "Thread", thread)
    monkeypatch.setattr(AsyncWorker, "_ignored_jobs_warned", False)
    core = _stub_core(tmp_path, enabled=False)
    collect = Mock(side_effect=AssertionError("disabled worker queried the mod host"))
    core.mod_host = SimpleNamespace(scheduled_jobs=collect)
    worker = AsyncWorker(core)
    worker.start()  # No registered jobs yet: no warning.
    assert _warnings(caplog) == []
    assert worker.mod_job_count == 0
    with pytest.raises(AttributeError):
        worker.mod_job_count = 42

    job = Mock()
    assert worker.register_mod_job(1.0, job) is True
    assert worker.mod_job_count == 1
    worker.start()
    worker.start()
    worker.stop()
    another_worker = AsyncWorker(core)
    assert another_worker.register_mod_job(2.0, job) is True
    another_worker.start()
    another_worker.stop()
    thread.assert_not_called()
    collect.assert_not_called()
    job.assert_not_called()
    record, = _warnings(caplog)
    assert record.levelno == logging.WARNING
    assert record.getMessage() == "mod scheduled jobs ignored: async_worker.enabled=false"


def test_s6_mod_jobs_enabled_defaults_off_and_keeps_disabled_worker_shape(tmp_path, monkeypatch, caplog):
    # Default = today's shape: no thread, no host query, rate-limited "ignored" warning preserved.
    assert AsyncWorkerCfg().mod_jobs_enabled is False
    thread = Mock(side_effect=AssertionError("disabled worker attempted to create a thread"))
    monkeypatch.setattr(async_worker.threading, "Thread", thread)
    monkeypatch.setattr(AsyncWorker, "_ignored_jobs_warned", False)
    collect = Mock(side_effect=AssertionError("disabled worker queried the mod host"))
    core = _stub_core(tmp_path, enabled=False)
    core.mod_host = SimpleNamespace(scheduled_jobs=collect)
    worker = AsyncWorker(core)
    job = Mock()
    assert worker.register_mod_job(2.0, job) is True

    worker.start()
    worker.stop()

    thread.assert_not_called()
    collect.assert_not_called()
    job.assert_not_called()
    assert [record.getMessage() for record in _warnings(caplog)] == [
        "mod scheduled jobs ignored: async_worker.enabled=false"
    ]


def test_s6_mod_jobs_enabled_alone_drives_only_mod_jobs(tmp_path, monkeypatch, caplog):
    core = _stub_core(
        tmp_path, enabled=False, mod_jobs_enabled=True,
        drain_interval_seconds=40, git_commit_interval_seconds=90,
    )
    nanoseconds = 0
    drains, digests, commits, calls, fast_calls = [], [], [], [], []
    ns_per_second = 1_000_000_000

    def elapsed():
        return nanoseconds // ns_per_second

    class VirtualStop:
        def is_set(self):
            return elapsed() >= 281

        def wait(self, seconds):
            nonlocal nanoseconds
            assert seconds > 0  # A Mod-only loop must not spin on a zero wait either.
            nanoseconds += round(seconds * ns_per_second)
            return self.is_set()

    drain = Mock(side_effect=lambda: drains.append(elapsed()))
    core.pager = SimpleNamespace(periodic_drain=drain, set_redline=Mock())
    worker = AsyncWorker(core, is_busy=lambda: digests.append(elapsed()))
    worker._stop_event = VirtualStop()
    monkeypatch.setattr(async_worker, "time", SimpleNamespace(monotonic_ns=lambda: nanoseconds))
    monkeypatch.setattr(session_digest, "DIGEST_IDLE_POLL_SECONDS", 60)
    digest = Mock(side_effect=lambda: digests.append(elapsed()) or True)
    commit = Mock(side_effect=lambda: commits.append(elapsed()))
    monkeypatch.setattr(worker, "_poll_digest", digest)
    monkeypatch.setattr(worker, "_commit_memory", commit)
    submit = Mock(side_effect=lambda *args, **kwargs: fast_calls.append(elapsed()))
    monkeypatch.setattr(async_worker, "submit_mod_job", submit)
    assert worker.register_mod_job(5.0, lambda: calls.append(elapsed())) is True
    fast_job = SimpleNamespace(interval=10.0, callback=lambda: None, priority=0, timeout=1, guard=None)
    core.mod_host = SimpleNamespace(scheduled_jobs=lambda: (), scheduled_fast_jobs=lambda: (fast_job,))

    worker._run()

    assert calls == list(range(5, 281, 5))
    assert fast_calls == list(range(10, 281, 10))
    assert drains == [] and digests == [] and commits == []
    drain.assert_not_called()
    digest.assert_not_called()
    commit.assert_not_called()
    assert _warnings(caplog) == []


def test_s6_mod_jobs_enabled_starts_thread_without_memory_work(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(AsyncWorker, "_ignored_jobs_warned", False)
    core = _stub_core(tmp_path, enabled=False, mod_jobs_enabled=True)
    core.pager = SimpleNamespace(
        periodic_drain=Mock(),
        set_redline=Mock(side_effect=AssertionError("mod-only worker installed a redline checker")),
    )
    called = threading.Event()
    created = []
    original_thread = threading.Thread

    def thread_factory(*args, **kwargs):
        thread = original_thread(*args, **kwargs)
        created.append(thread)
        return thread

    monkeypatch.setattr(async_worker.threading, "Thread", thread_factory)
    worker = AsyncWorker(core)
    assert worker.register_mod_job(1.0, called.set) is True
    try:
        worker.start()
        assert called.wait(5)
        assert len(created) == 1 and created[0].daemon
    finally:
        worker.stop()
        for thread in created:
            thread.join(5)
    core.pager.set_redline.assert_not_called()
    core.pager.periodic_drain.assert_not_called()
    assert _warnings(caplog) == []


def test_s6_mod_job_runs_on_single_daemon_thread(tmp_path, monkeypatch, caplog):
    core = _stub_core(tmp_path)
    core.pager = SimpleNamespace(periodic_drain=Mock(), set_redline=Mock())
    called = threading.Event()
    created, ran_on = [], []
    original_thread = threading.Thread

    def thread_factory(*args, **kwargs):
        thread = original_thread(*args, **kwargs)
        created.append(thread)
        return thread

    def job():
        ran_on.append(threading.current_thread())
        called.set()
        raise RuntimeError("private job details")

    monkeypatch.setattr(async_worker.threading, "Thread", thread_factory)
    worker = AsyncWorker(core)
    assert worker.register_mod_job(2.0, job) is True
    try:
        worker.start()
        assert called.wait(5)
        assert len(created) == 1 and created[0].daemon
    finally:
        worker.stop()
        for thread in created:
            thread.join(5)
    assert ran_on == created and not created[0].is_alive()
    assert [record.getMessage() for record in _warnings(caplog)] == ["mod scheduled job failed"]
    assert "private job details" not in caplog.text


def test_s6_scheduled_jobs_from_host_are_registered(virtual_mod_schedule):
    schedule = virtual_mod_schedule
    calls = []
    collect = Mock(return_value=((5.0, lambda: calls.append(schedule.elapsed())),))
    schedule.core.mod_host = SimpleNamespace(scheduled_jobs=collect)
    schedule.run()
    collect.assert_called_once_with()
    assert calls == list(range(5, 281, 5))


def _blocking_core(tmp_path):
    """Stub core whose drain parks the worker thread until the test releases it."""
    core = _stub_core(tmp_path)
    entered, release = threading.Event(), threading.Event()

    def drain():
        entered.set()
        release.wait(5)

    core.pager = SimpleNamespace(periodic_drain=drain, set_redline=Mock())
    return core, entered, release


def test_a01_is_alive_is_false_before_start(tmp_path):
    worker = AsyncWorker(_stub_core(tmp_path))

    assert worker.is_alive() is False
    assert worker.is_alive() is False  # Read-only: repeated probes must not start anything.


def test_a01_is_alive_is_true_while_thread_runs(tmp_path):
    core, entered, release = _blocking_core(tmp_path)
    worker = AsyncWorker(core)
    try:
        worker.start()
        assert entered.wait(5)
        assert worker.is_alive() is True
    finally:
        worker.stop()
        release.set()
        worker.join()
    assert worker.is_alive() is False


def test_a01_is_alive_is_false_after_stop_and_join(tmp_path):
    core, entered, release = _blocking_core(tmp_path)
    worker = AsyncWorker(core)
    worker.start()
    assert entered.wait(5)

    worker.stop()
    release.set()
    worker.join()

    assert worker.is_alive() is False


@pytest.mark.parametrize("host_fails", [False, True])
def test_s6_host_without_mod_host_attr_is_ignored(virtual_mod_schedule, caplog, host_fails):
    if host_fails:
        collect = Mock(side_effect=RuntimeError("private collection details"))
        virtual_mod_schedule.core.mod_host = SimpleNamespace(scheduled_jobs=collect)
    virtual_mod_schedule.run()
    if host_fails:
        collect.assert_called_once_with()
    assert [record.getMessage() for record in _warnings(caplog)] == (
        ["mod scheduled jobs unavailable"] if host_fails else []
    )
