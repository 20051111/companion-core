"""M9 Stage 3：CC-11 双路命中、追问顺延与动态区限量注入。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import mods.shared_shelf as shelf_host
from mods.shared_shelf import blocks, params, rules
from mods.shared_shelf.runtime import Runtime


class RecordingRules:
    def __init__(self):
        self.values = {}
        self.removed = []

    def register(self, rule_id, *, keywords=(), regexes=(), carry_turns=0):
        assert regexes == ()
        self.values[rule_id] = (tuple(keywords), carry_turns)
        return True

    def unregister(self, rule_id):
        self.removed.append(rule_id)
        self.values.pop(rule_id, None)
        return True


def hit(rule_id=rules.TITLE_RULE_ID, *, carried=False, fragment=None):
    return SimpleNamespace(
        owner="shared_shelf", rule_id=rule_id, carried=carried, fragment=fragment,
    )


def turn(text, number=1, now=1_800_000_000):
    return SimpleNamespace(msg_ids=(number,), text=text, now=now)


@pytest.fixture
def host(monkeypatch):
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
    runtime = Runtime(tmp_path / "modsdata" / "shared_shelf", params.Params(), clock=lambda: 100)
    handle = RecordingRules()
    monkeypatch.setattr(host, "_runtime", runtime)
    monkeypatch.setattr(host, "_data_dir", runtime.data_dir)
    host.bind_rules(handle)
    return SimpleNamespace(mod=host, runtime=runtime, handle=handle)


def add(active, title, *, aliases=(), category="书", status="已完成", note="客观作品描述", now=100):
    result = active.runtime.add_item(
        title, aliases=aliases, category=category, status=status, note=note, now=now,
    )
    assert result.ok
    # 夜间回传和手动增删都会调用同一热更新入口。
    active.mod.bind_rules(active.handle)
    return result.item


def inject(active, text, number=1):
    current = turn(text, number=number)
    active.mod.on_rule_hits(current, (hit(),))
    return active.mod.dynamic_blocks(current)


# ---------------------------------------------------------------- 词表与规则注册


def test_title_keywords_are_literal_deduped_and_bounded():
    terms = (" C++（剧场版） ", "C++（剧场版）", "", "   ", 7, "有效别名")
    assert rules.title_keywords(terms) == ("C++（剧场版）", "有效别名")
    assert rules.title_keywords("not-a-list") == ()
    assert len(rules.title_keywords([f"作品{i}" for i in range(300)])) == rules.HOST_MAX_KEYWORDS


def test_bind_rules_registers_titles_aliases_and_inventory_with_params(host, tmp_path, monkeypatch):
    configured = params.Params(carry_turns=3, max_keywords=3, keyword_char_budget=100)
    runtime = Runtime(tmp_path / "modsdata" / "shared_shelf", configured, clock=lambda: 100)
    assert runtime.add_item(
        "三体", aliases=("地球往事", "三体全集"), category="书", note="科幻小说"
    ).ok
    monkeypatch.setattr(host, "_runtime", runtime)
    handle = RecordingRules()

    host.bind_rules(handle)
    title_terms, title_carry = handle.values[rules.TITLE_RULE_ID]
    inventory_terms, inventory_carry = handle.values[rules.INVENTORY_RULE_ID]
    assert set(title_terms) == {"三体", "地球往事", "三体全集"}
    assert inventory_terms == rules.INVENTORY_KEYWORDS
    assert title_carry == inventory_carry == 3


def test_empty_shelf_unregisters_stale_title_rule(active):
    add(active, "三体", aliases=("地球往事",))
    assert rules.TITLE_RULE_ID in active.handle.values
    assert active.runtime.remove_item("三体").ok
    active.mod.bind_rules(active.handle)
    assert rules.TITLE_RULE_ID not in active.handle.values
    assert rules.TITLE_RULE_ID in active.handle.removed


# ---------------------------------------------------------------- 精准路与普通回合


def test_exact_title_and_alias_hits_only_inject_current_matching_item(active):
    add(active, "三体", aliases=("地球往事",), note="刘慈欣创作的科幻小说")
    add(active, "银河帝国", aliases=("基地系列",), note="阿西莫夫创作的科幻小说")

    result = inject(active, "地球往事这一部怎么样")
    assert len(result) == 1
    assert "三体" in result[0] and "刘慈欣创作的科幻小说" in result[0]
    assert "银河帝国" not in result[0] and "基地系列" not in result[0]
    assert blocks.GUARD in result[0]
    # 动态块是一轮消费品；没有新规则回调时不得重复注入。
    assert active.mod.dynamic_blocks(turn("地球往事这一部怎么样")) == ()


def test_unmatched_turn_and_other_mod_rule_are_zero_injection(active):
    add(active, "三体", aliases=("地球往事",))
    current = turn("今天只是普通聊天")
    active.mod.on_rule_hits(current, (hit("another_mod_rule"),))
    assert active.mod.dynamic_blocks(current) == ()
    active.mod.on_rule_hits(current, ())
    assert active.mod.dynamic_blocks(current) == ()


def test_stale_hit_marker_cannot_leak_into_the_next_turn(active):
    add(active, "三体")
    first = turn("聊三体", number=1, now=100)
    active.mod.on_rule_hits(first, (hit(),))
    second = turn("完全无关的下一轮", number=2, now=200)
    assert active.mod.dynamic_blocks(second) == ()
    assert active.mod.dynamic_blocks(first) == ()


def test_direct_hit_beats_stale_carry_context(active):
    add(active, "三体", aliases=("地球往事",))
    add(active, "银河帝国", aliases=("基地系列",))
    first = turn("聊地球往事", number=1)
    active.mod.on_rule_hits(first, (hit(),))
    assert "三体" in "\n".join(active.mod.dynamic_blocks(first))

    second = turn("改聊基地系列", number=2, now=1_800_000_001)
    active.mod.on_rule_hits(second, (hit(),))
    text = "\n".join(active.mod.dynamic_blocks(second))
    assert "银河帝国" in text and "三体" not in text


# ---------------------------------------------------------------- 真 CC-11 顺延窗口


def test_real_cc11_carry_turns_preserve_original_title_for_followups(active):
    """用真实 ``RuleMatcher`` 验证：直接命中后可顺延 params 指定的轮数。"""
    from app.rule_matcher import RuleMatcher

    add(active, "三体", aliases=("地球往事",), note="刘慈欣创作的科幻小说")
    keywords, carry = active.handle.values[rules.TITLE_RULE_ID]
    matcher = RuleMatcher()
    assert matcher.register(
        "shared_shelf", rules.TITLE_RULE_ID, keywords=keywords, carry_turns=carry,
    )

    texts = ("聊地球往事", "它属于哪个类别？", "那句客观词条是什么？")
    for index, text in enumerate(texts, start=1):
        current = turn(text, number=index, now=1_800_000_000 + index)
        active.mod.on_rule_hits(current, matcher.scan_turn(text))
        rendered = "\n".join(active.mod.dynamic_blocks(current))
        assert "三体" in rendered
        assert "刘慈欣创作的科幻小说" in rendered

    # carry_turns=2：之后没有新命中必须归零，不允许无限顺延。
    final = turn("已经换话题了", number=4, now=1_800_000_004)
    active.mod.on_rule_hits(final, matcher.scan_turn(final.text))
    assert active.mod.dynamic_blocks(final) == ()


def test_inventory_carry_remembers_directly_named_category(active):
    from app.rule_matcher import RuleMatcher

    add(active, "客观书", category="书", note="客观书籍描述")
    add(active, "太空电影", category="电影", note="太空题材电影")
    keywords, carry = active.handle.values[rules.INVENTORY_RULE_ID]
    matcher = RuleMatcher()
    assert matcher.register(
        "shared_shelf", rules.INVENTORY_RULE_ID, keywords=keywords, carry_turns=carry,
    )

    first = turn("给我看看看过的书", number=1)
    active.mod.on_rule_hits(first, matcher.scan_turn(first.text))
    text = "\n".join(active.mod.dynamic_blocks(first))
    assert "客观书" in text and "太空电影" not in text

    followup = turn("其中哪本先聊过？", number=2, now=1_800_000_001)
    active.mod.on_rule_hits(followup, matcher.scan_turn(followup.text))
    carried_text = "\n".join(active.mod.dynamic_blocks(followup))
    assert "客观书" in carried_text and "太空电影" not in carried_text


# ---------------------------------------------------------------- 盘点路与严格限量


def test_category_inventory_only_injects_requested_category(active):
    add(active, "客观书", category="书", note="客观书籍描述")
    add(active, "太空电影", category="电影", note="太空题材电影")
    current = turn("把看过的电影列一下", number=1)
    active.mod.on_rule_hits(current, (hit(rules.INVENTORY_RULE_ID),))

    (block,) = active.mod.dynamic_blocks(current)
    assert "太空电影" in block and "太空题材电影" in block
    assert "客观书" not in block
    assert blocks.GUARD in block


def test_generic_inventory_and_precise_hit_can_produce_two_small_blocks(active):
    add(active, "三体", aliases=("地球往事",), category="书", note="刘慈欣创作的科幻小说")
    add(active, "太空电影", category="电影", note="太空题材电影")
    current = turn("按我口味聊聊三体", number=1)
    active.mod.on_rule_hits(current, (hit(), hit(rules.INVENTORY_RULE_ID)))

    result = active.mod.dynamic_blocks(current)
    assert len(result) == 2
    assert "三体" in result[0] and "刘慈欣创作的科幻小说" in result[0]
    assert "太空电影" not in result[0]
    assert "三体" in result[1] and "太空电影" in result[1]


def test_precise_injection_never_exceeds_params_limit_or_contains_unmatched_titles(
    host, tmp_path, monkeypatch
):
    runtime = Runtime(
        tmp_path / "modsdata" / "shared_shelf", params.Params(max_inject_entries=2), clock=lambda: 100,
    )
    monkeypatch.setattr(host, "_runtime", runtime)
    # 共同别名的归属由书架层保证唯一；这里用同一文本中的多个真实作品名触发多条命中。
    for index in range(5):
        assert runtime.add_item(
            f"作品{index}", category="书", status="已完成", note=f"第{index}条客观描述", now=index,
        ).ok
    text = "一起聊作品0、作品1、作品2、作品3和作品4"
    current = turn(text)
    host.on_rule_hits(current, (hit(),))

    (block,) = host.dynamic_blocks(current)
    assert sum(f"《作品{index}》" in block for index in range(5)) == 2
    assert block.count("客观描述") <= runtime.params.max_inject_entries
    assert "《未入架电影》" not in block


def test_inventory_is_capped_across_all_categories_and_not_a_full_table(
    host, tmp_path, monkeypatch
):
    runtime = Runtime(
        tmp_path / "modsdata" / "shared_shelf", params.Params(max_inventory_entries=3), clock=lambda: 100,
    )
    monkeypatch.setattr(host, "_runtime", runtime)
    for index in range(10):
        assert runtime.add_item(
            f"第{index}本书", category="书", status="已完成", note=f"第{index}条客观描述", now=index,
        ).ok
    assert runtime.add_item("不入本轮的太空电影", category="电影", note="太空题材电影").ok

    current = turn("盘点之前聊过的")
    host.on_rule_hits(current, (hit(rules.INVENTORY_RULE_ID),))
    (block,) = host.dynamic_blocks(current)
    assert block.count("客观描述") == 3
    assert "太空题材电影" not in block
    assert "不入本轮的太空电影" not in block


def test_inventory_limit_orders_strong_attitude_then_recency(host, tmp_path, monkeypatch):
    runtime = Runtime(
        tmp_path / "modsdata" / "shared_shelf", params.Params(max_inventory_entries=2), clock=lambda: 100,
    )
    monkeypatch.setattr(host, "_runtime", runtime)
    assert runtime.add_item("在看新书", category="书", status="在看", now=999).ok
    assert runtime.add_item("旧弃坑书", category="书", status="弃坑", now=100).ok
    assert runtime.add_item("旧完成书", category="书", status="已完成", now=200).ok

    current = turn("看看书单")
    host.on_rule_hits(current, (hit(rules.INVENTORY_RULE_ID),))
    (block,) = host.dynamic_blocks(current)
    assert "旧完成书" in block and "旧弃坑书" in block
    assert "在看新书" not in block
