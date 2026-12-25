"""``sleep_rhythm`` 宿主入口（Stage 3 · 作息四态与到点补课）。

本文件是本 mod 与宿主之间的**唯一**入口，只做「挂钩适配 + 失败隔离」；业务逻辑全部在同包的
``params`` / ``schedule`` / ``state`` / ``engine`` / ``vocab`` 中（engine 负责四态流转与冲突裁决，
schedule 负责弹性作息底座，state 负责持久化，vocab 负责道别 / 睡前词表）。

边界红线（mods/AGENTS.md + DESIGN.md / LINKAGE.md）：

- **不改本体**：不修改主项目 ``app/`` 下任何现有文件，不改主链路入口与协调层的公开契约。
- **模块级零 import、零 IO、零副作用**：import 本模块不读文件、不写文件、不打日志、不发起网络、
  不起任何后台执行体；同包业务模块一律在钩子内部按需延迟取用（见 :func:`_module`）。
- **不进静态头部**：任何作息提示只走动态区尾部注入（``dynamic_blocks``），
  **绝不进入** ``system_instruction``。
- **默认关闭**：出厂 ``enabled = false``；关闭态宿主根本不加载本模块，主链路输出与静态头逐字节
  不变、零额外 IO、零日志、零网络。
- **零 LLM、零网络、零新增依赖**：四态推进、补课请求全部是本地纯规则 + 宿主句柄；
  **绝不在同步对话钩子内调用 fast_worker**，本 Mod 不实现任何模型挂钩。
- **零主动通道**：不实现 ``poll_outbound``，不伪造 user 行，不触碰宿主会话层私有方法；
  醒来到点只经 ``bind_host_turn`` 的 ``request_catchup`` 请求宿主补课，**是否开口全权由宿主与下游
  总闸门裁决**，本模块绝不自行绕过总闸门发言；事件只经 ``peer.publish`` 广播，无订阅者即静默降级。
- **闸门只产出客观状态**：``gate_signal`` 只在 ``SLEEPING`` 时产出 ``state="sleeping"``，
  **拦截决策归宿主**（宿主 fail-open）；拿不到宿主的闸门类型时一律放行，绝不自造拦截。
- **零虚构编造**：注入文本只陈述客观时间与离线区间，严禁生理感受、线下经历、情绪借口、
  第二人称心理描写与舞台动作（由 ``engine`` 统一把关）。
- **失败隔离**：任何钩子异常 → 记 1 条脱敏日志（只记阶段标识与异常类型名，绝不记文件内容、
  对话原文或异常消息）并返回安全默认值；绝不抛给宿主，绝不吞异常伪装成功。
- **数据隔离**：运行态与个性化数据只落 ``<repo_root>/modsdata/sleep_rhythm/``
  （``params.yaml`` / ``state.json``），严禁写 ``memory/``、``data/`` 或仓库根其它位置。
"""

#: 宿主侧使用的 mod 名称（与 ``config/mods/sleep_rhythm.yaml``、``modsdata/sleep_rhythm/`` 一致）。
MOD_NAME = "sleep_rhythm"

#: 管理员调试命令（CC-03；仅管理员生效，名字与权限均由宿主裁决）。
COMMAND_NAME = "/sleep"

USAGE = "/sleep status | wake | wind | sleep | wake_catchup"

#: 宿主 ``system_state`` 里「推理闸门未回复水位」键（宿主常量 ``PENDING_INBOX_KEY`` 同值；
#: 本模块不 import 宿主包，故按公开契约原样写字面量）。
PENDING_INBOX_KEY = "pending_inbox"

#: 后台低频本地 tick 间隔（秒）：只推进四态与到点上线，**零网络、零模型**。
_TICK_SECONDS = 60.0

#: 闸门唯一会触发宿主拦截的客观状态值（宿主常量 ``GATE_SLEEPING`` 同值）。
GATE_SLEEPING = "sleeping"

#: 只读消费的上游 Mod 名称（缺省即独立降级，按周六日与默认冷却运行）。
CLIMATE_MOD = "mood_climate"
CALENDAR_MOD = "life_calendar"

__all__ = (
    "CALENDAR_MOD",
    "CLIMATE_MOD",
    "COMMAND_NAME",
    "GATE_SLEEPING",
    "MOD_NAME",
    "PENDING_INBOX_KEY",
    "USAGE",
    "bind_commands",
    "bind_host_turn",
    "bind_peer",
    "bind_rules",
    "bind_view",
    "dynamic_blocks",
    "exposed_state",
    "find_repo_root",
    "gate_signal",
    "on_event",
    "on_process_start",
    "on_process_stop",
    "scheduled_jobs",
)

# --------------------------------------------------------------------------- 模块级运行态（零 IO）

#: 保护全局运行态（``_state`` / ``_plan`` / ``_catchup_future`` / 落盘）的可重入并发锁。
_lock = __import__("_thread").RLock()

#: 宿主注入句柄与运行态。
_view: object = None
_peer: object = None
_host_turn: object = None
_params: object = None
_state: object = None
_plan: object = None
_data_dir: object = None
_state_path: object = None
#: 在途的补课请求回执（``Future``）；由 tick 轮询完成后转 ``AWAKE``，绝不自行起线程。
_catchup_future: object = None
#: 已注入过「跨夜首句衔接」的周期标识（同一周期只给一次客观时间锚点）。
_bridged_cycle: object = None
#: 宿主闸门类型缓存（``None`` = 尚未解析；解析失败只告警一次）。
_gate_class: object = None
_gate_warned: bool = False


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

    package = __name__.rsplit(".", 1)[0] if "." in __name__ else "mods.sleep_rhythm"
    try:
        return importlib.import_module(package + "." + name)
    except Exception:
        return importlib.import_module("mods.sleep_rhythm." + name)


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


def _number(value: object) -> float | None:
    """有限非负数值；``bool`` 显式排除。"""
    if type(value) not in (int, float):
        return None
    try:
        stamp = float(value)
    except Exception:
        return None
    return stamp if stamp == stamp and stamp >= 0 else None


def _turn_now(turn: object) -> float | None:
    """回合自带时刻（``TurnInfo.now``，秒级）；取不到返回 ``None``（由调用方回退本地时钟）。"""
    value = _field(turn, "now")
    return _number(value)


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
    """mod 间协作口：只用于广播作息事件与只读消费上游状态；无句柄即自然降级。"""
    global _peer
    _peer = peer


def bind_host_turn(handle: object) -> None:
    """CC-02 / CC-04：宿主主动回合句柄；本 mod **只用** ``request_catchup``，句柄缺失即静默降级。"""
    global _host_turn
    _host_turn = handle


def bind_rules(handle: object) -> None:
    """CC-11 规则总线：注册唯一规则 ID（普通词表，宿主统一做字面安全转义）。

    注册被拒或抛异常 → 记 1 条脱敏 WARNING；作息判定不受影响（本 mod 直接读双边窗口判定道别）。
    """
    register = getattr(handle, "register", None) if handle is not None else None
    if not callable(register):
        _warn("sleep_rhythm: rule handle unavailable; rule-bus matching stays off")
        return
    try:
        vocab = _module("vocab")
        accepted = register(vocab.RULE_ID, keywords=vocab.RULE_KEYWORDS,
                            carry_turns=vocab.CARRY_TURNS)
    except Exception as exc:
        _warn("sleep_rhythm: rule registration failed (error=%s); rule-bus matching stays off",
              _type_name(exc))
        return
    if not accepted:
        _warn("sleep_rhythm: rule registration rejected; rule-bus matching stays off")


def bind_commands(register: object) -> None:
    """CC-03：只经宿主 ``register`` 回调注册唯一管理员命令 ``/sleep``（关闭态宿主不加载本模块）。"""
    if not callable(register):
        _warn("sleep_rhythm: command registration unavailable; /sleep stays off")
        return
    try:
        accepted = register(COMMAND_NAME, _command, usage=USAGE)
    except Exception as exc:
        _warn("sleep_rhythm: command registration failed (error=%s); /sleep stays off", _type_name(exc))
        return
    if accepted is False:
        _warn("sleep_rhythm: command registration rejected; /sleep stays off")


# --------------------------------------------------------------------------- 生命周期


def _restore_plan(state: object, params: object) -> object:
    """用已持久化状态重建本周期计划；未采样 / 任何失败一律返回 ``None``（由首次 tick 决定是否采样）。"""
    try:
        return _module("schedule").plan_from_state(state, params)
    except Exception as exc:
        _warn("sleep_rhythm: plan restore skipped (error=%s); first tick will resolve it",
              _type_name(exc))
        return None


def on_process_start() -> None:
    """定位仓库根，加载 ``modsdata/sleep_rhythm/params.yaml``（缺失即自生成模板）与 ``state.json``。

    加载后**立即用已持久化状态重建本周期计划**（``schedule.plan_from_state``，纯计算、零 IO）：
    否则 ``_plan`` 会一直为 ``None`` 直到首次 tick / 首次回合，导致重启后立刻执行 ``/sleep status``
    与 ``exposed_state()`` 把「计划未恢复」误报成「本周期计划：尚未采样」（并缺失 ``rest_day`` /
    ``hard_limit`` / ``wind_down_start``）。重建只沿用已采样计划，**绝不重抽**；未采样 / 时间戳非法
    时 ``plan_from_state`` 返回 ``None``，语义与首次启动一致。

    任何失败 → 记 1 条脱敏 WARNING，本 mod 保持**未激活**（全部钩子返回安全默认值）。
    """
    global _params, _state, _plan, _data_dir, _state_path, _catchup_future, _bridged_cycle
    with _lock:
        _params = None
        _state = None
        _plan = None
        _data_dir = None
        _state_path = None
        _catchup_future = None
        _bridged_cycle = None
        try:
            from pathlib import Path

            root = find_repo_root(Path(__file__))
            if root is None:
                _warn("sleep_rhythm: repository root not found; module stays inactive")
                return
            data_dir = root / "modsdata" / MOD_NAME
            params_module = _module("params")
            state_module = _module("state")
            params = params_module.load_params(data_dir / params_module.PARAMS_FILE_NAME)
            state_path = data_dir / state_module.STATE_FILE_NAME
            state = state_module.load_state(state_path)
            _data_dir = data_dir
            _state_path = state_path
            _params = params
            _state = state
            _plan = _restore_plan(state, params)
        except Exception as exc:
            _params = None
            _state = None
            _data_dir = None
            _state_path = None
            _warn("sleep_rhythm: initialization failed (error=%s); module stays inactive", _type_name(exc))


def on_process_stop() -> None:
    """进程结束：释放运行态引用（不做任何 IO、不打日志）。"""
    global _params, _state, _plan, _data_dir, _state_path, _catchup_future, _bridged_cycle
    with _lock:
        _params = None
        _state = None
        _plan = None
        _data_dir = None
        _state_path = None
        _catchup_future = None
        _bridged_cycle = None


# --------------------------------------------------------------------------- 只读宿主数据


def _window() -> tuple:
    """只读宿主活跃窗口；无视图 / 读取失败一律返回空元组（绝不伪造对话行）。"""
    view = _view
    reader = getattr(view, "active_window", None) if view is not None else None
    if not callable(reader):
        return ()
    try:
        rows = reader()
    except Exception as exc:
        _warn("sleep_rhythm: active window unavailable (error=%s); bilateral check skipped",
              _type_name(exc))
        return ()
    return tuple(rows) if isinstance(rows, (tuple, list)) else ()


def _row_stamp(row: object) -> float | None:
    return _number(_field(row, "ts"))


def _row_role(row: object) -> str:
    value = _field(row, "role")
    return value if type(value) is str else ""


def _row_text(row: object) -> str:
    value = _field(row, "text")
    return value if type(value) is str else ""


def _row_msg_id(row: object) -> int | None:
    value = _field(row, "msg_id")
    return value if type(value) is int and value > 0 else None


def _last_message_at(rows: tuple) -> float | None:
    """上次**双边**对话时间（epoch 秒）；窗口为空或无可信时间戳时返回 ``None``。"""
    latest: float | None = None
    for row in rows:
        stamp = _row_stamp(row)
        if stamp is None:
            continue
        if latest is None or stamp >= latest:
            latest = stamp
    return latest


def _bilateral_farewell(rows: tuple) -> bool:
    """双边对话**末尾**是否已互道晚安 / 正式收尾（LINKAGE.md 裁决 3）。

    只看两侧各自最近的一条发言；任一侧缺失即视为未道别（绝不把单侧收尾当成对话已结束）。
    """
    if not rows:
        return False
    try:
        vocab = _module("vocab")
    except Exception as exc:
        _warn("sleep_rhythm: vocabulary unavailable (error=%s); farewell check skipped", _type_name(exc))
        return False
    user_text = ""
    ai_text = ""
    user_stamp = ai_stamp = None
    for row in rows:
        role = _row_role(row)
        if role not in ("user", "assistant"):
            continue
        stamp = _row_stamp(row)
        if role == "user":
            if user_stamp is None or (stamp is not None and stamp >= user_stamp):
                user_text, user_stamp = _row_text(row), stamp if stamp is not None else user_stamp
        else:
            if ai_stamp is None or (stamp is not None and stamp >= ai_stamp):
                ai_text, ai_stamp = _row_text(row), stamp if stamp is not None else ai_stamp
    try:
        return bool(vocab.bilateral_farewell(user_text, ai_text))
    except Exception as exc:  # pragma: no cover - vocab 内部已安全
        _warn("sleep_rhythm: farewell check failed (error=%s)", _type_name(exc))
        return False


def _pending_watermark() -> int:
    """宿主 ``pending_inbox`` 水位（首条未回复用户行 id）；未知一律 0（= 无积压）。"""
    view = _view
    getter = getattr(view, "system_state", None) if view is not None else None
    if not callable(getter):
        return 0
    try:
        raw = getter(PENDING_INBOX_KEY)
    except Exception as exc:
        _warn("sleep_rhythm: pending watermark unavailable (error=%s)", _type_name(exc))
        return 0
    if type(raw) is int:
        return raw if raw > 0 else 0
    if type(raw) is str and raw.strip().isdigit():
        value = int(raw.strip())
        return value if value > 0 else 0
    return 0


def _pending(rows: tuple, params: object) -> int:
    """离线**实质**积压条数（纯礼貌道别回声视为无实质积压；超上限按安全上限截断）。"""
    watermark = _pending_watermark()
    if watermark <= 0:
        return 0
    texts: list = []
    for row in rows:
        if _row_role(row) != "user":
            continue
        identifier = _row_msg_id(row)
        if identifier is None or identifier < watermark:
            continue
        texts.append(_row_text(row))
    count = len(texts)
    if count == 0:
        # 水位非零但窗口里看不到积压行（窗口截断）：保守按「有 1 条实质积压」处理，宁可补课不漏回。
        count = 1
        texts = ["（窗口未覆盖的离线留言）"]
    try:
        vocab = _module("vocab")
        substance = bool(vocab.pending_has_substance(texts))
    except Exception as exc:
        _warn("sleep_rhythm: pending substance check failed (error=%s)", _type_name(exc))
        substance = True
    if not substance:
        return 0
    cap = getattr(params, "max_pending_messages", 0)
    if type(cap) is int and cap > 0:
        return min(count, cap)
    return count


def _peer_state(name: str) -> dict:
    peer = _peer
    reader = getattr(peer, "peer_state", None) if peer is not None else None
    if not callable(reader):
        return {}
    try:
        state = reader(name)
    except Exception as exc:
        _warn("sleep_rhythm: peer state unavailable (error=%s)", _type_name(exc))
        return {}
    return state if isinstance(state, dict) else {}


def _clinginess() -> float | None:
    """``mood_climate`` 粘人度，归一化为 0–1；未启用 / 无数值一律 ``None``（只用基准冷却）。

    两种上游口径都接受：

    - 旧口径：无明确百分制基线（``clinginess_base > 1``）且值在 ``[0, 1]`` 内时原样返回。
    - 真实口径（0–100 刻度）：以同时暴露的 ``clinginess_base`` 为锚归一化 ——
      ``0.5 + (value - base) / (2 * base)``（基线 → 0.5，贴近 → > 0.5，收着 → < 0.5）；
      基线缺失 / 非法 / ``<= 0`` 时退化为 ``value / 100``。

    返回值恒在 ``[0, 1]``（越界值会让 ``engine`` 静默回落基准冷却）。

    **只调制冷却容忍时长，永不突破最晚硬上限**（硬上限判定在 ``engine`` 中恒优先）。
    """
    state = _peer_state(CLIMATE_MOD)
    value = _number(state.get("clinginess_value"))
    if value is None:
        return None
    base = _number(state.get("clinginess_base"))
    if value <= 1.0 and (base is None or base <= 1.0):
        return value
    if base is not None and base > 0:
        level = 0.5 + (value - base) / (2 * base)
    else:
        level = value / 100.0
    return min(1.0, max(0.0, level))


def _calendar_state() -> dict:
    """``life_calendar`` 只读状态（法定节假日 / 调休补班）；未启用返回空 dict（按周六日兜底）。"""
    return _peer_state(CALENDAR_MOD)


# --------------------------------------------------------------------------- 落地副作用


def _save() -> None:
    """把当前状态原子写回 ``state.json``（``state.save_state`` 永不抛异常）。"""
    with _lock:
        path = _state_path
        current = _state
        if path is None or current is None:
            return
        try:
            _module("state").save_state(path, current)
        except Exception as exc:
            _warn("sleep_rhythm: state save failed (error=%s)", _type_name(exc))


def _publish(name: object, payload: object) -> bool:
    """把轻量事件投递给订阅方；无句柄 / 无订阅者即静默降级（绝不自行绕过总闸门发言）。"""
    peer = _peer
    publish = getattr(peer, "publish", None) if peer is not None else None
    if not callable(publish):
        return False
    if type(name) is not str or not name or not isinstance(payload, dict):
        return False
    try:
        publish(name, payload)
    except Exception as exc:
        _warn("sleep_rhythm: event publish failed (error=%s)", _type_name(exc))
        return False
    return True


def _request_catchup() -> None:
    """经宿主句柄请求一次通读补课；句柄缺失 / 请求失败一律静默降级（由引擎 stale 回落兜底）。"""
    global _catchup_future
    with _lock:
        if _catchup_future is not None:
            return  # 已有在途请求，绝不重复触发
        handle = _host_turn
        request = getattr(handle, "request_catchup", None) if handle is not None else None
        if not callable(request):
            return
        try:
            future = request()
        except Exception as exc:
            _warn("sleep_rhythm: catchup request failed (error=%s)", _type_name(exc))
            return
        if future is not None and callable(getattr(future, "done", None)):
            _catchup_future = future


def _poll_catchup() -> None:
    """轮询在途补课回执；完成后平滑转 ``AWAKE``（**不起线程、不阻塞**）。"""
    global _catchup_future, _state
    with _lock:
        future = _catchup_future
        if future is None:
            return
        done = getattr(future, "done", None)
        try:
            if not callable(done) or not done():
                return
        except Exception as exc:
            _warn("sleep_rhythm: catchup receipt unreadable (error=%s)", _type_name(exc))
            _catchup_future = None
            return
        _catchup_future = None
        try:
            _state = _module("engine").finish_catchup(_state, _now(), pending_count=0)
        except Exception as exc:
            _warn("sleep_rhythm: catchup completion failed (error=%s)", _type_name(exc))
            return
        _save()


def _apply(decision: object) -> int:
    """落地一次决策：更新内存状态 / 计划 → 按需落盘 → 广播事件 → 按需请求补课；返回成功广播条数。"""
    global _state, _plan
    if decision is None:
        return 0
    with _lock:
        state = getattr(decision, "state", None)
        if state is not None:
            _state = state
        plan = getattr(decision, "plan", None)
        if plan is not None:
            _plan = plan
        if getattr(decision, "dirty", False) is True:
            _save()
        events = getattr(decision, "events", ())
        need_catchup = getattr(decision, "request_catchup", False) is True
    published = 0
    if isinstance(events, (tuple, list)):
        for item in events:
            if isinstance(item, tuple) and len(item) == 2 and _publish(item[0], item[1]):
                published += 1
    if need_catchup:
        _request_catchup()
    return published


def _step(now: object = None) -> tuple:
    """推进一次四态并落地副作用；返回 ``(decision, 上次对话时间, 实质积压条数)``，失败返回 ``None``。"""
    global _state, _plan
    with _lock:
        params = _params
        if params is None or _state is None:
            return None
        try:
            engine = _module("engine")
            rows = _window()
            last = _last_message_at(rows)
            pending = _pending(rows, params)
            stamp = now if now is not None else _now()
            decision = engine.advance(
                _state,
                params,
                stamp,
                last_message_at=last,
                bilateral_farewell=_bilateral_farewell(rows),
                clinginess=_clinginess(),
                pending_count=pending,
                calendar_state=_calendar_state(),
            )
        except Exception as exc:
            _warn("sleep_rhythm: state advance failed (error=%s)", _type_name(exc))
            return None
        state = getattr(decision, "state", None)
        if state is not None:
            _state = state
        plan = getattr(decision, "plan", None)
        if plan is not None:
            _plan = plan
        if getattr(decision, "dirty", False) is True:
            _save()
        events = getattr(decision, "events", ())
        need_catchup = getattr(decision, "request_catchup", False) is True
    if isinstance(events, (tuple, list)):
        for item in events:
            if isinstance(item, tuple) and len(item) == 2:
                _publish(item[0], item[1])
    if need_catchup:
        _request_catchup()
    return decision, last, pending


# --------------------------------------------------------------------------- 后台低频本地 tick


def scheduled_jobs() -> tuple:
    """挂钩：返回 ``((间隔秒, tick),)``；未激活时返回 ``()``。tick 纯本地、零网络、零模型。"""
    if _params is None or _state is None:
        return ()
    try:
        interval = float(_TICK_SECONDS)
        if not interval > 0 or interval != interval:
            return ()
        return ((interval, _tick),)
    except Exception as exc:
        _warn("sleep_rhythm: scheduled_jobs failed (error=%s)", _type_name(exc))
        return ()


def _tick() -> None:
    """推进四态（含到点自动上线与补课请求）；**绝不联网、绝不调模型、绝不起线程**。"""
    if _params is None or _state is None:
        return
    try:
        _poll_catchup()
    except Exception as exc:  # pragma: no cover - 轮询内部已隔离
        _warn("sleep_rhythm: catchup polling failed (error=%s)", _type_name(exc))
    _step()


# --------------------------------------------------------------------------- 推理闸门 / 动态区 / 状态暴露


def _gate_signal_class() -> object:
    """取宿主 ``GateSignal`` 类型（宿主已加载时直接读 ``sys.modules``，零 import）。

    拿不到类型 → 返回 ``None``，闸门**放行**（宿主 fail-open，拦截决策归宿主）；
    绝不返回自造的鸭子类型对象去冒充宿主类型。
    """
    global _gate_class, _gate_warned
    cached = _gate_class
    if cached is not None:
        return cached
    try:
        import sys

        module = sys.modules.get("app.mod_host")
        if module is None:
            import importlib

            module = importlib.import_module("app.mod_host")
        candidate = getattr(module, "GateSignal", None)
    except Exception as exc:
        if not _gate_warned:
            _gate_warned = True
            _warn("sleep_rhythm: gate signal type unavailable (error=%s); gate stays fail-open",
                  _type_name(exc))
        return None
    if not isinstance(candidate, type):
        if not _gate_warned:
            _gate_warned = True
            _warn("sleep_rhythm: gate signal type unusable; gate stays fail-open")
        return None
    _gate_class = candidate
    return candidate


def gate_signal(turn: object) -> object:
    """挂钩：只产出**客观状态**——``SLEEPING`` → ``GateSignal(state="sleeping")``，其余 ``None``。

    拦截决策归宿主；任何异常 → 记 1 条脱敏日志并放行（绝不抛给宿主）。
    """
    try:
        stepped = _step(_turn_now(turn))
        if stepped is None:
            return None
        decision = stepped[0]
        if getattr(decision, "gate", None) != GATE_SLEEPING:
            return None
        signal_class = _gate_signal_class()
        if signal_class is None:
            return None
        plan = getattr(decision, "plan", None)
        wake = _number(getattr(plan, "planned_wake", None))
        return signal_class(state=GATE_SLEEPING, wake_at=int(wake) if wake else None)
    except Exception as exc:
        _warn("sleep_rhythm: gate signal failed (error=%s); letting the turn through", _type_name(exc))
        return None


def dynamic_blocks(turn: object) -> tuple:
    """挂钩：睡前收敛提示 / 硬上限临近预告 / 跨夜首句客观时间锚点；只进动态区尾部。

    普通在线时段返回 ``()``（不打扰对话）；任何异常 → 记 1 条脱敏日志并返回 ``()``。
    """
    global _bridged_cycle
    try:
        stepped = _step(_turn_now(turn))
        if stepped is None:
            return ()
        decision, last, pending = stepped
        blocks: list = []
        prompt = getattr(decision, "prompt_block", "")
        if isinstance(prompt, str) and prompt.strip():
            blocks.append(prompt)
            return tuple(blocks)
        # 非睡前过渡期：只在「跨夜后的第一条消息」给一次极轻的客观时间锚点。
        plan = getattr(decision, "plan", None)
        if plan is None:
            return ()
        engine = _module("engine")
        with _lock:
            already = _bridged_cycle == getattr(plan, "cycle_id", None)
            bridge = engine.bridge_block(
                _turn_now(turn) if _turn_now(turn) is not None else _now(),
                plan,
                last,
                pending_count=pending,
                already_bridged=already,
            )
            if isinstance(bridge, str) and bridge.strip():
                _bridged_cycle = getattr(plan, "cycle_id", None)
                blocks.append(bridge)
        return tuple(blocks)
    except Exception as exc:
        _warn("sleep_rhythm: dynamic block failed (error=%s)", _type_name(exc))
        return ()


def exposed_state() -> dict:
    """挂钩：纯 JSON 只读状态（四态 / 进入时间 / 已采样计划 / 晚睡偏移 / 积压水位）；未激活返回空 dict。"""
    with _lock:
        if _params is None or _state is None:
            return {}
        current_state = _state
        current_plan = _plan
    try:
        state = _module("engine").exposed(current_state, current_plan)
    except Exception as exc:
        _warn("sleep_rhythm: exposed_state failed (error=%s)", _type_name(exc))
        return {}
    return state if isinstance(state, dict) else {}


def on_event(name: object, payload: object) -> None:
    """事件订阅口：本阶段**不消费**任何上游事件（只读状态口已覆盖联动），保持静默且永不抛异常。"""
    return None


# --------------------------------------------------------------------------- 管理员命令


def _command(argument: object) -> str:
    """``/sleep`` 处理器：必须返回 ``str``；任何异常 → 1 条脱敏日志 + 失败文案。"""
    try:
        return _dispatch(argument)
    except Exception as exc:
        _warn("sleep_rhythm: command failed (error=%s)", _type_name(exc))
        return "sleep_rhythm 命令执行失败（详见日志）"


def _dispatch(argument: object) -> str:
    global _state, _plan
    text = argument if isinstance(argument, str) else ""
    stripped = text.strip()
    if not stripped:
        with _lock:
            if _params is None or _state is None:
                return "sleep_rhythm 未激活"
        return USAGE
    action = stripped.split()[0].lower()
    if action not in ("status", "wake", "wind", "sleep", "wake_catchup"):
        with _lock:
            if _params is None or _state is None:
                return "sleep_rhythm 未激活"
        return USAGE

    engine = _module("engine")
    with _lock:
        params = _params
        if params is None or _state is None:
            return "sleep_rhythm 未激活"
        rows = _window()
        pending = _pending(rows, params)
        now = _now()

        if action == "status":
            lines = [engine.status_text(_state, _plan, now)]
            lines.append(f"实质积压：{pending} 条（纯礼貌道别回声不计入）")
            lines.append("在途补课：" + ("有" if _catchup_future is not None else "无"))
            return "\n".join(lines)

        if action == "wake":
            decision = engine.manual_wake(_state, params, now, pending_count=pending)
        elif action == "wind":
            decision = engine.manual_wind(_state, params, now, pending_count=pending)
        elif action == "sleep":
            decision = engine.manual_sleep(_state, params, now, pending_count=pending,
                                           bilateral_farewell=_bilateral_farewell(rows))
        else:
            decision = engine.manual_wake_catchup(_state, params, now, pending_count=pending)

        state = getattr(decision, "state", None)
        if state is not None:
            _state = state
        plan = getattr(decision, "plan", None)
        if plan is not None:
            _plan = plan
        if getattr(decision, "dirty", False) is True:
            _save()
        events = getattr(decision, "events", ())
        need_catchup = getattr(decision, "request_catchup", False) is True

    published = 0
    if isinstance(events, (tuple, list)):
        for item in events:
            if isinstance(item, tuple) and len(item) == 2 and _publish(item[0], item[1]):
                published += 1
    if need_catchup:
        _request_catchup()
    name = getattr(getattr(decision, "state", None), "state", "未知")
    return "\n".join((
        f"/sleep {action}：当前状态 {name}",
        f"广播事件：{published} 条｜补课请求：{'已发起' if need_catchup else '无'}",
    ))
