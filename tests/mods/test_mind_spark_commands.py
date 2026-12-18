"""M7 ``mind_spark`` · Stage 4 管理员命令 ``/spark``（全离线、零真实模型）。

口径：
- 固定时钟（``NOW`` = 2026-05-12 12:00 的 Unix 秒），零时钟依赖；
- 零真实网络 / 零真实 LLM / 零真实 embedding；``trigger`` 只验证「命令层把场景交给运行层并如实
  转写结果」，运行层用 Fake 替身，绝不发起主动回合；
- 零持久化：本模块只读快照、不落盘，绝不触碰真实 ``memory/`` / ``data/`` / ``modsdata/``；
- ``runtime`` 按 ``commands`` 模块声明的入口适配契约用 Fake 组装，不依赖尚未完成的 ``runtime.py``。
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mods.mind_spark import commands

NOW = datetime(2026, 5, 12, 12).timestamp()


def stamp(value: float) -> str:
    return datetime.fromtimestamp(value).strftime("%m-%d %H:%M")


def snapshot(**overrides):
    data = {
        "awaiting_reply": True,
        "last_proactive_at": NOW - 3600,
        "cooldowns": {"rain": NOW + 1800, "wind": NOW - 60},
        "open_loops": [{
            "key": "loop:1:面试",
            "evidence": "上午有个面试",
            "due_at": NOW - 60,
            "expires_at": NOW + 3600,
        }],
        "notes": [{
            "key": "rain",
            "summary": "下午有暴雨预警",
            "expires_at": NOW + 600,
            "rolls": 1,
        }],
        "now": NOW,
    }
    data.update(overrides)
    return data


# ───────────────────────────── 测试替身 ─────────────────────────────


class FakeRuntime:
    """按 commands 模块声明的适配契约组装；``None`` 表示该方法缺失。"""

    def __init__(self, *, status=None, extract=None, trigger=None, reset_lock=None, now=NOW):
        self._status = status
        self._extract = extract
        self._trigger = trigger
        self._reset_lock = reset_lock
        self.now = now
        self.calls: list[tuple] = []

    @staticmethod
    def _resolve(value):
        if isinstance(value, Exception):
            raise value
        return value() if callable(value) else value

    def status(self):
        self.calls.append(("status",))
        return self._resolve(self._status)

    def extract(self):
        self.calls.append(("extract",))
        return self._resolve(self._extract)

    def trigger(self, scene):
        self.calls.append(("trigger", scene))
        return self._resolve(self._trigger)

    def reset_lock(self):
        self.calls.append(("reset_lock",))
        return self._resolve(self._reset_lock)


class Exploding:
    """属性读取即抛异常：验证命令层失败隔离。"""

    def __init__(self, name: str):
        self._name = name

    def __getattr__(self, item):
        if item == self._name:
            raise RuntimeError("boom")
        return None


def run(runtime, args: str) -> str:
    return commands.handle_command(runtime, args)


# ───────────────────────────── 帮助与常规错误 ─────────────────────────────


def test_empty_and_help_return_usage():
    runtime = FakeRuntime(status=snapshot())
    assert run(runtime, "") == commands.USAGE
    assert run(runtime, "   ") == commands.USAGE
    assert run(runtime, "help") == commands.USAGE
    assert run(runtime, "帮助") == commands.USAGE
    assert runtime.calls == []


def test_unknown_subcommand_keeps_usage():
    runtime = FakeRuntime(status=snapshot())
    text = run(runtime, "explode")
    assert text.startswith("未知子命令：explode")
    assert commands.USAGE in text
    assert runtime.calls == []


def test_leading_command_name_is_tolerated():
    runtime = FakeRuntime(status=snapshot())
    assert run(runtime, "/spark status") == run(runtime, "status")
    assert run(runtime, "spark status") == run(runtime, "status")


def test_non_string_argument_is_safe():
    assert run(FakeRuntime(status=snapshot()), None) == commands.USAGE


def test_missing_runtime_methods_report_inactive():
    empty = SimpleNamespace()
    assert "未激活" in run(empty, "status")
    assert "未激活" in run(empty, "extract")
    assert "未激活" in run(empty, "trigger")
    assert "未激活" in run(empty, "reset_lock")


def test_failures_are_isolated():
    assert "命令执行失败" in run(Exploding("status"), "status")
    assert "命令执行失败" in run(Exploding("extract"), "extract")
    assert "命令执行失败" in run(Exploding("trigger"), "trigger")
    assert "命令执行失败" in run(Exploding("reset_lock"), "reset_lock")


def test_runtime_exceptions_are_isolated():
    runtime = FakeRuntime(status=RuntimeError("boom"), extract=RuntimeError("boom"),
                          trigger=RuntimeError("boom"), reset_lock=RuntimeError("boom"))
    for args in ("status", "extract", "trigger", "reset_lock"):
        assert "命令执行失败" in run(runtime, args)


# ───────────────────────────── status ─────────────────────────────


def test_status_covers_fuse_cooldown_loops_and_notes():
    runtime = FakeRuntime(status=snapshot())
    text = run(runtime, "status")
    assert runtime.calls == [("status",)]
    assert text.startswith("mind_spark 状态")
    assert "未回复熔断：生效中" in text
    assert f"上次主动：{stamp(NOW - 3600)}（1 小时 0 分前）" in text
    assert f"rain（{stamp(NOW + 1800)}，剩 30 分）" in text
    assert "wind" not in text  # 已结束的冷却不展示
    assert "短期挂念 1 条：" in text
    assert "loop:1:面试" in text and "原话：上午有个面试" in text
    assert "滚动笔记 1 条：" in text
    assert "下午有暴雨预警" in text and "已酝酿 1 次" in text


def test_status_without_fuse_and_without_items():
    text = run(FakeRuntime(status=snapshot(awaiting_reply=False, last_proactive_at=None,
                                           cooldowns={}, open_loops=[], notes=[])), "status")
    assert "未回复熔断：未生效" in text
    assert "上次主动：无" in text
    assert "同类冷却：无" in text
    assert "短期挂念：无" in text
    assert "滚动笔记：无" in text


def test_status_accepts_object_snapshot():
    data = snapshot()
    obj = SimpleNamespace(**{
        "awaiting_reply": data["awaiting_reply"],
        "last_proactive_at": data["last_proactive_at"],
        "cooldowns": data["cooldowns"],
        "open_loops": [SimpleNamespace(**loop) for loop in data["open_loops"]],
        "notes": [SimpleNamespace(**note) for note in data["notes"]],
    })
    text = run(FakeRuntime(status=obj), "status")
    assert "未回复熔断：生效中" in text
    assert "loop:1:面试" in text and "下午有暴雨预警" in text


def test_status_falls_back_to_runtime_clock():
    text = run(FakeRuntime(status=snapshot(now=None)), "status")
    assert "剩 30 分" in text  # 缺省取 runtime.now


def test_status_without_any_clock_still_renders():
    text = run(FakeRuntime(status=snapshot(now=None), now=None), "status")
    assert "未回复熔断：生效中" in text
    assert "短期挂念 1 条：" in text


def test_status_none_snapshot_is_reported():
    assert "读取失败" in run(FakeRuntime(status=None), "status")


def test_status_is_read_only():
    data = snapshot()
    before = {key: (list(value) if isinstance(value, list) else value) for key, value in data.items()}
    run(FakeRuntime(status=data), "status")
    assert data == before


# ───────────────────────────── extract ─────────────────────────────


def test_extract_delegates_and_relays_text():
    runtime = FakeRuntime(extract="提取到 1 条短期挂念")
    assert run(runtime, "extract") == "提取到 1 条短期挂念"
    assert runtime.calls == [("extract",)]


def test_extract_without_result_does_not_claim_success():
    text = run(FakeRuntime(extract=None), "提取")
    assert "未确认完成" in text


def test_extract_rejects_arguments_without_calling_runtime():
    runtime = FakeRuntime(extract="x")
    text = run(runtime, "extract now")
    assert "用法：/spark extract" in text
    assert runtime.calls == []


# ───────────────────────────── trigger ─────────────────────────────


def test_trigger_defaults_to_normal():
    runtime = FakeRuntime(trigger="已排队评估")
    assert run(runtime, "trigger") == "已排队评估"
    assert runtime.calls == [("trigger", "normal")]


@pytest.mark.parametrize("token,scene", [
    ("normal", "normal"), ("普通", "normal"),
    ("morning", "morning"), ("早安", "morning"),
    ("night", "night"), ("晚安", "night"),
    ("MORNING", "morning"),
])
def test_trigger_scene_aliases(token, scene):
    runtime = FakeRuntime(trigger="ok")
    assert run(runtime, f"trigger {token}") == "ok"
    assert runtime.calls == [("trigger", scene)]


def test_trigger_unknown_scene_does_not_call_runtime():
    runtime = FakeRuntime(trigger="ok")
    text = run(runtime, "trigger 午后")
    assert text.startswith("未知场景：午后")
    assert commands.TRIGGER_USAGE in text
    assert runtime.calls == []


def test_trigger_too_many_arguments_does_not_call_runtime():
    runtime = FakeRuntime(trigger="ok")
    assert run(runtime, "trigger 早安 晚安") == commands.TRIGGER_USAGE
    assert runtime.calls == []


def test_trigger_without_result_never_reports_delivery():
    text = run(FakeRuntime(trigger=None), "trigger")
    assert "未确认送达" in text and "已送达" not in text


def test_trigger_relays_mapping_result():
    text = run(FakeRuntime(trigger={"scene": "night", "reason": "双边已道别"}), "trigger 晚安")
    assert "scene：night" in text and "reason：双边已道别" in text


# ───────────────────────────── reset_lock ─────────────────────────────


def test_reset_lock_reports_true_and_false():
    assert run(FakeRuntime(reset_lock=True), "reset_lock") == "已清除未回复熔断锁"
    assert "未清除" in run(FakeRuntime(reset_lock=False), "reset_lock")


def test_reset_lock_relays_text_and_none():
    assert run(FakeRuntime(reset_lock="熔断锁已清除"), "解锁") == "熔断锁已清除"
    assert "未确认结果" in run(FakeRuntime(reset_lock=None), "reset")


def test_reset_lock_rejects_arguments_without_calling_runtime():
    runtime = FakeRuntime(reset_lock=True)
    text = run(runtime, "reset_lock all")
    assert "用法：/spark reset_lock" in text
    assert runtime.calls == []


@pytest.mark.parametrize("command,method", [
    ("reminders", "list_reminders"),
    ("scan_reminders", "scan_reminders"),
    ("reset_reminders", "reset_reminders"),
])
def test_reminder_commands(command, method):
    callback = Mock(return_value="运行层结果")
    runtime = SimpleNamespace(**{method: callback})
    assert f"{command}（" in run(runtime, "help")
    assert f"用法：/spark {command}" in run(runtime, f"{command} now")
    callback.assert_not_called()
    assert run(runtime, f"/spark {command}") == "运行层结果"
    callback.assert_called_once_with()
    callback.return_value = None
    assert "未确认" in run(runtime, command)
    callback.side_effect = RuntimeError("boom")
    assert "命令执行失败" in run(runtime, command)
    assert "未激活" in run(SimpleNamespace(), command)


# ───────────────────────────── 入口契约 ─────────────────────────────


def test_runtime_contract_is_documented():
    """入口适配契约必须在模块文档里写明，避免 runtime.py 落地时猜接口。"""
    doc = commands.__doc__ or ""
    for name in ("status", "extract", "trigger", "reset_lock", "scene"):
        assert name in doc


def test_handle_command_always_returns_text():
    for args in ("", "status", "extract", "trigger", "trigger 早安", "reset_lock", "unknown"):
        assert isinstance(commands.handle_command(SimpleNamespace(), args), str)
