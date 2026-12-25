"""Offline library-mode runtime assembly and workspace shutdown."""

import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml

from app import cli_chat
from app.async_worker import AsyncWorker
from app.bootstrap import build_runtime
from app.embedder import FakeEmbedder
from app.llm import FakeClient
from app.session import TurnCoordinator


@pytest.fixture
def mods_root(tmp_path):
    root = tmp_path / "install" / "mods"
    source = root / "runtime_probe" / "__init__.py"
    source.parent.mkdir(parents=True)
    source.write_text('def on_process_start():\n    return "ready"\n', encoding="utf-8")

    # Pin imports to the temporary installation without affecting other Mod tests.
    def mod_modules():
        return {k: v for k, v in sys.modules.copy().items() if k == "mods" or k.startswith("mods.")}

    saved = mod_modules()
    for name in saved:
        del sys.modules[name]
    try:
        yield root
    finally:
        for name in mod_modules():
            del sys.modules[name]
        sys.modules.update(saved)


@pytest.fixture
def events(monkeypatch):
    events = []
    monkeypatch.delenv("COMPANION_SESSION_DIGEST", raising=False)
    monkeypatch.setattr(cli_chat, "build_embedder", lambda cfg: pytest.fail("未使用注入的 embedder"))
    monkeypatch.setattr(cli_chat, "_default_client_factory", lambda *a, **kw: FakeClient(["收到"]))
    monkeypatch.setattr(cli_chat, "AgyCliClient", lambda **kw: FakeClient(["[]"]))
    monkeypatch.setattr(AsyncWorker, "_commit_memory", lambda self: events.append("git"))
    return events


@pytest.fixture
def workspace(tmp_path, example_yaml_path):
    def create(name, *, enabled=True, git_interval=3600):
        root = tmp_path / name
        memory = root / "memory"
        memory.mkdir(parents=True)
        (memory / "SOUL.md").write_text("离线助手", encoding="utf-8")
        (memory / "USER.md").write_text(name, encoding="utf-8")
        (root / "data").mkdir()
        declarations = root / "config" / "mods"
        declarations.mkdir(parents=True)
        (declarations / "runtime_probe.yaml").write_text(
            "enabled: true\nmodule: mods.runtime_probe\n", encoding="utf-8",
        )
        cfg = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
        cfg["paths"] = {"memory_dir": "memory", "db_path": "data/episodic.db"}
        cfg["api_keys"]["gemini"] = "fake-main"
        cfg["models"]["main_chat_thinking_effort"] = "none"
        cfg["purify_backend"]["workdir"] = "agy"
        cfg["mod_host"].update(enabled=True, config_dir="config/mods", data_dir="modsdata")
        cfg["async_worker"].update(enabled=enabled, mod_jobs_enabled=False,
                                   git_commit_interval_seconds=git_interval)
        cfg["session_digest"]["enabled"] = enabled
        path = root / "config.yaml"
        path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
        return path.resolve()

    return create


def test_runtime_switches_workspaces_with_real_turns(workspace, mods_root, events):
    for name, enabled in (("first", True), ("second", False)):
        config_path = workspace(name, enabled=enabled, git_interval=0)
        root = config_path.parent
        embedder = FakeEmbedder()
        users, replies, errors, media = [], [], [], []
        runtime = build_runtime(
            config_path=config_path, mods_root=mods_root, embedder=embedder,
            on_user_message=users.append, on_reply=replies.append, on_error=errors.append,
            on_outbound_media=lambda text, refs: media.append((text, refs)),
        )
        try:
            core, coordinator = runtime.core, runtime.coordinator
            assert isinstance(coordinator, TurnCoordinator)
            assert core.pager._embedder is embedder
            assert Path(core.config.paths.db_path) == root / "data" / "episodic.db"
            assert Path(core.config.paths.memory_dir) == root / "memory"
            assert not (root / "mods").exists()
            assert core.mod_host.has_loaded("runtime_probe")
            assert Path(sys.modules["mods.runtime_probe"].__file__).resolve() == (
                mods_root / "runtime_probe" / "__init__.py"
            )
            threads = [coordinator._worker]
            if enabled:
                assert isinstance(runtime.worker, AsyncWorker)
                assert runtime.digest_stop is None
                assert runtime.timer_stop is None
                threads.append(runtime.worker._thread)
            else:
                assert runtime.worker is None
                assert runtime.digest_stop is None
                assert runtime.timer_stop is not None
                threads.append(runtime.timer_stop._thread)
            assert all(thread.is_alive() for thread in threads)
            assert not core.raw_log.read_all()
            coordinator.submit(name)
            coordinator.barrier()
            assert errors == []
            assert users == [name]
            assert replies == ["收到"]
            assert coordinator._on_error == errors.append
            coordinator._dispatch_outbound("图片", ("photo.png",))
            assert media == [("图片", ("photo.png",))]
        finally:
            runtime.close()
        assert core.store.closed
        assert not any(thread.is_alive() for thread in threads)
        assert events == []


@pytest.mark.parametrize("git_interval", [0, 3600])
def test_concurrent_close_orders_resources_once(workspace, mods_root, events, monkeypatch, git_interval):
    runtime = build_runtime(config_path=workspace("active", git_interval=git_interval),
                            mods_root=mods_root, embedder=FakeEmbedder())

    def record(obj, method, label):
        original = getattr(obj, method)

        def call(*args, **kwargs):
            events.append(label)
            return original(*args, **kwargs)

        monkeypatch.setattr(obj, method, call)

    start = threading.Barrier(4)

    def close_together():
        start.wait(timeout=5)
        runtime.close()

    try:
        assert runtime.digest_stop is None
        assert runtime.timer_stop is None
        record(runtime.coordinator, "close", "coordinator")
        record(runtime.worker, "stop", "worker")
        record(runtime.core.mod_host, "close", "host")
        record(runtime.core.store, "close", "store")
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(close_together) for _ in range(4)]
            for future in futures:
                future.result(timeout=10)
    finally:
        runtime.close()
    expected = ["coordinator", "worker", "host", "store"]
    if git_interval:
        expected.append("git")
    assert events == expected
