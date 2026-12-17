"""CC-06: per-task background schemas and object result slots.

The optional dynamic-mod hook is ``bind_background_client_factory(factory)``.
The factory accepts the existing ``json_schema``, ``result_key`` and ``tail``
keywords and returns a lazy client (or ``None``).  The legacy hook receiving a
single, statically configured client remains unchanged.
"""

import json
import logging
import subprocess
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest
import yaml

from app import llm, mod_host
from app.agy_schema import schema_allows_object_slot
from app.config import ConfigError, load_config
from app.llm import AgyCliClient, LLMError
from app.prompts import PURIFY_JSON_SCHEMA


def _schema(result_key="result", *, result_type="object"):
    slot = {"type": result_type}
    if result_type == "object":
        slot.update(additionalProperties=False, properties={"value": {"type": "string"}})
    elif result_type == "array":
        slot["items"] = {"type": "string"}
    return {
        "type": "object",
        "additionalProperties": False,
        "required": [result_key],
        "properties": {result_key: slot},
    }


def tmp_path_for(host):
    return host._root


@pytest.fixture
def host_config(tmp_path, example_yaml_path):
    raw = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
    raw["purify_backend"].update(
        kind="agy_cli", command="fake-agy", workdir=str(tmp_path / "agy-work"),
    )
    raw["models"].update(fast_worker_a="fake-model", fast_worker_a_effort="medium")
    raw["mod_host"]["enabled"] = True
    raw["async_worker"]["enabled"] = True
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return load_config(path, repo_root=tmp_path)


@pytest.fixture
def make_host(tmp_path, host_config, monkeypatch):
    monkeypatch.setattr(mod_host, "_last_bg_warning", {})

    def build(*, enabled=True):
        config = replace(host_config, mod_host=replace(host_config.mod_host, enabled=enabled))
        return mod_host.ModHost(tmp_path, config)

    return build


@pytest.fixture
def clean_mod_modules(monkeypatch):
    """Purge every ``mods`` entry before the test and again after it.

    The temporary mods are imported from ``tmp_path`` through the host's own finder; leaving them in
    ``sys.modules`` would make a later host reject a declaration whose cached spec does not match.
    """

    def names():
        return [name for name in sys.modules if name == "mods" or name.startswith("mods.")]

    for name in names():
        monkeypatch.delitem(sys.modules, name)
    yield
    for name in names():
        sys.modules.pop(name, None)


class _FakeAgy:
    """In-process subprocess fake; no executable, model, or network is used."""

    def __init__(self, monkeypatch, *structured_outputs):
        self.outputs = list(structured_outputs)
        self.calls = []
        monkeypatch.setattr(llm.subprocess, "run", self.run)

    def run(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        structured = self.outputs.pop(0) if self.outputs else {}
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({
                "type": "result", "status": "SUCCESS", "structured_output": structured,
            }, ensure_ascii=False),
            stderr="",
        )


def _chat(client, text="task input"):
    assert client is not None
    return client.chat(system_instruction="S", history=[], user_text=text)


def _direct_client(tmp_path, json_schema, result_key="result"):
    """A client built without any host-validated snapshot (the legacy, unvalidated path)."""
    return AgyCliClient(
        command="fake-agy", model="fake-model", effort="medium",
        workdir=str(tmp_path / "agy-work"), timeout_seconds=30, print_timeout="5m",
        json_schema=json_schema, result_key=result_key,
    )


def _warnings(caplog):
    return [record for record in caplog.records if record.levelno >= logging.WARNING]


def _sent_schema(call):
    argv, _ = call
    return json.loads(argv[argv.index("--json-schema") + 1])


def test_dynamic_factory_builds_independent_cards_and_unwraps_nested_object(make_host, monkeypatch):
    host = make_host()
    bindings = []
    host._modules["digest"] = SimpleNamespace(
        bind_background_client_factory=lambda factory: bindings.append(factory),
    )
    host._bind_background_models()
    assert len(bindings) == 1

    first_schema = _schema("night", result_type="object")
    second_schema = _schema("mood", result_type="object")
    second_schema["properties"]["mood"]["properties"]["level"] = {"type": "integer"}
    first = bindings[0](json_schema=first_schema, result_key="night", tail="night tail")
    second = bindings[0](json_schema=second_schema, result_key="mood")
    expected = {"value": "客观近况", "nested": {"items": [1, 2]}}
    other = {"value": "平静", "level": 2}
    fake = _FakeAgy(monkeypatch, {"night": expected}, {"mood": other})

    assert json.loads(_chat(first, "night card")) == expected
    assert json.loads(_chat(second, "mood card")) == other
    assert [call[1]["input"] for call in fake.calls] == [
        json.dumps({"event": "user", "message": {"content": "S\n\nnight card\n\nnight tail"}}, ensure_ascii=False) + "\n",
        json.dumps({"event": "user", "message": {"content": "S\n\nmood card"}}, ensure_ascii=False) + "\n",
    ]
    assert [_sent_schema(call) for call in fake.calls] == [first_schema, second_schema]
    assert first is not second and first._json_schema is not second._json_schema
    assert first._result_key == "night" and second._result_key == "mood"


@pytest.mark.parametrize(("result_type", "value"), [
    ("string", "legacy text"),
    ("array", ["one", {"two": 2}]),
])
def test_non_facts_string_and_array_results_remain_compatible(
    make_host, monkeypatch, result_type, value,
):
    client = make_host().background_client(
        "legacy", json_schema=_schema("result", result_type=result_type), result_key="result",
    )
    _FakeAgy(monkeypatch, {"result": value})
    assert json.loads(_chat(client)) == value


def test_facts_object_is_still_bad_output_even_with_dynamic_factory(make_host, monkeypatch):
    clients = []
    host = make_host()
    host._modules["dynamic"] = SimpleNamespace(bind_background_client_factory=clients.append)
    host._bind_background_models()
    client = clients[0](json_schema=PURIFY_JSON_SCHEMA, result_key="facts")
    _FakeAgy(monkeypatch, {"facts": {"fact": "must not become one fact"}})

    with pytest.raises(LLMError) as caught:
        _chat(client)
    assert caught.value.kind == "bad_output"


def _circular_schema():
    recursive = _schema()
    recursive["properties"]["result"]["properties"]["value"] = recursive
    return recursive


def _too_deep_schema():
    # The limit sample declares a real ``result`` slot, so it is rejected by the depth limit itself
    # and not by the host's "result slot is not declared" pre-check.
    too_deep = _schema()
    current = too_deep
    for _ in range(40):
        child = {"type": "object", "additionalProperties": False, "properties": {}}
        current["properties"]["child"] = child
        current = child
    return too_deep


def _too_many_properties_schema():
    too_many_properties = _schema()
    too_many_properties["properties"]["result"]["properties"] = {
        f"field_{index}": {"type": "string"} for index in range(257)
    }
    return too_many_properties


# Builders are keyed by id and only invoked inside the test body: a self-referential card must never
# exist while pytest is collecting (id generation and reporting must not have to traverse it).
_INVALID_CARD_BUILDERS = {
    "not_an_object": lambda: [],
    "array_root": lambda: {"type": "array", "items": {"type": "string"}},
    "slot_not_a_schema_object": lambda: {"type": "object", "properties": {"result": []}},
    "reference": lambda: {"type": "object", "properties": {"result": {"$ref": "#/definitions/result"}}},
    "unsupported_type": lambda: {
        "type": "object", "additionalProperties": False,
        "properties": {"result": {"type": "imaginary"}},
    },
    "circular": _circular_schema,
    "too_deep": _too_deep_schema,
    "too_many_properties": _too_many_properties_schema,
}


def _invalid_schemas():
    return [build() for build in _INVALID_CARD_BUILDERS.values()]


def _host_rejected_cards():
    """Cards the host must reject outright once the schema validator is unusable."""
    return [
        pytest.param(_schema(), id="valid_card"),
        pytest.param(
            {"type": "object", "properties": {"result": {"type": "object"}}, "required": "x"},
            id="illegal_card",
        ),
    ]


def _pattern_card(pattern):
    card = _schema()
    card["properties"]["result"]["properties"]["value"]["pattern"] = pattern
    return card


def _required_card(required):
    card = _schema()
    card["required"] = required
    return card


def _compact_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _argv_overflow_card(target_bytes=32000):
    """A fully legal card whose escaped command line still exceeds the Windows argv ceiling."""
    card = _schema()
    card["properties"]["result"]["properties"] = {
        f"f{index}": {"type": "string"} for index in range(250)
    }
    card["description"] = ""
    card["description"] = "x" * (target_bytes - _compact_size(card))
    return card


@pytest.mark.parametrize("case", list(_INVALID_CARD_BUILDERS))
def test_invalid_card_is_rejected_before_model_or_workdir(
    make_host, monkeypatch, caplog, case,
):
    host = make_host()
    schema = _INVALID_CARD_BUILDERS[case]()

    def forbidden(*args, **kwargs):
        pytest.fail("invalid schema reached the model subprocess")

    monkeypatch.setattr(llm.subprocess, "run", forbidden)
    assert host.background_task_client("nightly", json_schema=schema, result_key="result") is None
    assert not (tmp_path_for(host) / "agy-work").exists()
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].getMessage() == (
        "mod_host: background client unavailable for nightly (schema)"
    )
    assert "private-result-slot" not in caplog.text


def test_invalid_dynamic_card_does_not_block_valid_cards(make_host, monkeypatch, caplog):
    host = make_host()
    monkeypatch.setattr(llm.subprocess, "run", lambda *args, **kwargs: pytest.fail("model started"))
    assert host.background_task_client("bad", json_schema={"type": "array"}, result_key="result") is None
    valid_schema = _schema()
    client = host.background_task_client("good", json_schema=valid_schema, result_key="result")
    _FakeAgy(monkeypatch, {"result": {"value": "still usable"}})
    assert json.loads(_chat(client)) == {"value": "still usable"}
    assert len([record for record in caplog.records if record.levelno == logging.WARNING]) == 1


def test_schema_warning_is_rate_limited_and_does_not_leak_schema(make_host, monkeypatch, caplog):
    host = make_host()
    now = [1000.0]
    # Patch the host's own ``time`` binding only; the stdlib clock stays untouched for the rest of
    # the process (logging, pytest internals and every other module keep the real one).
    monkeypatch.setattr(mod_host, "time", SimpleNamespace(time=lambda: now[0]))
    secret = "credential-" + "private-marker"
    bad_schema = {"type": "array", "description": secret}
    monkeypatch.setattr(llm.subprocess, "run", lambda *args, **kwargs: pytest.fail("model started"))

    assert host.background_task_client("first", json_schema=bad_schema, result_key="private-result-slot") is None
    now[0] += 599
    assert host.background_task_client("second", json_schema=bad_schema, result_key="private-result-slot") is None
    assert len(caplog.records) == 1
    now[0] += 1
    assert host.background_task_client("third", json_schema=bad_schema, result_key="private-result-slot") is None

    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert [record.getMessage() for record in warnings] == [
        "mod_host: background client unavailable for first (schema)",
        "mod_host: background client unavailable for third (schema)",
    ]
    assert secret not in caplog.text and "private-result-slot" not in caplog.text
    assert all(record.exc_info is None for record in warnings)


def _write_mod(tmp_path, name, source):
    path = tmp_path / "mods" / name / "__init__.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    declarations = tmp_path / "config" / "mods"
    declarations.mkdir(parents=True, exist_ok=True)
    (declarations / f"{name}.yaml").write_text(
        yaml.safe_dump({"enabled": True, "module": f"mods.{name}"}), encoding="utf-8",
    )


def test_binding_and_card_failures_are_isolated_across_mods(
    tmp_path, host_config, monkeypatch, caplog, clean_mod_modules,
):
    monkeypatch.setattr(mod_host, "_last_bg_warning", {})
    _write_mod(tmp_path, "bad_card", "def bind_background_client_factory(factory):\n"
                                      "    factory(json_schema={'type': 'array'}, result_key='secret-slot')\n")
    _write_mod(tmp_path, "bad_bind", "def bind_background_client_factory(factory):\n"
                                     "    raise RuntimeError('token=' + 'private-bind-' + '0123456789abcdef0123456789abcdef')\n")
    _write_mod(tmp_path, "good", "received = []\n"
                                 "def bind_background_client_factory(factory):\n"
                                 "    received.append(factory)\n")
    _write_mod(tmp_path, "static", "BACKGROUND_JSON_SCHEMA = {'type': 'object'}\n"
                                   "received = []\n"
                                   "def bind_background_client(client): received.append(client)\n")

    host = mod_host.ModHost(tmp_path, host_config)

    assert set(host.mods()) == {"bad_card", "bad_bind", "good", "static"}
    assert len(sys.modules["mods.good"].received) == 1
    assert isinstance(sys.modules["mods.static"].received[0], AgyCliClient)
    assert not (tmp_path / "agy-work").exists()
    messages = [record.getMessage() for record in caplog.records]
    assert "mod_host: background client unavailable for bad_card (schema)" in messages
    assert any("mods.bad_bind.bind_background_client_factory" in message for message in messages)
    assert "private-bind-" not in caplog.text and "secret-slot" not in caplog.text


@pytest.fixture
def worker_off_config(host_config):
    return replace(host_config, async_worker=replace(host_config.async_worker, enabled=False))


@pytest.mark.parametrize("hook", ["", "bind_background_client = False\n"], ids=["absent", "noncallable"])
def test_disabled_worker_skips_lazy_schema_without_callable_static_hook(
    tmp_path, worker_off_config, monkeypatch, caplog, clean_mod_modules, hook,
):
    _write_mod(tmp_path, "lazy", hook + """
reads = []
def __getattr__(name):
    if name == 'BACKGROUND_JSON_SCHEMA':
        reads.append(name)
        raise RuntimeError('unexpected schema read')
    raise AttributeError(name)
""")
    monkeypatch.setattr(mod_host, "AgyCliClient", lambda **kwargs: pytest.fail("client constructed"))
    fake = _FakeAgy(monkeypatch)
    caplog.set_level(logging.DEBUG)
    host = mod_host.ModHost(tmp_path, worker_off_config)
    assert set(host.mods()) == {"lazy"}
    module = sys.modules["mods.lazy"]
    assert module.reads == []

    host._bind_background_models()
    assert module.reads == []
    assert set(host.mods()) == {"lazy"}
    assert not fake.calls and not (tmp_path / "agy-work").exists()
    assert not caplog.records


def test_factory_lookup_failure_preserves_view_peer_and_other_mods(
    tmp_path, host_config, monkeypatch, caplog, clean_mod_modules,
):
    _write_mod(tmp_path, "broken", """
events = []
def __getattr__(name):
    if name == 'bind_background_client_factory':
        events.append('lookup')
        raise RuntimeError('private factory lookup detail')
    raise AttributeError(name)
def bind_view(view):
    events.append(('view', view))
def bind_peer(peer):
    events.append(('peer', peer))
""")
    _write_mod(tmp_path, "healthy", "received = []\nbind_background_client_factory = received.append\n")
    fake = _FakeAgy(monkeypatch)
    caplog.set_level(logging.DEBUG)
    host = mod_host.ModHost(tmp_path, host_config, view=SimpleNamespace())
    assert set(host.mods()) == {"broken", "healthy"}
    events = sys.modules["mods.broken"].events
    received = sys.modules["mods.healthy"].received
    lookup, (view_name, view), (peer_name, peer) = events
    assert (lookup, view_name, peer_name) == ("lookup", "view", "peer")
    assert isinstance(view, mod_host.ReadOnlyViewHandle)
    assert isinstance(peer, mod_host.Peer)
    assert len(received) == 1 and callable(received[0])

    host._bind_background_models()
    assert events == ["lookup", ("view", view), ("peer", peer), "lookup"]
    assert len(received) == 2 and all(map(callable, received))
    assert set(host.mods()) == {"broken", "healthy"}
    assert "private factory lookup detail" not in caplog.text
    assert "declaration for" not in caplog.text
    assert not fake.calls and not (tmp_path / "agy-work").exists()


def test_factory_execution_error_is_redacted_on_load_and_rebind(
    tmp_path, host_config, monkeypatch, caplog, clean_mod_modules,
):
    _write_mod(tmp_path, "broken", """
attempts = []
def bind_background_client_factory(factory):
    attempts.append(factory)
    raise RuntimeError('private factory execution detail')
""")
    _write_mod(tmp_path, "healthy", "received = []\nbind_background_client_factory = received.append\n")
    fake = _FakeAgy(monkeypatch)
    caplog.set_level(logging.DEBUG)
    host = mod_host.ModHost(tmp_path, host_config)

    def check_binding(count):
        assert set(host.mods()) == {"broken", "healthy"}
        attempts = sys.modules["mods.broken"].attempts
        received = sys.modules["mods.healthy"].received
        assert len(attempts) == len(received) == count
        assert all(map(callable, attempts + received))
        errors = [record for record in caplog.records if record.levelno == logging.ERROR]
        assert len(errors) == count
        assert all("mods.broken.bind_background_client_factory" in r.getMessage() for r in errors)
        assert all(r.exc_info is None for r in errors)
        assert "private factory execution detail" not in caplog.text
        assert not fake.calls and not (tmp_path / "agy-work").exists()

    check_binding(1)
    host._bind_background_models()
    check_binding(2)


def test_disabled_worker_skips_dynamic_binding_and_cards_without_side_effects(
    tmp_path, worker_off_config, monkeypatch, caplog, clean_mod_modules,
):
    _write_mod(tmp_path, "dynamic", "received = []\n"
                                   "def bind_background_client_factory(factory):\n"
                                   "    received.append(factory)\n")
    # Ignore neither background files nor directories, but avoid import-time bytecode writes.
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    before = set(tmp_path.rglob("*"))

    def forbidden(*args, **kwargs):
        pytest.fail("disabled worker reached dynamic validation, construction or model execution")

    monkeypatch.setattr(mod_host, "_validate_task_card", forbidden)
    monkeypatch.setattr(mod_host, "AgyCliClient", forbidden)
    monkeypatch.setattr(llm.subprocess, "run", forbidden)
    caplog.set_level(logging.DEBUG)
    host = mod_host.ModHost(tmp_path, worker_off_config)
    assert set(host.mods()) == {"dynamic"}
    module = sys.modules["mods.dynamic"]
    assert module.received == []
    host._bind_background_models()
    assert module.received == []
    for card in (_schema(), {"type": "array"}):
        assert host.background_task_client("dynamic", json_schema=card, result_key="result") is None
    assert not (tmp_path / "agy-work").exists()
    assert set(tmp_path.rglob("*")) == before
    assert not caplog.records


def test_disabled_worker_preserves_legacy_static_binding(
    tmp_path, worker_off_config, monkeypatch, clean_mod_modules,
):
    _write_mod(tmp_path, "legacy", "BACKGROUND_JSON_SCHEMA = {'type': 'object'}\n"
                                  "received = []\n"
                                  "def bind_background_client(client): received.append(client)\n")
    fake = _FakeAgy(monkeypatch, {"ideas": ["legacy"]})
    host = mod_host.ModHost(tmp_path, worker_off_config)
    clients = sys.modules["mods.legacy"].received
    assert len(clients) == 1 and isinstance(clients[0], AgyCliClient)
    host._bind_background_models()
    assert len(clients) == 2 and isinstance(clients[1], AgyCliClient)
    assert not fake.calls and not (tmp_path / "agy-work").exists()
    assert json.loads(_chat(clients[1])) == ["legacy"]
    assert len(fake.calls) == 1


def test_disabled_dynamic_host_has_no_probe_construction_io_or_logs(tmp_path, host_config, monkeypatch, caplog):
    class DisabledConfig:
        mod_host = replace(host_config.mod_host, enabled=False)

        def __getattr__(self, name):
            pytest.fail(f"disabled host probed config: {name}")

    monkeypatch.setattr(mod_host, "AgyCliClient", lambda **kwargs: pytest.fail("client constructed"))
    monkeypatch.setattr(mod_host, "time", SimpleNamespace(time=lambda: pytest.fail("warning clock read")))
    monkeypatch.setattr(llm.subprocess, "run", lambda *args, **kwargs: pytest.fail("model started"))
    monkeypatch.setattr(mod_host, "_import_mod", lambda *args: pytest.fail("mod imported"))
    host = mod_host.ModHost(tmp_path, DisabledConfig())
    host._modules["disabled"] = SimpleNamespace(
        bind_background_client_factory=lambda factory: pytest.fail("disabled factory bound"),
        bind_background_client=lambda client: pytest.fail("disabled static client bound"),
    )

    host._bind_background_models()
    assert host.background_task_client("x", json_schema=_schema(), result_key="result") is None
    assert host.mods() == {} and not caplog.records
    assert not (tmp_path / "agy-work").exists()


# --- CC-06 regression: an object result slot is only ever unlocked by a schema that validates ---


def test_unvalidated_illegal_card_cannot_unlock_object_slot(tmp_path, monkeypatch):
    illegal = {"type": "object", "properties": {"result": {"type": "object"}}, "required": "x"}
    client = _direct_client(tmp_path, illegal)
    fake = _FakeAgy(monkeypatch, {"result": {}})

    with pytest.raises(LLMError) as caught:
        _chat(client)
    assert caught.value.kind == "bad_output"
    assert len(fake.calls) == 1


def test_unvalidated_illegal_card_still_accepts_str_and_list(tmp_path, monkeypatch):
    illegal = {"type": "object", "properties": {"result": {"type": "object"}}, "required": "x"}
    for value in ("legacy text", ["one", {"two": 2}]):
        client = _direct_client(tmp_path, illegal)
        _FakeAgy(monkeypatch, {"result": value})
        assert json.loads(_chat(client)) == value


def test_direct_client_with_valid_card_still_unwraps_object(tmp_path, monkeypatch):
    client = _direct_client(tmp_path, _schema())
    _FakeAgy(monkeypatch, {"result": {"value": "direct"}})
    assert json.loads(_chat(client)) == {"value": "direct"}


def test_tampered_host_card_cannot_unlock_object_slot(make_host, monkeypatch, caplog):
    host = make_host()
    client = host.background_task_client("nightly", json_schema=_schema(), result_key="result")
    assert client is not None and isinstance(client._validated_schema, dict)
    # A mod holding the factory client may still corrupt both schema sources in place before the call.
    client._json_schema["required"] = "x"
    client._validated_schema["required"] = "x"
    monkeypatch.setattr(llm.subprocess, "run", lambda *args, **kwargs: pytest.fail("model started"))

    with pytest.raises(LLMError) as caught:
        _chat(client)
    assert caught.value.kind == "bad_output"
    assert not (tmp_path_for(host) / "agy-work").exists()
    assert _warnings(caplog) == []


def test_tampered_factory_card_cannot_unlock_object_slot(make_host, monkeypatch, caplog):
    host = make_host()
    clients = []
    host._modules["dynamic"] = SimpleNamespace(bind_background_client_factory=clients.append)
    host._bind_background_models()
    client = clients[0](json_schema=_schema("mood"), result_key="mood")
    assert client is not None and isinstance(client._validated_schema, dict)
    client._json_schema["required"] = "x"
    client._validated_schema["required"] = "x"
    monkeypatch.setattr(llm.subprocess, "run", lambda *args, **kwargs: pytest.fail("model started"))

    with pytest.raises(LLMError) as caught:
        _chat(client)
    assert caught.value.kind == "bad_output"
    assert not (tmp_path_for(host) / "agy-work").exists()
    assert _warnings(caplog) == []


def test_tampered_public_schema_is_ignored_in_favour_of_validated_snapshot(make_host, monkeypatch, caplog):
    host = make_host()
    card = _schema()
    client = host.background_task_client("nightly", json_schema=card, result_key="result")
    assert client is not None and client._json_schema is card
    client._json_schema["required"] = "x"  # in-place tampering after host validation
    expected = {"value": "still validated"}
    fake = _FakeAgy(monkeypatch, {"result": expected})

    assert json.loads(_chat(client)) == expected
    assert _sent_schema(fake.calls[0]) == _schema()
    assert _warnings(caplog) == []


def test_facts_slot_stays_list_only_even_when_card_declares_object(make_host, monkeypatch):
    host = make_host()
    card = _schema("facts", result_type="object")
    object_client = host.background_task_client("nightly", json_schema=card, result_key="facts")
    _FakeAgy(monkeypatch, {"facts": {"value": "must not become one fact"}})
    with pytest.raises(LLMError) as caught:
        _chat(object_client)
    assert caught.value.kind == "bad_output"

    list_client = host.background_task_client("nightly", json_schema=card, result_key="facts")
    _FakeAgy(monkeypatch, {"facts": ["one", "two"]})
    assert json.loads(_chat(list_client)) == ["one", "two"]


def test_validator_failure_at_call_time_locks_object_slot(make_host, monkeypatch, caplog):
    host = make_host()
    client = host.background_task_client("nightly", json_schema=_schema(), result_key="result")
    assert client is not None

    def unavailable(schema):
        raise ConfigError("agy json schema: validator offline")

    monkeypatch.setattr(llm, "validate_agy_schema", unavailable)
    monkeypatch.setattr(llm.subprocess, "run", lambda *args, **kwargs: pytest.fail("model started"))

    with pytest.raises(LLMError) as caught:
        _chat(client)
    assert caught.value.kind == "bad_output"
    assert not (tmp_path_for(host) / "agy-work").exists()
    assert _warnings(caplog) == []


@pytest.mark.parametrize("card", _host_rejected_cards())
def test_validator_returning_non_dict_cannot_unlock_object_slot(make_host, monkeypatch, caplog, card):
    host = make_host()
    monkeypatch.setattr(mod_host, "_agy_schema_validator", lambda: (lambda schema: ["not", "a", "dict"]))
    monkeypatch.setattr(mod_host, "AgyCliClient", lambda **kwargs: pytest.fail("client constructed"))
    monkeypatch.setattr(llm.subprocess, "run", lambda *args, **kwargs: pytest.fail("model started"))

    assert host.background_task_client("nightly", json_schema=card, result_key="result") is None
    assert not (tmp_path_for(host) / "agy-work").exists()
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].getMessage() == (
        "mod_host: background client unavailable for nightly (schema)"
    )


@pytest.mark.parametrize("card", _host_rejected_cards())
def test_missing_host_validator_leaves_object_slot_locked(make_host, monkeypatch, caplog, card):
    host = make_host()
    monkeypatch.setattr(mod_host, "_agy_schema_validator", lambda: None)
    monkeypatch.setattr(mod_host, "AgyCliClient", lambda **kwargs: pytest.fail("client constructed"))
    monkeypatch.setattr(llm.subprocess, "run", lambda *args, **kwargs: pytest.fail("model started"))

    assert host.background_task_client("nightly", json_schema=card, result_key="result") is None
    assert not (tmp_path_for(host) / "agy-work").exists()
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].getMessage() == (
        "mod_host: background client unavailable for nightly (schema)"
    )


def test_disabled_host_rejects_valid_and_invalid_cards_without_side_effects(make_host, monkeypatch, caplog):
    monkeypatch.setattr(mod_host, "AgyCliClient", lambda **kwargs: pytest.fail("client constructed"))
    monkeypatch.setattr(llm.subprocess, "run", lambda *args, **kwargs: pytest.fail("model started"))
    host = make_host(enabled=False)

    assert host.background_task_client("nightly", json_schema=_schema(), result_key="result") is None
    assert host.background_task_client("nightly", json_schema={"type": "array"}, result_key="result") is None
    assert host.background_task_client("nightly", json_schema=_pattern_card("[unclosed"), result_key="result") is None
    assert host.background_task_client(
        "nightly", json_schema=_required_card(["result", "result"]), result_key="result",
    ) is None
    assert host.background_task_client("nightly", json_schema=_argv_overflow_card(), result_key="result") is None
    assert host.background_client("nightly", json_schema=_schema(), result_key="result") is None
    assert not caplog.records
    assert not (tmp_path_for(host) / "agy-work").exists()


# --- CC-06 hardening: limits are the real rejection reason, illegal patterns never reach argv ---


def test_depth_and_property_limits_are_the_actual_rejection_reason():
    too_deep, too_many_properties = _invalid_schemas()[-2:]

    for card in (too_deep, too_many_properties):
        assert isinstance(card["properties"].get("result"), dict)

    with pytest.raises(ConfigError) as deep_error:
        llm.validate_agy_schema(too_deep)
    assert "nesting deeper than" in str(deep_error.value)

    with pytest.raises(ConfigError) as many_error:
        llm.validate_agy_schema(too_many_properties)
    assert "too many properties" in str(many_error.value)


@pytest.mark.parametrize(("first_width", "nodes"), [(247, 1000), (250, 1006)])
def test_type_lists_count_toward_schema_node_budget(first_width, nodes):
    def branch(width):
        return {
            "type": "object",
            "properties": {f"f{i}": {"type": ["string"]} for i in range(width)},
        }

    def count_containers(value):
        if isinstance(value, dict):
            return 1 + sum(map(count_containers, value.values()))
        if isinstance(value, list):
            return 1 + sum(map(count_containers, value))
        return 0

    card = {"type": "object", "properties": {"a": branch(first_width), "b": branch(250)}}
    assert _compact_size(card) < 32 * 1024
    assert count_containers(card) == nodes
    if nodes == 1000:
        assert llm.validate_agy_schema(card) == card
    else:
        with pytest.raises(ConfigError, match="too many nodes"):
            llm.validate_agy_schema(card)


def test_required_before_properties_rejects_oversized_map_without_copying():
    class GuardedProperties(dict):
        def __iter__(self):
            pytest.fail("oversized properties traversed before checking the entry limit")

        keys = items = values = copy = __iter__

    card = {
        "type": "object",
        "required": ["f0"],
        "additionalProperties": False,
        "properties": GuardedProperties({f"f{i}": {"type": "string"} for i in range(257)}),
    }
    with pytest.raises(ConfigError, match="too many properties"):
        llm.validate_agy_schema(card)

    card["properties"] = {f"f{i}": {"type": "string"} for i in range(256)}
    assert llm.validate_agy_schema(card) == card
    card["required"] = ["f256"]
    with pytest.raises(ConfigError, match="not declared in properties"):
        llm.validate_agy_schema(card)


@pytest.mark.parametrize("pattern", ["[unclosed", "(", "x" * 300])
def test_illegal_pattern_is_rejected_by_validator_and_host(
    make_host, monkeypatch, caplog, pattern,
):
    card = _pattern_card(pattern)
    with pytest.raises(ConfigError) as caught:
        llm.validate_agy_schema(card)
    assert "pattern" in str(caught.value)

    host = make_host()
    monkeypatch.setattr(llm.subprocess, "run", lambda *args, **kwargs: pytest.fail("model started"))
    assert host.background_task_client("nightly", json_schema=card, result_key="result") is None
    assert not (tmp_path_for(host) / "agy-work").exists()
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].getMessage() == (
        "mod_host: background client unavailable for nightly (schema)"
    )


@pytest.mark.parametrize(("required", "keyword"), [
    (["result"] + [f"field_{index}" for index in range(256)], "too many required entries"),
    (["result", "result"], "duplicate entry"),
])
def test_required_limits_and_duplicates_are_enforced(
    make_host, monkeypatch, caplog, required, keyword,
):
    card = _required_card(required)
    with pytest.raises(ConfigError) as caught:
        llm.validate_agy_schema(card)
    assert keyword in str(caught.value)

    host = make_host()
    monkeypatch.setattr(llm.subprocess, "run", lambda *args, **kwargs: pytest.fail("model started"))
    assert host.background_task_client("nightly", json_schema=card, result_key="result") is None
    assert not (tmp_path_for(host) / "agy-work").exists()
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].getMessage() == (
        "mod_host: background client unavailable for nightly (schema)"
    )


def test_overlong_command_line_is_rejected_before_any_io(make_host, monkeypatch, caplog):
    card = _argv_overflow_card()
    # The card itself is legal: the rejection must come from the escaped command-line ceiling.
    assert llm.validate_agy_schema(card) == card
    host = make_host()
    monkeypatch.setattr(llm.subprocess, "run", lambda *args, **kwargs: pytest.fail("model started"))
    client = host.background_task_client("nightly", json_schema=card, result_key="result")
    assert client is not None

    with pytest.raises(LLMError) as caught:
        _chat(client)
    assert caught.value.kind == "api_error"
    assert "command line" in str(caught.value)
    assert not (tmp_path_for(host) / "agy-work").exists()
    assert _warnings(caplog) == []


def test_call_time_validator_returning_non_dict_locks_object_slot(make_host, monkeypatch, caplog):
    host = make_host()
    client = host.background_task_client("nightly", json_schema=_schema(), result_key="result")
    assert client is not None
    monkeypatch.setattr(llm, "validate_agy_schema", lambda schema: ["not", "a", "dict"])
    monkeypatch.setattr(llm.subprocess, "run", lambda *args, **kwargs: pytest.fail("model started"))

    with pytest.raises(LLMError) as caught:
        _chat(client)
    assert caught.value.kind == "bad_output"
    assert not (tmp_path_for(host) / "agy-work").exists()
    assert _warnings(caplog) == []


# --- CC-06 regression: validation, construction and path preparation never leak or downgrade ---


def test_oversized_repetition_count_is_normalized_to_config_error(make_host, monkeypatch, caplog):
    # ``min`` is above ``max`` and above any supported repeat ceiling: the local ``re`` dialect must
    # reject it, and the shared validator has to normalize whatever it raises into ConfigError
    # instead of letting re.error / OverflowError / RecursionError escape into the host.
    card = _pattern_card("a{4294967296,4294967295}")

    with pytest.raises(ConfigError) as caught:
        llm.validate_agy_schema(card)
    assert "pattern" in str(caught.value)

    host = make_host()
    monkeypatch.setattr(llm.subprocess, "run", lambda *args, **kwargs: pytest.fail("model started"))
    assert host.background_task_client("nightly", json_schema=card, result_key="result") is None
    assert not (tmp_path_for(host) / "agy-work").exists()
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].getMessage() == (
        "mod_host: background client unavailable for nightly (schema)"
    )


def test_card_is_validated_before_any_full_serialization(make_host, monkeypatch, caplog):
    host = make_host()
    card = _schema()
    card["properties"]["result"]["properties"]["value"]["default"] = {"not", "json"}
    seen = []
    validator = mod_host._agy_schema_validator()
    assert callable(validator)

    def spy(schema):
        seen.append(schema)
        return validator(schema)

    monkeypatch.setattr(mod_host, "_agy_schema_validator", lambda: spy)
    monkeypatch.setattr(mod_host, "AgyCliClient", lambda **kwargs: pytest.fail("client constructed"))
    monkeypatch.setattr(llm.subprocess, "run", lambda *args, **kwargs: pytest.fail("model started"))

    # The bounded walk must reject the card itself: a full ``json.dumps`` of the original card would
    # raise before validation and is never attempted by the host.
    with pytest.raises(ConfigError) as caught:
        llm.validate_agy_schema(card)
    assert "not valid JSON" in str(caught.value)
    assert "not JSON serializable" not in str(caught.value)

    assert host.background_task_client("nightly", json_schema=card, result_key="result") is None
    assert seen == [card]
    assert not (tmp_path_for(host) / "agy-work").exists()
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].getMessage() == (
        "mod_host: background client unavailable for nightly (schema)"
    )


def test_construction_failure_never_downgrades_to_an_unvalidated_client(make_host, monkeypatch, caplog):
    host = make_host()
    attempts = []

    def failing(**kwargs):
        attempts.append(kwargs)
        raise TypeError("internal construction failure")

    monkeypatch.setattr(mod_host, "AgyCliClient", failing)
    monkeypatch.setattr(llm.subprocess, "run", lambda *args, **kwargs: pytest.fail("model started"))

    assert host.background_task_client("nightly", json_schema=_schema(), result_key="result") is None
    # Exactly one attempt, and it carried the host snapshot: an internal TypeError must never be
    # retried with the legacy signature (which would hand back an unvalidated card).
    assert len(attempts) == 1
    assert isinstance(attempts[0].get("validated_schema"), dict)
    assert not (tmp_path_for(host) / "agy-work").exists()
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].getMessage() == (
        "mod_host: background client unavailable for nightly (construct)"
    )


def test_workdir_preparation_failure_is_isolated(tmp_path, monkeypatch):
    blocked = tmp_path / "agy-work"
    blocked.write_text("not a directory", encoding="utf-8")
    client = AgyCliClient(
        command="fake-agy", model="fake-model", effort="medium",
        workdir=str(blocked), timeout_seconds=30, print_timeout="5m",
        json_schema=_schema(), result_key="result",
    )
    monkeypatch.setattr(llm.subprocess, "run", lambda *args, **kwargs: pytest.fail("model started"))

    with pytest.raises(LLMError) as caught:
        _chat(client)
    assert caught.value.kind == "api_error"
    assert "workdir" in str(caught.value)
    assert blocked.is_file()


def _non_bmp_overflow_card(target_bytes=32000):
    """A legal card whose non-BMP padding pushes the escaped command line over the UTF-16 ceiling."""
    card = _schema()
    card["properties"]["result"]["properties"] = {
        f"f{index}": {"type": "string"} for index in range(250)
    }
    card["description"] = ""
    base = _compact_size(card)
    emoji = "\U0001F600"  # 4 UTF-8 bytes, 2 UTF-16 code units
    count = 8
    card["description"] = emoji * count + "x" * (target_bytes - base - 4 * count)
    return card


def test_non_bmp_card_overflows_the_escaped_windows_command_line(make_host, monkeypatch, caplog):
    card = _non_bmp_overflow_card()
    # Legal for the validator (UTF-8 byte budget), yet over the escaped UTF-16 command-line ceiling.
    assert llm.validate_agy_schema(card) == card
    schema_json = json.dumps(card, ensure_ascii=False, separators=(",", ":"))
    units = len(subprocess.list2cmdline(["--json-schema", schema_json]).encode("utf-16-le")) // 2
    assert units > llm.MAX_ARGV_CHARS

    host = make_host()
    monkeypatch.setattr(llm.subprocess, "run", lambda *args, **kwargs: pytest.fail("model started"))
    client = host.background_task_client("nightly", json_schema=card, result_key="result")
    assert client is not None

    with pytest.raises(LLMError) as caught:
        _chat(client)
    assert caught.value.kind == "api_error"
    assert "command line" in str(caught.value)
    assert not (tmp_path_for(host) / "agy-work").exists()
    assert _warnings(caplog) == []


# --- CC-06 hardening: the validator's own contract (root, references, shapes, snapshot, slots) ---


@pytest.mark.parametrize("card", [
    {},
    {"properties": {"result": {"type": "object"}}},
    {"type": []},
])
def test_root_without_an_explicit_type_is_rejected(card):
    with pytest.raises(ConfigError) as caught:
        llm.validate_agy_schema(card)
    assert "type" in str(caught.value)


@pytest.mark.parametrize("card", [
    {"type": "array", "items": {"type": "string"}},
    {"type": "string"},
    {"type": ["object", "array"]},
])
def test_root_must_declare_type_object_exactly(card):
    with pytest.raises(ConfigError) as caught:
        llm.validate_agy_schema(card)
    assert 'root must declare type "object"' in str(caught.value)


@pytest.mark.parametrize("card", [
    {"type": "object", "$defs": {"result": {"type": "object"}}},
    {"type": "object", "$schema": "https://example.invalid/schema"},
    {"type": "object", "properties": {"result": {"type": "object", "$ref": "#/$defs/result"}}},
    {"type": "object", "properties": {"result": {"type": "array", "items": {"$ref": "#/x"}}}},
])
def test_references_are_rejected_at_every_level(card):
    with pytest.raises(ConfigError) as caught:
        llm.validate_agy_schema(card)
    assert "references are not supported" in str(caught.value)


@pytest.mark.parametrize(("card", "reason"), [
    (
        {"type": "object", "properties": {"result": True}},
        "schema node must be a JSON object",
    ),
    (
        {"type": "object", "properties": {"result": {"type": "object", "additionalProperties": "no"}}},
        "expected a boolean",
    ),
    (
        {"type": "object", "properties": {"result": {"type": "array", "items": [{"type": "string"}]}}},
        "schema node must be a JSON object",
    ),
    (
        {"type": "object", "properties": {"result": {"type": "object", "required": "x"}}},
        "expected a list of strings",
    ),
    ({"type": "object", "properties": []}, "expected a JSON object"),
    (
        {"type": "object", "properties": {"result": {"type": ["string", "string"]}}},
        "duplicate type",
    ),
    ({"type": "object", "properties": {"result": {"type": "imaginary"}}}, "unsupported type"),
    (
        {"type": "object", "properties": {"result": {"type": 5}}},
        "expected a string or a list of strings",
    ),
    ({"type": "string", "properties": {}}, 'object keywords require type "object"'),
    (
        {"type": "object", "properties": {"result": {"type": "string", "items": {"type": "string"}}}},
        'requires type "array"',
    ),
    ({"type": "object", "allOf": []}, "unsupported keyword"),
    (
        {"type": "object", "properties": {"result": {"type": "string", "enum": []}}},
        "expected a non-empty list",
    ),
    (
        {"type": "object", "properties": {"result": {"type": "string", "minLength": -1}}},
        "expected a non-negative integer",
    ),
    (
        {"type": "object", "properties": {"result": {"type": "number", "minimum": float("nan")}}},
        "expected a finite number",
    ),
])
def test_illegal_keyword_shapes_are_rejected(card, reason):
    with pytest.raises(ConfigError) as caught:
        llm.validate_agy_schema(card)
    assert reason in str(caught.value)


def test_empty_static_schema_keeps_the_legacy_path_and_locks_object_slots(tmp_path, monkeypatch):
    # The empty schema stays a static-only compatibility special case: the validator rejects it and
    # the client falls back to the byte-identical legacy dispatch with the object slot locked.
    with pytest.raises(ConfigError) as caught:
        llm.validate_agy_schema({})
    assert "missing explicit" in str(caught.value)

    client = _direct_client(tmp_path, {}, result_key="result")
    fake = _FakeAgy(monkeypatch, {"result": "legacy text"})
    assert json.loads(_chat(client)) == "legacy text"
    assert _sent_schema(fake.calls[0]) == {}

    client = _direct_client(tmp_path, {}, result_key="result")
    _FakeAgy(monkeypatch, {"result": {"value": "locked"}})
    with pytest.raises(LLMError) as caught:
        _chat(client)
    assert caught.value.kind == "bad_output"


def test_snapshot_is_an_isolated_deep_copy():
    card = _schema()
    card["properties"]["result"]["enum"] = [{"a": [1, 2]}]
    card["properties"]["result"]["default"] = {"nested": ["x"]}
    card["properties"]["result"]["examples"] = [["y"]]

    snapshot = llm.validate_agy_schema(card)
    assert snapshot == card
    assert snapshot is not card
    assert snapshot["properties"] is not card["properties"]
    assert snapshot["properties"]["result"] is not card["properties"]["result"]
    assert snapshot["properties"]["result"]["enum"][0] is not card["properties"]["result"]["enum"][0]
    assert (
        snapshot["properties"]["result"]["enum"][0]["a"]
        is not card["properties"]["result"]["enum"][0]["a"]
    )
    assert (
        snapshot["properties"]["result"]["default"]["nested"]
        is not card["properties"]["result"]["default"]["nested"]
    )
    assert (
        snapshot["properties"]["result"]["examples"][0]
        is not card["properties"]["result"]["examples"][0]
    )

    # Mutating either side after validation must never reach the other (TOCTOU).
    card["properties"]["result"]["default"]["nested"].append("mutated")
    card["properties"]["result"]["enum"][0]["a"].append(3)
    assert snapshot["properties"]["result"]["default"] == {"nested": ["x"]}
    assert snapshot["properties"]["result"]["enum"] == [{"a": [1, 2]}]

    snapshot["properties"]["result"]["examples"][0].append("z")
    assert card["properties"]["result"]["examples"] == [["y"]]


@pytest.mark.parametrize(("schema", "key", "allowed"), [
    (_schema("result", result_type="object"), "result", True),
    (_schema("result", result_type="string"), "result", False),
    (_schema("result", result_type="array"), "result", False),
    (_schema("night"), "result", False),
    ({"type": "object", "properties": {"result": ["object"]}}, "result", False),
    ({"type": "object", "properties": {"result": {"type": ["string", "object"]}}}, "result", True),
    ({"type": "object", "properties": {"result": {"type": ["string", "array"]}}}, "result", False),
    ({"type": "object", "properties": {"result": {"description": "no type"}}}, "result", False),
    ({"type": "object", "properties": {"result": {"type": 5}}}, "result", False),
    ({"type": "object"}, "result", False),
    ([], "result", False),
    (None, "result", False),
    (_schema(), "", False),
    (_schema(), 5, False),
])
def test_object_slot_requires_an_explicit_object_declaration(schema, key, allowed):
    assert schema_allows_object_slot(schema, key) is allowed


def test_cycles_inside_values_are_rejected():
    card = _schema()
    nested = {"self": None}
    nested["self"] = nested
    card["properties"]["result"]["default"] = nested

    with pytest.raises(ConfigError) as caught:
        llm.validate_agy_schema(card)
    assert "circular reference" in str(caught.value)


@pytest.mark.parametrize(("value", "reason"), [
    ((1, 2), "is not valid JSON"),
    (b"bytes", "is not valid JSON"),
    (float("nan"), "non-finite number is not valid JSON"),
    (float("inf"), "non-finite number is not valid JSON"),
    ({1: "x"}, "object keys must be strings"),
])
def test_non_json_values_are_rejected(value, reason):
    card = _schema()
    card["properties"]["result"]["default"] = value

    with pytest.raises(ConfigError) as caught:
        llm.validate_agy_schema(card)
    assert reason in str(caught.value)


def test_serialized_size_limit_is_enforced():
    oversized = _schema()
    oversized["properties"]["result"]["properties"]["value"]["description"] = "x" * 40000
    with pytest.raises(ConfigError) as caught:
        llm.validate_agy_schema(oversized)
    assert "serialized schema" in str(caught.value)

    small = _schema()
    small["properties"]["result"]["properties"]["value"]["description"] = "x" * 1000
    assert llm.validate_agy_schema(small) == small


def test_empty_card_is_rejected_on_the_dynamic_host_path(make_host, monkeypatch, caplog):
    host = make_host()
    monkeypatch.setattr(llm.subprocess, "run", lambda *args, **kwargs: pytest.fail("model started"))

    assert host.background_task_client("nightly", json_schema={}, result_key="result") is None
    assert not (tmp_path_for(host) / "agy-work").exists()
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].getMessage() == (
        "mod_host: background client unavailable for nightly (schema)"
    )
