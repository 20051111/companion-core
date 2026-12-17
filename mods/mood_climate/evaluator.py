"""``mood_climate`` 后台评估任务卡（CC-06）+ 提示词拼装 + 结果解包校验。

本模块是**纯函数层**：无文件 IO、无宿主句柄、无模型调用、无线程、无定时器、无模块级日志。
模型调用只发生在 :func:`evaluate` 内部，且只经调用方注入的 client（宿主 per-task 工厂现造）
的 ``.chat(system_instruction=..., history=[], user_text=...)`` 发起；本模块**不 import** ``app``、
其它 mod、``google.genai`` 或 ``openai``。

口径：

- **任务卡**：根节点显式 ``type: object`` + ``additionalProperties: false``，``properties`` 中显式
  声明对象型 ``assessment`` 槽位（宿主 ``_require_result_slot`` / ``schema_allows_object_slot`` 口径）。
- **提示词**：严格区分「只读前情 context（仅供理解前因、不重复计分）」与「本次新增双边片段 new」；
  双边视角；零虚构（禁编造线下经历 / 生理感受 / 情绪借口）；只判方向档位，不打绝对分；
  不向模型暴露任何裸数值。
- **结果**：``AgyCliClient.chat()`` 已按 ``result_key`` 解包并返回该槽位的 JSON 文本，槽位可能是
  ``dict`` 或 ``list``，两种都要兼容解包；任何非法 → 放弃本轮 + **1 条 WARNING**，绝不抛给调度线程。
"""
from __future__ import annotations

import json
import logging

logger = logging.getLogger(__name__)

__all__ = (
    "MAX_CONTEXT_CHARS",
    "MAX_MESSAGE_CHARS",
    "MAX_NEW_CHARS",
    "MAX_REASON_CHARS",
    "RESULT_KEY",
    "TASK_TAIL",
    "build_prompt",
    "build_task_card",
    "evaluate",
    "parse_assessment",
)

#: 动态任务卡的结果槽位名（宿主按此键解包）。
RESULT_KEY = "assessment"

#: 任务卡尾部附加文本（宿主 ``tail`` 参数）；本 mod 无需追加，保持空串。
TASK_TAIL = ""

#: 客观原因上限（与 ``climate.apply_assessment`` 的 60 字单行口径一致）。
MAX_REASON_CHARS = 60

#: 单条消息正文上限（超出截断，保留主干）。
MAX_MESSAGE_CHARS = 400
#: 只读前情总字数上限（超出丢弃最早的行）。
MAX_CONTEXT_CHARS = 2000
#: 本次新增片段总字数上限（超出丢弃最早的行）。
MAX_NEW_CHARS = 6000

_ROLES = ("user", "assistant")

_ASSESSMENT_SLOT = {
    "type": "object",
    "additionalProperties": False,
    "required": ["valence", "clinginess", "reason"],
    "properties": {
        "valence": {
            "type": "integer",
            "minimum": -2,
            "maximum": 2,
            "description": "心情方向档位：-2 明显转闷，-1 轻微转闷，0 无变化，1 轻微转暖，2 明显转暖。",
        },
        "clinginess": {
            "type": "integer",
            "minimum": -2,
            "maximum": 2,
            "description": "亲近意愿方向档位：-2 明显收着，-1 轻微收着，0 无变化，1 轻微贴近，2 明显贴近。",
        },
        "reason": {
            "type": "string",
            "maxLength": MAX_REASON_CHARS,
            "description": "不超过 60 字的单行客观原因，只写对话里真实出现的互动事实；方向为 0 时可留空。",
        },
    },
}

_TASK_CARD = {
    "type": "object",
    "additionalProperties": False,
    "required": [RESULT_KEY],
    "properties": {RESULT_KEY: _ASSESSMENT_SLOT},
}

_SYSTEM_INSTRUCTION = (
    "你是对话情绪气候的后台评估器，只做客观方向判断：不写作、不打分、不给回复建议。\n"
    "硬性规则：\n"
    "1. 只依据给出的双边对话文本判断；严禁编造线下经历、生理感受、情绪借口或任何未出现的事实。\n"
    "2. 只判断「本次新增片段」带来的方向变化；「只读前情」仅供理解前因，不重复计分。\n"
    "3. 必须同时看用户与助手双边发言：哪些话已经聊透、哪些回应已经给出，都要算在内。\n"
    "4. valence = 心情方向；clinginess = 亲近意愿方向；取值只能是 -2..2 的整数档位"
    "（-2 明显下降 / -1 轻微下降 / 0 无变化 / 1 轻微上升 / 2 明显上升）。只判方向档位，不打绝对分。\n"
    "5. reason 必须是不超过 60 字的单行客观原因，只写对话里真实出现的互动事实；"
    "任一方向非 0 时不得为空；无明显变化时留空字符串。\n"
    "6. 用户因外界事务倾诉属于信任互动：不得因此拉低心情或粘人度；"
    "只有被敷衍冷落、被推开或主动搭话长期被无视时，粘人度才回落。\n"
    "7. 不做心理诊断，不揣测用户内心，不给任何建议。\n"
    "只输出符合给定 JSON Schema 的结果。"
)


def build_task_card() -> dict:
    """返回一份**新的**任务卡深拷贝（调用方事后改动不会污染模块常量）。"""
    return json.loads(json.dumps(_TASK_CARD, ensure_ascii=False))


def _clean(text: str) -> str:
    """控制字符与换行一律压成空格，保证每条消息渲染成单行。"""
    return "".join(char if char.isprintable() else " " for char in text).strip()


def _render(messages: object, *, limit: int) -> tuple[list[str], int]:
    """把消息序列渲染成单行文本；非法条目跳过，超出总字数上限时丢弃最早的行。"""
    lines: list[str] = []
    try:
        candidates = list(messages) if messages is not None else []
    except TypeError:
        return [], 0
    for message in candidates:
        role = getattr(message, "role", None)
        text = getattr(message, "text", None)
        if role not in _ROLES or not isinstance(text, str):
            continue
        body = _clean(text)
        if not body:
            continue
        if len(body) > MAX_MESSAGE_CHARS:
            body = body[:MAX_MESSAGE_CHARS] + "…"
        msg_id = getattr(message, "msg_id", None)
        ident = f"#{msg_id} " if type(msg_id) is int else ""
        label = "用户" if role == "user" else "我"
        lines.append(f"{ident}{label}：{body}")
    dropped = 0
    total = sum(len(line) for line in lines)
    while lines and total > limit:
        total -= len(lines.pop(0))
        dropped += 1
    return lines, dropped


def build_prompt(*, context: object, new: object, state_view: dict | None = None) -> tuple[str, str]:
    """拼装 ``(system_instruction, user_text)``；``state_view`` 只读取姿态标签与原因，绝不带数值。"""
    context_lines, context_dropped = _render(context, limit=MAX_CONTEXT_CHARS)
    new_lines, new_dropped = _render(new, limit=MAX_NEW_CHARS)

    view = state_view if isinstance(state_view, dict) else {}
    mood = view.get("valence_label")
    clinginess = view.get("clinginess_label")
    reason = view.get("reason")
    posture = "；".join(
        f"{name}：{value}" for name, value in (("心情姿态", mood), ("亲近姿态", clinginess))
        if isinstance(value, str) and value
    ) or "心情姿态：平；亲近姿态：常态"
    cause = reason if isinstance(reason, str) and reason.strip() else "无"

    parts = [
        "【当前气候姿态（仅供参照，不参与计分）】",
        posture,
        f"当前有效客观原因：{cause}",
        "",
        "【只读前情 context（仅供理解前因，不重复计分）】",
        *(context_lines or ["（无）"]),
    ]
    if context_dropped:
        parts.append(f"（前情较早的 {context_dropped} 条已省略）")
    parts.extend(("", "【本次新增双边片段 new（只对这一段计分）】", *(new_lines or ["（无）"])))
    if new_dropped:
        parts.append(f"（新增片段较早的 {new_dropped} 条已省略）")
    parts.extend((
        "",
        "请只针对「本次新增双边片段」给出 valence / clinginess 方向档位与一句客观原因。",
    ))
    return _SYSTEM_INSTRUCTION, "\n".join(parts)


def _warn(reason: str) -> None:
    # 只记原因分类，绝不记录模型返回内容（可能夹带对话原文）。
    logger.warning("mood_climate: background assessment rejected (%s); round abandoned", reason)


def _is_direction(value: object) -> bool:
    return type(value) is int and -2 <= value <= 2


def _validate(candidate: object) -> dict | None:
    if not isinstance(candidate, dict):
        _warn("not-an-object")
        return None
    valence = candidate.get("valence")
    clinginess = candidate.get("clinginess")
    if not _is_direction(valence) or not _is_direction(clinginess):
        _warn("direction-out-of-range")
        return None
    reason = candidate.get("reason")
    if not isinstance(reason, str) or len(reason) > MAX_REASON_CHARS or not reason.isprintable():
        _warn("invalid-reason")
        return None
    reason = reason.strip()
    if (valence or clinginess) and not reason:
        _warn("missing-reason")
        return None
    return {"valence": valence, "clinginess": clinginess, "reason": reason}


def parse_assessment(payload: object) -> dict | None:
    """解包并严格校验模型返回；非法 → ``None`` + 1 条 WARNING，**绝不抛异常**。

    兼容三种形态：``str``（``result_key`` 解包后的 JSON 文本）/ ``dict`` / ``list``
    （仅接受**恰好一个**对象元素，多元素视为歧义放弃）。
    """
    try:
        if isinstance(payload, (bytes, bytearray)):
            payload = payload.decode("utf-8")
        if isinstance(payload, str):
            payload = json.loads(payload)
    except Exception:
        _warn("unparsable-json")
        return None
    if isinstance(payload, list):
        if len(payload) != 1:
            _warn("ambiguous-list")
            return None
        payload = payload[0]
    return _validate(payload)


def evaluate(client: object, *, context: object, new: object, state_view: dict | None = None) -> dict | None:
    """用注入的 client 跑一次评估；调用失败 / 返回非法 → ``None`` + 1 条 WARNING，不抛异常。"""
    if client is None or not callable(getattr(client, "chat", None)):
        _warn("no-client")
        return None
    try:
        system_instruction, user_text = build_prompt(context=context, new=new, state_view=state_view)
        raw = client.chat(system_instruction=system_instruction, history=[], user_text=user_text)
    except Exception as exc:
        _warn(f"call-failed:{type(exc).__name__}")
        return None
    return parse_assessment(raw)
