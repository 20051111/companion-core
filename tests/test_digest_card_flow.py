"""真实 ModHost 启动挂卡 → 夜间任务 → 落盘 → 跨 Mod 回传。"""

import json
import shutil
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from app.config import load_config
from app.mod_host import ModHost
from app.rawlog import RawMessage


_OBSERVER = '''
events = []

def on_event(name, payload):
    if name == "on_night_digest_done":
        events.append(payload)
'''

_CARD_HOOK = '''
fragment = "提取双方明确约定的周末活动。"
schema = {
    "type": "object", "additionalProperties": False,
    "properties": {"activity": {"type": "string"}}, "required": ["activity"],
}
accepted = {}

def bind_digest_card(register):
    accepted["open_object"] = register("open_object", fragment, dict(schema, additionalProperties=True))
    accepted["long_prompt"] = register("long_prompt", "字" * 1601, schema)
    accepted["long_schema"] = register("long_schema", fragment, dict(schema, description="字" * 2001))
    accepted["weekend"] = register("weekend", fragment, schema)
'''


@pytest.fixture
def isolated_mods(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # 只在新导入的包上运行生命周期，保留先前模块及其注册表、运行态。
    saved = {k: v for k, v in sys.modules.items() if k == "mods" or k.startswith("mods.")}
    for key in saved:
        del sys.modules[key]
    try:
        yield
    finally:
        for key in tuple(sys.modules):
            if key == "mods" or key.startswith("mods."):
                del sys.modules[key]
        sys.modules.update(saved)


def _copy_mod(repo_root, tmp_path, name):
    target = tmp_path / "mods" / name
    target.mkdir(parents=True)
    for source in (repo_root / "mods" / name).glob("*.py"):
        shutil.copyfile(source, target / source.name)


def _make_host(tmp_path, example_yaml_path, subscribers, messages=(), *, digest_enabled=True):
    declarations = tmp_path / "config" / "mods"
    declarations.mkdir(parents=True)
    for name in (*subscribers, "night_digest"):
        declaration = {"enabled": name != "night_digest" or digest_enabled, "module": f"mods.{name}"}
        (declarations / f"{name}.yaml").write_text(yaml.safe_dump(declaration), encoding="utf-8")
    raw = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
    raw["mod_host"].update(enabled=True, config_dir=str(declarations), data_dir=str(tmp_path / "modsdata"))
    raw["async_worker"]["enabled"] = True
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
    view = SimpleNamespace(active_window=lambda: messages, last_recalled=lambda: (), system_state=lambda key: None)
    return ModHost(tmp_path, load_config("config.yaml", repo_root=tmp_path), view=view)


@pytest.mark.parametrize("digest_enabled", [True, False], ids=["mounted", "registrar-off"])
def test_real_digest_subscribers(tmp_path, repo_root, example_yaml_path, isolated_mods, monkeypatch, digest_enabled):
    subscribers = ("shared_shelf", "life_calendar")
    for name in (*subscribers, "night_digest"):
        _copy_mod(repo_root, tmp_path, name)
    host = _make_host(tmp_path, example_yaml_path, subscribers, digest_enabled=digest_enabled)
    try:
        modules = {name: sys.modules[f"mods.{name}"] for name in subscribers}
        for module in modules.values():
            monkeypatch.setattr(module, "find_repo_root", lambda source: tmp_path)
            monkeypatch.setattr(module, "bind_digest_card", Mock(wraps=module.bind_digest_card))
        if digest_enabled:
            digest = sys.modules["mods.night_digest"]
            monkeypatch.setattr(digest, "find_repo_root", lambda source: tmp_path)

        host.call_hook("on_process_start")
        for module in modules.values():
            assert module.exposed_state()
        if not digest_enabled:
            for module in modules.values():
                module.bind_digest_card.assert_not_called()
            return

        cards = {card.slot: card for card in digest.registered_cards()}
        assert set(cards) == set(subscribers)
        for name, module in modules.items():
            module.bind_digest_card.assert_called_once()
            expected = module.digest_card.build_card()
            assert cards[name].prompt_fragment == expected["prompt_fragment"].strip()
            assert cards[name].schema == expected["schema"]
    finally:
        host.call_hook("on_process_stop")
        host.close()


@pytest.mark.parametrize("with_card,manual", [(True, False), (False, False), (True, True)],
                         ids=["registered", "no-hook", "restore-manual"])
def test_digest_card_flow(tmp_path, repo_root, example_yaml_path, isolated_mods, monkeypatch, with_card, manual):
    _copy_mod(repo_root, tmp_path, "night_digest")
    probe_dir = tmp_path / "mods" / "card_probe"
    probe_dir.mkdir()
    (probe_dir / "__init__.py").write_text(_OBSERVER + (_CARD_HOOK if with_card else ""), encoding="utf-8")
    now = 1_800_000_000
    messages = (
        RawMessage(1, now - 10, "user", "我们之前讨论的周末安排，就定在周六下午一起去美术馆看展吧。", ()),
        RawMessage(2, now, "assistant", "好，那我们约好周六下午一起去美术馆看展，我记住这个安排了。", ()),
    )
    host = _make_host(tmp_path, example_yaml_path, ("card_probe",), messages)
    try:
        digest = sys.modules["mods.night_digest"]
        probe = sys.modules["mods.card_probe"]
        monkeypatch.setattr(digest, "find_repo_root", lambda source: tmp_path)
        monkeypatch.setattr(digest, "_now", lambda: now)
        if manual:
            assert digest.register_digest_card("weekend", "手工任务卡", probe.schema)
        if with_card:
            monkeypatch.setattr(probe, "bind_digest_card", Mock(wraps=probe.bind_digest_card))
        original_cards = digest.registered_cards()
        host.call_hook("on_process_start")
        if with_card:
            assert probe.accepted == {
                "open_object": False, "long_prompt": False, "long_schema": False, "weekend": True,
            }
        slots = {"weekend": {"activity": "周六下午去美术馆看展"}} if with_card else {}
        assert [card.slot for card in digest.registered_cards()] == list(slots)
        host.call_hook("on_process_start")
        if with_card:
            probe.bind_digest_card.assert_called_once()

        submit = Mock()
        factory = Mock()
        client = factory.return_value
        client.chat.return_value = {"impression": "双方讨论了周末安排。已约定周六下午一起看展。", **slots}
        digest.bind_fast_worker(submit)
        digest.bind_background_client_factory(factory)
        assert "已提交" in host.dispatch_mod_command("/night_digest", "run", is_admin=True)
        submit.assert_called_once()
        factory.assert_not_called()
        job, = submit.call_args.args
        job()

        schema = factory.call_args.kwargs["json_schema"]["properties"]["result"]
        assert set(schema["properties"]) == set(schema["required"]) == {"impression", *slots}
        prompt = client.chat.call_args.kwargs["user_text"]
        if with_card:
            assert schema["properties"]["weekend"] == probe.schema
            assert "【外部任务卡槽位 weekend】" in prompt and probe.fragment in prompt
            result = tmp_path / "modsdata" / "night_digest" / "cache" / "results" / "weekend.json"
            assert json.loads(result.read_text(encoding="utf-8")) == slots["weekend"]
        else:
            assert "【外部任务卡槽位" not in prompt
        payload, = probe.events
        assert payload["slots"] == slots
        assert payload["dropped"] == []
        assert host.peer_state("night_digest")["cursor"] == 2
    finally:
        host.call_hook("on_process_stop")
        host.close()
    assert digest.registered_cards() == original_cards
