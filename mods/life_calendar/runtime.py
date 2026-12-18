"""``life_calendar`` 运行态（Stage 2）：日期属性 / 事件清单 / 覆盖表 / 冷却 / 模拟日期。

边界红线（mods/AGENTS.md + DESIGN.md / LINKAGE.md）：

- **模块级零 IO、零线程、零网络、零模型**：import 本模块不读文件、不写文件、不打日志、
  不起任何后台执行体；一切磁盘访问只发生在 ``Runtime`` 实例的方法内（由宿主钩子调用）。
- **不 import 宿主、不 import 兄弟 mod**：同包的 ``almanac`` / ``events`` / ``params`` /
  ``rules`` 一律在方法内经 :func:`_sibling` 延迟取用（保持包内解耦，且 import 期零副作用）。
- **默认关闭由宿主声明文件决定**：本模块不做启用判定，只提供客观数据与文本。
- **只进动态区**：产出的任何文本（被动块 / 按需块 / 状态摘要）都只允许由宿主拼进动态区尾部，
  **绝不进入** 静态头部。
- **失败隔离**：所有公开方法自捕获异常，返回安全默认值并只记 1 条脱敏 WARNING
  （阶段标识 + 异常类型名，**绝不记录文件内容 / 用户数据**）。
- **数据只落 ``modsdata/life_calendar/``**：``params.yaml`` / ``events.yaml`` /
  ``auto_events.json`` / ``holidays_override.yaml`` / ``cooldown.json``，绝不写其它位置；写入一律原子替换。
- **零虚构编造**：只陈述客观日期属性与清单里真实存在的事件，无锚点即沉默。
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import tempfile
import time
from datetime import date as _date
from datetime import datetime as _datetime
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

__all__ = ["Runtime"]

#: 运行态文件（均位于 ``modsdata/life_calendar/``）。
PARAMS_FILE_NAME = "params.yaml"
EVENTS_FILE_NAME = "events.yaml"
OVERRIDE_FILE_NAME = "holidays_override.yaml"
COOLDOWN_FILE_NAME = "cooldown.json"

#: 冷却落盘结构版本（便于将来平滑演进）。
COOLDOWN_VERSION = 1

#: 只读状态里个人事件条数上限的兜底值。
DEFAULT_MAX_EVENTS = 3

#: 非农历推导的传统节日（关闭农历判定时仍保留）。
_SOLAR_FESTIVALS = ("跨年", "冬至")

#: 同包模块缓存（``importlib`` 首次解析后复用；模块级只放空字典，零调用）。
_SIBLING_CACHE: dict[str, object] = {}

_FALLBACK_PACKAGE = "mods.life_calendar"


# --------------------------------------------------------------------------- 原子工具


def _type_name(exc: object) -> str:
    """异常类型名（只保留字母数字下划线并截断），绝不取异常消息。"""
    try:
        name = type(exc).__name__
    except Exception:  # pragma: no cover - type() 不应失败
        return "unknown"
    cleaned = "".join(char for char in str(name) if char.isalnum() or char == "_")
    return (cleaned or "unknown")[:64]


def _fail(stage: str, exc: object, default):
    """统一脱敏失败处理：记 1 条 WARNING（阶段 + 异常类型名）并返回安全默认值。"""
    logger.warning("life_calendar: %s failed (error=%s)", stage, _type_name(exc))
    return default


def _sibling(name: str):
    """延迟取用同包模块（模块级零 import 副作用；失败抛异常由调用方隔离）。"""
    cached = _SIBLING_CACHE.get(name)
    if cached is not None:
        return cached
    package = __name__.rsplit(".", 1)[0] if "." in __name__ else _FALLBACK_PACKAGE
    try:
        module = importlib.import_module(f"{package}.{name}")
    except Exception:
        module = importlib.import_module(f"{_FALLBACK_PACKAGE}.{name}")
    _SIBLING_CACHE[name] = module
    return module


def _coerce_date(value: object) -> _date | None:
    if isinstance(value, _datetime):
        return value.date()
    if isinstance(value, _date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return _date.fromisoformat(text)
        except ValueError:
            return None
    return None


def _iso(value: object) -> str:
    if isinstance(value, _date):
        return value.isoformat()
    if isinstance(value, str) and len(value.strip()) == 10:
        return value.strip()
    return ""


def _int_param(params: object, name: str, fallback: int) -> int:
    value = getattr(params, name, fallback)
    if type(value) is int and value >= 0:
        return value
    return fallback


def _bool_param(params: object, name: str, fallback: bool) -> bool:
    value = getattr(params, name, fallback)
    return value if type(value) is bool else fallback


def _stamp(now: object) -> float:
    """当前时间戳（秒）；允许调用方显式传入（测试可注入）。"""
    if type(now) in (int, float):
        return float(now)
    return float(time.time())


def _atomic_write_json(path: Path, payload: dict) -> bool:
    """同目录临时文件 + ``os.replace`` 原子落盘；失败只记脱敏 WARNING。"""
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", dir=str(path.parent), prefix=".cooldown-", suffix=".json",
            encoding="utf-8", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        os.replace(temporary, path)
        temporary = None
        return True
    except Exception as exc:
        _fail("cooldown_save", exc, None)
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except Exception:  # pragma: no cover - 清理失败不影响结果
                pass


# --------------------------------------------------------------------------- 运行态


class Runtime:
    """``life_calendar`` 运行态。

    :param data_dir: ``modsdata/life_calendar`` 目录（运行期由宿主传入）。
    :param params: 可选的已加载参数对象；缺省时从 ``data_dir/params.yaml`` 读取
        （缺失即由 ``params.load_params`` 写出模板）。
    :param clock: 可选的取时回调（返回 ``date`` / ``datetime``），仅供测试注入。
    """

    def __init__(self, data_dir: object, params: object = None, clock: object = None) -> None:
        try:
            self._data_dir: Path | None = Path(data_dir)  # type: ignore[arg-type]
        except Exception as exc:
            _fail("init", exc, None)
            self._data_dir = None
        self._clock = clock if callable(clock) else None
        self._simulated: _date | None = None
        self._rule_hit = False
        self._params = params if params is not None else self._load_params()

    # ------------------------------------------------------------------ 路径与参数

    def _path(self, name: str) -> Path | None:
        if self._data_dir is None:
            return None
        try:
            return self._data_dir / name
        except Exception as exc:  # pragma: no cover - Path 拼接极少失败
            return _fail("path", exc, None)

    def _load_params(self):
        path = self._path(PARAMS_FILE_NAME)
        try:
            module = _sibling("params")
            return module.load_params(path)
        except Exception as exc:
            _fail("params", exc, None)
            try:
                return _sibling("params").DEFAULTS
            except Exception:  # pragma: no cover - 兜底
                return None

    @property
    def params(self):
        return self._params

    def reload_params(self):
        """重新读取 ``params.yaml``（仅供调试；不抛异常）。"""
        try:
            self._params = self._load_params()
            return self._params
        except Exception as exc:
            return _fail("reload_params", exc, self._params)

    # ------------------------------------------------------------------ 日期

    def today(self) -> _date:
        """当前生效日期：有 ``/cal sim`` 模拟日期时优先，否则取真实日期。"""
        try:
            if self._simulated is not None:
                return self._simulated
            if self._clock is not None:
                coerced = _coerce_date(self._clock())
                if coerced is not None:
                    return coerced
            return _date.today()
        except Exception as exc:
            return _fail("today", exc, _date.today())

    def simulate(self, value: object) -> bool:
        """设置临时模拟日期（``/cal sim <YYYY-MM-DD>``）；非法输入返回 ``False``。"""
        try:
            coerced = _coerce_date(value)
            if coerced is None:
                return False
            self._simulated = coerced
            return True
        except Exception as exc:
            return _fail("simulate", exc, False)

    def reset_simulation(self) -> bool:
        """还原真实日期（``/cal sim reset``）。"""
        try:
            self._simulated = None
            return True
        except Exception as exc:  # pragma: no cover
            return _fail("reset_simulation", exc, False)

    #: 兼容别名（宿主命令层可任选其一调用）。
    set_simulated_date = simulate
    clear_simulated_date = reset_simulation

    @property
    def simulated(self) -> bool:
        return self._simulated is not None

    # ------------------------------------------------------------------ 覆盖表与清单

    def _load_overrides(self):
        """可选的 ``holidays_override.yaml``；缺失即空，损坏记 1 条脱敏 WARNING 且不写回。"""
        path = self._path(OVERRIDE_FILE_NAME)
        if path is None:
            return None
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except Exception as exc:
            _fail("holidays_override_read", exc, None)
            return None
        try:
            raw = yaml.safe_load(text)
        except Exception as exc:
            _fail("holidays_override_parse", exc, None)
            return None
        if raw is None:
            return None
        if not isinstance(raw, dict):
            logger.warning("life_calendar: invalid holidays_override.yaml top level; ignoring overrides")
            return None
        return raw

    def _load_manual_events(self) -> tuple:
        path = self._path(EVENTS_FILE_NAME)
        if path is None:
            return ()
        try:
            return tuple(_sibling("events").load_events(path))
        except Exception as exc:
            return _fail("events_load", exc, ())

    def apply_digest_actions(self, actions: object) -> bool:
        """夜间动作只写自动账本，冲突裁决仅以手动清单为准。"""
        try:
            return _sibling("auto_events").apply_actions(
                self._data_dir, actions, manual_events=self._load_manual_events()
            )
        except Exception as exc:
            return _fail("digest_actions", exc, False)

    def _load_events(self) -> tuple:
        manual = self._load_manual_events()
        try:
            return _sibling("auto_events").merged_events(self._data_dir, manual, self.today())
        except Exception as exc:
            return _fail("events_merge", exc, manual)

    def events(self) -> tuple:
        """当前清单全文（供 ``/cal list``）；异常隔离为空元组。"""
        try:
            return self._load_events()
        except Exception as exc:
            return _fail("events", exc, ())

    def active_events(self) -> tuple:
        """未归档事件。"""
        try:
            module = _sibling("events")
            return tuple(module.active_events(self._load_events(), self.today()))
        except Exception as exc:
            return _fail("active_events", exc, ())

    def _occurrences(self, days: int) -> tuple:
        path = self._path(EVENTS_FILE_NAME)
        if path is None:
            return ()
        try:
            module = _sibling("events")
            return tuple(module.upcoming_occurrences(self._load_events(), self.today(), days))
        except Exception as exc:
            return _fail("occurrences", exc, ())

    def _lead_days(self) -> int:
        return _int_param(self._params, "event_lead_days", 2)

    def _horizon_days(self) -> int:
        return _int_param(self._params, "near_term_horizon_days", 14)

    def _max_events(self) -> int:
        value = _int_param(self._params, "max_upcoming_events", DEFAULT_MAX_EVENTS)
        return value if value >= 1 else DEFAULT_MAX_EVENTS

    # ------------------------------------------------------------------ 日期描述

    def describe(self):
        """今日日期属性（纯 dict，JSON 友好）；异常或非法日期返回 ``None``。"""
        try:
            today = self.today()
            almanac = _sibling("almanac")
            described = almanac.describe_date(today, self._load_overrides())
            if described is None:
                return None
            data = described.to_dict() if hasattr(described, "to_dict") else dict(described)

            if not _bool_param(self._params, "enable_holidays", True):
                weekend = today.weekday() >= 5
                data["day_kind"] = "weekend" if weekend else "workday"
                data["is_rest_day"] = bool(weekend)
                data["holiday_name"] = None
                data["holiday_nodes"] = []
                data["overridden"] = False

            if not _bool_param(self._params, "enable_lunar", True):
                data["lunar"] = None
                data["lunar_text"] = None
                if data.get("festival") not in _SOLAR_FESTIVALS:
                    data["festival"] = None
            return data
        except Exception as exc:
            return _fail("describe", exc, None)

    # ------------------------------------------------------------------ 冷却落盘

    def _empty_cooldown(self) -> dict:
        return {"version": COOLDOWN_VERSION, "spark": {}, "mentions": {}}

    def _load_cooldown(self) -> dict:
        path = self._path(COOLDOWN_FILE_NAME)
        state = self._empty_cooldown()
        if path is None:
            return state
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return state
        except Exception as exc:
            _fail("cooldown_read", exc, None)
            return state
        if not isinstance(raw, dict):
            logger.warning("life_calendar: invalid cooldown.json top level; treating state as empty")
            return state
        for key in ("spark", "mentions"):
            block = raw.get(key)
            if not isinstance(block, dict):
                continue
            cleaned: dict[str, float] = {}
            for name, value in block.items():
                if type(name) is not str or type(value) not in (int, float):
                    continue
                cleaned[name] = float(value)
            state[key] = cleaned
        return state

    def _save_cooldown(self, state: dict) -> bool:
        path = self._path(COOLDOWN_FILE_NAME)
        if path is None:
            return False
        try:
            return _atomic_write_json(path, state)
        except Exception as exc:  # pragma: no cover - 内部已隔离
            return _fail("cooldown_save", exc, False)

    # ------------------------------------------------------------------ 按需命中窗口

    def mark_rule_hit(self) -> bool:
        """标记本轮按需规则命中（供追问顺延窗口使用）。"""
        try:
            self._rule_hit = True
            return True
        except Exception as exc:  # pragma: no cover
            return _fail("mark_rule_hit", exc, False)

    def rule_hit_pending(self) -> bool:
        try:
            return bool(self._rule_hit)
        except Exception as exc:  # pragma: no cover
            return _fail("rule_hit_pending", exc, False)

    def clear_rule_hit(self) -> bool:
        try:
            self._rule_hit = False
            return True
        except Exception as exc:  # pragma: no cover
            return _fail("clear_rule_hit", exc, False)

    # ------------------------------------------------------------------ 防复读

    def mark_discussed(self, now: object = None) -> bool:
        """记录「今日双边已聊过日历」：窗口内停止被动注入。"""
        try:
            state = self._load_cooldown()
            state["mentions"][self.today().isoformat()] = _stamp(now)
            return self._save_cooldown(state)
        except Exception as exc:
            return _fail("mark_discussed", exc, False)

    def _mention_locked(self, now: object = None) -> bool:
        window = _int_param(self._params, "daily_mention_lock_seconds", 86400)
        if window <= 0:
            return False
        state = self._load_cooldown()
        recorded = state["mentions"].get(self.today().isoformat())
        if recorded is None:
            return False
        return (_stamp(now) - recorded) < window

    # ------------------------------------------------------------------ 注入块

    def passive_block(self) -> str:
        """被动背景动态块；普通日或今日已聊过日历时返回空串。"""
        try:
            if self._mention_locked():
                return ""
            described = self.describe()
            if described is None:
                return ""
            rules = _sibling("rules")
            return rules.passive_block(described, self._occurrences(self._lead_days())) or ""
        except Exception as exc:
            return _fail("passive_block", exc, "")

    def on_demand_block(self) -> str:
        """按需日历回答块（问日期 / 星期 / 农历 / 倒计时 / 近期安排时当轮注入）。"""
        try:
            described = self.describe()
            if described is None:
                return ""
            rules = _sibling("rules")
            horizon = self._horizon_days()
            block = rules.on_demand_block(
                described,
                self._occurrences(horizon),
                horizon_days=horizon,
                max_events=self._max_events(),
            )
            return block or ""
        except Exception as exc:
            return _fail("on_demand_block", exc, "")

    # ------------------------------------------------------------------ 引信

    def spark_signals(self, now: object = None) -> list:
        """今天（或进行中）的重大日引信载荷列表；同类长冷却内不重复产出。"""
        try:
            described = self.describe()
            if described is None:
                return []
            rules = _sibling("rules")
            anchors = tuple(rules.major_anchors(described, self._occurrences(self._lead_days())))
            if not anchors:
                return []
            stamp = _stamp(now)
            cooldown = _int_param(self._params, "spark_cooldown_seconds", 86400)
            state = self._load_cooldown()
            sent = state["spark"]
            payloads: list[dict] = []
            for anchor in anchors:
                label = getattr(anchor, "cooldown_label", "")
                if not isinstance(label, str) or not label:
                    continue
                last = sent.get(label)
                if cooldown > 0 and last is not None and (stamp - last) < cooldown:
                    continue
                payload = rules.spark_payload(anchor, now=stamp)
                if not isinstance(payload, dict) or not payload:
                    continue
                payloads.append(payload)
                sent[label] = stamp
            if payloads:
                self._save_cooldown(state)
            return payloads
        except Exception as exc:
            return _fail("spark_signals", exc, [])

    # ------------------------------------------------------------------ 只读状态与摘要

    def _upcoming_items(self, occurrences: tuple) -> list:
        items: list[dict] = []
        for occurrence in occurrences:
            event = getattr(occurrence, "event", None)
            if event is None:
                continue
            name = getattr(event, "name", "")
            if not isinstance(name, str) or not name:
                continue
            days_until = getattr(occurrence, "days_until", None)
            if type(days_until) is not int:
                continue
            items.append({
                "id": getattr(event, "id", "") if isinstance(getattr(event, "id", ""), str) else "",
                "name": name,
                "major": getattr(event, "major", False) is True,
                "days_until": days_until,
                "ongoing": getattr(occurrence, "ongoing", False) is True,
                "start": _iso(getattr(occurrence, "start", None)) or _iso(getattr(event, "date", None)),
                "end": _iso(getattr(occurrence, "end", None)) or _iso(getattr(event, "end_date", None)),
            })
            if len(items) >= self._max_events():
                break
        return items

    def exposed(self) -> dict:
        """供其它 Mod 只读消费的纯 JSON 状态（异常隔离为最小安全结构）。"""
        safe = {
            "date": "",
            "weekday_name": "",
            "day_kind": "",
            "is_rest_day": False,
            "holiday_name": None,
            "festival": None,
            "holiday_nodes": [],
            "lunar_text": None,
            "upcoming_events": [],
            "simulated": False,
            "rule_hit_pending": False,
        }
        try:
            described = self.describe()
            if described is not None:
                safe["date"] = described.get("date") or ""
                safe["weekday_name"] = described.get("weekday_name") or ""
                safe["day_kind"] = described.get("day_kind") or ""
                safe["is_rest_day"] = bool(described.get("is_rest_day"))
                safe["holiday_name"] = described.get("holiday_name")
                safe["festival"] = described.get("festival")
                nodes = described.get("holiday_nodes") or []
                safe["holiday_nodes"] = [node for node in nodes if isinstance(node, str)]
                safe["lunar_text"] = described.get("lunar_text")
            safe["upcoming_events"] = self._upcoming_items(self._occurrences(self._lead_days()))
            safe["simulated"] = self.simulated
            safe["rule_hit_pending"] = bool(self._rule_hit)
            return safe
        except Exception as exc:
            return _fail("exposed", exc, safe)

    def summary(self) -> str:
        """``/cal status`` 用的客观文本摘要（只陈述事实，不含任何情绪或借口）。"""
        fallback = "life_calendar：日历状态暂不可用"
        try:
            described = self.describe()
            if described is None:
                return fallback
            rules = _sibling("rules")
            lines = [
                f"life_calendar 状态（{'模拟日期' if self.simulated else '真实日期'}）",
                rules.date_line(described) or described.get("date", ""),
            ]
            nodes = [node for node in (described.get("holiday_nodes") or []) if isinstance(node, str)]
            if nodes:
                lines.append("假期节点：" + "、".join(nodes))
            items = self._upcoming_items(self._occurrences(self._lead_days()))
            if items:
                rendered = []
                for item in items:
                    if item["ongoing"]:
                        rendered.append(f"{item['name']}（进行中）")
                    elif item["days_until"] <= 0:
                        rendered.append(f"{item['name']}（今日）")
                    else:
                        rendered.append(f"{item['name']}（{item['days_until']} 天后）")
                lines.append("临近 / 当天事件：" + "；".join(rendered))
            else:
                lines.append("临近 / 当天事件：无")
            lines.append("被动注入：" + ("静默（今日已聊过日历）" if self._mention_locked() else "按节点判定"))
            lines.append("按需命中：" + ("待处理" if self._rule_hit else "无"))
            return "\n".join(lines)
        except Exception as exc:
            return _fail("summary", exc, fallback)

    # ------------------------------------------------------------------ 汇总评估

    def evaluate(self, now: object = None) -> dict:
        """一次性算出描述 / 被动块 / 按需块 / 引信 / 只读状态（供调试与单测）。"""
        result = {
            "description": None,
            "passive_block": "",
            "on_demand_block": "",
            "spark_signals": [],
            "exposed": {},
        }
        try:
            result["description"] = self.describe()
            result["passive_block"] = self.passive_block()
            result["on_demand_block"] = self.on_demand_block()
            result["spark_signals"] = self.spark_signals(now)
            result["exposed"] = self.exposed()
            return result
        except Exception as exc:
            return _fail("evaluate", exc, result)
