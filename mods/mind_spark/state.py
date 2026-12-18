"""思绪持久化。时间均为 Unix 秒；调用方串行 load → 更新 → save。"""
from __future__ import annotations

import json
import logging
import math
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

_log = logging.getLogger(__name__)


def _time(value: float) -> bool:
    return type(value) in (float, int) and math.isfinite(value) and value >= 0


def _text(value: str) -> bool:
    return isinstance(value, str) and bool(value.strip())


@dataclass(frozen=True, slots=True)
class OpenLoop:
    key: str
    evidence: str  # 用户原话，由提取方对照真实消息核验
    due_at: float
    expires_at: float

    def __post_init__(self) -> None:
        if not _text(self.key) or not _text(self.evidence):
            raise ValueError('挂念缺少标识或原话证据')
        if not (_time(self.due_at) and _time(self.expires_at) and self.due_at < self.expires_at):
            raise ValueError('挂念回响窗口无效')

    def due(self, now: float) -> bool:
        return self.due_at <= now < self.expires_at


@dataclass(frozen=True, slots=True)
class Note:
    key: str
    summary: str  # 只留事实摘要，不存待发文案
    expires_at: float
    rolls: int = 0

    def __post_init__(self) -> None:
        if not _text(self.key) or not _text(self.summary) or len(self.summary) > 160:
            raise ValueError('笔记须有标识和不超过 160 字的摘要')
        if not _time(self.expires_at) or type(self.rolls) is not int or self.rolls < 0:
            raise ValueError('笔记有效期或滚动次数无效')


@dataclass(slots=True)
class SparkState:
    awaiting_reply: bool = False
    last_proactive_at: float | None = None
    last_replied: bool = False
    outcome_settled: bool = False
    last_user_msg_id: int = 0
    cooldowns: dict[str, float] = field(default_factory=dict)  # 标签 → 截止时间
    open_loops: list[OpenLoop] = field(default_factory=list)
    notes: list[Note] = field(default_factory=list)

    def validate(self) -> None:
        if any(type(v) is not bool for v in (self.awaiting_reply, self.last_replied, self.outcome_settled)):
            raise ValueError('熔断或结算状态无效')
        if self.last_proactive_at is not None and not _time(self.last_proactive_at):
            raise ValueError('上次主动时间无效')
        if type(self.last_user_msg_id) is not int or self.last_user_msg_id < 0:
            raise ValueError('用户消息游标无效')
        if not isinstance(self.cooldowns, dict) or not all(
            _text(k) and _time(v) for k, v in self.cooldowns.items()
        ):
            raise ValueError('冷却表无效')

    def mark_sent(self, now: float) -> None:
        """仅在宿主确认成功后调用。"""
        self.last_proactive_at = now
        self.awaiting_reply = True
        self.last_replied = self.outcome_settled = False

    def observe_user(self, msg_id: int) -> bool:
        """仅传真实用户行；返回是否解锁，不重置已结算的超时结果。"""
        if msg_id <= self.last_user_msg_id:
            return False
        self.last_user_msg_id = msg_id
        if not self.awaiting_reply:
            return False
        self.awaiting_reply = False
        self.last_replied = True
        return True

    def roll_notes(self, now: float, *, max_rolls: int = 3) -> None:
        """只在一次实际评估后滚动，查看状态和重启不消耗次数。"""
        self.notes = [replace(n, rolls=n.rolls + 1) for n in self.notes
                      if now < n.expires_at and n.rolls + 1 < max_rolls]

    def prune(self, now: float, *, loop_limit: int = 5, note_limit: int = 5,
              max_rolls: int = 3) -> None:
        """同键保留首次记录，重复输入不续期；超量淘汰最早加入的条目。"""
        self.cooldowns = {k: end for k, end in self.cooldowns.items() if end > now}
        loops = {}
        for loop in self.open_loops:
            if loop.expires_at > now:
                loops.setdefault(loop.key, loop)
        notes = {}
        for note in self.notes:
            if note.expires_at > now and note.rolls < max_rolls:
                notes.setdefault(note.key, note)
        self.open_loops = list(loops.values())[-loop_limit:] if loop_limit > 0 else []
        self.notes = list(notes.values())[-note_limit:] if note_limit > 0 else []


class SparkStore:
    """缺文件视为首次运行；损坏或写失败记录并抛出，不能以空状态绕过熔断。"""

    def __init__(self, data_dir: Path, *, loop_limit: int = 5, note_limit: int = 5,
                 max_rolls: int = 3):
        self.data_dir = Path(data_dir)
        self.limits = dict(loop_limit=loop_limit, note_limit=note_limit, max_rolls=max_rolls)

    def _read(self, name: str, default):
        try:
            return json.loads((self.data_dir / name).read_text(encoding='utf-8'))
        except FileNotFoundError:
            return default

    def load(self, now: float) -> SparkState:
        try:
            raw = self._read('state.json', {'awaiting_reply': False})
            if not isinstance(raw, dict) or 'awaiting_reply' not in raw:
                raise ValueError('缺少熔断状态')
            loops = self._read('open_loops.json', [])
            notes = self._read('notes.json', [])
            if not isinstance(loops, list) or not isinstance(notes, list):
                raise ValueError('挂念和笔记应为列表')
            state = SparkState(**raw, open_loops=[OpenLoop(**item) for item in loops],
                               notes=[Note(**item) for item in notes])
            state.validate()
            state.prune(now, **self.limits)
            return state
        except (OSError, ValueError, TypeError, OverflowError):
            _log.exception('读取 mind_spark 状态失败：%s', self.data_dir)
            raise

    def save(self, state: SparkState, now: float) -> None:
        try:
            state.validate()
            state.prune(now, **self.limits)
            raw = asdict(state)
            loops, notes = raw.pop('open_loops'), raw.pop('notes')
            self.data_dir.mkdir(parents=True, exist_ok=True)
            for name, value in (('state.json', raw), ('open_loops.json', loops), ('notes.json', notes)):
                path = self.data_dir / name
                temp = path.with_suffix('.tmp')
                temp.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False), encoding='utf-8')
                temp.replace(path)
        except (OSError, ValueError, TypeError, OverflowError):
            _log.exception('保存 mind_spark 状态失败：%s', self.data_dir)
            raise
