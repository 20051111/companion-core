"""``life_calendar`` 的纯词表层（CC-11 规则总线注册用），**零 IO / 零日志 / 零 import**。

本模块只提供两类东西：

1. **注册数据**：规则 ID（合法标识符）、追问顺延轮数 ``CARRY_TURNS``（与 ``params`` 默认
   ``carry_turns = 2`` 同一口径）、以及日期 / 星期 / 农历 / 节气 / 节假日与调休 / 倒计时 /
   近期安排七组普通字面词表。全部按**普通词表**交给宿主，由宿主统一做字面安全转义后编译；
   其中节气词表**仅作话题粗筛**，本 Mod 不提供节气判定（仅冬至有日粒度近似），节气请勿据本块推断；
   **本模块内不写任何正则表达式**，也不做任何模式编译。
2. **纯函数** ``mentions_calendar(text)``：供双边视角（用户与 AI 的对话窗口）判断某段文本是否
   已经聊过日期 / 节假日 / 日程，用于被动注入的**当日防复读**。实现为纯子串判断，
   非 ``str`` 一律返回 ``False``。

边界：

- 不 import ``app``、不 import 任何兄弟 mod、不 import 任何第三方库；模块级零副作用
  （import 时不读文件、不写文件、不打日志、不联网）。
- 词表规模受宿主上限约束（单组字面词 ≤ 256 项、每项 ≤ 256 码点、合计 ≤ 8192 码点、
  拒绝空白项）；本模块的并集远低于上限，且全部为非空无空白字符串。
- 词表只负责「话题是否涉及日期 / 日历 / 日程」的粗筛；命中后的零副作用护栏（无关则直接忽略）
  由动态区注入文本承担，本模块不产出任何面向模型的文案。
- 词表刻意**不收**「今天」「明天」这类高频裸词（否则几乎每轮都会命中），只收带问询语义的
  组合（如「今天几号」「明天星期几」「还有几天」）；个人重大事件名称由运行态在绑定规则时
  动态追加，本模块不硬编码任何用户数据。
"""
from __future__ import annotations

__all__ = (
    "RULE_ID",
    "CARRY_TURNS",
    "DATE_KEYWORDS",
    "WEEKDAY_KEYWORDS",
    "LUNAR_KEYWORDS",
    "SOLAR_TERM_KEYWORDS",
    "HOLIDAY_KEYWORDS",
    "COUNTDOWN_KEYWORDS",
    "SCHEDULE_KEYWORDS",
    "RULE_KEYWORDS",
    "mentions_calendar",
)

#: 向宿主规则总线注册的规则 ID（合法标识符：首字符为字母 / 数字 / 下划线，其余可含 ``.`` ``-``）。
RULE_ID = "life_calendar_date"

#: 追问顺延轮数：命中后由宿主统一维护 2 轮窗口，防止用户追问「那下周呢？」时突然失忆。
#: 与 ``modsdata/life_calendar/params.yaml`` 的 ``carry_turns`` 默认值保持一致。
CARRY_TURNS = 2

#: 公历日期问询词表（几号 / 日期 / 阳历）。
DATE_KEYWORDS: tuple[str, ...] = (
    "几号",
    "几月几号",
    "今天几号",
    "明天几号",
    "昨天几号",
    "后天几号",
    "今天日期",
    "明天日期",
    "日期是",
    "现在是几月",
    "哪一天",
    "是哪天",
    "今天是什么日子",
    "什么日子",
    "公历",
    "阳历",
    "日历",
    "翻日历",
    "日期",
)

#: 星期问询词表。
WEEKDAY_KEYWORDS: tuple[str, ...] = (
    "星期",
    "周几",
    "礼拜几",
    "星期几",
    "今天星期",
    "明天星期",
    "今天周几",
    "明天周几",
    "礼拜",
    "周末",
    "工作日",
    "要上班",
    "得上班",
    "上班吗",
)

#: 农历问询词表。
LUNAR_KEYWORDS: tuple[str, ...] = (
    "农历",
    "阴历",
    "农历几",
    "初几",
    "腊月",
    "正月",
    "大年",
    "年初一",
    "除夕",
    "春节",
    "元宵",
    "端午",
    "中秋",
    "重阳",
    "七夕",
    "腊八",
    "闰月",
)

#: 节气词表（节气仅作话题粗筛；本 Mod 不提供节气判定（仅冬至有日粒度近似），节气请勿据本块推断）。
SOLAR_TERM_KEYWORDS: tuple[str, ...] = (
    "节气",
    "立春",
    "雨水",
    "惊蛰",
    "春分",
    "清明",
    "谷雨",
    "立夏",
    "小满",
    "芒种",
    "夏至",
    "小暑",
    "大暑",
    "立秋",
    "处暑",
    "白露",
    "秋分",
    "寒露",
    "霜降",
    "立冬",
    "小雪",
    "大雪",
    "冬至",
    "小寒",
    "大寒",
)

#: 法定节假日与调休补班词表。
HOLIDAY_KEYWORDS: tuple[str, ...] = (
    "节假日",
    "法定节假日",
    "放假",
    "放假安排",
    "什么时候放假",
    "哪天放假",
    "放几天",
    "放多少天",
    "调休",
    "补班",
    "连休",
    "假期",
    "收假",
    "休息日",
    "元旦",
    "国庆",
    "国庆节",
    "劳动节",
    "清明节",
    "端午节",
    "中秋节",
    "春节假期",
    "年假",
)

#: 倒计时词表（离某节日 / 某事件还有几天）。
COUNTDOWN_KEYWORDS: tuple[str, ...] = (
    "倒计时",
    "还有几天",
    "还有多少天",
    "还有多久",
    "差几天",
    "距离",
    "距今",
    "几天后",
    "几天之后",
    "多少天后",
    "多久之后",
    "倒数",
)

#: 近期安排 / 个人重大事件词表。
SCHEDULE_KEYWORDS: tuple[str, ...] = (
    "近期安排",
    "近期有什么",
    "最近有什么安排",
    "最近安排",
    "有什么安排",
    "安排",
    "日程",
    "行程",
    "计划表",
    "纪念日",
    "生日",
    "周年",
    "考试",
    "答辩",
    "面试",
    "出差",
    "旅行",
    "旅游",
    "搬家",
    "重要日子",
    "大日子",
    "里程碑",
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


#: 注册用的完整词表（七组去重并集）；顺序稳定，元素均为非空、无空白的字面词。
RULE_KEYWORDS: tuple[str, ...] = _dedupe((
    DATE_KEYWORDS,
    WEEKDAY_KEYWORDS,
    LUNAR_KEYWORDS,
    SOLAR_TERM_KEYWORDS,
    HOLIDAY_KEYWORDS,
    COUNTDOWN_KEYWORDS,
    SCHEDULE_KEYWORDS,
))


def mentions_calendar(text: object) -> bool:
    """文本中是否出现任一日历 / 日程相关词（纯子串判断）。

    - 非 ``str``（含 ``None``、数字、字节串等）一律返回 ``False``，绝不抛异常；
    - 空串自然返回 ``False``；
    - 不做大小写归一、不做正则匹配、不做任何 IO。
    """
    if not isinstance(text, str) or not text:
        return False
    return any(word in text for word in RULE_KEYWORDS)
