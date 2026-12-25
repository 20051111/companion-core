"""Offline coverage for the digest worker, the idle trigger and the /digest command."""

import inspect
import json
import logging
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app import cli_chat, context_builder, qq_bot, session_digest as digest
from app.config import load_config
from app.llm import AgyCliClient, LLMError
from app.rawlog import RawLog, RawMessage
from app.session_digest import SESSION_GAP_SECONDS, start_idle_digest

START = 1704067200  # 2024-01-01 00:00 UTC / 08:00 Shanghai
TIMEZONE = "Asia/Shanghai"


class FakeDigestClient:
    model = "fake-model"

    def __init__(self, text="用户最近在散步。", *, error=None, delay=0):
        self.calls = []
        self.text = text
        self.error = error
        self.delay = delay

    def chat(self, **kwargs):
        self.calls.append(kwargs)
        if self.delay:
            time.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return json.dumps(self.text, ensure_ascii=False)


def _config(memory_dir):
    return SimpleNamespace(paths=SimpleNamespace(memory_dir=memory_dir), timezone=TIMEZONE)


def _append_turns(raw_log, count):
    return [
        raw_log.append(role, f"{label}{turn}")
        for turn in range(1, count + 1)
        for role, label in (("user", "u"), ("assistant", "a"))
    ]


def _record(last_id, text):
    return {
        "ts": START, "text": text, "first_msg_id": last_id - 2,
        "last_msg_id": last_id, "user_turns": 3, "model": "fake-model",
    }


def _line(record):
    return json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"


@pytest.fixture
def digest_core(tmp_path, monkeypatch):
    monkeypatch.delenv("COMPANION_SESSION_DIGEST", raising=False)
    stamps = iter(range(START, START + 60 * 80, 60))
    raw_log = RawLog(tmp_path / "raw.jsonl", clock=lambda: next(stamps))
    return SimpleNamespace(raw_log=raw_log, config=_config(tmp_path / "profiles"))


@pytest.fixture
def summary_path(digest_core):
    return digest_core.config.paths.memory_dir / digest.SUMMARIES_FILENAME


@pytest.fixture
def warning_timestamps(monkeypatch):
    timestamps = {}
    monkeypatch.setattr(digest, "_last_persist_warning_ts", timestamps)
    return timestamps


@pytest.fixture
def fake_config(tmp_path, example_yaml_path):
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    backend = replace(cfg.purify_backend, command="agy", workdir=str(tmp_path / "agy"))
    return replace(
        cfg, purify_backend=backend,
        models=replace(cfg.models, fast_worker_a="gemini-test", fast_worker_a_effort="medium"),
    )


@pytest.mark.parametrize("gap,first", [(21601, 4), (21600, 4), (21599, 0)])
def test_s1_selects_last_session_at_inclusive_six_hour_gap(tmp_path, gap, first):
    stamps = iter([START + i for i in range(4)] + [START + 3 + gap + i for i in range(6)])
    raw_log = RawLog(tmp_path / "raw.jsonl", clock=lambda: next(stamps))
    messages = _append_turns(raw_log, 5)

    assert digest.select_session(raw_log.read_all()) == messages[first:]


def test_s1_selects_after_cursor_and_latest_of_multiple_gaps(tmp_path):
    stamps = iter(START + i for i in (0, 1, 21601, 21602, 43202, 43203))
    raw_log = RawLog(tmp_path / "raw.jsonl", clock=lambda: next(stamps))
    messages = _append_turns(raw_log, 3)

    assert digest.select_session(messages, last_summarized_msg_id=2) == messages[4:]
    assert digest.select_session(messages, last_summarized_msg_id=5) == messages[5:]
    assert digest.select_session(messages, last_summarized_msg_id=6) == []
    assert digest.select_session([]) == []


def test_s2_fewer_than_three_user_turns_does_not_call_or_write(digest_core, summary_path, caplog):
    _append_turns(digest_core.raw_log, 2)
    for _ in range(4):
        digest_core.raw_log.append("assistant", "extra")
    client = FakeDigestClient()

    assert digest.run_session_digest(digest_core, client=client) == "too_few_turns"
    assert client.calls == []
    assert summary_path.exists() == False
    assert caplog.records == []


@pytest.mark.parametrize("value", ["0", "false", " FALSE "])
def test_s3_disabled_does_not_read_call_or_write(digest_core, summary_path, monkeypatch, caplog, value):
    _append_turns(digest_core.raw_log, 3)
    client = FakeDigestClient()
    monkeypatch.setenv("COMPANION_SESSION_DIGEST", value)
    monkeypatch.setattr(digest_core.raw_log, "read_all", lambda: pytest.fail("raw log read with digest disabled"))

    assert digest.run_session_digest(digest_core, client=client) == "disabled"
    assert client.calls == []
    assert summary_path.exists() == False
    assert caplog.records == []


def test_config_switch_defaults_to_enabled_and_can_close_digest(digest_core, summary_path, monkeypatch):
    _append_turns(digest_core.raw_log, 3)
    client = FakeDigestClient()
    assert digest.digest_disabled_for(None) is False
    assert digest.digest_disabled_for(SimpleNamespace()) is False
    assert digest.digest_disabled_for(SimpleNamespace(session_digest=SimpleNamespace(enabled=True))) is False
    assert digest.digest_disabled_for(SimpleNamespace(session_digest=SimpleNamespace(enabled=False))) is True

    # 默认（无 session_digest 段）= 现状：正常生成。
    assert digest.run_session_digest(digest_core, client=client) == "ok"
    assert len(client.calls) == 1

    digest_core.config.session_digest = SimpleNamespace(enabled=False)
    monkeypatch.setattr(digest_core.raw_log, "read_all", lambda: pytest.fail("raw log read with digest disabled"))
    assert digest.run_session_digest(digest_core, client=client) == "disabled"
    assert len(client.calls) == 1


def test_env_switch_still_closes_digest_when_config_is_enabled(digest_core, summary_path, monkeypatch):
    _append_turns(digest_core.raw_log, 3)
    client = FakeDigestClient()
    digest_core.config.session_digest = SimpleNamespace(enabled=True)
    monkeypatch.setenv("COMPANION_SESSION_DIGEST", "false")
    monkeypatch.setattr(digest_core.raw_log, "read_all", lambda: pytest.fail("raw log read with digest disabled"))

    assert digest.digest_disabled_for(digest_core.config) is True
    assert digest.run_session_digest(digest_core, client=client) == "disabled"
    assert client.calls == []
    assert summary_path.exists() == False


def test_config_section_false_closes_digest_after_load(tmp_path, example_yaml_path, monkeypatch):
    monkeypatch.delenv("COMPANION_SESSION_DIGEST", raising=False)
    text = example_yaml_path.read_text(encoding="utf-8")
    patched, count = re.subn(r"(?m)^(session_digest:\n[ \t]*enabled:[ \t]*)true", r"\g<1>false", text)
    assert count == 1
    (tmp_path / "config.yaml").write_text(patched, encoding="utf-8")

    cfg = load_config("config.yaml", repo_root=tmp_path)
    assert cfg.session_digest.enabled is False
    assert digest.digest_disabled_for(cfg) is True
    # The environment variable keeps its own meaning and stays authoritative.
    monkeypatch.setenv("COMPANION_SESSION_DIGEST", "1")
    assert digest.digest_disabled_for(cfg) is True


def test_env_only_helper_keeps_its_no_argument_signature(monkeypatch):
    monkeypatch.delenv("COMPANION_SESSION_DIGEST", raising=False)
    assert digest._digest_disabled() is False
    monkeypatch.setenv("COMPANION_SESSION_DIGEST", "0")
    assert digest._digest_disabled() is True


def test_loaded_config_keeps_digest_enabled_by_default(fake_config):
    assert fake_config.session_digest.enabled is True
    assert digest.digest_disabled_for(fake_config) is False
    closed = replace(fake_config, session_digest=replace(fake_config.session_digest, enabled=False))
    assert digest.digest_disabled_for(closed) is True


def test_s4_success_writes_exact_record_and_prompt(digest_core, summary_path):
    session = _append_turns(digest_core.raw_log, 5)
    raw_before = digest_core.raw_log.path.read_bytes()
    client = FakeDigestClient()
    expected = {
        "ts": session[-1].ts, "text": "用户最近在散步。", "first_msg_id": 1,
        "last_msg_id": 10, "user_turns": 5, "model": "fake-model",
    }
    rendered = "\n".join(f"[01-01 08:{i:02d}] {msg.role}：{msg.text}" for i, msg in enumerate(session))
    request = {
        "system_instruction": digest.DIGEST_SYSTEM_INSTRUCTION,
        "history": [],
        "user_text": f"<conversation>\n{rendered}\n</conversation>\n\n{digest.DIGEST_USER_PROMPT}",
    }

    assert digest.run_session_digest(digest_core, client=client) == "ok"
    data = summary_path.read_bytes().decode("utf-8")
    assert data == _line(expected)
    (line,) = data.splitlines()
    record = json.loads(line)
    assert record == expected
    assert list(record) == ["ts", "text", "first_msg_id", "last_msg_id", "user_turns", "model"]
    assert client.calls == [request]
    assert digest_core.raw_log.path.read_bytes() == raw_before

    assert digest.run_session_digest(digest_core, client=client) == "too_few_turns"
    assert client.calls == [request]
    assert summary_path.read_bytes().decode("utf-8") == data


def test_s5_four_sessions_keep_only_the_newest_three(digest_core, summary_path):
    client = FakeDigestClient()
    for _ in range(4):
        _append_turns(digest_core.raw_log, 3)
        assert digest.run_session_digest(digest_core, client=client) == "ok"

    lines = summary_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert [json.loads(line)["last_msg_id"] for line in lines] == [12, 18, 24]
    assert len(client.calls) == 4


@pytest.mark.parametrize("error", [LLMError("boom"), RuntimeError("boom")])
def test_s6_model_errors_do_not_write(digest_core, summary_path, caplog, error):
    _append_turns(digest_core.raw_log, 3)
    client = FakeDigestClient(error=error)

    assert digest.run_session_digest(digest_core, client=client) == "error:api_error"
    assert len(client.calls) == 1
    assert summary_path.exists() == False
    assert caplog.record_tuples == [(digest.__name__, logging.WARNING, "生成近况摘要失败")]
    assert caplog.records[0].exc_info[1] == error


@pytest.mark.parametrize(("error", "code"), [
    (LLMError("authentication required", kind="not_found"), "error:not_found"),
    (LLMError("authentication required"), "auth"),
    (LLMError("You have exhausted your quota on this model."), "quota"),
    (LLMError("user location is not supported"), "error:region"),
    (RuntimeError("authentication required"), "error:auth"),
])
def test_failure_code_prefers_llm_kind_and_reuses_agy_classifier(
    digest_core, summary_path, caplog, warning_timestamps, error, code,
):
    _append_turns(digest_core.raw_log, 3)

    assert digest.run_session_digest(digest_core, client=FakeDigestClient(error=error)) == code
    assert not summary_path.exists()
    (warning,) = caplog.records
    if code.startswith("error:"):
        assert warning.getMessage() == "生成近况摘要失败"
        assert warning.exc_info[1] is error
        assert warning_timestamps == {}
    else:
        assert warning.getMessage() == f"生成近况摘要失败：agy {code}"
        assert warning.exc_info is None
        assert warning_timestamps.keys() == {code}


def test_run_does_not_raise_for_unexpected_raw_log_failure(digest_core, monkeypatch, caplog):
    error = OSError("simulated read failure")

    def fail_read():
        raise error

    monkeypatch.setattr(digest_core.raw_log, "read_all", fail_read)
    monkeypatch.setattr(digest, "_agy_failure_kind", lambda text: "")
    client = FakeDigestClient()

    assert digest.run_session_digest(digest_core, client=client) == "error:OSError"
    assert client.calls == []
    assert caplog.record_tuples == [(digest.__name__, logging.WARNING, "生成近况摘要失败")]
    assert caplog.records[0].exc_info[1] is error


def test_s6_timeout_returns_without_waiting_for_model(digest_core, summary_path, monkeypatch, caplog):
    _append_turns(digest_core.raw_log, 3)
    client = FakeDigestClient(delay=5)
    monkeypatch.setattr(digest, "DIGEST_TIMEOUT_SECONDS", 0.3)

    started = time.monotonic()
    assert digest.run_session_digest(digest_core, client=client) == "error:api_error"
    assert (0.25 <= time.monotonic() - started < 1.5) == True
    assert len(client.calls) == 1
    assert summary_path.exists() == False
    assert caplog.record_tuples == [(digest.__name__, logging.WARNING, "生成近况摘要失败")]
    assert type(caplog.records[0].exc_info[1]) == TimeoutError


def test_s7_bad_rows_are_skipped_and_removed_on_success(digest_core, summary_path, caplog):
    _append_turns(digest_core.raw_log, 6)
    first, second = _record(3, "第一段"), _record(6, "第二段")
    bad_number = _line({**second, "last_msg_id": True}).encode("utf-8")
    summary_path.parent.mkdir()
    summary_path.write_bytes(
        _line(first).encode("utf-8") + b'not json\n{"ts": 1}\n[]\n\xff\n' + bad_number
        + b"[" * 2048 + b"]" * 2048 + b"\n" + _line(second).encode("utf-8")
    )

    assert digest.load_summaries(summary_path) == [first, second]
    assert caplog.record_tuples == [
        (digest.__name__, logging.WARNING, f"跳过无效近况摘要：{summary_path} 第 {number} 行")
        for number in range(2, 8)
    ]
    client = FakeDigestClient("第三段")
    assert digest.run_session_digest(digest_core, client=client) == "ok"
    third = {**_record(12, "第三段"), "ts": START + 11 * 60, "first_msg_id": 7}
    assert summary_path.read_bytes().decode("utf-8") == _line(first) + _line(second) + _line(third)


def test_load_summaries_matches_context_builder_validation(tmp_path):
    path = tmp_path / digest.SUMMARIES_FILENAME
    first = _record(3, "第一段")
    second = {**_record(6, "第二段"), "model": ""}
    invalid = [
        {**first, "ts": -5},
        {**first, "ts": 0},
        {**first, "first_msg_id": 0},
        {**first, "last_msg_id": 0},
        {**first, "user_turns": -1},
        {**first, "ts": True},
        {key: value for key, value in first.items() if key != "model"},
        {**first, "extra": "unexpected"},
        {**first, "text": 42},
        {**first, "model": None},
    ]
    path.write_text("".join(map(_line, (first, *invalid, second))), encoding="utf-8")

    assert digest.load_summaries(path) == context_builder.load_session_summaries(path) == [first, second]


def test_run_resets_cursor_beyond_raw_log(digest_core, summary_path, caplog):
    session = _append_turns(digest_core.raw_log, 3)
    external_summary = _record(9999, "外部摘要")
    summary_path.parent.mkdir()
    summary_path.write_text(_line(external_summary), encoding="utf-8")
    client = FakeDigestClient("新摘要")

    assert digest.run_session_digest(digest_core, client=client) == "ok"
    assert len(client.calls) == 1
    assert digest.load_summaries(summary_path) == [
        external_summary,
        {**_record(6, "新摘要"), "ts": session[-1].ts, "first_msg_id": session[0].msg_id},
    ]
    assert caplog.record_tuples == [
        (digest.__name__, logging.WARNING, "近况摘要游标 9999 超过日志最大 msg_id 6，已重置"),
    ]


@pytest.mark.parametrize("size", [230, 231, 300])
def test_s8_output_length_boundary(digest_core, summary_path, caplog, size):
    _append_turns(digest_core.raw_log, 3)
    raw_cleaned = "摘要正文" * 75
    raw_cleaned = raw_cleaned[:size]
    client = FakeDigestClient(f"  <x>{raw_cleaned}</x>\n")

    assert digest.run_session_digest(digest_core, client=client) == "ok"
    (record,) = digest.load_summaries(summary_path)
    assert len(record["text"]) == 230
    assert record["text"] == raw_cleaned[:230]
    expected = [(digest.__name__, logging.WARNING, "近况摘要超出 230 字，已截断")] if size > 230 else []
    assert caplog.record_tuples == expected


@pytest.mark.parametrize("text", ["", "   \n  ", "<x></x>"])
def test_s9_empty_output_is_discarded(digest_core, summary_path, caplog, text):
    _append_turns(digest_core.raw_log, 3)
    client = FakeDigestClient(text)

    assert digest.run_session_digest(digest_core, client=client) == "error:empty_digest"
    assert summary_path.exists() == False
    assert caplog.record_tuples == [(digest.__name__, logging.WARNING, "近况摘要为空，判废")]


def test_s10_input_roles_timezone_whitespace_and_media(tmp_path):
    stamps = iter([START, START + 60])
    raw_log = RawLog(tmp_path / "raw.jsonl", clock=lambda: next(stamps))
    raw_log.append("user", " a|||b\r\n \t c ", media_refs=["local.png"])
    raw_log.append("assistant", "回\t答\r再\n见")
    when = [datetime.fromtimestamp(ts, ZoneInfo(TIMEZONE)).strftime("%m-%d %H:%M") for ts in (START, START + 60)]

    assert digest.render_digest_input(raw_log.read_all(), timezone_name=TIMEZONE) == (
        f"[{when[0]}] user：a b c\n[{when[1]}] assistant：回 答 再 见"
    )
    assert digest.render_digest_input([], timezone_name=TIMEZONE) == ""


def test_s10_input_keeps_only_last_sixty_messages():
    messages = [RawMessage(i, START, "user", str(i), ()) for i in range(1, 71)]

    assert digest.render_digest_input(messages, timezone_name=TIMEZONE).splitlines() == [
        f"[01-01 08:00] user：{i}" for i in range(11, 71)
    ]


def test_s10_input_drops_earliest_whole_lines_to_meet_budget():
    messages = [RawMessage(i, START, "user", str(i) * 5000, ()) for i in range(1, 4)]

    rendered = digest.render_digest_input(messages, timezone_name=TIMEZONE)
    assert rendered == f"[01-01 08:00] user：{'2' * 5000}\n[01-01 08:00] user：{'3' * 5000}"
    assert (len(rendered) <= 12000) == True


def test_s10_input_retains_truncated_newest_line_if_alone_over_budget():
    messages = [RawMessage(1, START, "user", "first", ()), RawMessage(2, START, "assistant", "长" * 13000, ())]
    line = f"[01-01 08:00] assistant：{'长' * 13000}"

    assert digest.render_digest_input(messages, timezone_name=TIMEZONE) == line[:12000]
    assert digest.render_digest_input(messages[1:], timezone_name=TIMEZONE) == line[:12000]


@pytest.mark.parametrize("section,field", [
    ("models", "fast_worker_a"), ("models", "fast_worker_a_effort"),
    ("purify_backend", "command"), ("purify_backend", "workdir"),
])
def test_s11_client_config_failure_disables_worker(digest_core, summary_path, fake_config, caplog, section, field):
    _append_turns(digest_core.raw_log, 3)
    cfg = replace(fake_config, paths=replace(fake_config.paths, memory_dir=summary_path.parent))
    digest_core.config = replace(cfg, **{section: replace(getattr(cfg, section), **{field: ""})})

    assert digest.run_session_digest(digest_core) == "client_unavailable"
    assert summary_path.exists() == False
    assert caplog.record_tuples == [(digest.__name__, logging.WARNING, "近况摘要功能已降级关闭：客户端构造失败")]


def test_build_digest_client_uses_loaded_config(fake_config):
    from app.async_worker import RedlineGuardClient

    client = digest.build_digest_client(fake_config)

    assert isinstance(client, RedlineGuardClient)
    inner = client._client
    assert isinstance(inner, AgyCliClient)
    assert client.model == fake_config.models.fast_worker_a
    assert inner._result_key == "digest"
    assert inner._json_schema == digest.DIGEST_JSON_SCHEMA
    assert inner._tail == digest.DIGEST_AGY_TAIL
    assert inner._effort == fake_config.models.fast_worker_a_effort
    assert inner._timeout_seconds == fake_config.purify_backend.timeout_seconds


@pytest.mark.parametrize("raw,expected", [("a<b>c</b>", "ac"), (" \t a\r\n|||\t  b  ", "a b"), ("  x  ", "x")])
def test_clean_digest_text(raw, expected):
    assert digest.clean_digest_text(raw) == expected


def test_format_digest_uses_record_timestamps():
    assert digest.format_digest([], TIMEZONE) == "（还没有近况摘要）"
    records = [_record(3, "甲"), {**_record(6, "乙"), "ts": START + 16 * 3600}]
    assert digest.format_digest(records, TIMEZONE) == "- [2024-01-01 08:00] 甲\n- [2024-01-02 00:00] 乙"


def test_format_digest_renders_only_last_three():
    records = [_record(3 * i, f"第 {i} 条") for i in range(1, 6)]

    assert digest.format_digest(records, TIMEZONE) == "\n".join(
        f"- [2024-01-01 08:00] 第 {i} 条" for i in range(3, 6)
    )


def test_run_session_digest_signature():
    params = inspect.signature(digest.run_session_digest).parameters

    assert params.keys() == {"core", "client", "raw_log", "memory_dir"}
    assert all(params[name].kind is inspect.Parameter.KEYWORD_ONLY for name in ("client", "raw_log", "memory_dir"))


def test_run_is_silent_when_core_has_no_raw_log(caplog):
    assert digest.run_session_digest(SimpleNamespace()) == "disabled"
    assert caplog.records == []


def test_run_uses_explicit_raw_log_and_memory_dir(digest_core, tmp_path):
    _append_turns(digest_core.raw_log, 3)
    core = SimpleNamespace(config=SimpleNamespace(timezone=TIMEZONE))
    memory_dir = tmp_path / "override"
    client = SimpleNamespace(chat=FakeDigestClient("摘要").chat)

    assert digest.run_session_digest(core, client=client, raw_log=digest_core.raw_log, memory_dir=memory_dir) == "ok"
    assert digest.load_summaries(memory_dir / digest.SUMMARIES_FILENAME) == [
        {**_record(6, "摘要"), "ts": START + 5 * 60, "first_msg_id": 1, "model": ""}
    ]


def test_append_rereads_disk_after_model_returns(digest_core, summary_path):
    _append_turns(digest_core.raw_log, 3)
    intervening = _record(3, "并发写入")

    def chat(**kwargs):
        assert digest.append_summary(summary_path, intervening) is None
        return json.dumps("新摘要", ensure_ascii=False)

    client = SimpleNamespace(chat=chat, model="fake-model")
    assert digest.run_session_digest(digest_core, client=client) == "ok"
    assert digest.load_summaries(summary_path) == [
        intervening, {**_record(6, "新摘要"), "ts": START + 5 * 60, "first_msg_id": 1},
    ]


def test_failed_replace_preserves_original_and_cleans_temp_file(digest_core, summary_path, monkeypatch, caplog):
    _append_turns(digest_core.raw_log, 6)
    previous = {**_record(6, "原摘要"), "first_msg_id": 1}
    digest.append_summary(summary_path, previous)
    temporary_paths = []

    def fail_replace(source, target):
        assert source.parent == target.parent == summary_path.parent
        assert source.exists() == True
        temporary_paths.append(source)
        raise OSError("simulated replacement error")

    monkeypatch.setattr(digest.os, "replace", fail_replace)
    assert digest.run_session_digest(digest_core, client=FakeDigestClient()) == "error:write_failed"
    assert digest.append_summary(summary_path, _record(12, "另一次失败")) is None
    assert summary_path.read_bytes().decode("utf-8") == _line(previous)
    assert [path.exists() for path in temporary_paths] == [False, False]
    assert list(summary_path.parent.iterdir()) == [summary_path]
    assert caplog.record_tuples == [(digest.__name__, logging.WARNING, f"写入近况摘要失败：{summary_path}")] * 2


def test_digest_command_displays_last_three_and_rejects_bad_argument(digest_core, summary_path, monkeypatch):
    monkeypatch.setattr(cli_chat, "run_session_digest", lambda core: pytest.fail("generation without 'now'"))
    assert cli_chat.digest_command(digest_core, "") == "（还没有近况摘要）"
    assert cli_chat.digest_command(digest_core, "what") == "用法：/digest [now]"
    summary_path.parent.mkdir()
    summary_path.write_text("".join(_line(_record(i * 3, f"第 {i} 条")) for i in range(1, 5)), encoding="utf-8")

    assert cli_chat.digest_command(digest_core, " ") == "\n".join(
        f"- [2024-01-01 08:00] 第 {i} 条" for i in range(2, 5)
    )


def test_digest_command_formats_four_loaded_summaries(digest_core, monkeypatch):
    records = [_record(3 * i, f"第 {i} 条") for i in range(1, 5)]

    def render(summaries, timezone_name):
        assert summaries == records
        return digest.format_digest(summaries, timezone_name)

    monkeypatch.setattr(cli_chat, "load_summaries", lambda _: records)
    monkeypatch.setattr(cli_chat, "format_digest", render)

    assert cli_chat.digest_command(digest_core, "") == "\n".join(
        f"- [2024-01-01 08:00] 第 {i} 条" for i in range(2, 5)
    )


@pytest.mark.parametrize("code,head", [
    ("ok", "已生成近况摘要：\n"),
    ("too_few_turns", "近况摘要未生成：user 消息不足 3 条\n"),
    ("disabled", "近况摘要未生成：开关关闭\n"),
    ("client_unavailable", "近况摘要未生成：客户端不可用\n"),
    ("error:api_error", "近况摘要未生成：生成失败（api_error）\n"),
    ("unexpected", "近况摘要未生成：生成失败（unexpected）\n"),
    (None, "近况摘要未生成：生成失败（None）\n"),
])
def test_digest_command_now_generates_before_display(digest_core, summary_path, monkeypatch, code, head):
    calls = []
    digest.append_summary(summary_path, _record(3, "既有摘要"))

    def generate(core):
        calls.append(core)
        if code == "ok":
            digest.append_summary(summary_path, _record(6, "新摘要"))
        return code

    monkeypatch.setattr(cli_chat, "run_session_digest", generate)
    expected = head + "- [2024-01-01 08:00] 既有摘要"
    if code == "ok":
        expected += "\n- [2024-01-01 08:00] 新摘要"

    assert cli_chat.digest_command(digest_core, " NOW ") == expected
    assert calls == [digest_core]


@pytest.mark.parametrize(("code", "head"), [
    ("quota", "近况摘要未生成：agy 配额耗尽"),
    ("auth", "近况摘要未生成：agy 认证失效，请重新登录"),
])
def test_digest_now_explains_persistent_agy_failure(
    digest_core, summary_path, monkeypatch, caplog, warning_timestamps, code, head,
):
    _append_turns(digest_core.raw_log, 3)
    client = FakeDigestClient(error=LLMError("fake agy error", kind=code))
    monkeypatch.setattr(digest, "build_digest_client", lambda config: client)

    result = cli_chat.digest_command(digest_core, "now")
    assert result.splitlines() == [head, "（还没有近况摘要）"]
    assert "user 消息不足 3 条 / 开关关闭 / 生成失败" not in result
    assert len(client.calls) == 1
    assert not summary_path.exists()
    assert caplog.record_tuples == [(digest.__name__, logging.WARNING, f"生成近况摘要失败：agy {code}")]
    assert caplog.records[0].exc_info is None
    assert warning_timestamps.keys() == {code}


@contextmanager
def _recording_store(calls):
    calls.append("enter store")
    try:
        yield
    finally:
        calls.append("exit store")


def test_digest_source_guards(repo_root):
    assert ("digest" in (repo_root / "app" / "commands.py").read_text(encoding="utf-8")) == False
    assert ("print(" in (repo_root / "app" / "qq_bot.py").read_text(encoding="utf-8")) == False
    assert cli_chat.digest_command.__qualname__ == "digest_command"
    assert ('"/digest"' in inspect.getsource(cli_chat.run_repl)) == True


def test_digest_accepts_json_string_payload(digest_core, summary_path):
    _append_turns(digest_core.raw_log, 3)
    client = SimpleNamespace(chat=lambda **kwargs: '"摘要"')

    assert digest.run_session_digest(digest_core, client=client) == "ok"
    (record,) = digest.load_summaries(summary_path)
    assert record["text"] == "摘要"


def test_digest_rejects_list_payload(digest_core, summary_path, caplog):
    _append_turns(digest_core.raw_log, 3)
    client = SimpleNamespace(chat=lambda **kwargs: "[]")

    assert digest.run_session_digest(digest_core, client=client) == "error:api_error"
    assert not summary_path.exists()
    assert any(record.levelno == logging.WARNING and record.name == digest.__name__ for record in caplog.records)


def test_digest_module_has_no_openai_compat_reference():
    assert "OpenAICompatClient" not in inspect.getsource(digest)
    assert "fast_worker_b" not in inspect.getsource(digest.build_digest_client)


# ---- I1 ----
def test_idle_digest_skips_while_busy(digest_core, summary_path):
    _append_turns(digest_core.raw_log, 3)
    client = FakeDigestClient("摘要")
    stop = start_idle_digest(
        digest_core, is_busy=lambda: True, clock=lambda: START + 10 * 3600, poll_seconds=0.01, client=client,
    )
    time.sleep(0.1)
    stop.set()
    assert client.calls == []
    assert summary_path.exists() is False


# ---- I2 ----
def test_idle_digest_skips_before_six_hours_then_fires(digest_core, summary_path):
    _append_turns(digest_core.raw_log, 3)
    last_ts = digest_core.raw_log.read_all()[-1].ts
    threshold = last_ts + SESSION_GAP_SECONDS
    now_value = [threshold - 60]
    client = FakeDigestClient("摘要")
    stop = start_idle_digest(digest_core, clock=lambda: now_value[0], poll_seconds=0.01, client=client)
    time.sleep(0.05)
    assert client.calls == []
    now_value[0] = threshold + 60
    time.sleep(0.1)
    stop.set()
    assert len(client.calls) == 1
    assert len(digest.load_summaries(summary_path)) == 1


# ---- I3 ----
def test_idle_digest_does_not_repeat_without_new_messages(digest_core, summary_path):
    _append_turns(digest_core.raw_log, 3)
    last_ts = digest_core.raw_log.read_all()[-1].ts
    client = FakeDigestClient("摘要")
    stop = start_idle_digest(
        digest_core, clock=lambda: last_ts + SESSION_GAP_SECONDS + 60, poll_seconds=0.01, client=client,
    )
    time.sleep(0.3)
    stop.set()
    assert len(client.calls) == 1
    assert len(digest.load_summaries(summary_path)) == 1


# ---- I4 ----
def test_idle_digest_survives_exception(digest_core, summary_path, caplog):
    _append_turns(digest_core.raw_log, 3)
    last_ts = digest_core.raw_log.read_all()[-1].ts
    client = FakeDigestClient(error=RuntimeError("boom"))
    stop = start_idle_digest(
        digest_core, clock=lambda: last_ts + SESSION_GAP_SECONDS + 60, poll_seconds=0.01, client=client,
    )
    time.sleep(0.05)
    client.error = None
    time.sleep(0.1)
    stop.set()
    assert len(digest.load_summaries(summary_path)) == 1
    assert (digest.__name__, logging.WARNING, "生成近况摘要失败") in caplog.record_tuples


def test_idle_digest_limits_auth_warning_across_twenty_polls(
    digest_core, summary_path, monkeypatch, caplog, warning_timestamps,
):
    messages = _append_turns(digest_core.raw_log, 3)
    now_ts = [messages[-1].ts + SESSION_GAP_SECONDS]
    monkeypatch.setattr(digest, "time", SimpleNamespace(time=lambda: now_ts[0]))
    client = FakeDigestClient(error=LLMError("fake auth failure", kind="auth"))
    first_batch_done = threading.Event()
    resume = threading.Event()
    next_round_done = threading.Event()
    idle_thread = None

    def is_busy():
        nonlocal idle_thread
        idle_thread = threading.current_thread()
        if len(client.calls) == 20:
            first_batch_done.set()
            return not resume.wait(5)
        if len(client.calls) == 21:
            next_round_done.set()
            return True
        return False

    stop = start_idle_digest(
        digest_core, is_busy=is_busy, clock=lambda: now_ts[0], poll_seconds=0.001, client=client,
    )
    warning = (digest.__name__, logging.WARNING, "生成近况摘要失败：agy auth")
    try:
        assert first_batch_done.wait(5)
        assert len(client.calls) == 20
        assert caplog.record_tuples == [warning]
        assert caplog.records[0].exc_info is None
        assert "Traceback" not in caplog.text
        assert warning_timestamps == {"auth": now_ts[0]}

        now_ts[0] += 600
        resume.set()
        assert next_round_done.wait(5)
        assert len(client.calls) == 21
        assert caplog.record_tuples == [warning, warning]
        assert all(record.exc_info is None for record in caplog.records)
        assert "Traceback" not in caplog.text
        assert warning_timestamps == {"auth": now_ts[0]}
        assert not summary_path.exists()
    finally:
        stop.set()
        resume.set()
        if idle_thread is not None:
            idle_thread.join(5)


def test_persistent_warning_tracks_codes_independently_and_extracts_only_reset_hint(caplog, warning_timestamps):
    quota = LLMError("failed; stderr: 19:55 No quota. Resets at 2026-12-11T20:00:00+08:00\ninternal details")
    auth = LLMError("failed; stderr: retry after\n  10 minutes\ninternal details")
    digest._warn_persistent_failure("error:region", quota, now_ts=0)
    digest._warn_persistent_failure("quota", quota, now_ts=0)
    digest._warn_persistent_failure("quota", quota, now_ts=599)
    digest._warn_persistent_failure("auth", auth, now_ts=599)
    digest._warn_persistent_failure("quota", quota, now_ts=600)

    quota_warning = (digest.__name__, logging.WARNING, "生成近况摘要失败：agy quota；Resets at 2026-12-11T20:00:00+08:00")
    assert caplog.record_tuples == [
        quota_warning, (digest.__name__, logging.WARNING, "生成近况摘要失败：agy auth；retry after 10 minutes"),
        quota_warning,
    ]
    assert all(record.exc_info is None for record in caplog.records)
    assert warning_timestamps == {"quota": 600, "auth": 599}


def test_reset_hint_extraction_failure_does_not_break_throttling(caplog, warning_timestamps):
    class UnprintableError(LLMError):
        def __str__(self):
            raise ValueError("could not render error")

    error = UnprintableError("bad stderr")
    digest._warn_persistent_failure("auth", error, now_ts=0)
    digest._warn_persistent_failure("auth", error, now_ts=1)

    assert caplog.record_tuples == [(digest.__name__, logging.WARNING, "生成近况摘要失败：agy auth")]
    assert warning_timestamps == {"auth": 0}


def test_idle_digest_stops_when_run_returns_disabled(digest_core, summary_path, monkeypatch, caplog):
    messages = _append_turns(digest_core.raw_log, 3)
    polled = threading.Event()
    idle_thread = None
    clock_calls = []
    client = FakeDigestClient()

    def disable_on_first_eligible_poll():
        nonlocal idle_thread
        idle_thread = threading.current_thread()
        clock_calls.append(1)
        monkeypatch.setenv("COMPANION_SESSION_DIGEST", "false")
        polled.set()
        return messages[-1].ts + SESSION_GAP_SECONDS

    stop = start_idle_digest(digest_core, clock=disable_on_first_eligible_poll, poll_seconds=0.01, client=client)
    try:
        assert polled.wait(5)
        idle_thread.join(2)
        assert not idle_thread.is_alive()
        assert not stop.is_set()
        assert clock_calls == [1]
        assert client.calls == []
        assert not summary_path.exists()
        assert caplog.records == []
    finally:
        stop.set()
        if idle_thread is not None:
            idle_thread.join(5)


# ---- I5 ----
def test_idle_digest_stop_event_halts_loop(digest_core):
    entered = threading.Event()
    release = threading.Event()
    calls = []
    worker = None

    def is_busy():
        nonlocal worker
        worker = threading.current_thread()
        calls.append(1)
        entered.set()
        release.wait(5)  # 回调受控暂停：此刻主线程读取计数并置 stop，无轮询竞态
        return True

    stop = start_idle_digest(digest_core, is_busy=is_busy, clock=lambda: START, poll_seconds=0.01)
    try:
        assert entered.wait(5)
        assert worker is not None
        polled = len(calls)
        assert polled > 0
        stop.set()
        release.set()
        worker.join(5)
        assert not worker.is_alive()
        assert len(calls) == polled
    finally:
        stop.set()
        release.set()
        if worker is not None:
            worker.join(5)


# ---- I6（CLI：main() 不传 is_busy，stub 签名不能带 is_busy） ----
def test_cli_main_starts_and_stops_idle_digest_without_exit_digest(tmp_path, monkeypatch, capsys):
    calls = []
    config = _config(tmp_path)
    config.logging = object()
    core = SimpleNamespace(
        store=_recording_store(calls), config=config, raw_log=RawLog(tmp_path / "raw.jsonl"), pager=object(),
    )

    def repl(actual_core, **kwargs):
        assert actual_core == core
        calls.append("repl")

    def fake_start(actual_core):
        assert actual_core == core
        return SimpleNamespace(set=lambda: calls.append("stop digest"))

    monkeypatch.setattr(cli_chat, "build_core", lambda: core)
    monkeypatch.setattr(cli_chat, "_configure_logging", lambda cfg: None)
    monkeypatch.setattr(cli_chat, "set_interactive", lambda flag: None)
    monkeypatch.setattr(cli_chat, "_start_purify_drain_timer", lambda _: SimpleNamespace(set=lambda: calls.append("stop timer")))
    monkeypatch.setattr(cli_chat, "build_snapshot_service", lambda *_: None)
    monkeypatch.setattr(cli_chat, "find_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli_chat, "run_repl", repl)
    monkeypatch.setattr(cli_chat, "start_idle_digest", fake_start)
    monkeypatch.setattr(cli_chat, "run_session_digest", lambda core, **kw: pytest.fail("exit must not digest"))

    assert cli_chat.main() == 0
    assert calls == ["enter store", "repl", "stop timer", "stop digest", "exit store"]
    assert capsys.readouterr() == ("", "")


# ---- I7（QQ：main() 传 is_busy；用具名 stub，不要用 lambda + or） ----
def test_qq_main_starts_and_stops_idle_digest_without_exit_digest(tmp_path, monkeypatch, capsys):
    calls = []
    config = _config(tmp_path)
    config.logging = object()
    config.qq = SimpleNamespace(enabled=True)
    core = SimpleNamespace(store=_recording_store(calls), config=config, raw_log=RawLog(tmp_path / "raw.jsonl"))
    seen = []

    class FakeGateway:
        coordinator = SimpleNamespace(is_busy=lambda: False)

        def __init__(self, actual_core, actual_config):
            assert (actual_core, actual_config) == (core, config)

        def run(self):
            calls.append("run")
            return 7

    def fake_start(actual_core, *, is_busy=None):
        assert actual_core == core
        seen.append(is_busy)
        return SimpleNamespace(set=lambda: calls.append("stop digest"))

    monkeypatch.setattr(qq_bot, "load_config", lambda _: config)
    monkeypatch.setattr(qq_bot, "build_core", lambda: core)
    monkeypatch.setattr(qq_bot, "_configure_logging", lambda _: None)
    monkeypatch.setattr(qq_bot, "QQGateway", FakeGateway)
    monkeypatch.setattr(qq_bot, "start_idle_digest", fake_start)

    assert qq_bot.main() == 7
    assert calls == ["enter store", "run", "stop digest", "exit store"]
    assert capsys.readouterr() == ("", "")
    assert callable(seen[0])
    assert seen[0] is FakeGateway.coordinator.is_busy
    assert not hasattr(qq_bot, "run_session_digest")


# ---- I8 ----
def test_no_exit_trigger_source_guards():
    assert "signal" not in inspect.getsource(qq_bot)
    assert "run_session_digest" not in inspect.getsource(qq_bot.main)
    assert "run_session_digest" not in inspect.getsource(cli_chat.main)
    assert "正在生成近况摘要" not in inspect.getsource(cli_chat)
    assert "start_idle_digest" in inspect.getsource(cli_chat.main)
