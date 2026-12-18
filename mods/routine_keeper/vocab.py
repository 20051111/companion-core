"""``routine_keeper`` 的托付意图与周期习惯词表（纯数据、纯函数）。

规则只声明 ``keywords``，字面转义、编译、顺延和历史扫描全部交给宿主 CC-11。
本模块不导入宿主、不调用模型、不做 IO，也不自行实现一套规则匹配器。
"""
from __future__ import annotations

import re

__all__ = (
    "CARRY_TURNS",
    "CREATE_RULE_ID",
    "MODIFY_RULE_ID",
    "PAUSE_RULE_ID",
    "CANCEL_RULE_ID",
    "COMPLETE_RULE_ID",
    "HABIT_RULE_PREFIX",
    "INTENT_RULES",
    "INTENT_RULE_IDS",
    "HABIT_PRESETS",
    "HABIT_VOCABULARY",
    "HABIT_ALIASES",
    "clean_associated_words",
    "intent_rule_specs",
    "literal_rule",
    "habit_keywords",
    "habit_rule",
)

CARRY_TURNS = 3
CREATE_RULE_ID = "routine_keeper_create"
MODIFY_RULE_ID = "routine_keeper_modify"
PAUSE_RULE_ID = "routine_keeper_pause"
CANCEL_RULE_ID = "routine_keeper_cancel"
COMPLETE_RULE_ID = "routine_keeper_complete"
HABIT_RULE_PREFIX = "routine_keeper_habit."

# 托付词必须有“请对方做事”的含义；裸词“提醒”“早起”“背单词”不足以建卡。
CREATE_KEYWORDS: tuple[str, ...] = (
    "提醒我", "提醒我一下", "记得提醒我", "到时提醒我", "到时候提醒我",
    "准时提醒我", "到点提醒我", "定时提醒我", "别忘了提醒我", "能否提醒我",
    "能不能提醒我", "可以提醒我", "请你提醒我", "帮我提醒", "给我设个提醒",
    "帮我设提醒", "设一个提醒", "设个提醒", "叫我", "记得叫我", "到点叫我",
    "到时叫我", "到时候叫我", "准时叫我", "明早叫我", "明早喊我", "喊我",
    "记得喊我", "到点喊我", "督促我", "监督我", "提醒我打卡", "叫我打卡",
    "帮我记着", "替我记着", "通知我", "到时通知我", "到时候通知我",
)

MODIFY_KEYWORDS: tuple[str, ...] = (
    "修改提醒", "改一下提醒", "改下提醒", "调整提醒", "改提醒时间",
    "修改提醒时间", "调整提醒时间", "提醒改到", "提醒改成", "把提醒改",
    "换个时间提醒", "重新设置提醒", "重设提醒", "提醒改期", "推迟提醒",
    "提前提醒", "修改习惯", "调整习惯", "改一下习惯", "习惯改到",
    "把时间改到", "改到几点", "改到明天", "改到今天", "改到后天",
)

PAUSE_KEYWORDS: tuple[str, ...] = (
    "暂停提醒", "暂停这个提醒", "暂停习惯", "暂停督促", "暂停监督",
    "暂停打卡", "先别提醒", "暂时别提醒", "先不用提醒", "暂时不用提醒",
    "先别叫我", "暂时别叫我", "停一停提醒", "提醒先停", "习惯先停",
    "恢复提醒", "恢复这个提醒", "恢复习惯", "恢复这个习惯", "继续提醒我", "继续督促我",
)

CANCEL_KEYWORDS: tuple[str, ...] = (
    "取消提醒", "取消这个提醒", "删除提醒", "删掉提醒", "移除提醒",
    "停止提醒", "终止提醒", "不用提醒", "别提醒", "不再需要提醒",
    "取消习惯", "删除习惯", "停止习惯", "不用督促", "别督促我",
    "不用监督", "别监督我", "不用叫我", "别叫我", "取消闹钟",
)

# 完成规则是管理意图快筛，不代表真的完成；仍须由结构化分析确认目标与事实。
COMPLETE_KEYWORDS: tuple[str, ...] = (
    "标记完成", "标记为完成", "设为完成", "设为已完成", "打卡完成",
    "完成打卡", "已打卡", "今天已打卡", "这个习惯完成", "习惯已完成",
    "提醒的事做完", "提醒的事情做完", "这件事完成了", "这件事做完了",
    "已经做完了", "已经完成", "我跑完了", "我运动完了", "已经背完",
    "今天已完成", "不用催了已经做", "做完了不用提醒",
)


def _intent_spec(rule_id: str, keywords: tuple[str, ...]) -> dict[str, object]:
    return {"rule_id": rule_id, "keywords": keywords, "carry_turns": CARRY_TURNS}


INTENT_RULES: tuple[dict[str, object], ...] = (
    _intent_spec(CREATE_RULE_ID, CREATE_KEYWORDS),
    _intent_spec(MODIFY_RULE_ID, MODIFY_KEYWORDS),
    _intent_spec(PAUSE_RULE_ID, PAUSE_KEYWORDS),
    _intent_spec(CANCEL_RULE_ID, CANCEL_KEYWORDS),
    _intent_spec(COMPLETE_RULE_ID, COMPLETE_KEYWORDS),
)
INTENT_RULE_IDS = frozenset(spec["rule_id"] for spec in INTENT_RULES)

# 常见习惯的预制词只负责一级“相关话题”预检；是否完成由二级双边核查判定。
# 因而“跑鞋”“打算跑”等可以是线索，但绝不能仅凭字面命中就记成完成。
HABIT_PRESETS: dict[str, tuple[str, ...]] = {
    "运动": (
        "运动", "锻炼", "健身", "撸铁", "跑步", "晨跑", "夜跑", "游泳",
        "跑完", "练完", "运动完", "健身完", "做完运动", "运动打卡", "锻炼打卡",
        "活动身体", "有氧", "无氧", "打球", "瑜伽", "骑行", "跳绳",
    ),
    "力量训练": (
        "力量训练", "力量练习", "撸铁", "举铁", "负重训练", "抗阻训练", "无氧训练",
        "俯卧撑", "深蹲", "硬拉", "卧推", "引体向上", "练腿", "练背", "练胸",
        "练完", "训练完", "健身房", "器械训练",
    ),
    "跑步": (
        "跑步", "慢跑", "晨跑", "夜跑", "跑完", "跑完了", "跑步打卡", "户外跑",
        "跑步机", "五公里", "5公里", "公里跑", "配速", "跑鞋", "跑前热身", "跑后拉伸",
    ),
    "阅读": (
        "阅读", "读书", "看书", "读完", "看完书", "阅读完", "读书打卡", "阅读打卡",
        "页书", "章节", "纸质书", "电子书", "小说", "听书", "读书笔记", "书评",
    ),
    "英语单词": (
        "英语单词", "背单词", "单词", "背完单词", "记单词", "词汇", "单词打卡",
        "英语打卡", "词根", "例句", "复习单词", "百词斩", "墨墨背单词", "不背单词",
    ),
    "学习": (
        "学习", "复习", "预习", "刷题", "做题", "学完", "复习完", "练习",
        "课程", "网课", "课本", "错题", "学习打卡", "自习", "专注学习", "学习计划",
    ),
    "喝水": (
        "喝水", "饮水", "喝了水", "喝完水", "一杯水", "温水", "补水", "水分",
        "水杯", "水壶", "喝点水", "喝杯水", "喝水打卡",
    ),
    "早睡早起": (
        "早睡早起", "早睡", "早起", "早点睡", "早点起", "按时睡", "按时起",
        "睡觉了", "起床了", "睡醒了", "不熬夜", "作息", "规律作息", "晨练",
    ),
    "按时服药": (
        "按时服药", "按时吃药", "吃药", "服药", "吃过药", "吃了药", "吃完药",
        "用药", "药片", "药物", "剂量", "服药打卡",
    ),
    "拉伸": (
        "拉伸", "伸展", "拉筋", "拉完筋", "拉伸完", "柔韧性", "拉伸打卡",
        "肩颈拉伸", "腿部拉伸", "跑后拉伸", "睡前拉伸",
    ),
    "正念冥想": (
        "正念冥想", "正念", "冥想", "静坐", "呼吸练习", "冥想完", "冥想打卡",
        "观呼吸", "身体扫描", "放松练习",
    ),
    "记录日记": (
        "记录日记", "写日记", "日记", "写完日记", "日记打卡", "手帐", "手账",
        "今日记录", "复盘日记", "心情日记", "晨间笔记",
    ),
    "练习乐器": (
        "练习乐器", "练琴", "练完琴", "乐器练习", "弹琴", "钢琴", "吉他",
        "小提琴", "尤克里里", "古筝", "架子鼓", "音阶", "练习曲", "乐器打卡",
    ),
    "牙线清洁": (
        "牙线清洁", "用牙线", "牙线", "剔牙", "清洁牙缝", "冲牙器", "水牙线",
        "牙线棒", "牙齿清洁", "口腔清洁",
    ),
    "做家务": (
        "做家务", "家务", "打扫卫生", "收拾房间", "整理房间", "扫地", "拖地",
        "洗碗", "洗衣服", "晾衣服", "倒垃圾", "整理书桌", "家务打卡",
    ),
}
HABIT_VOCABULARY = HABIT_PRESETS
HABIT_ALIASES: dict[str, str] = {
    "锻炼": "运动", "健身": "运动", "运动锻炼": "运动", "撸铁": "力量训练",
    "举铁": "力量训练", "慢跑": "跑步", "夜跑": "跑步", "晨跑": "跑步",
    "读书": "阅读", "看书": "阅读", "背单词": "英语单词", "记单词": "英语单词",
    "单词": "英语单词", "复习": "学习", "刷题": "学习", "饮水": "喝水",
    "早睡": "早睡早起", "早起": "早睡早起", "作息": "早睡早起",
    "吃药": "按时服药", "服药": "按时服药", "冥想": "正念冥想",
    "写日记": "记录日记", "日记": "记录日记", "练琴": "练习乐器",
    "牙线": "牙线清洁", "打扫房间": "做家务", "收拾房间": "做家务",
}

_HOST_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}\Z")
_MAX_WORDS = 256
_MAX_WORD_CHARS = 256
_MAX_TOTAL_CHARS = 8192


def clean_associated_words(*groups: object) -> tuple[str, ...]:
    """清洗并按首次出现顺序合并词表；集合先排序，保证输出可复核。

    只去掉首尾/折叠空白并过滤空项、非字符串与超长项，不解释或转义 ``C++``、
    ``(剧场版)``、``[未完]`` 等正文。返回的元组可直接交给宿主按字面词编译。
    """
    result: list[str] = []
    seen: set[str] = set()
    total = 0
    for group in groups:
        if type(group) is str:
            items = (group,)
        elif type(group) in (list, tuple, set, frozenset):
            items = tuple(sorted(group)) if type(group) in (set, frozenset) else group
        else:
            continue
        for item in items:
            if type(item) is not str:
                continue
            word = " ".join(item.split())
            folded = word.casefold()
            if not word or len(word) > _MAX_WORD_CHARS or folded in seen:
                continue
            if len(result) >= _MAX_WORDS or total + len(word) > _MAX_TOTAL_CHARS:
                continue
            seen.add(folded)
            result.append(word)
            total += len(word)
    return tuple(result)


def intent_rule_specs() -> tuple[dict[str, object], ...]:
    """返回可展开给 ``RuleHandle.register`` 的独立规则字典。"""
    return tuple(literal_rule(spec["rule_id"], spec["keywords"],
                              carry_turns=spec["carry_turns"]) for spec in INTENT_RULES)


def literal_rule(rule_id: object, words: object, *, carry_turns: object = 0) -> dict[str, object]:
    """构造一条纯字面规则；非法 ID、顺延窗口或空词表明确报 ``ValueError``。"""
    if type(rule_id) is not str or _HOST_ID.fullmatch(rule_id) is None:
        raise ValueError("invalid routine rule id")
    if type(carry_turns) is not int or not 0 <= carry_turns <= 100:
        raise ValueError("invalid carry window")
    keywords = clean_associated_words(words)
    if not keywords:
        raise ValueError("a literal rule needs at least one word")
    return {"rule_id": rule_id, "keywords": keywords, "carry_turns": carry_turns}


def habit_keywords(subject: object, generated: object = ()) -> tuple[str, ...]:
    """事项本名 + 命中的预制详尽词表 + 模型关联词，稳定清洗去重。"""
    name = " ".join(subject.split()) if type(subject) is str else ""
    canonical = HABIT_ALIASES.get(name, name)
    presets = [words for key, words in HABIT_PRESETS.items()
               if key == canonical or (key and key in name)]
    return clean_associated_words(name, *presets, generated)


def habit_rule(reminder_id: object, subject: object, generated: object = ()) -> dict[str, object]:
    """为一个周期习惯构造热更新用字面规则；规则 ID 仍受宿主 64 字符上限约束。"""
    if type(reminder_id) is not str:
        raise ValueError("invalid reminder id")
    return literal_rule(HABIT_RULE_PREFIX + reminder_id, habit_keywords(subject, generated))
