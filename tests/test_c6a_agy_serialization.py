"""CC-07: synchronous agy clients share one settings/log critical section."""

import json
import subprocess
import threading
import time
from concurrent.futures import Future
from pathlib import Path

import pytest

from app import llm
from app.config import ConfigError
from app.fast_worker_queue import FastWorkerQueue, FastWorkerTimeoutError
from app.llm import AgyCliClient, LLMError


def _client(tmp_path, key, *, command="fake-agy"):
    schema = None if key == "facts" else {
        "type": "object", "required": [key], "additionalProperties": False,
        "properties": {key: {
            "type": "object", "additionalProperties": False,
            "properties": {"value": {"type": "string"}},
        }},
    }
    return AgyCliClient(
        command=command, model=key, effort="medium", workdir=str(tmp_path / "agy-work"),
        timeout_seconds=7 if key == "facts" else 13, settings={"owner": key},
        result_key=key, json_schema=schema, validated_schema=schema,
    )


def _chat(client):
    return json.loads(client.chat(system_instruction="S", history=[], user_text="task"))


@pytest.mark.parametrize("failure", [None, "timeout", "setup"])
def test_dynamic_and_static_clients_serialize_through_process_exit(tmp_path, monkeypatch, failure):
    first, second = _client(tmp_path, "card"), _client(tmp_path, "facts")
    workdir = (tmp_path / "agy-work").resolve()
    secret = "sk-" + "x" * 32
    preparing, allow_setup = threading.Event(), threading.Event()
    running, allow_exit = threading.Event(), threading.Event()
    attempting, second_setup = threading.Event(), threading.Event()
    trace = []
    original_prepare = AgyCliClient._prepare_workdir

    def prepare(self, directory, settings):
        trace.append((self.model, "prepare"))
        if self is first:
            preparing.set()
            assert allow_setup.wait(5)
            if failure == "setup":
                raise OSError(secret)
        else:
            second_setup.set()
        original_prepare(self, directory, settings)

    def run(argv, **kwargs):
        key = argv[argv.index("--model") + 1]
        trace.append((key, "run"))
        assert Path(kwargs["cwd"]) == workdir
        assert Path(argv[argv.index("--log-file") + 1]) == workdir / "agy.log"
        assert kwargs["timeout"] == (13 if key == "card" else 7)
        settings = Path(argv[argv.index("--settings") + 1])
        assert settings == workdir / "agy-settings.json"
        try:
            if key == "card":
                running.set()
                assert allow_exit.wait(5)
            assert json.loads(settings.read_text(encoding="utf-8")) == {"owner": key}
            if key == "card" and failure == "timeout":
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"], stderr=secret)
            value = {"value": "ok"} if key == "card" else []
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({
                "type": "result", "status": "SUCCESS", "structured_output": {key: value},
            }), stderr="")
        finally:
            trace.append((key, "exit"))

    monkeypatch.setattr(AgyCliClient, "_prepare_workdir", prepare)
    monkeypatch.setattr(llm.subprocess, "run", run)
    threads = []

    def start(client):
        result = Future()

        def invoke():
            if client is second:
                attempting.set()
            try:
                result.set_result(_chat(client))
            except BaseException as exc:
                result.set_exception(exc)

        thread = threading.Thread(target=invoke, daemon=True)
        thread.start()
        threads.append(thread)
        return result

    try:
        card = start(first)
        assert preparing.wait(5)
        facts = start(second)
        assert attempting.wait(5)
        assert not second_setup.wait(0.1), "second client entered during settings preparation"
        allow_setup.set()
        if failure != "setup":
            assert running.wait(5)
            assert not second_setup.wait(0.1), "settings can be overwritten while agy runs"
            allow_exit.set()
        if failure:
            with pytest.raises(LLMError) as caught:
                card.result(timeout=5)
            error = caught.value
            assert error.kind == ("timeout" if failure == "timeout" else "api_error")
            assert secret not in str(error) and secret not in repr(vars(error))
            assert error.__cause__ is None and error.__suppress_context__
        else:
            assert card.result(timeout=5) == {"value": "ok"}
        assert facts.result(timeout=5) == []
    finally:
        allow_setup.set()
        allow_exit.set()
        for thread in threads:
            thread.join(timeout=5)
        assert not any(thread.is_alive() for thread in threads)

    expected = [("card", "prepare")]
    if failure != "setup":
        expected.extend([("card", "run"), ("card", "exit")])
    assert trace == expected + [("facts", "prepare"), ("facts", "run"), ("facts", "exit")]


def test_construction_and_failed_preflight_do_not_start_work(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("construction/preflight must not start a thread, prepare files or run agy")

    monkeypatch.setattr(threading.Thread, "start", unexpected)
    monkeypatch.setattr(AgyCliClient, "_prepare_workdir", unexpected)
    monkeypatch.setattr(llm.subprocess, "run", unexpected)
    with pytest.raises(ConfigError):
        _client(tmp_path, "facts", command="")
    static = _client(tmp_path, "facts")
    dynamic = _client(tmp_path, "card", command="fake\0agy")
    with pytest.raises(LLMError) as history_error:
        static.chat(system_instruction="S", history=[{"role": "user"}], user_text="task")
    assert history_error.value.kind == "history_unsupported"
    with pytest.raises(LLMError) as argv_error:
        _chat(dynamic)
    assert argv_error.value.kind == "api_error"
    assert not list(tmp_path.iterdir())


def _facts_success(argv):
    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({
        "type": "result", "status": "SUCCESS", "structured_output": {"facts": []},
    }), stderr="")


def test_queue_deadline_expires_while_sync_client_still_holds_lock(tmp_path, monkeypatch):
    facts, card = _client(tmp_path, "facts"), _client(tmp_path, "card")
    queue = FastWorkerQueue()
    started = threading.Event()
    trace = []
    original_prepare = AgyCliClient._prepare_workdir

    def prepare(self, directory, settings):
        trace.append((self.model, "prepare"))
        original_prepare(self, directory, settings)

    def attempt():
        started.set()
        return _chat(card)

    def run(argv, **kwargs):
        key = argv[argv.index("--model") + 1]
        trace.append((key, "run"))
        assert key == "facts" and kwargs["timeout"] == 7
        if not started.is_set():
            # The synchronous caller owns the agy lock until this fake returns.
            blocked = queue.submit(attempt, timeout=0.1)
            assert started.wait(5)
            with pytest.raises(FastWorkerTimeoutError):
                blocked.result(timeout=3)
            assert trace == [("facts", "prepare"), ("facts", "run")]
        trace.append((key, "exit"))
        return _facts_success(argv)

    monkeypatch.setattr(AgyCliClient, "_prepare_workdir", prepare)
    monkeypatch.setattr(llm.subprocess, "run", run)
    try:
        assert _chat(facts) == []
        assert queue.submit(lambda: _chat(facts)).result(timeout=5) == []
    finally:
        queue.shutdown(wait=True)
    assert trace == [("facts", "prepare"), ("facts", "run"), ("facts", "exit")] * 2


@pytest.mark.parametrize("budget, expected_timeout", [(3, None), (10, 5), (30, 13)])
def test_queue_agy_remaining_budget_and_recovery(tmp_path, monkeypatch, budget, expected_timeout):
    facts, card = _client(tmp_path, "facts"), _client(tmp_path, "card")
    queue = FastWorkerQueue()
    secret = "sk-" + "z" * 32
    now = 100.0
    started = threading.Event()
    trace = []
    original_prepare = AgyCliClient._prepare_workdir
    submitted = []

    def attempt():
        started.set()
        return _chat(card)

    def prepare(self, directory, settings):
        nonlocal now
        trace.append((self.model, "prepare"))
        original_prepare(self, directory, settings)
        if self is card:
            now += 3  # Settings preparation consumes the rest of the shortest budget.

    def run(argv, **kwargs):
        nonlocal now
        key = argv[argv.index("--model") + 1]
        timeout = kwargs["timeout"]
        trace.append((key, "run", timeout))
        try:
            if key == "card":
                assert timeout > 0 and timeout == expected_timeout
                now += timeout + 0.01
                raise subprocess.TimeoutExpired(argv, timeout, output=secret, stderr=secret)
            assert key == "facts" and timeout == 7
            if not submitted:
                submitted.append(queue.submit(attempt, timeout=budget))
                assert started.wait(5)
                now += 2  # Elapsed since callback entry, before releasing the agy lock.
            return _facts_success(argv)
        finally:
            trace.append((key, "exit"))

    monkeypatch.setattr(time, "monotonic", lambda: now)
    monkeypatch.setattr(AgyCliClient, "_prepare_workdir", prepare)
    monkeypatch.setattr(llm.subprocess, "run", run)
    try:
        assert _chat(facts) == []
        recovery = queue.submit(lambda: _chat(facts))
        error_type = LLMError if budget == 30 else FastWorkerTimeoutError
        with pytest.raises(error_type) as caught:
            submitted[0].result(timeout=5)
        error = caught.value
        if isinstance(error, LLMError):
            assert error.kind == "timeout"
        assert secret not in str(error) and secret not in repr(vars(error))
        assert error.__cause__ is None
        assert not isinstance(error.__context__, subprocess.TimeoutExpired) or error.__suppress_context__
        assert recovery.result(timeout=5) == []
    finally:
        queue.shutdown(wait=True)

    sync = [("facts", "prepare"), ("facts", "run", 7), ("facts", "exit")]
    dynamic = [("card", "prepare")]
    if expected_timeout is not None:
        dynamic.extend([("card", "run", expected_timeout), ("card", "exit")])
    assert trace == sync + dynamic + sync


@pytest.mark.parametrize("env_cost, expected_timeout", [(6, None), (2, 3)])
def test_queue_charges_environment_setup_before_agy_run(tmp_path, monkeypatch, env_cost, expected_timeout):
    facts = _client(tmp_path, "facts")
    queue = FastWorkerQueue()
    now = 100.0
    trace = []
    original_environment = AgyCliClient._environment

    def environment(cwd):
        nonlocal now
        env = original_environment(cwd)
        if not trace:
            now += env_cost
        trace.append("environment")
        return env

    def run(argv, **kwargs):
        trace.append(("run", kwargs["timeout"]))
        return _facts_success(argv)

    monkeypatch.setattr(time, "monotonic", lambda: now)
    monkeypatch.setattr(AgyCliClient, "_environment", staticmethod(environment))
    monkeypatch.setattr(llm.subprocess, "run", run)
    try:
        target = queue.submit(lambda: _chat(facts), timeout=5)
        if expected_timeout is None:
            with pytest.raises(FastWorkerTimeoutError):
                target.result(timeout=5)
            assert trace == ["environment"]
        else:
            assert target.result(timeout=5) == []
            assert trace == ["environment", ("run", expected_timeout)]

        assert queue.submit(lambda: _chat(facts)).result(timeout=5) == []
        assert trace[-2:] == ["environment", ("run", 7)]
    finally:
        queue.shutdown(wait=True)
