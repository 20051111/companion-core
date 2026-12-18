"""夜间任务卡的事件协议与来源核验；不持有注册器或对话窗口。"""


def completion_event(period: str, task: str) -> str:
    """周期任务完成事件的公开命名约定：on_<周期>_<任务>_done。"""
    return f"on_{period}_{task}_done"


DIGEST_DONE = completion_event(period="night", task="digest")


def register_card(register, card: dict) -> bool:
    """只接受公开三参数注册器明确确认的卡。"""
    return register(card["slot"], card["prompt_fragment"], card["schema"]) is True


def verified_actions(payload: dict, slot: str, view, normalize_actions) -> tuple[dict, ...]:
    """先按本批游标校验，再排除助手、空正文和已退出窗口的来源。"""
    slots = payload.get("slots")
    dropped = payload.get("dropped", ())
    if not isinstance(slots, dict) or slot not in slots:
        return ()
    if not isinstance(dropped, (list, tuple)) or slot in dropped:
        return ()
    actions = normalize_actions(slots[slot], payload.get("start_id"), payload.get("end_id"))
    if not actions:
        return ()

    user_ids = set()
    for row in view.active_window():
        if isinstance(row, dict):
            ident, role, text = row.get("msg_id"), row.get("role"), row.get("text")
        else:
            ident, role, text = row.msg_id, row.role, row.text
        if type(ident) is int and role == "user" and isinstance(text, str) and text.strip():
            user_ids.add(ident)
    return tuple(action for action in actions if action["source_msg_id"] in user_ids)
