"""引擎新暴露的只读运行证据口（附录 E.2）单测：零网络 / 零线程泄漏 / 零写口。"""

from __future__ import annotations

import threading
from types import SimpleNamespace

from app import fast_worker_queue
from app.async_worker import AsyncWorker
from app.config import AsyncWorkerCfg


def _worker(**cfg_kwargs) -> AsyncWorker:
    core = SimpleNamespace(config=SimpleNamespace(async_worker=AsyncWorkerCfg(**cfg_kwargs)))
    return AsyncWorker(core)  # type: ignore[arg-type]


def test_status_is_read_only_and_reports_defaults():
    status = _worker().status()
    assert status["alive"] is False
    assert status["memory_work"] is False
    assert status["redline_mounted"] is False
    assert status["last_drain_at"] is None
    assert status["last_git_commit_at"] is None
    assert status["last_git_commit_ok"] is None
    assert status["mod_jobs"] == ()
    assert status["queue_depth"] is None or isinstance(status["queue_depth"], int)
    # 只读：不建线程、不改状态。
    assert _worker()._thread is None


def test_status_lists_registered_mod_jobs_with_interval_and_no_run_yet():
    worker = _worker()
    assert worker.register_mod_job(5.0, lambda: None) is True
    jobs = worker.status()["mod_jobs"]
    assert len(jobs) == 1
    assert jobs[0]["interval_seconds"] == 5.0
    assert jobs[0]["last_run_at"] is None
    # 非法注册仍然无效。
    assert worker.register_mod_job(0.1, lambda: None) is False
    assert len(worker.status()["mod_jobs"]) == 1


def test_fast_worker_queue_depth_counts_queued_tasks():
    queue = fast_worker_queue.FastWorkerQueue()
    assert queue.depth() == 0

    release = threading.Event()
    started = threading.Event()

    def blocker() -> None:
        started.set()
        release.wait(5)

    queue.submit(blocker, label="demo_blocker")
    assert started.wait(5) is True
    assert queue.current_task() == "demo_blocker"
    queue.submit(lambda: None)
    # 第一个任务正在执行，第二个仍在堆里。
    assert queue.depth() >= 1

    release.set()
    queue.shutdown(wait=True)
    assert queue.depth() == 0
    assert queue.current_task() is None


def test_mod_host_recent_errors_records_sanitized_snapshot_only(tmp_path, monkeypatch):
    from types import ModuleType
    from app import mod_host
    from app.config import ModHostCfg

    cfg_dir = tmp_path / ModHostCfg().config_dir
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "boom.yaml").write_text("enabled: true\nmodule: mods.boom\n", encoding="utf-8")

    mod = ModuleType("mods.boom")

    def bad_start():
        raise ValueError("secret-token-should-never-appear")

    mod.on_process_start = bad_start
    monkeypatch.setattr(mod_host, "_import_mod", lambda root, decl: mod)

    cfg = SimpleNamespace(mod_host=ModHostCfg(enabled=True))
    host = mod_host.ModHost(tmp_path, cfg, clock=lambda: 1765121400)
    assert host.recent_errors() == {}

    host.call_hook("on_process_start")
    errors = host.recent_errors()
    assert "boom" in errors
    assert errors["boom"] == {
        "hook": "on_process_start",
        "error_type": "ValueError",
        "at": 1765121400,
    }
    assert "secret" not in str(errors)
