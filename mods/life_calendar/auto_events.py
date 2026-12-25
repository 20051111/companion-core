"""``life_calendar`` 自动事件账本（``modsdata/life_calendar/auto_events.json``）。

本模块只负责**夜间回传结果的落地与合并视图**，不碰宿主、不碰网络、不起任何后台执行体、
不调用任何模型：

- **模块级零 IO**：import 本模块不读文件、不写文件、不打日志；只有显式调用
  :func:`apply_actions` / :func:`merged_events` / :func:`load_ledger` / :func:`auto_events` 才碰磁盘。
- **写入边界**：所有写入只落在**调用方给定的 ``data_dir``** 内（运行时即
  ``modsdata/life_calendar/``），绝不创建仓库内文件，也不触碰 ``memory/`` / ``data/``。
- **独立于手动清单**：自动账本与 ``events.yaml`` 完全分离；**永不修改 / 覆盖 / 删除手动条目**，
  同日同名时手动条目优先。
- **幂等**：以来源消息编号 + 规范化动作内容生成指纹并落盘；旧批次重放既不会复活已取消事件，
  也不会把已改期的事件回滚。
- **宁缺毋滥**：动作缺日期、日期非法、名称缺失 → 静默跳过，**不写入**任何猜测值。
- **绝不覆盖损坏账本**：读取失败 / 结构非法 → 记 1 条脱敏 WARNING（只记阶段标识与异常类型名），
  返回安全默认值且**不写任何字节**。
- **原子写入**：同目录临时文件 + ``os.replace``。
- **零新增依赖**：只用标准库；同包 ``events`` 一律在函数内延迟取用（保持模块级零 import 副作用）。

账本结构::

    {
      "version": 1,
      "events": [
        {
          "id": "auto_1a2b3c4d5e6f",     # 稳定标识（由 名称+起日 派生，冲突自动避让）
          "name": "出差",
          "kind": "single",             # single 单次 / range 日期段
          "date": "2026-03-20",
          "end_date": null,
          "note": "",
          "major": true,
          "source_msg_id": "128",       # 来源消息编号（可复核）
          "status": "active",           # active 有效 / cancelled 已取消
          "history": [                  # 变更轨迹（保留最近若干条）
            {"action": "add", "source_msg_id": "128", "date": "2026-03-20", "end_date": null}
          ]
        }
      ],
      "applied": ["<动作指纹>", ...]    # 已处理动作指纹（跨重启幂等）
    }
"""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import os
import tempfile
from datetime import date as _date
from datetime import datetime as _datetime
from pathlib import Path

logger = logging.getLogger(__name__)

__all__ = (
    "ACTIONS",
    "LEDGER_FILE_NAME",
    "LEDGER_VERSION",
    "STATUS_ACTIVE",
    "STATUS_CANCELLED",
    "apply_actions",
    "auto_events",
    "load_ledger",
    "merged_events",
    "remove_auto_event",
)

#: 账本文件名（位于 ``modsdata/life_calendar/``）。
LEDGER_FILE_NAME = "auto_events.json"

#: 账本结构版本。
LEDGER_VERSION = 1

#: 顶层键名。
EVENTS_KEY = "events"
APPLIED_KEY = "applied"

#: 支持的动作。
ACTION_ADD = "add"
ACTION_RESCHEDULE = "reschedule"
ACTION_CANCEL = "cancel"
ACTIONS: tuple[str, ...] = (ACTION_ADD, ACTION_RESCHEDULE, ACTION_CANCEL)

#: 条目状态。
STATUS_ACTIVE = "active"
STATUS_CANCELLED = "cancelled"

#: 名称 / 备注长度上限（与手动清单同口径，防止把整段正文塞进账本）。
MAX_NAME_LENGTH = 64
MAX_NOTE_LENGTH = 280

#: 幂等指纹与变更轨迹的保留上限（避免账本无限增长）。
MAX_APPLIED = 500
MAX_HISTORY = 20

#: 自动条目 id 前缀（便于人工复核来源）。
ID_PREFIX = "auto_"

_FALLBACK_PACKAGE = "mods.life_calendar"
_SIBLING_CACHE: dict[str, object] = {}


# ---------------------------------------------------------------------- 内部工具


def _warn(message: str, *args: object) -> None:
    """记 1 条脱敏 WARNING；日志本身失败不得影响调用方。"""
    try:
        logger.warning(message, *args)
    except Exception:  # pragma: no cover - 日志设施不可用时静默
        pass


def _type_name(exc: object) -> str:
    """异常类型名（只保留字母数字下划线并截断），绝不取异常消息。"""
    try:
        name = type(exc).__name__
    except Exception:  # pragma: no cover - type() 不应失败
        return "unknown"
    cleaned = "".join(char for char in str(name) if char.isalnum() or char == "_")
    return (cleaned or "unknown")[:64]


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


def _as_dir(data_dir: object) -> Path | None:
    try:
        return Path(data_dir)  # type: ignore[arg-type]
    except Exception:
        return None


def _clean_name(value: object) -> str | None:
    """名称清洗：必须是 1–64 字符文本；内部空白折叠。"""
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    if not text or len(text) > MAX_NAME_LENGTH:
        return None
    return text


def _name_key(name: object) -> str:
    """名称匹配键（大小写不敏感 + 空白折叠）。"""
    return " ".join(str(name).split()).casefold()


def _parse_iso(value: object) -> _date | None:
    """严格解析 ISO 日期；空值 / 非法值一律返回 ``None``（宁缺毋滥，不猜日期）。"""
    if isinstance(value, _datetime):
        return value.date()
    if isinstance(value, _date):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return _date.fromisoformat(text)
    except ValueError:
        return None


def _clean_note(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    return text[:MAX_NOTE_LENGTH]


def _clean_source(value: object) -> str:
    """来源消息编号统一存成字符串（JSON 稳定，便于人工复核）。"""
    if type(value) is int:
        return str(value)
    if isinstance(value, str):
        return value.strip()[:64]
    return ""


def _entry_key(entry: object) -> str:
    """条目去重键：规范化名称 + 起日。"""
    if not isinstance(entry, dict):
        return ""
    return f"{_name_key(entry.get('name'))}|{entry.get('date') or ''}"


def _manual_keys(manual_events: object) -> set[str]:
    """手动清单的「名称 + 起日」键集合（手动优先的裁决依据）。"""
    keys: set[str] = set()
    for event in manual_events if isinstance(manual_events, (tuple, list)) else ():
        name = getattr(event, "name", None)
        start = getattr(event, "date", None)
        if not isinstance(name, str) or not isinstance(start, _date):
            continue
        keys.add(f"{_name_key(name)}|{start.isoformat()}")
    return keys


# ---------------------------------------------------------------------- 账本读写


def _empty_ledger() -> dict:
    return {"version": LEDGER_VERSION, EVENTS_KEY: [], APPLIED_KEY: []}


def _valid_entry(raw: object) -> bool:
    if not isinstance(raw, dict):
        return False
    identifier = raw.get("id")
    if not isinstance(identifier, str) or not identifier.strip():
        return False
    if _clean_name(raw.get("name")) is None:
        return False
    if _parse_iso(raw.get("date")) is None:
        return False
    end_raw = raw.get("end_date")
    if end_raw not in (None, "") and _parse_iso(end_raw) is None:
        return False
    status = raw.get("status", STATUS_ACTIVE)
    return status in (STATUS_ACTIVE, STATUS_CANCELLED)


def _load_ledger(path: Path) -> tuple[dict | None, str]:
    """读取账本。

    返回 ``(账本, 状态)``；状态取值：``ok`` / ``missing`` / ``corrupt`` / ``error``。
    损坏或不可读时返回 ``(None, ...)``，**调用方不得覆盖**。
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty_ledger(), "missing"
    except Exception as exc:
        _warn("life_calendar: auto ledger unreadable (error=%s); nothing changed", _type_name(exc))
        return None, "error"

    try:
        raw = json.loads(text)
    except Exception as exc:
        _warn("life_calendar: auto ledger broken (error=%s); not overwritten", _type_name(exc))
        return None, "corrupt"

    if not isinstance(raw, dict):
        _warn("life_calendar: invalid auto ledger top level; not overwritten")
        return None, "corrupt"
    entries = raw.get(EVENTS_KEY, [])
    applied = raw.get(APPLIED_KEY, [])
    if not isinstance(entries, list) or not isinstance(applied, list):
        _warn("life_calendar: invalid auto ledger structure; not overwritten")
        return None, "corrupt"
    for entry in entries:
        if not _valid_entry(entry):
            _warn("life_calendar: invalid auto ledger entry; not overwritten")
            return None, "corrupt"

    version = raw.get("version")
    ledger = {
        "version": version if type(version) is int else LEDGER_VERSION,
        EVENTS_KEY: [dict(entry) for entry in entries],
        APPLIED_KEY: [item for item in applied if isinstance(item, str)],
    }
    return ledger, "ok"


def _write_ledger(path: Path, ledger: dict) -> bool:
    """原子落盘（临时文件 + ``os.replace``）；失败返回 ``False`` 并记 1 条脱敏 WARNING。"""
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", dir=str(path.parent), prefix=".auto-events-", suffix=".json",
            encoding="utf-8", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(json.dumps(ledger, ensure_ascii=False, indent=2, sort_keys=False))
        os.replace(temporary, path)
        temporary = None
        return True
    except Exception as exc:
        _warn("life_calendar: saving auto ledger failed (error=%s)", _type_name(exc))
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except Exception:  # pragma: no cover - 清理失败不影响结果
                pass


def load_ledger(data_dir: object) -> dict | None:
    """只读账本快照；缺失 / 损坏 / 不可读一律返回 ``None``（零写入）。"""
    directory = _as_dir(data_dir)
    if directory is None:
        return None
    ledger, state = _load_ledger(directory / LEDGER_FILE_NAME)
    if state != "ok":
        return None
    return ledger


# ---------------------------------------------------------------------- 动作规范化


def _normalize_action(raw: object) -> dict | None:
    """把外部回传的一条动作规范化；任何不确定（缺日期 / 非法日期 / 缺名称）都返回 ``None``。"""
    if not isinstance(raw, dict):
        return None
    kind = raw.get("action")
    if not isinstance(kind, str):
        return None
    action = kind.strip().lower()
    if action not in ACTIONS:
        return None
    name = _clean_name(raw.get("name"))
    if name is None:
        return None

    start = _parse_iso(raw.get("date"))
    if action in (ACTION_ADD, ACTION_RESCHEDULE) and start is None:
        return None  # 日期不确定 → 不写入

    end_raw = raw.get("end_date")
    end = _parse_iso(end_raw) if end_raw not in (None, "") else None
    if end_raw not in (None, "") and end is None:
        return None  # 时段给了但不可解析 → 不写入
    if end is not None and start is not None and end < start:
        return None  # 结束早于开始 → 不写入

    old_raw = raw.get("old_date")
    old = _parse_iso(old_raw) if old_raw not in (None, "") else None
    if old_raw not in (None, "") and old is None:
        return None

    major = raw.get("major")
    return {
        "action": action,
        "name": name,
        "name_key": _name_key(name),
        "date": start.isoformat() if start is not None else "",
        "end_date": end.isoformat() if end is not None else "",
        "old_date": old.isoformat() if old is not None else "",
        "note": _clean_note(raw.get("note")),
        "major": major if type(major) is bool else True,
        "source_msg_id": _clean_source(raw.get("source_msg_id")),
    }


def _fingerprint(action: dict) -> str:
    """动作指纹：来源消息编号 + 规范化动作内容（跨重启幂等）。"""
    payload = {
        "action": action["action"],
        "name_key": action["name_key"],
        "date": action["date"],
        "end_date": action["end_date"],
        "old_date": action["old_date"],
        "source_msg_id": action["source_msg_id"],
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:32]


def _make_id(action: dict, taken: set[str]) -> str:
    """稳定标识：名称 + 起日 派生；冲突时追加 ``_2`` / ``_3`` …。"""
    seed = f"{action['name_key']}|{action['date']}|{action['end_date']}"
    base = ID_PREFIX + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]
    candidate = base
    suffix = 2
    while candidate in taken:
        candidate = f"{base}_{suffix}"
        suffix += 1
    return candidate


def _record(entry: dict, action: dict) -> None:
    """追加一条变更轨迹（只保留最近 :data:`MAX_HISTORY` 条）。"""
    history = entry.get("history")
    if not isinstance(history, list):
        history = []
    history.append({
        "action": action["action"],
        "source_msg_id": action["source_msg_id"],
        "date": action["date"],
        "end_date": action["end_date"] or None,
        "old_date": action["old_date"] or None,
    })
    entry["history"] = history[-MAX_HISTORY:]


def _apply_one(ledger: dict, action: dict, manual_keys: set[str]) -> None:
    """把一条已规范化的动作落到账本上；歧义 / 未命中 / 冲突一律不操作。"""
    entries: list = ledger[EVENTS_KEY]
    name_key = action["name_key"]

    if action["action"] == ACTION_ADD:
        key = f"{name_key}|{action['date']}"
        if key in manual_keys:
            return  # 同日同名手动条目优先：不写入、不覆盖
        for entry in entries:
            if _entry_key(entry) == key:
                return  # 重复（含已取消：不复活）
        taken = {entry.get("id") for entry in entries if isinstance(entry.get("id"), str)}
        entry = {
            "id": _make_id(action, taken),
            "name": action["name"],
            "kind": "range" if action["end_date"] else "single",
            "date": action["date"],
            "end_date": action["end_date"] or None,
            "note": action["note"],
            "major": bool(action["major"]),
            "source_msg_id": action["source_msg_id"],
            "status": STATUS_ACTIVE,
            "history": [],
        }
        _record(entry, action)
        entries.append(entry)
        return

    old_date = action["old_date"]
    matches = [
        entry for entry in entries
        if entry.get("status", STATUS_ACTIVE) == STATUS_ACTIVE
        and _name_key(entry.get("name")) == name_key
        and (not old_date or entry.get("date") == old_date)
    ]
    if len(matches) != 1:
        return  # 未命中或同名歧义 → 不操作

    target = matches[0]
    if action["action"] == ACTION_CANCEL:
        target["status"] = STATUS_CANCELLED
        _record(target, action)
        return

    # 改期：结束日期缺省时尽量保留原区间（不再合法则退化为单次）
    end_iso = action["end_date"]
    if not end_iso:
        previous = target.get("end_date")
        if isinstance(previous, str) and previous and _parse_iso(previous) is not None:
            if _parse_iso(previous) >= _parse_iso(action["date"]):
                end_iso = previous
    target["date"] = action["date"]
    target["end_date"] = end_iso or None
    target["kind"] = "range" if end_iso else "single"
    _record(target, action)


def apply_actions(data_dir: object, actions: object, manual_events: object = None) -> bool:
    """把一批夜间回传动作幂等地写入自动账本。

    :param data_dir: ``modsdata/life_calendar`` 目录（只在该目录内读写）。
    :param actions: 已规范化的动作字典序列；字段 ``action`` / ``name`` / ``date`` /
        ``end_date`` / ``old_date`` / ``source_msg_id``，日期为 ISO 字符串或空字符串。
    :param manual_events: 手动清单（``events.Event`` 序列）；同日同名时手动条目优先。
    :returns: 账本处理成功（含无变更的幂等重放）为 ``True``；目录不可用 / 账本损坏 /
        写入失败为 ``False``（**绝不覆盖损坏账本**）。
    """
    directory = _as_dir(data_dir)
    if directory is None:
        _warn("life_calendar: invalid auto ledger directory; nothing changed")
        return False
    if actions is not None and not isinstance(actions, (tuple, list)):
        _warn("life_calendar: invalid auto action batch; nothing changed")
        return False

    path = directory / LEDGER_FILE_NAME
    ledger, state = _load_ledger(path)
    if ledger is None:
        return False  # 损坏 / 不可读：安全降级，不覆盖

    try:
        manual_keys = _manual_keys(manual_events)
    except Exception as exc:  # pragma: no cover - 手动清单形态异常
        _warn("life_calendar: manual list unusable (error=%s); nothing changed", _type_name(exc))
        return False

    applied: list = ledger[APPLIED_KEY]
    seen = set(applied)
    changed = False
    for raw in actions or ():
        action = _normalize_action(raw)
        if action is None:
            continue  # 非法 / 日期不确定 → 静默不写入
        fingerprint = _fingerprint(action)
        if fingerprint in seen:
            continue  # 幂等：旧批次重放不复活取消、不回滚改期
        _apply_one(ledger, action, manual_keys)
        applied.append(fingerprint)
        seen.add(fingerprint)
        changed = True

    if not changed:
        return True
    ledger[APPLIED_KEY] = applied[-MAX_APPLIED:]
    return _write_ledger(path, ledger)


def remove_auto_event(data_dir: object, identifier: object) -> tuple[bool, str]:
    """按 ``auto_*`` ID 手动删除（标为 cancelled）自动账本中的事件，保留幂等防复活。"""
    directory = _as_dir(data_dir)
    if directory is None:
        return False, "数据目录不可用"
    if not isinstance(identifier, str) or not identifier.strip():
        return False, "事件编号无效"
    target_id = identifier.strip()
    path = directory / LEDGER_FILE_NAME
    ledger, state = _load_ledger(path)
    if ledger is None:
        return False, "自动事件账本不可读或已损坏"
    if state == "missing":
        return False, f"未找到事件：{target_id}"
    found = None
    for entry in ledger[EVENTS_KEY]:
        if entry.get("id") == target_id and entry.get("status", STATUS_ACTIVE) == STATUS_ACTIVE:
            found = entry
            break
    if found is None:
        return False, f"未找到事件：{target_id}"
    found["status"] = STATUS_CANCELLED
    _record(found, {
        "action": ACTION_CANCEL,
        "source_msg_id": "manual_del",
        "date": found.get("date") or "",
        "end_date": found.get("end_date") or "",
        "old_date": "",
    })
    if not _write_ledger(path, ledger):
        return False, "自动事件账本写入失败"
    return True, ""


# ---------------------------------------------------------------------- 合并视图


def _to_event(entry: dict, module: object):
    """账本条目 → ``events.Event``；不合法返回 ``None``。"""
    try:
        start = _parse_iso(entry.get("date"))
        name = _clean_name(entry.get("name"))
        identifier = entry.get("id")
        if start is None or name is None or not isinstance(identifier, str) or not identifier:
            return None
        end_raw = entry.get("end_date")
        end = _parse_iso(end_raw) if end_raw not in (None, "") else None
        if end is not None and end < start:
            end = None
        kind = module.KIND_RANGE if end is not None else module.KIND_SINGLE
        return module.Event(
            id=identifier,
            name=name,
            kind=kind,
            date=start,
            end_date=end,
            note=_clean_note(entry.get("note")),
            major=entry.get("major") is True,
        )
    except Exception as exc:  # pragma: no cover - 构造失败不应影响主链路
        _warn("life_calendar: auto entry unusable (error=%s); skipped", _type_name(exc))
        return None


def _resolve_today(today: object) -> _date:
    if isinstance(today, _datetime):
        return today.date()
    if isinstance(today, _date):
        return today
    return _date.today()


def auto_events(data_dir: object, today: object = None) -> tuple:
    """当前有效的自动事件（已取消 / 已过期归档的不返回）；缺失或损坏账本返回空元组。"""
    directory = _as_dir(data_dir)
    if directory is None:
        return ()
    ledger, state = _load_ledger(directory / LEDGER_FILE_NAME)
    if ledger is None or state == "missing":
        return ()
    try:
        module = _sibling("events")
    except Exception as exc:
        _warn("life_calendar: event module unavailable (error=%s)", _type_name(exc))
        return ()

    day = _resolve_today(today)
    picked: list = []
    seen: set[str] = set()
    for entry in ledger[EVENTS_KEY]:
        if entry.get("status", STATUS_ACTIVE) != STATUS_ACTIVE:
            continue
        key = _entry_key(entry)
        if key in seen:
            continue
        event = _to_event(entry, module)
        if event is None:
            continue
        if module.is_archived(event, day):
            continue
        seen.add(key)
        picked.append(event)
    return tuple(picked)


def merged_events(data_dir: object, manual_events: object, today: object = None) -> tuple:
    """手动清单 + 有效自动事件的合并视图（手动在前，自动事件只读追加）。

    - 手动条目**逐条原样保留**，永不修改 / 删除；
    - 同日同名的自动条目不重复展示（手动优先）；
    - 已取消、已过期归档的自动条目不进入有效视图；
    - 账本缺失 / 损坏 / 读取异常 → 直接返回手动清单（安全降级）。
    """
    try:
        module = _sibling("events")
    except Exception as exc:
        _warn("life_calendar: event module unavailable (error=%s)", _type_name(exc))
        module = None

    manual: list = []
    for event in manual_events if isinstance(manual_events, (tuple, list)) else ():
        if module is not None and not isinstance(event, module.Event):
            continue
        manual.append(event)

    directory = _as_dir(data_dir)
    if directory is None or module is None:
        return tuple(manual)

    ledger, state = _load_ledger(directory / LEDGER_FILE_NAME)
    if ledger is None or state == "missing":
        return tuple(manual)

    day = _resolve_today(today)
    seen = _manual_keys(manual)
    picked: list = []
    for entry in ledger[EVENTS_KEY]:
        if entry.get("status", STATUS_ACTIVE) != STATUS_ACTIVE:
            continue
        key = _entry_key(entry)
        if key in seen:
            continue  # 同日同名手动条目优先：不重复展示
        event = _to_event(entry, module)
        if event is None:
            continue
        if module.is_archived(event, day):
            continue
        seen.add(key)
        picked.append(event)
    return tuple(manual) + tuple(picked)
