"""``sleep_rhythm`` 的纯词表层（CC-11 规则总线注册用 + 显式道别 / 睡前判定），**零 IO / 零日志**。

本模块只提供两类东西：

1. **注册数据**：规则 ID、追问顺延轮数 ``CARRY_TURNS``，以及「显式道别 / 收尾词」与
   「睡前相关词」两组普通字面词表。全部按**普通词表**交给宿主，由宿主统一做字面安全转义后编译；
   **本模块内不写任何正则表达式**，也不做任何模式编译。
2. **纯函数**（全部基于 ``str`` 子串判断，非 ``str`` 一律安全返回 ``False`` / 空结果）：
   :func:`is_farewell`（单侧是否出现显式道别 / 收尾）、:func:`bilateral_farewell`（双边是否都已道别）、
   :func:`is_farewell_echo`（是否只是对昨晚道别的礼貌短回声）、:func:`has_substance`（是否有实质内容）、
   :func:`pending_has_substance`（整段积压是否含实质内容）、:func:`mentions_sleep`（是否聊到睡眠话题）。

边界：

- 不 import ``app``、不 import 任何兄弟 mod、不 import 任何第三方库；模块级零副作用
  （import 时不读文件、不写文件、不打日志、不联网、不读系统时间）。
- 词表规模受宿主上限约束（单组字面词 ≤ 256 项、每项 ≤ 256 码点、合计 ≤ 8192 码点、
  拒绝空白项）；本模块的并集远低于上限，且全部为非空无空白字符串。
- 词表只负责「是否出现显式道别 / 是否聊到睡眠」的粗筛；命中后的行为（软加速缓冲、
  是否请求补课、是否抑制重复晚安）由 ``engine`` 依据客观状态裁决，本模块不产出任何面向模型的文案，
  也**不判定**「用户是不是真的去睡了」——只认字面出现过的收尾词。
- **零虚构编造**：本模块不产出任何文本、不含任何生理感受或线下经历描述。
"""
from __future__ import annotations

__all__ = (
    "RULE_ID",
    "CARRY_TURNS",
    "FAREWELL_KEYWORDS",
    "SLEEP_TOPIC_KEYWORDS",
    "RULE_KEYWORDS",
    "ECHO_MAX_CHARS",
    "is_farewell",
    "bilateral_farewell",
    "is_farewell_echo",
    "has_substance",
    "pending_has_substance",
    "mentions_sleep",
)

#: 向宿主规则总线注册的规则 ID（合法标识符：首字符为字母 / 数字 / 下划线，其余可含 ``.`` ``-``）。
RULE_ID = "sleep_rhythm_farewell"

#: 追问顺延轮数：命中后由宿主统一维护 1 轮窗口（道别话题不需要长顺延，避免误伤正常聊天）。
CARRY_TURNS = 1

#: 判定「纯礼貌道别回声」的最大长度（码点）：超过该长度一律视为有实质内容。
ECHO_MAX_CHARS = 16

#: 显式道别 / 正式收尾词表（睡前软加速与「双边已道别」判定用）。
FAREWELL_KEYWORDS: tuple[str, ...] = (
    "晚安",
    "晚安啦",
    "晚安哦",
    "好梦",
    "睡了",
    "我睡了",
    "先睡了",
    "去睡了",
    "睡觉了",
    "该睡了",
    "早点睡",
    "快去睡",
    "休息了",
    "先休息",
    "不聊了",
    "先不聊",
    "明天见",
    "明早见",
    "下次聊",
    "下线",
    "我先下了",
    "睡了睡了",
)

#: 睡前 / 作息相关话题词表（仅作话题粗筛，供按需匹配与调试透视）。
SLEEP_TOPIC_KEYWORDS: tuple[str, ...] = (
    "困不困",
    "困了",
    "睡不着",
    "失眠",
    "熬夜",
    "通宵",
    "作息",
    "睡眠",
    "几点睡",
    "睡了吗",
    "起床",
    "醒了",
    "早安",
    "早呀",
    "午睡",
    "补觉",
    "睡够",
    "没睡好",
)


def _dedupe(groups: tuple[tuple[str, ...], ...]) -> tuple[str, ...]:
    """按首次出现顺序合并去重（纯计算，保持稳定顺序便于审阅与回归）。"""
    merged: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for word in group:
            if word not in seen:
                seen.add(word)
                merged.append(word)
    return tuple(merged)


#: 注册用的完整词表（两组去重并集）；顺序稳定，元素均为非空、无空白的字面词。
RULE_KEYWORDS: tuple[str, ...] = _dedupe((FAREWELL_KEYWORDS, SLEEP_TOPIC_KEYWORDS))


def _text(value: object) -> str:
    """只接受真正的 ``str``；其余一律视为空串（绝不抛异常、绝不类型强转）。"""
    return value if type(value) is str else ""


def is_farewell(text: object) -> bool:
    """文本中是否出现显式道别 / 正式收尾词（纯子串判断；非 ``str`` 一律 ``False``）。"""
    value = _text(text)
    if not value:
        return False
    return any(word in value for word in FAREWELL_KEYWORDS)


def bilateral_farewell(user_text: object, ai_text: object) -> bool:
    """**双边**是否都已出现显式道别（LINKAGE.md 裁决 3：双边已道别 > 入睡主动晚安）。

    只有两侧都出现过收尾词才算「已道别」；单侧道别（例如只有 AI 说过晚安）不算，
    以免把用户尚未回应的一次收尾误判成对话已经结束。
    """
    return is_farewell(user_text) and is_farewell(ai_text)


def is_farewell_echo(text: object) -> bool:
    """是否只是对昨晚道别的**礼貌短回声**（如「晚安」「好梦」）。

    判定口径：出现显式道别词，且去空白后长度不超过 :data:`ECHO_MAX_CHARS`。
    超过该长度一律按有实质内容处理（宁可补课，不可漏掉真留言）。
    """
    value = _text(text).strip()
    if not value or len(value) > ECHO_MAX_CHARS:
        return False
    return is_farewell(value)


def has_substance(text: object) -> bool:
    """文本是否有实质内容：非空且不是纯礼貌道别回声。"""
    value = _text(text).strip()
    if not value:
        return False
    return not is_farewell_echo(value)


def pending_has_substance(texts: object) -> bool:
    """整段离线积压是否含实质内容；只要有一条非道别回声即视为有实质积压。

    非序列入参（含 ``None`` / ``str`` / 映射）一律返回 ``False``（由上层退回保守处理）。
    """
    if not isinstance(texts, (tuple, list)):
        return False
    return any(has_substance(item) for item in texts)


def mentions_sleep(text: object) -> bool:
    """文本是否聊到睡眠 / 作息话题（纯子串判断；非 ``str`` 一律 ``False``）。"""
    value = _text(text)
    if not value:
        return False
    return any(word in value for word in RULE_KEYWORDS)
