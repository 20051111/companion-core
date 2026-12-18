"""``shared_shelf`` 夜间任务卡与纯数据校验。

本模块只做两件事，**模块级零 IO、零 import ``app`` / 兄弟 mod**：

- :func:`build_card` —— 生成挂给 ``night_digest`` 的外部任务卡声明
  ``{slot, prompt_fragment, schema}``（每次调用都返回全新对象）；
- :func:`normalize_items` —— 对回传槽位做**纯数据**校验（只收本批游标区间内的用户真实条目）。

口径：

- **零虚构**：只记录用户真实提到并明确表态 / 明确放进想看待玩的作品；词条只允许客观描述，
  不做评价、剧情、评分或「我们一起看过」这类未发生经历的补全；不确定就不写。
- **不做猜测补全**：标题缺失 / 超长、类别或状态非法、来源编号不在本批区间 → 整条丢弃；
  词条缺失 / 超长 → 词条置空（交由写入层保留旧词条），绝不编造。
- **正常错误处理**：非法输入一律静默丢弃，不抛异常、不写盘、不打日志。
"""
from __future__ import annotations

import importlib

#: 本 Mod 在 ``night_digest`` 任务卡里的槽位名。
SLOT = "shared_shelf"

#: 提取提示词片段（纯常量文本，≤1600 字符、可打印，不含任何用户数据）。
_PROMPT = (
    "通读本批双边对话，只提取用户真实提到并明确表态，或明确放进想看/待玩的作品"
    "（书 / 电影 / 剧 / 番 / 游戏 / 音乐）。每条给出：作品全称 title；"
    "2–4 个常用别名 aliases（剔除日常通用词，也不要重复作品全称本身）；"
    "类别 category（book / movie / series / anime / game / music）；"
    "状态 status（watching 在看在玩 / finished 已完成 / dropped 弃坑 / wishlist 想看待玩）；"
    "一句话客观精炼词条 note（只写对话里真实出现过的客观描述）；"
    "source_msg_id 填对应用户原消息 # 后的编号。同一作品只出一条，状态与词条以本批最新表态为准。"
    "严禁编造评价、剧情、评分或「我们一起看过」这类未发生的经历；"
    "没点名、只是路过或拿不准的一律不写。无结果返回空数组 items=[]。"
)

# —— 任务卡 Schema 的字符串长度上限（略宽于书架层硬上限，避免模型略超长时整槽被丢弃） ——
_SCHEMA_TITLE_MAX = 160
_SCHEMA_ALIAS_MAX = 60
_SCHEMA_NOTE_MAX = 300
_SCHEMA_TOKEN_MAX = 24

_FALLBACK_PACKAGE = "mods.shared_shelf"

#: 同包 ``shelf`` 模块缓存（模块级只放空字典，零调用）。
_SHELF_CACHE: dict[str, object] = {}


def _shelf():
    """延迟取用同包 ``shelf`` 模块（模块级零 import 副作用）。"""
    cached = _SHELF_CACHE.get("shelf")
    if cached is not None:
        return cached
    package = __name__.rsplit(".", 1)[0] if "." in __name__ else _FALLBACK_PACKAGE
    try:
        module = importlib.import_module(f"{package}.shelf")
    except Exception:
        module = importlib.import_module(f"{_FALLBACK_PACKAGE}.shelf")
    _SHELF_CACHE["shelf"] = module
    return module


def build_card() -> dict:
    """每次生成独立的封闭对象声明，供夜间总线注册。"""
    fields = {
        "title": {"type": "string", "minLength": 1, "maxLength": _SCHEMA_TITLE_MAX},
        "aliases": {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": _SCHEMA_ALIAS_MAX},
        },
        "category": {"type": "string", "minLength": 1, "maxLength": _SCHEMA_TOKEN_MAX},
        "status": {"type": "string", "minLength": 1, "maxLength": _SCHEMA_TOKEN_MAX},
        "note": {"type": "string", "maxLength": _SCHEMA_NOTE_MAX},
        "source_msg_id": {"type": "integer", "minimum": 1},
    }
    item = {
        "type": "object", "additionalProperties": False,
        # 别名与词条允许缺席：模型没给就不给，绝不因此丢掉整槽。
        "properties": fields, "required": ["title", "category", "status", "source_msg_id"],
    }
    return {
        "slot": SLOT,
        "prompt_fragment": _PROMPT,
        "schema": {
            "type": "object", "additionalProperties": False,
            "properties": {"items": {"type": "array", "items": item}},
            "required": ["items"],
        },
    }


def normalize_items(slot: object, start_id: int, end_id: int) -> tuple[dict, ...]:
    """只收原游标之后至新水位（含）之间的作品条目；不做任何猜测补全。

    返回的每条为 ``{title, aliases, category, status, note, source_msg_id}``：
    ``aliases`` 已归一化（去重 / 去通用词 / 截断到书架上限），``note`` 为空串表示
    **本批没有可用词条**（调用方应据此传 ``note=None`` 以保留旧词条）。
    来源角色与活跃窗口核验由调用方（``digest_bridge``）负责。
    """
    if type(start_id) is not int or type(end_id) is not int or not 0 <= start_id < end_id:
        return ()
    entries = slot.get("items") if isinstance(slot, dict) else None
    if not isinstance(entries, list):
        return ()

    shelf = _shelf()
    accepted: list[dict] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        title = shelf.normalize_text(entry.get("title"), limit=shelf.MAX_TITLE_LENGTH)
        if not title:
            continue
        category = shelf.normalize_category(entry.get("category"))
        status = shelf.normalize_status(entry.get("status"))
        if category is None or status is None:
            continue
        source = entry.get("source_msg_id")
        if type(source) is not int or not start_id < source <= end_id:
            continue
        aliases = shelf.normalize_aliases(title, entry.get("aliases"))
        note = shelf.normalize_text(entry.get("note"), limit=shelf.MAX_NOTE_LENGTH) or ""
        accepted.append({
            "title": title,
            "aliases": tuple(aliases),
            "category": category,
            "status": status,
            "note": note,
            "source_msg_id": source,
        })
    return tuple(accepted)
