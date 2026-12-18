"""M9 验收：真实 ``ModHost`` 的默认关闭与「夜间回传 → 白天命中」离线闭环。

任务卡只通过公开 ``bind_digest_card(register)`` 显式装配；Fake 回传替代真实 LLM。
所有源码复制、声明、对话与运行数据均在 ``tmp_path``，零真实网络 / LLM / embedding。
"""
from __future__ import annotations

import sys
from dataclasses import replace
from shutil import copyfile
from types import SimpleNamespace

import pytest
import yaml

from app.config import load_config
from app.context_builder import ContextBuilder
from app.mod_host import ModHost, TurnInfo
from app.rawlog import RawMessage
from mods.night_digest import cards, digest

NAME = "shared_shelf"
NOW = 1_800_000_000
DONE = "on_night_digest_done"


class Sandbox:
    def __init__(self, root, repo):
        self.root = root
        self.repo = repo
        self.rows = []
        self.host = None

    def mount(self, *, enabled=True):
        package = self.root / "mods" / NAME
        package.mkdir(parents=True)
        for source in (self.repo / "mods" / NAME).glob("*.py"):
            copyfile(source, package / source.name)
        declaration_path = self.repo / f"config/mods/{NAME}.example.yaml"
        declaration = yaml.safe_load(declaration_path.read_text(encoding="utf-8"))
        assert declaration == {
            "enabled": False,
            "module": "mods.shared_shelf",
            "network": False,
            "snapshot_exclude": [],
        }
        if enabled:
            declaration["enabled"] = True
        target = self.root / f"config/mods/{NAME}.yaml"
        target.write_text(yaml.safe_dump(declaration, allow_unicode=True), encoding="utf-8")

        config = load_config(self.root / "config.example.yaml", repo_root=self.root)
        config = replace(
            config,
            mod_host=replace(config.mod_host, enabled=True, gate_enabled=True, inject_enabled=True),
        )
        view = SimpleNamespace(
            active_window=lambda: tuple(self.rows),
            last_recalled=lambda: (),
            system_state=lambda key: None,
        )
        self.host = ModHost(self.root, config, view=view, clock=lambda: NOW)
        self.host.call_hook("on_process_start")
        return self.host

    def module(self):
        return sys.modules[f"mods.{NAME}"]

    def command(self, argument, *, admin=True):
        return self.host.dispatch_mod_command("/shelf", argument, is_admin=admin)

    def turn(self, text):
        msg_id = len(self.rows) + 1
        self.rows.append(RawMessage(msg_id, NOW + msg_id, "user", text, ()))
        current = TurnInfo((msg_id,), text, NOW + msg_id)
        self.host.call_hook("on_turn_start", current)
        blocks = self.host.collect_dynamic_blocks(current)
        self.rows.append(RawMessage(msg_id + 1, NOW + msg_id + 1, "assistant", "Fake 回应", ()))
        return blocks

    def digest_done(self):
        self.host.publish("night_digest", DONE, {
            "trigger": "sleep",
            "at": float(NOW + 20),
            "start_id": 10,
            "end_id": 12,
            "impression": "",
            "slots": {
                "shared_shelf": {
                    "items": [{
                        "title": "三体",
                        "aliases": ["地球往事"],
                        "category": "book",
                        "status": "watching",
                        "note": "刘慈欣创作的科幻小说",
                        "source_msg_id": 11,
                    }],
                },
            },
            "dropped": [],
        })


@pytest.fixture
def box(tmp_path, repo_root, monkeypatch):
    def module_keys():
        return [
            key for key in sys.modules
            if key == "mods" or ".".join(key.split(".")[:2]) in {f"mods.{NAME}"}
        ]

    for key in module_keys():
        monkeypatch.delitem(sys.modules, key)
    (tmp_path / "ARCHITECTURE.md").touch()
    (tmp_path / "config/mods").mkdir(parents=True)
    copyfile(repo_root / "config.example.yaml", tmp_path / "config.example.yaml")
    sandbox = Sandbox(tmp_path, repo_root)
    try:
        yield sandbox
    finally:
        if sandbox.host is not None:
            sandbox.host.call_hook("on_process_stop")
            sandbox.host.close()
        for key in module_keys():
            sys.modules.pop(key, None)


@pytest.fixture
def builder(box):
    profile = box.root / "profile"
    profile.mkdir()
    (profile / "SOUL.md").write_text("静态人设", encoding="utf-8")
    (profile / "USER.md").write_text("静态资料", encoding="utf-8")
    return ContextBuilder(
        raw_log=SimpleNamespace(active_window=lambda cursor: []),
        store=SimpleNamespace(get_active_cursor=lambda: 0),
        retriever=SimpleNamespace(search=lambda query, mark_accessed: []),
        memory_dir=profile,
        timezone_name="Asia/Shanghai",
        clock=lambda: NOW,
    )


def test_default_disabled_host_never_imports_or_changes_context(box, builder):
    host = box.mount(enabled=False)
    text = "再聊聊地球往事"
    blocks = box.turn(text)
    plain = builder.build(text)
    injected = builder.build(text, injected_blocks=blocks)

    assert blocks == ()
    assert injected.system_instruction == plain.system_instruction
    assert injected.user_text == plain.user_text
    assert host.mod_command_names() == ()
    assert box.command("status") is None
    assert host.peer_state(NAME) == {}
    assert f"mods.{NAME}" not in sys.modules
    assert not (box.root / "modsdata" / NAME).exists()
    assert sorted((box.root / "mods" / NAME).glob("*.py"))  # 仅 Fake 沙箱源码，不是运行数据。


def test_night_delivery_to_daytime_injection_and_followup_with_real_host(box, builder):
    host = box.mount()
    mod = box.module()
    assert set(host.mods()) == {NAME}
    assert (box.root / "modsdata/shared_shelf/params.yaml").is_file()
    assert box.turn("今天只聊日常") == ()

    # 这是夜间总线公开 Fake 回传，不在白天同步钩子内调用任何模型。
    box.rows.extend([
        RawMessage(11, NOW + 1, "user", "我在看三体，也常叫它地球往事", ()),
        RawMessage(12, NOW + 2, "assistant", "记下了这部作品", ()),
    ])
    box.digest_done()
    assert [item.title for item in mod._runtime.items()] == ["三体"]

    blocks = box.turn("再聊聊地球往事")
    assert len(blocks) == 1
    assert "三体" in blocks[0] and "刘慈欣创作的科幻小说" in blocks[0]
    assert "记下了这部作品" not in blocks[0]
    plain = builder.build("再聊聊地球往事")
    injected = builder.build("再聊聊地球往事", injected_blocks=blocks)
    assert injected.system_instruction == plain.system_instruction
    assert "三体" not in injected.system_instruction
    assert blocks[0] in injected.user_text and injected.user_text.endswith("再聊聊地球往事")

    # 真实 CC-11 扫描推进 carry_turns，后续追问仍可复用首次命中的作品。
    followup = box.turn("它属于哪个类别？")
    assert len(followup) == 1 and "三体" in followup[0]
    third = box.turn("那句客观描述是什么？")
    assert len(third) == 1 and "刘慈欣创作的科幻小说" in third[0]
    assert box.turn("已经换到无关话题") == ()


def test_explicit_public_card_registration_parses_real_night_card(box):
    box.mount()
    mod = box.module()
    previous = cards.registered_cards()
    cards.clear_digest_cards()
    try:
        assert mod.bind_digest_card(cards.register_digest_card) is True
        (group,) = cards.group_cards()
        (registered,) = group
        assert registered.slot == NAME
        _, prompt = digest.build_prompt(new=tuple(box.rows), cards=group)
        assert "常用别名" in prompt and "严禁编造" in prompt
        parsed = cards.parse_group_result({
            "result": {
                "impression": "",
                NAME: {"items": [{
                    "title": "三体", "aliases": ["地球往事"], "category": "book",
                    "status": "watching", "note": "刘慈欣创作的科幻小说", "source_msg_id": 1,
                }]},
            },
        }, group)
        assert parsed is not None and parsed.dropped == ()
        assert parsed.slots[NAME]["items"][0]["title"] == "三体"
    finally:
        cards.clear_digest_cards()
        for card in previous:
            assert cards.register_digest_card(card.slot, card.prompt_fragment, card.schema)


def test_absent_digest_keeps_manual_daytime_shelf_available(box):
    box.mount()
    mod = box.module()
    assert mod.bind_digest_card(None) is False
    added = box.command("add 银河帝国|书|已完成|阿西莫夫创作的科幻小说|基地系列")
    assert added.startswith("已写入：")
    before = (box.root / "modsdata/shared_shelf/shelf.yaml").read_bytes()

    for payload in (
        {},
        {"start_id": 0, "end_id": 2, "slots": {}, "dropped": []},
        {"start_id": 0, "end_id": 2, "slots": {NAME: {"items": []}}, "dropped": [NAME]},
    ):
        box.host.publish("night_digest", DONE, payload)
    assert (box.root / "modsdata/shared_shelf/shelf.yaml").read_bytes() == before
    (block,) = box.turn("聊聊基地系列")
    assert "银河帝国" in block and "三体" not in block


def test_admin_command_gate_and_state_summary(box):
    host = box.mount()
    assert "/shelf" in host.mod_command_names()
    assert box.command("status", admin=False) is None
    assert "书架共 0 条" in box.command("status")
    assert "夜间任务卡槽位：shared_shelf" in box.command("card")
    assert "未挂载" in box.command("card")
    assert "书架为空" in box.command("list")
    assert "命中 rule_id：无" in box.command("test 无命中普通聊天")

    state = host.peer_state(NAME)
    assert state["total"] == 0
    assert set(state["by_category"]) == {"book", "movie", "series", "anime", "game", "music"}
    assert not (box.root / "memory").exists()
    assert not (box.root / "data").exists()
