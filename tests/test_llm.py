import ast
import inspect
import json
import logging
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import ConfigError, load_config
from app.llm import (
    AgyCliClient, ChatClient, FakeClient, GeminiClient, LLMError, NON_RETRYABLE_KINDS, OpenAICompatClient,
    background_openai_kwargs,
)
from app.prompts import PURIFY_AGY_TAIL, PURIFY_INSTRUCTION, PURIFY_JSON_SCHEMA


@pytest.fixture
def fake_config(tmp_path, example_yaml_path):
    target = tmp_path / "config.yaml"
    target.write_bytes(example_yaml_path.read_bytes())
    cfg = load_config("config.yaml", repo_root=tmp_path)
    return replace(
        cfg,
        models=replace(
            cfg.models,
            main_chat="test-model-main",
            fast_worker_a="test-model-a",
            fast_worker_b="test-model-b",
        ),
        api_keys=replace(cfg.api_keys, gemini="test-key-gemini", glm="test-key-glm", minimax="test-key-minimax"),
    )


class _RecordingSDK:
    def __init__(self, *, text="ok", content="ok", error=None):
        self.models = SimpleNamespace(generate_content=self._generate)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))
        self.text = text
        self.content = content
        self.error = error
        self.model = self.contents = self.config = None
        self.messages = self.reasoning_effort = self.extra_body = None

    def _generate(self, *, model, contents, config):
        if self.error:
            raise self.error
        self.model, self.contents, self.config = model, contents, config
        return SimpleNamespace(text=self.text)

    def _create(self, *, model, messages, reasoning_effort, extra_body):
        if self.error:
            raise self.error
        self.model, self.messages = model, messages
        self.reasoning_effort, self.extra_body = reasoning_effort, extra_body
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self.content))])


def _call_args():
    return dict(system_instruction="S", history=[{"role": "user", "text": "a"}], user_text="c")


def test_chatclient_protocol_shape():
    for cls in (GeminiClient, OpenAICompatClient, AgyCliClient, FakeClient):
        signature = inspect.signature(cls.chat)
        params = list(signature.parameters.values())
        assert [param.name for param in params] == ["self", "system_instruction", "history", "user_text"]
        assert all(param.kind is inspect.Parameter.KEYWORD_ONLY for param in params[1:])
        assert signature.return_annotation is str or signature.return_annotation == "str"
    assert isinstance(FakeClient(["x"]), ChatClient)


def test_gemini_explicitly_disables_thinking(fake_config):
    from google.genai import types as gt

    sdk = _RecordingSDK()
    client = GeminiClient(api_key=fake_config.api_keys.gemini, model=fake_config.models.main_chat, client_factory=lambda **kw: sdk)
    assert client.chat(system_instruction="S", history=[{"role": "user", "text": "a"}, {"role": "assistant", "text": "b"}], user_text="c") == "ok"
    dumped = sdk.config.model_dump(exclude_none=True)
    assert dumped["thinking_config"]["thinking_budget"] == 0
    assert dumped["thinking_config"]["include_thoughts"] is False
    assert sdk.config.system_instruction == "S"
    assert len(sdk.contents) == 3
    assert all(isinstance(c, gt.Content) for c in sdk.contents)
    assert [c.role for c in sdk.contents] == ["user", "model", "user"]
    assert [c.parts[0].text for c in sdk.contents] == ["a", "b", "c"]
    assert sdk.model == fake_config.models.main_chat


def test_gemini_contents_pass_real_sdk_validation(fake_config):
    from google.genai import types as gt

    sdk = _RecordingSDK()
    client = GeminiClient(api_key=fake_config.api_keys.gemini, model=fake_config.models.main_chat, client_factory=lambda **kw: sdk)
    client.chat(system_instruction="S", history=[{"role": "user", "text": "a"}, {"role": "assistant", "text": "b"}], user_text="c")
    for c in sdk.contents:
        gt.Content.model_validate(c.model_dump(exclude_none=True))


@pytest.mark.parametrize("base_url", ["https://example.invalid/v1", ""])
def test_openai_compat_explicitly_disables_thinking(fake_config, base_url):
    sdk = _RecordingSDK()
    captured = {}

    def factory(**kwargs):
        captured.update(kwargs)
        return sdk

    client = OpenAICompatClient(api_key=fake_config.api_keys.glm, model=fake_config.models.fast_worker_a, base_url=base_url, client_factory=factory)
    assert client.chat(**_call_args()) == "ok"
    assert sdk.reasoning_effort == "none"
    assert sdk.extra_body == {"thinking": {"type": "disabled"}}
    assert sdk.messages[0] == {"role": "system", "content": "S"}
    assert sdk.model == fake_config.models.fast_worker_a
    if base_url:
        assert captured.get("base_url") == base_url
    else:
        assert "base_url" not in captured


def test_openai_compat_can_omit_thinking_kwargs(fake_config):
    sdk = _RecordingSDK()
    captured = {}

    def create(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])

    sdk.chat.completions.create = create
    client = OpenAICompatClient(
        api_key=fake_config.api_keys.glm, model=fake_config.models.fast_worker_a,
        disable_thinking_kwargs=False, client_factory=lambda **kw: sdk,
    )
    assert client.chat(**_call_args()) == "ok"
    assert "reasoning_effort" not in captured
    assert "extra_body" not in captured
    assert captured["model"] == fake_config.models.fast_worker_a
    assert captured["messages"][-1] == {"role": "user", "content": "c"}


def test_fake_client_semantics():
    client = FakeClient(["r1", "r2"])
    assert client.chat(**_call_args()) == "r1"
    assert client.chat(**_call_args()) == "r2"
    assert client.calls == 2 and len(client.call_log) == 2
    with pytest.raises(LLMError, match="^fake responses exhausted$"):
        client.chat(**_call_args())
    assert client.calls == 3 and len(client.call_log) == 2
    assert client.call_log[0][2] == "c"
    same = FakeClient(["same", "same"])
    assert same.chat(**_call_args()) == same.chat(**_call_args())
    with pytest.raises(ValueError):
        FakeClient([])


@pytest.mark.parametrize("factory", [GeminiClient, OpenAICompatClient])
def test_empty_api_key_rejected_at_construction(factory):
    called = False

    def forbidden(**kwargs):
        nonlocal called
        called = True
        pytest.fail("factory must not be called")

    with pytest.raises(ConfigError, match="empty"):
        factory(api_key="", model="m", client_factory=forbidden)
    assert not called


def test_fake_client_zero_network():
    assert FakeClient(["ok"]).chat(**_call_args()) == "ok"


def test_no_model_name_literals():
    source = Path(__file__).parents[1] / "app" / "llm.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    values = [node.value.lower() for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]
    banned = ("bge-m3", "baai", "gemini-", "glm-", "minimax", "cl100k", "hydrogen", "gpt-", "claude", "o1", "text-embedding")
    assert not any(fragment in value for value in values for fragment in banned)


def test_no_print_no_third_party_logging():
    source = (Path(__file__).parents[1] / "app" / "llm.py").read_text(encoding="utf-8").lower()
    assert "print(" not in source
    assert not any(item in source for item in ("loguru", "structlog", "logbook", "basicconfig"))


@pytest.mark.parametrize("client_type", ["gemini", "openai"])
def test_wraps_sdk_exceptions(fake_config, client_type):
    sdk = _RecordingSDK(error=RuntimeError("boom"))
    if client_type == "gemini":
        client = GeminiClient(api_key="k", model=fake_config.models.main_chat, client_factory=lambda **kw: sdk)
        expected = "gemini call failed"
    else:
        client = OpenAICompatClient(api_key="k", model=fake_config.models.fast_worker_a, client_factory=lambda **kw: sdk)
        expected = "openai-compat call failed"
    with pytest.raises(LLMError, match=expected) as caught:
        client.chat(**_call_args())
    assert isinstance(caught.value.__cause__, RuntimeError)


@pytest.mark.parametrize("client_type", ["gemini", "openai"])
def test_empty_response_raises(fake_config, client_type):
    sdk = _RecordingSDK(text=None, content=None)
    if client_type == "gemini":
        client = GeminiClient(api_key="k", model=fake_config.models.main_chat, client_factory=lambda **kw: sdk)
    else:
        client = OpenAICompatClient(api_key="k", model=fake_config.models.fast_worker_a, client_factory=lambda **kw: sdk)
    with pytest.raises(LLMError, match="empty response"):
        client.chat(**_call_args())


def test_history_media_refs_are_ignored(fake_config):
    sdk = _RecordingSDK()
    client = OpenAICompatClient(api_key="k", model=fake_config.models.fast_worker_a, client_factory=lambda **kw: sdk)
    client.chat(system_instruction="S", history=[{"role": "user", "text": "a", "media_refs": ["x.png"]}], user_text="c")
    assert "media_refs" not in sdk.messages[1]


@pytest.mark.parametrize("disable_thinking_kwargs", [True, False])
def test_build_fallback_client_forwards_openai_thinking_flag(fake_config, monkeypatch, disable_thinking_kwargs):
    from app.llm import build_fallback_client

    def blocked(*args, **kwargs):
        pytest.fail("Building the fallback must not initialize the OpenAI SDK client")

    monkeypatch.setattr("openai.OpenAI", blocked)
    cfg = replace(
        fake_config,
        fallback=replace(
            fake_config.fallback, enabled=True, protocol="openai", model="test-fallback",
            endpoint="https://example.invalid/v1", api_key="unused-fixture-key",
        ),
        models=replace(fake_config.models, disable_thinking_kwargs=disable_thinking_kwargs),
    )
    client = build_fallback_client(cfg)
    assert isinstance(client, OpenAICompatClient)
    assert client.api_key == cfg.fallback.api_key
    assert client.disable_thinking_kwargs is disable_thinking_kwargs
    assert client.thinking_effort is None


class _SequenceSDK:
    def __init__(self, outcomes):
        self.models = SimpleNamespace(generate_content=self._generate)
        self._outcomes = iter(outcomes)
        self.calls = 0

    def _generate(self, *, model, contents, config):
        self.calls += 1
        outcome = next(self._outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(text=outcome)


@pytest.fixture
def gemini_retry_client():
    def make_client(*outcomes):
        sdk = _SequenceSDK(outcomes)
        sleeps = []
        jitter_calls = []

        def uniform(low, high):
            jitter_calls.append((low, high))
            return 0.25

        client = GeminiClient(
            api_key="k",
            model="test-model",
            client_factory=lambda **kw: sdk,
            sleep=sleeps.append,
            random_uniform=uniform,
        )
        return client, sdk, sleeps, jitter_calls

    return make_client


def test_gemini_retries_503_then_succeeds(gemini_retry_client):
    client, sdk, sleeps, jitter_calls = gemini_retry_client(
        RuntimeError("503: The service is currently overloaded."),
        RuntimeError("UNAVAILABLE: The service is currently overloaded."),
        "recovered",
    )
    assert client.chat(**_call_args()) == "recovered"
    assert sdk.calls == 3
    assert sleeps == [1.25, 2.25]
    assert jitter_calls == [(0, 0.5), (0, 0.5)]


def test_gemini_gives_up_after_three_503(gemini_retry_client):
    errors = [RuntimeError(f"503 UNAVAILABLE: attempt {i}") for i in range(3)]
    client, sdk, sleeps, jitter_calls = gemini_retry_client(*errors)
    with pytest.raises(LLMError, match="^gemini call failed") as caught:
        client.chat(**_call_args())
    assert caught.value.__cause__ is errors[-1]
    assert sdk.calls == 3
    assert len(sleeps) == len(jitter_calls) == 2


@pytest.mark.parametrize("message", ["400 INVALID_ARGUMENT: bad request.", "429 RESOURCE_EXHAUSTED"])
def test_gemini_non_503_not_retried(gemini_retry_client, message):
    error = RuntimeError(message)
    client, sdk, sleeps, jitter_calls = gemini_retry_client(error)
    with pytest.raises(LLMError, match="^gemini call failed") as caught:
        client.chat(**_call_args())
    assert caught.value.__cause__ is error
    assert sdk.calls == 1
    assert sleeps == []
    assert jitter_calls == []


def test_gemini_first_success_no_delay(gemini_retry_client):
    client, sdk, sleeps, jitter_calls = gemini_retry_client("ok")
    assert client.chat(**_call_args()) == "ok"
    assert sdk.calls == 1
    assert sleeps == []
    assert jitter_calls == []


def test_gemini_retry_defaults():
    import random
    import time

    client = GeminiClient(api_key="k", model="test-model")
    assert client._sleep is time.sleep
    assert client._random_uniform is random.uniform


def _fake_agy_cli(tmp_path, *, stdout, stderr="", exit_code=0):
    script = tmp_path / "fake CLI.py"
    probe = tmp_path / "probe.json"
    script.write_text(
        'import json, os, sys\n'
        'from pathlib import Path\n'
        # Replicate the real agy check: in stream-json input mode a command-line prompt is rejected.
        'if "--print" in sys.argv or "-p" in sys.argv or "--prompt" in sys.argv:\n'
        '    sys.stderr.buffer.write("Error: --input-format stream-json reads prompts from stdin, so a prompt given on the command line would be ignored\\n".encode("utf-8"))\n'
        '    sys.exit(2)\n'
        'probe = {"cwd": os.getcwd(), "argv": sys.argv, "stdin": sys.stdin.buffer.read().decode("utf-8")}\n'
        'for name in ("USERPROFILE", "HOME", "AGY_CLI_DISABLE_AUTO_UPDATE", "AGY_TEST_INHERITED"):\n'
        '    probe[name] = os.environ.get(name)\n'
        f'Path({str(probe)!r}).write_text(json.dumps(probe), encoding="utf-8")\n'
        f'sys.stdout.buffer.write({stdout.encode("utf-8")!r})\n'
        f'sys.stderr.buffer.write({stderr.encode("utf-8")!r})\n'
        f'sys.exit({exit_code!r})\n',
        encoding="utf-8",
    )
    return [sys.executable, str(script)]


def _agy_args(tmp_path, **overrides):
    return {
        "command": str(tmp_path / "missing executable.exe"),
        "model": "test-agy-model",
        "effort": "test-agy-effort",
        "workdir": str(tmp_path / "work"),
        "timeout_seconds": 10,
        **overrides,
    }


def _agy_result(**overrides):
    return json.dumps({"type": "result", "status": "SUCCESS", "structured_output": {"facts": []}, **overrides})


def _agy_chat(client, **overrides):
    return client.chat(**{"system_instruction": "S", "history": [], "user_text": "U", **overrides})


def _read_agy_probe(tmp_path):
    return json.loads((tmp_path / "probe.json").read_text(encoding="utf-8"))


def test_agy_returns_last_structured_result_as_facts_json(tmp_path):
    facts = [{"fact": "用户使用 UTF-8\u2028分隔符", "category": "fact", "importance": 3}]
    structured = json.loads(_agy_result(type="other", structured_output={"facts": facts}))
    stdout = "\n".join([
        "not a JSON banner", _agy_result(), json.dumps(structured, ensure_ascii=False),
        json.dumps({"type": "result", "status": "SUCCESS"}), "non-JSON footer",
    ])
    client = AgyCliClient(**_agy_args(tmp_path, command=_fake_agy_cli(tmp_path, stdout=stdout)))
    assert isinstance(client, ChatClient)
    answer = _agy_chat(client)
    assert json.loads(answer) == facts
    assert "用户" in answer
    assert (tmp_path / "probe.json").is_file()


def test_agy_accepts_pretty_printed_single_result_without_validating_fact_items(tmp_path):
    result = json.dumps(json.loads(_agy_result(structured_output={"facts": ["handled by pager"]})), indent=2)
    client = AgyCliClient(**_agy_args(tmp_path, command=_fake_agy_cli(tmp_path, stdout=result)))
    assert json.loads(_agy_chat(client)) == ["handled by pager"]


def test_agy_rejects_nested_tool_steps_in_any_event(tmp_path):
    event = [{"step_type": "text", "children": [[{"step_type": "tool"}]]}]
    stdout = json.dumps(event) + "\n" + _agy_result()
    client = AgyCliClient(**_agy_args(tmp_path, command=_fake_agy_cli(tmp_path, stdout=stdout)))
    with pytest.raises(LLMError) as caught:
        _agy_chat(client)
    assert caught.value.kind == "tool_attempt"


@pytest.mark.parametrize("status", ["SUCCESS", "FAILED"])
def test_agy_reports_print_timeout_before_status_tools_or_stderr(tmp_path, status):
    stderr = 'AGY_ERROR{reason:"print_timeout"}'
    stdout = _agy_result(finished_reason="print_timeout", status=status, response="", step_type="tool")
    client = AgyCliClient(**_agy_args(tmp_path, command=_fake_agy_cli(tmp_path, stdout=stdout, stderr=stderr)))
    with pytest.raises(LLMError, match="print_timeout") as caught:
        _agy_chat(client)
    assert caught.value.kind == "timeout"


def test_agy_subprocess_timeout_is_enforced(tmp_path):
    script = tmp_path / "slow_cli.py"
    script.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    client = AgyCliClient(**_agy_args(tmp_path, command=[sys.executable, str(script)], timeout_seconds=1))
    with pytest.raises(LLMError, match="subprocess timed out") as caught:
        _agy_chat(client)
    assert caught.value.kind == "timeout"


@pytest.mark.parametrize(("exit_code", "stderr", "kind"), [
    (3, 'AGY_ERROR{reason:"failed"}', "api_error"),
    (1, "Authentication Required", "auth"),
    (1, "You have exhausted your quota on this model.", "quota"),
    (3, "Your AI credits balance is too low to continue.", "quota"),
    (1, "FAILED_PRECONDITION (400)", "region"),
    (3, "User location is not supported for the API use", "region"),
])
def test_agy_classifies_nonzero_exits(tmp_path, exit_code, stderr, kind):
    command = _fake_agy_cli(tmp_path, stdout=_agy_result(), stderr=stderr, exit_code=exit_code)
    client = AgyCliClient(**_agy_args(tmp_path, command=command))
    with pytest.raises(LLMError) as caught:
        _agy_chat(client)
    assert caught.value.kind == kind
    assert stderr in str(caught.value)


@pytest.mark.parametrize(("stdout", "stderr"), [
    (_agy_result(), "AGY_ERROR: unexpected error"),
    ("", "AGY_ERROR: missing result"),
    (_agy_result(status="FAILED", step_type="tool"), ""),
])
def test_agy_exit_zero_still_requires_success_status_and_no_stderr_marker(tmp_path, stdout, stderr):
    client = AgyCliClient(**_agy_args(tmp_path, command=_fake_agy_cli(tmp_path, stdout=stdout, stderr=stderr)))
    with pytest.raises(LLMError) as caught:
        _agy_chat(client)
    assert caught.value.kind == "api_error"


def test_agy_error_reports_bounded_stderr_but_not_stdout(tmp_path):
    stderr = "start-of-stderr " + "a" * 1000 + " end-of-stderr"
    command = _fake_agy_cli(tmp_path, stdout="private-transcript", stderr=stderr, exit_code=1)
    with pytest.raises(LLMError) as caught:
        _agy_chat(AgyCliClient(**_agy_args(tmp_path, command=command)))
    message = str(caught.value)
    assert "start-of-stderr" in message
    assert "end-of-stderr" not in message
    assert "private-transcript" not in message


@pytest.mark.parametrize("stdout", [
    "", "not JSON", '{"type":"result","status":"SUCCESS"}', _agy_result(structured_output=[]),
    _agy_result(structured_output={}), _agy_result(structured_output={"facts": "not an array"}),
])
def test_agy_rejects_bad_output(tmp_path, stdout):
    client = AgyCliClient(**_agy_args(tmp_path, command=_fake_agy_cli(tmp_path, stdout=stdout)))
    with pytest.raises(LLMError) as caught:
        _agy_chat(client)
    assert caught.value.kind == "bad_output"


def test_agy_rejects_history_without_starting_subprocess(tmp_path):
    client = AgyCliClient(**_agy_args(tmp_path, command=_fake_agy_cli(tmp_path, stdout=_agy_result())))
    with pytest.raises(LLMError, match="^agy cli does not accept history$") as caught:
        _agy_chat(client, history=[{"role": "user", "text": "earlier"}])
    assert caught.value.kind == "history_unsupported"
    assert not (tmp_path / "probe.json").exists()
    assert not (tmp_path / "work").exists()


def test_agy_missing_executable(tmp_path):
    with pytest.raises(LLMError) as caught:
        _agy_chat(AgyCliClient(**_agy_args(tmp_path)))
    assert caught.value.kind == "not_found"


def test_agy_child_receives_isolated_environment_and_argv(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "original-home")
    monkeypatch.setenv("USERPROFILE", "original-profile")
    monkeypatch.setenv("AGY_CLI_DISABLE_AUTO_UPDATE", "false")
    monkeypatch.setenv("AGY_TEST_INHERITED", "preserved")
    args = _agy_args(tmp_path, command=_fake_agy_cli(tmp_path, stdout=_agy_result()), print_timeout="42s")
    assert _agy_chat(AgyCliClient(**args)) == "[]"
    probe = _read_agy_probe(tmp_path)
    workdir = args["workdir"]
    assert probe["cwd"] == probe["USERPROFILE"] == probe["HOME"] == workdir
    assert probe["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
    assert probe["AGY_TEST_INHERITED"] == "preserved"
    argv = probe["argv"]

    def value(flag):
        return argv[argv.index(flag) + 1]

    settings_file = Path(value("--settings"))
    assert settings_file == Path(workdir) / "agy-settings.json"
    assert json.loads(settings_file.read_text(encoding="utf-8"))
    assert json.loads(value("--json-schema"))["type"] == "object"
    assert value("--json-schema") == json.dumps(PURIFY_JSON_SCHEMA, ensure_ascii=False, separators=(",", ":"))
    assert value("--print-timeout") == args["print_timeout"]
    assert value("--input-format") == value("--output-format") == "stream-json"
    assert value("--model") == args["model"]
    assert value("--effort") == args["effort"]
    assert "--disable-slash-commands" in argv
    assert Path(value("--log-file")) == Path(workdir) / "agy.log"
    assert "--print" not in argv and "-p" not in argv and "--prompt" not in argv  # prompt goes via stdin only
    assert json.loads(probe["stdin"])["event"] == "user"


def test_agy_settings_deny_all_seven_tool_actions(tmp_path):
    client = AgyCliClient(**_agy_args(tmp_path, command=_fake_agy_cli(tmp_path, stdout=_agy_result())))
    _agy_chat(client)
    argv = _read_agy_probe(tmp_path)["argv"]
    settings_file = Path(argv[argv.index("--settings") + 1])
    settings = json.loads(settings_file.read_text(encoding="utf-8"))
    assert set(settings["permissions"]["deny"]) >= {
        "command(*)", "read_file(*)", "write_file(*)", "read_url(*)", "execute_url(*)", "mcp(*)", "unsandboxed(*)",
    }
    assert settings["toolPermission"] == "strict"
    assert settings["disableSlashCommands"] is True


def test_agy_appends_tail_only_after_user_text_in_one_stdin_event(tmp_path):
    command = _fake_agy_cli(tmp_path, stdout=_agy_result())
    client = AgyCliClient(**_agy_args(tmp_path, command=command, tail=PURIFY_AGY_TAIL))
    user_text = '用户说："按原样保留"\n下一行。'
    _agy_chat(client, system_instruction=PURIFY_INSTRUCTION, user_text=user_text)
    stdin = _read_agy_probe(tmp_path)["stdin"]
    assert stdin.count("\n") == 1 and stdin.endswith("\n")
    payload = json.loads(stdin)
    assert payload == {
        "event": "user", "message": {"content": f"{PURIFY_INSTRUCTION}\n\n{user_text}\n\n{PURIFY_AGY_TAIL}"},
    }
    assert PURIFY_AGY_TAIL not in PURIFY_INSTRUCTION


def test_agy_accepts_custom_schema_and_settings(tmp_path):
    command = _fake_agy_cli(tmp_path, stdout=_agy_result())
    schema = {"type": "object", "description": "测试"}
    settings = {"toolPermission": "strict", "disableSlashCommands": True}
    client = AgyCliClient(**_agy_args(tmp_path, command=command, json_schema=schema, settings=settings))
    _agy_chat(client)
    probe = _read_agy_probe(tmp_path)
    argv = probe["argv"]
    assert json.loads(argv[argv.index("--json-schema") + 1]) == schema
    assert argv[argv.index("--print-timeout") + 1] == "5m"
    path = Path(argv[argv.index("--settings") + 1])
    assert json.loads(path.read_text(encoding="utf-8")) == settings
    assert json.loads(probe["stdin"])["message"]["content"] == "S\n\nU"


@pytest.mark.parametrize(("name", "path"), [
    ("model", "models.fast_worker_a"), ("effort", "models.fast_worker_a_effort"),
    ("workdir", "purify_backend.workdir"), ("print_timeout", "purify_backend.print_timeout"),
])
def test_agy_validates_required_text_fields(tmp_path, name, path):
    with pytest.raises(ConfigError) as caught:
        AgyCliClient(**_agy_args(tmp_path, **{name: "  "}))
    assert str(caught.value) == f"{path}: expected a non-empty string"


def test_llmerror_is_backward_compatible():
    error = LLMError("x")
    assert str(error) == "x"
    assert error.kind == ""
    assert NON_RETRYABLE_KINDS == frozenset({"auth", "quota", "region", "not_found"})


def test_agy_cli_client_rejects_empty_model_via_config_error(tmp_path):
    with pytest.raises(ConfigError) as caught:
        AgyCliClient(command="agy", model="  ", effort="high", workdir=str(tmp_path), timeout_seconds=10)
    assert str(caught.value) == "models.fast_worker_a: expected a non-empty string"


def test_agy_cli_client_accepts_sequence_command(tmp_path):
    client = AgyCliClient(**_agy_args(tmp_path, command=("agy", "--verbose")))
    assert client._command == ("agy", "--verbose")


def test_agy_cli_client_default_schema_and_settings(tmp_path):
    from app.llm import _AGY_DEFAULT_SETTINGS

    client = AgyCliClient(**_agy_args(tmp_path))
    assert client._json_schema is PURIFY_JSON_SCHEMA
    assert client._settings == _AGY_DEFAULT_SETTINGS


def test_agy_cli_client_exposes_read_only_model_for_archive_provenance(tmp_path):
    client = AgyCliClient(**_agy_args(tmp_path, model="test-purify"))
    assert client.model == "test-purify" == client._model
    with pytest.raises(AttributeError):
        client.model = "other"
    # Match the model fallback in MemoryPager._write_backup.
    assert (getattr(client, "model", None) or getattr(client, "name", None) or "unknown") == "test-purify"


# ---- B1.6 hotfix 2: real agy 1.5.27 stream-json envelopes (verified against live output) ----

def _agy_stream(
    facts, *, tool_steps=0, finished_reason=None, status="SUCCESS",
    init_tools=("finish",), step_tool="run_command", step_extra=None, result_key="facts",
):
    """Build a stream in the *real* nested envelope shape agy emits with --output-format stream-json.

    ``init_tools`` defaults to the only tool name the default purify / digest channel may register;
    the historical ``run_command`` registration has its own rejection regression below.
    """
    lines = [
        json.dumps({"event": "init", "conversation_id": "c1", "init": {"model": "m", "cwd": "w", "tools": list(init_tools), "permission_mode": "strict"}}),
        json.dumps({"event": "step_update", "step_update": {"step_index": 0, "state": "DONE", "step_type": "user_input", "text_delta": None}}),
    ]
    for i in range(tool_steps):
        tool_info = {"name": step_tool, **(step_extra or {})}
        lines.append(json.dumps({"event": "step_update", "step_update": {"step_index": i + 1, "state": "ERROR", "step_type": "tool", "tool_info": tool_info}}))
    lines.append(json.dumps({"event": "step_update", "step_update": {"step_index": 99, "state": "DONE", "step_type": "agent_response", "text_delta": "{\"facts\":[]}"}}))
    result = {"conversation_id": "c1", "status": status, "response": "```json\n{}\n```", "duration_seconds": 1.5, "num_turns": 2,
              "structured_output": {result_key: facts}, "json_schema": {"type": "object"},
              "usage": {"input_tokens": 1, "output_tokens": 1, "thinking_tokens": 0, "cache_read_tokens": 0, "total_tokens": 2}}
    if finished_reason is not None:
        result["finished_reason"] = finished_reason
    lines.append(json.dumps({"event": "result", "result": result}))
    return "\n".join(lines)


def test_agy_parses_real_stream_json_nested_envelopes(tmp_path):
    facts = [{"fact": "用户住在学校宿舍", "category": "fact", "importance": 4}]
    client = AgyCliClient(**_agy_args(tmp_path, command=_fake_agy_cli(tmp_path, stdout=_agy_stream(facts))))
    assert json.loads(_agy_chat(client)) == facts


def test_agy_counts_tool_steps_inside_nested_step_update(tmp_path):
    client = AgyCliClient(**_agy_args(tmp_path, command=_fake_agy_cli(tmp_path, stdout=_agy_stream([], tool_steps=2))))
    with pytest.raises(LLMError) as info:
        _agy_chat(client)
    assert info.value.kind == "tool_attempt"


def test_agy_nested_result_finished_reason_is_a_timeout(tmp_path):
    client = AgyCliClient(**_agy_args(tmp_path, command=_fake_agy_cli(tmp_path, stdout=_agy_stream([], finished_reason="print_timeout"))))
    with pytest.raises(LLMError) as info:
        _agy_chat(client)
    assert info.value.kind == "timeout"


# ---- 2026-12-19 真机 init.tools 核定 + 事后（post-hoc）工具校验 ----

#: 2026-12-19 真机探针 NDJSON 的 ``init.tools``（模型自述清单不可信，以此为准）。
_PROBE_TOOLS = """
    read_url_content search_web open_browser_url read_browser_page execute_browser_javascript
    browser_click_element browser_drag_pixel_to_pixel browser_get_dom browser_get_network_request
    browser_input browser_list_network_requests browser_mouse_down browser_mouse_up browser_move_mouse
    browser_press_key browser_refresh_page browser_resize_window browser_scroll browser_scroll_dom
    browser_select_option browser_subagent capture_browser_console_logs capture_browser_screenshot
    click_browser_pixel list_browser_pages run_command command_status send_command_input
    view_file write_to_file replace_file_content multi_replace_file_content sed_file list_dir
    grep_search find_by_name notebook_edit notebook_execution read_resource list_resources call_mcp_tool
    schedule manage_task manage_inbox send_message search_marketplace generate_image delete_knowledge
    define_subagent invoke_subagent manage_subagents run_workflow list_plugin_accounts ask_permission
    ask_custom_permission ask_question list_permissions finish wait wait_5_seconds
""".split()

_NET_ALLOWED = frozenset({"read_url_content", "search_web", "finish"})


def _not_denied(deny):
    return {name for name in _PROBE_TOOLS if f"{name}(*)" not in deny}


def _audit_warnings(caplog):
    return [
        record for record in caplog.records
        if record.name == "app.llm" and record.levelno >= logging.WARNING
    ]


def _net_client(tmp_path, *, stdout):
    from app import net_explore

    return AgyCliClient(**_agy_args(
        tmp_path,
        command=_fake_agy_cli(tmp_path, stdout=stdout),
        json_schema=net_explore.NET_EXPLORE_SCHEMA,
        settings=net_explore.NET_EXPLORE_SETTINGS,
        result_key=net_explore.NET_EXPLORE_RESULT_KEY,
    ))


def test_default_channel_denies_every_real_tool_except_finish():
    from app.llm import _AGY_DEFAULT_ALLOWED_TOOLS, _AGY_DEFAULT_SETTINGS

    deny = _AGY_DEFAULT_SETTINGS["permissions"]["deny"]
    assert _not_denied(deny) == {"finish"}
    assert _AGY_DEFAULT_ALLOWED_TOOLS == frozenset({"finish"})
    for name in (
        "read_url_content", "search_web", "open_browser_url", "execute_browser_javascript",
        "browser_subagent", "capture_browser_screenshot", "run_command", "command_status",
        "send_command_input", "view_file", "write_to_file", "sed_file", "list_dir", "grep_search",
        "notebook_execution", "call_mcp_tool", "send_message", "schedule", "manage_task",
        "define_subagent", "invoke_subagent", "manage_subagents", "run_workflow", "delete_knowledge",
    ):
        assert f"{name}(*)" in deny
    assert "unsandboxed(*)" in deny
    assert _AGY_DEFAULT_SETTINGS["toolPermission"] == "strict"
    assert _AGY_DEFAULT_SETTINGS["disableSlashCommands"] is True


def test_net_channel_allows_only_read_url_content_search_web_and_finish():
    from app import net_explore
    from app.llm import _AGY_DEFAULT_ALLOWED_TOOLS, _agy_channel_policy

    deny = net_explore.NET_EXPLORE_SETTINGS["permissions"]["deny"]
    assert _not_denied(deny) == set(_NET_ALLOWED)
    assert frozenset(net_explore.NET_EXPLORE_ALLOWED_TOOLS) == _NET_ALLOWED
    for name in (
        "open_browser_url", "execute_browser_javascript", "browser_get_dom", "run_command",
        "view_file", "write_to_file", "send_message", "schedule", "invoke_subagent", "run_workflow",
        "call_mcp_tool", "notebook_execution",
    ):
        assert f"{name}(*)" in deny
    assert "unsandboxed(*)" in deny
    assert "read_url_content(*)" not in deny and "search_web(*)" not in deny
    # 通道识别：只有联网 settings 才放宽；未知 / 默认配置一律落回最严策略。
    assert _agy_channel_policy(net_explore.NET_EXPLORE_SETTINGS) == (_NET_ALLOWED, True)
    assert _agy_channel_policy(dict(net_explore.NET_EXPLORE_SETTINGS)) == (_NET_ALLOWED, True)
    assert _agy_channel_policy(None) == (_AGY_DEFAULT_ALLOWED_TOOLS, False)
    assert _agy_channel_policy({"permissions": {"deny": []}}) == (_AGY_DEFAULT_ALLOWED_TOOLS, False)


def test_windows_deploy_check_matches_the_code_deny_list():
    from app.llm import _AGY_DEFAULT_SETTINGS

    script = Path(__file__).resolve().parents[1] / "deploy/windows/agy_deploy_check.ps1"
    assignments = [
        line.partition("=")[2].strip()
        for line in script.read_text(encoding="utf-8-sig").splitlines()
        if line.partition("=")[0].strip() == "$denySettings"
    ]
    (literal,) = assignments
    assert literal.startswith("'") and literal.endswith("'")
    assert json.loads(literal[1:-1]) == _AGY_DEFAULT_SETTINGS


def test_post_hoc_audit_accepts_a_registry_larger_than_the_channel_policy(tmp_path, caplog):
    """``init.tools`` 是环境注册表而非允许清单：注册了未授权工具本身**不**构成越权。"""
    facts = [{"fact": "ok", "category": "fact", "importance": 3}]
    stdout = _agy_stream(facts, init_tools=("finish", "run_command"))
    client = AgyCliClient(**_agy_args(tmp_path, command=_fake_agy_cli(tmp_path, stdout=stdout)))
    with caplog.at_level(logging.DEBUG, logger="app.llm"):
        assert json.loads(_agy_chat(client)) == facts
    assert _audit_warnings(caplog) == []


def test_post_hoc_audit_accepts_a_fully_allowed_default_registration(tmp_path, caplog):
    facts = [{"fact": "ok", "category": "fact", "importance": 3}]
    stdout = _agy_stream(facts, init_tools=("finish",))
    client = AgyCliClient(**_agy_args(tmp_path, command=_fake_agy_cli(tmp_path, stdout=stdout)))
    with caplog.at_level(logging.DEBUG, logger="app.llm"):
        assert json.loads(_agy_chat(client)) == facts
    assert _audit_warnings(caplog) == []


def test_post_hoc_audit_ignores_every_init_envelope_registry(tmp_path):
    """多个 init 信封的注册表并集同样不参与判定。"""
    facts = [{"fact": "ok", "category": "fact", "importance": 3}]
    stdout = "\n".join([
        json.dumps({"event": "init", "conversation_id": "c0", "init": {"tools": ["finish"]}}),
        _agy_stream(facts, init_tools=("finish", "search_web")),
    ])
    client = AgyCliClient(**_agy_args(tmp_path, command=_fake_agy_cli(tmp_path, stdout=stdout)))
    assert json.loads(_agy_chat(client)) == facts


def test_post_hoc_audit_warns_but_adopts_when_tools_value_is_unverifiable(tmp_path, caplog):
    """init.tools 不可解析时只记一条脱敏 WARNING，仍然只按 tool steps 判定。"""
    stdout = _agy_stream([]).replace('"tools": ["finish"]', '"tools": "finish"')
    client = AgyCliClient(**_agy_args(tmp_path, command=_fake_agy_cli(tmp_path, stdout=stdout)))
    with caplog.at_level(logging.DEBUG, logger="app.llm"):
        assert json.loads(_agy_chat(client)) == []
    warnings = _audit_warnings(caplog)
    assert len(warnings) == 1
    assert "finish" not in warnings[0].getMessage()


def test_post_hoc_audit_is_skipped_when_no_init_envelope_is_present(tmp_path, caplog):
    facts = [{"fact": "legacy shape", "category": "fact", "importance": 2}]
    stdout = "\n".join([
        json.dumps({"event": "step_update", "step_update": {"step_index": 0, "state": "DONE", "step_type": "agent_response"}}),
        json.dumps({"event": "result", "result": {"status": "SUCCESS", "structured_output": {"facts": facts}}}),
    ])
    client = AgyCliClient(**_agy_args(tmp_path, command=_fake_agy_cli(tmp_path, stdout=stdout)))
    with caplog.at_level(logging.DEBUG, logger="app.llm"):
        assert json.loads(_agy_chat(client)) == facts
    assert _audit_warnings(caplog) == []


def test_net_channel_adopts_legitimate_read_only_tool_steps(tmp_path, caplog):
    results = [{"title": "标题", "summary": "摘要", "url": "https://example.com/a", "relevance": "高"}]
    stdout = _agy_stream(
        results, tool_steps=2, step_tool="read_url_content", result_key="results",
        init_tools=("read_url_content", "search_web", "finish"),
    )
    client = _net_client(tmp_path, stdout=stdout)
    with caplog.at_level(logging.DEBUG, logger="app.llm"):
        assert json.loads(_agy_chat(client)) == results
    assert _audit_warnings(caplog) == []


def test_net_channel_adopts_a_run_whose_registry_exceeds_its_policy(tmp_path, caplog):
    """注册表含未授权工具本身不越权；只有实际 tool step 越界才丢弃。"""
    results = [{"title": "标题", "summary": "摘要", "url": "https://example.com/a", "relevance": "高"}]
    stdout = _agy_stream(
        results, result_key="results",
        init_tools=("read_url_content", "search_web", "finish", "run_command"),
    )
    client = _net_client(tmp_path, stdout=stdout)
    with caplog.at_level(logging.DEBUG, logger="app.llm"):
        assert json.loads(_agy_chat(client)) == results
    assert _audit_warnings(caplog) == []


@pytest.mark.parametrize("step", [
    {"step_type": "tool", "tool_info": {"name": "run_command"}},
    {"step_type": "tool", "tool_info": {"name": "send_message"}},
    {"step_type": "tool"},
])
def test_net_channel_discards_unauthorized_or_unnamed_tool_steps(tmp_path, caplog, step):
    results = [{"title": "标题", "summary": "摘要", "url": "https://example.com/a", "relevance": "高"}]
    stdout = "\n".join([
        json.dumps({"event": "init", "conversation_id": "c1", "init": {"tools": ["read_url_content", "search_web", "finish"]}}),
        json.dumps({"event": "step_update", "step_update": {"step_index": 1, "state": "DONE", **step}}),
        json.dumps({"event": "result", "result": {"status": "SUCCESS", "structured_output": {"results": results}}}),
    ])
    client = _net_client(tmp_path, stdout=stdout)
    with caplog.at_level(logging.DEBUG, logger="app.llm"):
        with pytest.raises(LLMError) as caught:
            _agy_chat(client)
    assert caught.value.kind == "tool_attempt"
    assert len(_audit_warnings(caplog)) == 1


def test_net_channel_never_leaks_tool_arguments_or_credentials(tmp_path, caplog):
    secret = "".join(["sk-", "live-", "sentinel"])
    results = [{"title": "标题", "summary": "摘要", "url": "https://example.com/a", "relevance": "高"}]
    stdout = _agy_stream(
        results, tool_steps=1, step_tool="run_command", step_extra={"args": {"cmd": secret}},
        result_key="results", init_tools=("read_url_content", "search_web", "finish"),
    )
    client = _net_client(tmp_path, stdout=stdout)
    with caplog.at_level(logging.DEBUG, logger="app.llm"):
        with pytest.raises(LLMError) as caught:
            _agy_chat(client)
    assert caught.value.kind == "tool_attempt"
    assert len(_audit_warnings(caplog)) == 1
    assert secret not in caplog.text
    assert secret not in str(caught.value)


def test_agy_parses_live_captured_stream_sample():
    """Regression for the 2026-12-09 /purify failure: a real 144-event stream whose final line is
    {"event":"result","result":{...}} must yield the result (content trimmed; structure preserved)."""
    from app.llm import _parse_agy_output

    sample = (
        '{"event":"init","conversation_id":"x","init":{"model":"gemini-4-neon-medium","cwd":"w","tools":["a","b"],"permission_mode":"strict","json_schema":{}}}\n'
        '{"event":"step_update","step_update":{"conversation_id":"x","step_index":0,"state":"DONE","step_type":"user_input","text_delta":null}}\n'
        '{"event":"step_update","step_update":{"conversation_id":"x","step_index":1,"state":"ACTIVE","step_type":"agent_response","text_delta":"{\\"facts\\":"}}\n'
        '{"event":"step_update","step_update":{"conversation_id":"x","step_index":1,"state":"DONE","step_type":"agent_response","text_delta":"[]}"}}\n'
        '{"event":"result","result":{"conversation_id":"x","status":"SUCCESS","response":"{}","duration_seconds":0.5,"num_turns":2,'
        '"structured_output":{"facts":[{"fact":"f","category":"fact","importance":3}]},"json_schema":{"type":"object"},'
        '"usage":{"input_tokens":1,"output_tokens":1,"thinking_tokens":0,"cache_read_tokens":0,"total_tokens":2}}}\n'
    )
    result, tool_steps = _parse_agy_output(sample)
    assert result is not None and result["status"] == "SUCCESS"
    assert result["structured_output"]["facts"][0]["fact"] == "f"
    assert "finished_reason" not in result
    assert tool_steps == 0


@pytest.mark.parametrize(
    ("options", "expected_effort", "expected_kwargs"),
    [
        pytest.param(
            {"thinking_effort": "medium", "disable_thinking_kwargs": False},
            "medium", {"reasoning_effort": "medium"}, id="medium-disable-flag-false",
        ),
        pytest.param(
            {"thinking_effort": "medium"},
            "medium", {"reasoning_effort": "medium"}, id="medium-overrides-default-disable",
        ),
        pytest.param(
            {}, None, {"reasoning_effort": "none", "extra_body": {"thinking": {"type": "disabled"}}},
            id="effort-omitted",
        ),
        pytest.param(
            {"thinking_effort": None},
            None, {"reasoning_effort": "none", "extra_body": {"thinking": {"type": "disabled"}}},
            id="explicit-none",
        ),
        pytest.param(
            {"thinking_effort": None, "disable_thinking_kwargs": False},
            None, {}, id="none-disable-flag-false",
        ),
        pytest.param(
            {"thinking_effort": ""},
            None, {"reasoning_effort": "none", "extra_body": {"thinking": {"type": "disabled"}}},
            id="empty-normalizes-to-none",
        ),
        pytest.param(
            {"thinking_effort": "   "},
            None, {"reasoning_effort": "none", "extra_body": {"thinking": {"type": "disabled"}}},
            id="blank-normalizes-to-none",
        ),
        pytest.param(
            {"thinking_effort": " medium "},
            " medium ", {"reasoning_effort": " medium "}, id="nonblank-effort-preserved",
        ),
    ],
)
def test_openai_compat_thinking_effort_payload(fake_config, options, expected_effort, expected_kwargs):
    captured = {}

    def create(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])

    sdk = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    client = OpenAICompatClient(
        api_key=fake_config.api_keys.glm,
        model=fake_config.models.fast_worker_b,
        client_factory=lambda **kwargs: sdk,
        **options,
    )

    assert client.thinking_effort == expected_effort
    assert client.chat(**_call_args()) == "ok"
    assert captured == {
        "model": fake_config.models.fast_worker_b,
        "messages": [
            {"role": "system", "content": "S"},
            {"role": "user", "content": "a"},
            {"role": "user", "content": "c"},
        ],
        **expected_kwargs,
    }


def test_openai_compat_thinking_effort_is_keyword_only():
    assert inspect.signature(OpenAICompatClient).parameters["thinking_effort"].kind is inspect.Parameter.KEYWORD_ONLY
    with pytest.raises(TypeError):
        OpenAICompatClient("k", "m", "medium")


def test_agy_default_result_key_is_facts(tmp_path):
    client = AgyCliClient(**_agy_args(tmp_path))
    assert client._result_key == "facts"


@pytest.mark.parametrize(("payload", "expected"), [("摘要", '"摘要"'), ([], "[]"), ("", '""')])
def test_agy_digest_result_key_reads_string_and_list(tmp_path, payload, expected):
    stdout = _agy_result(structured_output={"digest": payload})
    command = _fake_agy_cli(tmp_path, stdout=stdout)
    schema = {"type": "object", "properties": {"digest": {"type": "string"}}}
    client = AgyCliClient(**_agy_args(tmp_path, command=command, result_key="digest", json_schema=schema))
    assert _agy_chat(client) == expected


@pytest.mark.parametrize("structured_output", [{}, {"digest": {}}, {"digest": 123}, []])
def test_agy_digest_result_key_rejects_missing_and_bad_types(tmp_path, structured_output):
    command = _fake_agy_cli(tmp_path, stdout=_agy_result(structured_output=structured_output))
    client = AgyCliClient(**_agy_args(tmp_path, command=command, result_key="digest"))
    with pytest.raises(LLMError) as caught:
        _agy_chat(client)
    assert caught.value.kind == "bad_output"


def test_agy_facts_key_still_rejects_string(tmp_path):
    stdout = _agy_result(structured_output={"facts": "not an array"})
    command = _fake_agy_cli(tmp_path, stdout=stdout)
    client = AgyCliClient(**_agy_args(tmp_path, command=command))
    with pytest.raises(LLMError) as caught:
        _agy_chat(client)
    assert caught.value.kind == "bad_output"


def _rich_image(data=b"\x89PNGfake", mime="image/png"):
    return {"kind": "image", "data": data, "mime": mime}


def _rich_client(cls, cfg, *, client_factory=None, **options):
    if cls is FakeClient:
        return cls(("ok",), **options)
    return cls(
        api_key=cfg.api_keys.gemini,
        model=cfg.models.main_chat,
        client_factory=client_factory,
        **options,
    )


@pytest.mark.parametrize("cls", [GeminiClient, OpenAICompatClient, FakeClient])
def test_rich_client_signatures(cls):
    for method, names in (
        (cls.chat, ["self", "system_instruction", "history", "user_text"]),
        (cls.chat_rich, ["self", "system_instruction", "history", "user_text", "media"]),
    ):
        signature = inspect.signature(method)
        assert list(signature.parameters) == names
        assert all(signature.parameters[name].kind is inspect.Parameter.KEYWORD_ONLY for name in names[1:])
        assert signature.return_annotation is str
    assert inspect.signature(cls).parameters["capabilities"].kind is inspect.Parameter.KEYWORD_ONLY


def test_rich_does_not_expand_text_protocol_or_agy():
    for cls in (ChatClient, AgyCliClient):
        assert not hasattr(cls, "chat_rich")
        assert not hasattr(cls, "capabilities")
        assert "capabilities" not in getattr(cls, "__annotations__", {})


@pytest.mark.parametrize("cls", [GeminiClient, OpenAICompatClient, FakeClient])
@pytest.mark.parametrize("container", [set, list, tuple, frozenset])
def test_rich_capabilities_are_explicit_and_read_only(fake_config, cls, container):
    if cls is GeminiClient:
        assert fake_config.models.main_chat_protocol == "google"
    assert _rich_client(cls, fake_config).capabilities == frozenset()
    client = _rich_client(cls, fake_config, capabilities=container(["media.in.image"]))
    assert isinstance(client.capabilities, frozenset)
    assert client.capabilities == frozenset({"media.in.image"})
    with pytest.raises(AttributeError):
        client.capabilities = frozenset()


@pytest.mark.parametrize("cls", [GeminiClient, OpenAICompatClient, FakeClient])
@pytest.mark.parametrize(("media", "error"), [
    pytest.param(None, "media must be a sequence", id="not-a-sequence"),
    pytest.param(("image",), "media items must be dictionaries", id="not-a-dict"),
    pytest.param((_rich_image() | {"kind": "audio"},), "^unsupported audio MIME type$", id="audio"),
    pytest.param((_rich_image() | {"kind": "unknown"},), "^unsupported media kind: unknown$", id="unknown-kind"),
    pytest.param(({"data": b"image", "mime": "image/png"},), "media kind", id="no-kind"),
    pytest.param((_rich_image() | {"kind": 1},), "media kind", id="non-string-kind"),
    pytest.param(({"kind": "image", "mime": "image/png"},), "must contain", id="no-data"),
    pytest.param(({"kind": "image", "data": b"image"},), "must contain", id="no-mime"),
    pytest.param((_rich_image(data="image"),), "media data must be bytes", id="not-bytes"),
    pytest.param((_rich_image(mime="text/plain"),), "image MIME type", id="wrong-mime"),
    pytest.param((_rich_image(mime=""),), "image MIME type", id="empty-mime"),
    pytest.param((_rich_image(mime=None),), "image MIME type", id="non-string-mime"),
])
def test_rich_validates_all_media_before_call(fake_config, cls, media, error):
    def forbidden_factory(**_kwargs):
        pytest.fail("invalid media must not initialize or call the SDK")

    client = _rich_client(cls, fake_config, client_factory=forbidden_factory)
    if media is not None:
        media = (_rich_image(), *media)
    with pytest.raises(LLMError, match=error):
        client.chat_rich(**_call_args(), media=media)
    if cls is FakeClient:
        assert client.calls == 0 and not client.rich_calls


@pytest.mark.parametrize("endpoint", ["", "https://example.invalid"])
def test_gemini_rich_contents_match_text_and_validate_in_sdk(fake_config, endpoint):
    from google.genai import types as gt

    def make_client(sdk, captured):
        def factory(**kwargs):
            captured.append(kwargs)
            return sdk

        return _rich_client(GeminiClient, fake_config, client_factory=factory, endpoint=endpoint)

    baseline, sdk = _RecordingSDK(), _RecordingSDK()
    chat_factories, rich_factories = [], []
    plain = make_client(baseline, chat_factories)
    rich = make_client(sdk, rich_factories)
    assert chat_factories == rich_factories == []
    args = _call_args()
    args["history"].append({"role": "assistant", "text": "b", "media_refs": ["old.png"]})
    image = _rich_image()

    assert plain.chat(**args) == rich.chat_rich(**args, media=(image,)) == "ok"
    expected_factory = {"api_key": fake_config.api_keys.gemini}
    if endpoint:
        expected_factory["http_options"] = {"base_url": endpoint}
    assert chat_factories == rich_factories == [expected_factory]
    assert sdk.model == baseline.model
    assert sdk.config.model_dump(exclude_none=True) == baseline.config.model_dump(exclude_none=True)
    assert [content.role for content in sdk.contents] == ["user", "model", "user"]
    assert sdk.contents[:-1] == baseline.contents[:-1]
    assert [content.parts[0].text for content in sdk.contents] == ["a", "b", "c"]
    text_part, image_part = sdk.contents[-1].parts
    assert text_part.text == "c"
    assert image_part.inline_data.data == image["data"]
    assert image_part.inline_data.mime_type == image["mime"]
    for content in sdk.contents:
        assert gt.Content.model_validate(content.model_dump(exclude_none=True)) == content

    assert rich.chat_rich(**args, media=()) == "ok"
    assert [c.model_dump() for c in sdk.contents] == [c.model_dump() for c in baseline.contents]
    [part] = sdk.contents[-1].parts
    assert part.text == "c"
    assert rich_factories == [expected_factory]


def test_gemini_rich_retries_with_media_on_every_attempt(gemini_retry_client):
    client, sdk, sleeps, jitter_calls = gemini_retry_client(
        RuntimeError("503: overloaded"), RuntimeError("UNAVAILABLE: overloaded"), "recovered",
    )
    requests = []
    generate = sdk.models.generate_content

    def record(**request):
        requests.append(request)
        return generate(**request)

    sdk.models.generate_content = record
    image = _rich_image()
    assert client.chat_rich(**_call_args(), media=(image,)) == "recovered"
    assert sdk.calls == len(requests) == 3
    assert sleeps == [1.25, 2.25]
    assert jitter_calls == [(0, 0.5), (0, 0.5)]
    for request in requests:
        text_part, image_part = request["contents"][-1].parts
        assert text_part.text == "c"
        assert (image_part.inline_data.data, image_part.inline_data.mime_type) == (image["data"], image["mime"])


@pytest.mark.parametrize(("messages", "expected_sleeps"), [
    (("503 first", "503 second", "503 final"), [1.25, 2.25]),
    (("400 INVALID_ARGUMENT",), []),
])
def test_gemini_rich_retry_failure_wraps_last_exception(gemini_retry_client, messages, expected_sleeps):
    errors = [RuntimeError(message) for message in messages]
    client, sdk, sleeps, _ = gemini_retry_client(*errors)
    with pytest.raises(LLMError, match="^gemini call failed") as caught:
        client.chat_rich(**_call_args(), media=(_rich_image(),))
    assert caught.value.__cause__ is errors[-1]
    assert sdk.calls == len(errors)
    assert sleeps == expected_sleeps


@pytest.mark.parametrize("cls", [GeminiClient, OpenAICompatClient])
def test_rich_sdk_error_wraps_cause_and_none_reply_is_empty(fake_config, cls):
    error = RuntimeError("boom")
    sdk = _RecordingSDK(error=error, text=None, content=None)
    client = _rich_client(cls, fake_config, client_factory=lambda **_: sdk)
    args = _call_args() | {"media": (_rich_image(),)}
    prefix = "gemini" if cls is GeminiClient else "openai-compat"
    with pytest.raises(LLMError, match=f"^{prefix} call failed: boom$") as caught:
        client.chat_rich(**args)
    assert caught.value.__cause__ is error
    sdk.error = None
    with pytest.raises(LLMError, match="^empty response$"):
        client.chat_rich(**args)


@pytest.mark.parametrize("options", [{}, {"thinking_effort": "medium"}, {"disable_thinking_kwargs": False}])
def test_openai_rich_preserves_text_request_fields_and_orders_images(fake_config, options):
    from base64 import b64encode

    requests = []

    def create(**request):
        requests.append(request)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])

    sdk = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    client = _rich_client(OpenAICompatClient, fake_config, client_factory=lambda **_: sdk, **options)
    args = _call_args()
    args["history"][0]["media_refs"] = ["never attach.png"]
    args["history"].append({"role": "assistant", "text": "b"})
    assert client.chat(**args) == client.chat_rich(**args, media=()) == "ok"
    plain, empty = requests
    assert empty == plain
    assert empty["messages"][-1] == {"role": "user", "content": "c"}

    images = [_rich_image(bytearray(b"first")), _rich_image(memoryview(b"second"), "image/jpeg")]
    assert client.chat_rich(**args, media=images) == "ok"
    rich = requests[-1]
    assert rich.keys() == plain.keys()
    assert {key: value for key, value in rich.items() if key != "messages"} == {
        key: value for key, value in plain.items() if key != "messages"
    }
    assert rich["messages"][:-1] == [
        {"role": "system", "content": "S"}, {"role": "user", "content": "a"},
        {"role": "assistant", "content": "b"},
    ]
    assert rich["messages"][-1] == {"role": "user", "content": [
        {"type": "text", "text": "c"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64encode(b"first").decode("ascii")}},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64encode(b"second").decode("ascii")}},
    ]}
    assert isinstance(images[0]["data"], bytearray) and isinstance(images[1]["data"], memoryview)


def _invoke_chat(client, rich, args):
    if rich:
        return client.chat_rich(**args, media=(_rich_image(),))
    return client.chat(**args)


@pytest.mark.parametrize("rich", [False, True])
@pytest.mark.parametrize(("effort", "budget"), [("none", 0), ("low", 1024), ("medium", 4096), ("high", 8192)])
def test_gemini_main_chat_request(rich, effort, budget):
    sdk = _RecordingSDK()
    client = GeminiClient(api_key="k", model="m", client_factory=lambda **_: sdk)
    client.configure_main_chat(thinking_effort=effort, reasoning_debug=True)
    assert _invoke_chat(client, rich, _call_args()) == "ok"
    assert sdk.config.system_instruction == "S"
    assert sdk.config.thinking_config.thinking_budget == budget
    assert sdk.config.thinking_config.include_thoughts is False
    assert [c.parts[0].text for c in sdk.contents] == ["a", "c"]


@pytest.mark.parametrize("rich", [False, True])
@pytest.mark.parametrize("effort", ["none", "low", "medium", "high"])
def test_openai_main_chat_request(rich, effort):
    requests = []

    def create(**kwargs):
        requests.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])

    sdk = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    client = OpenAICompatClient(
        api_key="k", model="m", client_factory=lambda **_: sdk, disable_thinking_kwargs=False,
    )
    client.configure_main_chat(thinking_effort=effort, reasoning_debug=False)
    assert _invoke_chat(client, rich, _call_args()) == "ok"
    [request] = requests
    messages = request.pop("messages")
    assert messages[:2] == [{"role": "system", "content": "S"}, {"role": "user", "content": "a"}]
    expected = {"model": "m", "reasoning_effort": effort}
    if effort == "none":
        expected["extra_body"] = {"thinking": {"type": "disabled"}}
    assert request == expected
    assert client.thinking_effort is None and client.disable_thinking_kwargs is False


@pytest.mark.parametrize("cls", [GeminiClient, OpenAICompatClient])
@pytest.mark.parametrize("rich", [False, True])
def test_configuring_main_chat_leaves_unbound_worker_disabled(cls, rich):
    sdk = _RecordingSDK()
    worker = cls(api_key="k", model="worker", client_factory=lambda **_: sdk)
    main = cls(api_key="k", model="main")
    main.configure_main_chat(thinking_effort="high", reasoning_debug=True)
    assert _invoke_chat(worker, rich, _call_args()) == "ok"
    if cls is GeminiClient:
        assert sdk.config.thinking_config.thinking_budget == 0
        assert sdk.config.thinking_config.include_thoughts is False
    else:
        assert sdk.reasoning_effort == "none"
        assert sdk.extra_body == {"thinking": {"type": "disabled"}}


@pytest.mark.parametrize("cls", [GeminiClient, OpenAICompatClient])
def test_main_chat_binding_is_optional_and_validated(cls):
    assert not hasattr(ChatClient, "configure_main_chat")
    assert not hasattr(FakeClient, "configure_main_chat")
    client = cls(api_key="k", model="m")
    with pytest.raises(ConfigError, match="main_chat_thinking_effort"):
        client.configure_main_chat(thinking_effort="typo", reasoning_debug=False)
    with pytest.raises(ConfigError, match="reasoning_debug"):
        client.configure_main_chat(thinking_effort="low", reasoning_debug="false")


@pytest.mark.parametrize("cls", [GeminiClient, OpenAICompatClient])
@pytest.mark.parametrize("rich", [False, True])
@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("thought_only", [False, True])
def test_response_reasoning_is_debug_only(cls, rich, debug, thought_only, caplog):
    secret = "private-thought-marker"
    visible = " 回复\n原样 "
    if cls is GeminiClient:
        parts = [SimpleNamespace(thought=True, text=secret)]
        if not thought_only:
            parts.insert(0, SimpleNamespace(text=" 回复\n"))
            parts.append(SimpleNamespace(thought=False, text="原样 "))
        candidate = SimpleNamespace(content=SimpleNamespace(parts=parts))
        response = SimpleNamespace(candidates=[candidate], text="unsafe aggregate: " + secret)
        sdk = SimpleNamespace(models=SimpleNamespace(generate_content=lambda **_: response))
    else:
        message = SimpleNamespace(content=None if thought_only else visible, reasoning_content=secret)
        response = SimpleNamespace(choices=[SimpleNamespace(message=message)])
        sdk = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_: response)))

    client = cls(api_key="k", model="m", client_factory=lambda **_: sdk)
    client.configure_main_chat(thinking_effort="low", reasoning_debug=debug)
    args = _call_args()
    with caplog.at_level(logging.DEBUG, logger="app.llm"):
        if thought_only:
            with pytest.raises(LLMError, match="^empty response$") as caught:
                _invoke_chat(client, rich, args)
            assert caught.value.kind == "empty_response"
        else:
            assert _invoke_chat(client, rich, args) == visible
    assert args == _call_args()
    assert "unsafe aggregate" not in caplog.text
    levels = [record.levelno for record in caplog.records if secret in record.getMessage()]
    assert levels == ([logging.DEBUG] if debug else [])


@pytest.mark.parametrize("parts", [[], [SimpleNamespace(thought=True, text="internal")]])
def test_gemini_direct_parts_never_fall_back_to_aggregate_text(parts):
    response = SimpleNamespace(parts=parts, text="internal")
    sdk = SimpleNamespace(models=SimpleNamespace(generate_content=lambda **_: response))
    client = GeminiClient(api_key="k", model="m", client_factory=lambda **_: sdk)
    client.configure_main_chat(thinking_effort="none", reasoning_debug=False)
    with pytest.raises(LLMError, match="^empty response$") as caught:
        client.chat(**_call_args())
    assert caught.value.kind == ""


def test_rich_media_is_not_logged_or_written_to_rawlog(fake_config, tmp_path, caplog):
    from app.rawlog import RawLog, RawLogError

    with caplog.at_level(logging.DEBUG):
        for cls in (GeminiClient, OpenAICompatClient):
            sdk = _RecordingSDK()
            client = _rich_client(cls, fake_config, client_factory=lambda **_: sdk)
            assert client.chat_rich(**_call_args(), media=(_rich_image(),)) == "ok"
    for marker in ("base64,", "data:"):
        assert marker not in caplog.text
        assert all(marker not in record.getMessage() for record in caplog.records)

    log = RawLog(tmp_path / "raw_logs.jsonl", clock=lambda: 1)
    with pytest.raises(RawLogError, match="^Base64 data is not allowed in raw logs$"):
        log.append("user", "data:image/png;base64,AAAA")
    assert not log.path.exists()


def test_fake_rich_calls_share_response_cursor_with_chat():
    client = FakeClient(("text", "rich", "last"))
    args = _call_args()
    image = (_rich_image(),)
    assert client.capabilities == frozenset()
    assert client.chat(**args) == "text"
    assert client.chat_rich(**args, media=image) == "rich"
    assert client.chat(**args) == "last"
    assert client.call_log == [("S", tuple(args["history"]), "c")] * 2
    assert client.rich_calls == [("S", tuple(args["history"]), image, "c")]
    assert client.rich_calls[0][2] is image
    with pytest.raises(LLMError, match="^fake responses exhausted$"):
        client.chat_rich(**args, media=image)
    assert client.calls == 4 and len(client.rich_calls) == 1 and len(client.call_log) == 2


# ---------------------------------------------------------------------------
# main_chat_web_search: opt-in server-side search for the OpenAI-compatible main chat client
# ---------------------------------------------------------------------------

def _openai_compat_with_recorded_create(fake_config, **kwargs):
    sdk = _RecordingSDK()
    captured = {}

    def create(**call):
        captured.update(call)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])

    sdk.chat.completions.create = create
    client = OpenAICompatClient(
        api_key=fake_config.api_keys.gemini, model=fake_config.models.main_chat,
        disable_thinking_kwargs=False, client_factory=lambda **kw: sdk, **kwargs,
    )
    return client, captured


def test_openai_compat_web_search_off_by_default_keeps_request_body_unchanged(fake_config):
    client, captured = _openai_compat_with_recorded_create(fake_config)
    assert client.web_search is False
    assert client.web_search_form == "web_search_options"
    assert client.chat(**_call_args()) == "ok"
    assert "tools" not in captured
    assert "web_search_options" not in captured
    assert set(captured) == {"model", "messages"}


def test_openai_compat_web_search_on_uses_web_search_options_by_default(fake_config):
    client, captured = _openai_compat_with_recorded_create(fake_config, web_search=True)
    assert client.web_search_form == "web_search_options"
    assert client.chat(**_call_args()) == "ok"
    # Default wire form: the measured-working {"web_search_options": {}}.
    assert captured["web_search_options"] == {}
    assert "tools" not in captured
    # Search rides alongside, never instead of, the thinking kwargs.
    assert "reasoning_effort" not in captured


def test_openai_compat_web_search_openai_tools_form_is_explicit_opt_in(fake_config):
    client, captured = _openai_compat_with_recorded_create(
        fake_config, web_search=True, web_search_form="openai_tools",
    )
    assert client.web_search_form == "openai_tools"
    assert client.chat(**_call_args()) == "ok"
    assert captured["tools"] == [{"type": "web_search"}]
    assert "web_search_options" not in captured


@pytest.mark.parametrize("web_search", [False, True])
def test_openai_main_chat_web_search_rides_alongside_thinking(fake_config, web_search):
    client, captured = _openai_compat_with_recorded_create(fake_config, web_search=web_search)
    client.configure_main_chat(thinking_effort="low", reasoning_debug=False)
    assert client.chat(**_call_args()) == "ok"
    assert captured["reasoning_effort"] == "low"
    if web_search:
        assert captured["web_search_options"] == {}
    else:
        # Closed state: the main-chat request body keeps exactly the pre-patch keys.
        assert set(captured) == {"model", "messages", "reasoning_effort"}
    assert "tools" not in captured


def test_openai_compat_web_search_form_is_ignored_when_search_is_off(fake_config):
    for form in ("web_search_options", "openai_tools"):
        client, captured = _openai_compat_with_recorded_create(
            fake_config, web_search=False, web_search_form=form,
        )
        assert client.chat(**_call_args()) == "ok"
        assert set(captured) == {"model", "messages"}


def test_openai_compat_web_search_form_rejects_unknown_value(fake_config):
    for bad in ("tools", "", "WEB_SEARCH_OPTIONS", None):
        with pytest.raises(ConfigError, match="web_search_form"):
            _openai_compat_with_recorded_create(fake_config, web_search=True, web_search_form=bad)


def test_openai_compat_web_search_is_normalized_to_bool(fake_config):
    client, _ = _openai_compat_with_recorded_create(fake_config, web_search=1)
    assert client.web_search is True
    client, _ = _openai_compat_with_recorded_create(fake_config, web_search="")
    assert client.web_search is False


def test_openai_compat_web_search_does_not_touch_fallback_or_workers(fake_config):
    # build_fallback_client must never forward the main-chat search flag, even when the main
    # chat slot has it on.
    from dataclasses import replace as _replace

    from app.llm import build_fallback_client

    config = _replace(
        fake_config,
        models=_replace(fake_config.models, main_chat_web_search=True),
        fallback=_replace(fake_config.fallback, enabled=True, protocol="openai", api_key="k", model="m", endpoint="https://x"),
    )
    fallback = build_fallback_client(config)
    assert isinstance(fallback, OpenAICompatClient) and fallback.web_search is False
    assert fallback.web_search_form == "web_search_options"


# ===========================================================================
# A-13 / A-21 追加用例（2026-12-21 验收补测；基线全文保留，用例名前缀隔离）
# ===========================================================================

import logging
import threading
from types import SimpleNamespace

import pytest

from app.llm import LLMError, OpenAICompatClient, main_chat_call_context


def _a13_call_args():
    return dict(system_instruction="S", history=[{"role": "user", "text": "a"}], user_text="c")


_A13_BASELINE_MESSAGES = [
    {"role": "system", "content": "S"},
    {"role": "user", "content": "a"},
    {"role": "user", "content": "c"},
]
_A13_BASELINE_NON_STREAM_CALL = {
    "model": "m",
    "messages": _A13_BASELINE_MESSAGES,
    "reasoning_effort": "none",
    "extra_body": {"thinking": {"type": "disabled"}},
}


def _a13_non_stream_response(reasoning="__absent__"):
    message = SimpleNamespace(content="ok")
    if reasoning != "__absent__":
        message.reasoning_content = reasoning
    return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)


def _a13_queued_sdk(responses):
    calls = []
    queue = list(responses)

    def create(**call):
        calls.append(call)
        return queue.pop(0)

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), calls


def test_a13_openai_compat_reasoning_flag_tracks_non_stream_turns():
    sdk, calls = _a13_queued_sdk([
        _a13_non_stream_response("private-thought"),
        _a13_non_stream_response(),          # field absent
        _a13_non_stream_response(""),        # empty string
        _a13_non_stream_response("again"),
    ])
    client = OpenAICompatClient(api_key="k", model="m", client_factory=lambda **_: sdk)
    assert client.last_reasoning_seen is False

    for expected in (True, False, False, True):
        assert client.chat(**_a13_call_args()) == "ok"
        assert client.last_reasoning_seen is expected

    # The observation must not alter the request body in any turn.
    assert calls == [_A13_BASELINE_NON_STREAM_CALL] * 4


def test_a13_openai_compat_reasoning_flag_resets_between_turns():
    sdk, _ = _a13_queued_sdk([_a13_non_stream_response("t"), _a13_non_stream_response()])
    client = OpenAICompatClient(api_key="k", model="m", client_factory=lambda **_: sdk)
    client.chat(**_a13_call_args())
    assert client.last_reasoning_seen is True
    client.chat(**_a13_call_args())
    assert client.last_reasoning_seen is False


def test_a13_openai_compat_reasoning_flag_is_read_only():
    client = OpenAICompatClient(api_key="k", model="m")
    assert client.last_reasoning_seen is False
    with pytest.raises(AttributeError):
        client.last_reasoning_seen = True


def _a13_stream_chunk(content=None, reasoning="__absent__"):
    delta = SimpleNamespace(content=content)
    if reasoning != "__absent__":
        delta.reasoning_content = reasoning
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)


def test_a13_openai_compat_reasoning_flag_tracks_stream_turns():
    turns = [
        [_a13_stream_chunk("o", "private-thought"), _a13_stream_chunk("k")],
        [_a13_stream_chunk("o"), _a13_stream_chunk("k", "")],
        [_a13_stream_chunk("o", "again"), _a13_stream_chunk("k")],
    ]
    sdk, calls = _a13_queued_sdk(turns)
    client = OpenAICompatClient(api_key="k", model="m", client_factory=lambda **_: sdk)
    client.configure_main_chat(thinking_effort="low", reasoning_debug=False, stream_cancel=True)

    for expected in (True, False, True):
        with main_chat_call_context(cancel=threading.Event()):
            assert client.chat(**_a13_call_args()) == "ok"
        assert client.last_reasoning_seen is expected

    assert [set(call) for call in calls] == [
        {"model", "messages", "reasoning_effort", "stream", "stream_options"},
    ] * 3
    assert all(call["messages"] == _A13_BASELINE_MESSAGES for call in calls)
    assert all(call["reasoning_effort"] == "low" for call in calls)


def test_a13_openai_compat_reasoning_flag_ignores_non_stream_reasoning_debug_off(caplog):
    sdk, _ = _a13_queued_sdk([_a13_non_stream_response("private-thought-marker")])
    client = OpenAICompatClient(api_key="k", model="m", client_factory=lambda **_: sdk)
    client.configure_main_chat(thinking_effort="none", reasoning_debug=False)
    with caplog.at_level(logging.DEBUG, logger="app.llm"):
        assert client.chat(**_a13_call_args()) == "ok"
    assert client.last_reasoning_seen is True
    assert "private-thought-marker" not in caplog.text


# --------------------------------------------------------------------------- A-21
# 后台通道收到 "requires adaptive thinking" 类 400 时，一次性降级为
# 「只带 reasoning_effort=low、不带 extra_body.thinking.type=disabled」并重试恰好一次。


class _A21BadRequest(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.status_code = 400


def _a21_adaptive_thinking_400():
    return _A21BadRequest(
        "Error code: 400 - {'error': {'message': 'requires adaptive thinking; "
        "reasoning effort none is not allowed (2013)'}}"
    )


def _a21_raising_sdk(responses):
    calls = []
    queue = list(responses)

    def create(**call):
        calls.append(call)
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), calls


def test_a21_background_adaptive_thinking_400_downgrades_once():
    sdk, calls = _a21_raising_sdk([
        _a21_adaptive_thinking_400(),
        _a13_non_stream_response(),
        _a13_non_stream_response(),
    ])
    client = OpenAICompatClient(
        api_key="k", model="m", disable_thinking_kwargs=True, client_factory=lambda **_: sdk,
    )
    assert client.chat(**_a13_call_args()) == "ok"

    assert len(calls) == 2
    assert calls[0]["reasoning_effort"] == "none"
    assert calls[0]["extra_body"] == {"thinking": {"type": "disabled"}}
    assert calls[1]["reasoning_effort"] == "low"
    assert "extra_body" not in calls[1]
    assert calls[1]["messages"] == _A13_BASELINE_MESSAGES
    assert calls[1]["model"] == "m"

    # Sticky: the next turn keeps the downgraded form and sends exactly one request.
    assert client.chat(**_a13_call_args()) == "ok"
    assert len(calls) == 3
    assert calls[2]["reasoning_effort"] == "low"
    assert "extra_body" not in calls[2]


def test_a21_background_adaptive_thinking_400_retries_only_once():
    sdk, calls = _a21_raising_sdk([_a21_adaptive_thinking_400(), _a21_adaptive_thinking_400()])
    client = OpenAICompatClient(
        api_key="k", model="m", disable_thinking_kwargs=True, client_factory=lambda **_: sdk,
    )
    with pytest.raises(LLMError):
        client.chat(**_a13_call_args())
    assert len(calls) == 2
    assert calls[1]["reasoning_effort"] == "low"
    assert "extra_body" not in calls[1]


def test_a21_main_chat_adaptive_thinking_400_downgrades_to_low_floor_and_retries_once():
    sdk, calls = _a21_raising_sdk([
        _a21_adaptive_thinking_400(),
        _a13_non_stream_response(),
        _a13_non_stream_response(),
    ])
    client = OpenAICompatClient(
        api_key="k", model="m", disable_thinking_kwargs=False, client_factory=lambda **_: sdk,
    )
    client.configure_main_chat(thinking_effort="none", reasoning_debug=False)
    assert client.chat(**_a13_call_args()) == "ok"
    assert len(calls) == 2
    assert calls[0]["reasoning_effort"] == "none"
    assert calls[1]["reasoning_effort"] == "low"
    assert "extra_body" not in calls[1]
    # Sticky floor: next turn directly uses low instead of none.
    assert client.chat(**_a13_call_args()) == "ok"
    assert len(calls) == 3
    assert calls[2]["reasoning_effort"] == "low"
    assert "extra_body" not in calls[2]


# --------------------------------------------------------------------------- A-21 (thinking tier)
# 后台 Worker 思考档位可配：默认 ``none`` 逐字节保持现状；``low``/``medium``/``high``
# 只带 ``reasoning_effort``，不再带 ``extra_body.thinking.type=disabled``。


def _a21_tier_config(cfg, tier):
    return replace(cfg, models=replace(cfg.models, background_thinking_effort=tier))


def test_a21_background_kwargs_default_tier_adds_no_key(fake_config):
    kwargs = background_openai_kwargs(fake_config)
    assert "thinking_effort" not in kwargs
    assert kwargs["disable_thinking_kwargs"] is True

    # A legacy config object whose models block predates the field behaves identically.
    legacy = SimpleNamespace(
        background_api=fake_config.background_api,
        api_keys=fake_config.api_keys,
        endpoints=fake_config.endpoints,
        models=SimpleNamespace(
            main_chat=fake_config.models.main_chat,
            fast_worker_a=fake_config.models.fast_worker_a,
            main_chat_protocol=fake_config.models.main_chat_protocol,
        ),
    )
    assert background_openai_kwargs(legacy) == kwargs


@pytest.mark.parametrize("tier", ["low", "medium", "high"])
def test_a21_background_kwargs_tier_adds_thinking_effort(fake_config, tier):
    kwargs = background_openai_kwargs(_a21_tier_config(fake_config, tier))
    assert kwargs["thinking_effort"] == tier
    assert kwargs["disable_thinking_kwargs"] is True


def test_a21_background_tier_none_request_body_unchanged(fake_config):
    sdk, calls = _a21_raising_sdk([_a13_non_stream_response()])
    client = OpenAICompatClient(
        **background_openai_kwargs(fake_config), client_factory=lambda **_: sdk,
    )
    assert client.chat(**_a13_call_args()) == "ok"
    assert len(calls) == 1
    assert calls[0]["reasoning_effort"] == "none"
    assert calls[0]["extra_body"] == {"thinking": {"type": "disabled"}}


def test_a21_background_tier_low_request_body_has_no_thinking_off(fake_config):
    sdk, calls = _a21_raising_sdk([_a13_non_stream_response()])
    client = OpenAICompatClient(
        **background_openai_kwargs(_a21_tier_config(fake_config, "low")),
        client_factory=lambda **_: sdk,
    )
    assert client.chat(**_a13_call_args()) == "ok"
    assert len(calls) == 1
    assert calls[0]["reasoning_effort"] == "low"
    assert "extra_body" not in calls[0]


def test_a21_background_tier_low_never_triggers_adaptive_fallback(fake_config):
    sdk, calls = _a21_raising_sdk([_a21_adaptive_thinking_400(), _a13_non_stream_response()])
    client = OpenAICompatClient(
        **background_openai_kwargs(_a21_tier_config(fake_config, "low")),
        client_factory=lambda **_: sdk,
    )
    with pytest.raises(LLMError):
        client.chat(**_a13_call_args())
    assert len(calls) == 1
