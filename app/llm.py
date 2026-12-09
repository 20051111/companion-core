"""统一聊天客户端协议（D14）及实现。"""

import json
import os
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from app.config import ConfigError
from app.prompts import PURIFY_JSON_SCHEMA


NON_RETRYABLE_KINDS = frozenset({"auth", "quota", "region", "not_found"})


class LLMError(Exception):
    """聊天客户端层错误。"""

    def __init__(self, message: str, *, kind: str = "") -> None:
        super().__init__(message)
        self.kind = kind


@runtime_checkable
class ChatClient(Protocol):
    def chat(self, *, system_instruction: str, history: list[dict], user_text: str) -> str:
        ...


@dataclass(frozen=True, slots=True)
class ChatMessage:
    role: str
    text: str


class GeminiClient:
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        endpoint: str = "",
        client_factory: Callable[..., Any] | None = None,
        sleep: Callable[[float], None] | None = None,
        random_uniform: Callable[[float, float], float] | None = None,
    ) -> None:
        import random
        import time

        if api_key.strip() == "":
            raise ConfigError("api_keys.gemini: empty (not provided)")
        self._sleep = time.sleep if sleep is None else sleep
        self._random_uniform = random.uniform if random_uniform is None else random_uniform
        self.api_key = api_key
        self.model = model
        self.endpoint = endpoint
        self._client_factory = client_factory
        self._client: Any | None = None

    def chat(self, *, system_instruction: str, history: list[dict], user_text: str) -> str:
        try:
            from google.genai import types as gt

            contents = [
                gt.Content(
                    role="model" if message["role"] == "assistant" else "user",
                    parts=[gt.Part(text=message["text"])],
                )
                for message in history
            ]
            contents.append(gt.Content(role="user", parts=[gt.Part(text=user_text)]))

            if self._client is None:
                factory = self._client_factory
                if factory is None:
                    from google.genai import Client

                    factory = Client
                kwargs: dict[str, Any] = {"api_key": self.api_key}
                if self.endpoint:
                    kwargs["http_options"] = {"base_url": self.endpoint}
                self._client = factory(**kwargs)

            request = dict(
                model=self.model,
                contents=contents,
                config=gt.GenerateContentConfig(
                    system_instruction=system_instruction,
                    thinking_config=gt.ThinkingConfig(thinking_budget=0, include_thoughts=False),
                ),
            )
            for attempt in range(3):
                try:
                    response = self._client.models.generate_content(**request)
                except Exception as exc:
                    message = str(exc)
                    if attempt == 2 or ("503" not in message and "UNAVAILABLE" not in message):
                        raise
                    self._sleep(2.0 ** attempt + self._random_uniform(0, 0.5))
                else:
                    break
        except Exception as exc:
            raise LLMError(f"gemini call failed: {exc}") from exc
        text = response.text
        if text is None:
            raise LLMError("empty response")
        return text


class OpenAICompatClient:
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = "",
        provider: str = "",
        disable_thinking_kwargs: bool = True,
        client_factory: Callable[..., Any] | None = None,
    ) -> None:
        if api_key.strip() == "":
            label = provider or "openai-compat"
            raise ConfigError(f"api_keys.{label}: empty (not provided)")
        self.api_key = api_key
        self.model = model
        self.base_url = base_url
        self.provider = provider
        self.disable_thinking_kwargs = disable_thinking_kwargs
        self._client_factory = client_factory
        self._client: Any | None = None

    def _get_client(self) -> Any:
        if self._client is None:
            factory = self._client_factory
            if factory is None:
                from openai import OpenAI

                factory = OpenAI
            kwargs: dict[str, Any] = {"api_key": self.api_key}
            if self.base_url:
                kwargs["base_url"] = self.base_url
            self._client = factory(**kwargs)
        return self._client

    def chat(self, *, system_instruction: str, history: list[dict], user_text: str) -> str:
        messages = [{"role": "system", "content": system_instruction}]
        messages.extend({"role": message["role"], "content": message["text"]} for message in history)
        messages.append({"role": "user", "content": user_text})
        kwargs: dict[str, Any] = {"model": self.model, "messages": messages}
        if self.disable_thinking_kwargs:
            kwargs["reasoning_effort"] = "none"
            kwargs["extra_body"] = {"thinking": {"type": "disabled"}}
        try:
            response = self._get_client().chat.completions.create(**kwargs)
        except Exception as exc:
            raise LLMError(f"openai-compat call failed: {exc}") from exc
        text = response.choices[0].message.content
        if text is None:
            raise LLMError("empty response")
        return text


_AGY_PRINT_PROMPT = "按标准输入的要求提炼记忆。"
_AGY_DEFAULT_SETTINGS = {
    "permissions": {
        "deny": [
            "command(*)", "read_file(*)", "write_file(*)", "read_url(*)", "execute_url(*)",
            "mcp(*)", "unsandboxed(*)",
        ],
    },
    "toolPermission": "strict",
    "disableSlashCommands": True,
}


def _agy_error(kind: str, message: str, stderr: str | bytes | None = None) -> LLMError:
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    summary = (stderr or "").strip()[:500] or "(empty)"
    return LLMError(f"{message}; stderr: {summary}", kind=kind)


def _agy_failure_kind(stderr: str) -> str:
    message = stderr.lower()
    if "authentication required" in message:
        return "auth"
    if (
        "you have exhausted your quota on this model." in message
        or "your ai credits balance is too low to continue." in message
    ):
        return "quota"
    if "failed_precondition" in message or "user location is not supported" in message:
        return "region"
    return "api_error"


def _parse_agy_output(stdout: str) -> tuple[dict | None, int]:
    events = []
    structured_result = final_result = None
    for line in stdout.split("\n"):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        events.append(event)
        if isinstance(event, dict):
            if "structured_output" in event:
                structured_result = event
            if event.get("type") == "result":
                final_result = event

    result = structured_result if structured_result is not None else final_result
    if result is None:
        try:
            document = json.loads(stdout)
        except json.JSONDecodeError:
            document = None
        if isinstance(document, dict):
            result = document
            events = [document]

    tool_steps = 0
    while events:
        node = events.pop()
        if isinstance(node, dict):
            tool_steps += node.get("step_type") == "tool"
            events.extend(node.values())
        elif isinstance(node, list):
            events.extend(node)
    return result, tool_steps


class AgyCliClient:
    def __init__(
        self,
        *,
        command: str | Sequence[str],
        model: str,
        effort: str,
        workdir: str,
        timeout_seconds: int,
        print_timeout: str = "5m",
        json_schema: dict | None = None,
        tail: str = "",
        settings: dict | None = None,
    ) -> None:
        fields = {
            "models.fast_worker_a": model,
            "models.fast_worker_a_effort": effort,
            "purify_backend.workdir": workdir,
            "purify_backend.print_timeout": print_timeout,
        }
        for field, value in fields.items():
            if not isinstance(value, str) or not value.strip():
                raise ConfigError(f"{field}: expected a non-empty string")
        if isinstance(command, str):
            command = (command,)
        if (
            not isinstance(command, Sequence) or not command
            or not all(isinstance(arg, str) for arg in command) or not command[0].strip()
        ):
            raise ConfigError("purify_backend.command: expected a non-empty command")
        self._command = tuple(command)
        self._model = model
        self._effort = effort
        self._workdir = Path(workdir)
        self._timeout_seconds = timeout_seconds
        self._print_timeout = print_timeout
        self._json_schema = PURIFY_JSON_SCHEMA if json_schema is None else json_schema
        self._tail = tail
        self._settings = _AGY_DEFAULT_SETTINGS if settings is None else settings

    @property
    def model(self) -> str:
        """Configured model name, mirrored for archive provenance (read-only)."""
        return self._model

    def chat(self, *, system_instruction: str, history: list[dict], user_text: str) -> str:
        if history:
            raise LLMError("agy cli does not accept history", kind="history_unsupported")

        try:
            workdir = self._workdir.resolve()
            workdir.mkdir(parents=True, exist_ok=True)
            settings_file = workdir / "agy-settings.json"
            settings_file.write_text(json.dumps(self._settings, ensure_ascii=False), encoding="utf-8")
        except (OSError, ValueError) as exc:
            raise _agy_error("api_error", f"agy cli workdir setup failed: {exc}") from exc

        cwd = str(workdir)
        env = dict(os.environ)
        env.update(USERPROFILE=cwd, HOME=cwd, AGY_CLI_DISABLE_AUTO_UPDATE="true")
        argv = [
            *self._command,
            "--print", _AGY_PRINT_PROMPT,
            "--model", self._model,
            "--effort", self._effort,
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--json-schema", json.dumps(self._json_schema, ensure_ascii=False, separators=(",", ":")),
            "--settings", str(settings_file),
            "--disable-slash-commands",
            "--print-timeout", self._print_timeout,
            "--log-file", str(workdir / "agy.log"),
        ]
        parts = [system_instruction, user_text]
        if self._tail:
            parts.append(self._tail)
        payload = {"event": "user", "message": {"content": "\n\n".join(parts)}}
        try:
            process = subprocess.run(
                argv, cwd=cwd, env=env, input=json.dumps(payload, ensure_ascii=False) + "\n",
                capture_output=True, text=True, encoding="utf-8", timeout=self._timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            raise _agy_error("timeout", "agy cli subprocess timed out", exc.stderr) from exc
        except (FileNotFoundError, PermissionError) as exc:
            raise _agy_error("not_found", f"agy cli could not start: {exc}") from exc
        except OSError as exc:
            raise _agy_error("api_error", f"agy cli could not start: {exc}") from exc
        except UnicodeError as exc:
            raise _agy_error("bad_output", "agy cli input or output is not valid UTF-8") from exc

        stderr = process.stderr
        if process.returncode != 0:
            kind = _agy_failure_kind(stderr)
            raise _agy_error(kind, f"agy cli exited with code {process.returncode}", stderr)

        result, tool_steps = _parse_agy_output(process.stdout)
        if result is not None and result.get("finished_reason") is not None:
            raise _agy_error("timeout", "agy cli reported an unfinished result", stderr)
        if "AGY_ERROR" in stderr:
            raise _agy_error("api_error", "agy cli reported an API error", stderr)
        if result is None:
            raise _agy_error("bad_output", "agy cli returned no JSON result", stderr)
        if result.get("status") != "SUCCESS":
            raise _agy_error("api_error", "agy cli result status was not SUCCESS", stderr)
        if tool_steps:
            raise _agy_error("tool_attempt", "agy cli attempted to call a tool", stderr)
        structured = result.get("structured_output")
        facts = structured.get("facts") if isinstance(structured, dict) else None
        if not isinstance(facts, list):
            raise _agy_error("bad_output", "agy cli result did not contain a facts list", stderr)
        return json.dumps(facts, ensure_ascii=False)


class FakeClient:
    def __init__(self, responses: Sequence[str], *, name: str = "fake") -> None:
        if not responses or not all(isinstance(response, str) for response in responses):
            raise ValueError("responses must be a non-empty sequence of strings")
        self._responses = tuple(responses)
        self.name = name
        self.calls = 0
        self.call_log: list[tuple[str, tuple[dict, ...], str]] = []

    def chat(self, *, system_instruction: str, history: list[dict], user_text: str) -> str:
        response_index = self.calls
        self.calls += 1
        if response_index >= len(self._responses):
            raise LLMError("fake responses exhausted")
        self.call_log.append((system_instruction, tuple(history), user_text))
        return self._responses[response_index]
