"""个人重大事件的夜间任务卡与纯数据校验。"""
from datetime import date

_ACTIONS = ("add", "reschedule", "cancel")
_PROMPT = (
    "通读双边对话，只提取本批用户亲自确认的个人重大事件，排除助手建议、琐碎日常和不确定事项。"
    "按消息顺序列出 actions：新增 add、改期 reschedule、取消 cancel；同一事件沿用简短 name，"
    "source_msg_id 填对应用户原消息 # 后的编号。新增和改期须有明确日期或时间段，"
    "明确相对日期以原消息日期为基准换算，不猜日期。日期用 YYYY-MM-DD，date 为新起日，"
    "end_date 为区间止日，改期或取消的原起日填 old_date；未知或不适用的日期填空字符串。"
    "无结果返回空数组 actions=[]。"
)


def build_card() -> dict:
    """每次生成独立的封闭对象声明，供夜间总线注册。"""
    fields = {
        "action": {"type": "string", "enum": list(_ACTIONS)},
        "name": {"type": "string", "minLength": 1, "maxLength": 64},
        "date": {"type": "string"},
        "end_date": {"type": "string"},
        "old_date": {"type": "string"},
        "source_msg_id": {"type": "integer", "minimum": 1},
    }
    item = {
        "type": "object", "additionalProperties": False,
        "properties": fields, "required": list(fields),
    }
    return {
        "slot": "life_calendar",
        "prompt_fragment": _PROMPT,
        "schema": {
            "type": "object", "additionalProperties": False,
            "properties": {"actions": {"type": "array", "items": item}},
            "required": ["actions"],
        },
    }


def _valid_date(value: object) -> bool:
    if not isinstance(value, str):
        return False
    if not value:
        return True
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def normalize_actions(slot: object, start_id: int, end_id: int) -> tuple[dict, ...]:
    """只收原游标之后至新水位（含）的动作；来源角色与旧事件唯一性由调用方核验。"""
    if type(start_id) is not int or type(end_id) is not int or not 0 <= start_id < end_id:
        return ()
    items = slot.get("actions") if isinstance(slot, dict) else None
    if not isinstance(items, list):
        return ()

    accepted = []
    for item in items:
        if not isinstance(item, dict):
            continue
        action = item.get("action")
        name = item.get("name")
        source = item.get("source_msg_id")
        if action not in _ACTIONS or not isinstance(name, str) or not 1 <= len(name.strip()) <= 64:
            continue
        if type(source) is not int or not start_id < source <= end_id:
            continue
        start = item.get("date", "")
        end = item.get("end_date", "")
        old = item.get("old_date", "")
        if not all(_valid_date(day) for day in (start, end, old)):
            continue
        if action != "cancel" and not start:
            continue
        if end and (not start or end < start):
            continue
        if action == "cancel":
            # 若只给出 date，也保留这条匹配约束，不能退化为按名称取消。
            if old and start and old != start:
                continue
            old, start, end = old or start, "", ""
        accepted.append({
            "action": action, "name": name.strip(), "source_msg_id": source,
            "date": start, "end_date": end, "old_date": old,
        })
    return tuple(accepted)
