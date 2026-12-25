"""``weather_sense`` 运行态引擎（Stage 3 · 宿主入口闭环的纯运行态层）。

职责边界（严格）：

- **零宿主依赖**：只相对 import 本 mod 的 ``params`` / ``net`` / ``cache`` / ``forecast`` /
  ``rules``；不 import ``app``、不 import 任何兄弟 mod、不 import 任何模型 SDK；
- **零并发原语**：不创建任何后台执行体、调度器、锁或子进程类对象，刷新时机完全由宿主
  ``scheduled_jobs()`` 的周期回调决定；
- **不在用户发消息时联网**：只有 :meth:`Runtime.refresh` 会触碰网络入口，动态区判定
  （:meth:`Runtime.passive_block` / :meth:`Runtime.on_demand_block`）一律只读内存与本地缓存；
- **可注入**：时钟（``clock``）与联网 opener（``opener``）均可注入，单测零真实网络、零真实
  系统时间依赖；
- **失败隔离**：任何公开方法内部消化异常，**恰 1 条脱敏 WARNING**（只记阶段标识与异常类型名，
  绝不记录 URL、响应正文、文件内容或异常消息），绝不外抛、绝不吞异常伪装成功；
  下层（``net`` / ``cache``）已各自记过 1 条日志的失败路径，本层**不再叠加**第二条；
- **零虚构编造**：只陈述客观数值与 WMO 天气类型；无有效客观气象即保持沉默
  （No-Anchor, No-Speak）；
- **不进静态头部**：本模块产出的任何文本只允许由宿主拼进动态区尾部；
- **落位红线**：只经 ``cache`` 写 ``modsdata/weather_sense/``，绝不触碰 ``memory/`` 与 ``data/``。

冷却语义（``cooldown.json``；每个标签只保留这一套三字段状态）：

- ``mentioned_day``：被动背景注入与双边对话的**当日防复读**标记；
- ``last_sent_at``：仅供被动背景注入使用的最近时间戳，受
  ``daily_mention_lock_seconds`` 约束；
- ``last_spark_at``：仅供主动引信使用的最近时间戳，受 ``anomaly_cooldown_seconds`` 约束。

两种去向独立冷却、互不抑制；任一去向后更新自己的字段时必须保留另外两个字段。旧状态文件
缺少 ``last_spark_at`` 时按 ``0`` 兼容，绝不把旧的 ``last_sent_at`` 迁移成引信时间戳。
"""

from __future__ import annotations

import logging
import time

from . import cache as ws_cache
from . import forecast as ws_forecast
from . import net as ws_net
from . import params as ws_params
from . import rules as ws_rules

__all__ = [
    "DAILY_FIELDS",
    "FORECAST_DAYS",
    "PAST_DAYS",
    "Runtime",
]

logger = logging.getLogger(__name__)

#: 请求的 ``daily`` 客观量字段（全部为 Open-Meteo 官方字段名）。
DAILY_FIELDS: tuple[str, ...] = (
    "temperature_2m_max",
    "temperature_2m_min",
    "apparent_temperature_max",
    "apparent_temperature_min",
    "precipitation_sum",
    "wind_speed_10m_max",
    "relative_humidity_2m_max",
    "weather_code",
)

#: 今日 + 明日（外加过去天数用于温差与连续阴雨统计，默认至少 3 天以支持久阴骤晴）。
FORECAST_DAYS = 2
PAST_DAYS = 3

#: 脱敏日志用的阶段标识（不含任何外部内容）。
_STAGE_REFRESH = "refresh"
_STAGE_EVALUATE = "evaluate"
_STAGE_PASSIVE = "passive"
_STAGE_ON_DEMAND = "on_demand"
_STAGE_SPARK = "spark"
_STAGE_STATE = "state"


def _type_name(exc: object) -> str:
    """异常类型名（只保留字母数字下划线，长度截断），绝不取异常消息。"""
    name = type(exc).__name__
    cleaned = "".join(char for char in name if char.isalnum() or char == "_")
    return (cleaned or "unknown")[:64]


def _number(value: object) -> float | None:
    if type(value) in (int, float):
        try:
            number = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError, OverflowError):
            return None
        if number != number or number in (float("inf"), float("-inf")):
            return None
        return number
    return None


def _int(value: object) -> int | None:
    return value if type(value) is int else None


class Runtime:
    """气象感知运行态引擎（无宿主依赖、无并发原语、时钟与 opener 可注入）。

    参数：
    - ``data_dir``：``modsdata/weather_sense/``（只经 ``cache`` 落盘）；
    - ``params``：``params.Params`` 实例；非法 / 缺失时回退 ``params.DEFAULTS``；
    - ``clock``：返回秒级时间戳的可调用对象（默认 ``time.time``）；
    - ``opener``：注入 ``net`` 的假 opener（单测零真实网络）。
    """

    __slots__ = ("_data_dir", "_params", "_clock", "_opener", "_forecast", "_payload",
                 "_fetched_at", "_fresh", "_rule_hit")

    def __init__(self, data_dir, params=None, *, clock=None, opener=None) -> None:
        # 非法目录原样交给 cache 层判定（cache 会记 1 条脱敏 WARNING 并回退默认，绝不抛）。
        self._data_dir = data_dir
        self._params = params if params is not None else ws_params.DEFAULTS
        self._clock = clock if callable(clock) else time.time
        self._opener = opener
        self._forecast = None
        self._payload = None
        self._fetched_at = None
        self._fresh = False
        self._rule_hit = False

    # ------------------------------------------------------------------ 基础工具

    def _now(self) -> float:
        try:
            stamp = _number(self._clock())
        except Exception:
            stamp = None
        return stamp if stamp is not None and stamp >= 0 else float(time.time())

    def _param_number(self, name: str, default: float) -> float:
        value = _number(getattr(self._params, name, None))
        return default if value is None else value

    def _param_int(self, name: str, default: int) -> int:
        value = _int(getattr(self._params, name, None))
        return default if value is None or value < 0 else value

    def _past_days(self) -> int:
        streak = self._param_int("overcast_streak_days", ws_params.DEFAULTS.overcast_streak_days)
        return max(1, min(ws_forecast.MAX_PAST_DAYS, streak))

    def has_location(self) -> bool:
        """经纬度是否已配置有效数值（未配置时静默关闭联网）。"""
        lat = _number(getattr(self._params, "latitude", None))
        lon = _number(getattr(self._params, "longitude", None))
        return lat is not None and lon is not None and -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0

    def _safe(self, stage: str, action, default):
        """统一失败隔离：任何异常 → 恰 1 条脱敏 WARNING + 返回降级默认值。"""
        try:
            return action()
        except Exception as exc:  # 绝不外抛，绝不伪装成功
            logger.warning("weather_sense.runtime: %s failed (error=%s)", stage, _type_name(exc))
            return default

    # ------------------------------------------------------------------ 后台静默刷新

    def refresh(self) -> bool:
        """后台静默刷新：抓取 → 解析 → 落盘；成功返回 ``True``。

        失败（联网 / 解析 / 落盘）一律**沿用旧缓存**，并且只保留 1 条脱敏 WARNING：
        联网与落盘失败已由 ``net`` / ``cache`` 各自记录，本层不叠加。
        """
        return bool(self._safe(_STAGE_REFRESH, self._refresh, False))

    def _refresh(self) -> bool:
        if not self.has_location():
            # 未配置经纬度：静默不发网络请求、不打告警、不抛异常。
            return False
        now = self._now()
        latitude = _number(getattr(self._params, "latitude", None))
        longitude = _number(getattr(self._params, "longitude", None))
        timeout = self._param_number("request_timeout_seconds",
                                     ws_params.DEFAULTS.request_timeout_seconds)
        max_bytes = self._param_int("max_response_bytes", ws_params.DEFAULTS.max_response_bytes)
        past_days = self._past_days()
        payload = ws_net.fetch_forecast(
            latitude,
            longitude,
            opener=self._opener,
            timeout=timeout,
            max_bytes=max_bytes,
            daily=DAILY_FIELDS,
            forecast_days=FORECAST_DAYS,
            past_days=past_days,
            timezone="auto",
        )
        if not isinstance(payload, dict):
            # net 已记恰 1 条脱敏 WARNING；沿用旧缓存，不叠加日志。
            return False
        parsed = ws_forecast.parse_forecast(payload, past_days=past_days)
        if parsed is None:
            logger.warning("weather_sense.runtime: %s failed (error=unparsable_payload)",
                           _STAGE_REFRESH)
            return False
        # 落盘失败由 cache 记 1 条 WARNING；内存中的本次结果仍然可用。
        ws_cache.save_forecast(self._data_dir, payload, now=now)
        self._payload = payload
        self._forecast = parsed
        self._fetched_at = now
        self._fresh = True
        return True

    # ------------------------------------------------------------------ 读取当前客观气象

    def _cached_forecast(self, now: float):
        """只读本地缓存 → 归一气象；无数据 / 跨日陈旧 / 不可解析一律 ``None``。"""
        payload, fresh = ws_cache.load_forecast(
            self._data_dir, now=now, ttl=self._param_number("cache_ttl_seconds",
                                                            ws_params.DEFAULTS.cache_ttl_seconds),
        )
        if not isinstance(payload, dict):
            return None, False
        parsed = ws_forecast.parse_forecast(payload, past_days=self._past_days())
        if parsed is None:
            logger.warning("weather_sense.runtime: cached forecast unusable (error=unparsable_cache)")
            return None, False
        if not fresh and parsed.today.date != ws_cache.day_key(now):
            # 过期且已跨自然日：旧事实不再代表今天，保持沉默。
            return None, False
        return parsed, bool(fresh)

    def forecast(self):
        """当前客观气象（本进程已刷新则用内存值，否则只读本地缓存）；无数据即 ``None``。"""
        return self._safe(_STAGE_EVALUATE, self._forecast_now, None)

    def _forecast_now(self):
        now = self._now()
        if self._forecast is not None:
            ttl = self._param_number("cache_ttl_seconds", ws_params.DEFAULTS.cache_ttl_seconds)
            fetched = _number(self._fetched_at)
            if fetched is None or now < fetched or (now - fetched) > ttl:
                self._fresh = False
            today_date = getattr(getattr(self._forecast, "today", None), "date", "")
            if not self._fresh and today_date != ws_cache.day_key(now):
                # 过期且已跨自然日：内存缓存立即失效，不再复用昨日气象事实。
                self._forecast = None
                self._payload = None
                self._fetched_at = None
                self._fresh = False
                return None
            return self._forecast
        parsed, fresh = self._cached_forecast(now)
        if parsed is None:
            self._fresh = False
            return None
        self._forecast = parsed
        self._fresh = fresh
        if self._fetched_at is None:
            self._fetched_at = now
        return parsed

    # ------------------------------------------------------------------ 纯规则判定

    def evaluate(self):
        """四类气象异动的纯规则判定；普通天气 / 无数据一律空元组。"""
        return self._safe(_STAGE_EVALUATE, self._evaluate, ())

    def _evaluate(self):
        forecast = self._forecast_now()
        if forecast is None:
            return ()
        found = ws_rules.detect(forecast, self._params)
        return tuple(found) if isinstance(found, tuple) else ()

    # ------------------------------------------------------------------ 冷却状态

    def _cooldown(self, now: float) -> dict:
        entries = ws_cache.load_cooldown(self._data_dir)
        if not isinstance(entries, dict):
            return {}
        pruned = ws_cache.prune_cooldown(entries, now=now)
        return pruned if isinstance(pruned, dict) else {}

    @staticmethod
    def _entry(entries: dict, label: str) -> dict:
        """归一化单个标签的三字段状态；旧文件缺少引信时间戳时按 ``0`` 处理。"""
        item = entries.get(label)
        if not isinstance(item, dict):
            item = {}
        last_sent = _number(item.get("last_sent_at", 0))
        last_spark = _number(item.get("last_spark_at", 0))
        day = item.get("mentioned_day", "")
        return {
            "last_sent_at": 0.0 if last_sent is None or last_sent < 0 else last_sent,
            "last_spark_at": 0.0 if last_spark is None or last_spark < 0 else last_spark,
            "mentioned_day": day if type(day) is str else "",
        }

    # ------------------------------------------------------------------ 被动背景注入

    def passive_block(self) -> str:
        """异常天气被动背景块（客观事实 + 护栏）；普通天气 / 当日已提及 / 无数据即空串。"""
        return self._safe(_STAGE_PASSIVE, self._passive_block, "") or ""

    def _passive_block(self) -> str:
        anomalies = self._evaluate()
        if not anomalies:
            return ""
        now = self._now()
        today = ws_cache.day_key(now)
        lock = self._param_int("daily_mention_lock_seconds", 0)
        entries = self._cooldown(now)
        for anomaly in anomalies:
            label = getattr(anomaly, "cooldown_label", "")
            if not isinstance(label, str) or not label:
                continue
            entry = self._entry(entries, label)
            if today and entry["mentioned_day"] == today:
                continue  # 当天已提及 → 停止重复注入
            last = entry["last_sent_at"]
            if last > 0 and lock > 0 and now - last < lock:
                continue  # 防复读窗口内不再重复
            block = ws_rules.anomaly_block(anomaly)
            if not block:
                continue
            entries[label] = {
                "last_sent_at": now,
                "last_spark_at": entry["last_spark_at"],
                "mentioned_day": today,
            }
            ws_cache.save_cooldown(self._data_dir, entries)
            return block
        return ""

    def mark_discussed(self) -> bool:
        """双边视角回调：当天对话里已经聊过天气 → 立刻停止被动注入（防复读）。"""
        return bool(self._safe(_STAGE_PASSIVE, self._mark_discussed, False))

    def _mark_discussed(self) -> bool:
        anomalies = self._evaluate()
        if not anomalies:
            return False
        now = self._now()
        today = ws_cache.day_key(now)
        if not today:
            return False
        entries = self._cooldown(now)
        changed = False
        for anomaly in anomalies:
            label = getattr(anomaly, "cooldown_label", "")
            if not isinstance(label, str) or not label:
                continue
            entry = self._entry(entries, label)
            if entry["mentioned_day"] == today:
                continue
            entries[label] = {
                "last_sent_at": entry["last_sent_at"],
                "last_spark_at": entry["last_spark_at"],
                "mentioned_day": today,
            }
            changed = True
        if changed:
            ws_cache.save_cooldown(self._data_dir, entries)
        return changed

    # ------------------------------------------------------------------ 按需气象响应

    def mark_rule_hit(self) -> None:
        """规则总线命中 → 置位本轮按需标记（仅当轮有效，由宿主在回合末清位）。"""
        self._rule_hit = True

    def rule_hit_pending(self) -> bool:
        """本轮是否处于按需命中态。"""
        return bool(self._rule_hit)

    def clear_rule_hit(self) -> None:
        """回合末清位（标记绝不跨轮残留）。"""
        self._rule_hit = False

    def on_demand_block(self) -> str:
        """按需气象摘要块；未命中 / 无数据即空串（普通天气隐身）。"""
        return self._safe(_STAGE_ON_DEMAND, self._on_demand_block, "") or ""

    def _on_demand_block(self) -> str:
        if not self._rule_hit:
            return ""
        forecast = self._forecast_now()
        if forecast is None:
            return ""
        return ws_rules.on_demand_block(forecast) or ""

    # ------------------------------------------------------------------ 主动引信

    def spark_signals(self) -> tuple:
        """向 ``mind_spark`` 投递的标准 ``spark_signal`` 载荷元组（纯 JSON 值）。

        同类天气在 ``anomaly_cooldown_seconds`` 冷却内不重复产出；产出即更新冷却状态。
        是否真正开口由下游总闸门裁决，本模块不携带任何「必须发言」的要求。
        """
        result = self._safe(_STAGE_SPARK, self._spark_signals, ())
        return tuple(result) if isinstance(result, tuple) else ()

    def _spark_signals(self) -> tuple:
        anomalies = self._evaluate()
        if not anomalies:
            return ()
        now = self._now()
        cooldown = self._param_int("anomaly_cooldown_seconds", 0)
        entries = self._cooldown(now)
        payloads: list[dict] = []
        for anomaly in anomalies:
            label = getattr(anomaly, "cooldown_label", "")
            if not isinstance(label, str) or not label:
                continue
            entry = self._entry(entries, label)
            last_spark = entry["last_spark_at"]
            if last_spark > 0 and cooldown > 0 and now - last_spark < cooldown:
                continue  # 引信使用独立长冷却，不受被动背景注入影响
            payload = ws_rules.spark_payload(anomaly, now=now)
            if not isinstance(payload, dict) or not payload:
                continue
            entries[label] = {
                "last_sent_at": entry["last_sent_at"],
                "last_spark_at": now,
                "mentioned_day": entry["mentioned_day"],
            }
            payloads.append(payload)
        if payloads:
            ws_cache.save_cooldown(self._data_dir, entries)
        return tuple(payloads)

    # ------------------------------------------------------------------ 只读状态与摘要

    def summary(self) -> str:
        """``/weather status`` 使用的纯文本摘要（无数据即如实说明无数据）。"""
        return self._safe(_STAGE_STATE, self._summary, "气象状态：暂无有效客观气象数据")

    def _summary(self) -> str:
        forecast = self._forecast_now()
        if forecast is None and not self.has_location():
            return "气象状态：未配置经纬度（请在 modsdata/weather_sense/params.yaml 中配置 latitude 与 longitude）"
        anomalies = self._evaluate() if forecast is not None else ()
        text = ws_rules.summary_text(forecast, anomalies)
        return text if isinstance(text, str) and text else "气象状态：暂无有效客观气象数据"

    def exposed(self) -> dict:
        """对外只读状态（**纯 JSON 值**，供 ``exposed_state()`` 直接返回）。"""
        state = self._safe(_STAGE_STATE, self._exposed, None)
        return state if isinstance(state, dict) else self._empty_state()

    def _empty_state(self) -> dict:
        configured = self.has_location()
        return {
            "source": ws_rules.SOURCE_NAME,
            "has_data": False,
            "cache_fresh": False,
            "fetched_at": None,
            "today_date": "",
            "anomaly_kinds": [],
            "summary": (
                "气象状态：暂无有效客观气象数据"
                if configured
                else "气象状态：未配置经纬度（请在 modsdata/weather_sense/params.yaml 中配置 latitude 与 longitude）"
            ),
            "rule_hit_pending": False,
        }

    def _exposed(self) -> dict:
        forecast = self._forecast_now()
        if forecast is None:
            state = self._empty_state()
            state["rule_hit_pending"] = bool(self._rule_hit)
            return state
        anomalies = self._evaluate()
        kinds = [anomaly.kind for anomaly in anomalies
                 if isinstance(getattr(anomaly, "kind", None), str)]
        fetched = _number(self._fetched_at)
        today = getattr(getattr(forecast, "today", None), "date", "")
        return {
            "source": ws_rules.SOURCE_NAME,
            "has_data": True,
            "cache_fresh": bool(self._fresh),
            "fetched_at": fetched,
            "today_date": today if type(today) is str else "",
            "anomaly_kinds": kinds,
            "summary": ws_rules.summary_text(forecast, anomalies),
            "rule_hit_pending": bool(self._rule_hit),
        }
