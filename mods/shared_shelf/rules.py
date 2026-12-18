"""``shared_shelf`` 的纯词表与规则层（CC-11 规则总线注册用），**零 IO / 零日志 / 零 import**。

本模块只提供三类东西：

1. **注册数据**：两个稳定规则 ID（精准路 :data:`TITLE_RULE_ID` / 盘点路
   :data:`INVENTORY_RULE_ID`）、盘点类别词表（全部为**普通字面词**，由宿主统一做字面安全
   转义；本模块内不写任何正则、不做任何模式编译）；
2. **纯函数** :func:`title_keywords`：把运行态 ``rule_terms()`` 的作品全称 + 别名转成可直接
   注册的 keywords 元组（去空 / 去重 / 单条与总量硬上限裁剪，全部按宿主 CC-11 上限执行）；
3. **纯函数** :func:`detect_categories`：盘点路命中后，判断这句话点名了哪些类别
   （纯子串判断；一个类别都没点名时返回空元组，由调用方按「全类别盘点」处理）。

边界：

- 不 import ``app``、不 import 任何兄弟 mod、不 import 任何第三方库；模块级零副作用
  （import 时不读文件、不写文件、不打日志、不联网）。同包 ``shelf`` 只在需要类别顺序时
  经 :func:`_shelf` 延迟取用。
- 词表规模受宿主上限约束（单组字面词 ≤ 256 项、每项 ≤ 256 码点、合计 ≤ 8192 码点、
  拒绝空白项）；本模块的盘点词表远低于上限，且全部为非空、无空白的字面词。
- 盘点词表刻意**不收**「书」「电影」「游戏」这类高频裸词（否则几乎每轮都会命中），
  只收带盘点 / 回忆 / 推荐语义的组合（如「之前推过」「看过的电影」「书单」「踩雷」）。
- 词表只负责「话题是否在盘点作品」的粗筛；命中后的零副作用护栏文案由 ``blocks`` 承担，
  本模块不产出任何面向模型的文案。
"""
from __future__ import annotations

import importlib

__all__ = (
    "CATEGORY_INVENTORY_KEYWORDS",
    "DEFAULT_CARRY_TURNS",
    "GENERIC_INVENTORY_KEYWORDS",
    "HOST_MAX_KEYWORDS",
    "HOST_MAX_KEYWORD_CHARS",
    "HOST_MAX_KEYWORD_LENGTH",
    "INVENTORY_KEYWORDS",
    "INVENTORY_RULE_ID",
    "RULE_IDS",
    "TITLE_RULE_ID",
    "carry_turns",
    "category_order",
    "detect_categories",
    "is_own_rule",
    "title_keywords",
)

#: 精准路规则 ID（作品全称 + 别名命中）。
TITLE_RULE_ID = "shared_shelf_title"

#: 盘点路规则 ID（类别盘点 / 推荐 / 回忆类表达命中）。
INVENTORY_RULE_ID = "shared_shelf_inventory"

#: 本 Mod 注册的全部规则 ID。
RULE_IDS: tuple[str, ...] = (TITLE_RULE_ID, INVENTORY_RULE_ID)

#: 追问顺延轮数兜底默认值（与 ``params.DEFAULTS.carry_turns`` 同一口径）。
DEFAULT_CARRY_TURNS = 2

# —— 宿主 CC-11 单组字面词表的硬上限（与 ``params.HOST_MAX_*`` 同一口径） ——
HOST_MAX_KEYWORDS = 256
HOST_MAX_KEYWORD_LENGTH = 256
HOST_MAX_KEYWORD_CHARS = 8192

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


#: 与 ``shelf.CATEGORIES`` 同一顺序的兜底类别序列（仅在延迟取用失败时使用）。
_FALLBACK_CATEGORIES: tuple[str, ...] = ("book", "movie", "series", "anime", "game", "music")


# --------------------------------------------------------------------------- 盘点词表


#: 不点名类别的通用盘点 / 回忆 / 推荐表达。
GENERIC_INVENTORY_KEYWORDS: tuple[str, ...] = (
    "之前推过",
    "之前聊过",
    "以前推过",
    "以前聊过",
    "上次推过",
    "聊过的",
    "推过的",
    "看过的",
    "玩过的",
    "听过的",
    "推荐过",
    "有什么推荐",
    "有没有推荐",
    "按我口味",
    "我的口味",
    "盘点",
)

#: 点名类别的盘点词（键与 ``shelf.CATEGORIES`` 一致；顺序即盘点优先级）。
CATEGORY_INVENTORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "book": (
        "书单",
        "看过的书",
        "读过的书",
        "推荐的书",
        "推过的书",
        "聊过的书",
        "小说推荐",
        "踩雷的书",
    ),
    "movie": (
        "片单",
        "电影单",
        "看过的电影",
        "推荐的电影",
        "推过的电影",
        "聊过的电影",
        "电影推荐",
        "踩雷的电影",
    ),
    "series": (
        "剧单",
        "电视剧单",
        "看过的剧",
        "追过的剧",
        "推荐的剧",
        "推过的剧",
        "聊过的剧",
        "电视剧推荐",
        "踩雷的剧",
    ),
    "anime": (
        "番单",
        "番剧单",
        "看过的番",
        "追过的番",
        "推荐的番",
        "推过的番",
        "聊过的番",
        "番剧推荐",
        "踩雷的番",
    ),
    "game": (
        "游戏单",
        "玩过的游戏",
        "推荐的游戏",
        "推过的游戏",
        "聊过的游戏",
        "游戏推荐",
        "踩雷的游戏",
    ),
    "music": (
        "歌单",
        "听过的歌",
        "推荐的歌",
        "推过的歌",
        "聊过的歌",
        "音乐推荐",
        "专辑推荐",
    ),
}


def _dedupe(groups: tuple[tuple[str, ...], ...]) -> tuple[str, ...]:
    """按首次出现顺序合并去重（纯计算，保持稳定顺序便于审阅与回归）。"""
    merged: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for word in group:
            if word not in seen:
                seen.add(word)
                merged.append(word)
    return tuple(merged)


#: 盘点路注册用的完整词表（通用词 + 各类别词去重并集）；元素均为非空、无空白的字面词。
INVENTORY_KEYWORDS: tuple[str, ...] = _dedupe(
    (GENERIC_INVENTORY_KEYWORDS, *tuple(CATEGORY_INVENTORY_KEYWORDS.values()))
)


# --------------------------------------------------------------------------- 纯函数


def is_own_rule(rule_id: object) -> bool:
    """是否本 Mod 注册的规则 ID（只做字面比较，非 ``str`` 一律 ``False``）。"""
    return type(rule_id) is str and rule_id in RULE_IDS


def category_order() -> tuple[str, ...]:
    """类别稳定顺序（取自 ``shelf.CATEGORIES``；取用失败时回退内置序列）。"""
    try:
        categories = tuple(_shelf().CATEGORIES)
    except Exception:
        return _FALLBACK_CATEGORIES
    return categories or _FALLBACK_CATEGORIES


def detect_categories(text: object) -> tuple[str, ...]:
    """盘点路命中后，判断文本点名了哪些类别（纯子串判断）。

    - 非 ``str`` / 空串一律返回空元组，绝不抛异常；
    - 一个类别都没点名时返回空元组（调用方按「全类别盘点」处理）；
    - 结果按 :func:`category_order` 的稳定顺序去重。
    """
    if not isinstance(text, str) or not text:
        return ()
    picked = [
        category for category in category_order()
        if any(word in text for word in CATEGORY_INVENTORY_KEYWORDS.get(category, ()))
    ]
    return tuple(picked)


def title_keywords(terms: object) -> tuple[str, ...]:
    """把运行态 ``rule_terms()`` 转成可直接注册的字面词表。

    只做纯数据整理：丢弃非字符串 / 空白 / 超长项、去重、按宿主硬上限裁剪词数与合计码点。
    **不写正则、不做大小写归一**（宿主按区分大小写的字面子串匹配）。
    """
    if not isinstance(terms, (tuple, list)):
        return ()
    picked: list[str] = []
    seen: set[str] = set()
    used = 0
    for term in terms:
        if type(term) is not str:
            continue
        word = term.strip()
        if not word or len(word) > HOST_MAX_KEYWORD_LENGTH or word in seen:
            continue
        if len(picked) >= HOST_MAX_KEYWORDS:
            break
        if used + len(word) > HOST_MAX_KEYWORD_CHARS:
            break
        seen.add(word)
        picked.append(word)
        used += len(word)
    return tuple(picked)


def carry_turns(params: object) -> int:
    """从 ``params`` 取追问顺延轮数；非法 / 缺失回退 :data:`DEFAULT_CARRY_TURNS`。"""
    value = getattr(params, "carry_turns", None)
    if type(value) is int and 0 <= value <= 10:
        return value
    return DEFAULT_CARRY_TURNS
