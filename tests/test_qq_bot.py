"""B5.3 QQ entry-point assembly tests."""

import ast
import threading
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
import yaml

from app import qq_bot
from app.config import load_config


@pytest.fixture
def configure_qq_entry(tmp_path, example_yaml_path, monkeypatch):
    raw = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
    raw["qq"]["enabled"] = True
    raw["paths"] = {
        "memory_dir": str(tmp_path / "profiles"),
        "db_path": str(tmp_path / "episodic.db"),
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(qq_bot, "load_config", lambda p: load_config(p, repo_root=tmp_path))
    return load_config(path, repo_root=tmp_path)


@pytest.fixture
def entry_harness(configure_qq_entry, monkeypatch):
    cfg = configure_qq_entry
    calls = []
    busy_calls = []

    def fake_is_busy():
        busy_calls.append(True)
        return False

    @contextmanager
    def store_context():
        yield

    core = SimpleNamespace(store=store_context(), config=cfg)
    gateway_box = {}

    class FakeGateway:
        def __init__(self, actual_core, actual_cfg):
            assert actual_core is core
            assert actual_cfg is cfg
            gateway_box["gateway"] = self
            self.coordinator = SimpleNamespace(is_busy=fake_is_busy)

        def run(self):
            calls.append("run")
            if gateway_box.get("interrupt"):
                raise KeyboardInterrupt
            return 7

        def stop(self):
            calls.append("gateway.stop")

    class FakeWorker:
        instances = []

        def __init__(self, actual_core, *, is_busy):
            self.core = actual_core
            self.is_busy = is_busy
            self.__class__.instances.append(self)
            calls.append("construct worker")

        def start(self):
            calls.append("start")

        def stop(self):
            calls.append("stop")

    def fake_digest(core, *, is_busy):
        busy_calls.append(is_busy)
        event = threading.Event()
        calls.append("digest")
        return event

    monkeypatch.setattr(qq_bot, "build_core", lambda: core)
    monkeypatch.setattr(qq_bot, "_configure_logging", lambda cfg: None)
    monkeypatch.setattr(qq_bot, "QQGateway", FakeGateway)
    monkeypatch.setattr(qq_bot, "start_idle_digest", fake_digest)
    monkeypatch.setattr(qq_bot, "AsyncWorker", FakeWorker)
    return core, calls, busy_calls, gateway_box, FakeWorker


@pytest.mark.parametrize("interrupted", [False, True])
def test_main_worker_and_lifecycle_order(entry_harness, monkeypatch, interrupted):
    core, calls, busy_calls, gateway_box, worker_type = entry_harness
    recorder = []
    core.mod_host = SimpleNamespace(call_hook=lambda name: recorder.append(name))
    core.lifecycle = lambda name, args: recorder.append(name)
    gateway_box["interrupt"] = interrupted
    result = qq_bot.main()
    assert result == (0 if interrupted else 7)
    assert calls == ["digest", "construct worker", "start", "run"] + (["gateway.stop"] if interrupted else []) + ["stop"]
    assert recorder == ["on_process_start", "on_session_end", "on_process_stop"]
    assert len(worker_type.instances) == 1
    worker = worker_type.instances[0]
    assert worker.is_busy is gateway_box["gateway"].coordinator.is_busy
    assert busy_calls == [gateway_box["gateway"].coordinator.is_busy]


def test_main_without_mod_host_still_constructs_worker(entry_harness):
    core, calls, _, _, worker_type = entry_harness
    assert qq_bot.main() == 7
    assert len(worker_type.instances) == 1
    assert calls[-2:] == ["run", "stop"]


def test_main_uses_no_async_worker_thread_when_disabled(configure_qq_entry, monkeypatch):
    cfg = configure_qq_entry

    @contextmanager
    def store_context():
        yield

    core = SimpleNamespace(store=store_context(), config=cfg)
    busy = lambda: False
    gateway = SimpleNamespace(coordinator=SimpleNamespace(is_busy=busy), run=lambda: 7, stop=lambda: None)
    monkeypatch.setattr(qq_bot, "build_core", lambda: core)
    monkeypatch.setattr(qq_bot, "_configure_logging", lambda cfg: None)
    monkeypatch.setattr(qq_bot, "QQGateway", lambda *args: gateway)
    monkeypatch.setattr(qq_bot, "start_idle_digest", lambda core, *, is_busy: threading.Event())
    assert qq_bot.main() == 7
    assert [thread.name for thread in threading.enumerate() if thread.name == "companion-async-worker"] == []


@pytest.mark.parametrize("interrupted", [False, True])
def test_main_starts_and_stops_purify_drain_timer_when_pager_present(entry_harness, monkeypatch, interrupted):
    core, calls, _, gateway_box, _ = entry_harness
    pager = SimpleNamespace(periodic_drain=lambda: (0, 0))
    core.pager = pager
    gateway_box["interrupt"] = interrupted
    events = []

    class FakeTimerStop:
        def set(self):
            events.append("timer.stop")

    monkeypatch.setattr(
        qq_bot, "_bind_profile_backup", lambda c, w: events.append("bind_backup")
    )
    monkeypatch.setattr(
        qq_bot, "_start_purify_drain_timer",
        lambda actual_pager: (events.append(("timer.start", actual_pager is pager)), FakeTimerStop())[1],
    )

    result = qq_bot.main()
    assert result == (0 if interrupted else 7)
    assert events == ["bind_backup", ("timer.start", True), "timer.stop"]
    assert calls[-1] == "stop"


def test_qq_assembly_ast_guards(repo_root):
    qq_source = ast.parse((repo_root / "app" / "qq_bot.py").read_text(encoding="utf-8"))
    gateway_source = ast.parse((repo_root / "app" / "adapters" / "qq_gateway.py").read_text(encoding="utf-8"))
    main = next(node for node in qq_source.body if isinstance(node, ast.FunctionDef) and node.name == "main")
    workers = [node for node in ast.walk(main) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "AsyncWorker"]
    assert len(workers) == 1
    assert not any(isinstance(keyword.value, ast.Lambda) for keyword in workers[0].keywords if keyword.arg == "is_busy")
    finally_node = next(node for node in ast.walk(main) if isinstance(node, ast.Try) and node.finalbody and any(isinstance(child, ast.Expr) and isinstance(child.value, ast.Call) and isinstance(child.value.func, ast.Attribute) and child.value.func.attr == "stop" for child in node.finalbody))
    finally_body = finally_node.finalbody
    stop_index = next(i for i, node in enumerate(finally_body) if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute) and node.value.func.attr == "stop")
    lifecycle_if = finally_body[stop_index + 1]
    assert isinstance(lifecycle_if, ast.If)
    assert isinstance(lifecycle_if.test, ast.Compare)
    assert len(lifecycle_if.body) == 2
    assert [node.value.func.attr for node in lifecycle_if.body if isinstance(node, ast.Expr)] == ["lifecycle", "lifecycle"]
    assert isinstance(next(node for node in ast.walk(finally_node.body[0]) if isinstance(node, ast.Call)), ast.Call)
    coordinator_calls = [node for node in ast.walk(gateway_source) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "TurnCoordinator"]
    assert len(coordinator_calls) == 1
    keywords = {keyword.arg: keyword.value for keyword in coordinator_calls[0].keywords}
    assert set(("gate", "inject", "host", "lifecycle")) <= set(keywords)
    for name in ("gate", "inject", "host", "lifecycle"):
        value = keywords[name]
        assert isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "getattr"
        assert isinstance(value.args[0], ast.Name) and value.args[0].id == "core"
        assert isinstance(value.args[1], ast.Constant) and value.args[1].value == ("mod_host" if name == "host" else name)
