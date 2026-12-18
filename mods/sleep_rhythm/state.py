"""``sleep_rhythm`` 的运行态持久化（``modsdata/sleep_rhythm/state.json``）。

保存内容（与 DESIGN.md §2.1 / §5 的 L0 快照口径一致）：

- 当前作息四态与进入该状态的时间；
- 本周期**已采样**的计划入睡 / 计划起床时间与基准类型（工作日 / 休息日；重启后原样沿用，不重抽）；
- 昨晚晚睡偏移（客观分钟数）与本周期已生效的熬夜补偿分钟数；
- 离线积压水位；
- 手动唤醒宽限的绝对截止时间（epoch 秒，重启不续期）；
- 上次采样周期标识（``cycle_id``）。

硬口径：

- **模块级零 IO**：只有 :func:`load_state` / :func:`save_state` 碰磁盘。
- **只写 ``.json``**（原子写：临时文件 + ``os.replace``），严禁裸 sqlite / WAL 侧车文件。
- **永不抛异常**：坏文件 / 非法值一律降级为安全默认，**不伪造历史**（未采样即
  ``cycle_id=""``、计划时间为 ``0.0``），且**读取路径绝不覆盖已损坏的原文件**。
- 日志只记字段名与异常类型名，**绝不记录文件内容**。
- 不 import ``app`` 或其它 mod，不起任何后台执行体，不发起网络或模型调用。
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import asdict, dataclass, replace
from math import isfinite
from pathlib import Path

logger = logging.getLogger(__name__)

STATE_FILE_NAME = "state.json"

#: 作息四态（顺序即流转顺序的参考，判定逻辑在运行态层）。
STATES: tuple[str, ...] = ("AWAKE", "WINDING_DOWN", "SLEEPING", "WAKING_UP")

#: ``cycle_id`` 允许的最大长度（形如 ``2026-12-14``，留足余量）。
_MAX_CYCLE_ID_CHARS = 32

#: 晚睡偏移 / 积压水位的合法上限（防被写成天文数字）。
_MAX_LATE_MINUTES = 1440
_MAX_PENDING = 100000


@dataclass(frozen=True, slots=True)
class State:
    """一次持久化快照；``0.0`` / ``""`` 一律表示「未知 / 尚未发生」，绝不当作真实历史。"""

    state: str = "AWAKE"
    state_since: float = 0.0
    cycle_id: str = ""
    planned_bedtime: float = 0.0
    planned_wake: float = 0.0
    last_night_late_minutes: int = 0
    compensation_minutes: int = 0
    rest_day: bool = False
    pending_count: int = 0
    sampled_at: float = 0.0
    manual_wake_until: float = 0.0

    @property
    def has_plan(self) -> bool:
        """本周期是否已采样过计划入睡 / 起床时间。"""
        return bool(self.cycle_id) and self.planned_bedtime > 0 and self.planned_wake > 0


DEFAULT_STATE = State()


def _is_int(value: object) -> bool:
    return type(value) is int


def _epoch(value: object) -> float | None:
    """有限非负时间戳；``bool`` 显式排除。"""
    if type(value) not in (int, float) or not isfinite(value) or value < 0:
        return None
    return float(value)


def _safe_field_name(key: object) -> str:
    return key if type(key) is str else f"<{type(key).__name__} key>"


def coerce_state(raw: object, defaults: State = DEFAULT_STATE) -> State:
    """把磁盘读到的原始映射收敛成合法 :class:`State`；非法字段逐项回退默认并记 1 条脱敏 WARNING。"""
    if not isinstance(raw, dict):
        logger.warning("sleep_rhythm: state.json is not a mapping; using safe defaults")
        return defaults

    values: dict[str, object] = {}
    for key in sorted(raw.keys(), key=repr):
        if type(key) is not str or key not in _FIELD_NAMES:
            logger.warning("sleep_rhythm: ignoring unknown state.json field %s", _safe_field_name(key))
            continue
        value = raw[key]
        parsed = _PARSERS[key](value)
        if parsed is None:
            logger.warning("sleep_rhythm: invalid state.json field %s; expected %s; using default",
                           key, _EXPECTED[key])
            continue
        values[key] = parsed

    try:
        return replace(defaults, **values)
    except Exception:
        logger.warning("sleep_rhythm: inconsistent state.json fields; using safe defaults")
        return defaults


def _parse_state_name(value: object) -> str | None:
    if type(value) is not str:
        return None
    name = value.strip().upper()
    return name if name in STATES else None


def _parse_bool(value: object) -> bool | None:
    """只接受真正的 ``bool``（拒绝 ``0`` / ``1`` / 字符串冒充）。"""
    return value if type(value) is bool else None


def _parse_cycle_id(value: object) -> str | None:
    if type(value) is not str:
        return None
    text = value.strip()
    if not text or len(text) > _MAX_CYCLE_ID_CHARS or not all(char.isalnum() or char in "-_:" for char in text):
        return None
    return text


def _bounded_int(low: int, high: int):
    def parse(value: object) -> int | None:
        return value if _is_int(value) and low <= value <= high else None

    return parse


_PARSERS = {
    "state": _parse_state_name,
    "state_since": _epoch,
    "cycle_id": _parse_cycle_id,
    "planned_bedtime": _epoch,
    "planned_wake": _epoch,
    "last_night_late_minutes": _bounded_int(0, _MAX_LATE_MINUTES),
    "compensation_minutes": _bounded_int(0, _MAX_LATE_MINUTES),
    "rest_day": _parse_bool,
    "pending_count": _bounded_int(0, _MAX_PENDING),
    "sampled_at": _epoch,
    "manual_wake_until": _epoch,
}

_FIELD_NAMES = frozenset(_PARSERS)

_EXPECTED: dict[str, str] = {
    "state": "one of " + " / ".join(STATES),
    "state_since": "finite number >= 0 (epoch seconds)",
    "cycle_id": f"non-empty string of at most {_MAX_CYCLE_ID_CHARS} chars",
    "planned_bedtime": "finite number >= 0 (epoch seconds; 0 = not sampled)",
    "planned_wake": "finite number >= 0 (epoch seconds; 0 = not sampled)",
    "last_night_late_minutes": f"int in [0, {_MAX_LATE_MINUTES}]",
    "compensation_minutes": f"int in [0, {_MAX_LATE_MINUTES}]",
    "rest_day": "bool (true = 本周期按休息日基准采样)",
    "pending_count": f"int in [0, {_MAX_PENDING}]",
    "sampled_at": "finite number >= 0 (epoch seconds)",
    "manual_wake_until": "finite number >= 0 (epoch seconds; 0 = no grace)",
}


def adopt_plan(state: State, plan: object, sampled_at: float = 0.0) -> State:
    """把新采样计划落到状态上，并**清零昨晚晚睡偏移**（单次补偿，绝不跨周期滚雪球）。

    ``plan`` 只按属性读取（``cycle_id`` / ``planned_bedtime`` / ``planned_wake`` /
    ``compensation_minutes`` / ``rest_day``），因此不 import ``schedule``；取不到合法值时原样返回 ``state``。
    """
    cycle = getattr(plan, "cycle_id", "")
    bedtime = getattr(plan, "planned_bedtime", 0.0)
    wake = getattr(plan, "planned_wake", 0.0)
    stamp = _epoch(sampled_at)
    if (type(cycle) is not str or not cycle or _parse_cycle_id(cycle) is None
            or _epoch(bedtime) is None or _epoch(wake) is None or _epoch(wake) <= _epoch(bedtime)):
        logger.warning("sleep_rhythm: refusing to adopt an unusable plan; state left untouched")
        return state
    compensation = getattr(plan, "compensation_minutes", 0)
    if type(compensation) is not int or not (0 <= compensation <= _MAX_LATE_MINUTES):
        compensation = 0
    rest = getattr(plan, "rest_day", False)
    if type(rest) is not bool:
        rest = False
    try:
        return replace(state, cycle_id=cycle, planned_bedtime=float(bedtime), planned_wake=float(wake),
                       last_night_late_minutes=0, compensation_minutes=compensation,
                       rest_day=rest,
                       sampled_at=stamp if stamp is not None else 0.0)
    except Exception:
        logger.warning("sleep_rhythm: adopting plan failed; state left untouched")
        return state


def _is_linked(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def load_state(path: Path | str, defaults: State = DEFAULT_STATE) -> State:
    """读取 ``state.json``；**永不抛异常、永不写盘、永不记录文件内容**。

    - 缺失 → 返回安全默认（未激活的 ``AWAKE`` + 无历史），由运行态在首次变更时落盘。
    - 损坏 / 顶层非映射 → 安全默认 + 1 条 WARNING，**不覆盖已损坏的原文件**。
    - 单字段非法 → 该字段回退默认 + 1 条 WARNING，其余字段照常沿用。
    """
    try:
        path = Path(path)
    except Exception:
        logger.warning("sleep_rhythm: invalid state.json path; using safe defaults")
        return defaults

    try:
        for entry in (path, path.parent, path.parent.parent):
            if _is_linked(entry):
                raise OSError("linked state path")
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return defaults
    except Exception:
        # 绝不记录解析细节：JSON 报错可能夹带源文件正文。
        logger.warning("sleep_rhythm: unreadable or invalid state.json; using safe defaults")
        return defaults

    return coerce_state(raw, defaults)


def save_state(path: Path | str, state: State) -> bool:
    """原子写出 ``state.json``；成功返回 ``True``，任何失败只记 1 条脱敏 WARNING 并返回 ``False``。"""
    try:
        path = Path(path)
    except Exception:
        logger.warning("sleep_rhythm: invalid state.json path; nothing saved")
        return False
    if state is None:
        logger.warning("sleep_rhythm: refusing to save an empty state")
        return False

    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        body = json.dumps(asdict(state), ensure_ascii=False, sort_keys=True, indent=2)
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".state-", suffix=".json",
                                         encoding="utf-8", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(body + "\n")
        os.replace(temporary, path)
        temporary = None
        return True
    except Exception as exc:
        logger.warning("sleep_rhythm: could not save state.json (error=%s)", type(exc).__name__)
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except Exception:  # pragma: no cover - 清理失败不得影响主链路
                pass
