"""``shared_shelf`` 书架存储层（``modsdata/shared_shelf/params.yaml`` + ``shelf.yaml``）。

本模块只负责**参数与书架清单的读写、归一化、增量覆盖、条数上限与纯函数查询**，不碰宿主、
不碰网络、不起任何后台执行体：

- **模块级零 IO**：import 本模块不读文件、不写文件、不打日志；只有显式调用 ``load_params`` /
  ``load_items`` / ``save_items`` / ``upsert_item`` / ``remove_item`` 才碰磁盘。
- **写入边界**：所有写入只落在**调用方给定路径所在目录**内（运行时即
  ``modsdata/shared_shelf/``），绝不创建仓库内文件，也不触碰 ``memory/`` / ``data/``。
- **绝不覆盖损坏文件**：加载失败（不可读 / YAML 损坏 / 顶层非映射）时返回空清单 + 1 条脱敏
  WARNING（只记阶段标识与异常类型名，不记文件内容），**不写任何字节**；``save_items`` 遇到
  已存在的损坏文件同样拒绝覆盖（除非调用方显式 ``force=True``）。
- **原子保存**：同目录临时文件 + ``os.replace``，避免半写。
- **零虚构**：只记录用户真实提到的作品与别名；``note`` 只做客观精炼词条，含「我们一起看过」
  这类未发生经历或评分 / 评价类标记的词条一律丢弃（``Result.note_rejected = True``）。
- **常规错误处理**：类别 / 状态非法、标题缺失或超长、类型不对 → 返回带明确失败原因的结果对象，
  不抛异常；不做任何安全靶场式加码。
- **零新增依赖**：只用标准库与既有 ``yaml``；不 import ``app``、不 import 兄弟 mod。

``shelf.yaml`` 结构::

    items:
      - title: 作品全称
        aliases: [常用别名1, 常用别名2]
        category: book            # book / movie / series / anime / game / music
        status: watching          # watching / finished / dropped / wishlist
        note: 一句话客观精炼词条
        last_mentioned_at: 0.0    # 最近聊起时间戳（秒）
        source_msg_id: null       # 锚点消息编号
        mention_count: 1
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

#: 书架文件名（位于 ``modsdata/shared_shelf/``）。
SHELF_FILE_NAME = "shelf.yaml"

#: 参数文件名（位于 ``modsdata/shared_shelf/``）。
PARAMS_FILE_NAME = "params.yaml"

#: 顶层键名。
ITEMS_KEY = "items"

# ---------------------------------------------------------------------- 类别与状态


CATEGORY_BOOK = "book"
CATEGORY_MOVIE = "movie"
CATEGORY_SERIES = "series"
CATEGORY_ANIME = "anime"
CATEGORY_GAME = "game"
CATEGORY_MUSIC = "music"

#: 六类作品的稳定英文常量（顺序固定，用于盘点与淘汰的确定性）。
CATEGORIES: tuple[str, ...] = (
    CATEGORY_BOOK,
    CATEGORY_MOVIE,
    CATEGORY_SERIES,
    CATEGORY_ANIME,
    CATEGORY_GAME,
    CATEGORY_MUSIC,
)

#: 类别中文标签。
CATEGORY_LABELS: dict[str, str] = {
    CATEGORY_BOOK: "书",
    CATEGORY_MOVIE: "电影",
    CATEGORY_SERIES: "剧",
    CATEGORY_ANIME: "番",
    CATEGORY_GAME: "游戏",
    CATEGORY_MUSIC: "音乐",
}

#: 类别可接受的写法（英文常量 + 中文 / 口语映射）。
_CATEGORY_ALIASES: dict[str, str] = {
    "book": CATEGORY_BOOK,
    "books": CATEGORY_BOOK,
    "书": CATEGORY_BOOK,
    "书籍": CATEGORY_BOOK,
    "小说": CATEGORY_BOOK,
    "movie": CATEGORY_MOVIE,
    "movies": CATEGORY_MOVIE,
    "film": CATEGORY_MOVIE,
    "电影": CATEGORY_MOVIE,
    "影片": CATEGORY_MOVIE,
    "片子": CATEGORY_MOVIE,
    "series": CATEGORY_SERIES,
    "tv": CATEGORY_SERIES,
    "drama": CATEGORY_SERIES,
    "剧": CATEGORY_SERIES,
    "电视剧": CATEGORY_SERIES,
    "美剧": CATEGORY_SERIES,
    "日剧": CATEGORY_SERIES,
    "anime": CATEGORY_ANIME,
    "番": CATEGORY_ANIME,
    "番剧": CATEGORY_ANIME,
    "动画": CATEGORY_ANIME,
    "动漫": CATEGORY_ANIME,
    "game": CATEGORY_GAME,
    "games": CATEGORY_GAME,
    "游戏": CATEGORY_GAME,
    "游": CATEGORY_GAME,
    "music": CATEGORY_MUSIC,
    "音乐": CATEGORY_MUSIC,
    "歌": CATEGORY_MUSIC,
    "专辑": CATEGORY_MUSIC,
}

STATUS_WATCHING = "watching"
STATUS_FINISHED = "finished"
STATUS_DROPPED = "dropped"
STATUS_WISHLIST = "wishlist"

#: 四种状态的稳定英文常量。
STATUSES: tuple[str, ...] = (
    STATUS_WATCHING,
    STATUS_FINISHED,
    STATUS_DROPPED,
    STATUS_WISHLIST,
)

#: 状态中文标签。
STATUS_LABELS: dict[str, str] = {
    STATUS_WATCHING: "在看在玩",
    STATUS_FINISHED: "已完成",
    STATUS_DROPPED: "弃坑",
    STATUS_WISHLIST: "想看待玩",
}

_STATUS_ALIASES: dict[str, str] = {
    "watching": STATUS_WATCHING,
    "在看": STATUS_WATCHING,
    "在玩": STATUS_WATCHING,
    "在看在玩": STATUS_WATCHING,
    "进行中": STATUS_WATCHING,
    "finished": STATUS_FINISHED,
    "done": STATUS_FINISHED,
    "已完成": STATUS_FINISHED,
    "看完": STATUS_FINISHED,
    "通关": STATUS_FINISHED,
    "玩完": STATUS_FINISHED,
    "dropped": STATUS_DROPPED,
    "弃坑": STATUS_DROPPED,
    "弃了": STATUS_DROPPED,
    "不看了": STATUS_DROPPED,
    "不玩了": STATUS_DROPPED,
    "wishlist": STATUS_WISHLIST,
    "想看": STATUS_WISHLIST,
    "待看": STATUS_WISHLIST,
    "想玩": STATUS_WISHLIST,
    "待玩": STATUS_WISHLIST,
    "想看待玩": STATUS_WISHLIST,
}

#: 淘汰顺序（越靠前越先被淘汰）：弃坑最先 → 想看待玩 → 在看在玩 → 已完成。
EVICTION_STATUS_ORDER: tuple[str, ...] = (
    STATUS_DROPPED,
    STATUS_WISHLIST,
    STATUS_WATCHING,
    STATUS_FINISHED,
)

#: 盘点清单里算「强态度」的状态（已完成 / 弃坑代表用户明确表过态）。
STRONG_ATTITUDE_STATUSES: tuple[str, ...] = (STATUS_DROPPED, STATUS_FINISHED)

# ---------------------------------------------------------------------- 长度与条数上限


#: 作品全称长度上限。
MAX_TITLE_LENGTH = 120

#: 单个别名长度上限。
MAX_ALIAS_LENGTH = 40

#: 单条目的别名个数上限（DESIGN：常用简称 2–4 个）。
MAX_ALIASES_PER_ITEM = 4

#: 词条长度上限（一句话客观精炼词条）。
MAX_NOTE_LENGTH = 120

#: 书架条数默认上限。
DEFAULT_MAX_ENTRIES = 200

#: 白天精准命中时单轮注入条数默认上限（绝不塞全表）。
DEFAULT_MAX_INJECTED_ITEMS = 2

#: 白天盘点清单默认条数上限。
DEFAULT_MAX_CATEGORY_ITEMS = 6

#: 关键词命中所要求的最小比较键长度（低于此长度的裸词不参与子串命中，防误触）。
MIN_MATCH_KEY_LENGTH = 2

#: 高频日常通用词黑名单：出现在**别名**里一律剔除（默认开启，可用 params 关闭）。
#: 作品全称不受影响（《活着》这类真实作品名仍可作全称入表）。
GENERIC_ALIAS_BLACKLIST: frozenset[str] = frozenset(
    {
        "活着",
        "日常",
        "游戏",
        "电影",
        "电视剧",
        "动画",
        "动漫",
        "小说",
        "音乐",
        "书",
        "剧",
        "番",
        "今天",
        "昨天",
        "最近",
        "那个",
        "这个",
        "喜欢",
        "推荐",
        "好看",
        "好玩",
        "无聊",
        "还行",
        "一般",
    }
)

#: 词条禁用标记：命中即丢弃整条 ``note``（零虚构护栏，禁编造未发生的共同经历与评分）。
FORBIDDEN_NOTE_MARKERS: tuple[str, ...] = (
    "我们一起看过",
    "我们一起玩过",
    "我们一起听过",
    "我陪你看过",
    "我陪你玩过",
    "我陪你听过",
    "我和你一起看",
    "我和你一起玩",
    "一起看过",
    "一起玩过",
    "一起听过",
    "评分",
    "豆瓣",
    "打分",
)

#: 词条里的裸评分（如「9 分」「9.5分」）同样视为评分类内容丢弃。
_RATING_PATTERN = re.compile(r"\d+(?:\.\d+)?\s*分")

_WHITESPACE = re.compile(r"\s+")

# ---------------------------------------------------------------------- 数据结构


@dataclass(frozen=True, slots=True)
class ShelfItem:
    """书架上的一条作品记录。"""

    title: str
    aliases: tuple[str, ...] = ()
    category: str = CATEGORY_BOOK
    status: str = STATUS_WISHLIST
    note: str = ""
    last_mentioned_at: float = 0.0
    source_msg_id: int | None = None
    mention_count: int = 1

    def to_mapping(self) -> dict:
        """转成可安全 ``yaml.safe_dump`` 的普通映射。"""
        return {
            "title": self.title,
            "aliases": list(self.aliases),
            "category": self.category,
            "status": self.status,
            "note": self.note,
            "last_mentioned_at": float(self.last_mentioned_at),
            "source_msg_id": self.source_msg_id,
            "mention_count": int(self.mention_count),
        }


@dataclass(frozen=True, slots=True)
class Result:
    """增删改结果：``ok`` 为假时 ``reason`` 给出明确失败原因。"""

    ok: bool
    reason: str = ""
    item: ShelfItem | None = None
    items: tuple[ShelfItem, ...] = ()
    created: bool = False
    note_rejected: bool = False


# ---------------------------------------------------------------------- 内部工具


def _type_name(exc: object) -> str:
    """异常类型名（只保留字母数字下划线并截断），绝不取异常消息。"""
    try:
        name = type(exc).__name__
    except Exception:  # pragma: no cover - type() 不应失败
        return "unknown"
    cleaned = "".join(char for char in str(name) if char.isalnum() or char == "_")
    return (cleaned or "unknown")[:64]


def _as_path(path: object) -> Path | None:
    try:
        return Path(path)  # type: ignore[arg-type]
    except Exception:
        return None


def normalize_text(value: object, *, limit: int | None = None) -> str | None:
    """去首尾空白并折叠内部空白；非字符串返回 ``None``，超长返回 ``None``。"""
    if not isinstance(value, str):
        return None
    text = _WHITESPACE.sub(" ", value).strip()
    if limit is not None and len(text) > limit:
        return None
    return text


def normalize_key(value: object) -> str:
    """比较键：折叠空白 + 统一大小写（``casefold``）；非字符串返回空串。"""
    if not isinstance(value, str):
        return ""
    return _WHITESPACE.sub(" ", value).strip().casefold()


def normalize_category(value: object) -> str | None:
    """类别归一化（接受英文常量与中文 / 口语写法）；非法返回 ``None``。"""
    key = normalize_key(value)
    if not key:
        return None
    return _CATEGORY_ALIASES.get(key)


def normalize_status(value: object) -> str | None:
    """状态归一化（接受英文常量与中文 / 口语写法）；非法返回 ``None``。"""
    key = normalize_key(value)
    if not key:
        return None
    return _STATUS_ALIASES.get(key)


def normalize_aliases(
    title: object,
    aliases: object,
    *,
    max_aliases: int | None = MAX_ALIASES_PER_ITEM,
    filter_generic: bool = True,
) -> tuple[str, ...]:
    """别名归一化：去空白、折叠空白、剔空串 / 超长 / 与标题重复 / 重复项 / 通用词。

    ``max_aliases`` 传 ``None`` 表示不截断（读取已落盘文件时使用）。任何异常输入都只会被
    忽略，绝不抛异常。
    """
    title_key = normalize_key(title)
    raw_items: list[object]
    if isinstance(aliases, (list, tuple, set, frozenset)):
        raw_items = list(aliases)
    elif aliases is None:
        raw_items = []
    else:
        raw_items = [aliases]

    picked: list[str] = []
    seen: set[str] = set()
    for raw in raw_items:
        text = normalize_text(raw, limit=MAX_ALIAS_LENGTH)
        if not text:
            continue
        key = normalize_key(text)
        if not key or key == title_key or key in seen:
            continue
        if filter_generic and key in GENERIC_ALIAS_BLACKLIST:
            continue
        seen.add(key)
        picked.append(text)

    if max_aliases is not None:
        try:
            limit = int(max_aliases)
        except Exception:
            limit = MAX_ALIASES_PER_ITEM
        if limit < 0:
            limit = 0
        picked = picked[:limit]
    return tuple(picked)


def item_keys(item: ShelfItem) -> tuple[str, ...]:
    """条目的全部比较键（标题键 + 别名键，去重、保持顺序）。"""
    if not isinstance(item, ShelfItem):
        return ()
    keys: list[str] = []
    for candidate in (item.title, *item.aliases):
        key = normalize_key(candidate)
        if key and key not in keys:
            keys.append(key)
    return tuple(keys)


def _clean_note(value: object) -> tuple[str, bool]:
    """词条清洗：返回 ``(note, rejected)``；含禁用标记或评分时整条丢弃。"""
    text = normalize_text(value, limit=MAX_NOTE_LENGTH)
    if text is None:
        return "", value not in (None, "")
    if not text:
        return "", False
    lowered = text.casefold()
    for marker in FORBIDDEN_NOTE_MARKERS:
        if marker.casefold() in lowered:
            return "", True
    if _RATING_PATTERN.search(text):
        return "", True
    return text, False


def _as_timestamp(value: object) -> float | None:
    """时间戳归一化：只接受 int / float（拒绝 bool）与纯数字字符串。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return float(value)
        except Exception:
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _as_msg_id(value: object) -> int | None:
    """锚点消息编号归一化：只接受 int（拒绝 bool）与纯数字字符串。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            return None
    return None


def _as_count(value: object) -> int:
    """提及次数归一化：非法 / 非正一律回退 1。"""
    if isinstance(value, bool):
        return 1
    if isinstance(value, int):
        return value if value >= 1 else 1
    if isinstance(value, str):
        try:
            parsed = int(value.strip())
        except ValueError:
            return 1
        return parsed if parsed >= 1 else 1
    return 1


def _parse_item(raw: object) -> ShelfItem | None:
    """单条条目解析；任何不合法都返回 ``None``（由调用方记脱敏 WARNING）。"""
    if not isinstance(raw, dict):
        return None
    title = normalize_text(raw.get("title"), limit=MAX_TITLE_LENGTH)
    if not title:
        return None
    category = normalize_category(raw.get("category"))
    status = normalize_status(raw.get("status"))
    if category is None or status is None:
        return None
    aliases = normalize_aliases(title, raw.get("aliases"), max_aliases=None, filter_generic=False)
    note, _ = _clean_note(raw.get("note"))
    timestamp = _as_timestamp(raw.get("last_mentioned_at"))
    return ShelfItem(
        title=title,
        aliases=aliases,
        category=category,
        status=status,
        note=note,
        last_mentioned_at=timestamp if timestamp is not None else 0.0,
        source_msg_id=_as_msg_id(raw.get("source_msg_id")),
        mention_count=_as_count(raw.get("mention_count")),
    )


def _recency_key(item: ShelfItem) -> tuple:
    """「最近提及优先」的确定性排序键（升序排列即最近优先）。"""
    return (
        -float(item.last_mentioned_at),
        -int(item.mention_count),
        normalize_key(item.title),
        item.title,
    )


def _eviction_key(item: ShelfItem) -> tuple:
    """淘汰排序键：状态优先级 → 最久未提及 → 提及次数少 → 标题字典序（升序即先淘汰）。"""
    try:
        rank = EVICTION_STATUS_ORDER.index(item.status)
    except ValueError:
        rank = len(EVICTION_STATUS_ORDER)
    return (
        rank,
        float(item.last_mentioned_at),
        int(item.mention_count),
        normalize_key(item.title),
        item.title,
    )


def _attitude_rank(item: ShelfItem) -> int:
    """强态度（已完成 / 弃坑）排前。"""
    return 0 if item.status in STRONG_ATTITUDE_STATUSES else 1


def resolve_alias_conflicts(items: tuple[ShelfItem, ...] | list[ShelfItem]) -> tuple[ShelfItem, ...]:
    """别名全局唯一：同一别名被多条目占用时，只归属**最近提及**的那条。

    平局按提及次数多者、再按标题比较键字典序决定，结果完全确定。
    """
    valid = [item for item in items if isinstance(item, ShelfItem)]
    owner: dict[str, int] = {}
    for index, item in enumerate(valid):
        for key in item_keys(item)[1:]:  # 只处理别名键；标题键由去重逻辑保证唯一
            current = owner.get(key)
            if current is None or _recency_key(item) < _recency_key(valid[current]):
                owner[key] = index

    resolved: list[ShelfItem] = []
    for index, item in enumerate(valid):
        kept = tuple(
            alias for alias in item.aliases
            if owner.get(normalize_key(alias)) == index
        )
        resolved.append(item if len(kept) == len(item.aliases) else replace(item, aliases=kept))
    return tuple(resolved)


def eviction_order(items: tuple[ShelfItem, ...] | list[ShelfItem]) -> tuple[ShelfItem, ...]:
    """按淘汰优先级排好的条目序列（越靠前越先被淘汰）。"""
    valid = [item for item in items if isinstance(item, ShelfItem)]
    return tuple(sorted(valid, key=_eviction_key))


def enforce_max_entries(
    items: tuple[ShelfItem, ...] | list[ShelfItem],
    max_entries: object = DEFAULT_MAX_ENTRIES,
) -> tuple[ShelfItem, ...]:
    """条数上限与确定性淘汰：超出时按 :func:`eviction_order` 丢弃最前面的条目。

    返回值保持原相对顺序；同输入结果完全稳定。
    """
    valid = tuple(item for item in items if isinstance(item, ShelfItem))
    try:
        limit = int(max_entries)  # type: ignore[arg-type]
    except Exception:
        limit = DEFAULT_MAX_ENTRIES
    if limit < 0:
        limit = 0
    if len(valid) <= limit:
        return valid

    order = sorted(range(len(valid)), key=lambda index: _eviction_key(valid[index]))
    dropped = set(order[: len(valid) - limit])
    return tuple(item for index, item in enumerate(valid) if index not in dropped)


# ---------------------------------------------------------------------- 读写


def _read_raw(target: Path) -> object:
    return yaml.safe_load(target.read_text(encoding="utf-8"))


def _is_corrupt(target: Path) -> bool:
    """文件存在但无法解析成 ``{items: [...]}`` 结构 → 视为损坏。"""
    try:
        raw = _read_raw(target)
    except FileNotFoundError:
        return False
    except Exception:
        return True
    if raw is None:
        return False
    if not isinstance(raw, dict):
        return True
    entries = raw.get(ITEMS_KEY, [])
    return entries is not None and not isinstance(entries, list)


def load_items(path: Path | str) -> tuple[ShelfItem, ...]:
    """读取书架；**永不抛异常、永不写入、绝不记录文件内容**。

    - 文件不存在 → 返回空清单（不创建文件）。
    - 不可读 / YAML 损坏 / 顶层非映射 / ``items`` 不是列表 → 空清单 + 1 条脱敏 WARNING。
    - 单条条目不合法 → 跳过该条 + 1 条脱敏 WARNING（只记序号，不记内容）。
    - 标题重复 → 保留先出现的一条 + 1 条脱敏 WARNING。
    """
    target = _as_path(path)
    if target is None:
        logger.warning("shared_shelf: invalid shelf.yaml path; treating shelf as empty")
        return ()
    try:
        raw = _read_raw(target)
    except FileNotFoundError:
        return ()
    except Exception as exc:
        logger.warning("shared_shelf: unreadable shelf.yaml (error=%s); treating shelf as empty",
                       _type_name(exc))
        return ()

    if raw is None:
        return ()
    if not isinstance(raw, dict):
        logger.warning("shared_shelf: invalid shelf.yaml top level; treating shelf as empty")
        return ()
    entries = raw.get(ITEMS_KEY, [])
    if entries is None:
        return ()
    if not isinstance(entries, list):
        logger.warning("shared_shelf: invalid shelf.yaml entry list; treating shelf as empty")
        return ()

    items: list[ShelfItem] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        item = _parse_item(entry)
        if item is None:
            logger.warning("shared_shelf: skipping invalid shelf.yaml entry (index=%s)", index)
            continue
        key = normalize_key(item.title)
        if key in seen:
            logger.warning("shared_shelf: skipping duplicate shelf.yaml title (index=%s)", index)
            continue
        seen.add(key)
        items.append(item)
    return resolve_alias_conflicts(tuple(items))


def _render(items: tuple[ShelfItem, ...]) -> str:
    body = yaml.safe_dump(
        {ITEMS_KEY: [item.to_mapping() for item in items]},
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    )
    header = "# shared_shelf 共同书影音游架（自动维护；请勿写入任何密钥）\n"
    return header + body


def save_items(
    path: Path | str,
    items: tuple[ShelfItem, ...] | list[ShelfItem],
    *,
    force: bool = False,
) -> bool:
    """原子保存书架（临时文件 + ``os.replace``）；失败返回 ``False`` 并记 1 条脱敏 WARNING。

    只会在 ``path`` 所在目录内创建 / 替换文件，不写任何其它位置。
    已存在但已损坏的文件**默认拒绝覆盖**（避免把用户手改的清单冲掉）；确需覆盖时传 ``force=True``。
    """
    target = _as_path(path)
    if target is None:
        logger.warning("shared_shelf: invalid shelf.yaml path; nothing saved")
        return False
    try:
        entries = tuple(items)
    except Exception:
        logger.warning("shared_shelf: invalid item collection; nothing saved")
        return False
    for item in entries:
        if not isinstance(item, ShelfItem):
            logger.warning("shared_shelf: invalid item object; nothing saved")
            return False

    if not force:
        try:
            corrupt = _is_corrupt(target)
        except Exception as exc:  # pragma: no cover - _is_corrupt 内部已兜底
            logger.warning("shared_shelf: checking shelf.yaml failed (error=%s); nothing saved",
                           _type_name(exc))
            return False
        if corrupt:
            logger.warning("shared_shelf: refusing to overwrite corrupted shelf.yaml")
            return False

    temporary: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", dir=target.parent, prefix=".shelf-", suffix=".yaml",
            encoding="utf-8", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(_render(entries))
        os.replace(temporary, target)
        temporary = None
        return True
    except Exception as exc:
        logger.warning("shared_shelf: saving shelf.yaml failed (error=%s)", _type_name(exc))
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except Exception:  # pragma: no cover - 清理失败不影响结果
                pass


# ---------------------------------------------------------------------- 增删改


def _find_index(items: tuple[ShelfItem, ...], key: str) -> int | None:
    """按归一化标题或既有别名定位条目下标。"""
    if not key:
        return None
    for index, item in enumerate(items):
        if key in item_keys(item):
            return index
    return None


def upsert_item(
    path: Path | str,
    *,
    title: object,
    aliases: object = (),
    category: object = None,
    status: object = None,
    note: object = None,
    last_mentioned_at: object = None,
    source_msg_id: object = None,
    max_entries: object = DEFAULT_MAX_ENTRIES,
    max_aliases: object = MAX_ALIASES_PER_ITEM,
    filter_generic_aliases: bool = True,
) -> Result:
    """同作品增量覆盖：按归一化标题或既有别名命中即**原地更新**，绝不新增重复行。

    命中时：状态 / 类别 / 词条以新值为准（未传则保留旧值）、别名合并去重、
    ``mention_count + 1``、``last_mentioned_at`` 取新值（未给或非法则保留旧值）。
    未命中时新建一条（``mention_count = 1``），**必须给出合法类别**。
    落盘前统一做别名全局唯一与条数上限淘汰。
    """
    current = load_items(path)

    clean_title = normalize_text(title, limit=MAX_TITLE_LENGTH)
    if not clean_title:
        return Result(False, "作品全称缺失或超长（需为 1–120 个字符的文本）", items=current)

    clean_category: str | None = None
    if category is not None:
        clean_category = normalize_category(category)
        if clean_category is None:
            return Result(False, "类别非法（仅支持 书 / 电影 / 剧 / 番 / 游戏 / 音乐）", items=current)

    clean_status: str | None = None
    if status is not None:
        clean_status = normalize_status(status)
        if clean_status is None:
            return Result(False, "状态非法（仅支持 在看在玩 / 已完成 / 弃坑 / 想看待玩）", items=current)

    new_aliases = normalize_aliases(
        clean_title, aliases, max_aliases=max_aliases, filter_generic=filter_generic_aliases,
    )
    timestamp = _as_timestamp(last_mentioned_at)
    msg_id = _as_msg_id(source_msg_id)
    note_rejected = False
    clean_note: str | None = None
    if note is not None:
        clean_note, note_rejected = _clean_note(note)

    title_key = normalize_key(clean_title)
    index = _find_index(current, title_key)
    # 命中既有别名时保留**原条目标题**作为身份键（原地更新，不改标题、不新增重复行）。
    identity_key = normalize_key(current[index].title) if index is not None else title_key

    if index is None:
        if clean_category is None:
            return Result(False, "新增条目必须给出类别（书 / 电影 / 剧 / 番 / 游戏 / 音乐）", items=current)
        item = ShelfItem(
            title=clean_title,
            aliases=new_aliases,
            category=clean_category,
            status=clean_status or STATUS_WISHLIST,
            note=clean_note or "",
            last_mentioned_at=timestamp if timestamp is not None else 0.0,
            source_msg_id=msg_id,
            mention_count=1,
        )
        working = list(current) + [item]
        created = True
    else:
        existing = current[index]
        merged = normalize_aliases(
            existing.title,
            tuple(existing.aliases) + new_aliases,
            max_aliases=max_aliases,
            filter_generic=filter_generic_aliases,
        )
        item = replace(
            existing,
            aliases=merged,
            category=clean_category or existing.category,
            status=clean_status or existing.status,
            note=clean_note if clean_note is not None else existing.note,
            last_mentioned_at=(
                timestamp if timestamp is not None and timestamp > 0 else existing.last_mentioned_at
            ),
            source_msg_id=msg_id if msg_id is not None else existing.source_msg_id,
            mention_count=existing.mention_count + 1,
        )
        working = list(current)
        working[index] = item
        created = False

    final = enforce_max_entries(resolve_alias_conflicts(tuple(working)), max_entries)
    if not save_items(path, final):
        return Result(False, "保存失败（详见日志）", items=current)

    # 若新建条目已被条数上限淘汰，则 ``item`` 为 ``None``（调用方可据此提示）。
    stored = next((entry for entry in final if normalize_key(entry.title) == identity_key), None)
    return Result(True, "", stored, final, created=created, note_rejected=note_rejected)


def remove_item(path: Path | str, key: object) -> Result:
    """按作品全称或别名删除一条条目。"""
    current = load_items(path)
    target_key = normalize_key(key)
    if not target_key:
        return Result(False, "作品名缺失", items=current)
    index = _find_index(current, target_key)
    if index is None:
        return Result(False, f"未找到作品：{normalize_text(key) or ''}", items=current)
    removed = current[index]
    remaining = tuple(item for i, item in enumerate(current) if i != index)
    if not save_items(path, remaining):
        return Result(False, "保存失败（详见日志）", items=current)
    return Result(True, "", removed, remaining)


def prune_items(path: Path | str, max_entries: object = DEFAULT_MAX_ENTRIES) -> Result:
    """按条数上限做一次确定性淘汰并落盘（供 ``/shelf`` 手动整理使用）。"""
    current = load_items(path)
    final = enforce_max_entries(current, max_entries)
    if len(final) == len(current):
        return Result(True, "", None, final)
    if not save_items(path, final):
        return Result(False, "保存失败（详见日志）", items=current)
    return Result(True, "", None, final)


# ---------------------------------------------------------------------- 纯函数查询


def match_items(
    items: tuple[ShelfItem, ...] | list[ShelfItem],
    text: object,
    *,
    limit: object = DEFAULT_MAX_INJECTED_ITEMS,
    min_key_length: object = MIN_MATCH_KEY_LENGTH,
) -> tuple[ShelfItem, ...]:
    """按关键词命中条目（纯函数、零 IO）。

    命中规则：条目的标题键或任一别名键是文本比较键的子串；键长低于 ``min_key_length`` 的
    裸词不参与命中（防误触）。结果按「命中键更长 → 最近提及 → 提及次数多 → 标题字典序」
    确定性排序并按 ``limit`` 截断，**只返回少数命中条目，绝不返回全表**。
    """
    haystack = normalize_key(text)
    if not haystack:
        return ()
    try:
        max_items = int(limit)  # type: ignore[arg-type]
    except Exception:
        max_items = DEFAULT_MAX_INJECTED_ITEMS
    if max_items < 0:
        return ()
    try:
        min_length = int(min_key_length)  # type: ignore[arg-type]
    except Exception:
        min_length = MIN_MATCH_KEY_LENGTH

    scored: list[tuple[int, ShelfItem]] = []
    for item in items if isinstance(items, (tuple, list)) else ():
        if not isinstance(item, ShelfItem):
            continue
        best = 0
        for key in item_keys(item):
            if len(key) < min_length:
                continue
            if key in haystack:
                best = max(best, len(key))
        if best:
            scored.append((best, item))

    scored.sort(key=lambda pair: (-pair[0], _recency_key(pair[1])))
    return tuple(item for _, item in scored[:max_items])


def category_items(
    items: tuple[ShelfItem, ...] | list[ShelfItem],
    category: object,
    *,
    limit: object = DEFAULT_MAX_CATEGORY_ITEMS,
) -> tuple[ShelfItem, ...]:
    """按类别取盘点清单（纯函数、零 IO）。

    排序：强态度（已完成 / 弃坑）优先 → 最近提及 → 提及次数多 → 标题字典序，并按 ``limit`` 截断。
    """
    key = normalize_category(category)
    if key is None:
        return ()
    try:
        max_items = int(limit)  # type: ignore[arg-type]
    except Exception:
        max_items = DEFAULT_MAX_CATEGORY_ITEMS
    if max_items < 0:
        return ()

    picked = [
        item for item in (items if isinstance(items, (tuple, list)) else ())
        if isinstance(item, ShelfItem) and item.category == key
    ]
    picked.sort(key=lambda item: (_attitude_rank(item), _recency_key(item)))
    return tuple(picked[:max_items])


def match_rule_terms(items: tuple[ShelfItem, ...] | list[ShelfItem]) -> tuple[str, ...]:
    """供白天规则注册用的词表：全部作品全称 + 别名（去重、去空、保序）。

    只产出**普通字面词**，由宿主统一做字面安全转义；本模块不写正则、不编译模式。
    """
    terms: list[str] = []
    seen: set[str] = set()
    for item in items if isinstance(items, (tuple, list)) else ():
        if not isinstance(item, ShelfItem):
            continue
        for candidate in (item.title, *item.aliases):
            text = normalize_text(candidate)
            if not text:
                continue
            key = normalize_key(text)
            if key in seen:
                continue
            seen.add(key)
            terms.append(text)
    return tuple(terms)


# ---------------------------------------------------------------------- 参数层


@dataclass(frozen=True, slots=True)
class Params:
    """外置参数全集（书架上限 / 别名与注入上限 / 追问顺延 / 判定开关）。"""

    max_entries: int = DEFAULT_MAX_ENTRIES
    max_aliases_per_item: int = MAX_ALIASES_PER_ITEM
    max_injected_items: int = DEFAULT_MAX_INJECTED_ITEMS
    max_category_items: int = DEFAULT_MAX_CATEGORY_ITEMS
    carry_turns: int = 2
    min_match_key_length: int = MIN_MATCH_KEY_LENGTH
    filter_generic_aliases: bool = True


DEFAULTS = Params()

_DESCRIPTIONS: dict[str, str] = {
    "max_entries": "书架条数上限（超出按 弃坑→最久未提及→提及少→标题字典序 淘汰）",
    "max_aliases_per_item": "单条目保留的常用别名个数上限",
    "max_injected_items": "白天精准命中时单轮注入的词条条数上限（不得塞全表）",
    "max_category_items": "白天盘点清单单轮注入的条数上限",
    "carry_turns": "按需匹配命中后的追问短窗口顺延轮数",
    "min_match_key_length": "参与子串命中的最小词长（过短的裸词不参与，防误触）",
    "filter_generic_aliases": "是否过滤高频日常通用词别名（如「活着」「游戏」「电影」）",
}


def _is_int(value: object) -> bool:
    """严格 ``int``；``bool`` 是 ``int`` 子类，必须显式排除。"""
    return type(value) is int


def _bounded_int(low: int, high: int):
    def parse(value: object) -> int | None:
        return value if _is_int(value) and low <= value <= high else None

    return parse


def _parse_bool(value: object) -> bool | None:
    return value if type(value) is bool else None


_PARSERS = {
    "max_entries": _bounded_int(1, 1000),
    "max_aliases_per_item": _bounded_int(0, 8),
    "max_injected_items": _bounded_int(1, 5),
    "max_category_items": _bounded_int(1, 20),
    "carry_turns": _bounded_int(0, 10),
    "min_match_key_length": _bounded_int(1, 8),
    "filter_generic_aliases": _parse_bool,
}

_EXPECTED: dict[str, str] = {
    "max_entries": "int in [1, 1000]",
    "max_aliases_per_item": "int in [0, 8]",
    "max_injected_items": "int in [1, 5]",
    "max_category_items": "int in [1, 20]",
    "carry_turns": "int in [0, 10]",
    "min_match_key_length": "int in [1, 8]",
    "filter_generic_aliases": "bool",
}


def _render_template(values: dict[str, object]) -> str:
    """每键一行 ``# 说明（默认 X）`` 注释，紧跟该键的设置行。"""
    blocks: list[str] = []
    for key, value in values.items():
        body = yaml.safe_dump({key: value}, sort_keys=False, allow_unicode=True,
                              default_flow_style=False)
        blocks.append(f"# {_DESCRIPTIONS[key]}（默认 {value}）\n{body}")
    return "\n".join(blocks)


def _write_template(path: Path, values: dict[str, object]) -> None:
    body = _render_template(values)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".params-", suffix=".yaml",
                                         encoding="utf-8", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(body)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _safe_key_name(key: object) -> str:
    """日志只允许出现键名：非字符串键只记类型名，避免把值带进日志。"""
    return key if type(key) is str else f"<{type(key).__name__} key>"


def load_params(path: Path | str, defaults: Params = DEFAULTS) -> Params:
    """读取 ``params.yaml``；**永不抛异常、永不记录文件内容**。

    - 缺失 → 原子写出带中文注释的模板，返回 ``defaults``。
    - 未知键 → 忽略，每键 1 条 WARNING（只记键名）。
    - 类型 / 范围不符 → 该键回退默认，每键 1 条 WARNING。
    - 不可读 / 损坏 / 顶层非映射 → 全部默认 + 1 条 WARNING，**不覆盖已损坏文件**。
    """
    try:
        target = Path(path)
    except Exception:
        logger.warning("shared_shelf: invalid params.yaml path; using defaults")
        return defaults

    try:
        raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        try:
            values = {key: getattr(defaults, key) for key in _DESCRIPTIONS}
            _write_template(target, values)
        except Exception:
            logger.warning("shared_shelf: could not write params.yaml template; using defaults")
        return defaults
    except Exception:
        # 绝不记录解析细节：YAML 报错可能夹带源文件正文。
        raw = None

    if not isinstance(raw, dict):
        logger.warning("shared_shelf: unreadable or invalid params.yaml; using defaults")
        return defaults

    overrides: dict[str, object] = {}
    for key in sorted(raw.keys(), key=repr):
        if type(key) is not str or key not in _PARSERS:
            logger.warning("shared_shelf: ignoring unknown params.yaml key %s; not a recognized setting",
                           _safe_key_name(key))
            continue
        parsed = _PARSERS[key](raw[key])
        if parsed is None:
            logger.warning("shared_shelf: invalid params.yaml key %s; expected %s; using default",
                           _safe_key_name(key), _EXPECTED[key])
            continue
        overrides[key] = parsed

    try:
        return replace(defaults, **overrides)
    except Exception:
        logger.warning("shared_shelf: inconsistent params.yaml settings; using defaults")
        return defaults
