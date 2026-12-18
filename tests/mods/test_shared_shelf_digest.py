"""M9 Stage 2 离线单测：``shared_shelf`` 夜间任务卡、回传核验与落盘。

只使用真实夜间任务卡公开契约、Fake 活跃窗口和 ``tmp_path``；零真实网络、
零真实 LLM / embedding，绝不读写真实 ``memory/``、``data/``、``modsdata/``。
"""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mods.night_digest import cards, digest
from mods.shared_shelf import digest_bridge, digest_card, params, shelf
from mods.shared_shelf.runtime import Runtime

SLOT = digest_card.SLOT
PRIVATE_TEXT = "用户正文_PRIVATE_不要写进日志"


def _entry(
    title="三体",
    *,
    source=11,
    aliases=("地球往事",),
    category="book",
    status="watching",
    note="刘慈欣创作的科幻小说",
):
    return {
        "title": title,
        "aliases": list(aliases),
        "category": category,
        "status": status,
        "note": note,
        "source_msg_id": source,
    }


def _payload(*items, start_id=10, end_id=16, slots=None, dropped=()):
    """与 night_digest 完成事件公开 payload 同形状的 Fake 回传。"""
    return {
        "trigger": "sleep",
        "at": 1_800_000_000.0,
        "start_id": start_id,
        "end_id": end_id,
        "impression": "",
        "slots": {SLOT: {"items": list(items)}} if slots is None else slots,
        "dropped": list(dropped),
    }


def _window_rows():
    return (
        SimpleNamespace(msg_id=11, role="user", text="我在看三体"),
        {"msg_id": 12, "role": "assistant", "text": "这是助手提到的作品"},
        SimpleNamespace(msg_id=13, role="user", text="   "),
        {"msg_id": 14, "role": "user", "text": "我也聊了另一部作品"},
    )


class FakeView:
    def __init__(self, rows=()):
        self.rows = tuple(rows)
        self.calls = 0

    def active_window(self):
        self.calls += 1
        return self.rows


def _runtime(tmp_path, **settings):
    # 显式注入参数，避免无关的 params.yaml 自生成干扰夜间零写入断言。
    return Runtime(
        tmp_path / "modsdata" / "shared_shelf",
        params=params.Params(**settings),
    )


@pytest.fixture
def isolated_registry():
    previous = cards.registered_cards()
    cards.clear_digest_cards()
    try:
        yield
    finally:
        cards.clear_digest_cards()
        for card in previous:
            assert cards.register_digest_card(card.slot, card.prompt_fragment, card.schema)


# ---------------------------------------------------------------- 真实夜间任务卡契约


def test_real_night_digest_registration_prompt_and_parse(isolated_registry):
    declaration = digest_card.build_card()
    assert set(declaration) == {"slot", "prompt_fragment", "schema"}
    assert declaration["slot"] == "shared_shelf"
    assert len(declaration["prompt_fragment"]) <= 1600
    assert len(json.dumps(declaration["schema"], ensure_ascii=False).encode("utf-8")) <= 6000
    for term in ("双边对话", "用户真实提到", "常用别名", "source_msg_id", "客观", "严禁编造"):
        assert term in declaration["prompt_fragment"]

    assert digest_bridge.register_card(cards.register_digest_card, declaration) is True
    (group,) = cards.group_cards()
    (registered,) = group
    assert registered.slot == SLOT
    joint = cards.build_task_card(group)["properties"]["result"]
    assert SLOT in joint["required"]
    assert joint["properties"][SLOT] == declaration["schema"]

    batch = (
        SimpleNamespace(msg_id=11, role="user", text="我在看三体，也常叫它地球往事"),
        SimpleNamespace(msg_id=12, role="assistant", text="记住了你正在读这部作品"),
    )
    _, prompt = digest.build_prompt(new=batch, cards=group)
    assert declaration["prompt_fragment"] in prompt
    assert "#11 用户：我在看三体，也常叫它地球往事" in prompt
    assert "#12 助手：记住了你正在读这部作品" in prompt

    item = _entry()
    parsed = cards.parse_group_result(
        {"result": {"impression": "", SLOT: {"items": [item]}}}, group
    )
    assert parsed is not None
    assert parsed.dropped == ()
    assert parsed.slots == {SLOT: {"items": [item]}}

    normalized = digest_card.normalize_items(parsed.slots[SLOT], 10, 12)
    assert normalized == ({
        "title": "三体",
        "aliases": ("地球往事",),
        "category": "book",
        "status": "watching",
        "note": "刘慈欣创作的科幻小说",
        "source_msg_id": 11,
    },)


def test_card_allows_missing_optional_aliases_and_note(isolated_registry):
    declaration = digest_card.build_card()
    assert digest_bridge.register_card(cards.register_digest_card, declaration)
    (group,) = cards.group_cards()
    minimal = {"title": "三体", "category": "book", "status": "watching", "source_msg_id": 11}

    parsed = cards.parse_group_result(
        {"result": {"impression": "", SLOT: {"items": [minimal]}}}, group
    )
    assert parsed is not None and parsed.dropped == ()
    normalized = digest_card.normalize_items(parsed.slots[SLOT], 10, 12)
    assert normalized[0]["aliases"] == ()
    assert normalized[0]["note"] == ""


def test_normalize_items_discards_bad_entries_but_keeps_valid_neighbor():
    valid = _entry(source=11)
    slot = {"items": [
        None,
        _entry(title="   ", source=11),
        _entry(title="类别不明", category="手办", source=11),
        _entry(title="游标之前", source=10),
        _entry(title="游标之后", source=17),
        valid,
    ]}
    assert digest_card.normalize_items(slot, 10, 16)[0]["title"] == valid["title"]
    assert len(digest_card.normalize_items(slot, 10, 16)) == 1
    assert digest_card.normalize_items(slot, 10, 10) == ()
    assert digest_card.normalize_items({}, 10, 16) == ()


# ---------------------------------------------------------------- 回传来源核验与静默降级


def test_verified_items_only_accepts_visible_nonempty_user_rows_in_cursor():
    view = FakeView(_window_rows())
    entries = [
        _entry(title="游标之前", source=10),
        _entry(title="可见用户作品", source=11),
        _entry(title="助手作品", source=12),
        _entry(title="空正文作品", source=13),
        _entry(title="另一用户作品", source=14),
        _entry(title="已退出活跃窗口", source=16),
        _entry(title="越出结束游标", source=17),
    ]

    verified = digest_bridge.verified_items(
        _payload(*entries), SLOT, view, digest_card.normalize_items
    )
    assert [item["source_msg_id"] for item in verified] == [11, 14]
    assert view.calls == 1


@pytest.mark.parametrize("delivery", [
    None,
    {},
    _payload(slots={}),
    _payload(slots={"other": {"items": [_entry()]}}),
    _payload(_entry(), dropped=[SLOT]),
    _payload(slots={SLOT: {}}),
])
def test_missing_dropped_or_absent_digest_is_silent_and_writes_nothing(
    tmp_path, caplog, delivery
):
    runtime = _runtime(tmp_path)
    view = FakeView(_window_rows())
    with caplog.at_level(logging.WARNING):
        verified = digest_bridge.verified_items(
            delivery, SLOT, view, digest_card.normalize_items
        )
        report = runtime.apply_digest_items(verified, now=100)

    assert verified == ()
    assert report == {
        "received": 0,
        "written": 0,
        "created": 0,
        "updated": 0,
        "rejected": 0,
        "failed": 0,
        "note_rejected": 0,
    }
    assert not runtime.data_dir.exists()
    assert view.calls == 0
    assert caplog.records == []


def test_digest_degradation_preserves_manual_shelf_and_daytime_matching(tmp_path):
    runtime = _runtime(tmp_path)
    assert runtime.add_item("银河帝国", category="书", note="阿西莫夫的科幻小说", now=100).ok
    before = runtime.shelf_path.read_bytes()

    for delivery in (None, _payload(slots={}), _payload(_entry(), dropped=[SLOT])):
        verified = digest_bridge.verified_items(
            delivery, SLOT, FakeView(_window_rows()), digest_card.normalize_items
        )
        runtime.apply_digest_items(verified, now=200)

    assert runtime.shelf_path.read_bytes() == before
    assert tuple(item.title for item in runtime.match("再聊聊银河帝国")) == ("银河帝国",)


# ---------------------------------------------------------------- 增量落盘、别名与淘汰


def test_digest_repeat_updates_in_place_normalizes_aliases_and_keeps_old_note(tmp_path):
    runtime = _runtime(tmp_path)
    first = _entry(
        title=" 三体 ",
        aliases=("地球往事", " 地球往事 ", "三体", "这个", "三体全集"),
        category="书",
        status="在看",
    )
    normalized = digest_card.normalize_items({"items": [first]}, 10, 16)
    report = runtime.apply_digest_items(normalized, now=100)
    assert report["created"] == 1 and report["written"] == 1

    # 新一批用既有别名定位同一作品；空词条表示本批没有可用描述，应保留旧词条。
    update = _entry(
        title="地球往事",
        source=12,
        aliases=("地球往事", "三体问题"),
        category="book",
        status="finished",
        note="",
    )
    normalized = digest_card.normalize_items({"items": [update]}, 10, 16)
    report = runtime.apply_digest_items(normalized, now=200)
    assert report["updated"] == 1 and report["created"] == 0

    items = runtime.items()
    assert len(items) == 1
    item = items[0]
    assert item.title == "三体"
    assert item.aliases == ("地球往事", "三体全集", "三体问题")
    assert item.category == shelf.CATEGORY_BOOK
    assert item.status == shelf.STATUS_FINISHED
    assert item.note == "刘慈欣创作的科幻小说"
    assert item.last_mentioned_at == 200
    assert item.source_msg_id == 12
    assert item.mention_count == 2


def test_digest_aliases_are_globally_unique_after_incremental_writes(tmp_path):
    runtime = _runtime(tmp_path)
    runtime.apply_digest_items([
        _entry(title="旧作品", aliases=("共同简称",), source=11)
    ], now=100)
    runtime.apply_digest_items([
        _entry(title="新作品", aliases=("共同简称", "共同简称"), source=12)
    ], now=200)

    by_title = {item.title: item for item in runtime.items()}
    assert by_title["旧作品"].aliases == ()
    assert by_title["新作品"].aliases == ("共同简称",)
    assert sum("共同简称" in item.aliases for item in runtime.items()) == 1


def test_digest_max_entries_evicts_by_shelf_eviction_order(tmp_path):
    runtime = _runtime(tmp_path, max_entries=2)
    runtime.apply_digest_items([
        _entry(title="弃坑旧", status="dropped", source=11)
    ], now=10)
    runtime.apply_digest_items([
        _entry(title="想看旧", status="wishlist", source=12)
    ], now=20)
    runtime.apply_digest_items([
        _entry(title="在看中", status="watching", source=13)
    ], now=30)

    # 弃坑条目先淘汰；随后 wishlist 比 watching 更优先淘汰，与公开排序函数一致。
    assert tuple(item.title for item in runtime.items()) == ("想看旧", "在看中")
    assert shelf.eviction_order(runtime.items())[0].title == "想看旧"

    runtime.apply_digest_items([
        _entry(title="已完成新", status="finished", source=14)
    ], now=40)
    assert tuple(item.title for item in runtime.items()) == ("在看中", "已完成新")
    assert len(runtime.items()) == 2


@pytest.mark.parametrize("note", ["我们一起看过这部作品", "豆瓣评分 9.8", "我给这部作品 9 分"])
def test_digest_discards_fabricated_or_rated_note_but_keeps_valid_item(tmp_path, caplog, note):
    runtime = _runtime(tmp_path)
    with caplog.at_level(logging.WARNING):
        report = runtime.apply_digest_items([_entry(note=note)], now=100)

    assert report["written"] == 1
    assert report["created"] == 1
    assert report["note_rejected"] == 1
    assert runtime.items()[0].note == ""
    assert note not in caplog.text


# ---------------------------------------------------------------- 参数单一来源与异常隔离


def test_business_params_have_single_public_source(tmp_path):
    assert not hasattr(shelf, "Params")
    assert not hasattr(shelf, "load_params")
    assert isinstance(params.DEFAULTS, params.Params)

    configured = params.Params(max_entries=1, max_aliases=2, carry_turns=1)
    runtime = _runtime(tmp_path, max_entries=1, max_aliases=2, carry_turns=1)
    assert runtime.params == configured


def test_bridge_registration_failure_is_sanitized(caplog):
    with caplog.at_level(logging.WARNING):
        accepted = digest_bridge.register_card(
            Mock(side_effect=RuntimeError(PRIVATE_TEXT)), digest_card.build_card()
        )
    assert accepted is False
    assert "RuntimeError" in caplog.text
    assert PRIVATE_TEXT not in caplog.text


def test_bridge_window_failure_returns_empty_and_writes_nothing(tmp_path, caplog):
    class BrokenView:
        def active_window(self):
            raise ValueError(PRIVATE_TEXT)

    runtime = _runtime(tmp_path)
    with caplog.at_level(logging.WARNING):
        verified = digest_bridge.verified_items(
            _payload(_entry()), SLOT, BrokenView(), digest_card.normalize_items
        )
        report = runtime.apply_digest_items(verified, now=100)

    assert verified == ()
    assert report["received"] == report["written"] == 0
    assert not runtime.data_dir.exists()
    assert "ValueError" in caplog.text
    assert PRIVATE_TEXT not in caplog.text
    assert "三体" not in caplog.text


def test_runtime_digest_failure_returns_safe_report_without_leaking_content(
    tmp_path, monkeypatch, caplog
):
    def broken_upsert(*args, **kwargs):
        raise OSError(PRIVATE_TEXT)

    monkeypatch.setattr(shelf, "upsert_item", broken_upsert)
    runtime = _runtime(tmp_path)
    with caplog.at_level(logging.WARNING):
        report = runtime.apply_digest_items([
            _entry(title="私密作品名", note="私密词条内容")
        ], now=100)

    assert report["received"] == 1
    assert report["failed"] == 1
    assert report["written"] == 0
    assert not runtime.data_dir.exists()
    assert "OSError" in caplog.text
    assert PRIVATE_TEXT not in caplog.text
    assert "私密作品名" not in caplog.text
    assert "私密词条内容" not in caplog.text
