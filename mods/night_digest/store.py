"""``modsdata/night_digest/`` 的参数、印象游标与精简历史存储。

模块级零 IO。只有启动和后台队列任务会调用本模块；所有写入均为同目录临时文件 +
``os.replace``。拒绝 ``memory/``、``data/``、``.git/``、链接路径和白名单外扩展名；
损坏输入回退默认值而不覆盖原件，任何错误最多记一条日志、绝不抛给宿主。
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import asdict, dataclass, replace
from math import isfinite
from pathlib import Path
from typing import Iterable

import yaml

from .cards import MAX_IMPRESSION_CHARS, normalize_impression

logger = logging.getLogger(__name__)

PARAMS_FILE_NAME = "params.yaml"
IMPRESSIONS_FILE_NAME = "impressions.json"
HISTORY_FILE_NAME = "history.jsonl"
MAX_STATE_BYTES = 256 * 1024
MAX_HISTORY_BYTES = 2 * 1024 * 1024
_FORBIDDEN = frozenset({"memory", "data", ".git"})


@dataclass(frozen=True, slots=True)
class Params:
    digest_hour: int = 3
    digest_minute: int = 0
    tick_seconds: int = 60
    quiet_seconds: int = 300
    min_substantive_chars: int = 24
    lookback_days: int = 5
    max_history_records: int = 60


DEFAULTS = Params()

_DESCRIPTIONS = {
    "digest_hour": "本地固定安静兜底时刻的小时（0–23，默认 3）",
    "digest_minute": "本地固定安静兜底时刻的分钟（0–59，默认 0）",
    "tick_seconds": "轻量定时检查间隔秒数（默认 60；模型只在 CC-07 队列内调用）",
    "quiet_seconds": "固定时间触发前要求最近对话安静的秒数（默认 300）",
    "min_substantive_chars": "新增双边对话的最少实义字符数（默认 24；不足则零模型调用）",
    "lookback_days": "阶段印象与精简日结的滚动回看天数（3–5，默认 5）",
    "max_history_records": "history.jsonl 最多保留的精简记录数（默认 60）",
}

_PARSERS = {
    "digest_hour": lambda value: type(value) is int and 0 <= value <= 23,
    "digest_minute": lambda value: type(value) is int and 0 <= value <= 59,
    "tick_seconds": lambda value: type(value) is int and 1 <= value <= 86400,
    "quiet_seconds": lambda value: type(value) is int and 0 <= value <= 86400,
    "min_substantive_chars": lambda value: type(value) is int and 1 <= value <= 10000,
    "lookback_days": lambda value: type(value) is int and 3 <= value <= 5,
    "max_history_records": lambda value: type(value) is int and 5 <= value <= 200,
}


@dataclass(frozen=True, slots=True)
class DigestState:
    impression: str = ""
    cursor: int = 0
    last_digest_at: float = 0
    last_start_id: int = 0
    last_end_id: int = 0
    last_slots: tuple[str, ...] = ()
    last_dropped: tuple[str, ...] = ()


def _time(value: object) -> bool:
    return type(value) is int or (type(value) is float and isfinite(value))


def _scoped_parts(path: Path) -> tuple[str, ...]:
    """仅检查相对 ``modsdata`` 根目录（或仓库根）的路径段，避免父部署路径含 ``data`` / ``memory`` 时误杀。"""
    parts = path.parts
    for index in range(len(parts) - 1, -1, -1):
        if parts[index].casefold() == "modsdata":
            return parts[index + 1:]
    try:
        for parent in path.parents:
            if (parent / "ARCHITECTURE.md").is_file() and (parent / "config.example.yaml").is_file():
                return path.relative_to(parent).parts
    except Exception:
        pass
    return parts


def _reject(path: Path, suffixes: tuple[str, ...]) -> str | None:
    if path.suffix.lower() not in suffixes:
        return "extension not allowed"
    if ".." in path.parts:
        return "protected path"
    if any(part.casefold() in _FORBIDDEN for part in _scoped_parts(path)):
        return "protected path"
    return None


def _linked(path: Path) -> bool:
    try:
        return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())
    except OSError:
        return True


def _linked_path(path: Path) -> bool:
    """检查目标及全部现存祖先，防止 cache/result 中的联接把写入引到保护区外。"""
    try:
        absolute = path.absolute()
        return any(_linked(candidate) for candidate in (absolute, *absolute.parents))
    except Exception:
        return True


def _atomic_write(path: Path, body: bytes, *, limit: int) -> bool:
    reason = _reject(path, (path.suffix.lower(),))
    if reason or len(body) > limit:
        logger.warning("night_digest: state file not written (%s)", reason or "size limit")
        return False
    temporary: Path | None = None
    try:
        if _linked_path(path):
            raise OSError("linked path")
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=".night-digest-", suffix=path.suffix, delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
        return True
    except Exception:
        logger.warning("night_digest: atomic write failed for %s", path.name)
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except Exception:
                pass


def _render_params(params: Params) -> str:
    sections = []
    for key, value in asdict(params).items():
        body = yaml.safe_dump({key: value}, allow_unicode=True, sort_keys=False)
        sections.append(f"# {_DESCRIPTIONS[key]}\n{body}")
    return "\n".join(sections)


def load_params(path: Path | str, defaults: Params = DEFAULTS) -> Params:
    """读取启动参数；缺失时生成带中文注释模板，损坏文件不覆盖。"""
    try:
        path = Path(path)
    except Exception:
        logger.warning("night_digest: invalid params path; defaults used")
        return defaults
    if _reject(path, (".yaml", ".yml")):
        logger.warning("night_digest: protected params path; defaults used")
        return defaults
    try:
        if _linked(path) or _linked(path.parent):
            raise OSError("linked path")
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        _atomic_write(path, _render_params(defaults).encode("utf-8"), limit=MAX_STATE_BYTES)
        return defaults
    except Exception:
        logger.warning("night_digest: unreadable params.yaml; defaults used")
        return defaults
    if not isinstance(raw, dict):
        logger.warning("night_digest: invalid params.yaml root; defaults used")
        return defaults
    values = {}
    for key in sorted(raw, key=repr):
        if key not in _PARSERS:
            logger.warning("night_digest: unknown params key %r ignored", key)
            continue
        value = raw[key]
        if not _PARSERS[key](value):
            logger.warning("night_digest: invalid params key %s; default used", key)
            continue
        values[key] = value
    return replace(defaults, **values)


def _state_from_dict(data: object) -> DigestState | None:
    if not isinstance(data, dict):
        return None
    impression = normalize_impression(data.get("impression", ""))
    if impression is None:
        return None
    integer_fields = ("cursor", "last_start_id", "last_end_id")
    if any(type(data.get(key, 0)) is not int or data.get(key, 0) < 0 for key in integer_fields):
        return None
    if not _time(data.get("last_digest_at", 0)) or data.get("last_digest_at", 0) < 0:
        return None
    slots = data.get("last_slots", [])
    dropped = data.get("last_dropped", [])
    if (
        not isinstance(slots, (list, tuple)) or not isinstance(dropped, (list, tuple))
        or any(not isinstance(item, str) or len(item) > 32 for item in (*slots, *dropped))
    ):
        return None
    return DigestState(
        impression=impression,
        cursor=data.get("cursor", 0),
        last_digest_at=data.get("last_digest_at", 0),
        last_start_id=data.get("last_start_id", 0),
        last_end_id=data.get("last_end_id", 0),
        last_slots=tuple(slots),
        last_dropped=tuple(dropped),
    )


def load_state(path: Path | str) -> DigestState:
    try:
        path = Path(path)
        if _reject(path, (".json",)):
            raise ValueError("protected state path")
        if _linked_path(path):
            raise OSError("linked state path")
        raw = path.read_bytes()
    except FileNotFoundError:
        return DigestState()
    except Exception:
        logger.warning("night_digest: impressions.json unreadable; empty state used")
        return DigestState()
    if len(raw) > MAX_STATE_BYTES:
        logger.warning("night_digest: impressions.json too large; empty state used")
        return DigestState()
    try:
        state = _state_from_dict(json.loads(raw.decode("utf-8")))
    except Exception:
        state = None
    if state is None:
        logger.warning("night_digest: impressions.json invalid; empty state used")
        return DigestState()
    return state


def save_state(path: Path | str, state: DigestState) -> bool:
    try:
        path = Path(path)
        checked = _state_from_dict(asdict(state))
        if checked is None:
            raise ValueError("invalid state")
        body = (json.dumps(asdict(checked), ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    except Exception:
        logger.warning("night_digest: invalid state not written")
        return False
    if _reject(path, (".json",)):
        logger.warning("night_digest: protected impressions path; state not written")
        return False
    return _atomic_write(path, body, limit=MAX_STATE_BYTES)


def save_slot_result(data_dir: Path | str, slot: str, payload: dict) -> bool:
    """把单槽结果写到 L1 ``cache/results/``；快照排除，失败不影响其它槽位。"""
    if (
        not isinstance(slot, str) or not slot or len(slot) > 32
        or not all(char.isalnum() or char == "_" for char in slot)
        or not isinstance(payload, dict)
    ):
        logger.warning("night_digest: invalid slot result not written")
        return False
    try:
        body = (json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    except Exception:
        logger.warning("night_digest: non-JSON slot result not written")
        return False
    path = Path(data_dir) / "cache" / "results" / f"{slot}.json"
    return _atomic_write(path, body, limit=MAX_STATE_BYTES)


def load_history(path: Path | str) -> tuple[dict, ...]:
    """读取精简日结；跳过坏行，最多返回文件尾部的记录，不携带原始对话。"""
    try:
        path = Path(path)
        if _reject(path, (".jsonl",)) or _linked_path(path):
            raise ValueError("invalid history path")
        raw = path.read_bytes()
    except FileNotFoundError:
        return ()
    except Exception:
        logger.warning("night_digest: history.jsonl unreadable; no history used")
        return ()
    if len(raw) > MAX_HISTORY_BYTES:
        logger.warning("night_digest: history.jsonl too large; no history used")
        return ()
    records = []
    try:
        lines = raw.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        logger.warning("night_digest: history.jsonl encoding invalid; no history used")
        return ()
    for line in lines:
        try:
            item = json.loads(line)
            if not isinstance(item, dict) or not _time(item.get("at")):
                continue
            if type(item.get("end_id")) is not int or item["end_id"] < 0:
                continue
            summary = item.get("summary", "")
            slots = item.get("slots", [])
            if (
                not isinstance(summary, str) or len(summary) > MAX_IMPRESSION_CHARS
                or not isinstance(slots, list)
                or any(not isinstance(slot, str) or len(slot) > 32 for slot in slots)
            ):
                continue
            records.append({
                "at": item["at"], "start_id": item.get("start_id", 0),
                "end_id": item["end_id"], "summary": summary, "slots": slots,
            })
        except Exception:
            continue
    return tuple(records)


def save_history(path: Path | str, records: Iterable[dict], *, max_records: int = 60) -> bool:
    """原子重写受控长度的 JSONL；不是无界追加，也不保存消息正文或模型原始响应。"""
    if type(max_records) is not int or not 1 <= max_records <= 200:
        logger.warning("night_digest: invalid history limit; history not written")
        return False
    try:
        path = Path(path)
        candidates = list(records)[-max_records:]
        normalized = []
        for item in candidates:
            if not isinstance(item, dict) or not _time(item.get("at")):
                raise ValueError("invalid history record")
            if type(item.get("start_id")) is not int or type(item.get("end_id")) is not int:
                raise ValueError("invalid history cursor")
            summary = item.get("summary", "")
            slots = item.get("slots", [])
            dropped = item.get("dropped", [])
            if (
                not isinstance(summary, str) or len(summary) > MAX_IMPRESSION_CHARS
                or not isinstance(slots, list) or not isinstance(dropped, list)
                or any(not isinstance(slot, str) or len(slot) > 32 for slot in slots + dropped)
            ):
                raise ValueError("invalid history fields")
            normalized.append({
                "at": item["at"], "start_id": item["start_id"], "end_id": item["end_id"],
                "summary": summary, "slots": slots, "dropped": dropped,
            })
        body = "".join(
            json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
            for item in normalized
        ).encode("utf-8")
    except Exception:
        logger.warning("night_digest: invalid history not written")
        return False
    if _reject(path, (".jsonl",)):
        logger.warning("night_digest: protected history path; history not written")
        return False
    return _atomic_write(path, body, limit=MAX_HISTORY_BYTES)
