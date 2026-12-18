"""日结时按结构化增量维护 USER.md；不负责调度或刷新静态头。"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile


SECTIONS = ("Hard_Constraints", "Shared_Glossary", "Current_Context")
_HEADER = re.compile(r"\[([^\[\]]+)\]")


@dataclass(frozen=True)
class ProfileDelta:
    section: str
    action: str
    entry: str
    previous: str | None = None


def _entry(value: str) -> str:
    if not isinstance(value, str) or value.splitlines() != [value]:
        raise ValueError("profile entry must be one line")
    value = value.strip()
    if not value or _HEADER.fullmatch(value) or "<!--" in value or "-->" in value:
        raise ValueError("expected a profile entry, not a document or section")
    return value


def _batch(deltas: Iterable[ProfileDelta]) -> dict[str, list[ProfileDelta]]:
    if isinstance(deltas, (str, bytes, dict)):
        raise ValueError("expected a batch of profile deltas")
    groups: dict[str, list[ProfileDelta]] = {}
    # 同批不按模型输出顺序裁决冲突：更新的源和目标都不能再被另一操作改写。
    claimed: dict[tuple[str, str], ProfileDelta] = {}
    for item in deltas:
        if not isinstance(item, ProfileDelta) or item.section not in SECTIONS:
            raise ValueError("invalid profile delta or section")
        if item.action not in ("add", "update", "remove"):
            raise ValueError("invalid profile action")
        if (item.action == "update") != (item.previous is not None):
            raise ValueError("previous is required only for update")
        previous = _entry(item.previous) if item.previous is not None else None
        delta = ProfileDelta(item.section, item.action, _entry(item.entry), previous)
        for text in (delta.entry, previous):
            if text is not None and claimed.setdefault((delta.section, text), delta) != delta:
                raise ValueError(f"conflicting profile deltas in {delta.section}")
        group = groups.setdefault(delta.section, [])
        if delta not in group:
            group.append(delta)
    return groups


def _merge(
    lines: list[str], group: list[ProfileDelta], newline: str, *,
    comments: set[int] | None = None,
) -> list[str]:
    # 只管理独立的 '- 条目' 行；正文、注释等原样保留。
    positions: dict[str, list[int]] = {}
    for i, line in enumerate(lines):
        text = line.strip()
        if text.startswith("- ") and not (comments and i in comments):
            positions.setdefault(text[2:].strip(), []).append(i)
    additions = []
    for delta in group:
        target = positions.get(delta.entry, [])
        source = positions.get(delta.previous or delta.entry, [])
        if delta.action == "remove":
            if not source:
                raise ValueError(f"profile remove source missing in {delta.section}")
            for i in source:
                lines[i] = ""
            continue
        if delta.action == "update" and not source and not target:
            raise ValueError(f"profile update source missing in {delta.section}")
        if target:  # 已存在或重放更新：保留一个目标条目。
            keep = target[0]
        elif source and delta.previous is not None:
            keep = source[0]
            lines[keep] = lines[keep].replace(delta.previous, delta.entry, 1)
        else:
            additions.append(f"- {delta.entry}{newline}")
            continue
        for i in source + target:
            if i != keep:
                lines[i] = ""
    if additions:
        end = len(lines)
        while end and not lines[end - 1].strip():
            end -= 1
        if end and not lines[end - 1].endswith(("\r", "\n")):
            lines[end - 1] += newline
        lines[end:end] = additions
    return lines


def _render(original: str, groups: dict[str, list[ProfileDelta]]) -> str:
    newline = "\r\n" if "\r\n" in original else "\n"
    lines = original.splitlines(keepends=True)
    boundaries = []
    comments = set()
    in_comment = False
    for i, line in enumerate(lines):
        if in_comment or "<!--" in line:
            comments.add(i)
            for marker in re.findall(r"<!--|-->", line):
                in_comment = marker == "<!--"
            continue
        header = _HEADER.fullmatch(line.strip())
        if header or line.startswith("#"):
            boundaries.append((i, header[1] if header else None))
    end = len(lines)
    seen = set()
    for start, section in reversed(boundaries):
        if section in groups:
            if section in seen:
                raise ValueError(f"duplicate profile section: {section}")
            seen.add(section)
            lines[start:end] = _merge(
                lines[start:end], groups[section], newline,
                comments={i - start for i in comments if start <= i < end},
            )
        end = start
    result = "".join(lines)
    for section in SECTIONS:
        if section not in groups or section in seen:
            continue
        body = _merge([], groups[section], newline)
        if body:
            if result and not result.endswith(("\r", "\n")):
                result += newline
            if result and not result.endswith(newline * 2):
                result += newline
            result += f"[{section}]{newline}" + "".join(body)
    return result


def apply_profile_deltas(
    user_path: str | Path, deltas: Iterable[ProfileDelta], *, backup: Callable[[], bool]
) -> bool:
    """实际写入返回 True；无变化返回 False。无效/冲突批次或备份失败抛异常。"""
    groups = _batch(deltas)
    if not groups:
        return False
    path = Path(user_path)
    original = path.read_bytes().decode("utf-8") if path.exists() else ""
    bom = "\ufeff" if original.startswith("\ufeff") else ""
    updated = bom + _render(original[len(bom):], groups)
    if updated == original:
        return False
    if backup() is not True:
        raise RuntimeError("profile backup was not confirmed")
    stream = NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            stream.write(updated.encode("utf-8"))
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    return True
