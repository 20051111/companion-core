r"""CC-11 的不可变、区分大小写的子串匹配器，无业务词表。

每组至少一项：字面词最多 256 项、每项 256 码点；正则最多 32 项、
每项 256 码点。两者合计最多 8192 码点，去重前计费，拒绝空白项。
正则仅支持首 ^、尾 $、字面字符、转义标点、点号、\d\s\w 及其大写
反类、字符类（含取反和范围），单字符后可接 ?、{n} 或 {m,n}。
禁止分组、分支、开放上界和零宽整式。每次最多重复 32 次，单式最长
256 字符、至多 64 种长度组合；全组展开成本（各式的最大宽度乘长度
组合数，字符类按源码长度加权）不超过 8192。因仅重复单字符且限制了
所有量词选择数的乘积，每个搜索起点的回溯工作有固定上界。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from string import punctuation


_ERROR = "invalid rule patterns"
_COUNT = re.compile(r"\{([0-9]{1,2})(?:,([0-9]{1,2}))?\}")


def _items(values: object, limit: int) -> tuple[str, ...]:
    if type(values) not in (tuple, list, set, frozenset) or len(values) > limit:
        raise ValueError(_ERROR)
    items = tuple(values)
    if any(type(item) is not str or len(item) > 256 or not item.strip() for item in items):
        raise ValueError(_ERROR)
    return items


def _escape(source: str, i: int) -> tuple[str, int]:
    if i + 1 < len(source):
        char = source[i + 1]
        if char in 'dDsSwW':
            return '\\' + char, i + 2
        if char in punctuation:
            return re.escape(char), i + 2
    raise ValueError(_ERROR)


def _character_class(source: str, i: int) -> tuple[str, int]:
    i += 1
    negative = source.startswith('^', i)
    i += int(negative)
    parts = []
    while i < len(source) and source[i] != ']':
        char = source[i]
        if char == '\\':
            escaped, i = _escape(source, i)
            parts.append(escaped)
            continue
        if char == '[':
            raise ValueError(_ERROR)
        i += 1
        if char == '-':
            if parts and not source.startswith(']', i):
                raise ValueError(_ERROR)
        elif source.startswith('-', i) and i + 1 < len(source) and source[i + 1] != ']':
            end = source[i + 1]
            if end in '[\\-' or end < char:
                raise ValueError(_ERROR)
            parts.append(re.escape(char) + '-' + re.escape(end))
            i += 2
            continue
        parts.append(re.escape(char))
    if not parts or i == len(source):
        raise ValueError(_ERROR)
    return ('[^' if negative else '[') + ''.join(parts) + ']', i + 1


def _checked_regex(source: str) -> tuple[str, int]:
    # 只从已验证的单字符原子重建表达式，不透传正则片段。
    anchored = source.startswith('^')
    i = int(anchored)
    parts = ['^'] if anchored else []
    minimum = width = cost = 0
    choices = 1
    while i < len(source):
        start = i
        char = source[i]
        if char == '$' and i == len(source) - 1:
            parts.append('$')
            break
        if char == '[':
            atom, i = _character_class(source, i)
        elif char == '\\':
            atom, i = _escape(source, i)
        elif char in '^$]()|*+?{}':
            raise ValueError(_ERROR)
        else:
            atom = '.' if char == '.' else re.escape(char)
            i += 1
        weight = i - start
        low = high = 1
        if source.startswith('?', i):
            low = 0
            i += 1
        elif source.startswith('{', i):
            count = _COUNT.match(source, i)
            if count is None:
                raise ValueError(_ERROR)
            low = int(count[1])
            high = int(count[2]) if count[2] is not None else low
            if not (low <= high <= 32 and high > 0):
                raise ValueError(_ERROR)
            i = count.end()
        minimum += low
        width += high
        cost += high * weight
        choices *= high - low + 1
        if width > 256 or choices > 64:
            raise ValueError(_ERROR)
        parts.append(atom)
        if (low, high) != (1, 1):
            parts.append(f'{{{low},{high}}}')
    if not minimum:
        raise ValueError(_ERROR)
    return ''.join(parts), cost * choices


@dataclass(frozen=True, slots=True)
class CompiledPatterns:
    _pattern: re.Pattern[str]

    def first_match(self, text: str) -> str | None:
        if type(text) is not str:
            raise ValueError(_ERROR)
        match = self._pattern.search(text)
        return match.group(0) if match is not None else None

    def matches(self, text: str) -> bool:
        return self.first_match(text) is not None


def compile_patterns(*, keywords=(), regexes=()) -> CompiledPatterns:
    """接受 list、tuple、set 或 frozenset；任一项非法则整组拒绝。"""
    words = _items(keywords, 256)
    expressions = _items(regexes, 32)
    if not (words or expressions) or sum(map(len, words + expressions)) > 8192:
        raise ValueError(_ERROR)
    alternatives = [re.escape(word) for word in dict.fromkeys(words)]
    budget = 8192
    for source in dict.fromkeys(expressions):
        checked, cost = _checked_regex(source)
        budget -= cost
        if budget < 0:
            raise ValueError(_ERROR)
        alternatives.append(checked)
    try:
        return CompiledPatterns(re.compile('|'.join(alternatives)))
    except re.error:
        raise ValueError(_ERROR) from None
