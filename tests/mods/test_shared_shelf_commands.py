"""M9 Stage 3：管理员 ``/shelf`` 全部子命令与常规错误路径（全离线）。"""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from mods.shared_shelf import commands, digest_card, params, rules
from mods.shared_shelf.runtime import Runtime

PRIVATE = "PRIVATE_命令异常正文"


@pytest.fixture
def runtime(tmp_path):
    return Runtime(tmp_path / "modsdata" / "shared_shelf", params.Params(), clock=lambda: 100)


@pytest.fixture
def refreshes():
    return []


def run(runtime, argument, refreshes=None, *, mounted=False):
    return commands.handle_command(
        runtime,
        argument,
        refresh_rules=(lambda: refreshes.append(argument)) if refreshes is not None else None,
        card_mounted=mounted,
    )


def add(runtime, title="三体", *, aliases=("地球往事",), category="书", status="在看", note="科幻小说", now=100):
    result = runtime.add_item(
        title, aliases=aliases, category=category, status=status, note=note, now=now,
    )
    assert result.ok
    return result.item


# ---------------------------------------------------------------- 帮助、状态与列表


def test_inactive_empty_help_and_unknown_commands_return_safe_text(runtime):
    assert run(None, "status") == "shared_shelf 未激活"
    assert run(None, None) == "shared_shelf 未激活"
    assert run(runtime, "") == commands.USAGE
    assert run(runtime, "   ") == commands.USAGE
    assert run(runtime, "help") == commands.USAGE
    assert run(runtime, "帮助") == commands.USAGE
    assert run(runtime, "unknown") == commands.USAGE
    assert run(runtime, None) == commands.USAGE
    assert run(runtime, "/shelf status") == run(runtime, "status")


def test_status_and_empty_list_cover_all_categories(runtime):
    status = run(runtime, "status")
    assert f"书架共 0 条（上限 {params.DEFAULTS.max_entries}）" in status
    assert "规则词表 0 个" in status
    for label in ("书 0", "电影 0", "剧 0", "番 0", "游戏 0", "音乐 0"):
        assert label in status
    assert "书架为空" in run(runtime, "list")
    assert "电影为空" in run(runtime, "list 电影")


def test_list_all_and_by_category_show_aliases_status_and_objective_note(runtime):
    add(runtime)
    add(runtime, "太空电影", category="电影", status="已完成", note="太空题材电影")

    listed = run(runtime, "list")
    assert "书架共 2 条" in listed
    assert "《三体》" in listed and "别名：地球往事" in listed
    assert "科幻小说" in listed and "太空电影" in listed
    movies = run(runtime, "list 电影")
    assert "电影共 1 条" in movies and "太空电影" in movies
    assert "《三体》" not in movies
    assert "剧为空" in run(runtime, "list 剧")


def test_list_rejects_unknown_category_without_changing_data(runtime):
    add(runtime)
    before = runtime.shelf_path.read_bytes()
    text = run(runtime, "list 手办")
    assert "类别非法" in text
    assert runtime.shelf_path.read_bytes() == before


# ---------------------------------------------------------------- test：条件模拟，零状态变更


def test_test_subcommand_previews_both_routes_without_writing_or_carry(runtime, refreshes):
    add(runtime)
    add(runtime, "太空电影", category="电影", status="已完成", note="太空题材电影")
    before = runtime.shelf_path.read_bytes()

    text = run(runtime, "test 按我口味聊聊地球往事", refreshes)
    assert rules.TITLE_RULE_ID in text and rules.INVENTORY_RULE_ID in text
    assert "三体" in text and "科幻小说" in text
    assert "太空电影" in text and "太空题材电影" in text
    assert "动态块文本：" in text
    assert runtime.shelf_path.read_bytes() == before
    assert refreshes == []  # 预览不触发热更新、不推进宿主顺延窗口。


def test_test_subcommand_unmatched_and_missing_text(runtime):
    add(runtime)
    assert "用法：/shelf test <文本>" in run(runtime, "test")
    text = run(runtime, "test 普通聊天不命中")
    assert "命中 rule_id：无" in text
    assert "（无注入）" in text
    assert "三体" not in text


def test_test_inventory_respects_named_category(runtime):
    add(runtime, "客观书", category="书")
    add(runtime, "太空电影", category="电影", note="太空题材电影")
    text = run(runtime, "test 看看看过的电影")
    assert "太空电影" in text and "《客观书》" not in text
    assert "movie" in text


# ---------------------------------------------------------------- add / del / prune


def test_add_accepts_chinese_fields_and_aliases_then_refreshes(runtime, refreshes):
    text = run(runtime, "add 三体|书|在看|刘慈欣创作的科幻小说|地球往事，三体全集", refreshes)
    assert text.startswith("已写入：")
    assert "《三体》" in text and "地球往事" in text and "三体全集" in text
    assert refreshes == ["add 三体|书|在看|刘慈欣创作的科幻小说|地球往事，三体全集"]

    items = runtime.items()
    assert len(items) == 1
    assert items[0].aliases == ("地球往事", "三体全集")
    assert items[0].category == "book" and items[0].status == "watching"
    assert items[0].note == "刘慈欣创作的科幻小说"


def test_add_same_work_updates_instead_of_duplicating(runtime, refreshes):
    run(runtime, "add 三体|书|在看|科幻小说|地球往事", refreshes)
    text = run(runtime, "add 地球往事|书|已完成|科幻小说系列|三体全集", refreshes)
    assert text.startswith("已写入：")
    assert len(runtime.items()) == 1
    assert runtime.items()[0].title == "三体"
    assert runtime.items()[0].status == "finished"
    assert runtime.items()[0].aliases == ("地球往事", "三体全集")
    assert len(refreshes) == 2


@pytest.mark.parametrize("payload", [
    "",
    "三体|书|在看",
    "三体|书|在看|词条|别名|多余字段",
    "|书|在看|词条",
    "三体||在看|词条",
    "三体|书||词条",
])
def test_add_rejects_missing_or_extra_fields_without_writing(runtime, refreshes, payload):
    text = run(runtime, "add " + payload, refreshes)
    assert text.startswith("新增失败：") and "用法" not in text[:5]
    assert runtime.items() == ()
    assert refreshes == []
    assert runtime.data_dir is not None and not runtime.shelf_path.exists()


@pytest.mark.parametrize("payload,fragment", [
    ("三体|手办|在看|客观描述", "类别"),
    ("三体|书|随便|客观描述", "状态"),
])
def test_add_rejects_invalid_enum_without_writing(runtime, refreshes, payload, fragment):
    text = run(runtime, "add " + payload, refreshes)
    assert text.startswith("新增失败：") and fragment in text
    assert runtime.items() == () and refreshes == []


def test_add_reports_zero_fiction_note_rejection_but_keeps_item(runtime, refreshes):
    text = run(runtime, "add 三体|书|在看|我们一起看过这部作品|地球往事", refreshes)
    assert text.startswith("已写入：") and "零虚构护栏" in text
    assert runtime.items()[0].note == ""
    assert len(refreshes) == 1


def test_delete_by_alias_refreshes_and_unknown_delete_does_not(runtime, refreshes):
    add(runtime)
    text = run(runtime, "del 地球往事", refreshes)
    assert text == "已删除：三体"
    assert runtime.items() == ()
    assert refreshes == ["del 地球往事"]

    missing = run(runtime, "del 不存在", refreshes)
    assert missing.startswith("删除失败：") and "不存在" in missing
    assert run(runtime, "del", refreshes) == "用法：/shelf del <标题或别名>"
    assert refreshes == ["del 地球往事"]


def test_prune_applies_configured_limit_and_refreshes(tmp_path):
    runtime = Runtime(tmp_path / "modsdata" / "shared_shelf", params.Params(max_entries=2), clock=lambda: 100)
    refreshes = []
    for title, status, now in (("弃坑旧", "弃坑", 10), ("想看旧", "想看", 20), ("在看新", "在看", 30)):
        # 先用较大的上限造出待整理清单，再降低参数，确保 prune 本身确实淘汰。
        large = Runtime(runtime.data_dir, params.Params(max_entries=10), clock=lambda: now)
        assert large.add_item(title, category="书", status=status, now=now).ok

    text = run(runtime, "prune", refreshes)
    assert text == "已按上限整理：3 → 2 条"
    assert [item.title for item in runtime.items()] == ["想看旧", "在看新"]
    assert refreshes == ["prune"]


def test_prune_empty_shelf_is_a_normal_noop(runtime, refreshes):
    assert run(runtime, "prune", refreshes) == "已按上限整理：0 → 0 条"
    assert refreshes == ["prune"]
    assert not runtime.shelf_path.exists()


# ---------------------------------------------------------------- card 与失败隔离


def test_card_reports_mount_state_and_never_runs_a_model(runtime):
    unmounted = run(runtime, "card")
    mounted = run(runtime, "card", mounted=True)
    assert digest_card.SLOT in unmounted and "未挂载" in unmounted
    assert "已挂载" in mounted
    for text in (unmounted, mounted):
        assert "/night_digest run" in text
        assert "本命令不调用模型" in text
        assert "零 LLM、零网络" in text
    assert not runtime.shelf_path.exists()


def test_usage_explicitly_delegates_immediate_night_extraction():
    assert "/shelf card" in commands.USAGE
    assert run(None, "card") == "shared_shelf 未激活"
    # shared_shelf 自身没有绕过夜间总线的 run/extract 同步模型入口。
    assert run(SimpleNamespace(summary=lambda: {}), "run") == commands.USAGE
    assert run(SimpleNamespace(summary=lambda: {}), "extract") == commands.USAGE


def test_command_exception_is_sanitized_and_never_escapes(runtime, monkeypatch, caplog):
    def broken():
        raise RuntimeError(PRIVATE)

    monkeypatch.setattr(runtime, "summary", broken)
    with caplog.at_level(logging.WARNING):
        text = run(runtime, "status")
    assert text == "shared_shelf 命令执行失败（详见日志）"
    assert "RuntimeError" in caplog.text
    assert PRIVATE not in caplog.text


def test_failed_add_or_delete_does_not_claim_refresh(runtime, refreshes, monkeypatch):
    monkeypatch.setattr(runtime, "add_item", lambda *args, **kwargs: None)
    monkeypatch.setattr(runtime, "remove_item", lambda *args, **kwargs: None)
    assert run(runtime, "add 三体|书|在看|客观描述", refreshes).startswith("新增失败：")
    assert run(runtime, "del 三体", refreshes).startswith("删除失败：")
    assert refreshes == []
