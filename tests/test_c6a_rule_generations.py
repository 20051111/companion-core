"""CC-11: host-bound rule handles belong to one mod and one successful load."""

from types import ModuleType, SimpleNamespace

import pytest

from app import mod_host
from app.config import AsyncWorkerCfg, ModHostCfg
from app.rule_matcher import RuleHit


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    config = SimpleNamespace(
        mod_host=ModHostCfg(enabled=True), async_worker=AsyncWorkerCfg(enabled=False)
    )
    directory = tmp_path / config.mod_host.config_dir
    directory.mkdir(parents=True)
    modules = {}

    def fake_import(root, declaration):
        return modules[declaration.name]

    monkeypatch.setattr(mod_host, "_import_mod", fake_import)

    def publish(word, *, name="demo", after_bind=None, enabled=True):
        module = ModuleType(f"mods.{name}")
        module.bindings = []
        module.generation_id = lambda: word

        def bind_rules(rules):
            accepted = rules.register("probe", keywords=[word])
            module.bindings.append((rules, accepted))
            if after_bind is not None:
                after_bind(rules)

        module.bind_rules = bind_rules
        modules[name] = module
        module.path = directory / f"{name}.yaml"
        module.path.write_text(
            f"enabled: {str(enabled).lower()}\nmodule: mods.{name}\n", encoding="utf-8"
        )
        return module

    return SimpleNamespace(publish=publish, load=lambda: mod_host.ModHost(tmp_path, config))


def _bound(module):
    (binding,) = module.bindings
    rules, accepted = binding
    assert accepted is True
    return rules


def _assert_live(rules, word, *misses, owner="demo"):
    hit = RuleHit(owner, "probe", False, word)
    assert rules.scan_history([word, *misses]) == ((hit,),) + ((),) * len(misses)


def _assert_revoked(rules, *words):
    assert rules.scan_history(words) == ()
    assert rules.unregister("probe") is False
    assert rules.register("probe", keywords=["overwrite"]) is False
    assert rules.register("extra", keywords=["late"]) is False
    assert rules.scan_history([*words, "overwrite", "late"]) == ()


@pytest.mark.parametrize("failure", [RuntimeError, SystemExit])
def test_failed_bind_revokes_partial_registration_and_preserves_peer(sandbox, failure):
    def fail(rules):
        raise failure("failed after registering probe")

    broken = sandbox.publish("partial", name="broken", after_bind=fail)
    peer = sandbox.publish("healthy")
    host = sandbox.load()
    leaked = _bound(broken)
    live = _bound(peer)
    _assert_revoked(leaked, "partial", "healthy")
    _assert_live(live, "healthy", "partial", "overwrite", "late")

    # A later successful bind of the same owner must not inherit the partial rule.
    recovered = sandbox.publish("recovered", name="broken")
    recovered.bind_rules = lambda rules: recovered.bindings.append(rules)
    host.set_capabilities(frozenset({"retry"}))
    (fresh,) = recovered.bindings
    assert fresh.scan_history(["partial"]) == ()
    assert fresh.unregister("probe") is False
    assert fresh.register("probe", keywords=["recovered"]) is True
    _assert_revoked(leaked, "partial", "recovered")
    _assert_live(fresh, "recovered", "partial", "healthy", owner="broken")


def test_reload_replaces_handle_even_for_the_same_owner_and_rule_id(sandbox):
    initial = sandbox.publish("original")
    host = sandbox.load()
    old = _bound(initial)
    _assert_live(old, "original")
    replacement = sandbox.publish("replacement")
    host.set_capabilities(frozenset({"reload"}))
    current = _bound(replacement)
    _assert_revoked(old, "original", "replacement")
    _assert_live(current, "replacement", "original", "overwrite", "late")
    assert current.unregister("probe") is True
    assert current.scan_history(["replacement", "original"]) == ()


@pytest.mark.parametrize("action", ["disable", "remove"])
def test_unloaded_mod_loses_rules_while_peer_stays_active(sandbox, action):
    initial = sandbox.publish("original")
    sandbox.publish("healthy", name="peer")
    host = sandbox.load()
    old = _bound(initial)
    _assert_live(old, "original", "healthy")
    if action == "disable":
        disabled = sandbox.publish("disabled", enabled=False)
    else:
        initial.path.unlink()
    peer = sandbox.publish("healthy", name="peer")
    host.set_capabilities(frozenset({action}))
    assert set(host.mods()) == {"peer"}
    if action == "disable":
        assert disabled.bindings == []
    _assert_revoked(old, "original", "healthy")
    _assert_live(_bound(peer), "healthy", "original", "late", owner="peer")


def test_close_revokes_current_handle_without_reload(sandbox):
    module = sandbox.publish("active")
    host = sandbox.load()
    rules = _bound(module)
    _assert_live(rules, "active")
    host.close()
    _assert_revoked(rules, "active")


def test_close_revokes_published_and_inflight_handles(sandbox):
    initial = sandbox.publish("original")
    host = sandbox.load()
    old = _bound(initial)
    _assert_live(old, "original")
    inflight = sandbox.publish("inflight", after_bind=lambda rules: host.close())
    host.set_capabilities(frozenset({"closing"}))
    for handle in (old, _bound(inflight)):
        _assert_revoked(handle, "original", "inflight")


def test_reentrant_reload_cannot_republish_superseded_rules(sandbox):
    initial = sandbox.publish("original")
    host = sandbox.load()
    nested = []
    late_results = []

    def reload_inside_bind(rules):
        nested.append(sandbox.publish("newest"))
        host.set_capabilities(frozenset({"inner"}))
        late_results.append(rules.register("probe", keywords=["late"]))

    outer = sandbox.publish("superseded", after_bind=reload_inside_bind)
    host.set_capabilities(frozenset({"outer"}))
    assert late_results == [False]
    assert host.call_hook("generation_id") == ("newest",)
    (newest,) = nested
    for stale in (_bound(initial), _bound(outer)):
        _assert_revoked(stale, "original", "superseded", "newest")
    current = _bound(newest)
    _assert_live(current, "newest", "original", "superseded", "late", "overwrite")
    assert current.register("probe", keywords=["updated"]) is True
    _assert_live(current, "updated", "newest")
