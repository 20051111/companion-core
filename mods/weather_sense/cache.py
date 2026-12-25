"""``weather_sense`` 运行态落盘层（``modsdata/weather_sense/``）。

两类文件，均只用 ``.json``（宿主快照扩展名白名单内），单文件硬上限远小于 20 MB：

- ``cache/forecast.json``：后台静默拉取的**原始**今明客观气象缓存，带 ``fetched_at``；
  读取返回 ``(数据, 是否新鲜)``，TTL 默认 900s。
- ``cooldown.json``：同类天气冷却标签 → 被动注入时间、引信投递时间 + 当日已提及标记。
  ``last_sent_at`` 与 ``last_spark_at`` 分别服务两种去向，互不抑制；``mentioned_day`` 只做
  当日被动防复读。清理与条目上限排序均按两个时间戳中的最近值计算。

口径对齐 ``mods/mood_climate/store.py``：

- **原子写**：同目录临时文件 + ``os.replace``，中途失败不留半截文件、不破坏旧文件；
- **读侧容错**：缺失 / 损坏 / 字段非法 / 超限一律回退（缺失静默，其余恰 1 条脱敏 WARNING），
  **绝不覆盖损坏文件**；
- **写侧容错**：任何失败只记 1 条 WARNING 并返回 ``False``，绝不抛给宿主；
- **落位红线**：拒绝 ``memory/``、``data/``、``.git/`` 及其下任何路径，拒绝符号链接 / 目录联接，
  拒绝白名单外扩展名。

本模块不 import ``app`` 或其它 mod，不起任何后台执行体；模块级零文件 IO。
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from math import isfinite
from pathlib import Path

logger = logging.getLogger(__name__)

CACHE_DIR_NAME = "cache"
FORECAST_FILE_NAME = "forecast.json"
COOLDOWN_FILE_NAME = "cooldown.json"

#: 原始气象缓存默认有效期（秒）。
DEFAULT_TTL_SECONDS = 900

#: 硬上限（远小于宿主快照的 20 MB 单文件红线）。
MAX_FORECAST_BYTES = 512 * 1024
MAX_COOLDOWN_BYTES = 64 * 1024

#: 冷却标签数量与长度上限，防止状态文件无界增长。
MAX_COOLDOWN_ENTRIES = 64
LABEL_MAX_CHARS = 40

#: 冷却记录默认保留时长（秒）；过期条目由 ``prune_cooldown`` 清理。
DEFAULT_RETENTION_SECONDS = 14 * 24 * 3600

#: 严禁触碰的目录名（按路径组件精确匹配；``modsdata`` 不受影响）。
_FORBIDDEN_PARTS = frozenset({"memory", "data", ".git"})

_MISSING = object()


# --------------------------------------------------------------------------- 路径与红线


def forecast_path(data_dir: Path | str) -> Path:
    """``modsdata/weather_sense/`` → ``cache/forecast.json``（不做任何 IO）。"""
    return Path(data_dir) / CACHE_DIR_NAME / FORECAST_FILE_NAME


def cooldown_path(data_dir: Path | str) -> Path:
    """``modsdata/weather_sense/`` → ``cooldown.json``（不做任何 IO）。"""
    return Path(data_dir) / COOLDOWN_FILE_NAME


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


def _rejected(path: Path) -> str | None:
    """返回拒绝原因；``None`` 表示路径可用。"""
    if path.suffix.lower() != ".json":
        return "extension not allowed"
    if ".." in path.parts:
        return "parent traversal not allowed"
    if any(part.casefold() in _FORBIDDEN_PARTS for part in _scoped_parts(path)):
        return "protected path"
    return None


def _linked(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    junction = getattr(path, "is_junction", None)
    if junction is None:
        return False
    try:
        return bool(junction())
    except OSError:
        return True


def _chain(path: Path, root: Path) -> list[Path] | None:
    """``path`` 及其到 ``root``（含）之间的全部组件；``path`` 不在 ``root`` 之下时返回 ``None``。"""
    items = [path]
    current = path
    while True:
        if current == root:
            return items
        parent = current.parent
        if parent == current:
            return None
        items.append(parent)
        current = parent


def _guarded(path: Path, root: Path) -> str | None:
    """落位红线总判定：扩展名 / 保护区 / 越界 / 链接。"""
    reason = _rejected(path)
    if reason is not None:
        return reason
    chain = _chain(path, root)
    if chain is None:
        return "path outside the mod data directory"
    if any(_linked(item) for item in chain):
        return "linked path"
    return None


# --------------------------------------------------------------------------- 数值与结构校验


def _number(value: object) -> bool:
    return (type(value) is int or (type(value) is float and isfinite(value))) and value >= 0


def _now(now: object) -> float:
    if _number(now):
        return float(now)  # type: ignore[arg-type]
    return time.time()


def _ttl(ttl: object) -> float:
    if _number(ttl) and float(ttl) > 0:  # type: ignore[arg-type]
        return float(ttl)  # type: ignore[arg-type]
    return float(DEFAULT_TTL_SECONDS)


def day_key(now: float | None = None) -> str:
    """本地自然日 ``YYYY-MM-DD``（用于「当日已提及」标记）。"""
    stamp = _now(now)
    try:
        return time.strftime("%Y-%m-%d", time.localtime(stamp))
    except Exception:
        return ""


def _valid_day(value: object) -> bool:
    if type(value) is not str or len(value) != 10:
        return False
    if value[4] != "-" or value[7] != "-":
        return False
    if not (value[:4].isdigit() and value[5:7].isdigit() and value[8:10].isdigit()):
        return False
    try:
        time.strptime(value, "%Y-%m-%d")
    except Exception:
        return False
    return True


def _forecast_envelope(data: object) -> tuple[float, dict] | None:
    """严格校验缓存信封；未知键忽略，任一字段非法即整体作废。"""
    if not isinstance(data, dict):
        return None
    fetched = data.get("fetched_at")
    if not _number(fetched):
        return None
    payload = data.get("data")
    if not isinstance(payload, dict):
        return None
    return float(fetched), payload  # type: ignore[arg-type]


def _cooldown_entries(data: object) -> dict[str, dict] | None:
    """严格校验冷却状态；未知键忽略，任一字段非法即整体回退默认。"""
    if not isinstance(data, dict):
        return None
    raw = data.get("entries")
    if not isinstance(raw, dict) or len(raw) > MAX_COOLDOWN_ENTRIES:
        return None
    entries: dict[str, dict] = {}
    for label, item in raw.items():
        if type(label) is not str or not 1 <= len(label) <= LABEL_MAX_CHARS or not label.isprintable():
            return None
        if not isinstance(item, dict):
            return None
        last_sent_at = item.get("last_sent_at", 0)
        last_spark_at = item.get("last_spark_at", 0)
        if not _number(last_sent_at) or not _number(last_spark_at):
            return None
        mentioned_day = item.get("mentioned_day", "")
        if mentioned_day != "" and not _valid_day(mentioned_day):
            return None
        entries[label] = {
            "last_sent_at": float(last_sent_at),  # type: ignore[arg-type]
            "last_spark_at": float(last_spark_at),  # type: ignore[arg-type]
            "mentioned_day": mentioned_day,
        }
    return entries


# --------------------------------------------------------------------------- IO 底座


def _read(path: Path, root: Path, limit: int) -> tuple[object, str | None]:
    """返回 ``(数据, 拒绝原因)``；缺失返回 ``(_MISSING, None)``。"""
    reason = _guarded(path, root)
    if reason is not None:
        return None, reason
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return _MISSING, None
    except Exception:
        return None, "unreadable file"
    if len(raw) > limit:
        return None, "size limit"
    try:
        return json.loads(raw.decode("utf-8")), None
    except Exception:
        # 绝不记录解析细节：报错可能夹带第三方正文。
        return None, "corrupted file"


def _write(path: Path, root: Path, body: bytes, limit: int) -> bool:
    """原子写；成功返回 ``True``，任何失败只记 1 条 WARNING 并返回 ``False``。"""
    reason = _guarded(path, root)
    if reason is None and len(body) > limit:
        reason = "size limit"
    if reason is not None:
        logger.warning("weather_sense: state file not written (%s)", reason)
        return False
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=".weather-sense-", suffix=".json", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
        return True
    except Exception:
        logger.warning("weather_sense: atomic write failed for %s", path.name)
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except Exception:
                pass


def _encode(payload: object) -> bytes | None:
    try:
        return (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
    except Exception:
        return None


def _root(data_dir: object) -> Path | None:
    try:
        return Path(data_dir)  # type: ignore[arg-type]
    except Exception:
        return None


# --------------------------------------------------------------------------- 原始气象缓存


def load_forecast(
    data_dir: Path | str,
    *,
    now: float | None = None,
    ttl: float = DEFAULT_TTL_SECONDS,
) -> tuple[dict | None, bool]:
    """读 ``cache/forecast.json``，返回 ``(数据, 是否新鲜)``。

    - 缺失 → ``(None, False)``，静默；
    - 损坏 / 字段非法 / 超限 / 路径违规 → ``(None, False)`` + 恰 1 条脱敏 WARNING，**不覆盖原文件**；
    - 时间戳在未来（时钟漂移）一律视为不新鲜，避免缓存永久有效。
    """
    root = _root(data_dir)
    if root is None:
        logger.warning("weather_sense: invalid data directory; no forecast cache")
        return None, False
    path = forecast_path(root)
    data, reason = _read(path, root, MAX_FORECAST_BYTES)
    if reason is not None:
        logger.warning("weather_sense: forecast cache unusable (%s); no data", reason)
        return None, False
    if data is _MISSING:
        return None, False
    envelope = _forecast_envelope(data)
    if envelope is None:
        logger.warning("weather_sense: forecast cache invalid; no data")
        return None, False
    fetched_at, payload = envelope
    age = _now(now) - fetched_at
    return payload, 0 <= age <= _ttl(ttl)


def save_forecast(data_dir: Path | str, payload: object, *, now: float | None = None) -> bool:
    """原子写原始气象缓存；成功 ``True``，任何失败恰 1 条 WARNING 并返回 ``False``。"""
    root = _root(data_dir)
    if root is None:
        logger.warning("weather_sense: invalid data directory; forecast cache not saved")
        return False
    if not isinstance(payload, dict):
        logger.warning("weather_sense: refusing to persist a non-mapping forecast; not saved")
        return False
    envelope = {"version": 1, "fetched_at": _now(now), "data": payload}
    body = _encode(envelope)
    if body is None:
        logger.warning("weather_sense: could not serialize forecast cache; not saved")
        return False
    return _write(forecast_path(root), root, body, MAX_FORECAST_BYTES)


# --------------------------------------------------------------------------- 冷却与防复读


def load_cooldown(data_dir: Path | str) -> dict[str, dict]:
    """读 ``cooldown.json``；缺失回退空状态，损坏 / 非法 / 超限回退默认并记 1 条 WARNING。"""
    root = _root(data_dir)
    if root is None:
        logger.warning("weather_sense: invalid data directory; empty cooldown state")
        return {}
    path = cooldown_path(root)
    data, reason = _read(path, root, MAX_COOLDOWN_BYTES)
    if reason is not None:
        logger.warning("weather_sense: cooldown state unusable (%s); defaults used", reason)
        return {}
    if data is _MISSING:
        return {}
    entries = _cooldown_entries(data)
    if entries is None:
        logger.warning("weather_sense: cooldown state invalid; defaults used")
        return {}
    return entries


def save_cooldown(data_dir: Path | str, entries: object) -> bool:
    """原子写 ``cooldown.json``；非法结构拒绝落盘（1 条 WARNING + ``False``）。"""
    root = _root(data_dir)
    if root is None:
        logger.warning("weather_sense: invalid data directory; cooldown state not saved")
        return False
    checked = _cooldown_entries({"entries": entries})
    if checked is None:
        logger.warning("weather_sense: refusing to persist an invalid cooldown state; not saved")
        return False
    body = _encode({"version": 1, "entries": checked})
    if body is None:
        logger.warning("weather_sense: could not serialize cooldown state; not saved")
        return False
    return _write(cooldown_path(root), root, body, MAX_COOLDOWN_BYTES)


def prune_cooldown(
    entries: dict[str, dict],
    *,
    now: float | None = None,
    retention_seconds: float = DEFAULT_RETENTION_SECONDS,
) -> dict[str, dict]:
    """纯函数清理：按两个时间戳的最近值保留条目并排序（无 IO；非映射输入返回空）。"""
    if not isinstance(entries, dict):
        return {}
    stamp = _now(now)
    keep = float(retention_seconds) if _number(retention_seconds) and float(retention_seconds) > 0 else float(DEFAULT_RETENTION_SECONDS)
    today = day_key(stamp)
    kept: dict[str, dict] = {}
    recent: dict[str, float] = {}
    for label, item in entries.items():
        if not isinstance(item, dict):
            continue
        last_sent_at = item.get("last_sent_at", 0)
        last_spark_at = item.get("last_spark_at", 0)
        if not _number(last_sent_at) or not _number(last_spark_at):
            continue
        mentioned_day = item.get("mentioned_day", "")
        latest = max(float(last_sent_at), float(last_spark_at))  # type: ignore[arg-type]
        if mentioned_day == today or stamp - latest <= keep:
            kept[label] = item
            recent[label] = latest
    if len(kept) > MAX_COOLDOWN_ENTRIES:
        ordered = sorted(kept, key=lambda label: recent[label], reverse=True)
        kept = {label: kept[label] for label in ordered[:MAX_COOLDOWN_ENTRIES]}
    return kept
