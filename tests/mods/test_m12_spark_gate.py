"""M12 Stage 2 · 范围 6「主动总闸门组合」离线联调（零生产代码改动）。

覆盖 ``mods/DEV_ORDER.md`` 第五节第 6 项：``weather_sense`` / ``life_calendar`` 的
``spark_signal`` 经宿主**真实** ``publish`` / ``on_event`` 通道抵达 ``mind_spark``，并重点断言
三道闸门（睡眠静音 / 未回复熔断 / 同类长冷却）以及「无真实锚点保持沉默」。

口径（对齐 mods/AGENTS.md 与 L1 拍板的 M12 范围）：

- **全离线**：``tests/mods/m12_harness.py`` 的临时仓库 + Fake 后台 / 队列 / 视图 / 时钟；
  零真实网络（harness 已封 ``urllib.request.urlopen`` 与气象 ``net._open``）、零真实 LLM /
  embedding、零读写真实 ``memory/`` · ``data/`` · ``modsdata/``；每个用例结尾显式再调一次
  ``assert_no_outside_writes()``。
- **不 import 任何兄弟 mod 生产模块**：跨 mod 协作只走宿主真实注入通道
  （管理员 ``/指令`` → mod 侧 ``peer.publish`` → ``host.publish`` → 订阅方 ``on_event``）。
- **不改任何 Mod 生产代码，也不改 ``m12_harness.py``**。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

try:  # 仓库根在 sys.path 上时走包路径；否则退回 pytest 预置的 tests/mods 目录。
    from tests.mods.m12_harness import m12_harness  # noqa: F401  - pytest 夹具
except ImportError:  # pragma: no cover - 仅在导入根不同时命中
    from m12_harness import m12_harness  # noqa: F401  - pytest 夹具

#: 本组联调的宿主组合：两个引信源 + 总闸门 + 作息状态源。
MODS: tuple[str, ...] = ("weather_sense", "life_calendar", "mind_spark", "sleep_rhythm")

#: 统一外部引信事件名（``mind_spark.intake.SIGNAL_NAME`` 口径）。
SIGNAL = "spark_signal"

#: 宿主主动回合种类（``app.mod_host.HOST_TURN_PROACTIVE``）。
PROACTIVE = "proactive"

#: 冻结时钟：普通工作日上午 10:00 —— 落在在线窗口内，且不触碰任何作息静音区间。
DAY = datetime(2026, 5, 20, 10, 0, 0)

#: 后台评估任务卡的结果槽（``mind_spark`` 的 ``verdict``）；三问全 true 才放行。
PASS_VERDICT = {"verdict": {"authentic": True, "natural": True, "necessary": True}}

#: ``mind_spark`` 默认同类引信长冷却（``params.signal_cooldown_hours`` = 48 小时）。
SIGNAL_COOLDOWN_HOURS = 48


# --------------------------------------------------------------------------- 工具


def _host(harness):
    """按本组固定组合建宿主：冻结时钟 → 建宿主 → 预置后台评估结果。"""
    harness.clock.set(DAY)
    host = harness.build_host(list(MODS))
    harness.set_result("verdict", PASS_VERDICT)
    return host


def _refresh(harness) -> None:
    """经宿主真实钩子刷新 peer_state 缓存（``on_turn_end`` 属宿主状态刷新钩子）。"""
    harness.call_hook("on_turn_end", harness.turn("", msg_ids=(1,)), "")


def _signals(harness, publisher: str | None = None) -> tuple:
    """宿主真实 ``publish`` 通道上出现过的 ``spark_signal`` 事件。"""
    return tuple(
        (owner, name, payload)
        for owner, name, payload in harness.events
        if name == SIGNAL and (publisher is None or owner == publisher)
    )


def _verdict_requests(harness) -> tuple:
    """``mind_spark`` 真正向后台申请过的评估任务（结果槽 ``verdict``）。"""
    return tuple(
        call for call in harness.client_calls
        if getattr(call, "result_key", "") == "verdict" and getattr(call, "requested", False)
    )


def _proactive(harness) -> tuple:
    """宿主主动回合记录器收到的 ``proactive`` 请求。"""
    return harness.turns.of_kind(PROACTIVE)


def _weather_sim(harness, kind: str) -> str:
    """走管理员 ``/weather sim <类型>``：零网络的合成气象 → 真实 ``peer.publish`` 投递引信。"""
    reply = harness.command("/weather", f"sim {kind}")
    assert isinstance(reply, str) and reply, f"/weather sim {kind} 未返回文本"
    return reply


def _write_ordinary_forecast(harness) -> None:
    """把一份**普通日常天气**写进临时仓库的气象缓存（零网络；仅落 ``<tmp>/modsdata/``）。"""
    now = harness.clock.time()
    base = datetime.fromtimestamp(now).date()
    dates = [(base + timedelta(days=offset)).isoformat() for offset in (-3, -2, -1, 0, 1)]
    # 过去 3 日 / 今日 / 明日完全一致：温差 0、体感背离 1℃、无降水、无强风、晴 —— 不触发任何异动规则。
    row = (20.0, 11.0, 21.0, 11.5, 0.0, 15.0, 60.0, 0)
    payload = {
        "daily": {
            "time": dates,
            "temperature_2m_max": [row[0]] * 5,
            "temperature_2m_min": [row[1]] * 5,
            "apparent_temperature_max": [row[2]] * 5,
            "apparent_temperature_min": [row[3]] * 5,
            "precipitation_sum": [row[4]] * 5,
            "wind_speed_10m_max": [row[5]] * 5,
            "relative_humidity_2m_max": [row[6]] * 5,
            "weather_code": [row[7]] * 5,
        }
    }
    path = harness.root / "modsdata" / "weather_sense" / "cache" / "forecast.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"version": 1, "fetched_at": now, "data": payload}, ensure_ascii=False),
        encoding="utf-8",
    )


# --------------------------------------------------------------------------- 1) 引信抵达总闸门


def test_weather_signal_reaches_mind_spark_and_opens_one_proactive_turn(m12_harness):
    """``weather_sense`` 的 ``spark_signal`` 经宿主真实通道抵达 ``mind_spark`` 并开口一次。"""
    _host(m12_harness)

    reply = _weather_sim(m12_harness, "cliff_drop")

    signals = _signals(m12_harness, "weather_sense")
    assert len(signals) == 1, f"weather_sense 应恰好投递 1 条引信（实际 {len(signals)}）"
    payload = signals[0][2]
    assert payload["signal"] == SIGNAL
    assert payload["source"] == "weather_sense"
    assert payload["cooldown_label"] == "weather:cliff_drop"
    assert payload["fact"].strip(), "引信必须带真实客观事实（No-Anchor, No-Speak）"
    assert "已投递" in reply

    # 后台评估只申请一次，且只走宿主串行队列（零线程 / 零子进程）。
    assert len(_verdict_requests(m12_harness)) == 1
    assert len(m12_harness.queue.calls) == 1

    # 宿主主动回合恰好一次，且带的是内部念头简报 + 逐字真实锚点。
    requests = _proactive(m12_harness)
    assert len(requests) == 1
    assert requests[0].scene == "signal"
    assert "内部念头简报" in requests[0].brief
    assert payload["fact"] in requests[0].brief, "简报必须逐字锚定真实客观事实"

    # 送达成功后进入未回复熔断（宿主成功终态才建锁）。
    _refresh(m12_harness)
    assert m12_harness.peer_state("mind_spark")["awaiting_reply"] is True

    m12_harness.assert_no_outside_writes()


def test_life_calendar_signal_reaches_mind_spark(m12_harness):
    """``life_calendar`` 的重大日 ``spark_signal`` 同样经宿主真实通道抵达总闸门。"""
    _host(m12_harness)

    added = m12_harness.command("/cal", "add 妈妈生日|annual|2000-05-20||true")
    assert isinstance(added, str) and added.startswith("已新增"), added

    reply = m12_harness.command("/cal", "sim 2026-05-20")
    assert isinstance(reply, str) and reply

    signals = _signals(m12_harness, "life_calendar")
    assert signals, "life_calendar 应至少投递 1 条重大日引信"
    facts = tuple(item[2]["fact"] for item in signals)
    assert all(item[2]["source"] == "life_calendar" for item in signals)
    assert any("妈妈生日" in fact for fact in facts), facts

    requests = _proactive(m12_harness)
    assert len(requests) == 1
    assert any(fact in requests[0].brief for fact in facts), (
        f"简报必须锚定其中一条真实日历事实：{facts}"
    )
    assert len(_verdict_requests(m12_harness)) == 1

    m12_harness.assert_no_outside_writes()


# --------------------------------------------------------------------------- 2) 睡眠静音


def test_sleep_silence_blocks_external_signal(m12_harness):
    """裁决：作息静音 > 外部引信 —— 睡眠中任何 ``spark_signal`` 都不得引发主动开口。"""
    _host(m12_harness)

    reply = m12_harness.command("/sleep", "sleep")
    assert isinstance(reply, str) and reply
    _refresh(m12_harness)
    assert m12_harness.peer_state("sleep_rhythm")["state"] == "SLEEPING"

    before = len(m12_harness.turns.requests)
    _weather_sim(m12_harness, "severe")

    # 引信确实经宿主通道投递到了订阅方（证明拦截发生在总闸门，而不是上游没发）。
    assert _signals(m12_harness, "weather_sense"), "引信应已投递到宿主事件总线"
    # 但作息静音在位：零后台评估、零主动回合。
    assert _verdict_requests(m12_harness) == (), "睡眠静音期不得申请任何后台评估"
    assert len(m12_harness.turns.requests) == before, "睡眠静音期不得发起任何宿主回合"

    _refresh(m12_harness)
    assert m12_harness.peer_state("mind_spark")["awaiting_reply"] is False

    m12_harness.assert_no_outside_writes()


# --------------------------------------------------------------------------- 3) 未回复熔断


def test_unanswered_lock_blocks_every_external_signal(m12_harness):
    """裁决：未回复熔断 > 一切外部引信 —— 熔断期间换任何来源的引信都被拦下。"""
    _host(m12_harness)

    # 先让一条引信真正送达，宿主成功终态建锁。
    _weather_sim(m12_harness, "cliff_drop")
    assert len(_proactive(m12_harness)) == 1
    _refresh(m12_harness)
    assert m12_harness.peer_state("mind_spark")["awaiting_reply"] is True

    # 熔断期间再来一条**不同来源**的引信：不得评估、不得追发。
    _weather_sim(m12_harness, "severe")
    assert len(_signals(m12_harness, "weather_sense")) == 2, "两条引信都应到达宿主事件总线"
    assert len(_proactive(m12_harness)) == 1, "熔断期间绝不追发第二条"
    assert len(_verdict_requests(m12_harness)) == 1, "熔断期间不得再申请后台评估"

    _refresh(m12_harness)
    assert m12_harness.peer_state("mind_spark")["awaiting_reply"] is True, "熔断不得被引信解除"

    m12_harness.assert_no_outside_writes()


# --------------------------------------------------------------------------- 4) 同类长冷却


def test_same_kind_signal_respects_long_cooldown_then_recovers(m12_harness):
    """裁决：同类引信长冷却内不重复触发；冷却走完后恢复。"""
    _host(m12_harness)

    _weather_sim(m12_harness, "cliff_drop")
    assert len(_proactive(m12_harness)) == 1

    # 真实新用户行解锁熔断（不是调试清锁）：只经宿主 on_turn_start 通道。
    m12_harness.call_hook("on_turn_start", m12_harness.turn("谢谢你提醒我", msg_ids=(1,)))
    _refresh(m12_harness)
    assert m12_harness.peer_state("mind_spark")["awaiting_reply"] is False

    # 主动间隔（默认 180 分钟）走完后，同类引信仍被同类长冷却拦住。
    m12_harness.clock.advance(4 * 3600)
    _weather_sim(m12_harness, "cliff_drop")
    assert len(_signals(m12_harness, "weather_sense")) == 2, "上游照常投递，拦截发生在总闸门"
    assert len(_verdict_requests(m12_harness)) == 1, "长冷却窗口内不得重复评估"
    assert len(_proactive(m12_harness)) == 1, "长冷却窗口内不得重复开口"

    # 推进到同类冷却（默认 48 小时）之后：同类引信恢复可触发。
    m12_harness.clock.advance((SIGNAL_COOLDOWN_HOURS + 1) * 3600)
    _weather_sim(m12_harness, "cliff_drop")
    assert len(_verdict_requests(m12_harness)) == 2, "冷却结束后应恢复评估"
    assert len(_proactive(m12_harness)) == 2, "冷却结束后应恢复开口"

    _refresh(m12_harness)
    assert m12_harness.peer_state("mind_spark")["awaiting_reply"] is True

    m12_harness.assert_no_outside_writes()


# --------------------------------------------------------------------------- 5) 无锚点保持沉默


def test_ordinary_weather_and_anchorless_signal_stay_silent(m12_harness):
    """普通日常天气不投递引信；无真实锚点的引信不引发任何开口（No-Anchor, No-Speak）。"""
    _host(m12_harness)
    _write_ordinary_forecast(m12_harness)

    reply = m12_harness.command("/weather", "refresh")

    assert isinstance(reply, str) and "已投递引信：0 条" in reply, reply
    assert _signals(m12_harness) == (), "普通日常天气不得投递任何引信"
    _refresh(m12_harness)
    weather = m12_harness.peer_state("weather_sense")
    assert weather.get("has_data") is True, "普通天气数据确实在位（避免空跑断言）"
    assert weather.get("anomaly_kinds") == []

    # 经宿主真实事件总线投递一条**没有真实锚点**的引信：总闸门必须保持沉默。
    m12_harness.host.publish("m12_probe", SIGNAL, {"signal": SIGNAL, "source": "m12_probe"})
    assert _verdict_requests(m12_harness) == (), "无锚点引信不得触发后台评估"
    assert m12_harness.turns.requests == [], "无锚点引信不得引发任何宿主回合"

    m12_harness.assert_no_outside_writes()
