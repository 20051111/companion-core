"""M9 Stage 3：``shared_shelf`` 宿主入口、夜间回传与失败隔离（全离线）。"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

import mods.shared_shelf as shelf_host
from mods.shared_shelf import digest_card, digest_bridge, params, rules
from mods.shared_shelf.runtime import Runtime

DONE = "on_night_digest_done"
PRIVATE = "PRIVATE_异常正文与作品名不得进入日志"


class FakeRuleHandle:
    """只实现宿主公开 ``RuleHandle`` 的 register / unregister。"""

    def __init__(self):
        self.registrations = {}
        self.unregistered = []

    def register(self, rule_id, *, keywords=(), regexes=(), carry_turns=0):
        assert regexes == ()
        self.registrations[rule_id] = (tuple(keywords), carry_turns)
        return True

    def unregister(self, rule_id):
        self.unregistered.append(rule_id)
        self.registrations.pop(rule_id, None)
        return True


class FakeView:
    def __init__(self):
        self.rows = (
            SimpleNamespace(msg_id=11, role="user", text="我在看三体，也叫它地球往事"),
            SimpleNamespace(msg_id=12, role="assistant", text="这是助手补充的回应"),
            {"msg_id": 13, "role": "user", "text": "我还想玩旷野之息"},
        )
        self.calls = 0

    def active_window(self):
        self.calls += 1
        return self.rows


def digest_item(title="三体", *, source=11, aliases=("地球往事",), category="book",
                status="watching", note="刘慈欣创作的科幻小说"):
    return {
        "title": title,
        "aliases": list(aliases),
        "category": category,
        "status": status,
        "note": note,
        "source_msg_id": source,
    }


def delivery(*items, slots=None, dropped=()):
    """与 ``night_digest`` 完成事件的公开 payload 形状一致。"""
    return {
        "trigger": "sleep",
        "at": 1_800_000_000.0,
        "start_id": 10,
        "end_id": 13,
        "impression": "",
        "slots": {digest_card.SLOT: {"items": list(items)}} if slots is None else slots,
        "dropped": list(dropped),
    }


def turn(text="聊聊地球往事", *, msg_id=21, now=1_800_000_100):
    return SimpleNamespace(msg_ids=(msg_id,), text=text, now=now)


def title_hit(*, carried=False):
    return SimpleNamespace(rule_id=rules.TITLE_RULE_ID, carried=carried, fragment=None)


@pytest.fixture
def host(monkeypatch):
    """每个用例都从干净的模块级状态开始，不接触仓库真实运行目录。"""
    shelf_host.on_process_stop()
    for name, value in (
        ("_view", None), ("_peer", None), ("_runtime", None), ("_data_dir", None),
        ("_rule_handle", None), ("_card_mounted", False), ("_hit_key", None),
        ("_hit_rules", frozenset()), ("_title_text", None), ("_inventory_categories", None),
    ):
        monkeypatch.setattr(shelf_host, name, value)
    yield shelf_host
    shelf_host.on_process_stop()


@pytest.fixture
def active(host, tmp_path, monkeypatch):
    monkeypatch.setattr(host, "find_repo_root", lambda source: tmp_path)
    handle = FakeRuleHandle()
    view = FakeView()
    host.bind_view(view)
    host.bind_rules(handle)
    host.on_process_start()
    assert host._runtime is not None
    return SimpleNamespace(
        mod=host,
        root=tmp_path,
        runtime=host._runtime,
        data_dir=tmp_path / "modsdata" / "shared_shelf",
        handle=handle,
        view=view,
    )


def add_manually(active, title="银河帝国", *, aliases=("基地系列",), now=100):
    result = active.runtime.add_item(
        title,
        aliases=aliases,
        category="书",
        status="已完成",
        note="阿西莫夫创作的科幻小说",
        now=now,
    )
    assert result.ok
    active.mod.bind_rules(active.handle)
    return result.item


# ---------------------------------------------------------------- 生命周期与公开绑定


def test_inactive_hooks_and_digest_binding_are_silent(host, tmp_path, caplog):
    register = Mock(return_value=True)
    with caplog.at_level(logging.WARNING):
        assert host.bind_digest_card(register) is False
        assert host.dynamic_blocks(turn()) == ()
        assert host.exposed_state() == {}
        assert host.scheduled_jobs() == ()
        assert host.on_rule_hits(turn(), (title_hit(),)) is None
        assert host.on_event(DONE, delivery(digest_item())) is None
        assert host._command("status") == "shared_shelf 未激活"

    register.assert_not_called()
    assert caplog.records == []
    assert not (tmp_path / "modsdata").exists()


def test_start_generates_only_tmp_params_and_registers_inventory(active):
    params_path = active.data_dir / "params.yaml"
    assert yaml.safe_load(params_path.read_text(encoding="utf-8")) == asdict(params.DEFAULTS)
    assert not (active.data_dir / "shelf.yaml").exists()
    keywords, carry = active.handle.registrations[rules.INVENTORY_RULE_ID]
    assert keywords == rules.INVENTORY_KEYWORDS
    assert carry == params.DEFAULTS.carry_turns
    assert rules.TITLE_RULE_ID not in active.handle.registrations

    ((interval, tick),) = active.mod.scheduled_jobs()
    assert interval == active.mod._TICK_SECONDS and callable(tick)
    tick()  # 仅本地刷新，无模型、无网络、无额外线程。
    assert active.mod.exposed_state()["total"] == 0


def test_bind_commands_registers_one_admin_handler(host):
    calls = []

    def register(name, handler, *, usage):
        calls.append((name, handler, usage))
        return True

    host.bind_commands(register)
    assert len(calls) == 1
    name, handler, usage = calls[0]
    assert name == "/shelf" and handler == host._command and usage == host.USAGE


def test_bind_digest_card_uses_the_public_three_argument_contract(active):
    register = Mock(return_value=True)
    assert active.mod.bind_digest_card(register) is True
    declaration = digest_card.build_card()
    register.assert_called_once_with(
        digest_card.SLOT, declaration["prompt_fragment"], declaration["schema"]
    )
    assert "已挂载" in active.mod._command("card")
    assert active.view.calls == 0  # 挂卡不读对话、不运行模型。


def test_bind_digest_card_rejection_and_failure_are_sanitized(active, caplog):
    assert active.mod.bind_digest_card(None) is False
    assert active.mod.bind_digest_card(Mock(return_value=False)) is False
    with caplog.at_level(logging.WARNING):
        assert active.mod.bind_digest_card(Mock(side_effect=RuntimeError(PRIVATE))) is False
    assert "RuntimeError" in caplog.text
    assert PRIVATE not in caplog.text
    assert "未挂载" in active.mod._command("card")


# ---------------------------------------------------------------- 夜间回传与白天可用性


def test_digest_done_persists_and_hot_reloads_title_and_alias_rules(active):
    active.mod.on_event(DONE, delivery(digest_item()))

    assert active.view.calls == 1
    items = active.runtime.items()
    assert len(items) == 1
    assert items[0].title == "三体" and items[0].aliases == ("地球往事",)
    assert items[0].note == "刘慈欣创作的科幻小说"
    assert (active.data_dir / "shelf.yaml").is_file()
    keywords, carry = active.handle.registrations[rules.TITLE_RULE_ID]
    assert {"三体", "地球往事"} <= set(keywords)
    assert carry == active.runtime.params.carry_turns

    current = turn("再聊聊地球往事")
    active.mod.on_rule_hits(current, (title_hit(),))
    (block,) = active.mod.dynamic_blocks(current)
    assert "三体" in block and "刘慈欣创作的科幻小说" in block
    assert "助手补充" not in block


def test_absent_dropped_or_unrelated_digest_preserves_manual_shelf(active, caplog):
    add_manually(active)
    shelf_path = active.data_dir / "shelf.yaml"
    before = shelf_path.read_bytes()
    valid_but_undelivered = delivery(digest_item())

    with caplog.at_level(logging.WARNING):
        assert active.mod.bind_digest_card(None) is False
        for event_name, body in (
            (DONE, None),
            (DONE, {}),
            (DONE, delivery(slots={})),
            (DONE, delivery(slots={"other": {"items": [digest_item()]}})),
            (DONE, delivery(digest_item(), dropped=[digest_card.SLOT])),
            ("on_night_digest_started", valid_but_undelivered),
        ):
            active.mod.on_event(event_name, body)

    assert shelf_path.read_bytes() == before
    assert active.view.calls == 0
    assert caplog.records == []
    current = turn("再聊聊基地系列")
    active.mod.on_rule_hits(current, (title_hit(),))
    text = "\n".join(active.mod.dynamic_blocks(current))
    assert "银河帝国" in text and "三体" not in text


def test_digest_without_view_degrades_without_overwriting_existing_shelf(active):
    add_manually(active)
    before = (active.data_dir / "shelf.yaml").read_bytes()
    active.mod.bind_view(None)
    active.mod.on_event(DONE, delivery(digest_item()))
    assert (active.data_dir / "shelf.yaml").read_bytes() == before
    assert [item.title for item in active.runtime.items()] == ["银河帝国"]


def test_exposed_state_is_json_and_limits_each_category(active, monkeypatch):
    runtime = Runtime(active.data_dir, params.Params(max_inventory_entries=1), clock=lambda: 300)
    monkeypatch.setattr(active.mod, "_runtime", runtime)
    for title, at in (("旧书", 100), ("新书", 200)):
        assert runtime.add_item(title, category="书", note="客观书籍描述", now=at).ok
    assert runtime.add_item("太空电影", category="电影", note="太空题材电影", now=250).ok

    state = active.mod.exposed_state()
    assert state["total"] == 3
    assert set(state) == {"total", "by_category"}
    assert len(state["by_category"]["book"]) == 1
    assert state["by_category"]["book"][0]["title"] == "新书"
    assert state["by_category"]["movie"][0]["title"] == "太空电影"
    assert json.loads(json.dumps(state, ensure_ascii=False)) == state


# ---------------------------------------------------------------- 钩子级失败隔离


def test_rule_hit_callback_failure_is_sanitized(active, monkeypatch, caplog):
    def broken(rule_id):
        raise RuntimeError(PRIVATE)

    monkeypatch.setattr(rules, "is_own_rule", broken)
    with caplog.at_level(logging.WARNING):
        assert active.mod.on_rule_hits(turn("私密作品名"), (title_hit(),)) is None
        assert active.mod.dynamic_blocks(turn("后续主链路仍可用", msg_id=22)) == ()
    assert "RuntimeError" in caplog.text
    assert PRIVATE not in caplog.text and "私密作品名" not in caplog.text


def test_dynamic_state_and_digest_failures_do_not_escape(active, monkeypatch, caplog):
    current = turn("私密作品名")
    monkeypatch.setattr(active.runtime, "match", Mock(side_effect=RuntimeError(PRIVATE)))
    monkeypatch.setattr(active.runtime, "exposed", Mock(side_effect=OSError(PRIVATE)))
    monkeypatch.setattr(active.runtime, "apply_digest_items", Mock(side_effect=ValueError(PRIVATE)))

    with caplog.at_level(logging.WARNING):
        active.mod.on_rule_hits(current, (title_hit(),))
        assert active.mod.dynamic_blocks(current) == ()
        assert active.mod.exposed_state() == {}
        assert active.mod.on_event(DONE, delivery(digest_item(title="夜间私密作品"))) is None

    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "RuntimeError" in messages and "OSError" in messages and "ValueError" in messages
    assert PRIVATE not in messages
    assert "私密作品名" not in messages and "夜间私密作品" not in messages
    assert not (active.data_dir / "shelf.yaml").exists()


def test_rule_and_command_registration_failures_are_sanitized(host, caplog):
    class BrokenRules:
        def register(self, *args, **kwargs):
            raise RuntimeError(PRIVATE)

    with caplog.at_level(logging.WARNING):
        host.bind_rules(BrokenRules())
        host.bind_commands(Mock(side_effect=RuntimeError(PRIVATE)))
        host.bind_commands(Mock(return_value=False))

    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "rule" in messages and "command" in messages and "RuntimeError" in messages
    assert PRIVATE not in messages


def test_direct_bridge_contract_remains_three_arguments(active):
    """入口测试同时锁定 Stage 2 的桥接签名，避免误用私有宿主接口。"""
    register = Mock(return_value=True)
    assert digest_bridge.register_card(register, digest_card.build_card()) is True
    assert register.call_args.args[0] == digest_card.SLOT
    assert len(register.call_args.args) == 3
