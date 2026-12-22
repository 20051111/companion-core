"""C7d: exercise the CLI-bound host view without running a Mod or a worker."""

import logging
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import cli_chat
from app.config import load_config
from app.hard_facts import HardFactStore
from app.mod_host import ReadOnlyViewHandle


KEY = "c7.upcoming_facts"
NOW = 1_765_121_400
HORIZON = 48 * 3600


@pytest.fixture
def assemble(tmp_path, monkeypatch):
    template = Path(__file__).resolve().parents[1] / "config.example.yaml"
    base = load_config(template, repo_root=tmp_path)
    clock = Mock(return_value=NOW)
    monkeypatch.setattr(cli_chat, "_now", clock)
    for name in ("_default_client_factory", "build_fallback_client", "AgyCliClient",
                 "OpenAICompatClient", "build_background_openai_client", "MemoryPager", "Retriever"):
        monkeypatch.setattr(cli_chat, name, lambda *a, **kw: SimpleNamespace())
    cores = []

    def build(*, enabled=True, backend="agy_cli"):
        cfg = replace(
            base, c7_enabled=enabled, c7e_enabled=False,
            mod_host=replace(base.mod_host, enabled=True, backend=""),
            media=replace(base.media, enabled=False),
            purify_backend=replace(base.purify_backend, kind=backend),
        )
        monkeypatch.setattr(cli_chat, "load_config", lambda path: cfg)
        # ContextBuilder reads the static prompt profile at construction; the isolated
        # workspace needs its own copies so no real memory/ file is ever touched.
        memory = tmp_path / "memory"
        memory.mkdir(parents=True, exist_ok=True)
        (memory / "SOUL.md").write_text("# SOUL\n", encoding="utf-8")
        (memory / "USER.md").write_text("# USER\n", encoding="utf-8")
        core = cli_chat.build_core(tmp_path / "config.yaml", embedder=object())
        cores.append(core)
        core._now = clock
        return core, ReadOnlyViewHandle(core.mod_host), clock

    yield build
    for core in cores:
        core.mod_host.close()
        core.store.close()


def _add(facts, offset, *, valid_until=None):
    return facts.upsert(
        kind="日程约定", text=f"日程 {offset}", now=NOW - 100,
        target_time=NOW + offset, valid_until=valid_until, source_msg_ids=[1],
    )


def test_disabled_skips_io_clock_and_logs(assemble, monkeypatch, caplog):
    core, view, clock = assemble(enabled=False)
    clock.reset_mock()
    probes = []
    for owner, name in ((core.store, "_require_open"), (core.store, "get_state"),
                        (sqlite3, "connect"), (HardFactStore, "upcoming")):
        probe = Mock(side_effect=AssertionError(name))
        monkeypatch.setattr(owner, name, probe)
        probes.append(probe)
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        assert view.system_state(KEY) == ()
    for probe in probes:
        probe.assert_not_called()
    clock.assert_not_called()
    assert not caplog.records


@pytest.mark.parametrize("backend", ["agy_cli", "openai"])
def test_snapshot_is_read_only_and_independent_of_purify_backend(assemble, backend):
    core, view, _ = assemble(backend=backend)
    conn = core.store._require_open()
    facts = HardFactStore(conn)
    _add(facts, -1)
    _add(facts, 0)
    _add(facts, HORIZON + 1)
    _add(facts, 1, valid_until=NOW)
    facts.invalidate(_add(facts, 2).fact_id, now=NOW)
    boundary = _add(facts, HORIZON)
    first = _add(facts, 3)
    conn.execute("UPDATE hard_facts SET reminded = 1 WHERE fact_id = ?", (first.fact_id,))
    conn.commit()

    rows = view.system_state(KEY)
    assert isinstance(rows, tuple)
    assert rows == (
        {"fact_id": first.fact_id, "text": first.text, "target_time": NOW + 3,
         "reminded": 1, "status": "active"},
        {"fact_id": boundary.fact_id, "text": boundary.text, "target_time": NOW + HORIZON,
         "reminded": 0, "status": "active"},
    )
    with pytest.raises(TypeError):
        rows[0] = rows[1]
    with pytest.raises(TypeError):
        rows[1]["reminded"] = 1
    assert facts.get(first.fact_id).reminded == 1
    assert facts.get(boundary.fact_id).reminded == 0

    for offset in range(12, 3, -1):
        _add(facts, offset)
    conn.commit()
    latest = view.system_state(KEY)
    assert [row["target_time"] for row in latest] == list(range(NOW + 3, NOW + 11))
    assert len(rows) == 2


def test_query_failure_is_isolated_and_redacted(assemble, monkeypatch, caplog):
    _, view, _ = assemble()
    secret = "-".join(("sk", "private", "schedule"))
    query = Mock(side_effect=sqlite3.OperationalError(secret))
    monkeypatch.setattr(HardFactStore, "upcoming", query)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert view.system_state(KEY) == ()
    query.assert_called()
    assert len(caplog.records) == 1
    assert secret not in caplog.text


def test_existing_handle_contract(assemble, monkeypatch):
    core, view, _ = assemble()
    assert {name for name in dir(view) if not name.startswith("_")} == {
        "active_window", "last_recalled", "system_state",
    }
    window = [{"text": "原消息"}]
    monkeypatch.setattr(core, "raw_log", SimpleNamespace(active_window=lambda cursor: window))
    core._last_prompt = SimpleNamespace(recalled_ids=("m1", "m2"))
    core.store.set_state("ordinary", "value")
    result = view.active_window()
    assert result == tuple(window)
    assert result[0] is not window[0]
    assert view.last_recalled() == ("m1", "m2")
    assert view.system_state("ordinary") == "value"
    assert view.system_state("missing") is None
