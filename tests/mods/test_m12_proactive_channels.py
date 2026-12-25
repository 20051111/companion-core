"""M12 Stage 2 · 范围 4「主动通道组合」（CC-04 / CC-02 宿主主动回合，全部离线）。

覆盖口径（对齐 mods/DEV_ORDER.md 第五节第 4 项与 L1 拍板的 M12 范围）：

- ``routine_keeper`` 单独启用，验证 **CC-04**（``request_proactive`` 主动开口回合）；
- ``sleep_rhythm`` 单独启用，验证 **CC-02**（``request_catchup`` 醒来到点补课回合）；
- 两者**各自独立用例，绝不与 ``mind_spark`` 同时启用**（首测不叠加总闸门）。
- 断言：① 触发条件满足时只发出预期 ``kind`` 的回合，简报内容合规（无裸数值 / 无第二人称
  心理描写 / 无编造线下经历）；② 冷却 / 在途窗口内重复 tick 不重复开口，时钟推进后可再次触发；
  ③ 宿主回执非 OK 或 Future 未决时静默降级、不抛异常、不轰炸；④ 主动回合**不产生任何
  ``collect_outbound`` 旁路消息**。
- 零真实网络 / LLM / embedding / 线程 / 子进程；只走 ``tests/mods/m12_harness.py`` 的
  Fake 后台 / 假队列 / 假时钟 / 假视图；真实仓库 ``memory/`` · ``data/`` · ``modsdata/``
  由夹具与每个用例末尾的 ``assert_no_outside_writes()`` 双重断言零改动。
- **不改任何 Mod 生产代码、不改 m12_harness.py、不 import 兄弟 mod 生产模块**：
  跨 mod 协作只走宿主真实注入通道；本文件只按名字从 ``sys.modules`` 取回**已被宿主加载**的
  模块对象做测试侧时钟注入（宿主不给 mod 注入时钟，见 ``app/mod_host.py``）。
"""

from __future__ import annotations

import re
import sys
from datetime import datetime

from app.host_turn import HOST_TURN_FAILED, HOST_TURN_OK, HOST_TURN_REJECTED
from app.mod_host import HOST_TURN_CATCHUP, HOST_TURN_PROACTIVE

try:  # 仓库根在 sys.path 上时走包路径；否则退回 pytest 预置的 tests/mods 目录。
    from tests.mods.m12_harness import FakeView, Row, m12_harness  # noqa: F401
except ImportError:  # pragma: no cover - 仅在导入根不同时命中
    from m12_harness import FakeView, Row, m12_harness  # noqa: F401

#: 固定时钟锚点（2026-03-11 周三 09:00），全程零真实时间节奏依赖。
BASE_DAY = datetime(2026, 3, 11, 9, 0)
NEXT_DAY = datetime(2026, 3, 12, 8, 5)

#: **周期内安全锚点**（2026-03-11 周三 15:00）：归属当天作息周期（中午 12:00 起换周期），
#: 明确早于 ``sleep_rhythm`` 的睡前窗口（默认 22:20 之后），反复 tick 不会因「前一晚周期
#: 的硬上限已过」被推进 SLEEPING —— 那条边界与本文件要验证的 CC-02 在途回执无关。
SAFE_DAY = datetime(2026, 3, 11, 15, 0)

#: 裸数值（任何阿拉伯数字都算向模型暴露裸数值）。
_BARE_NUMBER = re.compile(r"\d")

#: 第二人称心理描写（简报只许给客观事实与行为姿态）。
_SECOND_PERSON_PSYCH = re.compile(r"你(觉得|感到|心里|内心|情绪|是不是很|想不想)")

#: 编造线下经历 / 生理感受 / 情绪借口的黑名单（mods/AGENTS.md §2.5）。
_FABRICATED = (
    "刚忙完", "窗外", "做噩梦", "刚洗漱", "今天好累", "刚睡醒", "刚下班", "好冷", "好困", "好热",
)


# --------------------------------------------------------------------------- 工具


def _assert_brief_is_clean(brief: str) -> None:
    """主动回合简报合规性：非空、无裸数值、无第二人称心理描写、无编造线下经历。"""
    assert isinstance(brief, str) and brief.strip(), "主动回合简报不得为空"
    assert _BARE_NUMBER.search(brief) is None, f"简报泄露裸数值：{brief!r}"
    assert _SECOND_PERSON_PSYCH.search(brief) is None, f"简报含第二人称心理描写：{brief!r}"
    for word in _FABRICATED:
        assert word not in brief, f"简报编造线下经历 / 感受：{word!r} in {brief!r}"


def _loaded(name: str):
    """取回**已由宿主加载**的 mod 入口模块（绝不主动 import 任何兄弟 mod）。"""
    module = sys.modules.get(f"mods.{name}")
    assert module is not None, f"宿主未加载 mods.{name}"
    return module


def _start_routine_keeper(harness):
    """单独启用 ``routine_keeper``，并把运行态时钟换成测试台假时钟。

    宿主不给 mod 注入时钟（``app/mod_host.py`` 只把 ``clock`` 留给宿主自身），
    ``Runtime`` 在 bind 期就捕获了真实 ``datetime.now``；这里只做**测试侧注入**，
    让到点判定完全由 ``harness.clock`` 决定，不改任何生产代码。
    """
    harness.clock.set(BASE_DAY)
    host = harness.build_host(["routine_keeper"], start=False)
    module = _loaded("routine_keeper")
    runtime = getattr(module, "_runtime", None)
    assert runtime is not None, "routine_keeper 运行态未创建"
    runtime.clock = harness.clock.now
    harness.call_hook("on_process_start")
    assert runtime.active, "routine_keeper 未激活"
    assert set(host.mods()) == {"routine_keeper"}, "首测不得叠加其它 Mod"
    return host, runtime


def _refresh(harness) -> None:
    """经宿主真实钩子刷新 ``peer_state`` 缓存（``on_turn_end`` 属宿主状态刷新钩子）。

    宿主只在 ``on_process_start`` / ``on_turn_end`` / ``publish`` 之后重采样 ``exposed_state()``；
    结算类断言必须先刷新，否则读到的是旧快照。
    """
    harness.call_hook("on_turn_end", harness.turn("", msg_ids=(1,)), "")


def _pending_view(harness, *, watermark: int = 3):
    """带离线积压的只读视图：水位指向首条未回复用户行，积压内容有实质（非道别回声）。"""
    stamp = harness.clock.time() - 3600
    rows = (
        Row(1, stamp - 600, "user", "先睡了，晚安"),
        Row(2, stamp - 300, "assistant", "晚安，好梦"),
        Row(3, stamp, "user", "今天加班到很晚，想跟你说说项目的事"),
    )
    return FakeView(window=rows, state={"pending_inbox": watermark} if watermark else {})


# --------------------------------------------------------------------------- CC-04 · routine_keeper


def test_routine_keeper_proactive_turn_only_when_due(m12_harness):
    """CC-04：单次托付到点才发一次 ``proactive`` 回合，简报合规且零旁路出站。"""
    host, _runtime = _start_routine_keeper(m12_harness)

    reply = m12_harness.command("/remind", "add 带伞 2026-03-11 10:00 once")
    assert isinstance(reply, str) and "已记下" in reply, reply
    assert not m12_harness.turns.requests, "未到点不得发起任何主动回合"

    # 未到点：tick 一次也不得开口。
    m12_harness.tick()
    assert not m12_harness.turns.requests

    m12_harness.clock.set(datetime(2026, 3, 11, 10, 0))
    m12_harness.tick()

    requests = m12_harness.turns.requests
    assert len(requests) == 1, f"到点只应发起一次主动回合：{requests}"
    request = requests[0]
    assert request.kind == HOST_TURN_PROACTIVE
    assert request.scene == "routine_keeper"
    _assert_brief_is_clean(request.brief)
    assert "带伞" in request.brief, "简报必须锚定用户真实托付的事项"
    assert "不得虚构经历或借口" in request.brief, "简报必须显式带上零虚构护栏"
    assert m12_harness.turns.of_kind(HOST_TURN_CATCHUP) == ()
    # 主动回合只走宿主主动通道，不得产生任何旁路出站消息。
    assert host.collect_outbound() == ()
    m12_harness.assert_no_outside_writes()


def test_routine_keeper_cooldown_does_not_repeat_until_next_day(m12_harness):
    """冷却 / 当日去重：同一天重复 tick 不再开口，时钟推进到次日可再次触发。"""
    host, _runtime = _start_routine_keeper(m12_harness)

    reply = m12_harness.command("/remind", "add 喝水 08:00 daily")
    assert isinstance(reply, str) and "已记下" in reply, reply

    m12_harness.tick()
    assert len(m12_harness.turns.requests) == 1
    _assert_brief_is_clean(m12_harness.turns.requests[0].brief)

    # 冷却窗口内（同一自然日）反复 tick：一律不得重复开口。
    for _ in range(3):
        m12_harness.clock.advance(600)
        m12_harness.tick()
    assert len(m12_harness.turns.requests) == 1, "当日去重失效：冷却窗口内重复开口"

    # 推进到次日同一钟点之后：可再次触发。
    m12_harness.clock.set(NEXT_DAY)
    m12_harness.tick()
    requests = m12_harness.turns.requests
    assert len(requests) == 2, f"跨日后应可再次触发：{requests}"
    assert {request.kind for request in requests} == {HOST_TURN_PROACTIVE}
    assert host.collect_outbound() == ()
    m12_harness.assert_no_outside_writes()


def test_routine_keeper_rejected_receipt_degrades_silently(m12_harness):
    """宿主回执非 OK：静默降级、不抛异常、不写「已送达」，且单次 tick 只递一次请求。"""
    m12_harness.clock.set(BASE_DAY)
    host = m12_harness.build_host(["routine_keeper"], start=False,
                                  host_turn_status=HOST_TURN_REJECTED)
    runtime = getattr(_loaded("routine_keeper"), "_runtime", None)
    assert runtime is not None
    runtime.clock = m12_harness.clock.now
    m12_harness.call_hook("on_process_start")

    reply = m12_harness.command("/remind", "add 带伞 2026-03-11 10:00 once")
    assert isinstance(reply, str) and "已记下" in reply, reply

    m12_harness.clock.set(datetime(2026, 3, 11, 10, 0))
    m12_harness.tick()  # 不得抛异常

    assert len(m12_harness.turns.requests) == 1, "单次 tick 只递交一次请求，不重试轰炸"
    assert m12_harness.turns.requests[0].kind == HOST_TURN_PROACTIVE
    # 未确认送达 → 不得把条目写成已处理（仍为未归档的生效单次提醒）。
    # 断言前先经真实宿主钩子刷新状态快照（否则读到的是 on_process_start 时的旧快照）。
    _refresh(m12_harness)
    state = m12_harness.peer_state("routine_keeper")
    assert state.get("active_once_count") == 1, state
    # 进程不死：命令口与出站口照常可用。
    assert isinstance(m12_harness.command("/remind", "status"), str)
    assert host.collect_outbound() == ()
    m12_harness.assert_no_outside_writes()


def test_routine_keeper_pending_receipt_does_not_repeat(m12_harness):
    """回执 Future 未决：在途期间重复 tick 不重复开口；结算为 OK 后才算送达且不再追发。"""
    m12_harness.clock.set(BASE_DAY)
    host = m12_harness.build_host(["routine_keeper"], start=False, host_turn_auto=False)
    runtime = getattr(_loaded("routine_keeper"), "_runtime", None)
    assert runtime is not None
    runtime.clock = m12_harness.clock.now
    m12_harness.call_hook("on_process_start")

    reply = m12_harness.command("/remind", "add 带伞 2026-03-11 10:00 once")
    assert isinstance(reply, str) and "已记下" in reply, reply

    m12_harness.clock.set(datetime(2026, 3, 11, 10, 0))
    m12_harness.tick()
    assert len(m12_harness.turns.requests) == 1

    # 在途期间反复 tick：一律不得重复开口。
    for _ in range(3):
        m12_harness.clock.advance(60)
        m12_harness.tick()
    assert len(m12_harness.turns.requests) == 1, "在途回执期间不得重复发起主动回合"

    m12_harness.turns.settle(HOST_TURN_OK)
    m12_harness.tick()
    assert len(m12_harness.turns.requests) == 1, "单次托付送达后不得再追发"
    _refresh(m12_harness)
    assert m12_harness.peer_state("routine_keeper").get("active_once_count") == 0
    assert host.collect_outbound() == ()
    m12_harness.assert_no_outside_writes()


# --------------------------------------------------------------------------- CC-02 · sleep_rhythm


def test_sleep_rhythm_catchup_turn_only_with_pending(m12_harness):
    """CC-02：有实质积压时只发一次 ``catchup`` 回合；无积压时零请求；绝不自行主动开口。"""
    m12_harness.clock.set(BASE_DAY)
    host = m12_harness.build_host(["sleep_rhythm"], view=_pending_view(m12_harness))
    assert set(host.mods()) == {"sleep_rhythm"}, "首测不得叠加其它 Mod"

    reply = m12_harness.command("/sleep", "wake_catchup")
    assert isinstance(reply, str) and "补课请求：已发起" in reply, reply

    requests = m12_harness.turns.requests
    assert len(requests) == 1, f"只应发起一次补课回合：{requests}"
    request = requests[0]
    assert request.kind == HOST_TURN_CATCHUP
    # 补课回合由宿主打包 pending_inbox 时间线，句柄契约规定不带简报（app/mod_host.py）。
    assert request.brief == ""
    assert request.scene == ""
    # 裁决 2「醒来补课 > 醒来主动开口」：本 Mod 绝不自行请求主动回合。
    assert m12_harness.turns.of_kind(HOST_TURN_PROACTIVE) == ()
    assert host.collect_outbound() == ()
    m12_harness.assert_no_outside_writes()


def test_sleep_rhythm_without_pending_requests_nothing(m12_harness):
    """无离线积压（水位为 0）时：到点上线也不请求补课，零主动回合、零旁路出站。"""
    m12_harness.clock.set(BASE_DAY)
    host = m12_harness.build_host(["sleep_rhythm"], view=_pending_view(m12_harness, watermark=0))

    reply = m12_harness.command("/sleep", "wake_catchup")
    assert isinstance(reply, str) and "补课请求：无" in reply, reply
    assert not m12_harness.turns.requests
    m12_harness.tick()
    assert not m12_harness.turns.requests
    assert host.collect_outbound() == ()
    m12_harness.assert_no_outside_writes()


def test_sleep_rhythm_inflight_catchup_does_not_repeat(m12_harness):
    """在途补课回执期间不重复请求；结算后转 AWAKE，时钟推进后可再次触发。"""
    # 用周期内安全锚点：结算后继续推进时不会因越过旧周期硬上限被重新判睡。
    m12_harness.clock.set(SAFE_DAY)
    host = m12_harness.build_host(["sleep_rhythm"], view=_pending_view(m12_harness),
                                  host_turn_auto=False)

    m12_harness.command("/sleep", "wake_catchup")
    assert len(m12_harness.turns.requests) == 1

    # 在途期间：tick 与再次触发都不得重复开口。
    m12_harness.clock.advance(60)
    m12_harness.tick()
    m12_harness.command("/sleep", "wake_catchup")
    assert len(m12_harness.turns.requests) == 1, "在途回执期间不得重复发起补课回合"

    m12_harness.turns.settle(HOST_TURN_OK)
    m12_harness.tick()
    _refresh(m12_harness)
    assert m12_harness.peer_state("sleep_rhythm").get("state") == "AWAKE"

    # 时钟推进后（回执已结清、无在途请求）可再次触发。
    m12_harness.clock.advance(3600)
    m12_harness.command("/sleep", "wake_catchup")
    requests = m12_harness.turns.requests
    assert len(requests) == 2, f"回执结清后应可再次触发：{requests}"
    assert {request.kind for request in requests} == {HOST_TURN_CATCHUP}
    assert m12_harness.turns.of_kind(HOST_TURN_PROACTIVE) == ()
    assert host.collect_outbound() == ()
    m12_harness.assert_no_outside_writes()


def test_sleep_rhythm_failed_receipt_degrades_silently(m12_harness):
    """宿主回执 FAILED：Mod 静默降级、不抛异常、不重试轰炸、零旁路出站。"""
    m12_harness.clock.set(BASE_DAY)
    host = m12_harness.build_host(["sleep_rhythm"], view=_pending_view(m12_harness),
                                  host_turn_status=HOST_TURN_FAILED)

    reply = m12_harness.command("/sleep", "wake_catchup")  # 不得抛异常
    assert isinstance(reply, str) and reply
    assert len(m12_harness.turns.requests) == 1, "单次触发只递交一次请求"
    assert m12_harness.turns.requests[0].kind == HOST_TURN_CATCHUP

    # 进程不死：状态口与命令口照常可用。
    assert isinstance(m12_harness.peer_state("sleep_rhythm"), dict)
    assert isinstance(m12_harness.command("/sleep", "status"), str)
    assert host.collect_outbound() == ()
    m12_harness.assert_no_outside_writes()
