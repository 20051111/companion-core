"""``shared_shelf`` 宿主入口（Stage 3 · 宿主挂钩、白天规则命中与 ``/shelf``）。

本文件是本 mod 与宿主之间的**唯一**入口，只做「挂钩适配 + 失败隔离」；业务逻辑全部在同包的
``shelf`` / ``params`` / ``runtime`` / ``rules`` / ``blocks`` / ``digest_card`` / ``digest_bridge``
与轻量纯逻辑的 ``commands``。

边界红线（mods/AGENTS.md + DESIGN.md / LINKAGE.md）：

- **不改本体**：不修改主项目 ``app/`` 下任何现有文件，不改主链路入口与协调层的公开契约；
  本模块**不引入**宿主包，也不 import 任何兄弟 mod。
- **模块级零 IO、零副作用**：import 本模块不读文件、不写文件、不打日志、不发起网络、
  不起任何后台执行体；除轻量纯逻辑的 ``commands`` 外，同包业务模块在钩子内按需延迟取用
  （见 :func:`_module`）。
- **不进静态头部**：任何书架内容只走动态区尾部注入（``dynamic_blocks``），
  **绝不进入** ``system_instruction``。
- **默认关闭**：出厂 ``enabled = false``；关闭态宿主根本不加载本模块，主链路输出与静态头逐字节
  不变、零额外 IO、零日志、零网络。
- **白天零 LLM、零网络**：白天路径只读本地已落盘词条 + 宿主 CC-11 规则命中；
  同步对话钩子内**绝不**调用任何模型通道或后台 worker。
- **只注入命中的少数条目**：`dynamic_blocks` 未命中即返回 ``()``；命中时精准路最多
  ``params.max_inject_entries`` 条、盘点路最多 ``params.max_inventory_entries`` 条，
  **绝不把全表塞进上下文**。
- **零虚构**：只记录用户真实提到的作品与别名；词条为客观描述，不编造评价、剧情、评分或
  「我们一起看过」这类未发生的经历；不确定就不写。
- **失败隔离**：任何钩子异常 → 记 1 条脱敏 WARNING（阶段标识 + 异常类型名，绝不记作品名、
  词条、对话原文或文件内容）并返回安全默认值；绝不抛给宿主，绝不吞异常伪装成功。
- **数据隔离**：运行态与个性化数据只落 ``<repo_root>/modsdata/shared_shelf/``，
  严禁写 ``memory/``、``data/`` 或仓库根其它位置。
- **夜间协作只走公开契约**：任务卡经外部装配方传入的 ``night_digest.register_digest_card``
  公开回调挂载（:func:`bind_digest_card`）；回传只消费 ``on_night_digest_done`` 事件的
  ``payload.slots[slot]``。``night_digest`` 未启用 / 未回传 / 槽位被丢弃时**静默零写入**，
  白天能力不受影响。

``/shelf card`` 只展示任务卡槽位与挂载状态。立即执行夜间提取应使用 ``/night_digest run``；
本 Mod 不 import 兄弟 mod、不广播其它 Mod 的触发事件，也不自行调用任何模型。
"""

from . import commands

#: 宿主侧使用的 mod 名称（与 ``config/mods/shared_shelf.yaml``、``modsdata/shared_shelf/`` 一致）。
MOD_NAME = "shared_shelf"

#: 管理员调试命令（CC-03；仅管理员生效，名字与权限均由宿主裁决）。
COMMAND_NAME = "/shelf"
USAGE = commands.USAGE

#: 后台低频本地刷新间隔（秒）：只重新注册本地词表，**绝不联网、绝不调模型**。
_TICK_SECONDS = 900.0

__all__ = (
    "COMMAND_NAME",
    "MOD_NAME",
    "USAGE",
    "bind_commands",
    "bind_digest_card",
    "bind_peer",
    "bind_rules",
    "bind_view",
    "dynamic_blocks",
    "exposed_state",
    "find_repo_root",
    "on_event",
    "on_process_start",
    "on_process_stop",
    "on_rule_hits",
    "scheduled_jobs",
)

# --------------------------------------------------------------------------- 模块级运行态（零 IO）

#: 宿主注入句柄与运行态（单次引用读取语义）。
_view: object = None
_peer: object = None
_runtime: object = None
_data_dir: object = None
#: 外部装配方是否已成功挂载本 Mod 的夜间任务卡。
_card_mounted: bool = False
#: 绑定阶段保留的规则句柄（词表热更新用；宿主换代会自然失效）。
_rule_handle: object = None
#: 本轮命中标记对应的回合指纹（防止标记跨轮残留）。
_hit_key: object = None
#: 本轮命中的本 Mod 规则 ID 集合。
_hit_rules: object = frozenset()
#: 精准路直接命中的原文与盘点路直接点名的类别，供宿主 carry_turns 顺延轮复用。
_title_text: object = None
_inventory_categories: object = None


# --------------------------------------------------------------------------- 内部工具


def _warn(message: str, *args: object) -> None:
    """记 1 条脱敏 WARNING；日志本身失败不得影响主链路。"""
    try:
        import logging

        logging.getLogger(__name__).warning(message, *args)
    except Exception:  # pragma: no cover - 日志设施不可用时静默
        pass


def _type_name(exc: object) -> str:
    """异常类型名（只保留字母数字下划线并截断），绝不取异常消息。"""
    try:
        name = type(exc).__name__
    except Exception:  # pragma: no cover - type() 不应失败
        return "unknown"
    cleaned = "".join(char for char in str(name) if char.isalnum() or char == "_")
    return (cleaned or "unknown")[:64]


def _module(name: str) -> object:
    """延迟取用同包业务模块（模块级零 import；失败抛异常由调用方隔离）。"""
    import importlib

    package = __name__.rsplit(".", 1)[0] if "." in __name__ else "mods.shared_shelf"
    try:
        return importlib.import_module(package + "." + name)
    except Exception:
        return importlib.import_module("mods.shared_shelf." + name)


def _field(source: object, name: str) -> object:
    """兼容对象属性与映射两种形态的只读取值。"""
    if isinstance(source, dict):
        return source.get(name)
    return getattr(source, name, None)


def _turn_key(turn: object) -> object:
    """回合指纹（``msg_ids`` + ``now``）；两者都取不到时返回 ``None``。"""
    if turn is None:
        return None
    raw_ids = _field(turn, "msg_ids")
    ids = tuple(item for item in raw_ids if type(item) is int) if isinstance(raw_ids, tuple) else None
    stamp = _field(turn, "now")
    now = stamp if type(stamp) is int else None
    if ids is None and now is None:
        return None
    return (ids, now)


def _int_param(name: str, fallback: int) -> int:
    """从运行态 params 取非负整数参数；非法 / 缺失回退 ``fallback``。"""
    runtime = _runtime
    params = getattr(runtime, "params", None) if runtime is not None else None
    value = getattr(params, name, None)
    if type(value) is int and value >= 0:
        return value
    return fallback


def find_repo_root(source: object) -> object:
    """向上寻找同时含 ``ARCHITECTURE.md`` 与 ``config.example.yaml`` 的仓库根；不做任何写操作。"""
    try:
        from pathlib import Path

        for parent in Path(source).resolve().parents:
            if (parent / "ARCHITECTURE.md").is_file() and (parent / "config.example.yaml").is_file():
                return parent
    except Exception:
        return None
    return None


# --------------------------------------------------------------------------- 宿主句柄注入


def bind_view(view: object) -> None:
    """只读数据口；``None`` = 无视图（退回独立运行，绝不自造读取通道）。"""
    global _view
    _view = view


def bind_peer(peer: object) -> None:
    """mod 间协作口（保留宿主标准绑定）；本 Mod 不发布事件，无句柄即自然降级。"""
    global _peer
    _peer = peer


def bind_rules(handle: object) -> None:
    """CC-11 规则总线：注册精准路（作品名 + 别名）与盘点路（类别盘点词）两组普通词表。

    词表与 ``carry_turns`` 一律取 ``params``；注册被拒或抛异常 → 记 1 条脱敏 WARNING，
    对应路径保持关闭；绝不向宿主抛异常。运行态尚未就绪时只注册盘点路（静态词表），
    精准路在 :func:`on_process_start` / 夜间回传后经保留句柄热更新。
    """
    global _rule_handle
    _rule_handle = handle
    _refresh_rules()


def bind_commands(register: object) -> None:
    """CC-03：恰好注册一次 ``/shelf``；失败只记 1 条 WARNING，不重试、不占用保留名。"""
    try:
        if not callable(register):
            raise TypeError("register is not callable")
        if register(COMMAND_NAME, _command, usage=USAGE) is False:
            raise RuntimeError("registration rejected")
    except Exception as exc:
        _warn("shared_shelf: command registration failed (error=%s); /shelf stays off", _type_name(exc))


# --------------------------------------------------------------------------- 规则注册与热更新


def _register(handle: object, rule_id: str, keywords: tuple, carry: int) -> bool:
    """经保留句柄注册 / 替换一组规则；失败只记 1 条脱敏 WARNING。"""
    register = getattr(handle, "register", None) if handle is not None else None
    if not callable(register):
        _warn("shared_shelf: rule handle unavailable; on-demand matching stays off")
        return False
    try:
        accepted = register(rule_id, keywords=tuple(keywords), carry_turns=carry)
    except Exception as exc:
        _warn("shared_shelf: rule registration failed (rule=%s, error=%s)", rule_id, _type_name(exc))
        return False
    if accepted is False:
        _warn("shared_shelf: rule registration rejected (rule=%s)", rule_id)
        return False
    return True


def _unregister(handle: object, rule_id: str) -> None:
    """注销一组规则（词表为空时清掉旧词，防陈旧命中）；失败只记 1 条脱敏 WARNING。"""
    unregister = getattr(handle, "unregister", None) if handle is not None else None
    if not callable(unregister):
        return
    try:
        unregister(rule_id)
    except Exception as exc:
        _warn("shared_shelf: rule unregistration failed (rule=%s, error=%s)", rule_id, _type_name(exc))


def _refresh_rules() -> None:
    """按当前书架重注册两组规则（词表热更新）；任何失败都只记脱敏 WARNING。"""
    handle = _rule_handle
    if handle is None:
        return
    try:
        rules = _module("rules")
        runtime = _runtime
        carry = rules.carry_turns(getattr(runtime, "params", None) if runtime is not None else None)
        _register(handle, rules.INVENTORY_RULE_ID, rules.INVENTORY_KEYWORDS, carry)
        terms = runtime.rule_terms() if runtime is not None else ()
        keywords = rules.title_keywords(terms)
        if keywords:
            _register(handle, rules.TITLE_RULE_ID, keywords, carry)
        else:
            _unregister(handle, rules.TITLE_RULE_ID)
    except Exception as exc:
        _warn("shared_shelf: rule refresh failed (error=%s)", _type_name(exc))


# --------------------------------------------------------------------------- 生命周期


def on_process_start() -> None:
    """定位仓库根、加载 ``modsdata/shared_shelf/params.yaml``（缺失即自生成模板）、构造运行态。

    任何失败 → 记 1 条脱敏 WARNING，本 mod 保持**未激活**（全部钩子返回安全默认值）。
    """
    global _runtime, _data_dir, _hit_key, _hit_rules, _card_mounted
    global _title_text, _inventory_categories
    _runtime = None
    _data_dir = None
    _hit_key = None
    _hit_rules = frozenset()
    _card_mounted = False
    _title_text = None
    _inventory_categories = None
    try:
        from pathlib import Path

        root = find_repo_root(Path(__file__))
        if root is None:
            _warn("shared_shelf: repository root not found; module stays inactive")
            return
        data_dir = root / "modsdata" / MOD_NAME
        params_module = _module("params")
        params = params_module.load_params(data_dir / params_module.PARAMS_FILE_NAME)
        runtime = _module("runtime").Runtime(data_dir, params)
        _data_dir = data_dir
        _runtime = runtime
    except Exception as exc:
        _runtime = None
        _data_dir = None
        _warn("shared_shelf: initialization failed (error=%s); module stays inactive", _type_name(exc))
        return
    _refresh_rules()


def on_process_stop() -> None:
    """进程结束：释放运行态引用（不做任何 IO、不打日志）。

    规则句柄**保留**：宿主重新加载时会重新调用 :func:`bind_rules` 注入新句柄；
    若句柄已随旧代失效，后续注册会被宿主拒绝（记 1 条脱敏 WARNING），不影响主链路。
    """
    global _runtime, _data_dir, _hit_key, _hit_rules, _card_mounted
    global _title_text, _inventory_categories
    _runtime = None
    _data_dir = None
    _hit_key = None
    _hit_rules = frozenset()
    _card_mounted = False
    _title_text = None
    _inventory_categories = None


def scheduled_jobs() -> tuple:
    """挂钩：返回 ``((间隔秒, tick),)``；未激活时返回 ``()``。tick 纯本地、零网络、零模型。"""
    if _runtime is None or _rule_handle is None:
        return ()
    try:
        interval = float(_TICK_SECONDS)
        if not interval > 0 or interval != interval:
            return ()
        return ((interval, _tick),)
    except Exception as exc:
        _warn("shared_shelf: scheduled_jobs failed (error=%s)", _type_name(exc))
        return ()


def _tick() -> None:
    """低频本地刷新词表（只读本地书架并重注册规则）；**绝不联网、绝不调模型**。"""
    if _runtime is None:
        return
    _refresh_rules()


# --------------------------------------------------------------------------- 规则命中 / 动态区


def on_rule_hits(turn: object, hits: object) -> None:
    """CC-11 命中回调：置本轮标记；顺延轮复用直接命中时的作品原文与盘点类别。"""
    global _hit_key, _hit_rules, _title_text, _inventory_categories
    if _runtime is None:
        return
    try:
        rules = _module("rules")
        candidates = hits if isinstance(hits, (tuple, list)) else ()
        matched = frozenset(
            rule_id for rule_id in (_field(hit, "rule_id") for hit in candidates)
            if rules.is_own_rule(rule_id)
        )
        if not matched:
            return
        text = _field(turn, "text")
        text = text if isinstance(text, str) else ""
        for hit in candidates:
            rule_id = _field(hit, "rule_id")
            if _field(hit, "carried") is True:
                continue
            if rule_id == rules.TITLE_RULE_ID:
                _title_text = text
            elif rule_id == rules.INVENTORY_RULE_ID:
                _inventory_categories = rules.detect_categories(text)
        _hit_rules = matched
        _hit_key = _turn_key(turn)
    except Exception as exc:
        _warn("shared_shelf: rule hit handling failed (error=%s)", _type_name(exc))


def dynamic_blocks(turn: object) -> tuple:
    """挂钩：本轮命中时的动态区注入块；未命中 / 跨轮残留 / 无条目一律返回 ``()``。

    只注入命中的少数条目（精准路 / 盘点路各有条数上限），**绝不返回全表**，
    **绝不触碰** ``system_instruction``。
    """
    runtime = _runtime
    if runtime is None:
        return ()
    hit_rules = _hit_rules
    hit_key = _hit_key
    title_text = _title_text
    inventory_categories = _inventory_categories
    try:
        if not hit_rules:
            _clear_carry_context()
            return ()
        current = _turn_key(turn)
        if hit_key is not None and current is not None and hit_key != current:
            _clear_carry_context()
            return ()  # 标记属于上一回合：丢弃，绝不跨轮残留
        text = _field(turn, "text")
        text = text if isinstance(text, str) else ""
        rules = _module("rules")
        blocks_module = _module("blocks")

        blocks: list[str] = []
        if rules.TITLE_RULE_ID in hit_rules:
            entries = runtime.match(title_text if title_text is not None else text)
            block = blocks_module.title_block(
                entries, max_entries=_int_param("max_inject_entries", 2)
            )
            if block:
                blocks.append(block)
        if rules.INVENTORY_RULE_ID in hit_rules:
            categories = inventory_categories
            if categories is None:
                categories = rules.detect_categories(text)
            groups = tuple(
                (category, runtime.inventory(category))
                for category in (categories or rules.category_order())
            )
            block = blocks_module.inventory_block(
                groups, max_entries=_int_param("max_inventory_entries", 6)
            )
            if block:
                blocks.append(block)
        return tuple(blocks)
    except Exception as exc:
        _warn("shared_shelf: dynamic block failed (error=%s)", _type_name(exc))
        return ()
    finally:
        _clear_hits()


def _clear_carry_context() -> None:
    """没有后续命中时丢弃顺延上下文；下一轮无命中仍保持零注入。"""
    global _title_text, _inventory_categories
    _title_text = None
    _inventory_categories = None


def _clear_hits() -> None:
    """回合末清位（清位失败不得影响主链路）。"""
    global _hit_key, _hit_rules
    _hit_key = None
    _hit_rules = frozenset()


def exposed_state() -> dict:
    """挂钩：纯 JSON 只读状态（按类别摘要，**绝不暴露全表**）；未激活返回空 dict。"""
    runtime = _runtime
    if runtime is None:
        return {}
    try:
        state = runtime.exposed()
    except Exception as exc:
        _warn("shared_shelf: exposed_state failed (error=%s)", _type_name(exc))
        return {}
    return state if isinstance(state, dict) else {}


# --------------------------------------------------------------------------- 夜间任务卡挂载与回传


def bind_digest_card(register: object) -> bool:
    """供外部装配方在激活后传入 ``night_digest.register_digest_card`` 公开回调。

    宿主未提供该绑定时本 Mod **不自行发现**兄弟 mod；未激活 / 回调不可用一律返回 ``False``。
    """
    global _card_mounted
    _card_mounted = False
    if _runtime is None or not callable(register):
        return False
    try:
        card = _module("digest_card").build_card()
        if _module("digest_bridge").register_card(register, card):
            _card_mounted = True
            return True
        _warn("shared_shelf: digest card rejected")
    except Exception as exc:
        _warn("shared_shelf: digest registration failed (error=%s)", _type_name(exc))
    return False


def on_event(name: object, payload: object) -> None:
    """只消费 ``on_night_digest_done`` 中可由当前窗口核验的用户作品条目。

    ``night_digest`` 未启用 / 未回传 / 槽位被丢弃 / 无只读视图时**静默零写入**，
    白天规则命中能力不受影响；成功落盘后经保留句柄热更新词表。
    """
    runtime = _runtime
    if runtime is None:
        return
    try:
        bridge = _module("digest_bridge")
        if name != bridge.DIGEST_DONE or not isinstance(payload, dict):
            return
        card = _module("digest_card")
        items = bridge.verified_items(payload, card.SLOT, _view, card.normalize_items)
        if not items:
            return
        report = runtime.apply_digest_items(items)
        if isinstance(report, dict) and report.get("written"):
            _refresh_rules()
    except Exception as exc:
        _warn("shared_shelf: digest delivery failed (error=%s)", _type_name(exc))


# --------------------------------------------------------------------------- 管理员命令


def _command(argument: object) -> str:
    """``/shelf`` 挂钩适配；命令实现与异常隔离集中在同包 ``commands``。"""
    return commands.handle_command(
        _runtime,
        argument,
        refresh_rules=_refresh_rules,
        card_mounted=_card_mounted,
    )
