"""M9 Stage 1 离线单测：``shared_shelf`` 的 params 参数层与 shelf 书架存储层。

全部使用 ``tmp_path`` 隔离目录：零真实网络、零 LLM、零 embedding，不读写真实
``memory/`` / ``data/`` / ``modsdata/``。
"""
from __future__ import annotations

import logging
from dataclasses import asdict

import pytest
import yaml

from mods.shared_shelf.params import DEFAULTS as PARAM_DEFAULTS
from mods.shared_shelf.params import Params, load_params
from mods.shared_shelf.shelf import (
    CATEGORY_ANIME,
    CATEGORY_BOOK,
    CATEGORY_MOVIE,
    SHELF_FILE_NAME,
    STATUS_DROPPED,
    STATUS_FINISHED,
    STATUS_WATCHING,
    STATUS_WISHLIST,
    ShelfItem,
    category_items,
    enforce_max_entries,
    eviction_order,
    load_items,
    normalize_aliases,
    resolve_alias_conflicts,
    save_items,
    upsert_item,
)

PARAMS_LOGGER = "mods.shared_shelf.params"
SHELF_LOGGER = "mods.shared_shelf.shelf"


def _item(
    title: str,
    *,
    aliases: tuple[str, ...] = (),
    category: str = CATEGORY_BOOK,
    status: str = STATUS_WISHLIST,
    note: str = "",
    at: float = 0.0,
    msg_id: int | None = None,
    count: int = 1,
) -> ShelfItem:
    return ShelfItem(
        title=title,
        aliases=tuple(aliases),
        category=category,
        status=status,
        note=note,
        last_mentioned_at=at,
        source_msg_id=msg_id,
        mention_count=count,
    )


def _titles(items) -> tuple[str, ...]:
    return tuple(item.title for item in items)


# ---------------------------------------------------------------- params 参数层


def test_params_missing_file_self_generates_template(tmp_path):
    path = tmp_path / "shared_shelf" / "params.yaml"
    assert load_params(path) == PARAM_DEFAULTS == Params()

    assert path.exists()
    template = path.read_text(encoding="utf-8")
    # 模板必须带注释，且解析后恰好等于默认参数全集。
    assert "#" in template
    assert yaml.safe_load(template) == asdict(PARAM_DEFAULTS)
    for key in asdict(PARAM_DEFAULTS):
        assert key in template
    # 第二次读取走已落盘文件，结果稳定且不再改写。
    assert load_params(path) == PARAM_DEFAULTS
    assert path.read_text(encoding="utf-8") == template


def test_params_valid_overrides_are_kept_and_file_untouched(tmp_path):
    path = tmp_path / "params.yaml"
    content = "# 我的设置\nmax_entries: 300\ncarry_turns: 0\nalias_blocklist_enabled: false\n"
    path.write_text(content, encoding="utf-8")

    params = load_params(path)
    assert params == Params(max_entries=300, carry_turns=0, alias_blocklist_enabled=False)
    assert path.read_text(encoding="utf-8") == content


def test_params_unknown_key_ignored_without_rewriting(tmp_path, caplog):
    path = tmp_path / "params.yaml"
    content = "max_entries: 50\nnot_a_real_setting: 1\n"
    path.write_text(content, encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger=PARAMS_LOGGER):
        params = load_params(path)

    assert params == Params(max_entries=50)
    assert path.read_text(encoding="utf-8") == content
    assert "not_a_real_setting" in caplog.text


def test_params_invalid_values_fall_back_per_key(tmp_path, caplog):
    path = tmp_path / "params.yaml"
    # max_entries 合法；max_aliases 越界；max_inject_entries 是 float；bool 键给了 int。
    content = (
        "max_entries: 300\n"
        "max_aliases: 99\n"
        "max_inject_entries: 2.5\n"
        "alias_blocklist_enabled: 0\n"
    )
    path.write_text(content, encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger=PARAMS_LOGGER):
        params = load_params(path)

    assert params.max_entries == 300
    assert params.max_aliases == PARAM_DEFAULTS.max_aliases
    assert params.max_inject_entries == PARAM_DEFAULTS.max_inject_entries
    assert params.alias_blocklist_enabled is PARAM_DEFAULTS.alias_blocklist_enabled
    assert path.read_text(encoding="utf-8") == content
    assert "max_aliases" in caplog.text


def test_params_rejects_bool_masquerading_as_int(tmp_path, caplog):
    path = tmp_path / "params.yaml"
    path.write_text("max_entries: true\nmax_aliases: false\ncarry_turns: true\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger=PARAMS_LOGGER):
        params = load_params(path)

    # bool 是 int 子类，但必须被拒：绝不把 true 当成 1 / false 当成 0。
    assert params == PARAM_DEFAULTS
    assert params.max_entries == PARAM_DEFAULTS.max_entries != 1
    assert params.max_aliases == PARAM_DEFAULTS.max_aliases != 0
    assert params.carry_turns == PARAM_DEFAULTS.carry_turns != 1
    assert "max_entries" in caplog.text


@pytest.mark.parametrize("content", ["bad: [", "[]", "- item\n", ""])
def test_params_corrupt_file_never_overwritten(tmp_path, caplog, content):
    path = tmp_path / "params.yaml"
    path.write_text(content, encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger=PARAMS_LOGGER):
        params = load_params(path)

    assert params == PARAM_DEFAULTS
    assert path.read_text(encoding="utf-8") == content
    if content.strip():
        assert "params.yaml" in caplog.text


# ---------------------------------------------------------------- 别名归一化


def test_normalize_aliases_dedupes_and_filters():
    aliases = normalize_aliases(
        "三体",
        ["  地球往事 ", "地球往事", "三体", "   ", "这个", "x" * 41, 123, None],
    )
    # 去空白 / 折叠、剔空串、剔与标题重复、剔重复项、剔通用词、剔超长与非字符串。
    assert aliases == ("地球往事",)


def test_normalize_aliases_respects_limit_and_generic_switch():
    assert normalize_aliases("三体", ["甲", "乙", "丙"], max_aliases=2) == ("甲", "乙")
    assert normalize_aliases("三体", ["甲", "乙"], max_aliases=0) == ()
    assert normalize_aliases("三体", ["这个", "地球往事"], filter_generic=False) == ("这个", "地球往事")


def test_alias_conflict_belongs_to_most_recent_item():
    recent = _item("进击的巨人", aliases=("巨人",), category=CATEGORY_ANIME, at=200.0)
    older = _item("巨人传", aliases=("巨人",), category=CATEGORY_BOOK, at=100.0)

    resolved = {item.title: item.aliases for item in resolve_alias_conflicts((older, recent))}
    assert resolved["进击的巨人"] == ("巨人",)
    assert resolved["巨人传"] == ()


def test_alias_conflict_tie_breaks_on_mention_count():
    popular = _item("热门作品", aliases=("同名",), at=100.0, count=5)
    rare = _item("冷门作品", aliases=("同名",), at=100.0, count=1)

    resolved = {item.title: item.aliases for item in resolve_alias_conflicts((rare, popular))}
    assert resolved["热门作品"] == ("同名",)
    assert resolved["冷门作品"] == ()


# ---------------------------------------------------------------- 条数上限与淘汰


def test_eviction_order_prefers_dropped_then_stale():
    dropped = _item("弃坑旧", status=STATUS_DROPPED, at=100.0)
    wishlist = _item("想看旧", status=STATUS_WISHLIST, at=50.0)
    watching = _item("在看中", status=STATUS_WATCHING, at=10.0)
    finished = _item("已完成新", status=STATUS_FINISHED, at=999.0)

    assert _titles(eviction_order((finished, watching, wishlist, dropped))) == (
        "弃坑旧",
        "想看旧",
        "在看中",
        "已完成新",
    )


def test_eviction_order_tie_breaks_are_deterministic():
    fewer = _item("b作品", status=STATUS_WATCHING, at=100.0, count=1)
    more = _item("a作品", status=STATUS_WATCHING, at=100.0, count=5)
    assert eviction_order((more, fewer))[0].title == "b作品"

    same_a = _item("a作品", status=STATUS_WATCHING, at=100.0, count=1)
    same_b = _item("b作品", status=STATUS_WATCHING, at=100.0, count=1)
    assert eviction_order((same_b, same_a))[0].title == "a作品"
    assert eviction_order((same_a, same_b))[0].title == "a作品"


def test_enforce_max_entries_drops_by_eviction_order():
    dropped = _item("弃坑旧", status=STATUS_DROPPED, at=100.0)
    wishlist = _item("想看旧", status=STATUS_WISHLIST, at=50.0)
    watching = _item("在看中", status=STATUS_WATCHING, at=10.0)
    finished = _item("已完成新", status=STATUS_FINISHED, at=999.0)
    items = (dropped, wishlist, watching, finished)

    assert _titles(enforce_max_entries(items, 2)) == ("在看中", "已完成新")
    assert _titles(enforce_max_entries(items, 4)) == _titles(items)
    assert enforce_max_entries(items, 0) == ()


def test_enforce_max_entries_is_stable_for_same_input():
    items = tuple(
        _item(f"作品{index}", status=STATUS_WATCHING, at=float(index), count=index % 3)
        for index in range(6)
    )
    first = enforce_max_entries(items, 3)
    second = enforce_max_entries(items, 3)
    assert first == second
    # 输入顺序打乱后，被保留的作品集合不变（淘汰规则与输入顺序无关）。
    assert {item.title for item in enforce_max_entries(tuple(reversed(items)), 3)} == {
        item.title for item in first
    }
    assert len(first) == 3


def test_upsert_persists_max_entries_eviction(tmp_path):
    path = tmp_path / SHELF_FILE_NAME
    upsert_item(path, title="甲", category="书", status="弃坑", last_mentioned_at=10.0, max_entries=2)
    upsert_item(path, title="乙", category="书", status="在看", last_mentioned_at=20.0, max_entries=2)
    result = upsert_item(
        path, title="丙", category="书", status="已完成", last_mentioned_at=30.0, max_entries=2
    )

    assert result.ok
    assert _titles(load_items(path)) == ("乙", "丙")


# ---------------------------------------------------------------- 增量覆盖


def test_upsert_same_work_updates_in_place(tmp_path):
    path = tmp_path / SHELF_FILE_NAME
    first = upsert_item(
        path,
        title="三体",
        aliases=["地球往事"],
        category="书",
        note="刘慈欣的科幻小说",
        last_mentioned_at=100.0,
        source_msg_id=7,
    )
    assert first.ok and first.created

    second = upsert_item(
        path, title="三体", status="已完成", note="刘慈欣的科幻小说系列", last_mentioned_at=200.0
    )
    assert second.ok and not second.created

    items = load_items(path)
    assert len(items) == 1
    item = items[0]
    assert item.title == "三体"
    assert item.aliases == ("地球往事",)
    assert item.category == CATEGORY_BOOK
    assert item.status == STATUS_FINISHED
    assert item.note == "刘慈欣的科幻小说系列"
    assert item.last_mentioned_at == 200.0
    assert item.source_msg_id == 7
    assert item.mention_count == 2


def test_upsert_by_existing_alias_does_not_duplicate(tmp_path):
    path = tmp_path / SHELF_FILE_NAME
    upsert_item(path, title="三体", aliases=["地球往事"], category="书", last_mentioned_at=100.0)

    result = upsert_item(path, title=" 地球往事 ", category="书", last_mentioned_at=300.0)
    assert result.ok and not result.created

    items = load_items(path)
    assert len(items) == 1
    assert items[0].title == "三体"
    assert items[0].mention_count == 2
    assert items[0].last_mentioned_at == 300.0


def test_upsert_merges_new_aliases_without_duplicates(tmp_path):
    path = tmp_path / SHELF_FILE_NAME
    upsert_item(path, title="三体", aliases=["地球往事"], category="书")
    upsert_item(path, title="三体", aliases=["地球往事", "三体全集"], category="书")

    items = load_items(path)
    assert len(items) == 1
    assert items[0].aliases == ("地球往事", "三体全集")


@pytest.mark.parametrize("note", ["我们一起看过这部", "豆瓣 9 分", "我陪你玩过"])
def test_upsert_rejects_fabricated_notes(tmp_path, note):
    path = tmp_path / SHELF_FILE_NAME
    result = upsert_item(path, title="三体", category="书", note=note)

    assert result.ok
    assert result.note_rejected is True
    assert load_items(path)[0].note == ""


def test_upsert_invalid_input_reports_reason_and_writes_nothing(tmp_path):
    path = tmp_path / SHELF_FILE_NAME

    missing_title = upsert_item(path, title="   ", category="书")
    assert not missing_title.ok and "作品全称" in missing_title.reason

    bad_category = upsert_item(path, title="三体", category="手办")
    assert not bad_category.ok and "类别" in bad_category.reason

    bad_status = upsert_item(path, title="三体", category="书", status="随便")
    assert not bad_status.ok and "状态" in bad_status.reason

    no_category = upsert_item(path, title="三体")
    assert not no_category.ok and "类别" in no_category.reason

    assert not path.exists()


# ---------------------------------------------------------------- 读写与损坏保护


def test_save_then_load_round_trip(tmp_path):
    path = tmp_path / "shared_shelf" / SHELF_FILE_NAME
    items = (
        _item("三体", aliases=("地球往事",), category=CATEGORY_BOOK, status=STATUS_FINISHED,
              note="刘慈欣的科幻小说", at=1700000000.5, msg_id=42, count=3),
        _item("星际穿越", aliases=("星际",), category=CATEGORY_MOVIE, status=STATUS_WATCHING,
              note="太空题材电影", at=1700000100.0, msg_id=None, count=1),
    )

    assert save_items(path, items) is True
    assert load_items(path) == items
    # 只写目标目录，不产生旁路文件。
    assert sorted(entry.name for entry in path.parent.iterdir()) == [SHELF_FILE_NAME]


def test_load_normalizes_entries_and_skips_duplicates(tmp_path, caplog):
    path = tmp_path / SHELF_FILE_NAME
    path.write_text(
        "items:\n"
        "  - title: ' 三体 '\n"
        "    aliases: ['地球往事', ' 地球往事 ', '三体', '']\n"
        "    category: 书\n"
        "    status: 在看\n"
        "    note: 客观描述\n"
        "    last_mentioned_at: 100\n"
        "    mention_count: 3\n"
        "  - title: 三体\n"
        "    category: 书\n"
        "    status: 在看\n",
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING, logger=SHELF_LOGGER):
        items = load_items(path)

    assert len(items) == 1
    item = items[0]
    assert item.title == "三体"
    assert item.aliases == ("地球往事",)
    assert item.category == CATEGORY_BOOK
    assert item.status == STATUS_WATCHING
    assert item.note == "客观描述"
    assert item.last_mentioned_at == 100.0
    assert item.mention_count == 3
    assert caplog.records  # 重复标题至少记一条脱敏 WARNING


def test_missing_shelf_file_reads_as_empty_without_creating(tmp_path):
    path = tmp_path / SHELF_FILE_NAME
    assert load_items(path) == ()
    assert not path.exists()


@pytest.mark.parametrize("content", ["items: [SECRET_MARKER", "items: 5", "- SECRET_MARKER\n"])
def test_corrupt_shelf_is_not_overwritten(tmp_path, caplog, content):
    path = tmp_path / SHELF_FILE_NAME
    path.write_text(content, encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger=SHELF_LOGGER):
        assert load_items(path) == ()

    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert warnings
    # 脱敏：日志里只允许出现阶段标识与异常类型名，绝不带文件正文。
    assert "SECRET_MARKER" not in caplog.text
    assert path.read_text(encoding="utf-8") == content

    assert save_items(path, (_item("三体", category=CATEGORY_BOOK),)) is False
    assert path.read_text(encoding="utf-8") == content

    assert save_items(path, (_item("三体", category=CATEGORY_BOOK),), force=True) is True
    assert _titles(load_items(path)) == ("三体",)


# ---------------------------------------------------------------- 类别盘点清单


def test_category_items_limits_and_orders():
    watching = _item("在看书", category=CATEGORY_BOOK, status=STATUS_WATCHING, at=300.0)
    finished = _item("已完成书", category=CATEGORY_BOOK, status=STATUS_FINISHED, at=100.0)
    dropped = _item("弃坑书", category=CATEGORY_BOOK, status=STATUS_DROPPED, at=50.0)
    movie = _item("电影片", category=CATEGORY_MOVIE, status=STATUS_FINISHED, at=999.0)
    items = (watching, finished, dropped, movie)

    # 强态度（已完成 / 弃坑）优先，其后按最近提及。
    assert _titles(category_items(items, "书", limit=10)) == ("已完成书", "弃坑书", "在看书")
    assert _titles(category_items(items, "书", limit=2)) == ("已完成书", "弃坑书")
    assert _titles(category_items(items, "书", limit=1)) == ("已完成书",)
    assert _titles(category_items(items, "book", limit=1)) == ("已完成书",)
    # 其它类别不串台；未知类别返回空清单。
    assert _titles(category_items(items, "电影", limit=10)) == ("电影片",)
    assert category_items(items, "手办", limit=10) == ()
