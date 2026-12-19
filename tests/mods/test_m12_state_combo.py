"""M12 Stage 2 · 范围 3「基础状态组合」离线联调（``mood_climate`` + ``life_calendar`` + ``sleep_rhythm``）。

覆盖口径（对齐 mods/DEV_ORDER.md 第五节第 3 项与 L1 拍板的 M12 范围）：

- 用 ``m12_harness.build_host([...])`` 起**真实宿主**同时启用三个 Mod，验证：
  ① 上游状态只经宿主 ``peer_state`` / ``exposed_state`` **只读**消费（无跨 mod 直接 import、
     不写对方数据目录）；② 三者动态块组合后互不污染、无重复注入、且**绝不进静态
     ``system_instruction``**；③ 任一上游 Mod 缺失或 ``exposed_state`` 抛异常时下游静默降级、
     主链路不崩；④ 管理员 ``/指令`` 各自独立可用、互不覆盖。
- 全程离线：``tmp_path`` 临时仓库 + Fake 视图 / 队列 / 时钟 / 后台 client；零真实网络、零真实
  LLM、零 embedding、零线程、零子进程；真实仓库的 ``memory/`` · ``data/`` · ``modsdata/``
  由夹具与每个用例末尾的 ``assert_no_outside_writes()`` 双重断言零改动。
- **不改任何 Mod 生产代码**，也不 import 兄弟 mod 生产模块：只按名字从 ``sys.modules`` 取回
  **已被宿主加载**的模块对象做只读驱动 / 钩子替换。
- 不改 ``m12_harness.py``（并发安全）。

跨 Mod 联动口径（M12 联调缺口已修复，本文件按**真实链路已接通**断言）：

- ``mood_climate.exposed_state()`` 的 ``clinginess_value`` 是 0–100 刻度，``sleep_rhythm._clinginess()``
  已按同时暴露的 ``clinginess_base`` 归一化为 0–1（基线 → 0.5、贴近 → > 0.5、收着 → < 0.5），
  因此 ``effective_cooldown_minutes`` 的粘人度调制在真实链路上生效（硬上限仍恒优先）。
- ``mood_climate.on_event`` 已消费 ``mind_spark`` 广播的 ``on_proactive_outcome``：
  ``unanswered`` → 粘人度确定性小幅回撤并记录客观原因；``engaged`` → 小幅正向微调；非法 payload 静默忽略。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from app.context_builder import ContextBuilder, build_system_instruction
from app.mod_host import HOST_TURN_PROACTIVE
from app.rawlog import RawLog

try:  # 仓库根在 sys.path 上时走包路径；否则退回 pytest 预置的 tests/mods 目录。
    from tests.mods.m12_harness import MOD_NAMES, m12_harness  # noqa: F401
except ImportError:  # pragma: no cover - 仅在导入根不同时命中
    from m12_harness import MOD_NAMES, m12_harness  # noqa: F401

#: 本阶段组合的三个 Mod。
COMBO: tuple[str, ...] = ("mood_climate", "life_calendar", "sleep_rhythm")

#: 三个 Mod 各自的唯一管理员命令（CC-03）。
COMMANDS: dict[str, str] = {
    "mood_climate": "/mood",
    "life_calendar": "/cal",
    "sleep_rhythm": "/sleep",
}

#: ``/xxx status`` 回复里各自独有的标记（用于证明命令互不覆盖）。
COMMAND_MARKERS: dict[str, str] = {
    "mood_climate": "心情",
    "life_calendar": "按休息日作息",
    "sleep_rhythm": "当前状态",
}

#: 各 Mod 动态块独有的标记（用于归属判定与「互不污染」断言）。
BLOCK_MARKERS: dict[str, str] = {
    "mood_climate": "只作语气底色",
    "life_calendar": "客观日历背景",
    "sleep_rhythm": "作息状态：睡前过渡。",
}

#: 宿主动态块硬上限（app/mod_host.py 模块常量，不进 config）。
MAX_DYNAMIC_BLOCKS = 4
MAX_DYNAMIC_BLOCK_CHARS = 2000

#: 联调用的确定性日期 / 时刻（模拟日期走 ``/cal sim``，时钟走测试台 FakeClock）。
SIM_DATE = "2027-03-10"
DAYLIGHT = datetime(2027, 3, 10, 14, 0, 0)
EVENT_NAME = "联调事件"

#: ``mind_spark`` 统一外部引信事件名（``mods.mind_spark.intake.SIGNAL_NAME`` 口径）。
SIGNAL = "spark_signal"

#: ``mind_spark`` 广播的主动结果事件名（``mods.mind_spark.outcome`` 口径）。
OUTCOME_EVENT = "on_proactive_outcome"

#: ``mind_spark`` 后台评估结果槽：三问全 true 才放行主动开口。
PASS_VERDICT = {"verdict": {"authentic": True, "natural": True, "necessary": True}}

#: 未回复判定等待（默认 ``params.unanswered_minutes`` = 120 分钟），留足余量。
UNANSWERED_HOURS = 3

#: ``/mood set`` 用的客观原因（只写互动事实，不写心理描写）。
MOOD_REASON = "联调注入的客观原因"

#: 最小静态头素材（与范围 1 基线用例同口径）。
NOW = 1_800_000_000
SOUL = "  soul <voice>v</voice>\n<protocol>x &amp; y</protocol>\n"
USER = "\nprofile > rules <examples>e</examples> \n"
QUERY = "今天有什么安排？"


# --------------------------------------------------------------------------- 工具


def _module(name: str) -> ModuleType:
    """取回**已由宿主加载**的 mod 入口模块（不主动 import 任何兄弟 mod）。"""
    module = sys.modules.get(f"mods.{name}")
    assert module is not None, f"宿主未加载 mods.{name}"
    return module


def _paths(path: Path) -> tuple:
    """只读快照：只要相对路径集合（用于「没有新增文件」判定）。"""
    if not path.exists():
        return ()
    return tuple(sorted(str(item.relative_to(path)) for item in path.rglob("*")))


def _data_dir(harness, name: str) -> Path:
    root = harness.root
    assert root is not None
    return root / "modsdata" / name


def _set_daylight(harness) -> None:
    """把测试台时钟钉在白天 14:00（避免作息计划把状态推到离线）。"""
    harness.clock.set(DAYLIGHT)


def _refresh(harness) -> None:
    """经宿主真实钩子刷新 ``peer_state`` 缓存（``on_turn_end`` 属宿主状态刷新钩子）。"""
    harness.call_hook("on_turn_end", harness.turn("", msg_ids=(1,)), "")


def _drive(name: str) -> None:
    """只跑该 Mod 自己的 ``scheduled_jobs()`` 回调（不跑别人的 tick，判定更可控）。"""
    module = _module(name)
    jobs = module.scheduled_jobs()
    assert jobs, f"{name} 应注册本地 tick"
    for _interval, callback in jobs:
        callback()


def _signal(now: float, label: str) -> dict:
    """一条**带真实锚点**的外部引信载荷（经宿主真实 ``publish`` 通道投递）。"""
    return {
        "signal": SIGNAL,
        "source": "m12_probe",
        "fact": "联调注入的客观事实",
        "cooldown_label": label,
        "generated_at": float(now),
        "ttl_seconds": 3600,
    }


def _events(harness, name: str, publisher: str | None = None) -> tuple:
    """宿主真实 ``publish`` 通道上出现过的指定事件。"""
    return tuple(
        (owner, event, payload)
        for owner, event, payload in harness.events
        if event == name and (publisher is None or owner == publisher)
    )


def _prime_blocks(harness) -> None:
    """让 ``mood_climate`` 与 ``life_calendar`` 各自确定性地产出一个动态块。"""
    reply = harness.command("/mood", "set 闷 收着 联调注入的客观原因")
    assert isinstance(reply, str) and "已设定" in reply, reply
    reply = harness.command("/cal", f"sim {SIM_DATE}")
    assert isinstance(reply, str) and "已模拟日期" in reply, reply
    reply = harness.command("/cal", f"add {EVENT_NAME}|single|{SIM_DATE}|联调备注|true")
    assert isinstance(reply, str) and "已新增" in reply, reply


def _foreign_module_globals(name: str) -> list:
    """该 Mod 包内已加载模块的全局里，是否持有**别的 mod 包**的模块对象。"""
    own = f"mods.{name}"
    foreign = []
    for holder_name, holder in list(sys.modules.items()):
        if holder is None or not (holder_name == own or holder_name.startswith(own + ".")):
            continue
        for attribute, value in list(vars(holder).items()):
            if not isinstance(value, ModuleType):
                continue
            value_name = getattr(value, "__name__", "")
            if not isinstance(value_name, str) or not value_name.startswith("mods."):
                continue
            if value_name != own and not value_name.startswith(own + "."):
                foreign.append((holder_name, attribute, value_name))
    return foreign


def _assert_runtime_writes_confined(harness) -> None:
    """临时仓库根下的运行期产物只允许落在 ``modsdata/<自己的 mod 名>/``。"""
    root = harness.root
    assert root is not None
    allowed_mods = set(harness.host.mods())
    static = {"mods", "config", "ARCHITECTURE.md", "config.example.yaml", "config.yaml"}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if relative.parts[0] in static:
            continue
        assert relative.parts[0] == "modsdata", f"写到了 modsdata 之外：{relative}"
        assert len(relative.parts) >= 2 and relative.parts[1] in allowed_mods, (
            f"写到了组合之外的 Mod 目录：{relative}"
        )


def _builder(directory: Path) -> ContextBuilder:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "SOUL.md").write_text(SOUL, encoding="utf-8")
    (directory / "USER.md").write_text(USER, encoding="utf-8")
    raw_log = RawLog(directory / "raw_logs.jsonl", clock=lambda: NOW - 600)
    raw_log.append("assistant", "我在")
    raw_log.append("user", QUERY)
    retriever = SimpleNamespace(search=lambda query, mark_accessed=True: [])
    store = SimpleNamespace(get_active_cursor=lambda: 0)
    return ContextBuilder(
        raw_log=raw_log, store=store, retriever=retriever, memory_dir=directory,
        timezone_name="Asia/Shanghai", clock=lambda: NOW,
    )


# --------------------------------------------------------------------------- ① 只读消费


def test_state_combo_reads_upstream_only_through_host_peer_state(m12_harness):
    """三 Mod 同开：下游只经宿主 ``peer_state`` 只读消费上游，且不写对方数据目录。"""
    _set_daylight(m12_harness)
    host = m12_harness.build_host(list(COMBO))
    assert set(host.mods()) == set(COMBO)

    # 记录「谁经宿主读了谁的状态」，并顺手校验返回值形态。
    reads: list[tuple[str, object]] = []
    original = host.peer_state

    def recording(name):
        state = original(name)
        reads.append((name, state))
        return state

    host.peer_state = recording  # Peer.peer_state 走实例属性查找，这里替换即可

    # 宿主缓存必须是脱钩副本：改返回值不得污染下一次读取。
    before = json.dumps(original("life_calendar"), ensure_ascii=False, sort_keys=True)
    mutated = original("life_calendar")
    assert isinstance(mutated, dict) and mutated, "life_calendar 应已暴露只读状态"
    mutated["date"] = "1970-01-01"
    mutated["m12_injected"] = True
    after = json.dumps(original("life_calendar"), ensure_ascii=False, sort_keys=True)
    assert after == before, "peer_state 必须返回脱钩副本"

    peer_before = {name: _paths(_data_dir(m12_harness, name)) for name in ("mood_climate", "life_calendar")}

    reads.clear()
    # 只驱动 sleep_rhythm 自己的后台 tick（不跑别人的 tick，避免上游自写干扰判定）。
    sleep_module = _module("sleep_rhythm")
    jobs = sleep_module.scheduled_jobs()
    assert jobs, "sleep_rhythm 应注册本地 tick"
    for _interval, callback in jobs:
        callback()

    read_names = {name for name, _state in reads}
    assert {"mood_climate", "life_calendar"} <= read_names, f"未观察到只读消费上游：{read_names}"
    assert read_names <= set(COMBO), f"读了组合之外的状态：{read_names}"
    assert all(isinstance(state, dict) for _name, state in reads)

    # 只读：不新增任何文件到上游数据目录。
    for name, snapshot in peer_before.items():
        assert _paths(_data_dir(m12_harness, name)) == snapshot, f"{name}: 数据目录被下游改动"

    # 无跨 mod 直接 import：包里任何模块的全局都不得持有别的 mod 包。
    for name in COMBO:
        assert _foreign_module_globals(name) == [], f"{name}: 疑似直接 import 兄弟 mod"

    _assert_runtime_writes_confined(m12_harness)
    m12_harness.assert_no_outside_writes()


def test_state_combo_sources_have_no_cross_mod_imports(m12_harness):
    """源码级红线：三个 Mod 的源码里不得出现任何别的 mod 包路径。"""
    _set_daylight(m12_harness)
    m12_harness.build_host(list(COMBO))
    root = m12_harness.root
    assert root is not None

    for name in COMBO:
        sources = sorted((root / "mods" / name).rglob("*.py"))
        assert sources, f"{name}: 临时仓库里没有源码"
        for source in sources:
            text = source.read_text(encoding="utf-8")
            for other in MOD_NAMES:
                if other == name:
                    continue
                assert f"mods.{other}" not in text, f"{name}: {source.name} 引用了兄弟 mod 包 mods.{other}"

    m12_harness.assert_no_outside_writes()


# --------------------------------------------------------------------------- ② 动态块组合


def test_state_combo_dynamic_blocks_do_not_pollute_each_other(m12_harness):
    """组合动态块：每块只归属一个 Mod、无重复注入、不夹带别的 Mod 的内容。"""
    _set_daylight(m12_harness)
    m12_harness.build_host(list(COMBO))
    _prime_blocks(m12_harness)

    turn = m12_harness.turn(QUERY, msg_ids=(2,))
    blocks = m12_harness.dynamic_blocks(turn)

    assert isinstance(blocks, tuple) and blocks, "组合后应至少产出 mood + 日历两块"
    assert all(isinstance(block, str) and block.strip() for block in blocks)
    assert len(blocks) <= MAX_DYNAMIC_BLOCKS
    assert all(len(block) <= MAX_DYNAMIC_BLOCK_CHARS for block in blocks)
    # 无重复注入：同一块不得出现两次。
    assert len(set(blocks)) == len(blocks), f"动态块重复注入：{blocks}"

    owners = []
    for block in blocks:
        matched = [name for name, marker in BLOCK_MARKERS.items() if marker in block]
        assert len(matched) == 1, f"块归属不唯一（互相污染）：{matched}｜{block[:80]}"
        owners.append(matched[0])
        for name in COMBO:
            assert name not in block, f"块里夹带了 Mod 名 {name}：{block[:80]}"

    assert "mood_climate" in owners and "life_calendar" in owners, owners
    # mood 块与日历块各自的内容仍然完整（没有被对方截断 / 覆盖）。
    assert any(EVENT_NAME in block for block in blocks), "日历块应保留清单里的真实事件"

    _assert_runtime_writes_confined(m12_harness)
    m12_harness.assert_no_outside_writes()


def test_state_combo_blocks_never_enter_static_system_instruction(m12_harness, tmp_path):
    """组合动态块只进动态区尾部：静态 ``system_instruction`` 逐字节不变。"""
    _set_daylight(m12_harness)
    m12_harness.build_host(list(COMBO))
    _prime_blocks(m12_harness)

    blocks = m12_harness.dynamic_blocks(m12_harness.turn(QUERY, msg_ids=(2,)))
    assert blocks, "前置条件：组合应产出动态块"

    built = _builder(tmp_path / "ctx_combo").build(QUERY, injected_blocks=blocks, turn_msg_ids=(2,))

    assert built.system_instruction == build_system_instruction(SOUL, USER)
    assert built.system_instruction.encode("utf-8") == build_system_instruction(SOUL, USER).encode("utf-8")
    for marker in BLOCK_MARKERS.values():
        assert marker not in built.system_instruction
    # 动态内容确实落在用户消息侧（动态区尾部），而不是静态头。
    assert any(marker in built.user_text for marker in BLOCK_MARKERS.values())

    m12_harness.assert_no_outside_writes()


# --------------------------------------------------------------------------- ③ 降级


@pytest.mark.parametrize(
    "subset",
    (
        ("sleep_rhythm",),
        ("mood_climate", "sleep_rhythm"),
        ("life_calendar", "sleep_rhythm"),
        ("mood_climate", "life_calendar"),
    ),
)
def test_state_combo_degrades_when_upstream_missing(m12_harness, subset):
    """上游 Mod 缺失：其余 Mod 独立正常工作，缺失者状态为空，主链路不崩。"""
    _set_daylight(m12_harness)
    host = m12_harness.build_host(list(subset))

    assert set(host.mods()) == set(subset)
    for name in MOD_NAMES:
        if name not in subset:
            assert m12_harness.peer_state(name) == {}, f"{name} 未启用却暴露了状态"

    turn = m12_harness.turn(QUERY, msg_ids=(3,))
    m12_harness.call_hook("on_turn_start", turn)
    blocks = m12_harness.dynamic_blocks(turn)
    m12_harness.call_hook("on_turn_end", turn, "还好。")
    assert isinstance(blocks, tuple) and all(isinstance(block, str) for block in blocks)
    assert isinstance(m12_harness.gate(turn), bool)
    assert isinstance(m12_harness.peer_state(subset[0]), dict)

    if "sleep_rhythm" in subset:
        sleep_module = _module("sleep_rhythm")
        calendar = sleep_module._calendar_state()
        clinginess = sleep_module._clinginess()
        assert isinstance(calendar, dict)
        if "mood_climate" in subset:
            # 上游已启用且有有效状态：必须拿到真实归一化粘人度，不允许用 None 放宽。
            assert clinginess is not None, "上游已启用时不得降级成只用基准冷却"
            assert 0.0 <= clinginess <= 1.0
        else:
            assert clinginess is None, "上游缺失时必须按基准冷却降级"
        if "life_calendar" not in subset:
            assert calendar == {}, "上游缺失时必须按空日历降级"

    names = set(m12_harness.command_names())
    for name in subset:
        assert COMMANDS[name] in names
        reply = m12_harness.command(COMMANDS[name], "status", is_admin=True)
        assert isinstance(reply, str) and COMMAND_MARKERS[name] in reply, reply

    _assert_runtime_writes_confined(m12_harness)
    m12_harness.assert_no_outside_writes()


def test_state_combo_degrades_when_upstream_exposed_state_raises(m12_harness, monkeypatch):
    """上游 ``exposed_state`` 抛异常：宿主与下游静默降级，主链路与命令照常。"""
    _set_daylight(m12_harness)
    host = m12_harness.build_host(list(COMBO))

    def boom(*args, **kwargs):
        raise RuntimeError("m12 injected exposed_state failure")

    monkeypatch.setattr(_module("life_calendar"), "exposed_state", boom, raising=False)
    monkeypatch.setattr(_module("mood_climate"), "exposed_state", boom, raising=False)

    turn = m12_harness.turn(QUERY, msg_ids=(4,))
    m12_harness.call_hook("on_turn_start", turn)
    blocks = m12_harness.dynamic_blocks(turn)
    m12_harness.call_hook("on_turn_end", turn, "还好。")

    assert isinstance(blocks, tuple) and all(isinstance(block, str) for block in blocks)
    assert isinstance(m12_harness.gate(turn), bool)
    # 宿主不得把异常抛给主链路：peer_state 仍是普通 dict（空或上一份好值）。
    for name in ("life_calendar", "mood_climate"):
        state = m12_harness.peer_state(name)
        assert isinstance(state, dict)

    sleep_module = _module("sleep_rhythm")
    assert isinstance(sleep_module._calendar_state(), dict)
    clinginess = sleep_module._clinginess()
    assert clinginess is None or 0.0 <= clinginess <= 1.0

    for interval, callback in sleep_module.scheduled_jobs():
        assert interval > 0 and callable(callback)
        callback()

    for name in COMBO:
        reply = m12_harness.command(COMMANDS[name], "status", is_admin=True)
        assert isinstance(reply, str) and COMMAND_MARKERS[name] in reply, reply

    assert set(host.mods()) == set(COMBO)
    _assert_runtime_writes_confined(m12_harness)
    m12_harness.assert_no_outside_writes()


# --------------------------------------------------------------------------- ④ 管理员命令


def test_state_combo_admin_commands_are_independent(m12_harness):
    """三 Mod 同开：``/mood`` ``/cal`` ``/sleep`` 各自独立、互不覆盖，且仅管理员可执行。"""
    _set_daylight(m12_harness)
    m12_harness.build_host(list(COMBO))

    names = set(m12_harness.command_names())
    for name in COMBO:
        assert COMMANDS[name] in names, f"{name}: 宿主未注册 {COMMANDS[name]}（实际：{sorted(names)}）"

    replies = {}
    for name in COMBO:
        command = COMMANDS[name]
        reply = m12_harness.command(command, "status", is_admin=True)
        assert isinstance(reply, str) and reply, f"{name}: 命令无回复"
        assert COMMAND_MARKERS[name] in reply, f"{name}: 回复不是自己的（疑似被覆盖）：{reply}"
        for other in COMBO:
            if other != name:
                assert COMMAND_MARKERS[other] not in reply, f"{command} 回复串到了 {other}"
        assert m12_harness.command(command, "status", is_admin=False) is None
        replies[name] = reply

    assert len(set(replies.values())) == len(COMBO), "三个命令的回复必须互不相同"
    assert m12_harness.command("/m12_unknown", "status", is_admin=True) is None

    _assert_runtime_writes_confined(m12_harness)
    m12_harness.assert_no_outside_writes()


# --------------------------------------------------------------------------- ⑤ 真实粘人度刻度


def test_sleep_rhythm_cooldown_follows_real_mood_clinginess(m12_harness):
    """真实 0–100 粘人度下冷却调制生效：基线≈0.5、贴近>0.5、收着<0.5，冷却按正确方向变化。"""
    _set_daylight(m12_harness)
    m12_harness.build_host(["mood_climate", "sleep_rhythm"])
    sleep_module = _module("sleep_rhythm")
    params = sleep_module._params
    assert params is not None, "sleep_rhythm 运行态未创建"
    _drive("sleep_rhythm")  # 先跑一次 tick：让 engine 子模块被宿主已加载的 mod 惰性导入
    engine = sys.modules["mods.sleep_rhythm.engine"]

    _refresh(m12_harness)
    baseline = sleep_module._clinginess()
    assert baseline is not None, "上游已启用且有有效状态时不得降级成 None"
    assert 0.0 <= baseline <= 1.0
    assert baseline == pytest.approx(0.5, abs=1e-6), baseline

    levels = {}
    for token in ("贴近", "收着"):
        reply = m12_harness.command("/mood", f"set 平 {token} {MOOD_REASON}")
        assert isinstance(reply, str) and "已设定" in reply, reply
        _refresh(m12_harness)
        level = sleep_module._clinginess()
        assert level is not None, f"{token}: 上游已启用时不得降级成 None"
        assert 0.0 <= level <= 1.0, level
        levels[token] = level

    assert levels["贴近"] > 0.5 > levels["收着"], levels

    # 真实链路上的冷却方向：粘人时多留一会、收着时聊完即收；缺省仍是基准冷却。
    base = engine.effective_cooldown_minutes(params)
    assert engine.effective_cooldown_minutes(params, clinginess=None) == base
    steady = engine.effective_cooldown_minutes(params, clinginess=baseline)
    clingy = engine.effective_cooldown_minutes(params, clinginess=levels["贴近"])
    calm = engine.effective_cooldown_minutes(params, clinginess=levels["收着"])
    assert steady == base, (steady, base)
    assert calm <= steady <= clingy, (calm, steady, clingy)
    assert clingy > calm, "粘人时必须多留一会、收着时聊完即收"

    # 调制只影响冷却时长：粘人度拉满也只把容忍时间拉长，最晚硬上限由 engine 恒优先裁决
    # （跨 Mod 真实链路的硬上限优先级由 tests/mods/test_m12_conflicts.py 裁决 1 断言）。
    assert engine.effective_cooldown_minutes(params, clinginess=1.0) >= clingy
    assert engine.effective_cooldown_minutes(params, bilateral_farewell=True) <= base

    _assert_runtime_writes_confined(m12_harness)
    m12_harness.assert_no_outside_writes()


# --------------------------------------------------------------------------- ⑥ 未回复事件驱动


def test_unanswered_outcome_pulls_back_clinginess_through_real_chain(m12_harness):
    """真实链路：mind_spark 结算 unanswered → mood_climate 粘人度回撤并记录客观原因。"""
    _set_daylight(m12_harness)
    m12_harness.build_host(["mood_climate", "mind_spark", "sleep_rhythm"])
    m12_harness.set_result("verdict", PASS_VERDICT)

    m12_harness.host.publish("m12_probe", SIGNAL, _signal(m12_harness.clock.time(), "probe:m12"))
    assert len(m12_harness.turns.of_kind(HOST_TURN_PROACTIVE)) == 1
    _refresh(m12_harness)
    assert m12_harness.peer_state("mind_spark")["awaiting_reply"] is True

    before = m12_harness.peer_state("mood_climate")["clinginess_value"]
    level_before = _module("sleep_rhythm")._clinginess()
    assert level_before is not None

    m12_harness.clock.advance(UNANSWERED_HOURS * 3600)
    _drive("mind_spark")

    outcomes = _events(m12_harness, OUTCOME_EVENT, "mind_spark")
    assert len(outcomes) == 1, f"负反馈只应结算一次：{outcomes}"
    payload = outcomes[0][2]
    assert payload["outcome"] == "unanswered"

    _refresh(m12_harness)
    after = m12_harness.peer_state("mood_climate")
    assert after["clinginess_value"] < before, (before, after["clinginess_value"])
    mood_module = _module("mood_climate")
    assert mood_module._runtime.state.reason == payload["reason"]

    level_after = _module("sleep_rhythm")._clinginess()
    assert level_after is not None and level_after < level_before, (level_before, level_after)

    # 再怎么 tick 也不重复结算、不重复回撤（自然衰减只会把偏移拉回基线）。
    m12_harness.clock.advance(3600)
    _drive("mind_spark")
    assert len(_events(m12_harness, OUTCOME_EVENT, "mind_spark")) == 1
    _refresh(m12_harness)
    assert m12_harness.peer_state("mood_climate")["clinginess_value"] >= after["clinginess_value"]

    _assert_runtime_writes_confined(m12_harness)
    m12_harness.assert_no_outside_writes()


def test_engaged_outcome_and_invalid_payloads(m12_harness):
    """engaged → 粘人度正向微调；非法 payload 一律零状态变更、零异常。"""
    _set_daylight(m12_harness)
    m12_harness.build_host(["mood_climate"])
    mood_module = _module("mood_climate")
    runtime = mood_module._runtime
    assert runtime is not None, "mood_climate 运行态未创建"

    _refresh(m12_harness)
    before = m12_harness.peer_state("mood_climate")["clinginess_value"]
    stamp = m12_harness.clock.time()
    reason = "用户明确回应了上一条主动消息"

    m12_harness.host.publish("mind_spark", OUTCOME_EVENT, {
        "outcome": "engaged", "at": stamp, "sent_at": stamp - 60, "reason": reason,
    })
    _refresh(m12_harness)
    engaged = m12_harness.peer_state("mood_climate")
    assert engaged["clinginess_value"] > before, (before, engaged["clinginess_value"])
    assert runtime.state.reason == reason

    # 非法 payload：非 dict / 缺 outcome / 未知 outcome / 缺 at → 不改状态、不抛异常。
    frozen = runtime.state
    for payload in ("not-a-dict", None, {"at": stamp}, {"outcome": "bogus", "at": stamp},
                    {"outcome": "unanswered"}):
        mood_module.on_event(OUTCOME_EVENT, payload)
    assert runtime.state == frozen, "非法 payload 不得改动状态"
    _refresh(m12_harness)
    assert m12_harness.peer_state("mood_climate")["clinginess_value"] == engaged["clinginess_value"]

    _assert_runtime_writes_confined(m12_harness)
    m12_harness.assert_no_outside_writes()
