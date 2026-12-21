"""``life_calendar`` 日历文案与载荷纯规则层（Stage 2 · 纯函数业务层）。

职责边界（严格）：

- **纯规则、零 LLM**：日期属性、节假日 / 调休、假期节点、农历、临近与当天个人重大事件全部由
  ``almanac`` / ``events`` 的确定性结果驱动，**绝不调用任何模型**；
- **零 IO、零日志、零网络、零时钟**：本模块只做「已算好的客观日历数据 → 文案 / 载荷」，
  不读文件、不写文件、不打日志、不发起网络、不读系统时间（时效基准一律由入参 ``now`` 提供）；
- **不进静态头部**：本模块产出的任何事实与文本都只允许经动态区尾部注入，
  **绝不进入** ``system_instruction``；
- **无锚点不发言（No-Anchor, No-Speak）**：没有有效客观日历数据即返回空字符串 / 空元组 / 空载荷，
  绝不凭想象补一句「今天好像快放假了」；
- **普通日彻底隐身**：普通工作日且无假期节点、无传统大节、无临近 / 当天个人重大事件时，
  :func:`passive_block` 必须返回空串；
- **零虚构编造**：文本只陈述客观日期属性与清单里真实存在的事件，不含第二人称心理描写、
  不含舞台动作、不含情绪借口、不编造任何线下经历；
- **绝不抛异常**：所有公开函数对 ``None``、字段缺失、类型错乱的输入一律降级为空结果
  （空字符串 / 空元组 / 空 dict），由上层据此保持沉默；
- **零依赖**：只用标准库，不 import ``app``、不 import 兄弟 mod、不起任何后台执行体；
  本模块也**不 import** 同包的 ``almanac`` / ``events``（入参一律鸭子类型），
  只依赖「字典 / 映射式日期描述」与「带 ``event`` / ``days_until`` 的落点对象」。

术语口径：

- ``MajorAnchor``：一条已判定的重大日锚点（类型 + 同类长冷却标签 + 中文客观事实短句）；
- ``major_kinds``：今天命中了哪些重大类型（生日 / 纪念日 / 大节 / major 事件）；
- ``passive_block``：被动背景动态块（客观事实行 + 护栏），普通日返回空串；
- ``on_demand_block``：按需日历回答块（今日属性 + 近期安排 + 忽略口径）；
- ``date_line``：今日日期属性的单行客观摘要（``/cal status`` 与只读状态暴露可复用）；
- ``spark_payload``：标准 ``spark_signal`` 外部引信载荷（纯 JSON 值）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date as _date
from math import isfinite

__all__ = [
    "COOLDOWN_LABEL_PREFIX",
    "DEFAULT_SPARK_TTL_SECONDS",
    "FACT_MAX_CHARS",
    "KIND_ANNIVERSARY",
    "KIND_BIRTHDAY",
    "KIND_FESTIVAL",
    "KIND_MAJOR_EVENT",
    "KINDS",
    "LABEL_MAX_CHARS",
    "MAJOR_FESTIVALS",
    "ON_DEMAND_GUARD",
    "PASSIVE_GUARD",
    "SIGNAL_NAME",
    "SOURCE_NAME",
    "MajorAnchor",
    "cooldown_label_for",
    "date_line",
    "major_anchors",
    "major_kinds",
    "on_demand_block",
    "passive_block",
    "spark_payload",
]

#: 重大日类型全集（稳定标识，同时用作同类冷却标签后缀）。
KIND_BIRTHDAY = "birthday"
KIND_ANNIVERSARY = "anniversary"
KIND_FESTIVAL = "festival"
KIND_MAJOR_EVENT = "major_event"

KINDS: tuple[str, ...] = (
    KIND_FESTIVAL,
    KIND_BIRTHDAY,
    KIND_ANNIVERSARY,
    KIND_MAJOR_EVENT,
)

#: 冷却标签前缀（同类重大日共用同一标签，供长冷却去重）。
COOLDOWN_LABEL_PREFIX = "life_calendar:"

#: 冷却标签长度上限（与运行态落盘层的标签上限保持一致）。
LABEL_MAX_CHARS = 40

#: 客观事实短句长度上限（字符）。
FACT_MAX_CHARS = 80

#: 载荷来源标识与信号名。
SOURCE_NAME = "life_calendar"
SIGNAL_NAME = "spark_signal"

#: 引信默认时效窗口（秒）：重大日事实只在当天有意义。
DEFAULT_SPARK_TTL_SECONDS = 12 * 3600

#: 按需回答块必须携带的忽略口径（逐字固定）。
ON_DEMAND_GUARD = "仅在话题相关时自然参考，无关忽略"

#: 被动背景块护栏（逐字固定，禁线下经历 / 禁每轮提及）。
PASSIVE_GUARD = (
    "护栏：仅在自然顺嘴时可参考；不得编造自身过节、庆祝等线下经历；"
    "不得每轮主动提及；与当前话题无关时直接忽略。"
)

#: 视为「大节」的节日名（法定节假日名与 ``almanac`` 传统节日名共用同一命名空间）。
MAJOR_FESTIVALS: frozenset[str] = frozenset({
    "春节",
    "除夕",
    "元宵节",
    "端午节",
    "中秋节",
    "冬至",
    "跨年",
    "元旦",
    "国庆节",
})

#: 事件名称里出现即判为生日 / 纪念日的关键词。
_BIRTHDAY_HINTS: tuple[str, ...] = ("生日", "生辰", "寿辰")
_ANNIVERSARY_HINTS: tuple[str, ...] = ("纪念日", "周年", "纪念")

#: 假期节点标签 → 客观事实短句（只陈述节点本身，不含任何情绪）。
_NODE_FACTS: dict[str, str] = {
    "holiday_eve": "今日为放假前夕（明日进入假期）",
    "holiday_first_day": "今日为假期首日",
    "holiday_last_day": "今日为假期最后一天",
    "holiday_middle": "今日处于连休中",
}

#: 被动 / 按需块最多展示的事件条数默认值（运行态可用 params 覆盖）。
DEFAULT_MAX_EVENTS = 3

#: 按需块默认向前扫描天数（运行态可用 params 覆盖）。
DEFAULT_HORIZON_DAYS = 14


# --------------------------------------------------------------------------- 原子工具


def _text(value: object) -> str:
    if type(value) is str:
        return value
    if value is None:
        return ""
    try:
        return str(value)
    except Exception:
        return ""


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit]


def _label(value: object) -> str:
    """冷却标签：只保留可打印字符并裁到长度上限。"""
    return _clip("".join(char for char in _text(value) if char.isprintable()), LABEL_MAX_CHARS)


def _number(value: object) -> float | None:
    """有限数值；``bool`` / 字符串 / ``None`` / ``nan`` / ``inf`` 一律 ``None``。"""
    if type(value) in (int, float) and isfinite(value):
        return float(value)
    return None


def _int(value: object) -> int | None:
    if type(value) is int:
        return value
    return None


def _field(source: object, name: str) -> object:
    """鸭子类型取值：先按下标（映射 / ``DateDescription``），再按属性；永不抛异常。"""
    if source is None:
        return None
    try:
        return source[name]  # type: ignore[index]
    except Exception:
        pass
    try:
        return getattr(source, name, None)
    except Exception:
        return None


def _iso(value: object) -> str:
    if isinstance(value, _date):
        return value.isoformat()
    text = _text(value).strip()
    return text if len(text) == 10 else ""


def _clean(value: object, limit: int = 40) -> str:
    """展示用短文本：去首尾空白、裁长度。"""
    return _clip(_text(value).strip(), limit)


def cooldown_label_for(kind: object) -> str:
    """同类重大日冷却标签（稳定可复用、长度远小于上限）。"""
    return _label(f"{COOLDOWN_LABEL_PREFIX}{_text(kind)}")


# --------------------------------------------------------------------------- 数据结构


@dataclass(frozen=True, slots=True)
class MajorAnchor:
    """一条已判定的重大日锚点。

    - ``kind``：重大类型（见 :data:`KINDS`）；
    - ``cooldown_label``：同类长冷却标签（≤ 40 字符、可打印、稳定可复用）；
    - ``fact``：中文客观事实短句（只陈述客观日期与清单事实，长度上限 :data:`FACT_MAX_CHARS`）。
    """

    kind: str
    cooldown_label: str
    fact: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", _text(self.kind))
        object.__setattr__(self, "cooldown_label", _label(self.cooldown_label))
        object.__setattr__(self, "fact", _clip(_text(self.fact), FACT_MAX_CHARS))


# --------------------------------------------------------------------------- 日期描述归一


def _desc_parts(desc: object) -> dict | None:
    """把日期描述（``DateDescription`` / dict / 任意带同名属性的对象）归一为纯字典。

    缺 ``date`` 或 ``day_kind`` 一律返回 ``None``（上层据此保持沉默）。
    """
    if desc is None:
        return None
    date_text = _iso(_field(desc, "date"))
    kind = _clean(_field(desc, "day_kind"), 32)
    if not date_text or not kind:
        return None

    raw_nodes = _field(desc, "holiday_nodes")
    nodes: list[str] = []
    if isinstance(raw_nodes, (list, tuple, set, frozenset)):
        for item in raw_nodes:
            node = _clean(item, 32)
            if node:
                nodes.append(node)

    lunar_text = _clean(_field(desc, "lunar_text"), 24)
    return {
        "date": date_text,
        "weekday_name": _clean(_field(desc, "weekday_name"), 8),
        "day_kind": kind,
        "holiday_name": _clean(_field(desc, "holiday_name"), 24),
        "festival": _clean(_field(desc, "festival"), 24),
        "holiday_nodes": tuple(nodes),
        "lunar_text": lunar_text,
    }


def _day_kind_text(parts: dict) -> str:
    kind = parts["day_kind"]
    if kind == "holiday":
        name = parts["holiday_name"]
        return f"法定节假日·{name}" if name else "法定节假日"
    if kind == "makeup_workday":
        return "调休补班日（按工作日作息）"
    if kind == "weekend":
        return "周末休息日"
    return "工作日"


def _date_line(parts: dict, *, include_festival: bool = True) -> str:
    """日期属性单行摘要；``include_festival=False`` 供已单独输出节日行的块去重。"""
    head = f"{parts['date']}"
    if parts["weekday_name"]:
        head += f" {parts['weekday_name']}"
    line = f"{head}，{_day_kind_text(parts)}"
    if parts["lunar_text"]:
        line += f"，农历{parts['lunar_text']}"
    festival = parts["festival"]
    if include_festival and festival and festival != parts["holiday_name"]:
        line += f"，{festival}"
    return line


def date_line(desc: object) -> str:
    """今日日期属性的单行客观摘要；无有效描述即空字符串。

    末尾带 ``almanac`` 真实算出的传统节日名（与法定节假日名重复时不重复拼）。
    """
    try:
        parts = _desc_parts(desc)
    except Exception:
        return ""
    if parts is None:
        return ""
    return _date_line(parts)


# --------------------------------------------------------------------------- 事件落点归一


def _occurrences(occurrences: object) -> tuple[dict, ...]:
    """把事件落点集合归一为纯字典列表；非法元素静默跳过。"""
    if occurrences is None:
        return ()
    if isinstance(occurrences, (str, bytes, dict)):
        return ()
    try:
        items = list(occurrences)  # type: ignore[arg-type]
    except Exception:
        return ()

    result: list[dict] = []
    for item in items:
        if item is None:
            continue
        event = _field(item, "event")
        if event is None:
            continue
        name = _clean(_field(event, "name"), 40)
        if not name:
            continue
        days_until = _int(_field(item, "days_until"))
        if days_until is None:
            continue
        ongoing = _field(item, "ongoing") is True
        start = _iso(_field(item, "start")) or _iso(_field(event, "date"))
        end = _iso(_field(item, "end")) or _iso(_field(event, "end_date")) or start
        result.append({
            "id": _clean(_field(event, "id"), 64),
            "name": name,
            "major": _field(event, "major") is True,
            "days_until": days_until,
            "ongoing": ongoing,
            "start": start,
            "end": end,
        })
    return tuple(result)


def _event_line(item: dict) -> str:
    name = item["name"]
    if item["ongoing"]:
        if item["end"] and item["end"] != item["start"]:
            return f"「{name}」进行中（{item['start']} 至 {item['end']}）"
        return f"今日：{name}"
    if item["days_until"] <= 0:
        return f"今日：{name}"
    return f"距「{name}」还有 {item['days_until']} 天（{item['start']}）"


def _event_fact(item: dict) -> str:
    """引信用的客观事实短句（比展示行更短）。"""
    name = item["name"]
    if item["ongoing"]:
        return f"用户记录的重要日子「{name}」正在进行中"
    return f"今天是用户记录的重要日子「{name}」"


def _event_kind(item: dict) -> str:
    name = item["name"]
    if any(hint in name for hint in _BIRTHDAY_HINTS):
        return KIND_BIRTHDAY
    if any(hint in name for hint in _ANNIVERSARY_HINTS):
        return KIND_ANNIVERSARY
    return KIND_MAJOR_EVENT


# --------------------------------------------------------------------------- 重大日判定


def _festival_anchor(parts: dict) -> MajorAnchor | None:
    for name in (parts["festival"], parts["holiday_name"]):
        if name and name in MAJOR_FESTIVALS:
            return MajorAnchor(KIND_FESTIVAL, cooldown_label_for(KIND_FESTIVAL), f"今天是{name}")
    return None


def _anchors(parts: dict, items: tuple[dict, ...]) -> tuple[MajorAnchor, ...]:
    found: list[MajorAnchor] = []
    festival = _festival_anchor(parts)
    if festival is not None:
        found.append(festival)
    for item in items:
        # 只有当天 / 进行中的落点才算「重大日到来」；临近预热由被动块承担，不发引信。
        if item["days_until"] > 0 and not item["ongoing"]:
            continue
        kind = _event_kind(item)
        if kind == KIND_MAJOR_EVENT and not item["major"]:
            continue  # 非重大事件不投递引信
        fact = _event_fact(item)
        if not fact:
            continue
        found.append(MajorAnchor(kind, cooldown_label_for(kind), fact))
    return tuple(found)


def major_anchors(desc: object, occurrences: object = ()) -> tuple[MajorAnchor, ...]:
    """今天命中的重大日锚点（大节在前，个人事件按传入顺序）；无有效数据即空元组。"""
    try:
        parts = _desc_parts(desc)
        if parts is None:
            return ()
        return _anchors(parts, _occurrences(occurrences))
    except Exception:
        return ()


def major_kinds(desc: object, occurrences: object = ()) -> tuple[str, ...]:
    """今天命中了哪些重大类型（生日 / 纪念日 / 大节 / major 事件），按 :data:`KINDS` 稳定去重。"""
    kinds = {anchor.kind for anchor in major_anchors(desc, occurrences)}
    return tuple(kind for kind in KINDS if kind in kinds)


# --------------------------------------------------------------------------- 文本构造


def _passive_lines(parts: dict, items: tuple[dict, ...]) -> list[str]:
    lines: list[str] = []
    if parts["day_kind"] == "holiday":
        name = parts["holiday_name"]
        lines.append(f"今日为法定节假日：{name}" if name else "今日为法定节假日")
    elif parts["day_kind"] == "makeup_workday":
        lines.append("今日为调休补班日（按工作日作息）")
    for node in parts["holiday_nodes"]:
        fact = _NODE_FACTS.get(node)
        if fact:
            lines.append(fact)
    festival = parts["festival"]
    if festival and festival != parts["holiday_name"]:
        lines.append(f"今日为{festival}")
    for item in items:
        lines.append(_event_line(item))
    return lines


def passive_block(desc: object, occurrences: object = ()) -> str:
    """被动背景动态块：客观事实行 + 护栏。

    **普通工作日且无假期节点、无传统大节、无临近 / 当天个人重大事件时必须返回空串**
    （普通周末同样保持沉默，避免每轮打卡式注入）。
    """
    try:
        parts = _desc_parts(desc)
        if parts is None:
            return ""
        items = _occurrences(occurrences)
        lines = _passive_lines(parts, items)
        if not lines:
            return ""
        # 被动块自带独立的「今日为{festival}」行，头部摘要不再重复拼节日名。
        header = _date_line(parts, include_festival=False)
        return "\n".join([f"客观日历背景：{header}", *lines, PASSIVE_GUARD])
    except Exception:
        return ""


def on_demand_block(
    desc: object,
    occurrences: object = (),
    *,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
    max_events: int = DEFAULT_MAX_EVENTS,
) -> str:
    """按需日历回答块（今日属性 + 窗口内近期安排 + 忽略口径）；无有效描述即空字符串。

    ``occurrences`` 由运行态用 ``events.upcoming_occurrences`` 算好传入；本函数只负责筛选与排序，
    不做任何日期计算。
    """
    try:
        parts = _desc_parts(desc)
        if parts is None:
            return ""
        limit = _int(max_events)
        limit = DEFAULT_MAX_EVENTS if limit is None or limit < 1 else limit
        horizon = _int(horizon_days)
        horizon = DEFAULT_HORIZON_DAYS if horizon is None or horizon < 0 else horizon

        items = [
            item for item in _occurrences(occurrences)
            if item["days_until"] <= horizon or item["ongoing"]
        ]
        items.sort(key=lambda item: (item["days_until"], item["start"], item["id"]))
        shown = items[:limit]

        lines = [
            "客观日历信息（仅本轮临时参考，不沉淀进长期历史）：",
            _date_line(parts, include_festival=False),
        ]
        if parts["holiday_nodes"]:
            node_facts = [_NODE_FACTS[node] for node in parts["holiday_nodes"] if node in _NODE_FACTS]
            if node_facts:
                lines.append("假期节点：" + "；".join(node_facts))
        festival = parts["festival"]
        if festival and festival != parts["holiday_name"]:
            lines.append(f"今日为{festival}")
        if shown:
            lines.append("近期安排：")
            lines.extend(_event_line(item) for item in shown)
        else:
            lines.append(f"未来 {horizon} 天内清单中暂无个人重大事件")
        lines.append(f"护栏：{ON_DEMAND_GUARD}；不得编造线下经历或未记录的事件。")
        lines.append("本 Mod 不提供节气判定，节气请勿据本块推断")
        return "\n".join(lines)
    except Exception:
        return ""


# --------------------------------------------------------------------------- 引信载荷


def _anchor_fact(anchor: object) -> str:
    if not isinstance(anchor, MajorAnchor):
        return ""
    return anchor.fact.strip()


def spark_payload(anchor: object, *, now: float | None = None) -> dict:
    """标准 ``spark_signal`` 外部引信载荷（**纯 JSON 值**）。

    无有效锚点即返回空 dict（No-Anchor, No-Speak）；是否真正开口由下游总闸门裁决，
    本模块不携带任何「必须发言」的要求。
    """
    fact = _anchor_fact(anchor)
    if not fact or not isinstance(anchor, MajorAnchor):
        return {}
    stamp = _number(now)
    ttl = DEFAULT_SPARK_TTL_SECONDS
    return {
        "signal": SIGNAL_NAME,
        "source": SOURCE_NAME,
        "kind": anchor.kind,
        "fact": fact,
        "cooldown_label": anchor.cooldown_label,
        "ttl_seconds": ttl,
        "generated_at": stamp,
        "expires_at": None if stamp is None else stamp + ttl,
        "timeliness": f"客观日历事实，约 {ttl // 3600} 小时内有效，过期即作废",
    }
