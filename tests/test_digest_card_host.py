"""Stage 1：宿主通用夜间挂卡钩子的公开行为测试（`bind_digest_card` → `register_digest_card`）。

被测公开契约（只依赖 ModHost 的公开加载与启动入口，不绑定任何新增私有方法名）：

* 声明了 ``bind_digest_card(register)`` 的已启用 Mod 称为**挂卡方**；声明了
  ``register_digest_card(slot, prompt_fragment, schema) -> bool`` 的已启用 Mod 称为**注册方**。
* 宿主只在**进程启动**时接线：``host.call_hook("on_process_start")`` 先让所有 Mod 的
  ``on_process_start`` 全部返回，之后才把注册方的公开注册回调交给每个挂卡方。
* 挂卡方 / 注册方任一侧缺失、宿主关闭（``mod_host.enabled: false``）→ 零注入、零行为变更。
* 单个挂卡方抛异常、注册方拒绝（返回 False）或抛异常，都不影响其余挂卡方，
  也不污染 ``call_hook("on_process_start")`` 的返回值。
* 重复启动不会产生重复槽位。
* 内核不硬编码任何 Mod 名或业务语义：本文件全部使用 tmp_path 里的轻量假模块。
"""

from __future__ import annotations

import json
import sys

import pytest
import yaml

from app import mod_host
from app.config import load_config

_PREAMBLE = '''import json
from pathlib import Path

_EVENTS = Path({events!r})
_SLOTS = []


def _record(event, **fields):
    payload = {{"event": event, **fields}}
    with _EVENTS.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\\n")


'''

#: 挂卡方提交的 Schema 形状与真实 Mod 一致（object 根 + 禁止未声明字段）。
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["note"],
    "properties": {"note": {"type": "string", "maxLength": 200}},
}


def _registrar_source(name: str, *, reject: tuple[str, ...] = (), explode: tuple[str, ...] = ()) -> str:
    return f'''
def on_process_start():
    _record("start", mod={name!r})
    return {name + "-started"!r}


def register_digest_card(slot, prompt_fragment, schema):
    if slot in {explode!r}:
        _record("register", mod={name!r}, slot=slot, accepted=False, raised=True)
        raise RuntimeError("registrar boom")
    accepted = slot not in {reject!r}
    _record(
        "register",
        mod={name!r},
        slot=slot,
        prompt_fragment=prompt_fragment,
        schema=schema,
        accepted=accepted,
    )
    if accepted:
        _SLOTS.append(slot)
    return accepted
'''


def _binder_source(name: str, *, slot: str | None = None, fragment: str | None = None,
                   explode: bool = False, no_hook: bool = False, no_start: bool = False) -> str:
    slot = slot or f"{name}_slot"
    fragment = fragment or f"{name} fragment"
    body = ""
    if not no_start:
        body += f'''
def on_process_start():
    _record("start", mod={name!r})
    return {name + "-started"!r}
'''
    if no_hook:
        return body
    if explode:
        body += f'''
def bind_digest_card(register):
    _record("bind", mod={name!r}, callable=callable(register))
    raise RuntimeError("binder boom")
'''
        return body
    body += f'''
def bind_digest_card(register):
    _record("bind", mod={name!r}, callable=callable(register))
    if not callable(register):
        return False
    return bool(register({slot!r}, {fragment!r}, {SCHEMA!r}))
'''
    return body


def _plain_source(name: str) -> str:
    return f'''
def on_process_start():
    _record("start", mod={name!r})
    return {name + "-started"!r}
'''


def _events(path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _names(events: list[dict], event: str) -> list[str]:
    return [item.get("mod") for item in events if item["event"] == event]


def _accepted_slots(events: list[dict]) -> list[str]:
    return [item["slot"] for item in events if item["event"] == "register" and item.get("accepted")]


@pytest.fixture
def build_host(tmp_path, example_yaml_path, monkeypatch):
    for name in tuple(sys.modules):
        if name == "mods" or name.startswith("mods."):
            monkeypatch.delitem(sys.modules, name)
    events = tmp_path / "events.jsonl"
    config_dir = tmp_path / "config" / "mods"

    def build(sources: dict[str, str], *, enabled: bool = True, disabled_mods: tuple[str, ...] = ()):
        config_dir.mkdir(parents=True, exist_ok=True)
        (tmp_path / "mods").mkdir(exist_ok=True)
        for name, body in sources.items():
            package = tmp_path / "mods" / name
            package.mkdir(parents=True, exist_ok=True)
            (package / "__init__.py").write_text(
                _PREAMBLE.format(events=str(events)) + body, encoding="utf-8"
            )
            (config_dir / f"{name}.yaml").write_text(
                yaml.safe_dump({"enabled": name not in disabled_mods, "module": f"mods.{name}"}), encoding="utf-8"
            )
        raw = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
        raw["mod_host"]["enabled"] = enabled
        (tmp_path / "config.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
        return mod_host.ModHost(tmp_path, load_config("config.yaml", repo_root=tmp_path))

    yield build, events
    for name in tuple(sys.modules):
        if name == "mods" or name.startswith("mods."):
            sys.modules.pop(name, None)


def test_binder_gets_registrar_callback_only_after_every_start_hook(build_host):
    build, events_path = build_host
    host = build({
        "alpha_binder": _binder_source("alpha_binder"),
        "zeta_registrar": _registrar_source("zeta_registrar"),
    })

    # 加载阶段零注入：只有启动入口才接线。
    assert _events(events_path) == []

    results = host.call_hook("on_process_start")
    events = _events(events_path)

    assert results == ("alpha_binder-started", "zeta_registrar-started")
    starts = [index for index, item in enumerate(events) if item["event"] == "start"]
    first_bind = next(index for index, item in enumerate(events) if item["event"] == "bind")
    assert starts and max(starts) < first_bind
    assert _names(events, "bind") == ["alpha_binder"]
    assert [item["callable"] for item in events if item["event"] == "bind"] == [True]
    assert _accepted_slots(events) == ["alpha_binder_slot"]


def test_registrar_receives_slot_fragment_and_schema_verbatim(build_host):
    build, events_path = build_host
    host = build({
        "alpha_binder": _binder_source("alpha_binder", slot="shelf_slot", fragment="只提取已确认的作品"),
        "zeta_registrar": _registrar_source("zeta_registrar"),
    })
    host.call_hook("on_process_start")

    registered = [item for item in _events(events_path) if item["event"] == "register"]
    assert len(registered) == 1
    assert registered[0]["slot"] == "shelf_slot"
    assert registered[0]["prompt_fragment"] == "只提取已确认的作品"
    assert registered[0]["schema"] == SCHEMA


@pytest.mark.parametrize("registrar_first", [False, True])
def test_load_order_does_not_change_the_connection(build_host, registrar_first):
    build, events_path = build_host
    if registrar_first:
        sources = {
            "alpha_registrar": _registrar_source("alpha_registrar"),
            "zeta_binder": _binder_source("zeta_binder"),
        }
        expected = ["zeta_binder_slot"]
    else:
        sources = {
            "alpha_binder": _binder_source("alpha_binder"),
            "zeta_registrar": _registrar_source("zeta_registrar"),
        }
        expected = ["alpha_binder_slot"]
    host = build(sources)
    host.call_hook("on_process_start")

    events = _events(events_path)
    assert _accepted_slots(events) == expected
    assert len(_names(events, "bind")) == 1


def test_every_binder_is_connected(build_host):
    build, events_path = build_host
    host = build({
        "alpha_binder": _binder_source("alpha_binder"),
        "beta_binder": _binder_source("beta_binder"),
        "zeta_registrar": _registrar_source("zeta_registrar"),
    })
    host.call_hook("on_process_start")

    events = _events(events_path)
    assert sorted(_names(events, "bind")) == ["alpha_binder", "beta_binder"]
    assert sorted(_accepted_slots(events)) == ["alpha_binder_slot", "beta_binder_slot"]


def test_one_failing_binder_does_not_stop_the_others(build_host):
    build, events_path = build_host
    host = build({
        "alpha_binder": _binder_source("alpha_binder", explode=True),
        "beta_binder": _binder_source("beta_binder"),
        "zeta_registrar": _registrar_source("zeta_registrar"),
    })
    results = host.call_hook("on_process_start")

    events = _events(events_path)
    assert sorted(_names(events, "bind")) == ["alpha_binder", "beta_binder"]
    assert _accepted_slots(events) == ["beta_binder_slot"]
    # 启动钩子返回值不被挂卡结果污染。
    assert results == ("alpha_binder-started", "beta_binder-started", "zeta_registrar-started")


def test_rejected_registration_does_not_stop_the_others(build_host):
    build, events_path = build_host
    host = build({
        "alpha_binder": _binder_source("alpha_binder"),
        "beta_binder": _binder_source("beta_binder"),
        "zeta_registrar": _registrar_source("zeta_registrar", reject=("alpha_binder_slot",)),
    })
    host.call_hook("on_process_start")

    events = _events(events_path)
    assert sorted(_names(events, "bind")) == ["alpha_binder", "beta_binder"]
    assert _accepted_slots(events) == ["beta_binder_slot"]
    rejected = [item for item in events if item["event"] == "register" and not item["accepted"]]
    assert [item["slot"] for item in rejected] == ["alpha_binder_slot"]


def test_raising_registrar_does_not_stop_the_others(build_host):
    build, events_path = build_host
    host = build({
        "alpha_binder": _binder_source("alpha_binder"),
        "beta_binder": _binder_source("beta_binder"),
        "zeta_registrar": _registrar_source("zeta_registrar", explode=("alpha_binder_slot",)),
    })
    results = host.call_hook("on_process_start")

    events = _events(events_path)
    assert sorted(_names(events, "bind")) == ["alpha_binder", "beta_binder"]
    assert _accepted_slots(events) == ["beta_binder_slot"]
    assert results == ("alpha_binder-started", "beta_binder-started", "zeta_registrar-started")


def test_repeated_start_never_duplicates_slots(build_host):
    build, events_path = build_host
    host = build({
        "alpha_binder": _binder_source("alpha_binder"),
        "beta_binder": _binder_source("beta_binder"),
        "zeta_registrar": _registrar_source("zeta_registrar"),
    })
    host.call_hook("on_process_start")
    host.call_hook("on_process_start")

    slots = _accepted_slots(_events(events_path))
    assert sorted(slots) == ["alpha_binder_slot", "beta_binder_slot"]
    assert len(slots) == len(set(slots))
    assert _names(_events(events_path), "start") == ["alpha_binder", "beta_binder", "zeta_registrar"] * 2


def test_only_successful_pairs_are_skipped_until_stop(build_host):
    build, events_path = build_host
    host = build({
        "alpha_binder": _binder_source("alpha_binder"),
        "beta_registrar": _registrar_source("beta_registrar"),
        "zeta_registrar": _registrar_source("zeta_registrar", reject=("alpha_binder_slot",)),
    })
    host.call_hook("on_process_start")
    host.call_hook("on_process_start")
    assert _names(_events(events_path), "register") == ["beta_registrar", "zeta_registrar", "zeta_registrar"]

    host.call_hook("on_process_stop")
    host.call_hook("on_process_start")
    assert _accepted_slots(_events(events_path)) == ["alpha_binder_slot"] * 2
    host.close()
    host.call_hook("on_process_start")
    assert _accepted_slots(_events(events_path)) == ["alpha_binder_slot"] * 2


def test_reload_keeps_live_pairs_and_reconnects_returning_or_replaced_modules(build_host):
    build, events_path = build_host
    host = build({
        "alpha_binder": _binder_source("alpha_binder"),
        "beta_binder": _binder_source("beta_binder"),
        "zeta_registrar": _registrar_source("zeta_registrar"),
    })
    host.call_hook("on_process_start")
    host.mod_config_path("beta_binder").write_text(yaml.safe_dump({
        "enabled": True, "module": "mods.beta_binder", "requires": ["beta"],
    }), encoding="utf-8")
    host.set_capabilities(frozenset({"other"}))
    assert "beta_binder" not in host.mods()
    host.set_capabilities(frozenset({"beta"}))
    assert _accepted_slots(_events(events_path)) == ["alpha_binder_slot", "beta_binder_slot"]
    host.call_hook("on_process_start")
    assert _names(_events(events_path), "bind") == ["alpha_binder", "beta_binder", "beta_binder"]

    sys.modules.pop("mods.zeta_registrar")
    host.set_capabilities(frozenset({"beta", "other"}))
    host.call_hook("on_process_start")
    assert _accepted_slots(_events(events_path)) == [
        "alpha_binder_slot", "beta_binder_slot", "beta_binder_slot", "alpha_binder_slot", "beta_binder_slot",
    ]


def test_missing_registrar_means_zero_injection(build_host):
    build, events_path = build_host
    host = build({
        "alpha_binder": _binder_source("alpha_binder"),
        "zeta_plain": _plain_source("zeta_plain"),
    })
    results = host.call_hook("on_process_start")

    events = _events(events_path)
    assert [item["event"] for item in events] == ["start", "start"]
    assert _names(events, "bind") == []
    assert results == ("alpha_binder-started", "zeta_plain-started")


def test_disabled_registrar_leaves_enabled_binder_unconnected(build_host):
    build, events_path = build_host
    host = build({
        "alpha_binder": _binder_source("alpha_binder"),
        "zeta_registrar": _registrar_source("zeta_registrar"),
    }, disabled_mods=("zeta_registrar",))

    assert set(host.mods()) == {"alpha_binder"}
    assert host.call_hook("on_process_start") == ("alpha_binder-started",)
    assert _events(events_path) == [{"event": "start", "mod": "alpha_binder"}]


def test_missing_binder_means_zero_injection(build_host):
    build, events_path = build_host
    host = build({
        "alpha_plain": _plain_source("alpha_plain"),
        "zeta_registrar": _registrar_source("zeta_registrar"),
    })
    results = host.call_hook("on_process_start")

    events = _events(events_path)
    assert [item["event"] for item in events] == ["start", "start"]
    assert _accepted_slots(events) == []
    assert results == ("alpha_plain-started", "zeta_registrar-started")


def test_mod_without_the_hook_is_never_offered_a_callback(build_host):
    build, events_path = build_host
    host = build({
        "alpha_binder": _binder_source("alpha_binder"),
        "beta_nohook": _binder_source("beta_nohook", no_hook=True),
        "zeta_registrar": _registrar_source("zeta_registrar"),
    })
    host.call_hook("on_process_start")

    events = _events(events_path)
    assert _names(events, "bind") == ["alpha_binder"]
    assert _accepted_slots(events) == ["alpha_binder_slot"]


def test_binder_without_start_hook_is_still_connected_after_the_others(build_host):
    build, events_path = build_host
    host = build({
        "alpha_binder": _binder_source("alpha_binder", no_start=True),
        "zeta_registrar": _registrar_source("zeta_registrar"),
    })
    results = host.call_hook("on_process_start")

    events = _events(events_path)
    assert results == ("zeta_registrar-started",)
    assert _names(events, "bind") == ["alpha_binder"]
    assert _accepted_slots(events) == ["alpha_binder_slot"]


def test_disabled_host_injects_nothing(build_host):
    build, events_path = build_host
    host = build({
        "alpha_binder": _binder_source("alpha_binder"),
        "zeta_registrar": _registrar_source("zeta_registrar"),
    }, enabled=False)

    assert host.mods() == {}
    assert host.call_hook("on_process_start") == ()
    assert _events(events_path) == []
