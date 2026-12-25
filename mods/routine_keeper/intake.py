"""``routine_keeper`` 托付受理引擎（Stage 3 · 确定性建卡 / 追问顺延 / 变更管理）。

职责（DESIGN.md §2.1）：

- **只在明确托付意图时提交一次高优先级解析**：无宿主规则命中且无在途追问 → 直接忽略，
  零模型调用、零写盘；命中才把解析任务交给**注入的宿主异步提交口**，本模块**绝不**在
  同步钩子里调模型、**绝不**阻塞等待 ``Future``。
- **时间必须确定且可复核**：模型给出的结构化时间先经 :mod:`schedule` 的确定性校验，再与
  **原文时间锚点**的确定性解析逐字段核对；模糊、冲突、过期或解析失败一律**不建卡**，
  持久化待澄清信息并给出可进动态区的真实反馈。
- **追问顺延**：待澄清记录保留原始托付与本地时间锚点；补充回答沿用该锚点解析相对日期。
- **变更管理**：修改 / 暂停 / 恢复 / 删除 / 完成全部走同一套确定性落地，周期习惯的关联词表
  合并后持久化，任何变更都通知规则刷新回调（供下一阶段热更新 CC-11 规则）。

边界：只依赖同包的 :mod:`analysis` / :mod:`schedule` / :mod:`state` / :mod:`vocab`；
不 import ``app``、不 import 兄弟 Mod、不起线程、不发起网络；外部世界（清单、时钟、异步提交、
后台 client 工厂、规则刷新）全部由调用方注入。
"""

from __future__ import annotations

import logging
import re
from _thread import RLock
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import analysis, schedule, vocab
from .state import PendingClarification, Reminder

logger = logging.getLogger(__name__)

# ───────────────────────────── 结果状态码 ─────────────────────────────

STATUS_IGNORED = "ignored"          # 无明确托付意图 / 模型判定非托付：不提交、不写盘
STATUS_QUEUED = "queued"            # 已提交高优先级解析（不阻塞，等 poll 回收）
STATUS_UNAVAILABLE = "unavailable"  # 队列或后台 client 不可用：未提交、未建卡
STATUS_CREATED = "created"
STATUS_UPDATED = "updated"
STATUS_PAUSED = "paused"
STATUS_RESUMED = "resumed"
STATUS_CANCELLED = "cancelled"
STATUS_COMPLETED = "completed"
STATUS_ASK = "ask"                  # 需追问：已持久化待澄清信息
STATUS_REJECTED = "rejected"        # 确定性入口拒绝（不写盘）
STATUS_FAILED = "failed"            # 常规故障已隔离（清单损坏 / 写入失败 / 解析回执异常）

#: 会直接视为“全新管理请求”的规则（不与在途追问合并）。
MANAGEMENT_RULE_IDS = frozenset({
    vocab.MODIFY_RULE_ID, vocab.PAUSE_RULE_ID, vocab.CANCEL_RULE_ID, vocab.COMPLETE_RULE_ID,
})

#: 追问文案（只陈述客观缺口，不编造经历、不写第二人称心理）。
QUESTION_UNPARSABLE = "没太看懂这个托付，能再说清楚一点吗？"
QUESTION_TIME_CONFLICT = "你说的时间和我记下的对不上，能确认一个具体时间吗？"
QUESTION_TARGET_MISSING = "要管理的是哪一条提醒？"
QUESTION_TARGET_AMBIGUOUS = "有不止一条提醒叫这个名，说一下要改哪一条？"

_REASON_QUESTIONS = {
    schedule.ASK_MISSING_TIME: "想让我几点提醒？给个具体钟点。",
    schedule.ASK_MISSING_ANCHOR: "想让我哪一天提醒？给个具体日期或星期。",
    schedule.ASK_AMBIGUOUS_TIME: "这个钟点有点模糊，是上午还是下午？",
    schedule.ASK_INVALID_TIME: "钟点没看明白，能给个 24 小时制的具体时间吗？",
    schedule.ASK_INVALID_DATE: "这个日期不存在，能再确认一下吗？",
    schedule.ASK_EXPIRED: "这个时间已经过去了，要改到什么时候？",
    schedule.ASK_WEEKDAY_PASSED: "这一天的这个钟点已经过了，要改到哪一天？",
    schedule.ASK_CONFLICT: "时间说法有点冲突，能只说一个具体时间吗？",
    schedule.ASK_UNKNOWN: "时间没看明白，能换个说法吗？",
    schedule.ASK_OUT_OF_RANGE: "这个间隔太远了，能给个 30 天内的具体时间吗？",
    schedule.ASK_INVALID_INPUT: QUESTION_UNPARSABLE,
}

#: 修改已有条目时，这些确定性原因必须追问（原文存在硬歧义 / 非法时间）；
#: 原文只是缺日期锚点（“改到晚上九点”）时沿用目标条目的既有锚点。
_STRICT_REASONS = frozenset({
    schedule.ASK_AMBIGUOUS_TIME, schedule.ASK_CONFLICT, schedule.ASK_INVALID_TIME,
    schedule.ASK_INVALID_DATE, schedule.ASK_EXPIRED, schedule.ASK_WEEKDAY_PASSED,
    schedule.ASK_OUT_OF_RANGE, schedule.ASK_UNKNOWN,
})

_ABSOLUTE_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\Z")
_CLOCK_RE = re.compile(r"\d{2}:\d{2}\Z")

_REPEAT_TO_KIND = {
    "once": schedule.KIND_ONCE,
    "daily": schedule.KIND_DAILY,
    "workday": schedule.KIND_WORKDAYS,
    "weekend": schedule.KIND_WEEKENDS,
    "weekly": schedule.KIND_WEEKLY,
}
_KIND_TO_REPEAT = {kind: repeat for repeat, kind in _REPEAT_TO_KIND.items()}
_WEEKDAY_LABELS = "一二三四五六日"
_SUBJECT_FILLER = re.compile(
    r"(?:请|麻烦|帮忙|帮我|给我|记得|按时|准时|到点|到时候|到时|一下|"
    r"提醒|通知|叫|喊|督促|监督|我|要|的|呀|啊|哦|了)")
_CONTINUE_ASKED_RE = re.compile(
    r"(?:不用暂停|不要暂停|别暂停|不暂停|别停|不要停|不用停|"
    r"继续提醒|继续督促|继续打卡|继续坚持|继续吧|接着提醒|"
    r"保留习惯|保留这个习惯|保留提醒|还要提醒|还想继续|恢复提醒|恢复习惯)"
)
_STOP_ASKED_RE = re.compile(
    r"(?:^|[^不别没])(?:暂停|先停|停掉|停一停|取消|删除|删掉|算了|放弃)"
)


def _normalize_subject(subject: object) -> str:
    """只折叠空白和标点；保留事项中的数字、否定词及所有有效文字。"""
    if not isinstance(subject, str):
        return ""
    return "".join(subject.casefold().split()).strip("，。！？、,.!?;；:：~～ ")


def _same_subject(left: object, right: object) -> bool:
    """同一事项采用规范化精确匹配或高度包含匹配，避免误并不同任务。"""
    a, b = _normalize_subject(left), _normalize_subject(right)
    if not a or not b:
        return False
    a = _SUBJECT_FILLER.sub("", a)
    b = _SUBJECT_FILLER.sub("", b)
    if not a or not b:
        return False
    if a == b:
        return True
    shorter, longer = sorted((a, b), key=len)
    return len(shorter) >= 3 and len(shorter) * 5 >= len(longer) * 3 and shorter in longer


_TIME_WORDS_FOR_SUBJECT = tuple(sorted(
    {word for word, _, _ in schedule._DAY_WORDS} | set(schedule._MERIDIEM_ALL),
    key=len,
    reverse=True,
))


def _strip_subject_time_words(text: str) -> str:
    stripped = text
    for word in _TIME_WORDS_FOR_SUBJECT:
        stripped = stripped.replace(word, "")
    return stripped or text


def _subject_in_original(subject: object, original: object) -> bool:
    """补答解析出的事项必须确实来自原托付，而非另一项新请求。"""
    raw_original = _split_supplement(original)[0] if isinstance(original, str) else original
    name = _SUBJECT_FILLER.sub("", _normalize_subject(subject))
    source = _SUBJECT_FILLER.sub("", _normalize_subject(raw_original))
    if not name or not source:
        return False
    if name in source or _same_subject(name, source):
        return True
    core_name = _strip_subject_time_words(name)
    core_source = _strip_subject_time_words(source)
    if core_name in core_source or _same_subject(core_name, core_source):
        return True
    return (
        len(core_source) >= 2
        and core_source in core_name
        and len(core_source) * 5 >= len(core_name) * 3
    )


def _same_schedule(item: object, spec: object) -> bool:
    repeat = _KIND_TO_REPEAT.get(getattr(spec, "kind", ""))
    if repeat is None or getattr(item, "repeat", "") != repeat or getattr(item, "time", "") != spec.clock_text:
        return False
    if repeat == "once":
        return spec.date is not None and getattr(item, "date", "") == spec.date.isoformat()
    if repeat == "weekly":
        return tuple(getattr(item, "weekdays", ())) == tuple(day - 1 for day in spec.weekdays)
    return True


# ───────────────────────────── 结果对象 ─────────────────────────────


@dataclass(frozen=True, slots=True)
class IntakeOutcome:
    """一次受理结果；``feedback`` 为空表示无需向动态区注入任何内容。"""

    status: str
    reminder: Reminder | None = None
    feedback: str = ""
    question: str = ""
    reason: str = ""
    pending: bool = False


@dataclass(frozen=True, slots=True)
class ParseRequest:
    """一次解析请求的上下文；``anchor`` 是解析相对日期所用的本地时间锚点。"""

    text: str
    original: str
    anchor: datetime
    rule_ids: tuple[str, ...] = ()
    followup: bool = False
    reminder_id: str | None = None
    question: str = ""


# ───────────────────────────── 纯函数工具 ─────────────────────────────


def reason_question(reason: str) -> str:
    """确定性原因码 → 追问文案（未知原因码回落到通用追问）。"""
    return _REASON_QUESTIONS.get(reason, QUESTION_UNPARSABLE)


def _recurrence_kind(recurrence: object) -> str | None:
    if not isinstance(recurrence, str):
        return None
    if recurrence == "once":
        return schedule.KIND_ONCE
    if recurrence == "daily":
        return schedule.KIND_DAILY
    if recurrence == "weekdays":
        return schedule.KIND_WORKDAYS
    if recurrence == "weekends":
        return schedule.KIND_WEEKENDS
    if recurrence.startswith("weekly:"):
        return schedule.KIND_WEEKLY if _weekly_index(recurrence) is not None else None
    return None


def _weekly_index(recurrence: object) -> int | None:
    """``weekly:N`` → N（0 为周一）；非法返回 ``None``。"""
    if not isinstance(recurrence, str) or not recurrence.startswith("weekly:"):
        return None
    try:
        index = int(recurrence.split(":", 1)[1])
    except ValueError:
        return None
    return index if 0 <= index <= 6 else None


def _need_ask(reason: str, detail: str = "") -> schedule.ParseResult:
    return schedule.ParseResult(ok=False, spec=None, reason=reason, detail=detail)


def _absolute_moment(value: object) -> tuple[datetime | None, str]:
    if not isinstance(value, str) or _ABSOLUTE_RE.fullmatch(value) is None:
        return None, schedule.ASK_INVALID_TIME
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S"), ""
    except ValueError:
        return None, schedule.ASK_INVALID_DATE


def _clock_moment(value: object) -> tuple[datetime | None, str]:
    if not isinstance(value, str) or _CLOCK_RE.fullmatch(value) is None:
        return None, schedule.ASK_INVALID_TIME
    try:
        return datetime.strptime(value, "%H:%M"), ""
    except ValueError:
        return None, schedule.ASK_INVALID_TIME


def spec_from_fields(time_rule: object, recurrence: object, *, now: object = None) -> schedule.ParseResult:
    """结构化字段 → :class:`schedule.TimeSpec`（确定性校验，非法一律需追问）。

    ``once`` 必须是本地绝对时间 ``YYYY-MM-DDTHH:MM:SS`` 且未过期；周期必须是 ``HH:MM``，
    ``weekly:N``（0 为周一）转成 ISO 星期集合。
    """
    kind = _recurrence_kind(recurrence)
    if kind is None:
        return _need_ask(schedule.ASK_MISSING_TIME, "unknown recurrence")
    if not isinstance(time_rule, str) or not time_rule:
        return _need_ask(schedule.ASK_MISSING_TIME, "missing time rule")
    if kind == schedule.KIND_ONCE:
        moment, reason = _absolute_moment(time_rule)
        if moment is None:
            return _need_ask(reason, "once needs a local absolute time")
        return schedule.build_spec(kind, now=now, hour=moment.hour, minute=moment.minute,
                                   date=moment.date())
    moment, reason = _clock_moment(time_rule)
    if moment is None:
        return _need_ask(reason, "recurrence needs HH:MM")
    if kind == schedule.KIND_WEEKLY:
        index = _weekly_index(recurrence)
        if index is None:
            return _need_ask(schedule.ASK_MISSING_ANCHOR, "weekly needs a weekday")
        return schedule.build_spec(kind, now=now, hour=moment.hour, minute=moment.minute,
                                   weekdays=(index + 1,))
    return schedule.build_spec(kind, now=now, hour=moment.hour, minute=moment.minute)


def specs_match(left: object, right: object) -> bool:
    """两个 :class:`schedule.TimeSpec` 是否逐字段一致（周期类型 / 钟点 / 日期 / 星期）。"""
    if left is None or right is None:
        return False
    return (left.kind == right.kind and left.hour == right.hour and left.minute == right.minute
            and left.date == right.date and tuple(left.weekdays) == tuple(right.weekdays))


def reminder_fields(spec: object, *, subject: str, keywords: object = (),
                    start_date: str = "") -> dict[str, object]:
    """:class:`schedule.TimeSpec` → ``ReminderStore.add`` 的关键字参数。"""
    repeat = _KIND_TO_REPEAT.get(getattr(spec, "kind", ""), "once")
    weekdays: tuple[int, ...] = ()
    if repeat == "weekly":
        weekdays = tuple(day - 1 for day in tuple(spec.weekdays))
    date = spec.date.isoformat() if repeat == "once" and spec.date is not None else start_date
    return {
        "text": subject,
        "date": date,
        "time": spec.clock_text,
        "repeat": repeat,
        "weekdays": weekdays,
        "keywords": tuple(keywords),
    }


def describe_reminder(item: object) -> str:
    """单行客观描述（只陈述时间规则，不含任何拟人借口）。"""
    repeat = getattr(item, "repeat", "")
    clock = getattr(item, "time", "")
    if repeat == "once":
        return f"单次 {getattr(item, 'date', '')} {clock}"
    if repeat == "daily":
        return f"每日 {clock}"
    if repeat == "workday":
        return f"工作日 {clock}"
    if repeat == "weekend":
        return f"周末 {clock}"
    if repeat == "weekly":
        labels = "、".join(_WEEKDAY_LABELS[day] for day in tuple(getattr(item, "weekdays", ()))
                           if 0 <= day <= 6)
        return f"每周{labels} {clock}"
    return f"未知周期 {clock}"


_NEUTRAL_DAY_WORDS = {0: "今天", 1: "明天", 2: "后天", 3: "大后天"}


def _meridiem_group(word: str) -> str:
    if word in schedule._MERIDIEM_AM:
        return "am"
    if word in schedule._MERIDIEM_NOON:
        return "noon"
    if word in schedule._MERIDIEM_PM:
        return "pm"
    return ""


def _scan_day_words(text: str) -> tuple[list[int], list[str]]:
    body = schedule._normalize(text)
    offsets: list[int] = []
    meridiems: list[str] = []
    for word, offset, hint in schedule._DAY_WORDS:
        if word in body:
            offsets.append(offset)
            if hint is not None:
                meridiems.append(hint)
            body = body.replace(word, "")
    for word in sorted(schedule._MERIDIEM_ALL, key=len, reverse=True):
        if word in body:
            meridiems.append(word)
            body = body.replace(word, "")
    return offsets, meridiems


def _single_text_hints(text: object) -> tuple[int | None, str]:
    if not isinstance(text, str) or not text:
        return None, ""
    found_offsets, found_meridiems = _scan_day_words(text)
    offset: int | None = None
    unique_offsets = set(found_offsets)
    if len(unique_offsets) == 1:
        only = next(iter(unique_offsets))
        if only in _NEUTRAL_DAY_WORDS:
            offset = only
    meridiem = ""
    groups = {_meridiem_group(word) for word in found_meridiems if _meridiem_group(word)}
    if len(groups) == 1:
        meridiem = found_meridiems[0]
    return offset, meridiem


def _extract_context_hints(*texts: object) -> tuple[int | None, str]:
    """按优先级依次从原托付和待澄清问题中提取无冲突的相对日期偏移与时段词。"""
    offset: int | None = None
    meridiem = ""
    for text in texts:
        text_offset, text_meridiem = _single_text_hints(text)
        if offset is None and text_offset is not None:
            offset = text_offset
        if not meridiem and text_meridiem:
            meridiem = text_meridiem
    return offset, meridiem


_SUPPLEMENT_RE = re.compile(r"（补充：([^（）]+)）\Z")


def _split_supplement(text: str) -> tuple[str, str]:
    match = _SUPPLEMENT_RE.search(text)
    if match is None:
        return text, ""
    return text[:match.start()], match.group(1).strip()


def _has_non_dayword_anchor(body: str) -> bool:
    return any(regex.search(body) is not None for regex in (
        schedule._WEEKLY_RE, schedule._DAILY_RE, schedule._WORKDAY_RE, schedule._WEEKEND_RE,
        schedule._YMD_RE, schedule._ISO_RE, schedule._MD_RE, schedule._WEEKDAY_RE,
    ))


def _has_date_or_cycle_anchor(body: str) -> bool:
    if any(word in body for word, _, _ in schedule._DAY_WORDS):
        return True
    return _has_non_dayword_anchor(body)


def _has_explicit_meridiem(body: str) -> bool:
    return (
        any(word in body for word in schedule._MERIDIEM_ALL)
        or any(word in body and hint is not None for word, _, hint in schedule._DAY_WORDS)
    )


def _is_cross_day_ambiguous_answer(answer: str, original: str, question: str) -> bool:
    """补答换了新日期且给出 12 小时制钟点，但未说明上午/下午/晚上。"""
    body = schedule._normalize(answer)
    match = schedule._CLOCK_RE.search(body)
    if match is None or match.group("colon") is not None or match.group("meridiem") is not None:
        return False
    if _has_explicit_meridiem(body):
        return False
    hour = schedule._number(match.group("hour"))
    if hour is not None and not (0 < hour <= 12):
        return False
    if not _has_date_or_cycle_anchor(body):
        return False
    base_original, _ = _split_supplement(original)
    offset, _ = _extract_context_hints(base_original, question)
    ans_offsets, _ = _scan_day_words(body)
    if len(set(ans_offsets)) == 1 and offset is not None and ans_offsets[0] == offset and not _has_non_dayword_anchor(body):
        return False
    return True


_ONE_SHOT_RE = re.compile(r"(?:单次|一次性|只提醒一次|就这一次|就一次)")
_CYCLE_ANCHOR_RES = (
    schedule._WEEKLY_RE, schedule._DAILY_RE, schedule._WORKDAY_RE, schedule._WEEKEND_RE,
)


def _extract_cycle_token(text: object) -> str:
    if not isinstance(text, str) or not text:
        return ""
    body = schedule._normalize(text)
    for regex in _CYCLE_ANCHOR_RES:
        match = regex.search(body)
        if match is not None:
            return match.group(0)
    return ""


def _has_followup_schedule_cue(text: object) -> bool:
    """判断补答是否包含有效的时间、时段、日期或周期线索（排除纯闲聊）。"""
    if not isinstance(text, str) or not text:
        return False
    body = schedule._normalize(text)
    return bool(
        schedule._CLOCK_RE.search(body)
        or _has_date_or_cycle_anchor(body)
        or _has_explicit_meridiem(body)
        or schedule._RELATIVE_RE.search(body)
        or _ONE_SHOT_RE.search(body)
    )


def _merge_supplement(current_text: str, answer: str, question: str) -> str:
    """把多轮渐进补答合并进待澄清补充段，保留此前已给出的钟点、时段或周期。"""
    _, existing = _split_supplement(current_text)
    clean_answer = answer.strip()
    if not existing:
        return clean_answer
    if _is_cross_day_ambiguous_answer(clean_answer, current_text, question):
        return clean_answer
    enriched = _enriched_followup_candidate(clean_answer, current_text, question)
    if enriched:
        existing_cycle = _extract_cycle_token(existing)
        if existing_cycle and not _extract_cycle_token(enriched):
            return f"{existing_cycle}，{enriched}"
        return enriched
    if schedule._normalize(clean_answer) in schedule._normalize(existing):
        return existing
    combined = f"{existing}，{clean_answer}"
    return combined if len(combined) <= 80 else existing


def _enriched_followup_candidate(answer: str, original: str, question: str) -> str:
    """追问补答缺日期或时段词时，用原托付/待澄清问题里的无冲突线索补齐。

    - 同日补钟点（未换日期）才继承原托付/已补充段里的时段词；
    - 跨日改口（如“明天九点”）未写时段词时不继承前一日的“晚上”，交由上层追问早/晚；
    - 若原托付已带“（补充：明天九点）”且本轮只补“早上/晚上”，将时段词插回该钟点前。
    """
    body = schedule._normalize(answer)
    match = schedule._CLOCK_RE.search(body)
    base_original, supplement = _split_supplement(original)
    if match is None:
        # 用户只补充了时段词（如“早上”“上午”“晚上”），合并到此前补充的日期+钟点上。
        _, ans_meridiems = _scan_day_words(body)
        groups = {_meridiem_group(word) for word in ans_meridiems if _meridiem_group(word)}
        if len(groups) != 1:
            return ""
        chosen_meridiem = ans_meridiems[0]
        target = schedule._normalize(supplement or base_original)
        target_match = schedule._CLOCK_RE.search(target)
        if target_match is None or target_match.group("meridiem") is not None or target_match.group("colon") is not None:
            return ""
        offset, _ = _extract_context_hints(supplement or base_original, question)
        day_prefix = _NEUTRAL_DAY_WORDS[offset] if (offset is not None and not _has_date_or_cycle_anchor(target)) else ""
        enriched = target[:target_match.start()] + chosen_meridiem + target[target_match.start():]
        return f"{day_prefix}{enriched}"

    offset, meridiem = _extract_context_hints(supplement, base_original, question)
    has_anchor = _has_date_or_cycle_anchor(body)
    cycle_prefix = _extract_cycle_token(supplement) if (supplement and not has_anchor) else ""
    day_prefix = (
        _NEUTRAL_DAY_WORDS[offset]
        if (not cycle_prefix and offset is not None and not has_anchor)
        else ""
    )
    ans_offsets, _ = _scan_day_words(body)
    same_day_anchor = (
        not has_anchor
        or (
            len(set(ans_offsets)) == 1
            and offset is not None
            and ans_offsets[0] == offset
            and not _has_non_dayword_anchor(body)
        )
    )
    hour = schedule._number(match.group("hour"))
    colon_form = match.group("colon") is not None
    need_meridiem = (
        same_day_anchor
        and bool(meridiem)
        and match.group("meridiem") is None
        and not _has_explicit_meridiem(body)
        and not colon_form
        and (hour is None or 0 < hour <= 12)
    )
    meridiem_prefix = meridiem if need_meridiem else ""
    if not cycle_prefix and not day_prefix and not meridiem_prefix:
        return ""
    if meridiem_prefix:
        body = body[:match.start()] + meridiem_prefix + body[match.start():]
    return f"{cycle_prefix}{day_prefix}{body}"


_PURE_TIME_REJECT = re.compile(
    r"(?:算了|不用|不要|取消|删除|删掉|暂停|停止|别|改|换|查|看|随便|忘|完|没|不)"
)
_PURE_TIME_FILLER = re.compile(
    r"(?:那就|大概|大约|差不多|左右|提醒|一下|就|吧|呀|啊|哦|呢|好|行|嗯|的|在|到|我|了|定|先|再)"
)


def _is_pure_time_followup(text: object) -> bool:
    """严格判定是否纯时间/纯时段短补答；宁可回退模型绝不吞掉含新事项或拒答意图的句子。"""
    if not isinstance(text, str):
        return False
    body = schedule._normalize(text)
    if not body or len(body) > 24 or _PURE_TIME_REJECT.search(body) is not None:
        return False
    has_time_part = bool(
        schedule._CLOCK_RE.search(body)
        or _has_date_or_cycle_anchor(body)
        or _has_explicit_meridiem(body)
    )
    if not has_time_part:
        return False
    rest = body
    for regex in (
        schedule._YMD_RE, schedule._ISO_RE, schedule._MD_RE,
        schedule._WEEKLY_RE, schedule._DAILY_RE, schedule._WORKDAY_RE,
        schedule._WEEKEND_RE, schedule._WEEKDAY_RE, schedule._CLOCK_RE,
    ):
        rest = regex.sub("", rest)
    for word, _, _ in schedule._DAY_WORDS:
        rest = rest.replace(word, "")
    for word in sorted(schedule._MERIDIEM_ALL, key=len, reverse=True):
        rest = rest.replace(word, "")
    rest = _PURE_TIME_FILLER.sub("", rest)
    rest = re.sub(r"[，。！？、,.!?;；:：~～\s\-]+", "", rest)
    return rest == ""


def _target_question(reason: str) -> str:
    return QUESTION_TARGET_AMBIGUOUS if reason == "target_ambiguous" else QUESTION_TARGET_MISSING


# ───────────────────────────── 受理引擎 ─────────────────────────────


class Intake:
    """托付受理引擎：所有外部依赖由构造参数注入，单测可完全离线。

    - ``store``：``ReminderStore`` 同形对象（唯一持久化口）；
    - ``clock``：返回本地 ``datetime`` 的可调用对象（缺省取系统时钟）；
    - ``submit``：宿主串行队列提交口 ``submit(callback, *, priority=..., timeout=...) -> Future | None``；
    - ``client_factory``：CC-06 动态任务卡工厂 ``factory(*, json_schema, result_key, tail) -> client | None``；
    - ``refresh_rules``：清单变更后的规则刷新回调，签名 ``refresh_rules(reminder_id)``。
    """

    def __init__(self, store: object, *, clock: object = None, submit: object = None,
                 client_factory: object = None, refresh_rules: object = None,
                 timezone_name: str = "", clarification_minutes: int = 15,
                 priority: str = "high", submit_timeout: object = None,
                 parse_timeout_seconds: float = 180.0, lock=None,
                 fast_followup: bool = False) -> None:
        self._lock = lock if lock is not None else RLock()
        self._store = store
        self._clock = clock
        self._submit = submit
        self._client_factory = client_factory
        self._refresh_rules = refresh_rules
        self._timezone = timezone_name if isinstance(timezone_name, str) else ""
        self._clarification_minutes = clarification_minutes if type(clarification_minutes) is int else 15
        self._priority = priority if priority in ("high", "normal", "low") else "high"
        self._submit_timeout = submit_timeout
        self._parse_timeout = parse_timeout_seconds if type(parse_timeout_seconds) in (int, float) else 180.0
        self._fast_followup = bool(fast_followup)
        self._pending_subjects: dict[tuple[str, str], str] = {}
        self._inflight: tuple[object, ParseRequest, datetime] | None = None

    # ---------------------------------------------------------------- 只读状态

    @property
    def busy(self) -> bool:
        """是否有在途解析（同一时刻只允许一条，避免重复建卡）。"""
        return self._inflight is not None

    def bind_worker(self, submit, factory) -> None:
        """热更新宿主句柄，保留已经提交的解析回执。"""
        self._submit, self._client_factory = submit, factory

    def pending(self, now=None) -> PendingClarification | None:
        return self._live_pending(self._now(now))

    def _now(self, now: object = None) -> datetime:
        if isinstance(now, datetime) or type(now) in (int, float):
            return schedule.coerce_now(now)
        clock = self._clock
        if callable(clock):
            try:
                value = clock()
            except Exception:
                value = None
            if isinstance(value, datetime) or type(value) in (int, float):
                return schedule.coerce_now(value)
        return schedule.coerce_now(None)

    def _known(self) -> list[dict[str, object]]:
        try:
            items = self._store.list()
        except Exception as exc:
            logger.warning("routine_keeper: reminder list unavailable (%s)", type(exc).__name__)
            return []
        rows: list[dict[str, object]] = []
        for item in items:
            repeat = getattr(item, "repeat", "")
            if repeat == "weekly":
                weekdays = tuple(getattr(item, "weekdays", ()))
                recurrence = f"weekly:{weekdays[0]}" if len(weekdays) == 1 else "weekly:多日"
            elif repeat == "workday":
                recurrence = "weekdays"
            elif repeat == "weekend":
                recurrence = "weekends"
            else:
                recurrence = repeat
            rows.append({
                "id": getattr(item, "id", ""),
                "subject": getattr(item, "text", ""),
                "recurrence": recurrence,
                "time_rule": (f"{item.date}T{item.time}:00" if repeat == "once" else item.time),
                "paused": getattr(item, "paused", False),
            })
        return rows

    def _live_pending(self, moment: datetime) -> object | None:
        try:
            pending = self._store.pending
            if pending is None:
                return None
            created = datetime.fromisoformat(pending.created_at)
        except Exception as exc:
            logger.warning("routine_keeper: pending clarification unreadable (%s)", type(exc).__name__)
            return None
        created = schedule.coerce_now(created)
        if (created - moment > timedelta(minutes=1)
                or moment - created > timedelta(minutes=self._clarification_minutes)):
            self._clear_pending()
            return None
        return pending

    # ---------------------------------------------------------------- 副作用（全部隔离）

    def _clear_pending(self) -> None:
        self._pending_subjects.clear()
        try:
            if self._store.pending is not None:
                self._store.set_pending(None)
        except Exception as exc:
            logger.warning("routine_keeper: pending clarification not cleared (%s)", type(exc).__name__)

    def _remember_pending_subject(self, created_at: str, original_text: str, parsed: object) -> None:
        if parsed is None or getattr(parsed, "operation", "") != "create":
            return
        subject = getattr(parsed, "subject", "")
        if isinstance(subject, str) and subject.strip():
            base_original, _ = _split_supplement(original_text)
            self._pending_subjects[(created_at, base_original)] = subject.strip()

    def _cached_pending_subject(self, pending: PendingClarification) -> str:
        base_original, _ = _split_supplement(pending.text)
        return self._pending_subjects.get((pending.created_at, base_original), "")

    def _notify(self, reminder_id: object) -> None:
        callback = self._refresh_rules
        if not callable(callback):
            return
        try:
            callback(reminder_id)
        except Exception as exc:
            logger.warning("routine_keeper: rule refresh failed (%s)", type(exc).__name__)

    def _clear_pending_for(self, request: object, reminder_id: object = None) -> None:
        """有效补答或针对同一目标的澄清才可结清；无关管理请求保留原问题。"""
        try:
            pending = self._store.pending
        except Exception as exc:
            logger.warning("routine_keeper: pending clarification unreadable (%s)", type(exc).__name__)
            return
        if pending is None:
            return
        if pending.reminder_id is not None and pending.reminder_id == reminder_id:
            self._clear_pending()
            return
        # 迟到或已易主的回执不算补答：只结清仍属于同一追问的那一条。
        if self._matching_pending(request) is not None:
            self._clear_pending()

    def _matching_pending(self, request: object) -> PendingClarification | None:
        """只接受仍与当前追问属于同一请求的回执，防止迟到结果改换问题。"""
        if not getattr(request, "followup", False):
            return None
        try:
            current = self._store.pending
        except Exception as exc:
            logger.warning("routine_keeper: pending clarification unreadable (%s)", type(exc).__name__)
            return None
        if current is None:
            return None
        original = getattr(request, "original", "")
        reminder_id = getattr(request, "reminder_id", None)
        try:
            anchor = getattr(request, "anchor", None)
            created_at = anchor.isoformat(timespec="seconds") if isinstance(anchor, datetime) else ""
        except Exception:
            return None
        if (current.text != original or current.created_at != created_at
                or current.reminder_id != reminder_id):
            return None
        return current

    def _refine_pending_followup(
        self, request: object, current: PendingClarification, question: str, reason: str,
        parsed: object = None,
    ) -> PendingClarification | None:
        """同事项多轮追问中吸收有效的时间/周期补答，精化待澄清文本与下一轮追问。"""
        if not getattr(request, "followup", False):
            return None
        text = getattr(request, "text", "")
        original = getattr(request, "original", "")
        if not original or "\n" not in text:
            return None
        answer = text.split("\n", 1)[1].strip()
        if not answer:
            return None
        if parsed is not None:
            if getattr(parsed, "operation", "") != "create":
                return None
            subject = getattr(parsed, "subject", "")
            if subject and not _subject_in_original(subject, original):
                return None

        base_original, _ = _split_supplement(current.text)
        body = schedule._normalize(answer)
        if (reason in (schedule.ASK_AMBIGUOUS_TIME, "model_clarification")
                and _is_cross_day_ambiguous_answer(answer, original, current.question)):
            refined_text = f"{base_original}（补充：{answer}）"
            refined_question = (
                question if (reason == "model_clarification" and question)
                else f"{answer}是指上午还是下午/晚上？"
            )
        elif (reason == schedule.ASK_AMBIGUOUS_TIME and parsed is None
              and schedule._CLOCK_RE.search(body) is not None
              and not _has_explicit_meridiem(body)):
            merged = _merge_supplement(current.text, answer, current.question)
            refined_text = f"{base_original}（补充：{merged}）"
            refined_question = f"{answer}是指上午还是下午/晚上？"
        elif reason == "model_clarification" and question and _has_followup_schedule_cue(answer):
            merged = _merge_supplement(current.text, answer, current.question)
            refined_text = f"{base_original}（补充：{merged}）"
            refined_question = question
        else:
            return None

        if refined_text == current.text and refined_question == current.question:
            return None
        refined = PendingClarification(
            text=refined_text,
            question=refined_question,
            created_at=current.created_at,
            reminder_id=current.reminder_id,
        )
        try:
            self._store.set_pending(refined)
        except Exception as exc:
            logger.warning("routine_keeper: refined clarification not persisted (%s)", type(exc).__name__)
            return None
        self._remember_pending_subject(refined.created_at, refined.text, parsed)
        return refined

    def _ask(self, request: object, question: str, reason: str,
             reminder_id: object = None, *, parsed: object = None) -> IntakeOutcome:
        """持久化待澄清信息；有效追问不被无关或仍未解决的后续解析覆盖。"""
        logger.info("routine_keeper: entrustment needs clarification (reason=%s, followup=%s)",
                    reason, bool(getattr(request, "followup", False)))
        if request is not None:
            current = self._matching_pending(request)
            if current is not None:
                refined = self._refine_pending_followup(request, current, question, reason, parsed=parsed)
                if refined is not None:
                    return IntakeOutcome(STATUS_ASK, feedback=refined.question,
                                         question=refined.question, reason=reason, pending=True)
            if current is None:
                current = self._live_pending(self._now())
            if current is not None:
                feedback = current.question
                if ((reason in _REASON_QUESTIONS or reason == "time_conflict")
                        and question and question != current.question):
                    feedback = f"{current.question}（本次未存上：{question}）"
                return IntakeOutcome(STATUS_ASK, feedback=feedback,
                                     question=current.question, reason=reason, pending=True)
        persisted = False
        if request is not None:
            original = getattr(request, "original", "") or getattr(request, "text", "")
            anchor = getattr(request, "anchor", None) or self._now()
            created_at = anchor.isoformat(timespec="seconds")
            try:
                self._store.set_pending(PendingClarification(
                    text=original,
                    question=question,
                    created_at=created_at,
                    reminder_id=reminder_id if isinstance(reminder_id, str) else None,
                ))
                persisted = True
                self._remember_pending_subject(created_at, original, parsed)
            except Exception as exc:
                logger.warning("routine_keeper: clarification not persisted (%s)", type(exc).__name__)
        return IntakeOutcome(STATUS_ASK, feedback=question, question=question, reason=reason,
                             pending=persisted)

    def _try_fast_followup(self, text: str, pending: PendingClarification,
                           request: ParseRequest, moment: datetime) -> IntakeOutcome | None:
        """纯时间/纯时段短补答 0ms 确定性快路径：命中则同步落卡或精化追问，否则回退后台模型。"""
        if (not self._fast_followup or pending.reminder_id is not None
                or request.rule_ids or not _is_pure_time_followup(text)):
            return None
        subject = self._cached_pending_subject(pending)
        if not subject:
            return None
        anchor_specs, reason = self._anchor_specs(request)
        if len(anchor_specs) == 1:
            spec = anchor_specs[0]
            if spec.kind != schedule.KIND_ONCE:
                return None
            recheck = schedule.build_spec(
                schedule.KIND_ONCE, now=moment, hour=spec.hour, minute=spec.minute, date=spec.date,
            )
            if not recheck.ok:
                return None
            spec = recheck.spec
            duplicate = self._find_duplicate(subject, spec)
            if duplicate is not None:
                self._clear_pending()
                return self._existing_outcome(duplicate)
            logger.info("routine_keeper: fast-path followup created reminder synchronously")
            return self._store_new(subject, spec, (), moment)
        if not anchor_specs and _is_cross_day_ambiguous_answer(text, pending.text, pending.question):
            logger.info("routine_keeper: fast-path followup refined cross-day ambiguous clarification")
            return self._ask(request, reason_question(schedule.ASK_AMBIGUOUS_TIME), schedule.ASK_AMBIGUOUS_TIME)
        if not anchor_specs and reason == schedule.ASK_AMBIGUOUS_TIME:
            body = schedule._normalize(text)
            if schedule._CLOCK_RE.search(body) is not None and not _has_explicit_meridiem(body):
                logger.info("routine_keeper: fast-path followup refined bare-clock ambiguous clarification")
                return self._ask(request, reason_question(schedule.ASK_AMBIGUOUS_TIME), schedule.ASK_AMBIGUOUS_TIME)
        if not anchor_specs and reason == schedule.ASK_MISSING_ANCHOR:
            # 用户已补全时段（如 20:42 说“十一点”后补“上午呀”），但今天该时刻已过：0ms 精化追问哪一天。
            body = schedule._normalize(text)
            if schedule._CLOCK_RE.search(body) is None and _has_explicit_meridiem(body):
                enriched = _enriched_followup_candidate(text, pending.text, pending.question)
                clock_match = schedule._CLOCK_RE.search(enriched) if enriched else None
                if clock_match is not None:
                    spoken = clock_match.group(0)
                    base_original, _ = _split_supplement(pending.text)
                    refined = PendingClarification(
                        text=f"{base_original}（补充：{spoken}）",
                        question=f"今天{spoken}已经过了，想让我哪一天提醒？",
                        created_at=pending.created_at,
                        reminder_id=pending.reminder_id,
                    )
                    try:
                        self._store.set_pending(refined)
                        logger.info("routine_keeper: fast-path followup refined passed-today clarification")
                        return IntakeOutcome(
                            STATUS_ASK, feedback=refined.question, question=refined.question,
                            reason=schedule.ASK_MISSING_ANCHOR, pending=True,
                        )
                    except Exception as exc:
                        logger.warning("routine_keeper: refined clarification not persisted (%s)", type(exc).__name__)
        return None

    # ---------------------------------------------------------------- 受理入口

    def recover_asked(self, text: str, *, rule_ids: object = ()) -> tuple[Reminder, ...]:
        """对处于 ``asked`` 冻结态的周期习惯，若用户后续提及或答复继续/不用暂停，自然解除冻结。"""
        raw_rules = {
            rule for rule in (rule_ids if isinstance(rule_ids, (list, tuple, set, frozenset)) else ())
            if isinstance(rule, str)
        }
        lowered = text.casefold()
        explicit_continue = _CONTINUE_ASKED_RE.search(text) is not None
        explicit_stop = _STOP_ASKED_RE.search(text) is not None
        recovered: list[Reminder] = []
        with self._lock:
            try:
                items = tuple(self._store.list())
            except Exception:
                return ()
            awaiting = [
                item for item in items
                if getattr(item, "active", False)
                and getattr(item, "recurring", False)
                and getattr(item, "last_result", None) == "asked"
                and getattr(item, "ignored_count", 0)
            ]
            if not awaiting:
                return ()
            for item in awaiting:
                rule_hit = (vocab.HABIT_RULE_PREFIX + item.id) in raw_rules
                words = tuple(w.casefold() for w in (item.text, *item.keywords) if isinstance(w, str) and w.strip())
                mentions = rule_hit or any(word in lowered for word in words)
                if explicit_continue and (mentions or len(awaiting) == 1):
                    should_recover = True
                elif mentions and not explicit_stop:
                    should_recover = True
                else:
                    should_recover = False
                if not should_recover:
                    continue
                try:
                    updated = self._store.update(item.id, ignored_count=0, last_result="sent")
                    recovered.append(updated)
                except Exception as exc:
                    logger.warning("routine_keeper: asked habit recovery failed (%s)", type(exc).__name__)
        return tuple(recovered)

    def receive(self, text: object, *, rule_ids: object = (), now: object = None) -> IntakeOutcome:
        """接收一轮用户原话与宿主规则命中；**只投递解析任务，绝不阻塞、绝不同步调模型**。"""
        if not isinstance(text, str) or not text.strip():
            return IntakeOutcome(STATUS_IGNORED, reason="empty_text")
        moment = self._now(now)
        raw_rules = tuple(
            rule for rule in (rule_ids if isinstance(rule_ids, (list, tuple, set, frozenset)) else ())
            if isinstance(rule, str)
        )
        hits = tuple(sorted({rule for rule in raw_rules if rule in vocab.INTENT_RULE_IDS}))
        recovered = self.recover_asked(text, rule_ids=raw_rules)
        if recovered and _CONTINUE_ASKED_RE.search(text) and not any(
            rule in (vocab.CREATE_RULE_ID, vocab.MODIFY_RULE_ID, vocab.CANCEL_RULE_ID, vocab.COMPLETE_RULE_ID)
            for rule in hits
        ):
            return IntakeOutcome(STATUS_RESUMED, reminder=recovered[0],
                                 feedback=f"已恢复：{recovered[0].text}")
        pending = self._live_pending(moment)
        management = any(rule in MANAGEMENT_RULE_IDS for rule in hits)
        if management:
            followup = False
        elif pending is not None:
            followup = True
        elif hits:
            followup = False
        else:
            return IntakeOutcome(STATUS_IGNORED, reason="no_intent")

        if self._inflight is not None:
            return IntakeOutcome(STATUS_QUEUED, reason="busy")

        if followup:
            anchor = schedule.coerce_now(datetime.fromisoformat(pending.created_at))
            request = ParseRequest(
                text=f"{pending.text}\n{text}", original=pending.text, anchor=anchor,
                rule_ids=hits, followup=True, reminder_id=pending.reminder_id,
                question=pending.question,
            )
            fast_outcome = self._try_fast_followup(text, pending, request, moment)
            if fast_outcome is not None:
                return fast_outcome
        else:
            request = ParseRequest(text=text, original=text, anchor=moment, rule_ids=hits)
        return self._submit_parse(request, moment)

    def _submit_parse(self, request: ParseRequest, moment: datetime) -> IntakeOutcome:
        submit = self._submit
        if not callable(submit) or not callable(self._client_factory):
            logger.warning("routine_keeper: parse queue unavailable; entrustment not parsed")
            return IntakeOutcome(STATUS_UNAVAILABLE, reason="queue_unavailable")

        def job() -> object:
            return self._run_parse(request)

        try:
            if self._submit_timeout is None:
                future = submit(job, priority=self._priority)
            else:
                future = submit(job, priority=self._priority, timeout=self._submit_timeout)
        except Exception as exc:
            logger.warning("routine_keeper: parse submission failed (%s)", type(exc).__name__)
            return IntakeOutcome(STATUS_UNAVAILABLE, reason="submit_failed")
        if future is None:
            return IntakeOutcome(STATUS_UNAVAILABLE, reason="submit_rejected")
        # 缓冲输入仍用收到时刻解读相对日期，回执超时则从真正提交时开始算。
        submitted_at = self._now() if callable(self._clock) else moment
        self._inflight = (future, request, submitted_at)
        return IntakeOutcome(STATUS_QUEUED, reason="submitted")

    def _run_parse(self, request: ParseRequest) -> object:
        """在宿主串行队列线程内执行的一次解析（唯一允许触碰后台 client 的地方）。"""
        client = self._client_factory(
            json_schema=analysis.build_parse_task_card(),
            result_key=analysis.PARSE_RESULT_KEY,
            tail=analysis.PARSE_TASK_TAIL,
        )
        if client is None or not callable(getattr(client, "chat", None)):
            raise RuntimeError("routine_keeper: parse client unavailable")
        answer = request.text
        original = ""
        if request.followup and request.original and request.original != request.text:
            answer = request.text.split("\n", 1)[1] if "\n" in request.text else request.text
            original = request.original
        system, user = analysis.build_parse_prompt(
            answer, now=request.anchor, timezone_name=self._timezone,
            known_reminders=self._known(), rule_ids=request.rule_ids,
            pending_question=request.question, original_text=original,
        )
        return client.chat(system_instruction=system, history=[], user_text=user)

    def poll(self, now: object = None) -> IntakeOutcome | None:
        """非阻塞回收在途解析；未完成返回 ``None``，完成则落地并返回结果。"""
        item = self._inflight
        if item is None:
            return None
        future, request, submitted_at = item
        try:
            finished = future.done()
        except Exception as exc:
            self._inflight = None
            logger.warning("routine_keeper: parse receipt unreadable (%s)", type(exc).__name__)
            return IntakeOutcome(STATUS_FAILED, reason="receipt_unreadable")
        if not finished:
            moment = self._now(now)
            if (moment - submitted_at).total_seconds() > float(self._parse_timeout):
                self._inflight = None
                logger.warning("routine_keeper: parse receipt timed out; entrustment dropped")
                return IntakeOutcome(STATUS_FAILED, reason="parse_timeout")
            return None
        self._inflight = None
        try:
            payload = future.result()
        except Exception as exc:
            logger.warning("routine_keeper: parse failed (%s)", type(exc).__name__)
            return IntakeOutcome(STATUS_FAILED, reason="parse_failed")
        return self.apply(payload, request)

    # ---------------------------------------------------------------- 结果落地

    def _pending_hold(self, *, manual: bool = False) -> IntakeOutcome:
        question = self._store.pending.question
        prefix = "上一项托付尚未澄清，本次未新增提醒；请先回答：" if manual else "尚未设置或更改提醒，请继续回答："
        return IntakeOutcome(STATUS_ASK, feedback=prefix + question, question=question,
                             reason="pending_clarification", pending=True)

    def apply(self, payload: object, request: ParseRequest) -> IntakeOutcome:
        """把一次解析回执确定性地落地：规范化 → 锚点核对 → 建卡 / 变更 / 追问。"""
        with self._lock:
            return self._apply(payload, request)

    def _apply(self, payload: object, request: ParseRequest) -> IntakeOutcome:
        parsed = analysis.normalize_parse_result(payload)
        if parsed is None:
            return self._ask(request, QUESTION_UNPARSABLE, "unparsable")
        if parsed.operation == "none":
            if self._matching_pending(request) is not None:
                return self._pending_hold()
            return IntakeOutcome(STATUS_IGNORED, reason="no_intent")
        if parsed.needs_clarification:
            return self._ask(request, parsed.clarification, "model_clarification", parsed=parsed)
        if parsed.operation == "create":
            return self._create(parsed, request)
        if parsed.operation == "modify":
            return self._modify(parsed, request)
        return self.manage(parsed.operation, parsed.target, request=request)

    def _anchor_specs(self, request: ParseRequest) -> tuple[list[object], str]:
        """原文时间锚点的确定性解析；追问时依次尝试原拼接，失败再用无冲突上下文补齐缺项。"""
        candidates = [request.text]
        answer = ""
        if request.followup and request.original and request.original != request.text:
            answer = request.text.split("\n", 1)[1] if "\n" in request.text else request.text
            candidates = [answer, f"{request.original}，{answer}", f"{answer}，{request.original}"]
            _, supplement = _split_supplement(request.original)
            if supplement:
                candidates.extend([f"{supplement}，{answer}", f"{answer}，{supplement}"])
        resolved: list[object] = []
        first_reason = ""
        for text in candidates:
            result = schedule.parse_time_expression(text, now=request.anchor)
            if result.ok:
                if not any(specs_match(result.spec, item) for item in resolved):
                    resolved.append(result.spec)
            elif not first_reason:
                first_reason = result.reason
        if not resolved and request.followup and answer:
            enriched = _enriched_followup_candidate(answer, request.original, request.question)
            if enriched:
                result = schedule.parse_time_expression(enriched, now=request.anchor)
                if result.ok:
                    resolved.append(result.spec)
                elif result.reason:
                    first_reason = result.reason
        return resolved, first_reason

    def _find_duplicate(self, subject: object, spec: object) -> object | None:
        """同时间锚点且事项一致的启用条目即原卡；归档或暂停项不阻止新建。"""
        try:
            items = self._store.list()
        except Exception as exc:
            logger.warning("routine_keeper: reminder list unavailable (%s)", type(exc).__name__)
            return None
        for item in items:
            if (getattr(item, "active", False) and _same_schedule(item, spec)
                    and _same_subject(item.text, subject)):
                return item
        return None

    def _existing_outcome(self, item: object) -> IntakeOutcome:
        return IntakeOutcome(STATUS_UPDATED, reminder=item,
                             feedback=f"提醒已存在，无需新增：{item.text}（{describe_reminder(item)}）")

    def _create(self, parsed: object, request: ParseRequest) -> IntakeOutcome:
        current = self._live_pending(self._now())
        if current is not None:
            # 只有属于原托付、沿用原锚点且不带新管理意图的补答才能落卡。
            matching = self._matching_pending(request) is not None
            management = any(rule in MANAGEMENT_RULE_IDS for rule in request.rule_ids)
            subject_ok = _subject_in_original(parsed.subject, request.original)
            if not matching or management or not subject_ok:
                logger.info(
                    "routine_keeper: create held by pending clarification "
                    "(matching=%s, management=%s, subject_ok=%s)",
                    matching, management, subject_ok,
                )
                return self._pending_hold()
        return self._create_validated(parsed, request)

    def _create_validated(self, parsed: object, request: ParseRequest) -> IntakeOutcome:
        moment = self._now()
        fields = spec_from_fields(parsed.time_rule, parsed.recurrence, now=moment)
        if not fields.ok:
            return self._ask(request, reason_question(fields.reason), fields.reason, parsed=parsed)
        anchor_specs, reason = self._anchor_specs(request)
        if not anchor_specs:
            return self._ask(request, reason_question(reason), reason or schedule.ASK_UNKNOWN, parsed=parsed)
        if len(anchor_specs) > 1:
            return self._ask(request, QUESTION_TIME_CONFLICT, "time_conflict", parsed=parsed)
        if not specs_match(fields.spec, anchor_specs[0]):
            return self._ask(request, QUESTION_TIME_CONFLICT, "time_conflict", parsed=parsed)
        spec = anchor_specs[0]
        if spec.kind == schedule.KIND_ONCE:
            # 以真实当前时刻再校验一次：原文锚点可能早于现在（追问顺延）。
            recheck = schedule.build_spec(schedule.KIND_ONCE, now=moment, hour=spec.hour,
                                          minute=spec.minute, date=spec.date)
            if not recheck.ok:
                return self._ask(request, reason_question(recheck.reason), recheck.reason, parsed=parsed)
            spec = recheck.spec
        duplicate = self._find_duplicate(parsed.subject, spec)
        if duplicate is not None:
            if request.followup:
                self._clear_pending()
            return self._existing_outcome(duplicate)
        keywords = (vocab.habit_keywords(parsed.subject, parsed.associated_words)
                    if spec.kind != schedule.KIND_ONCE else ())
        return self._store_new(parsed.subject, spec, keywords, moment)

    def _store_new(self, subject: str, spec: object, keywords: object, moment: datetime) -> IntakeOutcome:
        try:
            item = self._store.add(**reminder_fields(
                spec, subject=subject.strip(), keywords=keywords,
                start_date=moment.date().isoformat(),
            ))
        except Exception as exc:
            logger.warning("routine_keeper: reminder not created (%s)", type(exc).__name__)
            return IntakeOutcome(STATUS_FAILED, reason="store_failed")
        self._clear_pending()
        self._notify(item.id)
        kind = "周期习惯" if item.recurring else "提醒"
        return IntakeOutcome(STATUS_CREATED, reminder=item,
                             feedback=f"已记下{kind}：{item.text}（{describe_reminder(item)}）")

    def _resolve_target(self, target: object, request: object = None) -> tuple[object, str]:
        """唯一命中才返回条目；命中 0 条或多条一律不猜。"""
        name = target.strip() if isinstance(target, str) else ""
        if not name:
            fallback = getattr(request, "reminder_id", None) if request is not None else None
            name = fallback if isinstance(fallback, str) else ""
        if not name:
            return None, "target_missing"
        try:
            items = tuple(self._store.list())
        except Exception as exc:
            logger.warning("routine_keeper: reminder list unavailable (%s)", type(exc).__name__)
            return None, "store_unavailable"
        try:
            for item in items:
                if item.id == name:
                    return item, ""
            exact = [item for item in items if item.text == name]
            if len(exact) == 1:
                return exact[0], ""
            if len(exact) > 1:
                return None, "target_ambiguous"
            partial = [item for item in items if name in item.text or item.text in name]
            if len(partial) == 1:
                return partial[0], ""
            if len(partial) > 1:
                return None, "target_ambiguous"
        except Exception as exc:
            logger.warning("routine_keeper: reminder target unreadable (%s)", type(exc).__name__)
            return None, "store_unavailable"
        return None, "target_missing"

    def _modify_spec(self, item: object, parsed: object, request: ParseRequest):
        """修改后的时间规格；返回 ``(ParseResult | None, 原因码)``，``None`` 表示不动调度。"""
        moment = self._now()
        time_rule = parsed.time_rule
        recurrence = parsed.recurrence
        if not time_rule and not recurrence:
            return None, ""
        kind = _recurrence_kind(recurrence) if recurrence else _REPEAT_TO_KIND.get(item.repeat)
        if kind is None:
            return None, schedule.ASK_MISSING_TIME
        hour = minute = None
        date = None
        if time_rule:
            if _ABSOLUTE_RE.fullmatch(time_rule):
                if recurrence and recurrence != "once":
                    return None, schedule.ASK_CONFLICT
                parsed_moment, reason = _absolute_moment(time_rule)
                if parsed_moment is None:
                    return None, reason
                kind = schedule.KIND_ONCE
                date, hour, minute = parsed_moment.date(), parsed_moment.hour, parsed_moment.minute
            else:
                parsed_moment, reason = _clock_moment(time_rule)
                if parsed_moment is None:
                    return None, reason
                hour, minute = parsed_moment.hour, parsed_moment.minute
                if kind == schedule.KIND_ONCE:
                    date = schedule.coerce_day(item.date)
                    if date is None:
                        return None, schedule.ASK_MISSING_ANCHOR
        else:
            existing, reason = _clock_moment(item.time)
            if existing is None:
                return None, reason
            hour, minute = existing.hour, existing.minute
            if kind == schedule.KIND_ONCE:
                date = schedule.coerce_day(item.date) if item.repeat == "once" else None
                if date is None:
                    return None, schedule.ASK_MISSING_ANCHOR
        weekdays: tuple[int, ...] = ()
        if kind == schedule.KIND_WEEKLY:
            index = _weekly_index(recurrence) if recurrence else None
            if index is not None:
                weekdays = (index + 1,)
            elif item.repeat == "weekly":
                weekdays = tuple(day + 1 for day in tuple(item.weekdays))
            if not weekdays:
                return None, schedule.ASK_MISSING_ANCHOR
        built = schedule.build_spec(kind, now=moment, hour=hour, minute=minute, date=date,
                                    weekdays=weekdays or None)
        if not built.ok:
            return None, built.reason
        anchor = schedule.parse_time_expression(request.text, now=request.anchor)
        if anchor.ok:
            if not specs_match(built.spec, anchor.spec):
                # 修改已有提醒且原文只说时段+钟点（未给新日期/周期词，如“把运动提醒改到晚上九点”），
                # 沿用原条目的周期或日期，仅核对钟点一致。
                implicit_clock_only = (
                    not recurrence
                    and anchor.spec.kind == schedule.KIND_ONCE
                    and not _has_date_or_cycle_anchor(schedule._normalize(request.text))
                    and built.spec.hour == anchor.spec.hour
                    and built.spec.minute == anchor.spec.minute
                )
                if not implicit_clock_only:
                    return None, "time_conflict"
        elif anchor.reason in _STRICT_REASONS:
            return None, anchor.reason
        return built, ""

    def _modify(self, parsed: object, request: ParseRequest) -> IntakeOutcome:
        item, reason = self._resolve_target(parsed.target, request)
        if item is None:
            return self._ask(request, _target_question(reason), reason)
        moment = self._now()
        changes: dict[str, object] = {}
        subject = parsed.subject.strip() if isinstance(parsed.subject, str) else ""
        if subject and subject != item.text:
            changes["text"] = subject
        spec = None
        if parsed.time_rule or parsed.recurrence:
            built, reason = self._modify_spec(item, parsed, request)
            if reason:
                question = QUESTION_TIME_CONFLICT if reason == "time_conflict" else reason_question(reason)
                return self._ask(request, question, reason, reminder_id=item.id)
            spec = built.spec if built is not None else None
        if spec is not None:
            fields = reminder_fields(spec, subject=changes.get("text", item.text),
                                     start_date=moment.date().isoformat())
            for key in ("date", "time", "repeat", "weekdays"):
                changes[key] = fields[key]
        recurring = spec.kind != schedule.KIND_ONCE if spec is not None else item.recurring
        touched = bool(parsed.associated_words) or "text" in changes or "repeat" in changes
        if touched:
            if recurring:
                previous = () if "text" in changes else item.keywords
                changes["keywords"] = vocab.habit_keywords(
                    changes.get("text", item.text), (*previous, *parsed.associated_words))
            else:
                changes["keywords"] = ()
        if not changes:
            self._clear_pending_for(request, item.id)
            return IntakeOutcome(STATUS_UPDATED, reminder=item,
                                 feedback=f"提醒无需改动：{item.text}（{describe_reminder(item)}）")
        try:
            updated = self._store.update(item.id, **changes)
        except Exception as exc:
            logger.warning("routine_keeper: reminder not updated (%s)", type(exc).__name__)
            return IntakeOutcome(STATUS_FAILED, reason="store_failed")
        self._clear_pending_for(request, item.id)
        self._notify(updated.id)
        return IntakeOutcome(STATUS_UPDATED, reminder=updated,
                             feedback=f"已更新提醒：{updated.text}（{describe_reminder(updated)}）")

    def manage(self, action: object, target: object, *, request: object = None,
               now: object = None) -> IntakeOutcome:
        """命令可直接调用 Intake，与 tick 的异步回执共用运行态锁。"""
        with self._lock:
            return self._manage(action, target, request, now)

    def _manage(self, action, target, request, now) -> IntakeOutcome:
        if action not in ("pause", "resume", "cancel", "complete"):
            return IntakeOutcome(STATUS_REJECTED, reason="unknown_action")
        item, reason = self._resolve_target(target, request)
        if item is None:
            question = _target_question(reason)
            if request is None:
                return IntakeOutcome(STATUS_REJECTED, feedback=question, question=question, reason=reason)
            return self._ask(request, question, reason)
        moment = self._now(now)
        try:
            if action == "pause":
                updated = self._store.pause(item.id)
            elif action == "resume":
                updated = self._store.resume(item.id)
            elif action == "cancel":
                updated = self._store.delete(item.id)
            else:
                updated = self._store.complete(item.id, moment.date().isoformat())
        except Exception as exc:
            logger.warning("routine_keeper: reminder not managed (%s)", type(exc).__name__)
            return IntakeOutcome(STATUS_FAILED, reason="store_failed")
        self._clear_pending_for(request, item.id)
        self._notify(item.id)
        status, verb = {
            "pause": (STATUS_PAUSED, "已暂停"),
            "resume": (STATUS_RESUMED, "已恢复"),
            "cancel": (STATUS_CANCELLED, "已删除"),
            "complete": (STATUS_COMPLETED, "已标记完成"),
        }[action]
        return IntakeOutcome(status, reminder=updated, feedback=f"{verb}：{item.text}")

    def manual_add(self, subject: object, *, time_rule: object, recurrence: object = "once",
                   keywords: object = (), now: object = None) -> IntakeOutcome:
        """确定性手动建卡入口（零模型）：管理员命令与单测直接复用。"""
        with self._lock:
            return self._manual_add(subject, time_rule, recurrence, keywords, now)

    def _manual_add(self, subject, time_rule, recurrence, keywords, now) -> IntakeOutcome:
        if not isinstance(subject, str) or not subject.strip():
            return IntakeOutcome(STATUS_REJECTED, reason="missing_subject",
                                 feedback=QUESTION_UNPARSABLE, question=QUESTION_UNPARSABLE)
        moment = self._now(now)
        if self.pending(moment) is not None:
            return self._pending_hold(manual=True)
        fields = spec_from_fields(time_rule, recurrence, now=moment)
        if not fields.ok:
            question = reason_question(fields.reason)
            return IntakeOutcome(STATUS_REJECTED, reason=fields.reason, feedback=question,
                                 question=question)
        spec = fields.spec
        duplicate = self._find_duplicate(subject, spec)
        if duplicate is not None:
            return self._existing_outcome(duplicate)
        words = (vocab.habit_keywords(subject, keywords)
                 if spec.kind != schedule.KIND_ONCE else ())
        return self._store_new(subject, spec, words, moment)


__all__ = (
    "Intake",
    "IntakeOutcome",
    "MANAGEMENT_RULE_IDS",
    "ParseRequest",
    "QUESTION_TARGET_AMBIGUOUS",
    "QUESTION_TARGET_MISSING",
    "QUESTION_TIME_CONFLICT",
    "QUESTION_UNPARSABLE",
    "STATUS_ASK",
    "STATUS_CANCELLED",
    "STATUS_COMPLETED",
    "STATUS_CREATED",
    "STATUS_FAILED",
    "STATUS_IGNORED",
    "STATUS_PAUSED",
    "STATUS_QUEUED",
    "STATUS_REJECTED",
    "STATUS_RESUMED",
    "STATUS_UNAVAILABLE",
    "STATUS_UPDATED",
    "describe_reminder",
    "reason_question",
    "reminder_fields",
    "spec_from_fields",
    "specs_match",
)
