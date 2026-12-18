"""C7b Stage 3：结构化用户档案增量写入器（``app/profile_writer.py``）离线契约测试。

全部离线：只用 ``tmp_path`` 里的假 USER.md 与 Fake ``backup``，零真实 Git、零真实
``memory/``、零网络 / LLM / embedding。钉死本 Stage 的公开契约：

1. 公开接口只有两个：``ProfileDelta(section, action, entry, previous=None)`` 与
   ``apply_profile_deltas(user_path, deltas, *, backup)``；``backup`` 是**无参可调用**，
   在真正落盘之前被调用（提交前置保障由调用方实现，测试只验证时序）。
2. 区块键只接受不带方括号的 ``Hard_Constraints`` / ``Shared_Glossary`` / ``Current_Context``；
   动作只接受 ``add`` / ``update`` / ``remove``。非法区块 / 非法动作 / 非法条目一律整批拒绝
   （``ValueError``），绝不静默丢批、绝不半批落盘。
3. 文件格式：区块头是独占一行的 ``[区块键]``，条目是区块头之下的 ``- 条目`` 行；
   区块之外的一切（旧版 XML 正文、``<!-- -->`` 注释、空行）逐字节保留。
4. ``add`` 幂等去重（批次内与跨批次都不产生重复行），区块缺失时追加在文件末尾；
   ``update`` 通过 ``previous`` **原位**替换旧条目；``remove`` 按 ``entry`` 删除条目。
5. 冲突（``update`` 的 ``previous`` 不存在 / ``remove`` 的 ``entry`` 不存在）整批拒绝，
   文件逐字节不变；被拒绝或无变化的批次**不得**调用 ``backup``。
6. ``backup`` 返回 ``False`` / ``None`` 或抛异常时一律不落盘，文件保持旧内容；
   被调用时文件必须仍是旧内容。
7. 拒绝全文覆写：``entry`` / ``previous`` 必须是单行、非空、不含区块头的文本，
   整篇文档或带 ``[区块键]`` 行的内容一律拒绝。
"""

from __future__ import annotations

import pytest

from app.profile_writer import ProfileDelta, apply_profile_deltas

LEGACY = """<!-- 旧版注释：USER.md 由用户手写，程序只读 -->
<name>阿岚</name>
<location>杭州</location>
<background>
长期背景：自由职业
</background>
"""

SEEDED = """<!-- 旧版注释：USER.md 由用户手写，程序只读 -->
<name>阿岚</name>
<location>杭州</location>

[Hard_Constraints]
- 不吃辣
- 十一点后别打扰

[Shared_Glossary]
- 「小满」指周五晚上

[Current_Context]
- 本周在准备搬家
"""


@pytest.fixture
def user_path(tmp_path):
    path = tmp_path / "USER.md"
    path.write_text(LEGACY, encoding="utf-8")
    return path


@pytest.fixture
def seeded_path(tmp_path):
    path = tmp_path / "USER.md"
    path.write_text(SEEDED, encoding="utf-8")
    return path


class FakeBackup:
    """无参 backup 替身：记录调用次数与调用瞬间的文件内容。"""

    def __init__(self, path, result=True):
        self._path = path
        self._result = result
        self.calls = 0
        self.snapshots: list[str] = []

    def __call__(self):
        self.calls += 1
        self.snapshots.append(self._path.read_text(encoding="utf-8"))
        if isinstance(self._result, BaseException):
            raise self._result
        return self._result


def _read(path) -> str:
    return path.read_text(encoding="utf-8")


def _sections(text: str) -> dict[str, list[str]]:
    """按契约解析：``[区块键]`` 头 + 其下的 ``- 条目`` 行。"""
    parsed: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            current = stripped[1:-1]
            parsed.setdefault(current, [])
        elif current is not None and stripped.startswith("- "):
            parsed[current].append(stripped[2:].strip())
    return parsed


def _apply(path, deltas, backup):
    """允许实现抛异常：调用方只关心“是否落盘”。"""
    try:
        return apply_profile_deltas(path, deltas, backup=backup)
    except Exception:
        return None


# ---------------------------------------------------------------- 追加与保留


def test_add_creates_all_three_sections_after_legacy_body(user_path):
    original = _read(user_path)
    backup = FakeBackup(user_path)

    apply_profile_deltas(user_path, [
        ProfileDelta("Hard_Constraints", "add", "不吃辣"),
        ProfileDelta("Shared_Glossary", "add", "「小满」指周五晚上"),
        ProfileDelta("Current_Context", "add", "本周在准备搬家"),
    ], backup=backup)

    text = _read(user_path)
    # 旧版 XML 正文与注释必须保留，且新区块只能追加在正文之后。
    assert "<!-- 旧版注释：USER.md 由用户手写，程序只读 -->" in text
    assert "<name>阿岚</name>" in text
    assert "<location>杭州</location>" in text
    assert "<background>" in text and "</background>" in text
    assert text.index("</background>") < text.index("[Hard_Constraints]")
    assert _sections(text) == {
        "Hard_Constraints": ["不吃辣"],
        "Shared_Glossary": ["「小满」指周五晚上"],
        "Current_Context": ["本周在准备搬家"],
    }
    assert backup.calls == 1
    # backup 必须在写盘之前调用：此刻文件仍是旧内容。
    assert backup.snapshots == [original]


def test_add_appends_missing_section_without_touching_existing_ones(seeded_path):
    backup = FakeBackup(seeded_path)
    apply_profile_deltas(seeded_path, [
        ProfileDelta("Current_Context", "add", "下个月要换城市"),
    ], backup=backup)

    text = _read(seeded_path)
    assert _sections(text)["Hard_Constraints"] == ["不吃辣", "十一点后别打扰"]
    assert _sections(text)["Shared_Glossary"] == ["「小满」指周五晚上"]
    assert _sections(text)["Current_Context"] == ["本周在准备搬家", "下个月要换城市"]
    assert "<!-- 旧版注释：USER.md 由用户手写，程序只读 -->" in text
    assert backup.calls == 1


# ---------------------------------------------------------------- 改与删


def test_update_replaces_entry_in_place(seeded_path):
    backup = FakeBackup(seeded_path)
    apply_profile_deltas(seeded_path, [
        ProfileDelta("Hard_Constraints", "update", "微辣可以，重辣不行", previous="不吃辣"),
    ], backup=backup)

    parsed = _sections(_read(seeded_path))
    assert parsed["Hard_Constraints"] == ["微辣可以，重辣不行", "十一点后别打扰"]
    assert parsed["Shared_Glossary"] == ["「小满」指周五晚上"]
    assert parsed["Current_Context"] == ["本周在准备搬家"]
    assert backup.calls == 1


def test_remove_deletes_only_the_named_entry(seeded_path):
    backup = FakeBackup(seeded_path)
    apply_profile_deltas(seeded_path, [
        ProfileDelta("Hard_Constraints", "remove", "十一点后别打扰"),
    ], backup=backup)

    text = _read(seeded_path)
    parsed = _sections(text)
    assert parsed["Hard_Constraints"] == ["不吃辣"]
    assert parsed["Shared_Glossary"] == ["「小满」指周五晚上"]
    assert parsed["Current_Context"] == ["本周在准备搬家"]
    assert "十一点后别打扰" not in text
    assert backup.calls == 1


def test_same_entry_in_two_sections_is_kept_per_section(seeded_path):
    apply_profile_deltas(seeded_path, [
        ProfileDelta("Current_Context", "add", "不吃辣"),
    ], backup=FakeBackup(seeded_path))

    parsed = _sections(_read(seeded_path))
    assert parsed["Hard_Constraints"] == ["不吃辣", "十一点后别打扰"]
    assert parsed["Current_Context"] == ["本周在准备搬家", "不吃辣"]


# ---------------------------------------------------------------- 幂等与去重


def test_reapplying_the_same_batch_is_idempotent_and_skips_backup(seeded_path):
    deltas = [
        ProfileDelta("Hard_Constraints", "add", "不吃辣"),  # 已存在 → 去重
        ProfileDelta("Shared_Glossary", "add", "「小满」指周五晚上"),  # 已存在 → 去重
    ]
    first = FakeBackup(seeded_path)
    apply_profile_deltas(seeded_path, deltas, backup=first)
    after_first = _read(seeded_path)

    second = FakeBackup(seeded_path)
    apply_profile_deltas(seeded_path, deltas, backup=second)

    assert _read(seeded_path) == after_first
    assert second.calls == 0  # 无变化不备份


def test_duplicate_add_inside_one_batch_writes_one_entry(user_path):
    backup = FakeBackup(user_path)
    apply_profile_deltas(user_path, [
        ProfileDelta("Hard_Constraints", "add", "不吃辣"),
        ProfileDelta("Hard_Constraints", "add", "不吃辣"),
    ], backup=backup)

    assert _sections(_read(user_path))["Hard_Constraints"] == ["不吃辣"]
    assert backup.calls == 1


def test_empty_batch_changes_nothing_and_skips_backup(seeded_path):
    original = _read(seeded_path)
    backup = FakeBackup(seeded_path)
    apply_profile_deltas(seeded_path, [], backup=backup)

    assert _read(seeded_path) == original
    assert backup.calls == 0


# ---------------------------------------------------------------- 冲突整批拒绝


def test_update_with_unknown_previous_rejects_whole_batch(seeded_path):
    original = _read(seeded_path)
    backup = FakeBackup(seeded_path)

    with pytest.raises(ValueError):
        apply_profile_deltas(seeded_path, [
            ProfileDelta("Hard_Constraints", "add", "不吃辣"),
            ProfileDelta("Hard_Constraints", "update", "微辣可以", previous="完全不存在的老条目"),
        ], backup=backup)

    assert _read(seeded_path) == original
    assert backup.calls == 0


def test_remove_with_unknown_entry_rejects_whole_batch(seeded_path):
    original = _read(seeded_path)
    backup = FakeBackup(seeded_path)

    with pytest.raises(ValueError):
        apply_profile_deltas(seeded_path, [
            ProfileDelta("Current_Context", "add", "下周搬家"),
            ProfileDelta("Shared_Glossary", "remove", "不存在的黑话"),
        ], backup=backup)

    assert _read(seeded_path) == original
    assert backup.calls == 0


# ---------------------------------------------------------------- 枚举与覆写拒绝


@pytest.mark.parametrize("section", [
    "hard_constraints", "[Hard_Constraints]", "Hard Constraints", "Secrets", "",
])
def test_illegal_section_rejects_whole_batch(seeded_path, section):
    original = _read(seeded_path)
    backup = FakeBackup(seeded_path)

    with pytest.raises(ValueError):
        apply_profile_deltas(seeded_path, [
            ProfileDelta("Current_Context", "add", "下周搬家"),
            ProfileDelta(section, "add", "越权条目"),
        ], backup=backup)

    assert _read(seeded_path) == original
    assert backup.calls == 0


@pytest.mark.parametrize("action", ["replace", "upsert", "ADD", "delete", ""])
def test_illegal_action_rejects_whole_batch(seeded_path, action):
    original = _read(seeded_path)
    backup = FakeBackup(seeded_path)

    with pytest.raises(ValueError):
        apply_profile_deltas(seeded_path, [
            ProfileDelta("Current_Context", "add", "下周搬家"),
            ProfileDelta("Hard_Constraints", action, "越权条目"),
        ], backup=backup)

    assert _read(seeded_path) == original
    assert backup.calls == 0


@pytest.mark.parametrize("entry", [
    "",
    "   ",
    "第一行\n第二行",
    "[Hard_Constraints]\n- 整篇覆写",
    "<user_profile>\n<name>新名字</name>\n</user_profile>",
])
def test_full_text_overwrite_entry_is_rejected(seeded_path, entry):
    original = _read(seeded_path)
    backup = FakeBackup(seeded_path)

    with pytest.raises(ValueError):
        apply_profile_deltas(seeded_path, [
            ProfileDelta("Hard_Constraints", "add", entry),
        ], backup=backup)

    assert _read(seeded_path) == original
    assert backup.calls == 0


def test_full_document_as_previous_is_rejected(seeded_path):
    original = _read(seeded_path)
    backup = FakeBackup(seeded_path)

    with pytest.raises(ValueError):
        apply_profile_deltas(seeded_path, [
            ProfileDelta("Hard_Constraints", "update", "新条目", previous=original),
        ], backup=backup)

    assert _read(seeded_path) == original
    assert backup.calls == 0


# ---------------------------------------------------------------- backup 前置保障


@pytest.mark.parametrize("result", [False, None])
def test_backup_failure_blocks_write(seeded_path, result):
    original = _read(seeded_path)
    backup = FakeBackup(seeded_path, result=result)

    _apply(seeded_path, [
        ProfileDelta("Hard_Constraints", "add", "不喝咖啡"),
    ], backup)

    assert _read(seeded_path) == original
    assert backup.calls == 1
    assert backup.snapshots == [original]


def test_backup_exception_blocks_write(seeded_path):
    original = _read(seeded_path)
    backup = FakeBackup(seeded_path, result=RuntimeError("git commit 失败"))

    _apply(seeded_path, [
        ProfileDelta("Hard_Constraints", "add", "不喝咖啡"),
    ], backup)

    assert _read(seeded_path) == original
    assert backup.calls == 1
    assert backup.snapshots == [original]


def test_backup_is_not_called_when_batch_has_no_effect(seeded_path):
    backup = FakeBackup(seeded_path)
    apply_profile_deltas(seeded_path, [
        ProfileDelta("Hard_Constraints", "add", "不吃辣"),  # 已存在
    ], backup=backup)

    assert backup.calls == 0
