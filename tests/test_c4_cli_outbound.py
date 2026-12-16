"""C4'：CLI 出站媒体派发回调的离线契约（tmp_path + Fake，零真实 IO / 零网络）。

覆盖：宿主已提交文本 + 本地路径提示被打印、回调从不打开媒体文件、关闭态（媒体关闭 /
无 media_library）不转发回调且输出与基线逐字节一致、零日志零 IO、失败降级为恰好一条
脱敏 WARNING、输出与日志中不出现 Base64 与 URL 凭据。
"""

import base64
import builtins
import logging
from types import SimpleNamespace

import pytest

from app import cli_chat

PAYLOAD = b"\x89PNG\r\n\x1a\n" + b"cli-outbound" * 4
SECRET = "sk-" + "cli" * 8


class _FakeCoordinator:
    """TurnCoordinator 的替身：只记录接线参数，不启动工作线程、不做任何 IO。"""

    last: "_FakeCoordinator | None" = None

    def __init__(self, core, **kwargs) -> None:
        self.core = core
        self.kwargs = kwargs
        self.submitted: list[tuple[str, object]] = []
        self.barriers = 0
        self.closed = 0
        type(self).last = self

    def is_busy(self) -> bool:
        return False

    def submit(self, text: str, media=None) -> None:
        self.submitted.append((text, media))

    def flush(self) -> None:
        pass

    def barrier(self, abort: bool = False) -> None:
        self.barriers += 1

    def close(self) -> None:
        self.closed += 1


def _stats() -> dict[str, int]:
    return {
        "window_tokens": 12,
        "active_cursor_id": 1,
        "memory_count": 2,
        "memories_event": 1,
        "memories_glossary": 1,
        "fallback_active": 0,
    }


def _core(*, media_enabled=None, library=None) -> SimpleNamespace:
    """A terminal-side core stub: only the attributes ``run_repl`` reads."""
    config = SimpleNamespace(timezone="Asia/Shanghai")
    if media_enabled is not None:
        config.media = SimpleNamespace(enabled=media_enabled)
    return SimpleNamespace(
        config=config,
        media_library=library,
        gate=None,
        inject=None,
        mod_host=None,
        lifecycle=None,
        on_fallback=None,
        stats=_stats,
    )


def _run(core, monkeypatch, *, lines=("你好", "", "/stats", "/exit"), output_fn=None):
    monkeypatch.delenv("COMPANION_RAW_INPUT", raising=False)
    monkeypatch.setattr(cli_chat, "_interactive", False)
    monkeypatch.setattr(cli_chat, "TurnCoordinator", _FakeCoordinator)
    outputs: list[str] = []
    pending = list(lines)

    def input_fn(prompt: str) -> str:
        if not pending:
            raise EOFError
        return pending.pop(0)

    cli_chat.run_repl(
        core,
        input_fn=input_fn,
        output_fn=outputs.append if output_fn is None else output_fn,
        replay=None,
    )
    coordinator = _FakeCoordinator.last
    assert coordinator is not None
    return coordinator, outputs


def _record_opens(monkeypatch) -> list[str]:
    """Record every ``builtins.open`` call so "no extra IO" can be asserted."""
    real_open = builtins.open
    opened: list[str] = []

    def guarded(file, *args, **kwargs):
        opened.append(str(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded)
    return opened


def _ref(tmp_path, name: str = "a1b2c3.png") -> str:
    # Deliberately NOT created on disk: the callback must never need the file to exist.
    return str(tmp_path / "memory" / "media" / name)


def test_enabled_state_wires_callback_and_prints_caption_then_path_hint(tmp_path, monkeypatch):
    core = _core(media_enabled=True, library=object())
    coordinator, outputs = _run(core, monkeypatch)
    callback = coordinator.kwargs["on_outbound_media"]
    assert callable(callback)

    ref = _ref(tmp_path)
    assert callback("图文|||第二句", (ref,)) is None
    assert outputs[-3:] == ["TA：图文", "TA：第二句", f"媒体已保存：{ref}"]


def test_dispatch_without_refs_prints_caption_only(tmp_path, monkeypatch):
    core = _core(media_enabled=True, library=object())
    coordinator, outputs = _run(core, monkeypatch)
    callback = coordinator.kwargs["on_outbound_media"]

    callback("只有文字", ())
    assert outputs[-1:] == ["TA：只有文字"]
    assert not [line for line in outputs if line.startswith("媒体已保存")]


def test_dispatch_never_opens_or_reads_media_files(tmp_path, monkeypatch):
    core = _core(media_enabled=True, library=object())
    coordinator, _ = _run(core, monkeypatch)
    callback = coordinator.kwargs["on_outbound_media"]

    opened = _record_opens(monkeypatch)
    ref = _ref(tmp_path, "missing.png")
    callback("插画", (ref,))
    assert opened == []


def test_dispatch_output_carries_no_base64_and_no_url_credentials(tmp_path, monkeypatch):
    core = _core(media_enabled=True, library=object())
    coordinator, outputs = _run(core, monkeypatch)
    callback = coordinator.kwargs["on_outbound_media"]

    ref = _ref(tmp_path)
    inline = "data:image/png;base64," + base64.b64encode(PAYLOAD).decode()
    remote = f"https://invalid.example/a.png?rkey={SECRET}&base64={base64.b64encode(PAYLOAD).decode()}"
    callback("图文", (remote, inline, ref))

    rendered = "\n".join(outputs)
    assert f"媒体已保存：{ref}" in rendered
    for marker in (SECRET, "rkey", "base64", "invalid.example", "data:"):
        assert marker not in rendered
    assert base64.b64encode(PAYLOAD).decode() not in rendered
    assert PAYLOAD.decode("latin-1") not in rendered


def test_hint_drops_urls_inline_payloads_and_non_string_refs(tmp_path):
    ref = _ref(tmp_path)
    inline = "data:image/png;base64," + base64.b64encode(PAYLOAD).decode()
    remote = f"https://invalid.example/a.png?rkey={SECRET}"

    assert cli_chat.outbound_media_hint(()) == ""
    assert cli_chat.outbound_media_hint((None, 42, "   ", "")) == ""
    assert cli_chat.outbound_media_hint((remote, inline)) == ""
    assert cli_chat.outbound_media_hint((f"  {ref}  ", remote)) == f"媒体已保存：{ref}"
    assert cli_chat.outbound_media_hint((ref, _ref(tmp_path, "d4e5f6.wav"))) == (
        f"媒体已保存：{ref}；{_ref(tmp_path, 'd4e5f6.wav')}"
    )


def test_dispatch_failure_degrades_to_one_redacted_warning(tmp_path, monkeypatch, caplog):
    core = _core(media_enabled=True, library=object())
    state = {"fail": False}
    outputs: list[str] = []
    detail = f"{SECRET} {_ref(tmp_path)} 图文"

    def output_fn(line: str) -> None:
        if state["fail"]:
            raise RuntimeError(detail)
        outputs.append(line)

    coordinator, _ = _run(core, monkeypatch, output_fn=output_fn)
    callback = coordinator.kwargs["on_outbound_media"]

    state["fail"] = True
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        assert callback("图文", (_ref(tmp_path),)) is None

    records = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert len(records) == 1
    record, = records
    assert record.name == "app.cli_chat" and record.levelno == logging.WARNING
    assert record.exc_info is None and record.stack_info is None
    for marker in (SECRET, str(tmp_path), "图文", "RuntimeError"):
        assert marker not in caplog.text


@pytest.mark.parametrize(
    "closed",
    [
        {"media_enabled": False, "library": object()},
        {"media_enabled": False, "library": None},
        {"media_enabled": True, "library": None},
        {"media_enabled": None, "library": None},
    ],
    ids=["media-off+lib", "media-off", "lib-missing", "no-media-config"],
)
def test_closed_state_matches_baseline_without_callback_logs_or_io(closed, monkeypatch, caplog):
    baseline_core = _core()
    baseline_coordinator, baseline_outputs = _run(baseline_core, monkeypatch)

    core = _core(**closed)
    opened = _record_opens(monkeypatch)
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        coordinator, outputs = _run(core, monkeypatch)

    assert "on_outbound_media" not in coordinator.kwargs
    assert "on_outbound_media" not in baseline_coordinator.kwargs
    # Callback objects are per-run closures, so compare the forwarded keyword *shape* only.
    assert set(coordinator.kwargs) == set(baseline_coordinator.kwargs)
    assert outputs == baseline_outputs
    assert outputs  # the scripted session really produced terminal output
    assert coordinator.submitted == baseline_coordinator.submitted == [("你好", None)]
    assert coordinator.closed == baseline_coordinator.closed == 1
    assert not caplog.records
    assert opened == []
