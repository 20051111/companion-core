"""CC-07: legacy configuration and private failure details on immediate tasks."""

import logging
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from app import fast_worker_queue, mod_host
from app.config import AsyncWorkerCfg, ModHostCfg


_WAIT = 10


@pytest.fixture
def writer(tmp_path, monkeypatch):
    modules = {name: ModuleType(f"mods.{name}") for name in ("writer", "reader")}
    directory = tmp_path / ModHostCfg(enabled=True).config_dir
    directory.mkdir(parents=True)
    for name in modules:
        (directory / f"{name}.yaml").write_text(
            f"enabled: true\nmodule: mods.{name}\n", encoding="utf-8"
        )
    monkeypatch.setattr(mod_host, "_import_mod", lambda root, declaration: modules[declaration.name])
    return modules["writer"]


def test_missing_async_worker_is_silent_and_never_initializes_queue(
    tmp_path, writer, monkeypatch, caplog
):
    accessor = Mock()
    constructor = Mock()
    monkeypatch.setattr(fast_worker_queue, "get_fast_worker_queue", accessor)
    monkeypatch.setattr(fast_worker_queue, "FastWorkerQueue", constructor)
    writer.bind_fast_worker = Mock()
    writer.scheduled_fast_jobs = Mock(return_value=())
    config = SimpleNamespace(mod_host=ModHostCfg(enabled=True))

    caplog.set_level(logging.DEBUG)
    host = mod_host.ModHost(tmp_path, config)
    assert "writer" in host.mods()
    assert host.scheduled_fast_jobs() == ()
    writer.bind_fast_worker.assert_not_called()
    writer.scheduled_fast_jobs.assert_not_called()
    accessor.assert_not_called()
    constructor.assert_not_called()
    assert not caplog.records


def test_failed_submit_preserves_exception_refreshes_state_and_keeps_logs_private(
    tmp_path, writer, monkeypatch, caplog
):
    queue = fast_worker_queue.FastWorkerQueue()
    monkeypatch.setattr(fast_worker_queue, "get_fast_worker_queue", lambda: queue)
    config = SimpleNamespace(
        mod_host=ModHostCfg(enabled=True), async_worker=AsyncWorkerCfg(enabled=True)
    )
    handles = []
    live = {"version": 0}
    writer.bind_fast_worker = handles.append
    writer.exposed_state = lambda: dict(live)
    outer = "sk-" + "A" * 32
    inner = "sk-" + "B" * 32
    error = ValueError(outer)
    cause = RuntimeError(inner)

    def fail():
        live["version"] = 1
        try:
            raise cause
        except RuntimeError as exc:
            raise error from exc

    caplog.set_level(logging.DEBUG)
    try:
        host = mod_host.ModHost(tmp_path, config)
        host.call_hook("on_process_start")
        reader = mod_host.Peer(host, "reader")
        assert reader.peer_state("writer") == {"version": 0}
        submit, = handles
        failed = submit(fail, priority="high")
        assert failed.exception(timeout=_WAIT) is error
        assert error.__cause__ is cause
        assert reader.peer_state("writer") == {"version": 1}
        assert submit(lambda: "ok").result(timeout=_WAIT) == "ok"
    finally:
        queue.shutdown(wait=False)
        # The public wait=True joins indefinitely, even on a worker regression.
        thread = queue._thread
        if thread is not None:
            thread.join(timeout=_WAIT)
            assert not thread.is_alive()

    # A logger can attach the entire exception chain without putting it in getMessage().
    formatter = logging.Formatter()
    for secret in (outer, inner):
        assert secret not in caplog.text
        for record in caplog.records:
            assert secret not in formatter.format(record)
            assert secret not in repr(record.args)
            if record.exc_info:
                assert secret not in formatter.formatException(record.exc_info)
