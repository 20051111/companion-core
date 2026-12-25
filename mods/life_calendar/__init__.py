"""``life_calendar`` 宿主入口（Stage 2 · 宿主挂钩与按需 / 引信闭环）。

本文件是本 mod 与宿主之间的**唯一**入口，只做「挂钩适配 + 失败隔离」；业务逻辑全部在同包的
``almanac`` / ``events`` / ``params`` / ``rules`` / ``runtime`` / ``vocab`` 中。

边界红线（mods/AGENTS.md + DESIGN.md / LINKAGE.md）：

- **不改本体**：不修改主项目 ``app/`` 下任何现有文件，不改主链路入口与协调层的公开契约；
  本模块**不引入**宿主包，也不引入任何兄弟 mod。
- **模块级零 import、零 IO、零副作用**：import 本模块不读文件、不写文件、不打日志、不发起网络、
  不起任何后台执行体；同包业务模块一律在钩子内部按需延迟取用（见 :func:`_module`）。
- **不进静态头部**：任何日历内容只走动态区尾部注入（``dynamic_blocks``），
  **绝不进入** ``system_instruction``。
- **默认关闭**：出厂 ``enabled = false``；关闭态宿主根本不加载本模块，主链路输出与静态头逐字节
  不变、零额外 IO、零日志、零网络。
- **零网络、零 LLM**：公历 / 农历 / 法定节假日与调休补班一律由内置纯代码表驱动判定；
  不发起任何网络访问，不调用任何模型或后台 worker。
- **零主动通道**：不自行发言、不触碰宿主会话层私有方法、不伪造 user 行；重大日只经
  ``peer.publish`` 投递标准 ``spark_signal``，**是否开口全权由下游总闸门裁决**。
- **失败隔离**：任何钩子异常 → 记 1 条脱敏日志（只记阶段标识与异常类型名，绝不记文件内容、
  用户数据或异常消息）并返回安全默认值；绝不抛给宿主，绝不吞异常伪装成功。
- **数据隔离**：运行态与个性化数据只落 ``<repo_root>/modsdata/life_calendar/``，
  严禁写 ``memory/``、``data/`` 或仓库根其它位置。
- **零虚构编造**：只陈述客观日期属性与清单里真实存在的事件；无锚点保持沉默
  （No-Anchor, No-Speak）。
- **双边视角同步**：被动注入前先只读宿主活跃窗口，若**双边**当天已经聊过日历，
  立即停止重复注入（防复读）。
"""

#: 宿主侧使用的 mod 名称（与 ``config/mods/life_calendar.yaml``、``modsdata/life_calendar/`` 一致）。
MOD_NAME = "life_calendar"

#: 管理员调试命令（CC-03；仅管理员生效，名字与权限均由宿主裁决）。
COMMAND_NAME = "/cal"

USAGE = (
    "/cal status | list | sim <YYYY-MM-DD> | sim reset\n"
    "/cal add <名称>|<类型 annual|single|range>|<日期 YYYY-MM-DD>|<备注>|<重大 true|false>|[<结束日期>]\n"
    "/cal del <id>"
)

#: 向 ``mind_spark`` 投递的标准外部引信事件名（与 ``rules.SIGNAL_NAME`` 同一口径）。
SPARK_EVENT = "spark_signal"

#: 后台低频本地 tick 间隔（秒）：只重算节点 + 投递引信，**绝不联网、绝不调模型**。
_TICK_SECONDS = 900.0

#: 绑定规则时最多追加的个人事件名词条数（防止词表膨胀触发宿主上限）。
_MAX_EVENT_KEYWORDS = 8

#: 旧版 digest_mount 的占位协议；真实完成事件由 digest_bridge 定义。
DIGEST_FEEDBACK_EVENT = "life_calendar_digest_feedback"

#: 夜间复盘类 Mod 提取提示词片段占位（纯常量文本，不含任何用户数据）。
DIGEST_EXTRACTION_HINT = (
    "若本轮对话中提到带明确日期或日期段的个人重大事件（生日、纪念日、考试、出差、旅行等），"
    "请以 {name, kind, date, end_date, note, major} 结构回传；无明确日期的一律不提取。"
)

_TRUE_WORDS = ("true", "yes", "y", "1", "是", "重大")
_FALSE_WORDS = ("false", "no", "n", "0", "否", "普通", "")

__all__ = (
    "COMMAND_NAME",
    "DIGEST_EXTRACTION_HINT",
    "DIGEST_FEEDBACK_EVENT",
    "MOD_NAME",
    "SPARK_EVENT",
    "USAGE",
    "bind_commands",
    "bind_digest_card",
    "bind_peer",
    "bind_rules",
    "bind_view",
    "digest_mount",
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
_rule_handle: object = None
_runtime: object = None
_data_dir: object = None
#: 本轮按需命中标记对应的回合指纹（防止标记跨轮残留）。
_hit_key: object = None
#: 当天已完成双边防复读判定的日期（避免每轮重复落盘）。
_discussed_day: object = None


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

    package = __name__.rsplit(".", 1)[0] if "." in __name__ else "mods.life_calendar"
    try:
        return importlib.import_module(package + "." + name)
    except Exception:
        return importlib.import_module("mods.life_calendar." + name)


def _now() -> float:
    try:
        import time

        stamp = float(time.time())
    except Exception:  # pragma: no cover - time.time 不应失败
        return 0.0
    return stamp if stamp == stamp and stamp >= 0 else 0.0


def _field(source: object, name: str) -> object:
    """兼容对象属性与映射两种行形态的只读取值。"""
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


def _iso(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    try:
        return value.isoformat()  # type: ignore[union-attr]
    except Exception:
        return ""


def _parse_bool(text: object) -> object:
    """宽松解析布尔字面量；无法识别返回 ``None``。"""
    if not isinstance(text, str):
        return None
    value = text.strip().lower()
    if value in _TRUE_WORDS:
        return True
    if value in _FALSE_WORDS:
        return False
    return None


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
    """mod 间协作口；本 mod 只用它投递 ``spark_signal``，无句柄即自然降级。"""
    global _peer
    _peer = peer


def _event_keywords(runtime: object) -> tuple:
    """把清单里的个人事件名追加进规则词表（仅运行态已就绪时；失败即空元组）。"""
    if runtime is None:
        return ()
    try:
        events = runtime.active_events()
    except Exception as exc:
        _warn("life_calendar: event keyword collection failed (error=%s)", _type_name(exc))
        return ()
    names: list[str] = []
    for event in events if isinstance(events, (tuple, list)) else ():
        name = getattr(event, "name", "")
        if not isinstance(name, str):
            continue
        cleaned = name.strip()
        if not cleaned or len(cleaned) > 40 or any(char.isspace() for char in cleaned):
            continue
        if cleaned in names:
            continue
        names.append(cleaned)
        if len(names) >= _MAX_EVENT_KEYWORDS:
            break
    return tuple(names)


def _refresh_rules() -> None:
    """按当前清单与参数向保留的规则句柄热刷新关键词与 ``carry_turns``。"""
    handle = _rule_handle
    if handle is None:
        return
    register = getattr(handle, "register", None)
    if not callable(register):
        _warn("life_calendar: rule handle unavailable; on-demand matching stays off")
        return
    try:
        vocab = _module("vocab")
        keywords = list(vocab.RULE_KEYWORDS)
        keywords.extend(_event_keywords(_runtime))
        carry = vocab.CARRY_TURNS
        runtime = _runtime
        params = getattr(runtime, "params", None) if runtime is not None else None
        value = getattr(params, "carry_turns", None)
        if type(value) is int and 0 <= value <= 10:
            carry = value
        accepted = register(vocab.RULE_ID, keywords=tuple(keywords), carry_turns=carry)
    except Exception as exc:
        _warn("life_calendar: rule registration failed (error=%s); on-demand matching stays off",
              _type_name(exc))
        return
    if not accepted:
        _warn("life_calendar: rule registration rejected; on-demand matching stays off")


def bind_rules(handle: object) -> None:
    """CC-11 规则总线：注册唯一规则 ID（普通词表，宿主统一做字面安全转义），保留句柄供热更新。

    注册被拒或抛异常 → 记 1 条脱敏 WARNING，按需日历响应保持关闭；绝不向宿主抛异常。
    """
    global _rule_handle
    _rule_handle = handle
    if handle is None:
        _warn("life_calendar: rule handle unavailable; on-demand matching stays off")
        return
    _refresh_rules()


def bind_commands(register: object) -> None:
    """CC-03：只经宿主 ``register`` 回调注册唯一管理员命令 ``/cal``。

    注册被拒（返回假值）或抛异常 → 记 1 条脱敏 WARNING；其余功能照常。
    """
    if not callable(register):
        _warn("life_calendar: command registration unavailable; /cal stays off")
        return
    try:
        accepted = register(COMMAND_NAME, _command, usage=USAGE)
    except Exception as exc:
        _warn("life_calendar: command registration failed (error=%s); /cal stays off", _type_name(exc))
        return
    if accepted is False:
        _warn("life_calendar: command registration rejected; /cal stays off")


# --------------------------------------------------------------------------- 生命周期


def on_process_start() -> None:
    """定位仓库根并加载 ``modsdata/life_calendar/params.yaml``（缺失即自生成模板），构造运行态。

    任何失败 → 记 1 条脱敏 WARNING，本 mod 保持**未激活**（全部钩子返回安全默认值）。
    """
    global _runtime, _data_dir, _hit_key, _discussed_day
    _runtime = None
    _data_dir = None
    _hit_key = None
    _discussed_day = None
    try:
        from pathlib import Path

        root = find_repo_root(Path(__file__))
        if root is None:
            _warn("life_calendar: repository root not found; module stays inactive")
            return
        data_dir = root / "modsdata" / MOD_NAME
        params_module = _module("params")
        params = params_module.load_params(data_dir / params_module.PARAMS_FILE_NAME)
        runtime_module = _module("runtime")
        runtime = runtime_module.Runtime(data_dir, params)
        _data_dir = data_dir
        _runtime = runtime
        _refresh_rules()
    except Exception as exc:
        _runtime = None
        _data_dir = None
        _warn("life_calendar: initialization failed (error=%s); module stays inactive", _type_name(exc))


def on_process_stop() -> None:
    """进程结束：释放运行态引用（不做任何 IO、不打日志）。"""
    global _runtime, _data_dir, _hit_key, _discussed_day, _rule_handle
    _runtime = None
    _data_dir = None
    _hit_key = None
    _discussed_day = None
    _rule_handle = None


# --------------------------------------------------------------------------- 后台低频本地 tick


def scheduled_jobs() -> tuple:
    """挂钩：返回 ``((间隔秒, tick),)``；未激活时返回 ``()``。tick 纯本地、零网络、零模型。"""
    if _runtime is None:
        return ()
    try:
        interval = float(_TICK_SECONDS)
        if not interval > 0 or interval != interval:
            return ()
        return ((interval, _tick),)
    except Exception as exc:
        _warn("life_calendar: scheduled_jobs failed (error=%s)", _type_name(exc))
        return ()


def _tick() -> None:
    """重算今日节点并投递重大日引信；**绝不联网、绝不调模型**。"""
    runtime = _runtime
    if runtime is None:
        return
    try:
        runtime.describe()
    except Exception as exc:
        _warn("life_calendar: scheduled refresh failed (error=%s)", _type_name(exc))
        return
    try:
        _publish_sparks(runtime)
    except Exception as exc:
        _warn("life_calendar: scheduled spark delivery failed (error=%s)", _type_name(exc))


def _publish_sparks(runtime: object) -> int:
    """把标准 ``spark_signal`` 投递给订阅方；无句柄 / 无订阅者即自然降级（返回 0，不消费冷却）。"""
    peer = _peer
    publish = getattr(peer, "publish", None) if peer is not None else None
    if not callable(publish):
        return 0  # 无协作通道：不消费冷却状态，也不自行绕过总闸门发言
    try:
        payloads = runtime.spark_signals(_now())
    except Exception as exc:
        _warn("life_calendar: spark signal build failed (error=%s)", _type_name(exc))
        return 0
    if not isinstance(payloads, (tuple, list)):
        _warn("life_calendar: spark signal payload unusable; nothing published")
        return 0
    published = 0
    for payload in payloads:
        if not isinstance(payload, dict) or not payload:
            continue
        try:
            publish(SPARK_EVENT, payload)
        except Exception as exc:
            _warn("life_calendar: spark publish failed (error=%s)", _type_name(exc))
            return published
        published += 1
    return published


# --------------------------------------------------------------------------- 规则命中 / 动态区


def on_rule_hits(turn: object, hits: object) -> None:
    """CC-11 命中回调：仅置位**本轮**按需标记（追问顺延由宿主统一维护）。"""
    global _hit_key
    runtime = _runtime
    if runtime is None:
        return
    try:
        vocab = _module("vocab")
        matched = False
        for hit in hits if isinstance(hits, (tuple, list)) else ():
            if _field(hit, "rule_id") == vocab.RULE_ID:
                matched = True
                break
        if not matched:
            return
        runtime.mark_rule_hit()
        _hit_key = _turn_key(turn)
    except Exception as exc:
        _warn("life_calendar: rule hit handling failed (error=%s)", _type_name(exc))


def dynamic_blocks(turn: object) -> tuple:
    """挂钩：被动节点块（当日防复读）+ 本轮命中时的按需日历块；普通日返回 ``()``。"""
    runtime = _runtime
    if runtime is None:
        return ()
    try:
        _sync_bilateral(runtime)
        blocks: list = []
        passive = runtime.passive_block()
        if isinstance(passive, str) and passive.strip():
            blocks.append(passive)
        on_demand = _consume_on_demand(runtime, turn)
        if on_demand:
            blocks.append(on_demand)
        return tuple(blocks)
    except Exception as exc:
        _warn("life_calendar: dynamic block failed (error=%s)", _type_name(exc))
        return ()
    finally:
        try:
            runtime.clear_rule_hit()
        except Exception:  # pragma: no cover - 清位失败不得影响主链路
            pass


def _consume_on_demand(runtime: object, turn: object) -> str:
    """本轮按需块；标记与当前回合指纹不符（跨轮残留）时丢弃。"""
    if not runtime.rule_hit_pending():
        return ""
    hit_key = _hit_key
    current = _turn_key(turn)
    if hit_key is not None and current is not None and hit_key != current:
        return ""
    block = runtime.on_demand_block()
    return block if isinstance(block, str) and block.strip() else ""


def _sync_bilateral(runtime: object) -> None:
    """双边视角：只读宿主活跃窗口，当天任一侧已经聊过日历 → 立刻停止被动注入。"""
    global _discussed_day
    view = _view
    reader = getattr(view, "active_window", None) if view is not None else None
    if not callable(reader):
        return
    try:
        messages = reader()
    except Exception as exc:
        _warn("life_calendar: active window unavailable (error=%s); bilateral check skipped",
              _type_name(exc))
        return
    if not isinstance(messages, (tuple, list)):
        return
    try:
        from datetime import datetime

        vocab = _module("vocab")
        today = runtime.today()
    except Exception as exc:
        _warn("life_calendar: bilateral check unavailable (error=%s)", _type_name(exc))
        return
    if _discussed_day == today:
        return
    for message in messages:
        text = _field(message, "text")
        if not isinstance(text, str) or not vocab.mentions_calendar(text):
            continue
        stamp = _field(message, "ts")
        if type(stamp) not in (int, float) or isinstance(stamp, bool):
            continue  # 无可信时间戳 → 不做「当天」判定，避免永久静默
        try:
            day = datetime.fromtimestamp(float(stamp)).date()
        except Exception:
            continue
        if day != today:
            continue
        _discussed_day = today
        try:
            runtime.mark_discussed()
        except Exception as exc:  # pragma: no cover - 运行态内部已隔离
            _warn("life_calendar: marking discussed failed (error=%s)", _type_name(exc))
        return


def exposed_state() -> dict:
    """挂钩：纯 JSON 只读状态（供作息类等下游 Mod 只读消费）；未激活返回空 dict。"""
    runtime = _runtime
    if runtime is None:
        return {}
    try:
        state = runtime.exposed()
    except Exception as exc:
        _warn("life_calendar: exposed_state failed (error=%s)", _type_name(exc))
        return {}
    return state if isinstance(state, dict) else {}


# --------------------------------------------------------------------------- 夜间复盘挂载点（M8-B）


def digest_mount() -> dict:
    """保留旧版纯占位描述；实际挂卡使用 bind_digest_card。"""
    return {
        "extraction_hint": DIGEST_EXTRACTION_HINT,
        "feedback_event": DIGEST_FEEDBACK_EVENT,
        "implemented": False,
    }


def bind_digest_card(register: object) -> bool:
    """供外部装配方在激活后传入公开注册回调；宿主未提供该绑定时不自行发现。"""
    if _runtime is None or not callable(register):
        return False
    try:
        card = _module("digest_card").build_card()
        if _module("digest_bridge").register_card(register, card):
            return True
        _warn("life_calendar: digest card rejected")
    except Exception as exc:
        _warn("life_calendar: digest registration failed (error=%s)", _type_name(exc))
    return False


def on_event(name: str, payload: dict) -> None:
    """只消费夜间完成事件中可由当前窗口核验的个人日历动作。"""
    runtime, view = _runtime, _view
    if runtime is None or view is None or not isinstance(payload, dict):
        return
    try:
        bridge = _module("digest_bridge")
        if name != bridge.DIGEST_DONE:
            return
        actions = bridge.verified_actions(payload, MOD_NAME, view, _module("digest_card").normalize_actions)
        if actions and runtime.apply_digest_actions(actions):
            _refresh_rules()
    except Exception as exc:
        _warn("life_calendar: digest delivery failed (error=%s)", _type_name(exc))


# --------------------------------------------------------------------------- 管理员命令


def _command(argument: object) -> str:
    """``/cal`` 处理器：必须返回 ``str``；任何异常 → 1 条脱敏日志 + 失败文案。"""
    try:
        return _dispatch(argument)
    except Exception as exc:
        _warn("life_calendar: command failed (error=%s)", _type_name(exc))
        return "life_calendar 命令执行失败（详见日志）"


def _dispatch(argument: object) -> str:
    runtime = _runtime
    if runtime is None:
        return "life_calendar 未激活"
    text = argument if isinstance(argument, str) else ""
    stripped = text.strip()
    if not stripped:
        return USAGE
    head, _, tail = stripped.partition(" ")
    action = head.lower()
    tail = tail.strip()
    if action == "status":
        return _status(runtime)
    if action == "list":
        return _list(runtime)
    if action == "add":
        return _add(tail)
    if action == "del":
        return _delete(tail)
    if action == "sim":
        return _sim(runtime, tail)
    return USAGE


def _status(runtime: object) -> str:
    summary = runtime.summary()
    state = runtime.exposed()
    if not isinstance(state, dict):
        state = {}
    head = summary if isinstance(summary, str) and summary else "life_calendar：日历状态暂不可用"
    rest = "是" if state.get("is_rest_day") else "否"
    return "\n".join((
        head,
        f"按休息日作息：{rest}｜日期属性：{state.get('day_kind') or '未知'}｜"
        f"模拟日期：{'是' if state.get('simulated') else '否'}",
    ))


def _list(runtime: object) -> str:
    events = runtime.events()
    if not isinstance(events, (tuple, list)) or not events:
        return "清单为空（可用 /cal add 新增）"
    lines = [f"共 {len(events)} 条："]
    for event in events:
        identifier = _iso(getattr(event, "id", "")) or str(getattr(event, "id", ""))
        name = getattr(event, "name", "")
        kind = getattr(event, "kind", "")
        date_text = _iso(getattr(event, "date", None))
        end = getattr(event, "end_date", None)
        if end is not None:
            date_text = f"{date_text} 至 {_iso(end)}"
        major = "重大" if getattr(event, "major", False) is True else "普通"
        note = getattr(event, "note", "")
        line = f"{identifier}｜{name}｜{kind}｜{date_text}｜{major}"
        if isinstance(note, str) and note.strip():
            line += f"｜{note.strip()}"
        lines.append(line)
    return "\n".join(lines)


def _events_path() -> object:
    data_dir = _data_dir
    if data_dir is None:
        return None
    try:
        return data_dir / _module("events").EVENTS_FILE_NAME
    except Exception as exc:
        _warn("life_calendar: events path unavailable (error=%s)", _type_name(exc))
        return None


def _add(payload: str) -> str:
    if not payload:
        return USAGE
    fields = [item.strip() for item in payload.split("|")]
    if len(fields) < 3:
        return "新增失败：参数不足（需 名称|类型|日期）\n" + USAGE
    name, kind, date_text = fields[0], fields[1].lower(), fields[2]
    note = fields[3] if len(fields) > 3 else ""
    major_text = fields[4] if len(fields) > 4 else ""
    end_date = fields[5] if len(fields) > 5 and fields[5] else None
    major = _parse_bool(major_text)
    if major is None:
        return "新增失败：重大标记需为 true / false"
    path = _events_path()
    if path is None:
        return "新增失败：数据目录不可用"
    events = _module("events")
    result = events.add_event(
        path,
        name=name,
        kind=kind,
        date=date_text,
        end_date=end_date,
        note=note,
        major=major,
    )
    if not getattr(result, "ok", False):
        return "新增失败：" + (getattr(result, "reason", "") or "未知原因")
    _refresh_rules()
    event = getattr(result, "event", None)
    return "已新增：{}（{}｜{}）".format(
        getattr(event, "id", ""),
        getattr(event, "kind", ""),
        _iso(getattr(event, "date", None)),
    )


def _delete(payload: str) -> str:
    if not payload:
        return USAGE
    token = payload.split()[0]
    if token.startswith("auto_"):
        if _data_dir is None:
            return "删除失败：数据目录不可用"
        auto_events = _module("auto_events")
        ok, reason = auto_events.remove_auto_event(_data_dir, token)
        if not ok:
            return "删除失败：" + (reason or "未知原因")
        _refresh_rules()
        return f"已删除：{token}"
    path = _events_path()
    if path is None:
        return "删除失败：数据目录不可用"
    events = _module("events")
    result = events.remove_event(path, token)
    if not getattr(result, "ok", False):
        return "删除失败：" + (getattr(result, "reason", "") or "未知原因")
    _refresh_rules()
    return f"已删除：{token}"


def _sim(runtime: object, payload: str) -> str:
    if not payload:
        return USAGE
    token = payload.split()[0]
    if token.lower() == "reset":
        runtime.reset_simulation()
        return "已还原真实日期：" + _iso(runtime.today())
    if not runtime.simulate(token):
        return "模拟失败：日期需为 YYYY-MM-DD"
    try:
        rules = _module("rules")
        line = rules.date_line(runtime.describe())
    except Exception as exc:
        _warn("life_calendar: simulation preview failed (error=%s)", _type_name(exc))
        line = ""
    passive = runtime.passive_block()
    published = _publish_sparks(runtime)
    return "\n".join((
        "已模拟日期：" + (line or _iso(runtime.today())),
        "被动注入预览：" + (passive if isinstance(passive, str) and passive else "（无注入）"),
        f"引信：{'已投递' if published else '未投递（无订阅通道或今日无重大日）'} {published} 条",
        "还原：/cal sim reset",
    ))
