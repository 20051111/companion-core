"""``link_reader`` 运行态（Stage 2）：首条 URL 提交、非阻塞轮询、本地缓存与坦诚降级。

本模块**零宿主 import、模块级零 IO**：只有 :class:`Runtime` 的方法会碰磁盘（只写
``<data_dir>/cache/*.json``）与内存状态。宿主句柄（只读探索口）一律由外部注入，
本模块不 import ``app``、不 import 兄弟 mod、不起任何后台执行体、不直接发起网络请求。

核心口径（MVP，如实实现）：

- **只认当轮用户文本里的链接**，不做后台预取；每轮**只对首条** URL 构造 query 并提交**一次**，
  正文代读独立由宿主处理，候选轮不对正文作未读判断；
- query 由同包 ``urls.build_query`` 构造，**必须 ≤ 宿主 200 字符上限**；超长 / 非法一律**坦诚拒绝**
  （``too_long`` / ``invalid``），**绝不截断后假装读了**；
- 提交只经注入的探索句柄；返回 ``None`` 记 ``not_submitted``（限流或通道未获批）；
- pending 结果**只做 ``done()`` 非阻塞轮询**（就绪后才取结果，绝不阻塞等待、绝不同步调模型）；
- 结果归一化后进内存缓存并落 ``<data_dir>/cache/<hash>.json``：**脱敏 URL**（丢弃凭据 / query /
  fragment，token 不落盘、不进日志）、带 TTL 与条数上限、单文件体积与扩展名受限；
- 注入一律走同包 ``blocks`` 的**纯文本不可信块**（无尖括号标签），绝不进静态头部；
- **当轮拿不到内容**：无代读时保留原占位，代读轮仅说明摘录状态，后续追问窗口命中规则时才注入摘录；
  **绝不声称已读、绝不编造页面内容**；
- :meth:`Runtime.exposed` 只返回纯 JSON 状态（脱敏、不含原文 token）；
- 任何异常降级不抛（钩子异常隔离，主链路不受影响）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from .blocks import (
    REASON_FAILED,
    REASON_INVALID,
    REASON_NOT_SUBMITTED,
    REASON_TOO_LONG,
    render_pending,
    render_rejected,
    render_results,
)
from .params import DEFAULTS
from .rules import DOMAIN_RULE_ID, asks_for_excerpt, carry_turns, is_own_rule
from .urls import MAX_URL_CHARS, build_query, extract_urls, redact, validate_url

logger = logging.getLogger(__name__)

__all__ = (
    "CACHE_DIR_NAME",
    "CACHE_FILE_SUFFIX",
    "MAX_CACHE_FILE_BYTES",
    "Runtime",
    "STATE_FAILED",
    "STATE_PENDING",
    "STATE_READY",
    "STATE_REJECTED",
)

#: 缓存子目录名（对应声明文件里的 ``snapshot_exclude: modsdata/link_reader/cache``）。
CACHE_DIR_NAME = "cache"

#: 缓存文件唯一允许的扩展名。
CACHE_FILE_SUFFIX = ".json"

#: 单个缓存文件的体积上限（字节）；超限只保留内存态，不落盘。
MAX_CACHE_FILE_BYTES = 65536

#: 归一化后单字段长度上限（与宿主探索口同一口径）。
MAX_ITEM_TITLE_CHARS = 120
MAX_ITEM_SUMMARY_CHARS = 400
MAX_ITEM_RELEVANCE_CHARS = 120

#: 同时挂起的探索请求上限（超出时最旧的一条按失败处理，绝不无限堆积）。
MAX_PENDING = 3

#: 记住的最近域名数量上限（供规则总线注册域名关键词）。
MAX_RECENT_HOSTS = 20

STATE_PENDING = "pending"
STATE_READY = "ready"
STATE_REJECTED = "rejected"
STATE_FAILED = "failed"


# --------------------------------------------------------------------------- 纯工具


def _field(source: object, name: str) -> object:
    """兼容对象属性与映射两种形态的只读取值。"""
    if isinstance(source, dict):
        return source.get(name)
    return getattr(source, name, None)


def _turn_key(turn: object) -> object:
    """回合指纹（``msg_ids`` + ``now``）；两者都取不到时返回 ``None``。"""
    if turn is None:
        return None
    raw_ids = _field(turn, "msg_ids")
    ids = tuple(item for item in raw_ids if type(item) is int) if isinstance(raw_ids, tuple) else None
    stamp = _field(turn, "now")
    now = stamp if type(stamp) is int else None
    if ids is None and now is None:
        return None
    return (ids, now)


def _clip(text: object, limit: int) -> str:
    if not isinstance(text, str) or limit <= 0:
        return ""
    return text[:limit]


def _safe_url(value: object) -> str:
    """脱敏 URL：只保留 ``scheme://host[:port]/path``，丢弃凭据 / query / fragment。"""
    text = value if isinstance(value, str) else ""
    if not text:
        return ""
    head = text.split("#", 1)[0].split("?", 1)[0]
    try:
        parts = urlsplit(head)
    except Exception:
        return ""
    scheme = (parts.scheme or "").lower()
    host = parts.hostname or ""
    if scheme not in ("http", "https") or not host:
        return ""
    netloc = f"[{host}]" if (":" in host and not host.startswith("[")) else host
    try:
        port = parts.port
    except Exception:
        port = None
    if port is not None:
        netloc = f"{netloc}:{port}"
    return _clip(f"{scheme}://{netloc}{parts.path or ''}", MAX_URL_CHARS)


def _host_of(url: object) -> str:
    if not isinstance(url, str) or validate_url(url) is None:
        return ""
    try:
        host = urlsplit(url).hostname
    except Exception:
        return ""
    return host.strip().lower().rstrip(".") if isinstance(host, str) else ""


def _cache_key(url: object) -> str:
    """缓存键：只落 URL 的哈希，**绝不把原文写进文件名**。"""
    try:
        return hashlib.sha256(str(url).encode("utf-8", "replace")).hexdigest()[:32]
    except Exception:
        return ""


def _prepare_query(url: object) -> tuple[str | None, str | None]:
    """聊天和管理命令共用的脱敏 query 与拒绝原因。"""
    if isinstance(url, str) and len(url) > MAX_URL_CHARS:
        return None, REASON_TOO_LONG
    valid = validate_url(url)
    if valid is None:
        return None, REASON_INVALID
    query = build_query(valid)
    return query, None if query is not None else REASON_TOO_LONG


def _normalize_results(payload: object, limit: object) -> tuple[dict[str, str], ...]:
    """把探索结果当作**纯数据**归一化：只收 dict、字段截断、URL 脱敏、条数封顶。"""
    if not isinstance(payload, (list, tuple)):
        return ()
    cap = limit if type(limit) is int and limit > 0 else 1
    cap = min(cap, 5)
    items: list[dict[str, str]] = []
    for raw in payload:
        if len(items) >= cap:
            break
        if not isinstance(raw, dict):
            continue
        title = _clip(raw.get("title"), MAX_ITEM_TITLE_CHARS)
        summary = _clip(raw.get("summary"), MAX_ITEM_SUMMARY_CHARS)
        relevance = _clip(raw.get("relevance"), MAX_ITEM_RELEVANCE_CHARS)
        if not (title or summary):
            continue
        items.append(
            {
                "title": title,
                "summary": summary,
                "url": _safe_url(raw.get("url")),
                "relevance": relevance,
            }
        )
    return tuple(items)


# --------------------------------------------------------------------------- 运行态


class Runtime:
    """``link_reader`` 运行态：提交、轮询、缓存与注入决策。"""

    def __init__(self, data_dir: object = None, params: object = None, *,
                 clock: object = None, explore: object = None) -> None:
        self._data_dir = None
        if data_dir is not None:
            try:
                self._data_dir = Path(data_dir)
            except Exception:
                self._data_dir = None
        self.params = params if params is not None else DEFAULTS
        self._clock = clock if callable(clock) else time.time
        self._explore = explore
        self._cache: dict[str, dict] = {}
        self._order: list[str] = []
        self._pending: dict[str, dict] = {}
        self._current: dict | None = None
        self._hosts: list[str] = []
        self._hit_domain = ""
        self._turn_index = 0
        self._delegate_ids: tuple[int, ...] = ()
        self._delegate_urls: frozenset[str] = frozenset()
        self._delegated = False
        self._hit = False
        self._hit_key: object = None
        self._counters = {
            "submitted": 0,
            "not_submitted": 0,
            "rejected": 0,
            "ready": 0,
            "failed": 0,
            "injected": 0,
        }
        self._load_cache()

    # ------------------------------------------------------------------ 句柄

    def bind_net_explorer(self, handle: object) -> None:
        """注入宿主只读探索句柄；``None`` = 通道不可用（一律 ``not_submitted``）。"""
        self._explore = handle

    def now(self) -> float:
        try:
            value = self._clock()
            return float(value)
        except Exception:
            return float(time.time())

    # ------------------------------------------------------------------ 参数

    def _int_param(self, name: str, fallback: int) -> int:
        value = getattr(self.params, name, None)
        return value if type(value) is int and value >= 0 else fallback

    def _float_param(self, name: str, fallback: float) -> float:
        value = getattr(self.params, name, None)
        if type(value) in (int, float) and float(value) > 0:
            return float(value)
        return fallback

    @property
    def max_results(self) -> int:
        return min(max(self._int_param("max_results", 1), 1), 5)

    @property
    def timeout_seconds(self) -> float:
        return min(self._float_param("timeout_seconds", 45.0), 60.0)

    @property
    def ttl_seconds(self) -> int:
        return max(self._int_param("result_ttl_seconds", 1800), 60)

    @property
    def max_block_chars(self) -> int:
        return min(self._int_param("max_block_chars", 1200), 2000)

    @property
    def max_unread_notes(self) -> int:
        return min(self._int_param("max_unread_notes", 3), 8)

    @property
    def max_cache_entries(self) -> int:
        return max(self._int_param("cache_max_entries", 20), 1)

    # ------------------------------------------------------------------ 宿主钩子

    def note_hits(self, turn: object, hits: object) -> None:
        """CC-11 命中回调：记下本轮是否命中本 Mod 规则（含 ``carried`` 顺延命中）。"""
        try:
            candidates = hits if isinstance(hits, (tuple, list)) else ()
            matched = any(is_own_rule(_field(hit, "rule_id")) for hit in candidates)
            if not matched:
                return
            self._hit = True
            self._hit_key = _turn_key(turn)
            self._hit_domain = ""
            for hit in candidates:
                if _field(hit, "rule_id") == DOMAIN_RULE_ID and not _field(hit, "carried"):
                    fragment = _field(hit, "fragment")
                    if isinstance(fragment, str):
                        self._hit_domain = fragment.lower()
                    break
        except Exception as exc:
            self._warn("rule hit handling failed", exc)

    def note_delegate(self, turn: object, urls: object = ()) -> None:
        """代读先于回合开始；暂存消息编号与当轮已代读的 URL 集合，避免同轮重复提交 search 撞限流。"""
        key = _turn_key(turn)
        self._delegate_ids = (key[0] or ()) if key else ()
        self._delegate_urls = frozenset(u for u in (urls or ()) if isinstance(u, str) and u)

    def on_turn_start(self, turn: object = None) -> None:
        """当轮开始：先做一次非阻塞轮询，再只对**当轮文本里的首条未代读 URL** 提交一次探索。"""
        try:
            self.poll()
            key = _turn_key(turn)
            # 挂起后时间戳会变化，合批还可能追加消息，按原批次消息编号匹配。
            ids = (key[0] or ()) if key else ()
            self._delegated = bool(self._delegate_ids) and set(self._delegate_ids).issubset(ids)
            delegated_urls = self._delegate_urls if self._delegated else frozenset()
            self._delegate_ids = ()
            self._delegate_urls = frozenset()
            self._turn_index += 1
            urls = extract_urls(_field(turn, "text"))
            if urls:
                if self._delegated and (not delegated_urls or urls[0] in delegated_urls):
                    # 当轮已提交宿主 url_body 代读：跳过同批 URL 的 mode="search" 提交，避免自撞 60s 限流。
                    self._remember_hosts(urls)
                    self._current = {
                        "key": _cache_key(urls[0]),
                        "display_url": redact(urls[0]),
                        "state": STATE_REJECTED,
                        "reason": REASON_NOT_SUBMITTED,
                        "results": (),
                        "unread": tuple(urls[1:]),
                        "turn_key": key,
                        "submitted_turn": self._turn_index,
                        "delegated": True,
                    }
                else:
                    self._start_request(urls, key)
        except Exception as exc:
            self._warn("turn start failed", exc)

    def _has_hit(self, key: object) -> bool:
        return self._hit and key is not None and self._hit_key == key

    def _in_window(self, record: dict) -> bool:
        # 只认本进程的提交轮；完成、命中域名、重启加载缓存都不能续期。
        start = record.get("submitted_turn")
        return start is not None and 1 <= self._turn_index - start <= carry_turns(self.params)

    def dynamic_blocks(self, turn: object = None) -> tuple:
        """提交当轮只报占位或失败；即使结果已缓存，也仅在后续轮次命中本 Mod 规则时展示。"""
        block = ""
        try:
            self.poll()
            key = _turn_key(turn)
            hit = self._has_hit(key)
            record = self._current
            same_turn = record is not None and key is not None and record.get("turn_key") == key
            domain = self._hit_domain if hit else ""
            if same_turn:
                if self._delegated:
                    # 宿主可能已注入正文，也可能只给占位；摘录不代表正文读取结果。
                    block = "本轮不展示检索摘录，链接正文以当轮代读材料为准。"[:self.max_block_chars]
                else:
                    block = self._render_record(record, allow_results=False)
            elif hit and record is not None and self._in_window(record):
                if not domain or domain == _host_of(record["display_url"]):
                    # 当轮已走宿主 url_body 代读且同轮检索因共享限流未提交时，不向追问轮注入误导性「未提交/限流」文案。
                    if not (
                        record.get("delegated")
                        and record.get("state") == STATE_REJECTED
                        and record.get("reason") == REASON_NOT_SUBMITTED
                    ):
                        block = self._render_record(record, allow_results=True)
                elif asks_for_excerpt(_field(turn, "text")):
                    # 点名旧链接时还要检查它自己的窗口，不能借新链接续期。
                    entry = self._latest_entry(domain)
                    if entry is None or not self._in_window(entry):
                        return ()
                    block = render_results(
                        entry.get("display_url", ""),
                        entry.get("results", ()),
                        (),
                        max_chars=self.max_block_chars,
                        max_unread=self.max_unread_notes,
                    )
            if block:
                self._counters["injected"] += 1
        except Exception as exc:
            self._warn("dynamic block failed", exc)
            block = ""
        finally:
            self._hit = False
            self._hit_key = None
            self._hit_domain = ""
        return (block,) if block else ()

    def _render_record(self, record: dict, *, allow_results: bool) -> str:
        state = record.get("state")
        display = record.get("display_url", "")
        unread = record.get("unread", ())
        if state == STATE_READY and allow_results:
            return render_results(
                display, record.get("results", ()), unread,
                max_chars=self.max_block_chars, max_unread=self.max_unread_notes,
            )
        if state in (STATE_PENDING, STATE_READY):
            return render_pending(
                display, unread,
                max_chars=self.max_block_chars, max_unread=self.max_unread_notes,
            )
        return render_rejected(
            record.get("reason"), display, unread,
            max_chars=self.max_block_chars, max_unread=self.max_unread_notes,
        )

    # ------------------------------------------------------------------ 提交与轮询

    def _start_request(self, urls: tuple, turn_key: object) -> None:
        first = urls[0] if urls else ""
        unread = tuple(urls[1:])
        record = {
            "key": _cache_key(first),
            "display_url": redact(first),
            "state": STATE_REJECTED,
            "reason": REASON_INVALID,
            "results": (),
            "unread": unread,
            "turn_key": turn_key,
            "submitted_turn": self._turn_index,
            "delegated": self._delegated,
        }
        self._remember_hosts(urls)
        query, reason = _prepare_query(first)
        if query is None:
            record["reason"] = reason
            self._counters["rejected"] += 1
            self._current = record
            return
        future = self._submit(query)
        if future is None:
            record["reason"] = REASON_NOT_SUBMITTED
            self._counters["not_submitted"] += 1
            self._current = record
            return
        record["state"] = STATE_PENDING
        record["reason"] = None
        self._counters["submitted"] += 1
        self._current = record
        self._pending[record["key"]] = {"future": future, "record": record}
        self._trim_pending()

    def _submit(self, query: str) -> object:
        handle = self._explore
        if not callable(handle):
            return None
        try:
            return handle(query, max_results=self.max_results, timeout=self.timeout_seconds)
        except Exception as exc:
            self._warn("explore submission failed", exc)
            return None

    def _trim_pending(self) -> None:
        while len(self._pending) > MAX_PENDING:
            oldest = next(iter(self._pending))
            item = self._pending.pop(oldest)
            self._fail(item["record"])

    def poll(self) -> None:
        """非阻塞轮询：只看 ``done()``；就绪后才取结果（绝不阻塞等待）。"""
        try:
            for key in tuple(self._pending):
                item = self._pending.get(key)
                if item is None:
                    continue
                future = item.get("future")
                done = getattr(future, "done", None)
                try:
                    ready = bool(done()) if callable(done) else False
                except Exception:
                    ready = False
                if not ready:
                    continue
                self._pending.pop(key, None)
                self._settle(item["record"], future)
        except Exception as exc:
            self._warn("poll failed", exc)

    def _settle(self, record: dict, future: object) -> None:
        results: tuple = ()
        try:
            results = _normalize_results(future.result(), self.max_results)
        except Exception:
            results = ()
        if not results:
            self._fail(record)
            return
        record["state"] = STATE_READY
        record["results"] = results
        self._counters["ready"] += 1
        self._store(record)

    def _fail(self, record: dict) -> None:
        try:
            record["state"] = STATE_FAILED
            record["reason"] = REASON_FAILED
            record["results"] = ()
            self._counters["failed"] += 1
        except Exception as exc:
            self._warn("failure bookkeeping failed", exc)

    # ------------------------------------------------------------------ 缓存

    def _cache_dir(self) -> Path | None:
        if self._data_dir is None:
            return None
        try:
            return self._data_dir / CACHE_DIR_NAME
        except Exception:
            return None

    def _store(self, record: dict) -> None:
        key = record.get("key") or ""
        if not key:
            return
        now = self.now()
        entry = {
            "key": key,
            "display_url": record.get("display_url", ""),
            "results": tuple(record.get("results", ())),
            "submitted_turn": record["submitted_turn"],  # 仅内存，不能跨进程恢复轮次
            "saved_at": now,
            "expires_at": now + self.ttl_seconds,
        }
        self._cache[key] = entry
        if key in self._order:
            self._order.remove(key)
        self._order.append(key)
        self._prune()
        self._persist(entry)

    def _latest_entry(self, domain: str = "") -> dict | None:
        self._prune()
        for key in reversed(self._order):
            entry = self._cache.get(key)
            if entry is not None and (not domain or _host_of(entry["display_url"]) == domain):
                return entry
        return None

    def _prune(self) -> None:
        now = self.now()
        for key in tuple(self._order):
            entry = self._cache.get(key)
            if entry is None or float(entry.get("expires_at", 0)) <= now:
                self._drop(key)
        while len(self._order) > self.max_cache_entries:
            self._drop(self._order[0])

    def _drop(self, key: str) -> None:
        self._cache.pop(key, None)
        if key in self._order:
            self._order.remove(key)
        self._delete_file(key)

    def _path_for(self, key: str) -> Path | None:
        directory = self._cache_dir()
        if directory is None or not key:
            return None
        try:
            return directory / f"{key}{CACHE_FILE_SUFFIX}"
        except Exception:
            return None

    def _delete_file(self, key: str) -> None:
        path = self._path_for(key)
        if path is None:
            return
        try:
            path.unlink(missing_ok=True)
        except Exception:
            pass  # 缓存清理失败不影响主链路

    def _persist(self, entry: dict) -> bool:
        path = self._path_for(entry.get("key", ""))
        if path is None:
            return False
        temporary: Path | None = None
        try:
            body = json.dumps(
                {
                    "display_url": entry.get("display_url", ""),
                    "results": list(entry.get("results", ())),
                    "saved_at": entry.get("saved_at", 0),
                    "expires_at": entry.get("expires_at", 0),
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            encoded = body.encode("utf-8")
            if len(encoded) > MAX_CACHE_FILE_BYTES:
                return False
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".link-", suffix=CACHE_FILE_SUFFIX,
                delete=False,
            ) as stream:
                temporary = Path(stream.name)
                stream.write(encoded)
            os.replace(temporary, path)
            temporary = None
            return True
        except Exception as exc:
            self._warn("cache write failed", exc)
            return False
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except Exception:
                    pass

    def _load_cache(self) -> None:
        directory = self._cache_dir()
        if directory is None:
            return
        try:
            files = sorted(directory.glob(f"*{CACHE_FILE_SUFFIX}"))
        except Exception:
            return
        now = self.now()
        for path in files:
            try:
                if path.name.startswith(".") or path.stat().st_size > MAX_CACHE_FILE_BYTES:
                    continue
                payload = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(payload, dict):
                    continue
                expires = payload.get("expires_at")
                if type(expires) not in (int, float) or float(expires) <= now:
                    continue
                results = _normalize_results(payload.get("results"), self.max_results)
                if not results:
                    continue
                key = path.stem
                self._cache[key] = {
                    "key": key,
                    "display_url": redact(payload.get("display_url")),
                    "results": results,
                    "saved_at": float(payload.get("saved_at", now)),
                    "expires_at": float(expires),
                }
                if key not in self._order:
                    self._order.append(key)
            except Exception:
                continue
        self._prune()

    def _remember_hosts(self, urls: tuple) -> None:
        for url in urls:
            host = _host_of(url)
            if not host or host in self._hosts:
                continue
            self._hosts.append(host)
        while len(self._hosts) > MAX_RECENT_HOSTS:
            self._hosts.pop(0)

    # ------------------------------------------------------------------ 只读状态与命令支撑

    def exposed(self) -> dict:
        """纯 JSON 只读状态（脱敏、不含原文 token、不含外部正文）。"""
        try:
            self.poll()
            entry = self._latest_entry()
            results = entry.get("results", ()) if entry is not None else ()
            first = results[0] if results else {}
            recent_links: list[dict] = []
            for key in reversed(self._order):
                cached = self._cache.get(key)
                if not isinstance(cached, dict):
                    continue
                items = cached.get("results") or ()
                head = items[0] if items and isinstance(items[0], dict) else {}
                display_url = cached.get("display_url", "")
                recent_links.append({
                    "host": _host_of(display_url),
                    "url": display_url,
                    "title": _clip(head.get("title"), MAX_ITEM_TITLE_CHARS),
                    "summary": _clip(head.get("summary"), MAX_ITEM_SUMMARY_CHARS),
                    "at": cached.get("saved_at"),
                })
                if len(recent_links) >= 5:
                    break
            return {
                "ready": entry is not None,
                "pending": bool(self._pending),
                "cached": len(self._order),
                "network": callable(self._explore),
                "last_url": entry.get("display_url", "") if entry is not None else "",
                "last_title": first.get("title", "") if isinstance(first, dict) else "",
                "recent_links": recent_links,
                "counters": dict(self._counters),
            }
        except Exception as exc:
            self._warn("exposed state failed", exc)
            return {}

    def rule_terms(self) -> tuple[str, ...]:
        """即时发布最新域名，由适配器独立注册，不重置 URL 顺延。"""
        return tuple(self._hosts)

    def status_text(self) -> str:
        """``/link`` 状态文本（脱敏，不含外部正文）。"""
        state = self.exposed()
        if not state:
            return "link_reader 状态不可用。"
        return (
            "link_reader：网络通道%s；挂起 %d；缓存 %d 条；最近链接 %s；"
            "提交 %d / 未提交 %d / 拒绝 %d / 就绪 %d / 失败 %d / 注入 %d。"
            % (
                "已获批" if state.get("network") else "未获批",
                1 if state.get("pending") else 0,
                int(state.get("cached", 0)),
                state.get("last_url") or "（无）",
                self._counters["submitted"],
                self._counters["not_submitted"],
                self._counters["rejected"],
                self._counters["ready"],
                self._counters["failed"],
                self._counters["injected"],
            )
        )

    def submit_url(self, url: object) -> str:
        """``/link test <url>``：手动提交一次探索；结果仍在后续轮次注入，本命令不等待。"""
        try:
            self.poll()
            query, reason = _prepare_query(url)
            if query is None:
                self._counters["rejected"] += 1
                return {
                    REASON_TOO_LONG: "链接过长（超出探索 query 上限），未提交读取。",
                    REASON_INVALID: "链接不合法或不受支持，未提交读取。",
                }.get(reason, "链接不可用，未提交读取。")
            future = self._submit(query)
            if future is None:
                self._counters["not_submitted"] += 1
                return "本轮未提交读取（限流或通道未获批）。"
            self._remember_hosts((url,))
            self._counters["submitted"] += 1
            record = {
                "key": _cache_key(url),
                "display_url": redact(url),
                "state": STATE_PENDING,
                "reason": None,
                "results": (),
                "unread": (),
                "turn_key": None,
                "submitted_turn": self._turn_index,
            }
            self._current = record
            if record["key"]:
                self._pending[record["key"]] = {"future": future, "record": record}
                self._trim_pending()
            return "已提交一次只读探索；结果当轮拿不到，将在后续追问窗口命中时注入。"
        except Exception as exc:
            self._warn("manual submission failed", exc)
            return "提交失败，未读取任何内容。"

    def clear_cache(self) -> int:
        """清空本地缓存（内存 + 磁盘），返回删除条数。"""
        removed = 0
        try:
            for key in tuple(self._order):
                self._drop(key)
                removed += 1
            self._current = None
        except Exception as exc:
            self._warn("cache clear failed", exc)
        return removed

    # ------------------------------------------------------------------ 日志

    @staticmethod
    def _warn(message: str, exc: object = None) -> None:
        """记 1 条脱敏 WARNING：只带异常类型名，绝不带 URL、query 或外部正文。"""
        try:
            name = type(exc).__name__ if exc is not None else "unknown"
            cleaned = "".join(char for char in str(name) if char.isalnum() or char == "_")[:64]
            logger.warning("link_reader: %s (error=%s)", message, cleaned or "unknown")
        except Exception:
            pass
