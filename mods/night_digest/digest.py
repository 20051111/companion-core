"""夜间反刍默认提示词骨架、模型调用与阶段印象规范化。

只有 :func:`run_group` 会调用注入的 client；它只能由 CC-07 队列任务调用。本模块绝不自行
创建模型客户端，也不 import ``app``、其它 Mod 或模型 SDK。提示词始终把用户与助手双边
原文一并交给模型，并明确禁止虚构线下事实、情绪借口和心理诊断。
"""
from __future__ import annotations

import logging
import time
from typing import Iterable

from .cards import (
    DigestCard,
    GroupResult,
    RESULT_KEY,
    TASK_TAIL,
    count_sentences,
    normalize_impression,
    parse_group_result,
)

logger = logging.getLogger(__name__)

__all__ = (
    "GUARDRAIL", "MAX_MESSAGE_CHARS", "MAX_NEW_CHARS", "build_prompt", "count_sentences",
    "normalize_impression", "render_dynamic_block", "run_group",
)

MAX_MESSAGE_CHARS = 500
MAX_NEW_CHARS = 18000

GUARDRAIL = (
    "仅作心里有数的背景底色，切忌主动提起、切忌反复复读或像心理医生般生硬关心；"
    "仅在当前话题自然相关时顺势承接。不得据此揣测或诊断心理，不得编造未发生的经历、感受或借口。"
)

_SYSTEM = (
    "你是夜间对话整理器，只做客观、克制的跨天归纳和结构化提取，不生成给用户发送的消息。\n"
    "硬性纪律：\n"
    "1. 必须同时阅读用户与助手的双边对话，分清已聊透的话题、已经给出的回应和未完成的约定。\n"
    "2. 只写文本中真实出现的事实；区分事实、计划、假设与玩笑，严禁编造线下经历、物理动作、"
    "生理感受、情绪借口或任何外部事实。\n"
    "3. 不做心理诊断，不揣测潜意识、人格或病因；只归纳可从多次对话直接观察到的跨天脉络。\n"
    "4. impression 滚动覆盖旧印象：保留最近 3–5 日仍有连续意义的客观脉络，旧线索自然淡出，"
    "不写单日流水账；严格 2–4 句。没有明显跨天脉络时必须返回空字符串，不能硬凑。\n"
    "5. 各外部槽位彼此独立，严格按各自提示词和 Schema 输出；没有依据时返回该 Schema 允许的"
    "空对象/空数组，不得为了填满字段而猜测。只输出符合给定 JSON Schema 的 JSON。"
)


def _clean(text: str) -> str:
    return "".join(char if char.isprintable() else " " for char in text).strip()


def _render(messages: object, *, limit: int = MAX_NEW_CHARS) -> tuple[list[str], int]:
    try:
        candidates = list(messages) if messages is not None else []
    except (TypeError, ValueError):
        return [], 0
    lines = []
    for message in candidates:
        role = getattr(message, "role", None)
        text = getattr(message, "text", None)
        if role not in ("user", "assistant") or not isinstance(text, str):
            continue
        body = _clean(text)
        if not body:
            continue
        if len(body) > MAX_MESSAGE_CHARS:
            body = body[:MAX_MESSAGE_CHARS] + "…"
        stamp = getattr(message, "ts", None)
        day = ""
        if type(stamp) in (int, float):
            try:
                day = time.strftime("%Y-%m-%d ", time.localtime(stamp))
            except (OverflowError, OSError, ValueError):
                day = ""
        ident = getattr(message, "msg_id", None)
        prefix = f"#{ident} " if type(ident) is int else ""
        label = "用户" if role == "user" else "助手"
        lines.append(f"{day}{prefix}{label}：{body}")
    total = sum(len(line) for line in lines)
    dropped = 0
    while lines and total > limit:
        total -= len(lines.pop(0))
        dropped += 1
    return lines, dropped


def build_prompt(
    *,
    new: object,
    old_impression: str = "",
    cards: Iterable[DigestCard] = (),
    history: Iterable[str] = (),
) -> tuple[str, str]:
    """拼装 ``(system_instruction, user_text)``，旧印象仅用于滚动覆盖、不当作新增事实。"""
    lines, dropped = _render(new)
    old = old_impression.strip() if isinstance(old_impression, str) else ""
    parts = [
        "【旧阶段印象（仅供滚动覆盖，不是本次新增事实）】",
        old or "（无）",
        "",
        "【此前精简日结（仅供跨天衔接）】",
        *([item for item in history if isinstance(item, str) and item.strip()] or ["（无）"]),
        "",
        "【本次游标后的新增双边对话（唯一新增事实来源）】",
        *(lines or ["（无）"]),
    ]
    if dropped:
        parts.append(f"（窗口内最早的 {dropped} 条因篇幅上限省略；不得臆造其内容）")
    parts.extend(("", "【本体任务 impression】", _SYSTEM.split("硬性纪律：", 1)[1]))
    group = tuple(cards)
    for card in group:
        parts.extend(("", f"【外部任务卡槽位 {card.slot}】", card.prompt_fragment))
    parts.extend((
        "",
        "请在 result.impression 返回滚动后的近 3–5 日客观阶段印象，严格 2–4 句；"
        "无明显脉络则为空字符串。各外部槽位结果放在 result.<slot> 中，互不补写。",
    ))
    return _SYSTEM, "\n".join(parts)


def render_dynamic_block(impression: object) -> tuple[str, ...]:
    """阶段印象只走动态区；无脉络或非法句数一律零注入。"""
    normalized = normalize_impression(impression)
    if not normalized:
        return ()
    return (f"近几日客观阶段印象：{normalized}\n{GUARDRAIL}",)


def run_group(
    client: object,
    *,
    new: object,
    old_impression: str,
    cards: Iterable[DigestCard],
    history: Iterable[str] = (),
) -> GroupResult | None:
    """在队列内调用一次模型；调用异常/整体非法返回 ``None``，单卡错误由解包层隔离。"""
    if client is None or not callable(getattr(client, "chat", None)):
        logger.warning("night_digest: no background client; digest group abandoned")
        return None
    group = tuple(cards)
    try:
        system_instruction, user_text = build_prompt(
            new=new, old_impression=old_impression, cards=group, history=history,
        )
        raw = client.chat(system_instruction=system_instruction, history=[], user_text=user_text)
    except Exception as exc:
        logger.warning("night_digest: background call failed (%s); group abandoned", type(exc).__name__)
        return None
    return parse_group_result(raw, group)
