"""``weather_sense`` 宿主入口（Stage 3 · 宿主挂钩与按需 / 引信闭环）。

本文件是本 mod 与宿主之间的**唯一**入口，只做「挂钩适配 + 失败隔离」，业务逻辑全部在同包的
``params`` / ``net`` / ``cache`` / ``forecast`` / ``rules`` / ``runtime`` / ``vocab`` 中。

边界红线（mods/AGENTS.md + DESIGN.md / LINKAGE.md / MOD_SPEC.md §3）：

- **不改本体**：不修改主项目 ``app/`` 下任何现有文件，不改主链路入口与协调层、模型客户端的公开
  契约；本模块**不 import** 宿主包，也不 import 任何兄弟 mod。
- **不进静态头部**：任何气象内容只走动态区尾部注入（``dynamic_blocks``），**绝不进**
  ``system_instruction``。
- **零主动通道**：不实现任何主动出站 / 推理闸门类挂钩，不调用宿主主动回合或出站投递，不触碰宿主
  会话层私有方法，不伪造 user 行；本 mod 只做「后台静默缓存 + 纯规则判定 + 动态区注入 + 规则总线
  命中 + 事件投递」。引信只经 ``peer.publish`` 投递给 ``mind_spark``，**是否开口全权由下游总闸门
  裁决**，本模块绝不自行绕过总闸门发言。
- **零外部依赖**：只用标准库与既有 ``yaml``（由 ``params`` 间接使用）；不引入任何模型 SDK。
- **模块级零副作用**：import 本模块不读文件、不写文件、不打日志、不发起网络、不起任何后台执行体
  或并发 / 子进程类原语（源码扫描哨兵会拒绝此类模块名出现在 ``mods/**/*.py`` 中）。
  ``params.yaml`` / ``cooldown.json`` 只在 ``on_process_start()`` 读取。
- **失败隔离**：任何钩子异常 → 记**恰 1 条脱敏日志**（只记阶段标识与异常类型名，绝不记 URL、
  响应正文、文件内容或异常消息）并返回安全默认值；绝不抛给宿主，绝不吞异常伪装成功。
- **默认关闭**：出厂 ``enabled = false``；关闭态主链路输出与静态头逐字节不变、零额外 IO、
  零日志、零网络。
- **零虚构编造**：不编造线下经历、物理动作、生理感受或情绪借口；无锚点保持沉默
  （No-Anchor, No-Speak）。
- **双边视角同步**：被动注入前先只读宿主活跃窗口，若**双边**对话当天已经聊过天气，
  立即停止重复注入（防复读）。
- **不在用户发消息时联网**：只有 ``scheduled_jobs()`` 的周期回调与管理员 ``/weather refresh``
  会触碰网络入口；``dynamic_blocks`` / ``on_rule_hits`` 一律只读内存与本地缓存。
"""
from __future__ import annotations

import logging
import time
from datetime import date as _calendar_date
from datetime import timedelta as _timedelta
from pathlib import Path

from . import cache as ws_cache
from . import forecast as ws_forecast
from . import params as ws_params
from . import rules as ws_rules
from . import runtime as ws_runtime
from . import vocab as ws_vocab

__all__ = (
    "COMMAND_NAME",
    "MOD_NAME",
    "USAGE",
    "bind_commands",
    "bind_peer",
    "bind_rules",
    "bind_view",
    "dynamic_blocks",
    "exposed_state",
    "find_repo_root",
    "on_process_start",
    "on_process_stop",
    "on_rule_hits",
    "scheduled_jobs",
)

#: 宿主侧使用的 mod 名称（与 ``config/mods/weather_sense.yaml``、``modsdata/weather_sense/`` 一致）。
MOD_NAME = "weather_sense"

#: 管理员调试命令（CC-03；仅管理员生效，名字与权限均由宿主裁决）。
COMMAND_NAME = "/weather"
USAGE = "/weather status | refresh | sim <cliff_drop|cliff_rise|feels_gap|severe|clearing>"

#: 向 ``mind_spark`` 投递的标准外部引信事件名（与 ``rules.SIGNAL_NAME`` 同一口径）。
SPARK_EVENT = ws_rules.SIGNAL_NAME

#: ``/weather sim`` 构造合成气象时使用的「过去天数」（用于连续阴雨统计）。
_SIM_PAST_DAYS = 3

#: ``/weather sim`` 的类型别名 → ``rules.KINDS`` 稳定标识。
_SIM_ALIASES: dict[str, str] = {
    "cliff_drop": "cliff_drop",
    "断崖降温": "cliff_drop",
    "降温": "cliff_drop",
    "cliff_rise": "cliff_rise",
    "断崖升温": "cliff_rise",
    "升温": "cliff_rise",
    "feels_gap": "feels_gap",
    "体感": "feels_gap",
    "体感背离": "feels_gap",
    "severe": "severe",
    "恶劣": "severe",
    "恶劣天气": "severe",
    "暴雨": "severe",
    "clearing": "clearing",
    "久阴骤晴": "clearing",
    "放晴": "clearing",
}

#: 合成气象行：(最高温, 最低温, 体感最高, 体感最低, 降水 mm, 最大风速 km/h, 最高湿度 %, WMO 代码)。
_SIM_ROWS: dict[str, dict[str, tuple]] = {
    "cliff_drop": {
        "past": (22.0, 13.0, 22.5, 13.5, 0.0, 12.0, 55.0, 0),
        "today": (12.0, 5.0, 12.5, 5.5, 0.0, 12.0, 55.0, 0),
        "tomorrow": (13.0, 6.0, 13.5, 6.5, 0.0, 12.0, 55.0, 0),
    },
    "cliff_rise": {
        "past": (12.0, 5.0, 12.5, 5.5, 0.0, 12.0, 55.0, 0),
        "today": (22.0, 13.0, 22.5, 13.5, 0.0, 12.0, 55.0, 0),
        "tomorrow": (23.0, 14.0, 23.5, 14.5, 0.0, 12.0, 55.0, 0),
    },
    "feels_gap": {
        "past": (20.0, 11.0, 21.0, 11.5, 0.0, 15.0, 60.0, 0),
        "today": (20.0, 11.0, 28.0, 16.0, 0.0, 15.0, 60.0, 0),
        "tomorrow": (20.0, 11.0, 21.0, 11.5, 0.0, 15.0, 60.0, 0),
    },
    "severe": {
        "past": (20.0, 11.0, 21.0, 11.5, 0.0, 15.0, 60.0, 0),
        "today": (19.0, 10.0, 20.0, 10.5, 40.0, 45.0, 95.0, 95),
        "tomorrow": (20.0, 11.0, 21.0, 11.5, 2.0, 15.0, 60.0, 61),
    },
    "clearing": {
        "past": (16.0, 9.0, 17.0, 9.5, 5.0, 12.0, 85.0, 3),
        "today": (18.0, 10.0, 19.0, 10.5, 0.0, 12.0, 55.0, 0),
        "tomorrow": (19.0, 11.0, 20.0, 11.5, 0.0, 12.0, 55.0, 0),
    },
}

logger = logging.getLogger(__name__)

#: 宿主注入句柄与运行态（单次引用读取语义；模块级零 IO）。
_view: object | None = None
_peer: object | None = None
_runtime: object | None = None
_refresh_interval: float = float(ws_params.DEFAULTS.refresh_interval_seconds)
#: 本轮按需命中标记对应的回合指纹（防止标记跨轮残留）。
_hit_key: tuple | None = None


def _now() -> float:
    try:
        stamp = float(time.time())
    except Exception:  # pragma: no cover - time.time 不应失败
        return 0.0
    return stamp if stamp == stamp and stamp >= 0 else 0.0


def _type_name(exc: object) -> str:
    """异常类型名（只保留字母数字下划线并截断），绝不取异常消息。"""
    try:
        name = type(exc).__name__
    except Exception:
        return "unknown"
    cleaned = "".join(char for char in str(name) if char.isalnum() or char == "_")
    return (cleaned or "unknown")[:64]


def _field(source: object, name: str) -> object:
    """兼容对象属性与映射两种行形态的只读取值。"""
    if isinstance(source, dict):
        return source.get(name)
    return getattr(source, name, None)


def _turn_key(turn: object) -> tuple | None:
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


def find_repo_root(source: Path) -> Path | None:
    """向上寻找同时含 ``ARCHITECTURE.md`` 与 ``config.example.yaml`` 的仓库根；不做任何写操作。"""
    try:
        for parent in Path(source).resolve().parents:
            if (parent / "ARCHITECTURE.md").is_file() and (parent / "config.example.yaml").is_file():
                return parent
    except Exception:
        return None
    return None


# ---------------------------------------------------------------------- 宿主句柄注入


def bind_view(view: object | None) -> None:
    """只读数据口；``None`` = 无视图（退回独立运行，绝不自造读取通道）。"""
    global _view
    _view = view


def bind_peer(peer: object | None) -> None:
    """mod 间协作口；本 mod 只用它投递 ``spark_signal``，无句柄即自然降级。"""
    global _peer
    _peer = peer


def bind_rules(handle: object) -> None:
    """CC-11 规则总线：注册唯一规则 ID（普通词表，宿主统一做字面安全转义）。

    注册被拒或抛异常 → 记**恰 1 条脱敏 WARNING**，按需气象响应保持关闭；绝不向宿主抛异常。
    """
    register = getattr(handle, "register", None) if handle is not None else None
    if not callable(register):
        logger.warning("weather_sense: rule handle unavailable; on-demand matching stays off")
        return
    try:
        accepted = register(
            ws_vocab.RULE_ID,
            keywords=ws_vocab.RULE_KEYWORDS,
            carry_turns=ws_vocab.CARRY_TURNS,
        )
    except Exception as exc:
        logger.warning("weather_sense: rule registration failed (error=%s); on-demand matching stays off",
                       _type_name(exc))
        return
    if not accepted:
        logger.warning("weather_sense: rule registration rejected; on-demand matching stays off")


def bind_commands(register: object) -> None:
    """CC-03：只经宿主 ``register`` 回调注册唯一管理员命令 ``/weather``。

    注册被拒（返回假值）或抛异常 → 记**恰 1 条脱敏 WARNING**；其余功能照常。
    """
    if not callable(register):
        logger.warning("weather_sense: command registration unavailable; /weather stays off")
        return
    try:
        accepted = register(COMMAND_NAME, _command, usage=USAGE)
    except Exception as exc:
        logger.warning("weather_sense: command registration failed (error=%s); /weather stays off",
                       _type_name(exc))
        return
    if accepted is False:
        logger.warning("weather_sense: command registration rejected; /weather stays off")


# ---------------------------------------------------------------------- 生命周期


def on_process_start() -> None:
    """定位仓库根并加载 ``modsdata/weather_sense/params.yaml`` 与 ``cooldown.json``。

    任何失败 → 记恰 1 条脱敏 WARNING，本 mod 保持**未激活**（全部钩子返回安全默认值）。
    """
    global _runtime, _refresh_interval, _hit_key
    _runtime = None
    _hit_key = None
    _refresh_interval = float(ws_params.DEFAULTS.refresh_interval_seconds)
    try:
        root = find_repo_root(Path(__file__))
        if root is None:
            logger.warning("weather_sense: repository root not found; module stays inactive")
            return
        data_dir = root / "modsdata" / MOD_NAME
        params = ws_params.load_params(data_dir / ws_params.PARAMS_FILE_NAME)
        # 预读一次冷却状态：损坏时由 cache 层记恰 1 条脱敏 WARNING，绝不抛异常。
        ws_cache.load_cooldown(data_dir)
        interval = getattr(params, "refresh_interval_seconds", None)
        if type(interval) is int and interval > 0:
            _refresh_interval = float(interval)
        _runtime = ws_runtime.Runtime(data_dir, params)
    except Exception as exc:
        _runtime = None
        logger.warning("weather_sense: initialization failed (error=%s); module stays inactive",
                       _type_name(exc))


def on_process_stop() -> None:
    """进程结束：释放运行态引用（不做任何 IO、不打日志）。"""
    global _runtime, _hit_key
    _runtime = None
    _hit_key = None


# ---------------------------------------------------------------------- 后台静默刷新


def scheduled_jobs() -> tuple[tuple[float, object], ...]:
    """挂钩 6：返回 ``((刷新间隔秒, tick),)``；未激活或间隔非法时返回 ``()``。"""
    runtime = _runtime
    if runtime is None:
        return ()
    try:
        interval = float(_refresh_interval)
        if not interval > 0 or interval != interval:
            return ()
        return ((interval, _tick),)
    except Exception as exc:
        logger.warning("weather_sense: scheduled_jobs failed (error=%s)", _type_name(exc))
        return ()


def _tick() -> None:
    """后台静默刷新 + 纯规则判定 + 引信投递；**绝不**在同步对话钩子内联网。"""
    runtime = _runtime
    if runtime is None:
        return
    try:
        runtime.refresh()
    except Exception as exc:
        logger.warning("weather_sense: scheduled refresh failed (error=%s)", _type_name(exc))
        return
    try:
        _publish_sparks(runtime)
    except Exception as exc:
        logger.warning("weather_sense: scheduled spark delivery failed (error=%s)", _type_name(exc))


def _publish_sparks(runtime: object) -> int:
    """把标准 ``spark_signal`` 投递给订阅方；无句柄 / 无订阅者即自然降级（返回 0）。"""
    peer = _peer
    publish = getattr(peer, "publish", None) if peer is not None else None
    if not callable(publish):
        return 0  # 无协作通道：不消费冷却状态，也不自行绕过总闸门发言
    try:
        payloads = runtime.spark_signals()
    except Exception as exc:
        logger.warning("weather_sense: spark signal build failed (error=%s)", _type_name(exc))
        return 0
    if not isinstance(payloads, (tuple, list)):
        logger.warning("weather_sense: spark signal payload unusable; nothing published")
        return 0
    published = 0
    for payload in payloads:
        if not isinstance(payload, dict) or not payload:
            continue
        try:
            publish(SPARK_EVENT, payload)
        except Exception as exc:
            logger.warning("weather_sense: spark publish failed (error=%s)", _type_name(exc))
            return published
        published += 1
    return published


# ---------------------------------------------------------------------- 规则命中 / 动态区


def on_rule_hits(turn: object, hits: object) -> None:
    """CC-11 命中回调：仅置位**本轮**按需标记（追问顺延由宿主统一维护）。"""
    global _hit_key
    runtime = _runtime
    if runtime is None:
        return
    try:
        matched = False
        for hit in hits if isinstance(hits, (tuple, list)) else ():
            rule_id = _field(hit, "rule_id")
            if rule_id == ws_vocab.RULE_ID:
                matched = True
                break
        if not matched:
            return
        runtime.mark_rule_hit()
        _hit_key = _turn_key(turn)
    except Exception as exc:
        logger.warning("weather_sense: rule hit handling failed (error=%s)", _type_name(exc))


def dynamic_blocks(turn: object) -> tuple[str, ...]:
    """挂钩 2：被动异常块（当日防复读）+ 本轮命中时的按需今明摘要；无数据 / 普通天气返回 ``()``。"""
    runtime = _runtime
    if runtime is None:
        return ()
    try:
        _sync_bilateral(runtime)
        blocks: list[str] = []
        passive = runtime.passive_block()
        if isinstance(passive, str) and passive.strip():
            blocks.append(passive)
        on_demand = _consume_on_demand(runtime, turn)
        if on_demand:
            blocks.append(on_demand)
        return tuple(blocks)
    except Exception as exc:
        logger.warning("weather_sense: dynamic block failed (error=%s)", _type_name(exc))
        return ()
    finally:
        try:
            runtime.clear_rule_hit()
        except Exception:  # pragma: no cover - 清位失败不得影响主链路
            pass


def _consume_on_demand(runtime: object, turn: object) -> str:
    """本轮按需摘要；标记与当前回合指纹不符（跨轮残留）时丢弃。"""
    if not runtime.rule_hit_pending():
        return ""
    hit_key = _hit_key
    current = _turn_key(turn)
    if hit_key is not None and current is not None and hit_key != current:
        return ""
    block = runtime.on_demand_block()
    return block if isinstance(block, str) and block.strip() else ""


def _sync_bilateral(runtime: object) -> None:
    """双边视角：只读宿主活跃窗口，当天任一侧已经聊过天气 → 立刻停止被动注入。"""
    view = _view
    reader = getattr(view, "active_window", None) if view is not None else None
    if not callable(reader):
        return
    try:
        messages = reader()
    except Exception as exc:
        logger.warning("weather_sense: active window unavailable (error=%s); bilateral check skipped",
                       _type_name(exc))
        return
    if not isinstance(messages, (tuple, list)):
        return
    today = ws_cache.day_key(_now())
    if not today:
        return
    for message in messages:
        text = _field(message, "text")
        if not isinstance(text, str) or not ws_vocab.mentions_weather(text):
            continue
        stamp = _field(message, "ts")
        if type(stamp) not in (int, float) or isinstance(stamp, bool):
            continue  # 无可信时间戳 → 不做「当天」判定，避免永久静默
        if ws_cache.day_key(float(stamp)) != today:
            continue
        runtime.mark_discussed()
        return


def exposed_state() -> dict:
    """挂钩 11：纯 JSON 只读状态；未激活返回空 dict。"""
    runtime = _runtime
    if runtime is None:
        return {}
    try:
        state = runtime.exposed()
    except Exception as exc:
        logger.warning("weather_sense: exposed_state failed (error=%s)", _type_name(exc))
        return {}
    return state if isinstance(state, dict) else {}


# ---------------------------------------------------------------------- 管理员命令


def _command(argument: object) -> str:
    """``/weather`` 处理器：必须返回 ``str``；任何异常 → 1 条脱敏日志 + 失败文案。"""
    try:
        return _dispatch_command(argument)
    except Exception as exc:
        logger.warning("weather_sense: command failed (error=%s)", _type_name(exc))
        return "weather_sense 命令执行失败（详见日志）"


def _dispatch_command(argument: object) -> str:
    runtime = _runtime
    if runtime is None:
        return "weather_sense 未激活"
    parts = (argument if isinstance(argument, str) else "").split()
    if not parts:
        return USAGE
    action = parts[0].lower()

    if action == "status":
        state = runtime.exposed()
        summary = runtime.summary()
        if not isinstance(state, dict):
            state = {}
        fetched = state.get("fetched_at")
        fresh = "新鲜" if state.get("cache_fresh") else "陈旧或无"
        kinds = state.get("anomaly_kinds")
        kinds_text = "、".join(item for item in kinds if isinstance(item, str)) if isinstance(kinds, list) else ""
        return "\n".join((
            summary if isinstance(summary, str) and summary else "气象状态：暂无有效客观气象数据",
            f"缓存：{fresh}｜最近抓取：{fetched if fetched is not None else '无'}｜"
            f"异动类型：{kinds_text or '无'}｜"
            f"按需命中：{'是' if state.get('rule_hit_pending') else '否'}",
        ))

    if action == "refresh":
        has_loc = getattr(runtime, "has_location", None)
        if callable(has_loc) and not has_loc():
            return (
                "未配置经纬度，跳过联网刷新；请在 modsdata/weather_sense/params.yaml 中配置 latitude 与 longitude"
                "｜当前异动：无｜已投递引信：0 条"
            )
        refreshed = bool(runtime.refresh())
        published = _publish_sparks(runtime)
        anomalies = runtime.evaluate()
        kinds = [getattr(item, "kind", "") for item in anomalies if isinstance(getattr(item, "kind", None), str)]
        head = "已立即刷新一次气象缓存" if refreshed else "刷新失败：沿用旧缓存或暂无数据"
        return f"{head}｜当前异动：{'、'.join(kinds) or '无'}｜已投递引信：{published} 条"

    if action == "sim":
        if len(parts) < 2:
            return USAGE
        kind = _SIM_ALIASES.get(parts[1].lower()) or _SIM_ALIASES.get(parts[1])
        if kind is None:
            return USAGE
        return _simulate(runtime, kind)

    return USAGE


def _sim_payload(kind: str, now: float) -> dict | None:
    """构造一份**纯合成**的受控响应体（零网络、零落盘），用于管理员联调。"""
    rows = _SIM_ROWS.get(kind)
    if rows is None:
        return None
    try:
        base = _calendar_date.fromtimestamp(now)
    except Exception:
        return None
    past = rows["past"]
    ordered = [past, past, past, rows["today"], rows["tomorrow"]]
    dates = [(base + _timedelta(days=offset)).isoformat()
             for offset in (-3, -2, -1, 0, 1)]
    daily = {
        "time": dates,
        "temperature_2m_max": [row[0] for row in ordered],
        "temperature_2m_min": [row[1] for row in ordered],
        "apparent_temperature_max": [row[2] for row in ordered],
        "apparent_temperature_min": [row[3] for row in ordered],
        "precipitation_sum": [row[4] for row in ordered],
        "wind_speed_10m_max": [row[5] for row in ordered],
        "relative_humidity_2m_max": [row[6] for row in ordered],
        "weather_code": [row[7] for row in ordered],
    }
    return {"daily": daily}


def _simulate(runtime: object, kind: str) -> str:
    """条件模拟：临时替换内存气象 → 判定 → 预览注入块并投递引信 → **完整还原**，零残留。"""
    now_fn = getattr(runtime, "_now", None)
    now = now_fn() if callable(now_fn) else _now()
    payload = _sim_payload(kind, now)
    if payload is None:
        return "模拟失败：无法构造该类型的气象数据"
    parsed = ws_forecast.parse_forecast(payload, past_days=_SIM_PAST_DAYS)
    if parsed is None:
        return "模拟失败：构造的气象数据未通过校验"

    saved = (runtime._forecast, runtime._payload, runtime._fetched_at, runtime._fresh)
    kinds: list[str] = []
    preview = ""
    published = 0
    try:
        runtime._forecast = parsed
        runtime._payload = payload
        runtime._fetched_at = now
        runtime._fresh = True
        anomalies = runtime.evaluate()
        kinds = [getattr(item, "kind", "") for item in anomalies
                 if isinstance(getattr(item, "kind", None), str)]
        preview = ws_rules.anomaly_block(anomalies[0]) if anomalies else ""
        peer = _peer
        publish = getattr(peer, "publish", None) if peer is not None else None
        if callable(publish):
            for anomaly in anomalies:
                signal = ws_rules.spark_payload(anomaly, now=now)
                if not isinstance(signal, dict) or not signal:
                    continue
                try:
                    publish(SPARK_EVENT, signal)
                except Exception as exc:
                    logger.warning("weather_sense: simulated spark publish failed (error=%s)",
                                   _type_name(exc))
                    break
                published += 1
    finally:
        runtime._forecast, runtime._payload, runtime._fetched_at, runtime._fresh = saved

    channel = "已投递" if published else "未投递（无订阅通道或无异动）"
    return "\n".join((
        f"模拟 {kind}：命中异动 {'、'.join(kinds) or '无'}",
        f"动态区注入预览：{preview if preview else '（无注入）'}",
        f"引信：{channel} {published} 条",
    ))
