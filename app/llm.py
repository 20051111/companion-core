"""统一聊天客户端协议（D14）及实现。"""

import json
import logging
import os
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from app.config import Config, ConfigError
from app.prompts import PURIFY_JSON_SCHEMA

logger = logging.getLogger(__name__)

NON_RETRYABLE_KINDS = frozenset({"auth", "quota", "region", "not_found"})


class LLMError(Exception):
    """聊天客户端层错误。"""

    def __init__(self, message: str, *, kind: str = "") -> None:
        super().__init__(message)
        self.kind = kind


_SUPPORTED_MEDIA_KINDS = frozenset({"image", "audio"})

# OpenAI-compatible ``input_audio.format`` values, derived from the declared mime only.
_AUDIO_MIME_FORMATS = {
    "audio/wav": "wav",
    "audio/mpeg": "mp3",
    "audio/aac": "aac",
    "audio/ogg": "ogg",
    "audio/flac": "flac",
    "audio/aiff": "aiff",
}


def _validate_media(media: Sequence[dict]) -> tuple[dict, ...]:
    if not isinstance(media, Sequence) or isinstance(media, (str, bytes, bytearray, memoryview)):
        raise LLMError("media must be a sequence of dictionaries")
    items = tuple(media)
    normalized: list[dict] | None = None
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise LLMError("media items must be dictionaries")
        kind = item.get("kind")
        if not isinstance(kind, str):
            raise LLMError("media kind must be a string")
        if kind not in _SUPPORTED_MEDIA_KINDS:
            raise LLMError(f"unsupported media kind: {kind}")
        if "data" not in item or "mime" not in item:
            raise LLMError("media item must contain kind, data, and mime")
        data = item["data"]
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise LLMError("media data must be bytes")
        mime = item["mime"]
        if kind == "image":
            if not isinstance(mime, str) or not mime or not mime.startswith("image/"):
                raise LLMError("media mime must be a non-empty image MIME type")
        elif not isinstance(mime, str) or not mime.startswith("audio/"):
            # An "audio" item without an audio/* mime is not a supported media kind at all.
            raise LLMError(f"unsupported media kind: {kind}")
        if not isinstance(data, bytes):
            if normalized is None:
                normalized = list(items)
            normalized[index] = {**item, "data": bytes(data)}
    return items if normalized is None else tuple(normalized)


def _data_uri(item: dict) -> str:
    import base64

    return "data:" + item["mime"] + ";base64," + base64.b64encode(item["data"]).decode("ascii")


def _audio_format(mime: str) -> str:
    """Map an ``audio/*`` mime to the OpenAI-compatible ``input_audio.format`` (default ``wav``)."""
    base = mime.split(";", 1)[0].strip().lower()
    return _AUDIO_MIME_FORMATS.get(base, "wav")


def _openai_media_element(item: dict) -> dict[str, Any]:
    """Build one OpenAI-compatible content element; base64 exists only inside the request body."""
    if item["kind"] == "audio":
        import base64

        return {
            "type": "input_audio",
            "input_audio": {
                "data": base64.b64encode(item["data"]).decode("ascii"),
                "format": _audio_format(item["mime"]),
            },
        }
    return {"type": "image_url", "image_url": {"url": _data_uri(item)}}


@runtime_checkable
class ChatClient(Protocol):
    def chat(self, *, system_instruction: str, history: list[dict], user_text: str) -> str:
        ...


@dataclass(frozen=True, slots=True)
class ChatMessage:
    role: str
    text: str


_THINKING_BUDGETS = {"none": 0, "low": 1024, "medium": 4096, "high": 8192}


class _MainChatOptions:
    # None means unbound (e.g. a worker); "none" explicitly disables main-chat thinking.
    _main_chat_effort: str | None = None
    _reasoning_debug: bool = False

    def configure_main_chat(self, *, thinking_effort: str, reasoning_debug: bool) -> None:
        if not isinstance(thinking_effort, str) or thinking_effort not in _THINKING_BUDGETS:
            raise ConfigError("models.main_chat_thinking_effort: expected none, low, medium or high")
        if not isinstance(reasoning_debug, bool):
            raise ConfigError("logging.reasoning_debug: expected a boolean")
        self._main_chat_effort = thinking_effort
        self._reasoning_debug = reasoning_debug

    def _require_text(self, text: str | None) -> str:
        if not isinstance(text, str):
            # Let the guarded caller distinguish absent output from transport failures.
            guarded = self._main_chat_effort not in (None, "none")
            raise LLMError("empty response", kind="empty_response" if guarded else "")
        return text


class GeminiClient(_MainChatOptions):
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        endpoint: str = "",
        client_factory: Callable[..., Any] | None = None,
        sleep: Callable[[float], None] | None = None,
        random_uniform: Callable[[float, float], float] | None = None,
        capabilities: frozenset[str] | set[str] | tuple[str, ...] = (),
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
        self._capabilities = frozenset(capabilities)

    @property
    def capabilities(self) -> frozenset[str]:
        return self._capabilities

    def chat(self, *, system_instruction: str, history: list[dict], user_text: str) -> str:
        return self.chat_rich(
            system_instruction=system_instruction, history=history, user_text=user_text, media=(),
        )

    def _response_text(self, response: Any) -> str:
        candidates = getattr(response, "candidates", None)
        if candidates:
            content = getattr(candidates[0], "content", None)
            parts = getattr(content, "parts", None)
        else:
            parts = getattr(response, "parts", None)
        if parts is None:
            # Legacy SDK stubs expose only .text. Never use it after filtering parts.
            return self._require_text(getattr(response, "text", None))

        visible = []
        for part in parts:
            if getattr(part, "thought", False):
                if self._reasoning_debug:
                    logger.debug("Gemini thought: %s", getattr(part, "text", None))
                continue
            text = getattr(part, "text", None)
            if isinstance(text, str):
                visible.append(text)
        return self._require_text("".join(visible) if visible else None)

    def chat_rich(
        self, *, system_instruction: str, history: list[dict], user_text: str,
        media: tuple[dict, ...],
    ) -> str:
        normalized_media = _validate_media(media)
        try:
            from google.genai import types as gt

            contents = [
                gt.Content(
                    role="model" if message["role"] == "assistant" else "user",
                    parts=[gt.Part(text=message["text"])],
                )
                for message in history
            ]
            parts = [gt.Part(text=user_text)]
            parts.extend(
                gt.Part.from_bytes(data=item["data"], mime_type=item["mime"])
                for item in normalized_media
            )
            contents.append(gt.Content(role="user", parts=parts))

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
                    thinking_config=gt.ThinkingConfig(
                        thinking_budget=_THINKING_BUDGETS[self._main_chat_effort or "none"],
                        include_thoughts=False,
                    ),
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
        return self._response_text(response)


class OpenAICompatClient(_MainChatOptions):
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = "",
        provider: str = "",
        disable_thinking_kwargs: bool = True,
        thinking_effort: str | None = None,
        client_factory: Callable[..., Any] | None = None,
        capabilities: frozenset[str] | set[str] | tuple[str, ...] = (),
    ) -> None:
        if api_key.strip() == "":
            label = provider or "openai-compat"
            raise ConfigError(f"api_keys.{label}: empty (not provided)")
        self.api_key = api_key
        self.model = model
        self.base_url = base_url
        self.provider = provider
        self.disable_thinking_kwargs = disable_thinking_kwargs
        self.thinking_effort = thinking_effort if thinking_effort is not None and thinking_effort.strip() else None
        self._client_factory = client_factory
        self._client: Any | None = None
        self._capabilities = frozenset(capabilities)

    @property
    def capabilities(self) -> frozenset[str]:
        return self._capabilities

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

    def _thinking_kwargs(self) -> dict[str, Any]:
        if self._main_chat_effort is None:
            if self.thinking_effort is not None:
                return {"reasoning_effort": self.thinking_effort}
            if not self.disable_thinking_kwargs:
                return {}
        elif self._main_chat_effort != "none":
            return {"reasoning_effort": self._main_chat_effort}
        return {"reasoning_effort": "none", "extra_body": {"thinking": {"type": "disabled"}}}

    def chat(self, *, system_instruction: str, history: list[dict], user_text: str) -> str:
        return self.chat_rich(
            system_instruction=system_instruction, history=history, user_text=user_text, media=(),
        )

    def chat_rich(
        self, *, system_instruction: str, history: list[dict], user_text: str,
        media: tuple[dict, ...],
    ) -> str:
        normalized_media = _validate_media(media)
        messages = [{"role": "system", "content": system_instruction}]
        messages.extend({"role": message["role"], "content": message["text"]} for message in history)
        if normalized_media:
            content: str | list[dict[str, Any]] = [{"type": "text", "text": user_text}]
            content.extend(_openai_media_element(item) for item in normalized_media)
        else:
            content = user_text
        messages.append({"role": "user", "content": content})
        try:
            response = self._get_client().chat.completions.create(
                model=self.model, messages=messages, **self._thinking_kwargs(),
            )
        except Exception as exc:
            raise LLMError(f"openai-compat call failed: {exc}") from exc
        message = response.choices[0].message
        if self._reasoning_debug:
            reasoning = getattr(message, "reasoning_content", None)
            if reasoning:
                logger.debug("OpenAI reasoning_content: %s", reasoning)
        return self._require_text(getattr(message, "content", None))


def build_fallback_client(config: Config) -> ChatClient | None:
    """Assemble the optional fallback without opening an SDK connection."""
    slot = config.fallback
    if not slot.enabled:
        return None
    if not all(value.strip() for value in (slot.api_key, slot.model, slot.endpoint)):
        logger.warning("Fallback is enabled but requires fallback.api_key, fallback.model and fallback.endpoint")
        return None
    if slot.protocol == "google":
        return GeminiClient(api_key=slot.api_key, model=slot.model, endpoint=slot.endpoint)
    return OpenAICompatClient(
        api_key=slot.api_key, model=slot.model, base_url=slot.endpoint, provider="fallback",
        disable_thinking_kwargs=config.models.disable_thinking_kwargs,
    )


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


def _iter_json_lines(stdout: str):
    """Yield every parseable JSON document in a stream-json / ndjson stdout (non-JSON lines skipped)."""
    # Split on "\n" only: U+2028/U+2029 inside JSON strings are content, not line breaks.
    for line in stdout.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            continue


def _count_tool_steps(documents) -> int:
    """Count tool steps anywhere in the documents (nested envelopes, flat events, or arbitrary nesting)."""
    tool_steps = 0
    stack = list(documents)
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if node.get("step_type") == "tool":
                tool_steps += 1
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return tool_steps


def _parse_agy_output(stdout: str) -> tuple[dict | None, int]:
    """Parse agy output and return (result, tool_steps).

    agy 1.5.27 ``--output-format stream-json`` (the shape this client always asks for) emits one JSON
    document per line, in nested envelopes (captured from a live run on 2026-12-09)::

        {"event":"init","conversation_id":"...","init":{...}}
        {"event":"step_update","step_update":{"step_type":"user_input|agent_response|tool|...", ...}}
        {"event":"result","result":{"conversation_id":"...","status":"SUCCESS","response":"...",
                                    "structured_output":{...},"finished_reason"?: "...","usage":{...}}}

    Selection rule, in order:
      1. the LAST payload carrying ``structured_output`` — either the ``result`` payload of a real
         stream-json ``event:"result"`` envelope, or a flat document (legacy single-JSON ``json`` mode
         envelope and the historical fake-CLI shape); whichever comes last wins;
      2. otherwise the LAST document whose ``event``/``type`` is ``result`` (no structured_output anywhere).
    If nothing matches, the whole stdout is tried as one JSON document. ``None`` means "no result".
    """
    documents: list[Any] = []
    last_result_payload: dict | None = None
    last_structured: dict | None = None
    last_flat_result: dict | None = None
    for doc in _iter_json_lines(stdout):
        documents.append(doc)
        if not isinstance(doc, dict):
            continue
        kind = doc.get("event") or doc.get("type")
        if kind == "result":
            payload = doc.get("result")
            if isinstance(payload, dict):
                last_result_payload = payload if "structured_output" in payload else last_result_payload
                last_flat_result = payload
            else:
                last_flat_result = doc
        elif isinstance(doc.get("result"), dict) and "structured_output" in doc["result"]:
            last_structured = doc["result"]
        if "structured_output" in doc:
            last_structured = doc

    result = last_structured or last_result_payload or last_flat_result
    if result is None:
        # Single pretty-printed JSON document spanning several lines (json mode / fake CLI).
        try:
            whole = json.loads(stdout)
        except json.JSONDecodeError:
            whole = None
        if isinstance(whole, dict):
            documents.append(whole)
            if "structured_output" in whole or "status" in whole:
                result = whole
    return result, _count_tool_steps(documents)


class AgyCliClient:
    """Purify backend that drives the Antigravity CLI (``agy``) in headless stream-json mode.

    Behaviour pinned by live probes against agy 1.5.27 (see PLAN §10.2.2):
      * the prompt is fed on stdin as ONE NDJSON line; NO ``--print``/``-p`` on the command line
        (agy rejects a command-line prompt in stream-json input mode with exit code 2);
      * ``--json-schema`` must have an ``object`` root; facts are read from ``structured_output.facts``;
      * cwd / USERPROFILE / HOME are pointed at one persistent workdir so global ``~/.gemini`` rules
        and plugins are not injected, and the eligibility cache stays warm;
      * ``--settings`` is passed as a FILE (inline JSON loses its quotes through argv);
      * a print timeout is reported as exit 0 + ``status:"SUCCESS"`` + ``finished_reason:"print_timeout"``.
    """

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
        result_key: str = "facts",
    ) -> None:
        fields = {
            "models.fast_worker_a": model,
            "models.fast_worker_a_effort": effort,
            "purify_backend.workdir": workdir,
            "purify_backend.print_timeout": print_timeout,
            "AgyCliClient.result_key": result_key,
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
        self._result_key = result_key

    @property
    def model(self) -> str:
        """Configured model name, mirrored for archive provenance (read-only)."""
        return self._model

    def _prepare_workdir(self) -> tuple[str, Path]:
        workdir = self._workdir.resolve()
        workdir.mkdir(parents=True, exist_ok=True)
        settings_file = workdir / "agy-settings.json"
        settings_file.write_text(json.dumps(self._settings, ensure_ascii=False), encoding="utf-8")
        return str(workdir), settings_file

    def _argv(self, settings_file: Path, workdir: Path) -> list[str]:
        return [
            *self._command,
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

    @staticmethod
    def _environment(cwd: str) -> dict[str, str]:
        env = dict(os.environ)
        env.update(USERPROFILE=cwd, HOME=cwd, AGY_CLI_DISABLE_AUTO_UPDATE="true")
        return env

    @staticmethod
    def _stdin_payload(system_instruction: str, user_text: str, tail: str) -> str:
        parts = [system_instruction, user_text]
        if tail:
            parts.append(tail)
        message = {"event": "user", "message": {"content": "\n\n".join(parts)}}
        return json.dumps(message, ensure_ascii=False) + "\n"

    def chat(self, *, system_instruction: str, history: list[dict], user_text: str) -> str:
        if history:
            raise LLMError("agy cli does not accept history", kind="history_unsupported")

        try:
            cwd, settings_file = self._prepare_workdir()
        except (OSError, ValueError) as exc:
            raise _agy_error("api_error", f"agy cli workdir setup failed: {exc}") from exc

        try:
            process = subprocess.run(
                self._argv(settings_file, Path(cwd)), cwd=cwd, env=self._environment(cwd),
                input=self._stdin_payload(system_instruction, user_text, self._tail),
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
            raise _agy_error(_agy_failure_kind(stderr), f"agy cli exited with code {process.returncode}", stderr)

        result, tool_steps = _parse_agy_output(process.stdout)
        if result is None:
            if "AGY_ERROR" in stderr:
                raise _agy_error("api_error", "agy cli reported an API error", stderr)
            raise _agy_error("bad_output", "agy cli returned no JSON result", stderr)
        if result.get("finished_reason") is not None:
            raise _agy_error("timeout", "agy cli reported an unfinished result", stderr)
        if "AGY_ERROR" in stderr:
            raise _agy_error("api_error", "agy cli reported an API error", stderr)
        if result.get("status") != "SUCCESS":
            raise _agy_error("api_error", "agy cli result status was not SUCCESS", stderr)
        if tool_steps:
            raise _agy_error("tool_attempt", "agy cli attempted to call a tool", stderr)
        structured = result.get("structured_output")
        value = structured.get(self._result_key) if isinstance(structured, dict) else None
        # "facts" keeps the original list-only contract (purify); other keys accept str or list.
        expected = (list,) if self._result_key == "facts" else (str, list)
        if not isinstance(value, expected):
            raise _agy_error(
                "bad_output", f"agy cli result did not contain a valid {self._result_key}", stderr,
            )
        return json.dumps(value, ensure_ascii=False)


class FakeClient:
    def __init__(
        self, responses: Sequence[str], *, name: str = "fake",
        capabilities: frozenset[str] | set[str] | tuple[str, ...] = (),
    ) -> None:
        if not responses or not all(isinstance(response, str) for response in responses):
            raise ValueError("responses must be a non-empty sequence of strings")
        self._responses = tuple(responses)
        self.name = name
        self.calls = 0
        self.call_log: list[tuple[str, tuple[dict, ...], str]] = []
        self.rich_calls: list[tuple[str, tuple[dict, ...], tuple[dict, ...], str]] = []
        self._capabilities = frozenset(capabilities)

    @property
    def capabilities(self) -> frozenset[str]:
        return self._capabilities

    def chat(self, *, system_instruction: str, history: list[dict], user_text: str) -> str:
        response_index = self.calls
        self.calls += 1
        if response_index >= len(self._responses):
            raise LLMError("fake responses exhausted")
        self.call_log.append((system_instruction, tuple(history), user_text))
        return self._responses[response_index]

    def chat_rich(
        self, *, system_instruction: str, history: list[dict], user_text: str,
        media: tuple[dict, ...],
    ) -> str:
        normalized_media = _validate_media(media)
        response_index = self.calls
        self.calls += 1
        if response_index >= len(self._responses):
            raise LLMError("fake responses exhausted")
        self.rich_calls.append((system_instruction, tuple(history), normalized_media, user_text))
        return self._responses[response_index]
