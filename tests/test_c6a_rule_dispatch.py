"""CC-11: the host scans one turn once and dispatches owner-local immutable hits.

Every mod below is a real local package declared under ``tmp_path`` and bound through the
production loader, exactly like ``tests/test_c6a_rule_host.py``.  No model, no network and no
repository data are touched.
"""

import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import AsyncWorkerCfg, ModHostCfg
from app.mod_host import ModHost, TurnInfo
from app.rule_matcher import RuleHit, RuleMatcher


# --- mod sources -------------------------------------------------------------

_RECORDING = '''
records = []

def _note(entry):
    sink = globals().get("sink")
    (records if sink is None else sink).append(entry)

def bind_rules(rules):
    global handle
    handle = rules

def get_rules():
    return handle

def on_rule_hits(turn, hits):
    _note(("hits", turn, hits))
    after = globals().get("after_hits")
    if after is not None:
        after()

def on_turn_start(turn):
    _note(("turn_start", turn))
    return "started"
'''

_FAILING = '''
records = []

def bind_rules(rules):
    global handle
    handle = rules

def get_rules():
    return handle

def on_rule_hits(turn, hits):
    records.append(("hits", turn, hits))
    raise {exc}("broken rule callback")

def on_turn_start(turn):
    records.append(("turn_start", turn))
    return "started"
'''

_NO_HOOK = '''
records = []
probed = []

def bind_rules(rules):
    global handle
    handle = rules

def get_rules():
    return handle

def on_turn_start(turn):
    records.append(("turn_start", turn))
    return "started"

def __getattr__(name):
    probed.append(name)
    raise AttributeError(name)
'''


@pytest.fixture
def declare(tmp_path, monkeypatch):
    # The loader validates cached package origins against the temporary root.
    for key in tuple(sys.modules):
        if key == "mods" or key.startswith("mods."):
            monkeypatch.delitem(sys.modules, key)
    directory = tmp_path / ModHostCfg(enabled=True).config_dir
    directory.mkdir(parents=True)

    def add(name, source=_RECORDING):
        package = tmp_path / "mods" / name
        package.mkdir(parents=True)
        (package / "__init__.py").write_text(source, encoding="utf-8")
        declaration = directory / f"{name}.yaml"
        declaration.write_text(f"enabled: true\nmodule: mods.{name}\n", encoding="utf-8")
        return declaration

    yield add
    for key in tuple(sys.modules):
        if key == "mods" or key.startswith("mods."):
            sys.modules.pop(key)


def _host(root, *, enabled=True):
    return ModHost(root, SimpleNamespace(
        mod_host=ModHostCfg(enabled=enabled), async_worker=AsyncWorkerCfg(enabled=False)
    ))


def _module(name):
    return sys.modules[f"mods.{name}"]


def _rules(name):
    """The live handle the production bind_rules hook stored on the loaded module."""
    return _module(name).handle


def _kinds(module):
    return [entry[0] for entry in module.records]


def _hits(module):
    return [entry[2] for entry in module.records if entry[0] == "hits"]


def _turn(text, *, msg_id=1, now=1):
    return TurnInfo(msg_ids=(msg_id,), text=text, now=now)


def _summary(hits):
    return sorted((hit.owner, hit.rule_id, hit.carried, hit.fragment) for hit in hits)


# --- positive dispatch -------------------------------------------------------

def test_hits_reach_only_their_owner_before_the_lifecycle_callback(tmp_path, declare):
    declare("alpha")
    declare("beta")
    host = _host(tmp_path)
    assert _rules("alpha").register("topic", keywords=("天气",)) is True
    assert _rules("beta").register("topic", keywords=("编号",)) is True

    order = []
    _module("alpha").sink = order
    _module("beta").sink = order
    turn = _turn("今天天气不错", msg_id=7)

    assert host.call_hook("on_turn_start", turn) == ("started", "started")
    # One scan, delivered before any ordinary on_turn_start callback of any mod.
    assert [entry[0] for entry in order] == ["hits", "turn_start", "turn_start"]

    kind, seen_turn, hits = order[0]
    assert kind == "hits"
    assert seen_turn is turn
    assert type(hits) is tuple
    assert hits == (RuleHit("alpha", "topic", False, "天气"),)
    assert all(isinstance(hit, RuleHit) for hit in hits)
    with pytest.raises(TypeError):
        hits[0] = None
    with pytest.raises(AttributeError):
        hits[0].carried = True
    # The peer owns a live rule but no hit this turn: exactly one delivery happened.
    assert sum(1 for entry in order if entry[0] == "hits") == 1


def test_one_scan_per_turn_advances_carry_windows_exactly_once(tmp_path, declare):
    declare("alpha")
    host = _host(tmp_path)
    assert _rules("alpha").register("topic", keywords=("红",), carry_turns=2) is True
    module = _module("alpha")

    for index, text in enumerate(("红", "继续", "继续", "结束")):
        assert host.call_hook("on_turn_start", _turn(text, msg_id=index)) == ("started",)

    # A second scan per turn would have expired the window one turn too early.
    assert _hits(module) == [
        (RuleHit("alpha", "topic", False, "红"),),
        (RuleHit("alpha", "topic", True),),
        (RuleHit("alpha", "topic", True),),
    ]
    assert _kinds(module) == ["hits", "turn_start"] * 3 + ["turn_start"]


def test_direct_hits_carry_the_fragment_and_carried_hits_do_not(tmp_path, declare):
    declare("alpha")
    host = _host(tmp_path)
    assert _rules("alpha").register("number", regexes=(r"编号[0-9]",), carry_turns=1) is True
    module = _module("alpha")

    host.call_hook("on_turn_start", _turn("帮我查编号3"))
    host.call_hook("on_turn_start", _turn("继续说"))

    direct, carried = _hits(module)
    assert direct == (RuleHit("alpha", "number", False, "编号3"),)
    assert direct[0].fragment in "帮我查编号3"
    assert carried == (RuleHit("alpha", "number", True),)
    assert carried[0].fragment is None
    # The window is now exhausted: the next turn dispatches nothing at all.
    host.call_hook("on_turn_start", _turn("结束"))
    assert len(_hits(module)) == 2
    assert _kinds(module) == ["hits", "turn_start", "hits", "turn_start", "turn_start"]


def test_multiple_rules_and_owners_stay_isolated(tmp_path, declare):
    declare("alpha")
    declare("beta")
    host = _host(tmp_path)
    assert _rules("alpha").register("topic", keywords=("红",)) is True
    assert _rules("alpha").register("number", regexes=(r"编号[0-9]",)) is True
    assert _rules("beta").register("topic", keywords=("蓝",)) is True

    host.call_hook("on_turn_start", _turn("红色、蓝色，还有编号3"))

    alpha_hits, = _hits(_module("alpha"))
    beta_hits, = _hits(_module("beta"))
    assert _summary(alpha_hits) == [
        ("alpha", "number", False, "编号3"),
        ("alpha", "topic", False, "红"),
    ]
    assert _summary(beta_hits) == [("beta", "topic", False, "蓝")]
    assert all(hit.owner == "alpha" for hit in alpha_hits)
    assert all(hit.owner == "beta" for hit in beta_hits)


def test_turn_without_hits_dispatches_nothing(tmp_path, declare):
    declare("alpha")
    host = _host(tmp_path)
    assert _rules("alpha").register("topic", keywords=("红",)) is True
    module = _module("alpha")

    assert host.call_hook("on_turn_start", _turn("晴天")) == ("started",)
    assert _kinds(module) == ["turn_start"]
    assert _hits(module) == []


# --- hot update / revocation -------------------------------------------------

def test_dynamic_register_and_unregister_take_effect_on_the_next_turn(tmp_path, declare):
    declare("alpha")
    host = _host(tmp_path)
    rules = _rules("alpha")
    module = _module("alpha")

    host.call_hook("on_turn_start", _turn("甲"))
    assert _hits(module) == []

    assert rules.register("first", keywords=("甲",)) is True
    host.call_hook("on_turn_start", _turn("甲"))
    assert _hits(module) == [(RuleHit("alpha", "first", False, "甲"),)]

    assert rules.register("second", regexes=(r"编号[0-9]",)) is True
    host.call_hook("on_turn_start", _turn("甲和编号3"))
    assert _summary(_hits(module)[-1]) == [
        ("alpha", "first", False, "甲"),
        ("alpha", "second", False, "编号3"),
    ]

    assert rules.unregister("first") is True
    host.call_hook("on_turn_start", _turn("甲和编号3"))
    assert _hits(module)[-1] == (RuleHit("alpha", "second", False, "编号3"),)

    assert rules.unregister("second") is True
    before = len(module.records)
    assert host.call_hook("on_turn_start", _turn("甲和编号3")) == ("started",)
    assert _kinds(module)[before:] == ["turn_start"]


def test_close_revokes_dispatch_but_keeps_the_lifecycle(tmp_path, declare, caplog):
    declare("alpha")
    host = _host(tmp_path)
    rules = _rules("alpha")
    assert rules.register("topic", keywords=("红",)) is True
    module = _module("alpha")

    host.call_hook("on_turn_start", _turn("红"))
    assert len(_hits(module)) == 1

    caplog.set_level(logging.DEBUG)
    host.close()
    assert rules.register("topic", keywords=("红",)) is False
    assert rules.unregister("topic") is False
    before = len(module.records)
    assert host.call_hook("on_turn_start", _turn("红")) == ("started",)
    assert _kinds(module)[before:] == ["turn_start"]
    assert not caplog.records


def test_reload_drops_the_stale_generation_and_dispatches_the_new_one(tmp_path, declare):
    declare("alpha")
    host = _host(tmp_path)
    old = _rules("alpha")
    assert old.register("topic", keywords=("旧",)) is True
    host.call_hook("on_turn_start", _turn("旧"))
    assert len(_hits(_module("alpha"))) == 1

    host.set_capabilities(frozenset({"v2"}))
    module = _module("alpha")
    current = _rules("alpha")
    assert current is not old
    assert old.register("topic", keywords=("旧",)) is False
    assert old.unregister("topic") is False

    module.records.clear()
    host.call_hook("on_turn_start", _turn("旧"))
    assert _hits(module) == []

    assert current.register("topic", keywords=("新",)) is True
    host.call_hook("on_turn_start", _turn("旧和新"))
    assert _hits(module) == [(RuleHit("alpha", "topic", False, "新"),)]


def test_disabled_declaration_unloads_the_owner_rules(tmp_path, declare):
    declaration = declare("alpha")
    declare("beta")
    host = _host(tmp_path)
    alpha = _rules("alpha")
    assert alpha.register("topic", keywords=("红",)) is True
    assert _rules("beta").register("topic", keywords=("蓝",)) is True

    declaration.write_text("enabled: false\nmodule: mods.alpha\n", encoding="utf-8")
    host.set_capabilities(frozenset({"off"}))
    assert set(host.mods()) == {"beta"}
    assert alpha.register("topic", keywords=("红",)) is False
    # The surviving peer rebinds a fresh handle and keeps its own rules.
    assert _rules("beta").register("topic", keywords=("蓝",)) is True

    host.call_hook("on_turn_start", _turn("红和蓝"))
    assert _hits(_module("beta")) == [(RuleHit("beta", "topic", False, "蓝"),)]
    assert _hits(_module("alpha")) == []


def test_callback_that_closes_the_host_stops_stale_delivery(tmp_path, declare):
    declare("alpha")
    declare("beta")
    host = _host(tmp_path)
    assert _rules("alpha").register("topic", keywords=("红",)) is True
    assert _rules("beta").register("topic", keywords=("蓝",)) is True
    _module("alpha").after_hits = host.close

    assert host.call_hook("on_turn_start", _turn("红和蓝")) == ("started", "started")
    assert _hits(_module("alpha")) == [(RuleHit("alpha", "topic", False, "红"),)]
    # The generation captured before the callback is retired: the peer is never mis-delivered.
    assert _hits(_module("beta")) == []


# --- failure isolation -------------------------------------------------------

def test_single_pattern_failure_preserves_peer_carry_reset(tmp_path, declare, monkeypatch, caplog):
    declare("alpha")
    declare("beta")
    host = _host(tmp_path)
    scanned = []
    pattern = "私有模式"
    detail = "内部异常详情"

    def first_match(text):
        scanned.append(text)
        if len(scanned) == 1:
            raise RuntimeError(f"{detail}: {pattern} / {text}")
        return None

    # Replace only alpha's compiled pattern, not the scan or the host dispatch.
    with monkeypatch.context() as patch:
        patch.setattr("app.rule_matcher.compile_patterns",
                      lambda **kwargs: SimpleNamespace(first_match=first_match))
        assert _rules("alpha").register("topic", keywords=(pattern,)) is True
    assert _rules("beta").register("topic", keywords=("蓝",), carry_turns=2) is True

    texts = ("私有输入蓝", "追问", "又见蓝", "继续一", "继续二", "到期")
    turns = [_turn(text, msg_id=i) for i, text in enumerate(texts, 1)]
    caplog.set_level(logging.DEBUG)
    caplog.clear()
    for turn in turns:
        assert host.call_hook("on_turn_start", turn) == ("started", "started")
        assert [record.levelno for record in caplog.records] == [logging.ERROR]

    assert scanned == list(texts)
    assert _module("alpha").records == [("turn_start", turn) for turn in turns]
    direct = RuleHit("beta", "topic", False, "蓝")
    carried = RuleHit("beta", "topic", True)
    expected = []
    for turn, hit in zip(turns, (direct, carried, direct, carried, carried, None), strict=True):
        if hit is not None:
            expected.append(("hits", turn, (hit,)))
        expected.append(("turn_start", turn))
    assert _module("beta").records == expected
    assert caplog.records[0].exc_info is None
    for private in ("私有输入", pattern, detail, "蓝"):
        assert private not in caplog.text


@pytest.mark.parametrize("failure", [RuntimeError, SystemExit], ids=["error", "system-exit"])
def test_scan_failure_never_breaks_the_turn(tmp_path, declare, monkeypatch, caplog, failure):
    declare("alpha")
    host = _host(tmp_path)
    assert _rules("alpha").register("topic", keywords=("红",)) is True
    module = _module("alpha")

    def boom(self, text):
        raise failure("broken scan")

    monkeypatch.setattr(RuleMatcher, "scan_turn", boom)
    caplog.set_level(logging.DEBUG)
    assert host.call_hook("on_turn_start", _turn("红")) == ("started",)
    assert _hits(module) == []
    assert _kinds(module) == ["turn_start"]
    assert [record.levelno for record in caplog.records] == [logging.ERROR]


@pytest.mark.parametrize("failure", [RuntimeError, SystemExit], ids=["error", "system-exit"])
def test_failing_callback_does_not_block_peers_or_the_turn(tmp_path, declare, caplog, failure):
    declare("alpha", _FAILING.replace("{exc}", failure.__name__))
    declare("beta")
    host = _host(tmp_path)
    assert _rules("alpha").register("topic", keywords=("红",)) is True
    assert _rules("beta").register("topic", keywords=("蓝",)) is True

    caplog.set_level(logging.DEBUG)
    assert host.call_hook("on_turn_start", _turn("红和蓝")) == ("started", "started")
    assert _hits(_module("alpha")) == [(RuleHit("alpha", "topic", False, "红"),)]
    assert _hits(_module("beta")) == [(RuleHit("beta", "topic", False, "蓝"),)]
    assert [record.levelno for record in caplog.records] == [logging.ERROR]


def test_missing_explicit_hook_never_probes_module_getattr(tmp_path, declare):
    declare("alpha", _NO_HOOK)
    host = _host(tmp_path)
    assert _rules("alpha").register("topic", keywords=("红",)) is True
    module = _module("alpha")
    module.probed.clear()

    assert host.call_hook("on_turn_start", _turn("红")) == ("started",)
    assert _kinds(module) == ["turn_start"]
    assert "on_rule_hits" not in module.probed


def test_other_hooks_and_malformed_turns_never_scan(tmp_path, declare, monkeypatch):
    declare("alpha")
    host = _host(tmp_path)
    assert _rules("alpha").register("topic", keywords=("红",)) is True
    module = _module("alpha")
    scanned = []

    def track(self, text):
        scanned.append(text)
        return ()

    monkeypatch.setattr(RuleMatcher, "scan_turn", track)
    turn = _turn("红")

    assert host.call_hook("on_turn_end", turn) == ()
    assert host.call_hook("on_turn_start", "不是 TurnInfo") == ("started",)
    assert host.call_hook("on_turn_start", TurnInfo(msg_ids=(1,), text=None, now=1)) == ("started",)
    assert scanned == []
    assert _hits(module) == []


# --- closed / rule-free paths ------------------------------------------------

def test_zero_rules_is_scan_free_log_free_and_io_free(tmp_path, declare, monkeypatch, caplog):
    declare("alpha")
    host = _host(tmp_path)
    module = _module("alpha")

    def explode(*args, **kwargs):
        raise AssertionError("the rule-free path must not scan")

    opened = []
    original_open = Path.open

    def track_open(path, *args, **kwargs):
        opened.append(path)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(RuleMatcher, "scan_turn", explode)
    monkeypatch.setattr(Path, "open", track_open)
    caplog.set_level(logging.DEBUG)

    assert host.call_hook("on_turn_start", _turn("红")) == ("started",)
    assert _kinds(module) == ["turn_start"]
    assert opened == []
    assert not caplog.records


def test_disabled_host_never_scans_or_touches_disk(tmp_path, declare, monkeypatch, caplog):
    declare("alpha")
    monkeypatch.setattr(Path, "iterdir", lambda path: pytest.fail("disabled host scanned disk"))

    def explode(*args, **kwargs):
        raise AssertionError("the disabled path must not scan")

    monkeypatch.setattr(RuleMatcher, "scan_turn", explode)
    caplog.set_level(logging.DEBUG)
    host = _host(tmp_path, enabled=False)

    assert not host.mods()
    assert host.call_hook("on_turn_start", _turn("红")) == ()
    assert "mods.alpha" not in sys.modules
    assert not caplog.records
