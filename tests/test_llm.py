import ast
import inspect
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import ConfigError, load_config
from app.llm import ChatClient, FakeClient, GeminiClient, LLMError, OpenAICompatClient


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
    for cls in (GeminiClient, OpenAICompatClient, FakeClient):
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
