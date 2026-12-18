"""``shared_shelf`` 的动态区注入块渲染（纯函数、零 IO、零日志、零 LLM）。

职责边界：

- **只渲染命中条目**：入参是运行态已按上限挑好的少数条目（精准路）或按类别挑好的精简清单
  （盘点路），本模块只负责把它们渲染成动态区尾部注入文本；
- **绝不返回全表**：所有渲染函数都强制执行条数上限（超出的条目直接丢弃），无条目即返回空串；
- **绝不触碰静态头部**：本模块产出的文本只允许经宿主 ``dynamic_blocks`` 注入动态区，
  **绝不进入** ``system_instruction``；
- **零虚构**：只陈述书架里真实存在的作品、类别、状态与夜间预制好的客观词条，
  不编造评价、剧情、评分或「我们一起看过」这类未发生的经历；
- **克制护栏**：每个块固定附带 :data:`GUARD`（仅在话题确实相关时自然衔接、切忌逐字复述、
  话题无关直接忽略）；
- **绝不抛异常**：字段缺失、类型错乱的输入一律降级为空串 / 跳过该条，不做极端防御加码。

本模块不 import ``app``、不 import 兄弟 mod、不读文件、不写文件、不打日志、不读系统时间；
同包 ``shelf`` 只在需要类别 / 状态中文标签时经 :func:`_shelf` 延迟取用。
"""
from __future__ import annotations

import importlib

__all__ = (
    "DEFAULT_MAX_ENTRIES",
    "GUARD",
    "INVENTORY_HEAD",
    "TITLE_HEAD",
    "entry_line",
    "inventory_block",
    "title_block",
)

#: 精准路默认注入条数上限（与 ``params.DEFAULTS.max_inject_entries`` 同一口径）。
DEFAULT_MAX_ENTRIES = 2

#: 注入块必须携带的克制护栏（逐字固定）。
GUARD = (
    "护栏：仅在话题确实涉及这些作品时自然衔接，切忌像背数据库一样逐字复述；"
    "话题无关时直接忽略；不得编造未聊过的经历、评价或评分。"
)

#: 精准路块首行。
TITLE_HEAD = "书架记忆（用户真实聊过的作品，仅本轮临时参考，不沉淀进长期历史）："

#: 盘点路块首行。
INVENTORY_HEAD = "书架盘点（用户真实聊过的作品清单，仅本轮临时参考，不沉淀进长期历史）："

#: 单条渲染时各字段的长度上限（避免异常长文本撑爆动态区）。
_TITLE_CHARS = 80
_NOTE_CHARS = 120

_FALLBACK_PACKAGE = "mods.shared_shelf"

#: 同包 ``shelf`` 模块缓存（模块级只放空字典，零调用）。
_SHELF_CACHE: dict[str, object] = {}


def _shelf():
    """延迟取用同包 ``shelf`` 模块（模块级零 import 副作用）。"""
    cached = _SHELF_CACHE.get("shelf")
    if cached is not None:
        return cached
    package = __name__.rsplit(".", 1)[0] if "." in __name__ else _FALLBACK_PACKAGE
    try:
        module = importlib.import_module(f"{package}.shelf")
    except Exception:
        module = importlib.import_module(f"{_FALLBACK_PACKAGE}.shelf")
    _SHELF_CACHE["shelf"] = module
    return module


def _text(value: object, limit: int) -> str:
    """展示用短文本：只接受 ``str``，折叠空白并裁长度；其余一律空串。"""
    if type(value) is not str:
        return ""
    cleaned = " ".join(value.split())
    return cleaned[:limit]


def _limit(value: object, fallback: int) -> int:
    """条数上限归一：只接受非负 ``int``（拒绝 ``bool``），其余回退 ``fallback``。"""
    if type(value) is int and value >= 0:
        return value
    return fallback


def _labels() -> tuple[dict, dict]:
    """类别 / 状态中文标签（取自 ``shelf``；取用失败时回退空映射）。"""
    try:
        module = _shelf()
        return dict(module.CATEGORY_LABELS), dict(module.STATUS_LABELS)
    except Exception:
        return {}, {}


def entry_line(item: object) -> str:
    """单条渲染：``《标题》（类别·状态）词条``；无有效标题即空串。"""
    title = _text(getattr(item, "title", ""), _TITLE_CHARS)
    if not title:
        return ""
    category_labels, status_labels = _labels()
    category = getattr(item, "category", "")
    status = getattr(item, "status", "")
    category_text = category_labels.get(category, category) if isinstance(category, str) else ""
    status_text = status_labels.get(status, status) if isinstance(status, str) else ""
    tags = "·".join(part for part in (category_text, status_text) if part)
    head = f"《{title}》" + (f"（{tags}）" if tags else "")
    note = _text(getattr(item, "note", ""), _NOTE_CHARS)
    return f"{head}{note}" if note else head


def _lines(items: object, limit: int) -> list[str]:
    """按上限挑出可渲染的条目行（非法元素静默跳过）。"""
    if not isinstance(items, (tuple, list)) or limit <= 0:
        return []
    lines: list[str] = []
    for item in items:
        if len(lines) >= limit:
            break
        line = entry_line(item)
        if line:
            lines.append(line)
    return lines


def title_block(items: object, *, max_entries: object = DEFAULT_MAX_ENTRIES) -> str:
    """精准路注入块：最多 ``max_entries`` 条命中词条 + 护栏；无条目即空串。"""
    try:
        lines = _lines(items, _limit(max_entries, DEFAULT_MAX_ENTRIES))
        if not lines:
            return ""
        return "\n".join([TITLE_HEAD, *lines, GUARD])
    except Exception:
        return ""


def inventory_block(groups: object, *, max_entries: object = DEFAULT_MAX_ENTRIES) -> str:
    """盘点路注入块：``groups`` 为 ``(类别, 条目序列)`` 序列，按类别渲染并统一限条数。

    合计最多 ``max_entries`` 条（跨类别累计），**绝不渲染全表**；无条目即空串。
    """
    try:
        limit = _limit(max_entries, DEFAULT_MAX_ENTRIES)
        if limit <= 0 or not isinstance(groups, (tuple, list)):
            return ""
        category_labels, _ = _labels()
        lines: list[str] = []
        rendered = 0  # 已渲染的条目总数（跨类别累计），不是分组数
        for group in groups:
            if rendered >= limit:
                break
            if not isinstance(group, (tuple, list)) or len(group) != 2:
                continue
            category, items = group
            picked = _lines(items, limit - rendered)
            if not picked:
                continue
            rendered += len(picked)
            label = category_labels.get(category, category) if isinstance(category, str) else ""
            head = f"{label}：" if label else ""
            lines.append(head + "；".join(picked))
        if not lines:
            return ""
        return "\n".join([INVENTORY_HEAD, *lines, GUARD])
    except Exception:
        return ""
