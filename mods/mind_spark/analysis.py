"""短期挂念的纯规则预检、后台任务契约与回响核销；不调用模型或宿主队列。"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Mapping

from .params import DEFAULTS, Params
from .state import OpenLoop, SparkState
from .vocab import INTERRUPTION, NEAR_TIME, PLAN, RULE_IDS

_FIELDS = {
    'msg_id': {'type': 'integer'},
    'evidence': {'type': 'string', 'maxLength': 200},
    'topic': {'type': 'string', 'maxLength': 32},
    'delay_minutes': {'type': 'integer'},
}
EXTRACT_TASK_CARD = {
    'type': 'object', 'additionalProperties': False, 'required': ['loop'],
    'properties': {'loop': {'type': 'object', 'additionalProperties': False,
                            'required': list(_FIELDS), 'properties': _FIELDS}},
}
_UNREAL = ('如果', '假如', '假设', '要是', '比如说', '开玩笑', '逗你的', '说笑',
           '好想', '真想', '希望能', '有机会', '有朝一日', '哪天', '下周', '下个月',
           '明年', '后天', '提醒我', '不打算', '不准备', '不想去', '？', '?')
_DONE = re.compile(r'取消|不去了|不用去了|不聊了|作罢|改期|搞定|解决了|聊完|说完了|'
                   r'结束了|完成了|顺利通过|很顺利|挺顺利|过了面试|[考做忙讲开报试]完了|聊透了')
_BRIEF_DONE = re.compile(rf'(?:我|这事|那个|已经|刚|都|就|也|已)*(?:{_DONE.pattern})[了啦啊哦呢！。!~ ]*')
_FOLLOW_UP = ('怎么样', '顺利吗', '如何了', '结果呢', '接着聊', '继续聊')
_EVENT = ('要', '约', '得去', '准备', '打算', '计划', '有个', '有场', '出发', '去', '等结果',
          '开会', '汇报', '面试', '考试', '答辩', '复诊', '手术', '比赛', '演出', '见面', '出差', '交稿')


@dataclass(frozen=True, slots=True)
class Line:
    msg_id: int
    ts: float
    role: str
    text: str


@dataclass(frozen=True, slots=True)
class Batch:
    rows: tuple[Line, ...]
    candidates: tuple[int, ...]

    @property
    def end_id(self) -> int:
        return self.rows[-1].msg_id


def _lines(window) -> tuple[Line, ...]:
    rows = {}
    for row in window:
        get = row.get if isinstance(row, Mapping) else lambda key: getattr(row, key, None)
        mid, ts, role, text = (get(k) for k in ('msg_id', 'ts', 'role', 'text'))
        if (type(mid) is int and mid > 0 and type(ts) in (int, float) and math.isfinite(ts)
                and ts >= 0 and role in ('user', 'assistant') and isinstance(text, str)):
            rows.setdefault(mid, Line(mid, ts, role, text))
    return tuple(rows[k] for k in sorted(rows))


def _plausible(text: str) -> bool:
    if any(word in text for word in _UNREAL) or _DONE.search(text):
        return False
    return (any(word in text for word in PLAN + INTERRUPTION)
            or (any(word in text for word in NEAR_TIME) and any(word in text for word in _EVENT)))


def screen_window(window, rules, now: float, params: Params = DEFAULTS, *, cursor: int = 0,
                  force: bool = False) -> Batch | None:
    """None 表示再等。冷却后即使 candidates 为空也推进独立提取游标，不复用熔断游标。"""
    rows = tuple(r for r in _lines(window) if r.msg_id > cursor)
    if (not rows or rows[-1].role != 'assistant'
            or not any(r.role == 'user' and r.text.strip() for r in rows)
            or not any(r.role == 'assistant' and r.text.strip() for r in rows)):
        return None
    if not force and now - max(r.ts for r in rows) < params.conversation_cooldown_minutes * 60:
        return None
    hits = rules.scan_history([r.text for r in rows])
    candidates = tuple(
        r.msg_id for r, group in zip(rows, hits)
        if r.role == 'user' and r.ts <= now < r.ts + params.loop_ttl_hours * 3600
        and any(hit.rule_id in RULE_IDS and not hit.carried for hit in group)
        and _plausible(r.text)
    )
    return Batch(rows, candidates)


def build_extract_prompt(batch: Batch | None, params: Params = DEFAULTS) -> str | None:
    if not batch or not batch.candidates:
        return None
    history = [[r.msg_id, datetime.fromtimestamp(r.ts).isoformat(), r.role, r.text] for r in batch.rows]
    return (
        '只分析以下双边记录，不代写消息。默认输出 {"loop":{"msg_id":0,"evidence":"",'
        '"topic":"","delay_minutes":0}}。最多一条真实未决的近期事项或临时中断的话题。'
        '排除闲聊、玩笑、假设、泛愿、托付提醒、助手推断、已追问、已解决或取消的事。'
        f'只从用户候选 {batch.candidates} 取 msg_id；evidence 逐字摘录含线索的原话，'
        'topic 是原话内可供后续核销的具体事项短语（至少两字），不可只取时间。'
        f'delay_minutes 为从原话时间到适宜事后回访的正整数分钟，须在 {params.loop_ttl_hours} 小时内。'
        '时间或证据不明则默认无。记录 [编号,本地时间,角色,原文]：\n'
        + json.dumps(history, ensure_ascii=False)
    )


def _closed(loop: OpenLoop, rows: tuple[Line, ...]) -> bool:
    # 将证据行号与原话中的主题保存在 key，窗口滑出原话后仍能分清先后。
    parts = loop.key.split(':', 2)
    if len(parts) != 3 or parts[0] != 'loop' or not parts[1].isdigit():
        return False
    source, topic = int(parts[1]), parts[2]
    interrupted = any(w in loop.evidence for w in INTERRUPTION)
    related = True
    for r in rows:
        if r.msg_id <= source:
            continue
        mentions = topic in r.text
        if r.role == 'assistant':
            if (mentions or interrupted) and any(q in r.text for q in _FOLLOW_UP):
                return True
            related = related or mentions
        else:
            if interrupted and any(w in r.text for w in ('回来了', '接着聊', '继续说')):
                return True
            if (mentions and _DONE.search(r.text)) or (related and _BRIEF_DONE.fullmatch(r.text)):
                return True
            related = mentions
    return False


def parse_extract_result(result, batch: Batch, now: float, params: Params = DEFAULTS) -> OpenLoop | None:
    item = result.get('loop') if isinstance(result, Mapping) else None
    if not isinstance(item, Mapping) or item.keys() != _FIELDS.keys():
        return None
    mid, evidence, topic, delay = (item[k] for k in _FIELDS)
    if (type(mid) is not int or mid not in batch.candidates or type(delay) is not int
            or not 0 < delay < params.loop_ttl_hours * 60 or not isinstance(evidence, str)
            or len(evidence) > 200 or not isinstance(topic, str) or not 2 <= len(topic.strip()) <= 32
            or topic not in evidence or topic in NEAR_TIME or not _plausible(evidence)):
        return None
    row = next((r for r in batch.rows if r.msg_id == mid and r.role == 'user'), None)
    if not row or evidence not in row.text or not _plausible(row.text):
        return None
    expires = row.ts + params.loop_ttl_hours * 3600
    if not row.ts <= now < expires:
        return None
    loop = OpenLoop(f'loop:{mid}:{topic}', evidence, row.ts + delay * 60, expires)
    return None if _closed(loop, batch.rows) else loop


def _prune(state: SparkState, now: float, params: Params) -> None:
    state.prune(now, loop_limit=params.loop_limit, max_rolls=params.note_max_attempts)


def remember_loop(state: SparkState, loop: OpenLoop, now: float, params: Params = DEFAULTS) -> bool:
    """证据去重标记保留到首次到期，避免核销或容量淘汰后旧任务重新入池。"""
    _prune(state, now, params)
    tag = 'loop_seen:' + hashlib.sha256(loop.evidence.encode()).hexdigest()
    if (now >= loop.expires_at or tag in state.cooldowns
            or any(old.key == loop.key or old.evidence == loop.evidence for old in state.open_loops)):
        return False
    state.cooldowns[tag] = loop.expires_at
    state.open_loops.append(loop)
    _prune(state, now, params)
    return True


def due_loops(state: SparkState, window, now: float, params: Params = DEFAULTS, *,
              consume: bool = False) -> tuple[OpenLoop, ...]:
    """复核最新窗口并核销；通过门禁后用 consume=True 领取一次，查看时不消耗。"""
    _prune(state, now, params)
    rows = _lines(window)
    if not rows:
        return ()
    state.open_loops = [loop for loop in state.open_loops if not _closed(loop, rows)]
    due = tuple(loop for loop in state.open_loops if loop.due(now))
    if consume and due:
        state.open_loops.remove(due[0])
        return due[:1]
    return due
