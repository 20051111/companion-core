"""``shared_shelf`` 运行态胶水（纯本地：零网络、零 LLM、零后台执行体）。

边界红线（mods/AGENTS.md + DESIGN.md / LINKAGE.md）：

- **模块级零 IO、零线程、零网络、零模型**：import 本模块不读文件、不写文件、不打日志、
  不起任何后台执行体；一切磁盘访问只发生在 :class:`Runtime` 实例的方法内。
- **零 import ``app`` / 兄弟 mod**：同包 ``shelf`` / ``params`` 一律在方法内经
  :func:`_sibling` 延迟取用。
- **只经书架层的公开函数访问数据**（``load_items`` / ``upsert_item`` / ``remove_item`` /
  ``prune_items`` / ``match_items`` / ``category_items`` / ``match_rule_terms``），书架路径
  固定为 ``data_dir / shelf.SHELF_FILE_NAME``；本模块不自己解析或拼装 YAML。
- **业务参数单一来源**：全部取自 ``mods.shared_shelf.params.Params``（调用方传入），本模块
  不复制任何业务阈值。
- **失败隔离**：所有公开方法自捕获异常，只记脱敏 WARNING（阶段标识 / 序号 + 异常类型名，
  **绝不记录作品名、词条或文件内容**），不抛给宿主。
- **数据只落 ``modsdata/shared_shelf/``**：由调用方传入 ``data_dir``；本模块不定位仓库根，
  不写 ``memory/`` / ``data/`` / 仓库根任何位置。
- **零虚构**：夜间回传条目只做客观落盘；词条被书架层零虚构护栏拒绝时记 WARNING，条目本身
  仍照常落盘（不编造、不因此丢条目）。
- **白天零 LLM**：本模块只做本地读盘与纯函数匹配，不调用任何模型通道。
"""

from __future__ import annotations

import importlib
import logging
import time
from pathlib import Path

logger = logging.getLogger(__name__)

__all__ = ["Runtime"]

_FALLBACK_PACKAGE = "mods.shared_shelf"

#: 同包模块缓存（模块级只放空字典，零调用）。
_SIBLING_CACHE: dict[str, object] = {}


# --------------------------------------------------------------------------- 工具


def _type_name(exc: object) -> str:
    """异常类型名（只保留字母数字下划线并截断），绝不取异常消息。"""
    try:
        name = type(exc).__name__
    except Exception:  # pragma: no cover - type() 不应失败
        return "unknown"
    cleaned = "".join(char for char in str(name) if char.isalnum() or char == "_")
    return (cleaned or "unknown")[:64]


def _fail(stage: str, exc: object, default):
    """统一脱敏失败处理：记 1 条 WARNING（阶段 + 异常类型名）并返回安全默认值。"""
    logger.warning("shared_shelf: %s failed (error=%s)", stage, _type_name(exc))
    return default


def _sibling(name: str):
    """延迟取用同包模块（模块级零 import 副作用；失败抛异常由调用方隔离）。"""
    cached = _SIBLING_CACHE.get(name)
    if cached is not None:
        return cached
    package = __name__.rsplit(".", 1)[0] if "." in __name__ else _FALLBACK_PACKAGE
    try:
        module = importlib.import_module(f"{package}.{name}")
    except Exception:
        module = importlib.import_module(f"{_FALLBACK_PACKAGE}.{name}")
    _SIBLING_CACHE[name] = module
    return module


def _empty_report() -> dict:
    """夜间回传处理结果的空报表（纯 JSON dict）。"""
    return {
        "received": 0,
        "written": 0,
        "created": 0,
        "updated": 0,
        "rejected": 0,
        "failed": 0,
        "note_rejected": 0,
    }


# --------------------------------------------------------------------------- 运行态


class Runtime:
    """``shared_shelf`` 运行态。

    :param data_dir: ``modsdata/shared_shelf`` 目录（由调用方传入，本模块不定位仓库根）。
    :param params: ``mods.shared_shelf.params.Params`` 实例；为 ``None`` 时从
        ``data_dir/params.yaml`` 读取（缺失即由 ``params.load_params`` 写出模板）。
    :param clock: 可选取时回调（返回秒级时间戳），仅供测试注入。
    """

    def __init__(self, data_dir: object, params: object = None, clock: object = None) -> None:
        try:
            self._data_dir: Path | None = Path(data_dir)  # type: ignore[arg-type]
        except Exception as exc:
            _fail("init", exc, None)
            self._data_dir = None
        self._clock = clock if callable(clock) else None
        self._params = params if params is not None else self._load_params()

    # ------------------------------------------------------------------ 路径与参数

    @property
    def params(self):
        return self._params

    @property
    def data_dir(self) -> Path | None:
        return self._data_dir

    def _shelf_path(self) -> Path | None:
        if self._data_dir is None:
            return None
        try:
            return self._data_dir / _sibling("shelf").SHELF_FILE_NAME
        except Exception as exc:
            return _fail("shelf_path", exc, None)

    @property
    def shelf_path(self) -> Path | None:
        """书架文件路径（``data_dir/shelf.yaml``）；``data_dir`` 非法时为 ``None``。"""
        return self._shelf_path()

    def _load_params(self):
        if self._data_dir is None:
            return self._default_params()
        try:
            module = _sibling("params")
            return module.load_params(self._data_dir / module.PARAMS_FILE_NAME)
        except Exception as exc:
            _fail("params", exc, None)
            return self._default_params()

    def _default_params(self):
        try:
            return _sibling("params").DEFAULTS
        except Exception as exc:  # pragma: no cover - 兜底
            _fail("params_defaults", exc, None)
            return None

    def reload_params(self):
        """重新读取 ``params.yaml``（仅供调试；不抛异常）。"""
        try:
            self._params = self._load_params()
            return self._params
        except Exception as exc:
            return _fail("reload_params", exc, self._params)

    def _int_param(self, name: str, fallback: int) -> int:
        """取整型参数；非法 / 缺失时回退 ``params.DEFAULTS``，再回退调用方兜底值。"""
        value = getattr(self._params, name, None)
        if type(value) is int and value >= 0:
            return value
        defaults = self._default_params()
        value = getattr(defaults, name, None)
        if type(value) is int and value >= 0:
            return value
        return fallback

    def _bool_param(self, name: str, fallback: bool) -> bool:
        value = getattr(self._params, name, None)
        if type(value) is bool:
            return value
        defaults = self._default_params()
        value = getattr(defaults, name, None)
        if type(value) is bool:
            return value
        return fallback

    def _stamp(self, now: object = None) -> float:
        """当前时间戳（秒）；允许调用方显式传入（测试可注入）。"""
        if type(now) in (int, float):
            return float(now)
        if self._clock is not None:
            try:
                value = self._clock()
            except Exception as exc:
                _fail("clock", exc, None)
                value = None
            if type(value) in (int, float):
                return float(value)
        return float(time.time())

    # ------------------------------------------------------------------ 读

    def items(self) -> tuple:
        """当前书架全部条目（书架层 ``load_items``；异常隔离为空元组）。"""
        path = self._shelf_path()
        if path is None:
            return ()
        try:
            return tuple(_sibling("shelf").load_items(path))
        except Exception as exc:
            return _fail("items", exc, ())

    def match(self, text: object) -> tuple:
        """白天精准命中（纯函数、零 IO、零 LLM）：只返回少数命中条目，绝不返回全表。"""
        try:
            shelf = _sibling("shelf")
            return tuple(
                shelf.match_items(
                    self.items(),
                    text,
                    limit=self._int_param("max_inject_entries", shelf.DEFAULT_MAX_INJECTED_ITEMS),
                    min_key_length=self._int_param("min_alias_length", shelf.MIN_MATCH_KEY_LENGTH),
                )
            )
        except Exception as exc:
            return _fail("match", exc, ())

    def inventory(self, category: object) -> tuple:
        """白天盘点路：按类别取精简清单（带条数上限）。"""
        try:
            shelf = _sibling("shelf")
            return tuple(
                shelf.category_items(
                    self.items(),
                    category,
                    limit=self._int_param(
                        "max_inventory_entries", shelf.DEFAULT_MAX_CATEGORY_ITEMS
                    ),
                )
            )
        except Exception as exc:
            return _fail("inventory", exc, ())

    # ------------------------------------------------------------------ 写（夜间回传 / 手动维护）

    def apply_digest_items(self, items: object, now: object = None) -> dict:
        """把夜间回传条目逐条增量落盘；**任何单条失败都只记脱敏 WARNING 并继续**。

        - 每条按 ``title`` / ``aliases`` / ``category`` / ``status`` / ``note`` /
          ``source_msg_id`` 透传给书架层 ``upsert_item``；
        - ``last_mentioned_at`` 统一取当前时间戳（``now`` 可注入）；
        - 本批没有可用词条（``note`` 为空）时传 ``note=None``，**保留旧词条**，绝不编造；
        - 词条被零虚构护栏拒绝时记 WARNING，条目本身仍照常落盘；
        - 返回纯 JSON 报表（各计数），供 ``/shelf`` 联调展示。
        """
        report = _empty_report()
        path = self._shelf_path()
        if path is None:
            logger.warning("shared_shelf: digest items skipped (invalid data_dir)")
            return report

        if not isinstance(items, (list, tuple)):
            logger.warning("shared_shelf: digest items ignored (not a list)")
            return report

        try:
            shelf = _sibling("shelf")
            max_entries = self._int_param("max_entries", shelf.DEFAULT_MAX_ENTRIES)
            max_aliases = self._int_param("max_aliases", shelf.MAX_ALIASES_PER_ITEM)
            filter_generic = self._bool_param("alias_blocklist_enabled", True)
            stamp = self._stamp(now)
        except Exception as exc:
            return _fail("digest_setup", exc, report)

        for index, entry in enumerate(items):
            report["received"] += 1
            if not isinstance(entry, dict):
                report["rejected"] += 1
                logger.warning("shared_shelf: digest item rejected (index=%s)", index)
                continue
            try:
                note = entry.get("note")
                note_arg = note if isinstance(note, str) and note.strip() else None
                result = shelf.upsert_item(
                    path,
                    title=entry.get("title"),
                    aliases=entry.get("aliases"),
                    category=entry.get("category"),
                    status=entry.get("status"),
                    note=note_arg,
                    last_mentioned_at=stamp,
                    source_msg_id=entry.get("source_msg_id"),
                    max_entries=max_entries,
                    max_aliases=max_aliases,
                    filter_generic_aliases=filter_generic,
                )
            except Exception as exc:
                report["failed"] += 1
                logger.warning("shared_shelf: digest item failed (index=%s, error=%s)",
                               index, _type_name(exc))
                continue

            if result is None or not getattr(result, "ok", False):
                report["rejected"] += 1
                logger.warning("shared_shelf: digest item rejected (index=%s)", index)
                continue

            report["written"] += 1
            if getattr(result, "created", False):
                report["created"] += 1
            else:
                report["updated"] += 1
            if getattr(result, "note_rejected", False):
                report["note_rejected"] += 1
                logger.warning("shared_shelf: digest note rejected by zero-fiction guard (index=%s)",
                               index)
        return report

    def add_item(
        self,
        title: object,
        *,
        aliases: object = (),
        category: object = None,
        status: object = None,
        note: object = None,
        source_msg_id: object = None,
        now: object = None,
    ):
        """手动新增 / 更新一条（``/shelf add``）；返回书架层 ``Result``（失败不抛异常）。"""
        path = self._shelf_path()
        if path is None:
            return None
        try:
            shelf = _sibling("shelf")
            return shelf.upsert_item(
                path,
                title=title,
                aliases=aliases,
                category=category,
                status=status,
                note=note,
                last_mentioned_at=self._stamp(now),
                source_msg_id=source_msg_id,
                max_entries=self._int_param("max_entries", shelf.DEFAULT_MAX_ENTRIES),
                max_aliases=self._int_param("max_aliases", shelf.MAX_ALIASES_PER_ITEM),
                filter_generic_aliases=self._bool_param("alias_blocklist_enabled", True),
            )
        except Exception as exc:
            return _fail("add_item", exc, None)

    def remove_item(self, key: object):
        """按作品全称或别名删除一条（``/shelf del``）；返回书架层 ``Result``。"""
        path = self._shelf_path()
        if path is None:
            return None
        try:
            return _sibling("shelf").remove_item(path, key)
        except Exception as exc:
            return _fail("remove_item", exc, None)

    def prune(self):
        """按条数上限做一次确定性淘汰并落盘（``/shelf prune``）；返回书架层 ``Result``。"""
        path = self._shelf_path()
        if path is None:
            return None
        try:
            shelf = _sibling("shelf")
            return shelf.prune_items(
                path, self._int_param("max_entries", shelf.DEFAULT_MAX_ENTRIES)
            )
        except Exception as exc:
            return _fail("prune", exc, None)

    # ------------------------------------------------------------------ 规则词表与只读状态

    def rule_terms(self) -> tuple:
        """供宿主规则总线注册的词表：作品全称 + 别名，受词数与码点预算确定性截断。"""
        try:
            terms = tuple(_sibling("shelf").match_rule_terms(self.items()))
        except Exception as exc:
            return _fail("rule_terms", exc, ())

        max_keywords = self._int_param("max_keywords", len(terms))
        budget = self._int_param("keyword_char_budget", sum(len(term) for term in terms))
        picked: list[str] = []
        used = 0
        for term in terms:
            if len(picked) >= max_keywords:
                break
            size = len(term)
            if used + size > budget:
                break
            picked.append(term)
            used += size
        return tuple(picked)

    def _item_mapping(self, item: object) -> dict:
        """条目 → 纯 JSON 映射（不引入任何宿主类型）。"""
        aliases = getattr(item, "aliases", ())
        return {
            "title": getattr(item, "title", ""),
            "aliases": [alias for alias in aliases if isinstance(alias, str)],
            "category": getattr(item, "category", ""),
            "status": getattr(item, "status", ""),
            "note": getattr(item, "note", ""),
            "last_mentioned_at": float(getattr(item, "last_mentioned_at", 0.0) or 0.0),
            "mention_count": int(getattr(item, "mention_count", 1) or 1),
            "source_msg_id": getattr(item, "source_msg_id", None),
        }

    def summary(self) -> dict:
        """书架盘点摘要（纯 JSON dict）：总数 / 上限 / 各类别条数 / 规则词表规模。"""
        safe = {
            "total": 0,
            "max_entries": 0,
            "by_category": {},
            "keyword_count": 0,
        }
        try:
            shelf = _sibling("shelf")
            items = self.items()
            counts: dict[str, int] = {}
            for category in shelf.CATEGORIES:
                counts[category] = sum(1 for item in items if getattr(item, "category", "") == category)
            safe["total"] = len(items)
            safe["max_entries"] = self._int_param("max_entries", shelf.DEFAULT_MAX_ENTRIES)
            safe["by_category"] = counts
            safe["keyword_count"] = len(self.rule_terms())
            return safe
        except Exception as exc:
            return _fail("summary", exc, safe)

    def exposed(self) -> dict:
        """供其它 Mod 只读消费的按类别整理摘要（纯 JSON dict，绝不返回全表）。

        每个类别最多 ``params.max_inventory_entries`` 条，按书架层的强态度 / 最近提及排序。
        """
        safe: dict = {"total": 0, "by_category": {}}
        try:
            shelf = _sibling("shelf")
            items = self.items()
            limit = self._int_param("max_inventory_entries", shelf.DEFAULT_MAX_CATEGORY_ITEMS)
            by_category: dict[str, list[dict]] = {}
            for category in shelf.CATEGORIES:
                picked = shelf.category_items(items, category, limit=limit)
                by_category[category] = [self._item_mapping(item) for item in picked]
            safe["total"] = len(items)
            safe["by_category"] = by_category
            return safe
        except Exception as exc:
            return _fail("exposed", exc, safe)
