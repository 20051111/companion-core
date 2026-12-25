"""``mood_climate`` 运行态存储（``modsdata/mood_climate/state.json``）。

- **原子写**：临时文件 + ``os.replace``，中途失败不留半截文件、不破坏旧状态。
- **只允许 ``.json``**：单文件远小于 20 MB（本模块硬上限 64 KiB），**禁裸 WAL sqlite**。
- **读侧容错**：缺失 / 损坏 / 字段非法 → 一律回退 ``initial_state``，**不抛异常、不覆盖损坏文件**。
- **写侧容错**：任何失败只记 1 条 WARNING 并返回 ``False``，绝不抛给宿主。
- **落位红线**：拒绝写入 ``memory/``、``data/``、``.git/`` 及其下任何路径。

本模块不 import ``app`` 或其它 mod，不起线程 / 调度器；模块级零文件 IO。
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import asdict
from math import isfinite
from pathlib import Path

from .climate import ClimateParams, ClimateState, initial_state, is_unix_time

logger = logging.getLogger(__name__)

STATE_FILE_NAME = "state.json"

#: 状态文件硬上限（远小于宿主快照的 20 MB 单文件红线）。
MAX_STATE_BYTES = 64 * 1024

#: 严禁触碰的目录名（按路径组件精确匹配；``modsdata`` 不受影响）。
_FORBIDDEN_PARTS = frozenset({"memory", "data", ".git"})

_REASON_MAX_CHARS = 60


def state_file(data_dir: Path | str) -> Path:
    """``modsdata/mood_climate/`` → ``state.json`` 路径（不做任何 IO）。"""
    return Path(data_dir) / STATE_FILE_NAME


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
        return "only .json state files are allowed"
    if ".." in path.parts:
        return "parent traversal not allowed"
    if any(part.casefold() in _FORBIDDEN_PARTS for part in _scoped_parts(path)):
        return "refusing to touch memory/ data/ or .git/"
    return None


def _state_from_dict(data: object) -> ClimateState | None:
    """严格校验并还原状态；未知键忽略，任一字段非法即整体作废。"""
    if not isinstance(data, dict):
        return None
    for key in ("valence", "clinginess"):
        value = data.get(key)
        if type(value) not in (int, float) or not isfinite(value) or not 0 <= value <= 100:
            return None
    reason = data.get("reason", "")
    if type(reason) is not str or len(reason) > _REASON_MAX_CHARS or not reason.isprintable():
        return None
    cursor = data.get("cursor", 0)
    if type(cursor) is not int or cursor < 0:
        return None
    for key in ("updated_at", "last_eval_at"):
        value = data.get(key, 0)
        if not is_unix_time(value) or value < 0:
            return None
    return ClimateState(
        valence=data["valence"],
        clinginess=data["clinginess"],
        reason=reason,
        cursor=cursor,
        updated_at=data.get("updated_at", 0),
        last_eval_at=data.get("last_eval_at", 0),
    )


def load_state(path: Path | str, params: ClimateParams | None = None,
               now: float = 0) -> ClimateState:
    """读 ``state.json``；缺失 / 损坏 / 字段非法 → ``initial_state(params, now)``，永不抛异常。"""
    climate = params if isinstance(params, ClimateParams) else ClimateParams()
    try:
        fallback = initial_state(climate, now)
    except Exception:
        fallback = ClimateState()

    try:
        path = Path(path)
    except Exception:
        logger.warning("mood_climate: invalid state.json path; using initial state")
        return fallback

    reason = _rejected(path)
    if reason is not None:
        logger.warning("mood_climate: refusing to read state file (%s); using initial state", reason)
        return fallback

    try:
        if path.is_symlink():
            raise OSError("linked state path")
        raw = path.read_bytes()
    except FileNotFoundError:
        return fallback
    except Exception:
        logger.warning("mood_climate: unreadable state.json; using initial state")
        return fallback

    if len(raw) > MAX_STATE_BYTES:
        logger.warning("mood_climate: state.json exceeds %d bytes; using initial state", MAX_STATE_BYTES)
        return fallback

    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        # 绝不记录解析细节：报错可能夹带文件正文。
        logger.warning("mood_climate: corrupted state.json; using initial state")
        return fallback

    state = _state_from_dict(data)
    if state is None:
        logger.warning("mood_climate: invalid state.json fields; using initial state")
        return fallback
    return state


def save_state(path: Path | str, state: ClimateState) -> bool:
    """原子写 ``state.json``；成功返回 ``True``，任何失败只记 1 条 WARNING 并返回 ``False``。"""
    try:
        path = Path(path)
    except Exception:
        logger.warning("mood_climate: invalid state.json path; state not saved")
        return False

    reason = _rejected(path)
    if reason is not None:
        logger.warning("mood_climate: refusing to write state file (%s); state not saved", reason)
        return False

    try:
        payload = _state_from_dict(asdict(state))
        if payload is None:
            logger.warning("mood_climate: refusing to persist an invalid state; state not saved")
            return False
        body = json.dumps(asdict(payload), ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        encoded = body.encode("utf-8")
    except Exception:
        logger.warning("mood_climate: could not serialize state; state not saved")
        return False

    if len(encoded) > MAX_STATE_BYTES:
        logger.warning("mood_climate: state payload exceeds %d bytes; state not saved", MAX_STATE_BYTES)
        return False

    temporary: Path | None = None
    try:
        if path.is_symlink():
            raise OSError("linked state path")
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, prefix=".state-", suffix=".json",
                                         delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    except Exception:
        logger.warning("mood_climate: could not write state.json; state not saved")
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except Exception:
                pass
    return True
