"""M12 Stage 2 · 冲突裁决离线断言（DEV_ORDER 第五节六条裁决，零生产代码改动）。

覆盖 ``mods/DEV_ORDER.md`` 第五节「必须通过的冲突裁决」全部六条，每条至少一个断言：

1. 作息硬上限 > 情绪粘滞；
2. 未回复熔断 > 一切外部引信；
3. 醒来补课 > 醒来主动开口；
4. 双边已道别 > 入睡主动晚安；
5. 单向负反馈必须收敛；
6. 单次强托付提醒可穿透睡眠静音，但只送达该条且不借机闲聊。

口径（对齐 mods/AGENTS.md 与 L1 拍板的 M12 范围）：

- **全离线**：只用 ``tests/mods/m12_harness.py`` 的真实 ``ModHost`` + 临时仓库 + Fake 后台 / 假队列 /
  假视图 / 冻结时钟；零真实网络、零真实 LLM、零 embedding、零线程、零子进程；真实仓库的
  ``memory/`` · ``data/`` · ``modsdata/`` 由夹具与每个用例末尾的 ``assert_no_outside_writes()``
  双重断言零改动。
- **不 import 兄弟 mod 生产模块**：跨 mod 协作只走宿主真实注入通道（``/指令`` → ``peer.publish``
  → ``host.publish`` → 订阅方 ``on_event``、``peer_state``、``bind_host_turn``）；本文件只按名字从
  ``sys.modules`` 取回**已被宿主加载**的模块对象做只读驱动 / 测试侧时钟注入。
- **不改任何 Mod 生产代码，也不改 ``m12_harness.py``**；不削弱任何既有断言。

已知缺口（**本文件不断言为「已验证」**，仅按现有契约断言可安全降级，交付报告另行上报）：

- 裁决 2 的「外部引信」按 ``mind_spark`` 的统一 ``spark_signal`` 通道断言（天气 / 日历 / 任意第三方
  来源）。``routine_keeper`` 的提醒**不经过**该通道：其 ``engine._blocked`` 只读
  ``sleep_rhythm`` / ``life_calendar``，从不读 ``mind_spark``；而 ``mods/MOD_LINKAGE.md`` §四.6
  明确「单次提醒契约 > 未回复熔断 / 睡眠静音」。因此本文件**不**断言「熔断期间 routine_keeper
  提醒不开口」，该口径冲突留待 L1 拍板，不在本阶段改生产代码。
"""

from __future__ import annotations

import sys
from datetime import datetime

from app.mod_host import HOST_TURN_CATCHUP, HOST_TURN_PROACTIVE

try:  # 仓库根在 sys.path 上时走包路径；否则退回 pytest 预置的 tests/mods 目录。
    from tests.mods.m12_harness import FakeView, Row, m12_harness  # noqa: F401  - pytest 夹具
except ImportError:  # pragma: no cover - 仅在导入根不同时命中
    from m12_harness import FakeView, Row, m12_harness  # noqa: F401  - pytest 夹具

#: 统一外部引信事件名（``mind_spark.intake.SIGNAL_NAME`` 口径）。
SIGNAL = "spark_signal"

#: 作息事件名（``mods.sleep_rhythm.engine`` 广播口径）。
EVENT_ENTERING_SLEEP = "on_entering_sleep"
EVENT_WOKE_UP = "on_woke_up"

#: ``mind_spark`` 主动结果事件名与负反馈取值（``mods.mind_spark.outcome`` 口径）。
OUTCOME_EVENT = "on_proactive_outcome"
OUTCOME_UNANSWERED = "unanswered"

#: 冻结时钟锚点：普通工作日上午 10:00（在线窗口内，不触碰任何作息静音区间）。
DAY = datetime(2026, 5, 20, 10, 0, 0)

#: 冻结时钟锚点：工作日晚间 23:00（同一作息周期内，跨零点仍属当晚周期）。
EVENING = datetime(2026, 3, 11, 23, 0, 0)

#: ``mind_spark`` 后台评估结果槽（``verdict``）：三问全 true 才放行。
PASS_VERDICT = {"verdict": {"authentic": True, "natural": True, "necessary": True}}

#: 同一张任务卡的三问否决结果（用于「只验证闸门拦截，不产生主动回合」的对照）。
VETO_VERDICT = {"verdict": {"authentic": True, "natural": False, "necessary": False}}

#: ``mind_spark`` 未回复判定等待（默认 ``params.unanswered_minutes`` = 120 分钟）。
UNANSWERED_HOURS = 3

#: 单次强托付的客观事项文本（联调注入，不含任何编造经历）。
REMINDER_TEXT = "带伞"

#: ``mood_climate`` 负向评估用的客观原因（只写互动事实，不写心理描写）。
NEGATIVE_REASON = "联调注入：连续单向负反馈"


# --------------------------------------------------------------------------- 工具


def _module(name: str):
    """取回**已由宿主加载**的 mod 入口模块（绝不主动 import 任何兄弟 mod）。"""
    module = sys.modules.get(f"mods.{name}")
    assert module is not None, f"宿主未加载 mods.{name}"
    return module


def _drive(name: str) -> None:
    """只跑该 Mod 自己的 ``scheduled_jobs()`` 回调（不跑别人的 tick，判定更可控）。"""
    module = _module(name)
    jobs = module.scheduled_jobs()
    assert jobs, f"{name} 应注册本地 tick"
    for interval, callback in jobs:
        assert interval > 0 and callable(callback)
        callback()


def _refresh(harness) -> None:
    """经宿主真实钩子刷新 ``peer_state`` 缓存（``on_turn_end`` 属宿主状态刷新钩子）。"""
    harness.call_hook("on_turn_end", harness.turn("", msg_ids=(1,)), "")


def _events(harness, name: str, publisher: str | None = None) -> tuple:
    """宿主真实 ``publish`` 通道上出现过的指定事件。"""
    return tuple(
        (owner, event, payload)
        for owner, event, payload in harness.events
        if event == name and (publisher is None or owner == publisher)
    )


def _verdict_requests(harness) -> tuple:
    """``mind_spark`` 真正向后台申请过的评估任务（结果槽 ``verdict``）。"""
    return tuple(
        call for call in harness.client_calls
        if getattr(call, "result_key", "") == "verdict" and getattr(call, "requested", False)
    )


def _signal(now: float, label: str, *, source: str = "m12_probe",
            fact: str = "联调注入的客观事实", ttl: int = 3600) -> dict:
    """一条**带真实锚点**的外部引信载荷（经宿主真实 ``publish`` 通道投递）。"""
    return {
        "signal": SIGNAL,
        "source": source,
        "fact": fact,
        "cooldown_label": label,
        "generated_at": float(now),
        "ttl_seconds": int(ttl),
    }


def _hot_window(now: float) -> tuple:
    """热聊中的双边窗口（两侧最近一条都不是道别）。"""
    return (
        Row(1, now - 120, "user", "还在忙项目收尾的事"),
        Row(2, now - 60, "assistant", "嗯，我在听"),
    )


def _farewell_window(now: float) -> tuple:
    """末尾**双边已道别**的活跃窗口（两侧最近一条都含收尾词）。"""
    return (
        Row(1, now - 3600, "user", "今天项目终于收尾了"),
        Row(2, now - 3500, "assistant", "太好了，辛苦了"),
        Row(3, now - 1800, "user", "我先睡了，晚安"),
        Row(4, now - 1700, "assistant", "晚安，好梦"),
    )


def _plain_window(now: float) -> tuple:
    """末尾**未道别**的活跃窗口（两侧最近一条都不含任何收尾词）。"""
    return (
        Row(1, now - 3600, "user", "今天项目终于收尾了"),
        Row(2, now - 3500, "assistant", "太好了，辛苦了"),
        Row(3, now - 1800, "user", "明天还要早起赶汇报"),
        Row(4, now - 1700, "assistant", "那今晚先到这里，明天加油"),
    )


def _pending_view(harness, *, watermark: int = 5):
    """带离线实质积压的只读视图：水位指向首条未回复用户行。"""
    stamp = harness.clock.time() - 600
    rows = (Row(watermark, stamp, "user", "今天加班到很晚，想跟你说说项目的事"),)
    return FakeView(window=rows, state={"pending_inbox": watermark})


# --------------------------------------------------------------------------- 裁决 1


def test_hard_limit_beats_mood_clinginess(m12_harness):
    """裁决 1：作息硬上限 > 情绪粘滞 —— 粘人度拉满且正在热聊，到硬上限仍果断入睡并静音。"""
    m12_harness.clock.set(EVENING)
    view = FakeView(window=(), state={"pending_inbox": 0})
    m12_harness.build_host(["mood_climate", "sleep_rhythm"], view=view)
    sleep_mod = _module("sleep_rhythm")

    def set_clinginess(value):
        reply = m12_harness.command("/mood", f"set 平 {value} 联调注入的客观原因")
        assert isinstance(reply, str) and "已设定" in reply, reply
        _refresh(m12_harness)
        assert m12_harness.peer_state("mood_climate").get("clinginess_value") == value
        return sleep_mod._clinginess()

    # 真实 0–100 刻度的 1 分不能误读成旧口径的满分。最后保持满分进入热聊。
    lowest = set_clinginess(0)
    low = set_clinginess(1)
    normal = set_clinginess(50)
    high = set_clinginess(100)
    assert lowest == 0.0 and normal == 0.5 and high == 1.0
    assert lowest < low < normal

    # 先跑一次 tick 让本周期计划落定（之后不再重抽，判定完全可复现）。
    _drive("sleep_rhythm")
    plan = sleep_mod._plan
    assert plan is not None and plan.hard_limit > 0
    assert sleep_mod._state.state != "SLEEPING", "硬上限之前不得入睡"

    # 硬上限之前：热聊中 + 粘人度拉满 → 仍在场（粘滞只延长冷却）。
    m12_harness.clock.set(plan.hard_limit - 120)
    view.set_window(_hot_window(m12_harness.clock.time()))
    _drive("sleep_rhythm")
    assert sleep_mod._state.state != "SLEEPING", "硬上限之前不得被粘滞提前拖下线"
    state_before = sleep_mod._state

    # 将作息模块从真实 peer_state 读到的值直接送入冷却与硬上限判定。
    engine = sys.modules["mods.sleep_rhythm.engine"]
    params = sleep_mod._params
    base = engine.effective_cooldown_minutes(params)
    assert engine.effective_cooldown_minutes(params, clinginess=normal) == base
    assert engine.effective_cooldown_minutes(params, clinginess=lowest) < base
    assert engine.effective_cooldown_minutes(params, clinginess=low) < base
    assert engine.effective_cooldown_minutes(params, clinginess=high) > base
    hot = m12_harness.clock.time() - 60
    kept = engine.advance(state_before, params, plan.hard_limit - 120,
                          last_message_at=hot, clinginess=high, pending_count=0)
    assert getattr(kept.state, "state", "") != "SLEEPING", "未到硬上限不得入睡"
    forced = engine.advance(state_before, params, plan.hard_limit + 60,
                            last_message_at=hot, clinginess=high, pending_count=0)
    assert getattr(forced.state, "state", "") == "SLEEPING", "到硬上限必须入睡（粘滞不得突破）"
    assert [payload.get("reason") for name, payload in forced.events
            if name == EVENT_ENTERING_SLEEP] == ["hard_limit"]

    # 真实宿主链路：到硬上限 → 果断入睡 + 广播 hard_limit + 宿主闸门静音。
    m12_harness.clock.set(plan.hard_limit + 60)
    view.set_window(_hot_window(m12_harness.clock.time()))
    _drive("sleep_rhythm")

    assert sleep_mod._state.state == "SLEEPING"
    sleep_events = _events(m12_harness, EVENT_ENTERING_SLEEP, "sleep_rhythm")
    assert len(sleep_events) == 1, f"应恰好广播一次入睡事件：{sleep_events}"
    payload = sleep_events[0][2]
    assert payload["reason"] == "hard_limit", payload
    assert payload["bilateral_farewell"] is False

    _refresh(m12_harness)
    assert m12_harness.peer_state("sleep_rhythm")["state"] == "SLEEPING"
    assert m12_harness.gate(m12_harness.turn()) is False, "入睡后宿主闸门必须静音"

    m12_harness.assert_no_outside_writes()


# --------------------------------------------------------------------------- 裁决 2


def test_unanswered_lock_beats_every_external_signal(m12_harness):
    """裁决 2：未回复熔断 > 一切外部引信 —— 熔断期间任何来源的引信都不评估、不开口。"""
    m12_harness.clock.set(DAY)
    m12_harness.build_host(["weather_sense", "life_calendar", "mind_spark", "sleep_rhythm"])
    m12_harness.set_result("verdict", PASS_VERDICT)

    # 先让一条引信真正送达，宿主成功终态建锁。
    reply = m12_harness.command("/weather", "sim cliff_drop")
    assert isinstance(reply, str) and reply
    assert len(m12_harness.turns.of_kind(HOST_TURN_PROACTIVE)) == 1
    _refresh(m12_harness)
    assert m12_harness.peer_state("mind_spark")["awaiting_reply"] is True

    # 熔断期间：换来源（天气另一类 / 日历重大日 / 任意第三方）继续投递。
    assert isinstance(m12_harness.command("/weather", "sim severe"), str)
    assert isinstance(m12_harness.command("/cal", "add 妈妈生日|annual|2000-05-20||true"), str)
    assert isinstance(m12_harness.command("/cal", "sim 2026-05-20"), str)
    m12_harness.host.publish("m12_probe", SIGNAL, _signal(m12_harness.clock.time(), "probe:lock"))

    # 上游照常投递到宿主事件总线（证明拦截发生在总闸门，而不是上游没发）。
    assert len(_events(m12_harness, SIGNAL, "weather_sense")) == 2
    assert _events(m12_harness, SIGNAL, "life_calendar"), "日历重大日引信应已投递"
    assert _events(m12_harness, SIGNAL, "m12_probe"), "第三方引信应已投递"

    # 熔断在位：零新增评估、零追发。
    assert len(_verdict_requests(m12_harness)) == 1, "熔断期间不得再申请后台评估"
    assert len(m12_harness.turns.requests) == 1, "熔断期间绝不追发第二条"
    _refresh(m12_harness)
    assert m12_harness.peer_state("mind_spark")["awaiting_reply"] is True, "熔断不得被引信解除"

    m12_harness.assert_no_outside_writes()


# --------------------------------------------------------------------------- 裁决 3


def test_wake_catchup_beats_wake_proactive(m12_harness):
    """裁决 3：醒来补课 > 醒来主动开口 —— 有实质积压时同一 tick 只走补课，不叠加主动开口。"""
    m12_harness.clock.set(EVENING)
    m12_harness.build_host(["sleep_rhythm", "mind_spark"], view=_pending_view(m12_harness))
    sleep_mod = _module("sleep_rhythm")

    # 先让本周期计划落定，再手动入睡（真实入睡事件 + 真实广播）。
    _drive("sleep_rhythm")
    assert sleep_mod._state.state != "SLEEPING"
    reply = m12_harness.command("/sleep", "sleep")
    assert isinstance(reply, str) and "SLEEPING" in reply, reply
    assert m12_harness.turns.requests == [], "入睡节点不得引发任何宿主回合"
    assert _verdict_requests(m12_harness) == (), "入睡节点不得申请后台评估"

    plan = sleep_mod._plan
    assert plan is not None and plan.planned_wake > 0
    m12_harness.turns.clear()
    m12_harness.clock.set(plan.planned_wake + 120)
    _drive("sleep_rhythm")

    wake_events = _events(m12_harness, EVENT_WOKE_UP, "sleep_rhythm")
    assert len(wake_events) == 1, f"应恰好广播一次醒来事件：{wake_events}"
    payload = wake_events[0][2]
    assert payload["has_pending"] is True and payload["defer_proactive"] is True, payload

    # 只走补课一次，且绝不叠加主动开口 / 后台评估。
    assert len(m12_harness.turns.of_kind(HOST_TURN_CATCHUP)) == 1
    assert m12_harness.turns.of_kind(HOST_TURN_PROACTIVE) == ()
    assert _verdict_requests(m12_harness) == (), "补课在位时总闸门必须静默退让"
    _refresh(m12_harness)
    assert m12_harness.peer_state("sleep_rhythm")["state"] == "WAKING_UP"
    assert m12_harness.peer_state("mind_spark")["awaiting_reply"] is False

    # 同一节点再让总闸门自己跑一次定时检查：仍不得叠加主动开口，也不得申请评估。
    _drive("mind_spark")
    assert len(m12_harness.turns.requests) == 1, "补课只发一次"
    assert m12_harness.turns.of_kind(HOST_TURN_PROACTIVE) == ()
    assert _verdict_requests(m12_harness) == ()

    m12_harness.assert_no_outside_writes()


# --------------------------------------------------------------------------- 裁决 4


def test_bilateral_farewell_suppresses_goodnight(m12_harness):
    """裁决 4：双边已道别 > 入睡主动晚安 —— 双方已道别的活跃窗口下不再发晚安主动回合。"""
    m12_harness.clock.set(EVENING)
    m12_harness.build_host(["sleep_rhythm", "mind_spark"],
                           view=FakeView(window=_farewell_window(EVENING.timestamp()),
                                         state={"pending_inbox": 0}))

    # 不先跑 tick：双边已道别会让作息在第一次 tick 就直接入睡，这里要的是**入睡节点本身**的裁决。
    reply = m12_harness.command("/sleep", "sleep")
    assert isinstance(reply, str) and "SLEEPING" in reply, reply

    sleep_events = _events(m12_harness, EVENT_ENTERING_SLEEP, "sleep_rhythm")
    assert len(sleep_events) == 1
    payload = sleep_events[0][2]
    assert payload["bilateral_farewell"] is True, payload
    assert payload["suppress_goodnight"] is True, payload

    assert _verdict_requests(m12_harness) == (), "双边已道别时不得申请晚安评估"
    assert m12_harness.turns.requests == [], "双边已道别时不得再发晚安主动回合"

    m12_harness.assert_no_outside_writes()


def test_goodnight_still_fires_without_farewell(m12_harness):
    """裁决 4 的对照：同样入睡节点但末尾**未**道别时，晚安评估与主动回合照常发生。"""
    m12_harness.clock.set(EVENING)
    m12_harness.build_host(["sleep_rhythm", "mind_spark"],
                           view=FakeView(window=_plain_window(EVENING.timestamp()),
                                         state={"pending_inbox": 0}))
    m12_harness.set_result("verdict", PASS_VERDICT)

    # 同样只走入睡节点本身（不先跑 tick），保证只广播一次入睡事件。
    reply = m12_harness.command("/sleep", "sleep")
    assert isinstance(reply, str) and "SLEEPING" in reply, reply

    payload = _events(m12_harness, EVENT_ENTERING_SLEEP, "sleep_rhythm")[0][2]
    assert payload["bilateral_farewell"] is False and payload["suppress_goodnight"] is False

    assert len(_verdict_requests(m12_harness)) == 1, "未道别时应照常申请晚安评估"
    requests = m12_harness.turns.of_kind(HOST_TURN_PROACTIVE)
    assert len(requests) == 1, f"未道别时应恰好发一次晚安主动回合：{requests}"
    assert requests[0].scene == "goodnight"

    m12_harness.assert_no_outside_writes()


# --------------------------------------------------------------------------- 裁决 5


def test_unanswered_negative_feedback_converges(m12_harness):
    """裁决 5：未回复只结算一次，事件驱动粘人度回撤，熔断期间不追发。"""
    m12_harness.clock.set(DAY)
    m12_harness.build_host(["mood_climate", "mind_spark"])
    m12_harness.set_result("verdict", PASS_VERDICT)

    m12_harness.host.publish("m12_probe", SIGNAL, _signal(m12_harness.clock.time(), "probe:first"))
    assert len(m12_harness.turns.of_kind(HOST_TURN_PROACTIVE)) == 1
    _refresh(m12_harness)
    assert m12_harness.peer_state("mind_spark")["awaiting_reply"] is True

    before = m12_harness.peer_state("mood_climate")["clinginess_value"]

    # 超过未回复判定等待后结算一次负反馈；熔断保持锁死。
    m12_harness.clock.advance(UNANSWERED_HOURS * 3600)
    _drive("mind_spark")
    outcomes = _events(m12_harness, OUTCOME_EVENT, "mind_spark")
    assert len(outcomes) == 1, f"负反馈只应结算一次：{outcomes}"
    assert outcomes[0][2]["outcome"] == OUTCOME_UNANSWERED
    _refresh(m12_harness)
    assert m12_harness.peer_state("mind_spark")["awaiting_reply"] is True, "超时不得解除熔断"
    after = m12_harness.peer_state("mood_climate")["clinginess_value"]
    assert after < before, f"未回复事件应触发粘人度回撤：{before} → {after}"

    # 继续单向负反馈（换来源的新引信 + 反复 tick）：一律不再评估、不再开口、不重复结算。
    for index in range(2):
        m12_harness.host.publish(
            "m12_probe", SIGNAL,
            _signal(m12_harness.clock.time(), f"probe:after:{index}"),
        )
        m12_harness.clock.advance(3600)
        _drive("mind_spark")

    assert len(_verdict_requests(m12_harness)) == 1, "熔断期间不得再申请后台评估"
    assert len(m12_harness.turns.requests) == 1, "主动频率必须收敛到 0（绝不追发刷存在感）"
    assert len(_events(m12_harness, OUTCOME_EVENT, "mind_spark")) == 1, "负反馈不得重复结算"

    m12_harness.assert_no_outside_writes()


def test_clinginess_decline_stops_proactive(m12_harness):
    """裁决 5：粘人度连续负向评估单调回落，落到「收着」阈值后总闸门停止开口。"""
    m12_harness.clock.set(DAY)
    m12_harness.build_host(["mood_climate", "mind_spark"])
    m12_harness.set_result("verdict", VETO_VERDICT)
    mood_mod = _module("mood_climate")
    runtime = mood_mod._runtime
    assert runtime is not None, "mood_climate 运行态未创建"

    # 对照：姿态平稳时，同一条引信会走到后台评估（证明后面的沉默来自姿态阈值）。
    m12_harness.host.publish("m12_probe", SIGNAL, _signal(m12_harness.clock.time(), "probe:before"))
    assert len(_verdict_requests(m12_harness)) == 1
    assert m12_harness.turns.requests == []

    # 连续三轮单向负反馈：按 mood_climate 自身规则逐轮应用（纯规则层，零模型、零网络）。
    baseline = runtime.state.clinginess
    values = []
    for end_id in (2, 4, 6):
        updated = mood_mod.apply_assessment(
            runtime.state, runtime.climate,
            {"valence": 0, "clinginess": -2, "reason": NEGATIVE_REASON},
            end_id, m12_harness.clock.time(),
        )
        assert runtime.commit(updated) is True
        values.append(runtime.state.clinginess)

    assert values[0] < baseline, f"负反馈必须让粘人度回落：{baseline} → {values}"
    assert all(later < earlier for earlier, later in zip(values, values[1:])), (
        f"粘人度必须单调回落：{values}"
    )

    _refresh(m12_harness)
    state = m12_harness.peer_state("mood_climate")
    assert state.get("clinginess") == "收着", state

    # 落到阈值后：同样的外部引信不再触发任何评估与主动回合。
    m12_harness.host.publish("m12_probe", SIGNAL, _signal(m12_harness.clock.time(), "probe:after"))
    assert len(_verdict_requests(m12_harness)) == 1, "阈值处必须停止开口（不得再申请评估）"
    assert m12_harness.turns.requests == []

    m12_harness.assert_no_outside_writes()


# --------------------------------------------------------------------------- 裁决 6


def test_single_strong_reminder_penetrates_sleep_silence(m12_harness):
    """裁决 6：单次强托付提醒可穿透睡眠静音，但只送达该条且不借机闲聊。"""
    m12_harness.clock.set(EVENING)
    host = m12_harness.build_host(["routine_keeper", "sleep_rhythm"], start=False)
    routine_mod = _module("routine_keeper")
    runtime = getattr(routine_mod, "_runtime", None)
    assert runtime is not None, "routine_keeper 运行态未创建"
    # 宿主不给 mod 注入时钟：只做测试侧注入，让到点判定完全由冻结时钟决定。
    runtime.clock = m12_harness.clock.now
    m12_harness.call_hook("on_process_start")
    assert runtime.active
    assert set(host.mods()) == {"routine_keeper", "sleep_rhythm"}, "不得叠加 mind_spark"

    # 先让本周期计划落定，再手动入睡（睡眠静音真实在位）。
    _drive("sleep_rhythm")
    reply = m12_harness.command("/sleep", "sleep")
    assert isinstance(reply, str) and "SLEEPING" in reply, reply
    _refresh(m12_harness)
    assert m12_harness.peer_state("sleep_rhythm")["state"] == "SLEEPING"

    reply = m12_harness.command("/remind", f"add {REMINDER_TEXT} 2026-03-11 23:30 once")
    assert isinstance(reply, str) and "已记下" in reply, reply
    assert m12_harness.turns.requests == [], "未到点不得发起任何主动回合"

    m12_harness.clock.set(datetime(2026, 3, 11, 23, 30))
    _refresh(m12_harness)
    _drive("routine_keeper")

    requests = m12_harness.turns.requests
    assert len(requests) == 1, f"穿透静音也只送达这一条：{requests}"
    request = requests[0]
    assert request.kind == HOST_TURN_PROACTIVE
    assert request.scene == "routine_keeper"
    assert REMINDER_TEXT in request.brief, "简报必须锚定用户真实托付的事项"
    assert "不开启闲聊" in request.brief, "简报必须显式禁止借机闲聊"
    assert m12_harness.turns.of_kind(HOST_TURN_CATCHUP) == ()

    # 只送达该条：反复 tick 不追发、不产生任何旁路出站，作息静音仍然在位。
    for _ in range(3):
        m12_harness.clock.advance(60)
        _drive("routine_keeper")
    assert len(m12_harness.turns.requests) == 1, "送达后不得借机追发闲聊回合"
    assert host.collect_outbound() == (), "主动回合不得产生旁路出站消息"
    _refresh(m12_harness)
    assert m12_harness.peer_state("sleep_rhythm")["state"] == "SLEEPING", "发完必须继续保持离线"
    assert m12_harness.peer_state("routine_keeper").get("active_once_count") == 0

    # 对照：周期习惯在睡眠静音期一律顺延，不得借穿透开口。
    reply = m12_harness.command("/remind", "add 喝水 08:00 daily")
    assert isinstance(reply, str) and reply, reply
    _drive("routine_keeper")
    assert len(m12_harness.turns.requests) == 1, "周期习惯不得穿透睡眠静音"

    m12_harness.assert_no_outside_writes()
