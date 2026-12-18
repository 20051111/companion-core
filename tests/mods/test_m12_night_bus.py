"""M12 Stage 2 · 范围 5「夜间总线组合」离线联调（零生产代码改动）。

链路（对齐 mods/DEV_ORDER.md §五 第 5 项与 mods/MOD_LINKAGE.md）::

    sleep_rhythm --(on_entering_sleep)--> night_digest --(on_night_digest_done)--> life_calendar B / shared_shelf

覆盖口径：

- 宿主是**真实** ``app.mod_host.ModHost``（由 ``tests/mods/m12_harness.py`` 构造），
  临时仓库只读复制 4 个 Mod 的源码，运行态只可能落 ``<tmp>/modsdata/<name>/``；
  真实仓库的 ``memory/`` · ``data/`` · ``modsdata/`` 由夹具与本文件双重断言零改动。
- **零真实网络 / LLM / embedding / 子进程 / 线程**：后台 client 由 ``FakeClient`` 顶替，
  串行队列是同步假队列，时钟冻结在本地上午（避开 ``night_digest`` 自己的固定兜底时刻）。
- **不 import 兄弟 mod 生产模块**：只从 ``sys.modules`` 取回**已由宿主加载**的模块对象，
  按各 Mod 公开的 ``bind_digest_card(register)`` 契约扮演「外部装配方」显式挂卡
  （宿主当前没有通用挂卡钩子，这是 DEV_ORDER 已记录的已知缺口，本文件如实断言，不改生产代码）。
- 每个用例结束都调用 ``assert_no_outside_writes()``。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

from app import mod_host as mod_host_module

try:  # 仓库根在 sys.path 上时走包路径；否则退回 pytest 预置的 tests/mods 目录。
    from tests.mods.m12_harness import Row, m12_harness  # noqa: F401
except ImportError:  # pragma: no cover - 仅在导入根不同时命中
    from m12_harness import Row, m12_harness  # noqa: F401

#: 本组合涉及的 4 个已交付 Mod。
BUS = ("sleep_rhythm", "night_digest", "life_calendar", "shared_shelf")

#: 挂卡的外部消费方（槽位名与各自 digest_card 声明一致）。
CONSUMERS = ("life_calendar", "shared_shelf")

#: 冻结时刻：本地上午 10:00 —— 早于 ``sleep_rhythm`` 的睡前窗口，
#: 且避开 ``night_digest`` 的固定安静兜底时刻（默认 03:00），保证「未入睡不提前触发」可判定。
DAY = datetime(2026, 3, 10, 10, 0, 0)

#: 「未入睡不提前触发」用例专用的**周期内安全时刻**（当日 15:00）：归属当天作息周期
#: （中午 12:00 起换周期），明确早于 ``sleep_rhythm`` 的睡前窗口（默认 22:20 之后）。
#: 上午 10:00 仍归属前一晚周期，反复 tick 会因旧周期硬上限已过而被推进 SLEEPING ——
#: 那条边界与本用例要验证的「未入睡不提前触发」无关。
QUIET_DAY = datetime(2026, 3, 10, 15, 0, 0)

#: mods/AGENTS.md §2.12 + MOD_SPEC §4：运行期持久化只允许这些扩展名，且单文件 < 20 MB。
ALLOWED_SUFFIXES = frozenset({".md", ".txt", ".json", ".jsonl", ".yaml", ".yml"})
MAX_FILE_BYTES = 20 * 1024 * 1024

#: 临时仓库根下允许存在的静态内容（测试台自己写的标记 / 声明 / 复制进来的 mod 源码）。
_STATIC_TOP_LEVEL = frozenset({"mods", "config", "ARCHITECTURE.md", "config.example.yaml", "config.yaml"})

#: 夜间总线事件名（公开口径）。
EVENT_ENTERING_SLEEP = "on_entering_sleep"
EVENT_DIGEST_DONE = "on_night_digest_done"


# --------------------------------------------------------------------------- 辅助


def _module(name: str):
    """取回**已由宿主加载**的 mod 入口模块（不主动 import 任何兄弟 mod）。"""
    module = sys.modules.get(f"mods.{name}")
    assert module is not None, f"宿主未加载 mods.{name}"
    return module


def _mount_cards() -> dict:
    """以外部装配方身份，用公开三参数契约把两张任务卡挂进 ``night_digest``。"""
    night = _module("night_digest")
    return {name: _module(name).bind_digest_card(night.register_digest_card) for name in CONSUMERS}


def _window(now: int) -> tuple:
    """一段「游标之后、末尾已回应」的实质双边对话（足以通过夜间切片的实义字符门槛）。"""
    return (
        Row(1, now - 300, "user", "我下周五要出差去上海，三月二十号出发。"),
        Row(2, now - 240, "assistant", "好的，出差安排我记下了。"),
        Row(3, now - 180, "user", "另外我最近在读《银河帝国》，想接着看。"),
        Row(4, now - 120, "assistant", "嗯，那套书可以慢慢看。"),
    )


def _digest_payload() -> dict:
    """预置的模型返回：一次联合反刍同时回传本体印象与两个外部槽位。"""
    return {
        "result": {
            "impression": "近期对话围绕出差安排与阅读计划展开。整体节奏平稳，没有明显冲突。",
            "life_calendar": {
                "actions": [
                    {
                        "action": "add",
                        "name": "上海出差",
                        "date": "2026-03-20",
                        "end_date": "",
                        "old_date": "",
                        "source_msg_id": 1,
                    }
                ]
            },
            "shared_shelf": {
                "items": [
                    {
                        "title": "银河帝国",
                        "aliases": ["基地系列"],
                        "category": "book",
                        "status": "wishlist",
                        "note": "用户提到正在读这套书。",
                        "source_msg_id": 3,
                    }
                ]
            },
        }
    }


def _requested(harness) -> list:
    """经宿主 ``background_task_client`` 真正构造过 client 的请求。"""
    return [call for call in harness.client_calls if getattr(call, "requested", False)]


def _rejected(harness) -> list:
    """被宿主卡片校验拒绝的请求。"""
    return [call for call in harness.client_calls if getattr(call, "rejected", False)]


def _chats(harness) -> list:
    """``FakeClient.chat()`` 真正被调用过的记录。"""
    return [call for call in harness.client_calls if hasattr(call, "system_instruction")]


def _events(harness, name: str) -> tuple:
    return tuple(item for item in harness.events if item[1] == name)


def _data_dir(harness, name: str) -> Path:
    root = harness.root
    assert root is not None
    return root / "modsdata" / name


def _assert_runtime_writes(harness) -> None:
    """运行期产物只允许落在 ``<tmp>/modsdata/<本组合的 Mod>/``，扩展名与大小受快照白名单约束。"""
    root = harness.root
    assert root is not None
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if relative.parts[0] in _STATIC_TOP_LEVEL:
            continue
        assert relative.parts[0] == "modsdata", f"写到了 modsdata 之外：{relative}"
        assert len(relative.parts) >= 2 and relative.parts[1] in BUS, (
            f"写到了本组合之外的 Mod 目录：{relative}"
        )
        assert path.suffix.lower() in ALLOWED_SUFFIXES, f"扩展名不在快照白名单：{relative}"
        assert path.stat().st_size < MAX_FILE_BYTES, f"单文件超过 20 MB：{relative}"


def _build(harness, *, moment=None, **kwargs):
    """冻结时钟 → 建真实宿主 → 灌入双边窗口。"""
    harness.clock.set(moment if moment is not None else DAY)
    host = harness.build_host(list(BUS), **kwargs)
    harness.view.set_window(_window(int(harness.clock.time())))
    return host


# --------------------------------------------------------------------------- 1) 任务卡挂载与回传全链路


def test_night_bus_mounts_cards_and_delivers_results(m12_harness):
    """入睡信号 → 夜间反刍任务卡（经宿主 background_task_client）→ 槽位回传落盘。"""
    _build(m12_harness)
    night = _module("night_digest")

    mounted = _mount_cards()
    assert mounted == {"life_calendar": True, "shared_shelf": True}, "两张外部任务卡必须挂载成功"
    assert night.registered_slots() == CONSUMERS

    m12_harness.set_result("result", _digest_payload())
    reply = m12_harness.command("/sleep", "sleep")
    assert isinstance(reply, str) and "SLEEPING" in reply, f"sleep_rhythm 未真正入睡：{reply!r}"

    # ① 任务卡经宿主后台通道提交，卡片 schema 合法，FakeClient 真的被调用了一次。
    assert _rejected(m12_harness) == [], "合法任务卡不得被宿主卡片校验拒绝"
    requested = _requested(m12_harness)
    assert len(requested) == 1, f"应恰好提交一次任务卡：{requested}"
    card = requested[0]
    assert card.mod == "night_digest" and card.result_key == "result"
    validated = mod_host_module._validate_task_card(card.schema, card.result_key)
    slots = validated["properties"]["result"]["properties"]
    assert set(slots) == {"impression", "life_calendar", "shared_shelf"}
    chats = _chats(m12_harness)
    assert len(chats) == 1 and chats[0].mod == "night_digest" and chats[0].result_key == "result"
    assert "【外部任务卡槽位 life_calendar】" in chats[0].user_text
    assert "【外部任务卡槽位 shared_shelf】" in chats[0].user_text
    assert [call.priority for call in m12_harness.queue.calls] == ["low"]

    # 链路两端的事件都在：入睡信号 → 夜间完成广播。
    assert _events(m12_harness, EVENT_ENTERING_SLEEP), "sleep_rhythm 未广播入睡事件"
    done = _events(m12_harness, EVENT_DIGEST_DONE)
    assert len(done) == 1 and done[0][0] == "night_digest"
    payload = done[0][2]
    assert payload["trigger"] == "sleep_rhythm"
    assert set(payload["slots"]) == set(CONSUMERS)
    assert payload["dropped"] == []

    # ③ 回传结果只写入 tmp 仓库的 modsdata/<name>/，扩展名与大小符合快照白名单。
    assert (_data_dir(m12_harness, "night_digest") / "impressions.json").is_file()
    assert (_data_dir(m12_harness, "night_digest") / "history.jsonl").is_file()
    for slot in CONSUMERS:
        assert (_data_dir(m12_harness, "night_digest") / "cache" / "results" / f"{slot}.json").is_file()

    ledger = _data_dir(m12_harness, "life_calendar") / "auto_events.json"
    assert ledger.is_file(), "life_calendar B 槽位回传未落自动账本"
    entries = json.loads(ledger.read_text(encoding="utf-8"))["events"]
    assert [entry["name"] for entry in entries] == ["上海出差"]
    assert entries[0]["date"] == "2026-03-20" and entries[0]["status"] == "active"

    shelf = _data_dir(m12_harness, "shared_shelf") / "shelf.yaml"
    assert shelf.is_file(), "shared_shelf 槽位回传未落书架"
    assert "银河帝国" in shelf.read_text(encoding="utf-8")

    state = night.exposed_state()
    assert set(state["last_returned_slots"]) == set(CONSUMERS)
    assert state["last_dropped_slots"] == []
    assert state["queued"] is False

    _assert_runtime_writes(m12_harness)
    m12_harness.assert_no_outside_writes()


# --------------------------------------------------------------------------- 2) 后台通道不可用 → 静默降级


def test_night_bus_degrades_silently_without_background_channel(m12_harness):
    """``mod_jobs_enabled=false``：整条链路静默降级，零 client、零队列、零结果写盘、无异常。"""
    _build(m12_harness, worker_config={"mod_jobs_enabled": False})
    night = _module("night_digest")
    assert _mount_cards() == {"life_calendar": True, "shared_shelf": True}

    m12_harness.set_result("result", _digest_payload())
    reply = m12_harness.command("/sleep", "sleep")
    assert isinstance(reply, str) and "SLEEPING" in reply

    assert _requested(m12_harness) == [] and _chats(m12_harness) == []
    assert _rejected(m12_harness) == []
    assert m12_harness.queue.calls == []
    assert _events(m12_harness, EVENT_DIGEST_DONE) == ()
    assert not (_data_dir(m12_harness, "night_digest") / "impressions.json").exists()
    assert not (_data_dir(m12_harness, "night_digest") / "cache").exists()
    assert not (_data_dir(m12_harness, "life_calendar") / "auto_events.json").exists()
    assert not (_data_dir(m12_harness, "shared_shelf") / "shelf.yaml").exists()
    assert night.exposed_state()["queued"] is False

    _assert_runtime_writes(m12_harness)
    m12_harness.assert_no_outside_writes()


def test_night_bus_degrades_silently_when_task_client_is_none(m12_harness, monkeypatch):
    """后台通道在，但 ``background_task_client`` 返回 ``None``：任务入队执行后静默放弃，零写盘。"""
    host = _build(m12_harness)
    night = _module("night_digest")
    assert _mount_cards() == {"life_calendar": True, "shared_shelf": True}

    def no_client(name, *, json_schema=None, result_key=None, tail=""):
        return None

    # 只替换宿主实例上的后台句柄（模拟通道不可用），不改任何 Mod 生产代码。
    monkeypatch.setattr(host, "background_task_client", no_client)

    m12_harness.set_result("result", _digest_payload())
    reply = m12_harness.command("/sleep", "sleep")
    assert isinstance(reply, str) and "SLEEPING" in reply

    assert m12_harness.queue.calls, "任务仍应入队执行（模型不可用由 Mod 侧隔离）"
    assert _chats(m12_harness) == []
    assert _events(m12_harness, EVENT_DIGEST_DONE) == ()
    assert not (_data_dir(m12_harness, "night_digest") / "impressions.json").exists()
    assert not (_data_dir(m12_harness, "night_digest") / "cache").exists()
    assert not (_data_dir(m12_harness, "life_calendar") / "auto_events.json").exists()
    assert not (_data_dir(m12_harness, "shared_shelf") / "shelf.yaml").exists()
    assert "未提交" in night.exposed_state()["last_summary"]

    _assert_runtime_writes(m12_harness)
    m12_harness.assert_no_outside_writes()


# --------------------------------------------------------------------------- 3) 睡眠未入睡时夜间任务不提前触发


def test_night_bus_stays_quiet_before_sleep(m12_harness):
    """未入睡时反复 tick 不得提前触发夜间反刍；真正入睡后才走完整链路。"""
    _build(m12_harness, moment=QUIET_DAY)
    assert _mount_cards() == {"life_calendar": True, "shared_shelf": True}
    m12_harness.set_result("result", _digest_payload())

    for _ in range(3):
        m12_harness.tick()
        assert _requested(m12_harness) == [] and _chats(m12_harness) == []
        assert m12_harness.queue.calls == []
        assert _events(m12_harness, EVENT_ENTERING_SLEEP) == ()
        assert _events(m12_harness, EVENT_DIGEST_DONE) == ()
        assert not (_data_dir(m12_harness, "night_digest") / "impressions.json").exists()

    assert _module("sleep_rhythm").exposed_state()["state"] != "SLEEPING"

    # 对照：真正入睡后同一条链路立刻跑通，证明上面是「未入睡不触发」而不是链路断了。
    m12_harness.command("/sleep", "sleep")
    assert _events(m12_harness, EVENT_ENTERING_SLEEP)
    assert _events(m12_harness, EVENT_DIGEST_DONE)
    assert (_data_dir(m12_harness, "night_digest") / "impressions.json").is_file()

    _assert_runtime_writes(m12_harness)
    m12_harness.assert_no_outside_writes()
