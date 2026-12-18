"""``shared_shelf`` 管理员命令解析与文本展示（CC-03）。

本模块只读取本地书架、调用既有运行态与纯规则 / 渲染函数；不调用模型、不联网，
也不 import ``night_digest`` 等兄弟 mod。所有异常都在 :func:`handle_command` 内隔离，
宿主只会拿到纯文本结果。
"""
from __future__ import annotations

import logging

from . import blocks, digest_card, rules, shelf

logger = logging.getLogger(__name__)

COMMAND_NAME = "/shelf"
USAGE = (
    "/shelf status | list [类别] | test <文本> | card | prune\n"
    "/shelf card（只展示夜间任务卡槽位与挂载状态；立即提取请用 /night_digest run）\n"
    "/shelf add <标题>|<类别 书|电影|剧|番|游戏|音乐>|<状态 在看在玩|已完成|弃坑|想看待玩>|"
    "<词条>|[<别名1,别名2>]\n"
    "/shelf del <标题或别名>"
)

#: 管理员工具也限制展示条数，避免把整张书架倾倒到 QQ。
LIST_LIMIT = 50

__all__ = ("COMMAND_NAME", "LIST_LIMIT", "USAGE", "handle_command")


def _type_name(exc: object) -> str:
    try:
        name = type(exc).__name__
    except Exception:  # pragma: no cover - 常规异常不会走到这里
        return "unknown"
    return ("".join(char for char in str(name) if char.isalnum() or char == "_") or "unknown")[:64]


def _int_param(runtime: object, name: str, fallback: int) -> int:
    value = getattr(getattr(runtime, "params", None), name, None)
    return value if type(value) is int and value >= 0 else fallback


def _refresh(callback: object) -> None:
    if callable(callback):
        callback()


def _status(runtime: object) -> str:
    summary = runtime.summary()
    if not isinstance(summary, dict):
        return "书架状态暂不可用"
    raw_counts = summary.get("by_category")
    counts = raw_counts if isinstance(raw_counts, dict) else {}
    category_text = "｜".join(
        f"{shelf.CATEGORY_LABELS.get(category, category)} {counts.get(category, 0)}"
        for category in shelf.CATEGORIES
    )
    return "\n".join((
        f"书架共 {summary.get('total', 0)} 条（上限 {summary.get('max_entries', 0)}）"
        f"｜规则词表 {summary.get('keyword_count', 0)} 个",
        f"按类别：{category_text}",
    ))


def _item_line(item: object) -> str:
    line = blocks.entry_line(item)
    if not line:
        return ""
    aliases = tuple(
        alias for alias in (getattr(item, "aliases", ()) or ()) if isinstance(alias, str) and alias
    )
    return line + (f"｜别名：{'、'.join(aliases)}" if aliases else "")


def _list(runtime: object, category_text: str) -> str:
    items = runtime.items()
    if not isinstance(items, (tuple, list)):
        return "书架读取失败（详见日志）"
    selected = tuple(items)
    heading = "书架"
    if category_text:
        category = shelf.normalize_category(category_text)
        if category is None:
            return "类别非法（仅支持 书 / 电影 / 剧 / 番 / 游戏 / 音乐）"
        selected = tuple(item for item in selected if getattr(item, "category", None) == category)
        heading = shelf.CATEGORY_LABELS.get(category, category)
    if not selected:
        return f"{heading}为空（可用 /shelf add 新增，或由夜间提取维护）"

    lines = [line for line in (_item_line(item) for item in selected[:LIST_LIMIT]) if line]
    omitted = len(selected) - min(len(selected), LIST_LIMIT)
    head = f"{heading}共 {len(selected)} 条，展示前 {min(len(selected), LIST_LIMIT)} 条"
    if omitted:
        head += f"（另有 {omitted} 条未展示）"
    return "\n".join([head, *lines])


def _test(runtime: object, text: str) -> str:
    """预览当轮直接命中与动态块；不推进宿主顺延窗口，也不修改任何状态。"""
    if not text:
        return "用法：/shelf test <文本>"

    title_terms = rules.title_keywords(runtime.rule_terms())
    title_hit = any(term in text for term in title_terms)
    entries = runtime.match(text) if title_hit else ()
    title_block = blocks.title_block(
        entries,
        max_entries=_int_param(runtime, "max_inject_entries", 2),
    ) if title_hit else ""

    inventory_hit = any(word in text for word in rules.INVENTORY_KEYWORDS)
    inventory_block = ""
    categories: tuple[str, ...] = ()
    if inventory_hit:
        categories = rules.detect_categories(text)
        groups = tuple(
            (category, runtime.inventory(category))
            for category in (categories or rules.category_order())
        )
        inventory_block = blocks.inventory_block(
            groups,
            max_entries=_int_param(runtime, "max_inventory_entries", 6),
        )

    hit_ids = tuple(
        rule_id for rule_id, hit in (
            (rules.TITLE_RULE_ID, title_hit),
            (rules.INVENTORY_RULE_ID, inventory_hit),
        ) if hit
    )
    previews = [block for block in (title_block, inventory_block) if block]
    lines = [
        "命中 rule_id：" + ("、".join(hit_ids) if hit_ids else "无"),
        f"{rules.TITLE_RULE_ID}：{'命中' if title_hit else '未命中'}"
        + (f"｜本地词条 {len(entries)} 条" if title_hit else ""),
        f"{rules.INVENTORY_RULE_ID}：{'命中' if inventory_hit else '未命中'}"
        + (f"｜点名类别：{'、'.join(categories)}" if categories else ""),
        "动态块文本：",
        *(previews or ["（无注入）"]),
    ]
    return "\n".join(lines)


def _add(runtime: object, payload: str, refresh_rules: object) -> str:
    fields = [field.strip() for field in payload.split("|")]
    if len(fields) < 4 or len(fields) > 5 or not all(fields[:3]):
        return "新增失败：需为 标题|类别|状态|词条|[别名1,别名2]\n" + USAGE
    title, category, status, raw_note = fields[:4]
    aliases = tuple(
        alias.strip()
        for alias in (fields[4] if len(fields) == 5 else "").replace("，", ",").split(",")
        if alias.strip()
    )
    result = runtime.add_item(
        title,
        aliases=aliases,
        category=category,
        status=status,
        note=raw_note or None,
    )
    if not getattr(result, "ok", False):
        return "新增失败：" + (getattr(result, "reason", "") or "操作未生效")
    _refresh(refresh_rules)
    item = getattr(result, "item", None)
    line = _item_line(item) if item is not None else title
    suffix = "（词条含评价或未发生经历，已按零虚构护栏丢弃）" if getattr(
        result, "note_rejected", False
    ) else ""
    return "已写入：" + line + suffix


def _delete(runtime: object, payload: str, refresh_rules: object) -> str:
    if not payload:
        return "用法：/shelf del <标题或别名>"
    result = runtime.remove_item(payload)
    if not getattr(result, "ok", False):
        return "删除失败：" + (getattr(result, "reason", "") or "操作未生效")
    _refresh(refresh_rules)
    removed = getattr(result, "item", None)
    title = getattr(removed, "title", "") or payload
    return f"已删除：{title}"


def _prune(runtime: object, refresh_rules: object) -> str:
    before = len(runtime.items())
    result = runtime.prune()
    if not getattr(result, "ok", False):
        return "整理失败：" + (getattr(result, "reason", "") or "操作未生效")
    after = len(runtime.items())
    _refresh(refresh_rules)
    return f"已按上限整理：{before} → {after} 条"


def _card(card_mounted: object) -> str:
    state = "已挂载" if card_mounted is True else "未挂载（需外部装配方显式挂卡）"
    return "\n".join((
        f"夜间任务卡槽位：{digest_card.SLOT}｜挂载状态：{state}",
        "夜间提取由 night_digest 驱动；立即执行请改用 /night_digest run。",
        "本命令不调用模型；白天只读本地词条并做规则匹配，零 LLM、零网络。",
    ))


def _dispatch(runtime: object, argument: object, refresh_rules: object, card_mounted: object) -> str:
    if runtime is None:
        return "shared_shelf 未激活"
    text = argument.strip() if isinstance(argument, str) else ""
    if text.startswith(COMMAND_NAME):
        text = text[len(COMMAND_NAME):].strip()
    if not text:
        return USAGE
    head, _, tail = text.partition(" ")
    action, tail = head.lower(), tail.strip()
    if action in ("help", "帮助"):
        return USAGE
    if action == "status":
        return _status(runtime)
    if action == "list":
        return _list(runtime, tail)
    if action == "test":
        return _test(runtime, tail)
    if action == "add":
        return _add(runtime, tail, refresh_rules)
    if action == "del":
        return _delete(runtime, tail, refresh_rules)
    if action == "prune":
        return _prune(runtime, refresh_rules)
    if action == "card":
        return _card(card_mounted)
    return USAGE


def handle_command(
    runtime: object,
    argument: object,
    refresh_rules: object = None,
    card_mounted: object = False,
) -> str:
    """``/shelf`` 唯一入口；任何异常均转为脱敏日志与纯文本提示。"""
    try:
        return _dispatch(runtime, argument, refresh_rules, card_mounted)
    except Exception as exc:
        logger.warning("shared_shelf: command failed (error=%s)", _type_name(exc))
        return "shared_shelf 命令执行失败（详见日志）"
