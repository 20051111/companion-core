"""Offline lifecycle checks for the background resources owned by a runtime."""

import threading
from types import SimpleNamespace

from app import fast_worker_queue, session_digest
from app.async_worker import AsyncWorker
from app.config import AsyncWorkerCfg


def _fake_core(tmp_path, *, enabled=False):
    return SimpleNamespace(
        config=SimpleNamespace(
            paths=SimpleNamespace(memory_dir=tmp_path / "memory"),
            async_worker=AsyncWorkerCfg(enabled=enabled, git_commit_interval_seconds=0),
        ),
    )


def test_worker_stop_and_join_exit_scheduler(tmp_path):
    drained = threading.Event()
    core = _fake_core(tmp_path, enabled=True)
    core.pager = SimpleNamespace(set_redline=lambda guard: None, periodic_drain=drained.set)
    worker = AsyncWorker(core)
    worker.start()
    try:
        assert drained.wait(3)
        thread = worker._thread
        assert thread is not None and thread.is_alive()
    finally:
        worker.stop()
        worker.join()
    assert not thread.is_alive()
    worker.stop()
    worker.join()


def test_disabled_worker_join_without_thread(tmp_path):
    worker = AsyncWorker(_fake_core(tmp_path))
    worker.start()
    assert worker._thread is None
    worker.join()
    worker.stop()
    worker.join()


def test_idle_digest_event_stops_polling_thread(tmp_path, monkeypatch):
    monkeypatch.delenv("COMPANION_SESSION_DIGEST", raising=False)
    polled = threading.Event()

    def busy():
        polled.set()
        return True

    stop = session_digest.start_idle_digest(_fake_core(tmp_path), is_busy=busy, poll_seconds=0.01)
    try:
        assert isinstance(stop, threading.Event)
        assert polled.wait(3)
        thread = stop._thread
        assert thread.is_alive()
    finally:
        stop.set()
        stop.join(timeout=3)
    assert not thread.is_alive()
    stop.set()
    stop.join(timeout=3)


def test_shared_queue_shutdown_and_restart(monkeypatch):
    monkeypatch.setattr(fast_worker_queue, "_SHARED_QUEUE", None)
    try:
        first = fast_worker_queue.get_fast_worker_queue()
        first_thread = first.submit(threading.current_thread).result(timeout=3)
        assert first_thread is not threading.current_thread()
        fast_worker_queue.shutdown_shared_queue()
        assert first.closed and not first_thread.is_alive()
        fast_worker_queue.shutdown_shared_queue()

        second = fast_worker_queue.get_fast_worker_queue()
        assert second is not first
        second_thread = second.submit(threading.current_thread).result(timeout=3)
        assert second_thread is not threading.current_thread()
        assert second_thread is not first_thread
    finally:
        fast_worker_queue.shutdown_shared_queue()
    assert second.closed and not second_thread.is_alive()


def test_wait_for_timed_out_digest_thread(tmp_path, monkeypatch):
    monkeypatch.delenv("COMPANION_SESSION_DIGEST", raising=False)
    monkeypatch.setattr(session_digest, "DIGEST_TIMEOUT_SECONDS", 0.05)
    core = _fake_core(tmp_path)
    core.config.timezone = "UTC"
    core.raw_log = SimpleNamespace(read_all=lambda: [
        SimpleNamespace(msg_id=i, ts=1700000000 + i, role="user", text="你好")
        for i in range(1, session_digest.MIN_TURNS + 1)
    ])
    started = threading.Event()
    release = threading.Event()
    waited = threading.Event()

    class FakeClient:
        def chat(self, **kwargs):
            self.thread = threading.current_thread()
            started.set()
            release.wait(5)
            return '"迟到的摘要"'

    def wait_for_calls():
        session_digest.wait_for_digest_threads()
        waited.set()

    client = FakeClient()
    waiter = threading.Thread(target=wait_for_calls)
    try:
        assert session_digest.run_session_digest(core, client=client) == "error:api_error"
        assert started.wait(3)
        assert client.thread.is_alive()
        waiter.start()
        assert not waited.wait(0.1)
        release.set()
        assert waited.wait(3)
        assert not client.thread.is_alive()
    finally:
        release.set()
        if waiter.ident is not None:
            waiter.join(timeout=3)
        if started.is_set():
            client.thread.join(timeout=3)
    assert not waiter.is_alive()
    session_digest.wait_for_digest_threads()
