"""统一聊天客户端协议（D14）及实现。"""

import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from app.config import BackgroundApiCfg, Config, ConfigError
from app.prompts import PURIFY_JSON_SCHEMA

logger = logging.getLogger(__name__)

NON_RETRYABLE_KINDS = frozenset({"auth", "quota", "region", "not_found"})
_DEFAULT_HTTP_TIMEOUT_SECONDS = 120.0
_THINK_CLOSE_RE = re.compile(r"</think\s*>", re.IGNORECASE)
_CODE_FENCE_OPEN_RE = re.compile(r"^```(?:json)?\s*\r?\n?", re.IGNORECASE)
_CODE_FENCE_CLOSE_RE = re.compile(r"\r?\n?\s*```$")


def parse_json_lenient(raw: str) -> Any:
    """Clean thinking residue / Markdown code fences and parse JSON, falling back to outermost container."""
    if not isinstance(raw, str):
        raise ValueError("expected a JSON string")
    text = raw
    tail_start = 0
    for close in _THINK_CLOSE_RE.finditer(text):
        tail_start = close.end()
    if tail_start:
        text = text[tail_start:]
    text = text.strip()
    if text.startswith("```"):
        stripped = _CODE_FENCE_OPEN_RE.sub("", text, count=1)
        stripped = _CODE_FENCE_CLOSE_RE.sub("", stripped, count=1).strip()
        text = stripped
    try:
        return json.loads(text)
    except ValueError as first_exc:
        # Try outermost {...} or [...], preferring whichever opener appears earlier.
        pairs: list[tuple[int, int]] = []
        for opener, closer in (("{", "}"), ("[", "]")):
            start = text.find(opener)
            end = text.rfind(closer)
            if start != -1 and end > start:
                pairs.append((start, end))
        pairs.sort(key=lambda item: item[0])
        for start, end in pairs:
            try:
                return json.loads(text[start:end + 1])
            except ValueError:
                pass
        decoder = json.JSONDecoder()
        for idx, ch in enumerate(text):
            if ch in "{[":
                try:
                    value, _ = decoder.raw_decode(text, idx)
                    return value
                except ValueError:
                    continue
        raise first_exc


def _strip_cache_control(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a shallow-copied message list with OpenRouter cache_control markers removed."""
    cleaned: list[dict[str, Any]] = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            if (
                len(content) == 1
                and isinstance(content[0], dict)
                and content[0].get("type") == "text"
                and "cache_control" in content[0]
                and isinstance(content[0].get("text"), str)
            ):
                cleaned.append({**msg, "content": content[0]["text"]})
            else:
                parts = [
                    {k: v for k, v in part.items() if k != "cache_control"}
                    if isinstance(part, dict) else part
                    for part in content
                ]
                cleaned.append({**msg, "content": parts})
        else:
            cleaned.append(msg)
    return cleaned


def _extract_system_text(messages: Sequence[dict[str, Any]]) -> str:
    if not messages or messages[0].get("role") != "system":
        return ""
    content = messages[0].get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part.get("text", "") for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    return ""


class LLMError(Exception):
    """聊天客户端层错误。"""

    def __init__(self, message: str, *, kind: str = "") -> None:
        super().__init__(message)
        self.kind = kind


_SUPPORTED_MEDIA_KINDS = frozenset({"image", "audio"})

# OpenAI-compatible ``input_audio.format`` values, derived from the declared mime only.
_AUDIO_MIME_FORMATS = {
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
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
        else:
            _audio_format(mime)
        if not isinstance(data, bytes):
            if normalized is None:
                normalized = list(items)
            normalized[index] = {**item, "data": bytes(data)}
    return items if normalized is None else tuple(normalized)


def _data_uri(item: dict) -> str:
    import base64

    return "data:" + item["mime"] + ";base64," + base64.b64encode(item["data"]).decode("ascii")


def _audio_format(mime: object) -> str:
    """Validate the audio MIME type and return its OpenAI-compatible format."""
    base = mime.split(";", 1)[0].strip().lower() if isinstance(mime, str) else ""
    if base not in _AUDIO_MIME_FORMATS:
        raise LLMError("unsupported audio MIME type")
    return _AUDIO_MIME_FORMATS[base]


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


# Only a deadline-bound call's dedicated thread sees this value. Never change the
# shared SDK client or the chat/chat_rich signatures for ordinary turns and workers.
_chat_request = threading.local()


@contextmanager
def main_chat_call_context(
    *, cancel: threading.Event | None = None, thinking_override: str | None = None,
):
    """Bind optional per-turn cancel / thinking override to the calling thread."""
    prev_cancel = getattr(_chat_request, "cancel", None)
    prev_thinking = getattr(_chat_request, "thinking_override", None)
    _chat_request.cancel = cancel
    _chat_request.thinking_override = thinking_override
    try:
        yield
    finally:
        _chat_request.cancel = prev_cancel
        _chat_request.thinking_override = prev_thinking


def _remaining_chat_seconds() -> float | None:
    deadline = getattr(_chat_request, "deadline", None)
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def chat_with_deadline(client: ChatClient, *, deadline: float, **request: Any) -> str:
    """Bound wall time even for clients without transport timeouts or with SDK retries."""
    result: Future[str] = Future()

    def run() -> None:
        _chat_request.deadline = deadline
        try:
            _remaining_chat_seconds()
            reply = client.chat(**request)
            _remaining_chat_seconds()  # The waiter may not have resumed at the deadline yet.
            result.set_result(reply)
        except BaseException as exc:
            result.set_exception(exc)

    # This private future has no callback; a late answer cannot trigger a retry or delivery.
    threading.Thread(target=run, name="host-turn-model", daemon=True).start()
    return result.result(timeout=max(0.0, deadline - time.monotonic()))


@dataclass(frozen=True, slots=True)
class ChatMessage:
    role: str
    text: str


_THINKING_BUDGETS = {"none": 0, "low": 1024, "medium": 4096, "high": 8192}

# Accepted wire forms for the OpenAI-compatible main-chat web search opt-in.
_WEB_SEARCH_FORMS = ("web_search_options", "openai_tools")
_PROMPT_CACHE_MODES = ("none", "openrouter", "key", "both")


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _extract_openai_usage(usage: Any) -> dict[str, int] | None:
    if usage is None:
        return None
    prompt = _int_or_none(getattr(usage, "prompt_tokens", None))
    completion = _int_or_none(getattr(usage, "completion_tokens", None))
    total = _int_or_none(getattr(usage, "total_tokens", None))
    prompt_details = getattr(usage, "prompt_tokens_details", None)
    completion_details = getattr(usage, "completion_tokens_details", None)
    cached = _int_or_none(getattr(prompt_details, "cached_tokens", None))
    reasoning = _int_or_none(getattr(completion_details, "reasoning_tokens", None))
    if isinstance(usage, dict):
        prompt = prompt if prompt is not None else _int_or_none(usage.get("prompt_tokens"))
        completion = completion if completion is not None else _int_or_none(usage.get("completion_tokens"))
        total = total if total is not None else _int_or_none(usage.get("total_tokens"))
        if cached is None and isinstance(usage.get("prompt_tokens_details"), dict):
            cached = _int_or_none(usage["prompt_tokens_details"].get("cached_tokens"))
        if reasoning is None and isinstance(usage.get("completion_tokens_details"), dict):
            reasoning = _int_or_none(usage["completion_tokens_details"].get("reasoning_tokens"))
    result = {
        k: v for k, v in (
            ("prompt_tokens", prompt),
            ("cached_tokens", cached),
            ("completion_tokens", completion),
            ("reasoning_tokens", reasoning),
            ("total_tokens", total),
        )
        if v is not None
    }
    return result or None


def _extract_gemini_usage(response: Any) -> dict[str, int] | None:
    meta = getattr(response, "usage_metadata", None)
    if meta is None:
        return None
    result = {
        k: v for k, v in (
            ("prompt_tokens", _int_or_none(getattr(meta, "prompt_token_count", None))),
            ("cached_tokens", _int_or_none(getattr(meta, "cached_content_token_count", None))),
            ("completion_tokens", _int_or_none(getattr(meta, "candidates_token_count", None))),
            ("reasoning_tokens", _int_or_none(getattr(meta, "thoughts_token_count", None))),
            ("total_tokens", _int_or_none(getattr(meta, "total_token_count", None))),
        )
        if v is not None
    }
    return result or None


def _is_bad_request(exc: Exception) -> bool:
    if getattr(exc, "status_code", None) == 400:
        return True
    text = str(exc).lower()
    return any(token in text for token in ("400", "bad request", "unknown", "unsupported", "unrecognized"))


#: A-21: markers of the "this model requires adaptive thinking" 400 (error code 2013).
_ADAPTIVE_THINKING_HINTS = (
    "adaptive thinking",
    "reasoning effort none is not allowed",
    "2013",
)


def _is_adaptive_thinking_rejection(exc: Exception) -> bool:
    """Whether a 400-class error says the endpoint refuses both thinking-off forms.

    Adaptive-thinking-only endpoints reject ``reasoning_effort=none`` *and*
    ``extra_body.thinking.type="disabled"``, so the caller retries exactly once with
    ``reasoning_effort="low"`` and no thinking-off field at all
    (see ``OpenAICompatClient._adaptive_thinking_low``).
    """
    if not _is_bad_request(exc):
        return False
    text = str(exc).lower()
    return any(hint in text for hint in _ADAPTIVE_THINKING_HINTS)


class _MainChatOptions:
    # None means unbound (e.g. a worker); "none" explicitly disables main-chat thinking.
    _main_chat_effort: str | None = None
    _reasoning_debug: bool = False
    _thinking_budget: int = 0
    _prompt_cache: str = "none"
    _stream_cancel: bool = False
    _last_usage: dict[str, int] | None = None

    def configure_main_chat(
        self,
        *,
        thinking_effort: str,
        reasoning_debug: bool,
        thinking_budget: int = 0,
        prompt_cache: str = "none",
        stream_cancel: bool = False,
    ) -> None:
        if not isinstance(thinking_effort, str) or thinking_effort not in _THINKING_BUDGETS:
            raise ConfigError("models.main_chat_thinking_effort: expected none, low, medium or high")
        if not isinstance(reasoning_debug, bool):
            raise ConfigError("logging.reasoning_debug: expected a boolean")
        if isinstance(thinking_budget, bool) or not isinstance(thinking_budget, int) or thinking_budget < 0:
            raise ConfigError("models.main_chat_thinking_budget: expected an integer >= 0")
        if not isinstance(prompt_cache, str) or prompt_cache not in _PROMPT_CACHE_MODES:
            raise ConfigError("models.main_chat_prompt_cache: expected none, openrouter, key or both")
        if not isinstance(stream_cancel, bool):
            raise ConfigError("models.main_chat_stream_cancel: expected a boolean")
        self._main_chat_effort = thinking_effort
        self._reasoning_debug = reasoning_debug
        self._thinking_budget = thinking_budget
        self._prompt_cache = prompt_cache
        self._stream_cancel = stream_cancel

    @property
    def last_usage(self) -> dict[str, int] | None:
        return dict(self._last_usage) if self._last_usage is not None else None

    def _effective_effort(self) -> str | None:
        if self._main_chat_effort is None:
            return None
        override = getattr(_chat_request, "thinking_override", None)
        if isinstance(override, str) and override in _THINKING_BUDGETS:
            return override
        return self._main_chat_effort

    def _effective_thinking_budget(self) -> int:
        effort = self._effective_effort() or "none"
        if effort == "none":
            return 0
        if self._thinking_budget > 0:
            return self._thinking_budget
        return _THINKING_BUDGETS[effort]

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

    def close(self) -> None:
        """Close the underlying SDK HTTP client if constructed; never raises."""
        client, self._client = self._client, None
        if client is None:
            return
        for target in (client, getattr(client, "_api_client", None)):
            closer = getattr(target, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    pass
                break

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
                http_options: dict[str, Any] = {}
                if self.endpoint:
                    http_options["base_url"] = self.endpoint
                if self._client_factory is None:
                    http_options["timeout"] = int(_DEFAULT_HTTP_TIMEOUT_SECONDS * 1000)
                if http_options:
                    kwargs["http_options"] = http_options
                self._client = factory(**kwargs)

            request = dict(
                model=self.model,
                contents=contents,
                config=gt.GenerateContentConfig(
                    system_instruction=system_instruction,
                    thinking_config=gt.ThinkingConfig(
                        thinking_budget=self._effective_thinking_budget(),
                        include_thoughts=False,
                    ),
                ),
            )
            for attempt in range(3):
                try:
                    remaining = _remaining_chat_seconds()
                    if remaining is not None:
                        request["config"].http_options = gt.HttpOptions(timeout=max(1, int(remaining * 1000)))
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
        self._last_usage = _extract_gemini_usage(response)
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
        web_search: bool = False,
        web_search_form: str = "web_search_options",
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
        # Opt-in server-side web search. Off by default so the request body stays byte-identical
        # to the pre-patch build. Only the main chat client ever turns this on; background workers
        # and the fallback construct their clients without it.
        self.web_search = bool(web_search)
        form = web_search_form.strip() if isinstance(web_search_form, str) else web_search_form
        if form not in _WEB_SEARCH_FORMS:
            raise ConfigError(
                "web_search_form: must be 'web_search_options' or 'openai_tools'"
            )
        self.web_search_form = form
        self._stream_include_usage = True
        # A-21: one-shot, sticky downgrade for background workers. Once an endpoint rejects
        # ``reasoning_effort=none`` with an "adaptive thinking" 400, every later request from this
        # client sends only ``reasoning_effort=low`` and drops ``extra_body.thinking.type=disabled``
        # (adaptive-thinking-only endpoints reject both "off" forms).
        self._adaptive_thinking_low = False
        # Read-only observation for A-13 diagnostics: whether this turn's response carried any
        # non-empty reasoning_content. Never affects the request body, the return value or errors.
        self._last_reasoning_seen = False

    @property
    def capabilities(self) -> frozenset[str]:
        return self._capabilities

    @property
    def last_reasoning_seen(self) -> bool:
        """Whether the most recent turn's response carried non-empty ``reasoning_content``."""
        return self._last_reasoning_seen

    def _note_reasoning(self, value: Any) -> None:
        """Flag a non-empty reasoning payload; observation only, no logging and no output change."""
        if value is None:
            return
        if isinstance(value, str) and not value:
            return
        self._last_reasoning_seen = True

    def _get_client(self) -> Any:
        if self._client is None:
            factory = self._client_factory
            if factory is None:
                from openai import OpenAI

                factory = OpenAI
            kwargs: dict[str, Any] = {"api_key": self.api_key}
            if self.base_url:
                kwargs["base_url"] = self.base_url
            if self._client_factory is None:
                try:
                    self._client = factory(**kwargs, timeout=_DEFAULT_HTTP_TIMEOUT_SECONDS)
                except TypeError:
                    self._client = factory(**kwargs)
            else:
                self._client = factory(**kwargs)
        return self._client

    def close(self) -> None:
        """Close the underlying OpenAI/httpx client if constructed; never raises."""
        client, self._client = self._client, None
        if client is None:
            return
        closer = getattr(client, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:
                pass

    def _thinking_kwargs(self) -> dict[str, Any]:
        effort = self._effective_effort()
        if effort is None:
            if self._adaptive_thinking_low:
                # A-21 downgraded form: low effort only, no explicit thinking-off field.
                return {"reasoning_effort": "low"}
            if self.thinking_effort is not None:
                return {"reasoning_effort": self.thinking_effort}
            if not self.disable_thinking_kwargs:
                return {}
            return {"reasoning_effort": "none", "extra_body": {"thinking": {"type": "disabled"}}}
        if effort == "none":
            if self._adaptive_thinking_low:
                # Sticky floor: once endpoint rejects none/disabled, never send none again.
                return {"reasoning_effort": "low"}
            return {"reasoning_effort": "none", "extra_body": {"thinking": {"type": "disabled"}}}
        return {"reasoning_effort": effort}

    def _adaptive_thinking_fallback_allowed(self) -> bool:
        """Gate for the one-shot sticky downgrade to ``reasoning_effort=low``.

        True whenever the current request attempted to disable thinking (``effort == "none"``,
        including K-03 ``thinking_override="none"``, or a background worker with
        ``disable_thinking_kwargs=True`` and no explicit tier) and has not already downgraded.
        """
        if self._adaptive_thinking_low:
            return False
        effort = self._effective_effort()
        if effort == "none":
            return True
        if effort is None and self.disable_thinking_kwargs and self.thinking_effort is None:
            return True
        return False

    def _web_search_kwargs(self) -> dict[str, Any]:
        """Return the web-search keyword only when web search is on; nothing otherwise.

        Two wire forms are supported (selected by ``web_search_form``):

        * ``web_search_options`` (default, measured working on OpenAI-compatible relays):
          ``{"web_search_options": {}}``.
        * ``openai_tools``: the OpenAI-compatible server-side search tool,
          ``{"tools": [{"type": "web_search"}]}``.

        Caveat measured on a relay gateway: the ``openai_tools`` form can be silently dropped by
        the relay — no error, no search, possibly still billed. After enabling web search always
        verify with a question that cannot be answered correctly without live data.
        """
        if not self.web_search:
            return {}
        if self.web_search_form == "openai_tools":
            return {"tools": [{"type": "web_search"}]}
        return {"web_search_options": {}}

    def chat(self, *, system_instruction: str, history: list[dict], user_text: str) -> str:
        return self.chat_rich(
            system_instruction=system_instruction, history=history, user_text=user_text, media=(),
        )

    @staticmethod
    def _build_messages(
        system_instruction: str, history: list[dict], user_text: str,
        normalized_media: tuple[dict, ...], *, cache_breakpoints: bool,
    ) -> list[dict[str, Any]]:
        if cache_breakpoints:
            sys_content: Any = [{
                "type": "text", "text": system_instruction, "cache_control": {"type": "ephemeral"},
            }]
        else:
            sys_content = system_instruction
        messages: list[dict[str, Any]] = [{"role": "system", "content": sys_content}]
        for idx, message in enumerate(history):
            text = message["text"]
            if cache_breakpoints and idx == len(history) - 1 and isinstance(text, str):
                msg_content: Any = [{
                    "type": "text", "text": text, "cache_control": {"type": "ephemeral"},
                }]
            else:
                msg_content = text
            messages.append({"role": message["role"], "content": msg_content})
        if normalized_media:
            content: str | list[dict[str, Any]] = [{"type": "text", "text": user_text}]
            content.extend(_openai_media_element(item) for item in normalized_media)
        else:
            content = user_text
        messages.append({"role": "user", "content": content})
        return messages

    def _merge_request_kwargs(
        self, system_instruction: str, options: dict[str, Any], *, cache_key: bool,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        extra_body: dict[str, Any] = {}
        for part in (self._thinking_kwargs(), self._web_search_kwargs(), options):
            for key, value in part.items():
                if key == "extra_body" and isinstance(value, dict):
                    extra_body.update(value)
                else:
                    kwargs[key] = value
        if cache_key:
            digest = hashlib.sha256(system_instruction.encode("utf-8", errors="replace")).hexdigest()[:16]
            extra_body["prompt_cache_key"] = f"companion-{digest}"
        if extra_body:
            kwargs["extra_body"] = extra_body
        return kwargs

    def _consume_stream(self, stream: Any, cancel: threading.Event) -> str:
        visible: list[str] = []
        reasoning_parts: list[str] = []
        usage = None
        try:
            for chunk in stream:
                if cancel.is_set():
                    raise LLMError("openai-compat call cancelled", kind="cancelled")
                chunk_usage = getattr(chunk, "usage", None)
                if chunk_usage is not None:
                    usage = chunk_usage
                choices = getattr(chunk, "choices", None)
                if not choices:
                    continue
                delta = getattr(choices[0], "delta", None)
                if delta is None:
                    continue
                piece = getattr(delta, "content", None)
                if isinstance(piece, str):
                    visible.append(piece)
                thought = getattr(delta, "reasoning_content", None)
                self._note_reasoning(thought)
                if self._reasoning_debug and isinstance(thought, str):
                    reasoning_parts.append(thought)
        finally:
            closer = getattr(stream, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    pass
        if cancel.is_set():
            raise LLMError("openai-compat call cancelled", kind="cancelled")
        self._last_usage = _extract_openai_usage(usage)
        if self._reasoning_debug and reasoning_parts:
            logger.debug("OpenAI reasoning_content: %s", "".join(reasoning_parts))
        return self._require_text("".join(visible) if visible else None)

    def chat_rich(
        self, *, system_instruction: str, history: list[dict], user_text: str,
        media: tuple[dict, ...],
    ) -> str:
        normalized_media = _validate_media(media)
        self._last_reasoning_seen = False
        cancel = getattr(_chat_request, "cancel", None)
        use_stream = bool(self._stream_cancel and cancel is not None)
        cache_mode = self._prompt_cache if self._main_chat_effort is not None else "none"

        def invoke(mode: str, *, include_usage: bool) -> Any:
            sdk = self._get_client()
            remaining = _remaining_chat_seconds()
            options: dict[str, Any] = {}
            if remaining is not None:
                if hasattr(sdk, "with_options"):
                    sdk = sdk.with_options(max_retries=0)
                options["timeout"] = remaining
            messages = self._build_messages(
                system_instruction, history, user_text, normalized_media,
                cache_breakpoints=mode in ("openrouter", "both"),
            )
            kwargs = self._merge_request_kwargs(
                system_instruction, options, cache_key=mode in ("key", "both"),
            )
            if use_stream:
                kwargs["stream"] = True
                if include_usage:
                    kwargs["stream_options"] = {"include_usage": True}
            return sdk.chat.completions.create(model=self.model, messages=messages, **kwargs)

        try:
            try:
                response = invoke(cache_mode, include_usage=self._stream_include_usage)
            except Exception as exc:
                if _is_adaptive_thinking_rejection(exc) and self._adaptive_thinking_fallback_allowed():
                    # A-21: retry exactly once with reasoning_effort=low and no thinking-off field.
                    logger.warning(
                        "Endpoint requires adaptive thinking; retrying once with reasoning_effort=low"
                    )
                    self._adaptive_thinking_low = True
                    response = invoke(cache_mode, include_usage=self._stream_include_usage)
                elif use_stream and self._stream_include_usage and (isinstance(exc, TypeError) or _is_bad_request(exc)):
                    self._stream_include_usage = False
                    try:
                        response = invoke(cache_mode, include_usage=False)
                    except Exception as exc2:
                        if cache_mode != "none" and _is_bad_request(exc2):
                            logger.warning("Prompt cache mode %s rejected by endpoint; disabling", cache_mode)
                            self._prompt_cache = "none"
                            response = invoke("none", include_usage=False)
                        else:
                            raise
                elif cache_mode != "none" and _is_bad_request(exc):
                    logger.warning("Prompt cache mode %s rejected by endpoint; disabling", cache_mode)
                    self._prompt_cache = "none"
                    response = invoke("none", include_usage=self._stream_include_usage)
                else:
                    raise
            if use_stream:
                assert cancel is not None
                return self._consume_stream(response, cancel)
        except LLMError:
            raise
        except Exception as exc:
            raise LLMError(f"openai-compat call failed: {exc}") from exc
        self._last_usage = _extract_openai_usage(getattr(response, "usage", None))
        message = response.choices[0].message
        reasoning = getattr(message, "reasoning_content", None)
        self._note_reasoning(reasoning)
        if self._reasoning_debug and reasoning:
            logger.debug("OpenAI reasoning_content: %s", reasoning)
        return self._require_text(getattr(message, "content", None))

    # ------------------------------------------------------------------ tool calling
    # 工具调用式联网（K-06）专用入口：与 chat()/chat_rich() 完全独立，不改动任何既有契约。
    # 这里**故意不带** _web_search_kwargs()：联网改由模型主动调工具、引擎自己执行，
    # 不再依赖各家网关的 web_search_options / web_search_preview 等私有字段。

    def build_messages(
        self, *, system_instruction: str, history: list[dict], user_text: str,
    ) -> list[dict[str, Any]]:
        """Plain-text message list for the tool-calling path, honoring main-chat prompt cache."""
        cache_mode = self._prompt_cache if self._main_chat_effort is not None else "none"
        return self._build_messages(
            system_instruction, history, user_text, (),
            cache_breakpoints=cache_mode in ("openrouter", "both"),
        )

    def complete(
        self, messages: list[dict[str, Any]], *, tools: list[dict[str, Any]] | None = None,
    ) -> tuple[str, list[dict[str, str]]]:
        """One non-streaming completion over raw messages; returns ``(text, tool_calls)``.

        ``tool_calls`` is a normalised list of ``{"id", "name", "arguments"}`` (arguments is the
        raw JSON string the model produced). An endpoint that ignores ``tools`` simply returns an
        empty list, which the caller treats as "this model cannot call tools".
        """
        self._last_reasoning_seen = False
        cache_mode = self._prompt_cache if self._main_chat_effort is not None else "none"
        sys_text = _extract_system_text(messages)

        def invoke(mode: str, req_messages: list[dict[str, Any]]) -> Any:
            sdk = self._get_client()
            options: dict[str, Any] = {}
            remaining = _remaining_chat_seconds()
            if remaining is not None:
                if hasattr(sdk, "with_options"):
                    sdk = sdk.with_options(max_retries=0)
                options["timeout"] = remaining
            kwargs: dict[str, Any] = {}
            extra_body: dict[str, Any] = {}
            for part in (self._thinking_kwargs(), options):
                for key, value in part.items():
                    if key == "extra_body" and isinstance(value, dict):
                        extra_body.update(value)
                    else:
                        kwargs[key] = value
            if mode in ("key", "both"):
                digest = hashlib.sha256(sys_text.encode("utf-8", errors="replace")).hexdigest()[:16]
                extra_body["prompt_cache_key"] = f"companion-{digest}"
            if extra_body:
                kwargs["extra_body"] = extra_body
            if tools:
                kwargs["tools"] = tools
                kwargs["tool_choice"] = "auto"
            return sdk.chat.completions.create(model=self.model, messages=req_messages, **kwargs)

        try:
            active_messages = messages
            active_mode = cache_mode
            for _ in range(3):
                try:
                    response = invoke(active_mode, active_messages)
                    break
                except Exception as exc:
                    if _is_adaptive_thinking_rejection(exc) and self._adaptive_thinking_fallback_allowed():
                        logger.warning(
                            "Endpoint requires adaptive thinking; retrying once with reasoning_effort=low"
                        )
                        self._adaptive_thinking_low = True
                        continue
                    if active_mode != "none" and _is_bad_request(exc):
                        logger.warning("Prompt cache mode %s rejected by endpoint; disabling", active_mode)
                        self._prompt_cache = "none"
                        active_mode = "none"
                        active_messages = _strip_cache_control(active_messages)
                        continue
                    raise
        except LLMError:
            raise
        except Exception as exc:
            # 端点拒绝（422 / 400 等）时把 SDK 异常串落一条 WARNING：它通常带响应体里的原因，
            # 是排查「工具链路被中转站拒」的唯一线索（2026-12-23 实测需要）。
            logger.warning("openai-compat tool call failed: %s", str(exc)[:400])
            raise LLMError(f"openai-compat tool call failed: {exc}") from exc

        self._last_usage = _extract_openai_usage(getattr(response, "usage", None))
        choices = getattr(response, "choices", None) or []
        message = getattr(choices[0], "message", None) if choices else None
        if message is None:
            return "", []
        reasoning = getattr(message, "reasoning_content", None)
        self._note_reasoning(reasoning)
        if self._reasoning_debug and reasoning:
            logger.debug("OpenAI reasoning_content: %s", reasoning)
        content = getattr(message, "content", None)
        text = content if isinstance(content, str) else ""
        calls: list[dict[str, str]] = []
        for call in getattr(message, "tool_calls", None) or []:
            function = getattr(call, "function", None)
            calls.append({
                "id": str(getattr(call, "id", "") or ""),
                "name": str(getattr(function, "name", "") or ""),
                "arguments": str(getattr(function, "arguments", "") or ""),
            })
        return text, calls


_GEMINI_OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"


def background_openai_kwargs(config: Config) -> dict[str, Any]:
    """Resolve worker-only OpenAICompatClient arguments, independent of main-chat options."""
    slot = getattr(config, "background_api", BackgroundApiCfg())
    key, endpoint, model = slot.api_key.strip(), slot.endpoint.strip(), slot.model.strip()
    # A legacy GLM key selects its own slot as a unit. Never mix it with a partially
    # specified background_api: missing fields in the new slot inherit from main chat.
    if not (key or endpoint or model) and config.api_keys.glm.strip():
        kwargs: dict[str, Any] = dict(
            api_key=config.api_keys.glm, model=config.models.fast_worker_a,
            base_url=config.endpoints.glm, provider="glm", disable_thinking_kwargs=True,
        )
    else:
        endpoint = endpoint or config.endpoints.gemini.strip()
        if not endpoint and config.models.main_chat_protocol == "google":
            endpoint = _GEMINI_OPENAI_BASE_URL
        kwargs = dict(
            api_key=key or config.api_keys.gemini, model=model or config.models.main_chat,
            base_url=endpoint, provider="background" if key else "gemini",
            disable_thinking_kwargs=True,
        )
    # Background thinking tier (default ``none`` keeps the request body byte-identical to the
    # pre-patch build). Any non-``none`` tier adds only ``reasoning_effort``; the explicit
    # thinking-off field is never sent alongside it.
    effort = getattr(config.models, "background_thinking_effort", "none")
    if not isinstance(effort, str):
        effort = "none"
    effort = effort.strip().lower()
    if effort in ("low", "medium", "high"):
        kwargs["thinking_effort"] = effort
    return kwargs


class _StructuredBackgroundClient(OpenAICompatClient):
    """Mirror the agy task-card wire contract using a portable JSON prompt."""

    def __init__(self, *, json_schema: dict, result_key: str, tail: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        schema = validate_agy_schema(json_schema)
        slot = schema.get("properties", {}).get(result_key)
        if not isinstance(slot, dict):
            raise ConfigError("background task: result_key must be declared in schema properties")
        declared = slot.get("type")
        types = {"string": str, "array": list, "object": dict}
        names = [declared] if isinstance(declared, str) else declared
        self._expected = (list,) if result_key == "facts" else tuple(types[t] for t in names if t in types)
        self._result_key = result_key
        self._tail = tail
        # Freeze the validated card, including the host snapshot for dynamic Mod jobs.
        self._schema_text = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))

    def chat(self, *, system_instruction: str, history: list[dict], user_text: str) -> str:
        if self._tail:
            user_text += "\n\n" + self._tail
        # A task may describe the slot's contents as plain text (e.g. digest). Make
        # the JSON envelope explicit even for relays without response_format support.
        system_instruction += (
            "\n\n以上格式要求适用于结果字段的内容。最终只输出符合以下 JSON Schema 的 JSON 对象，"
            "不要代码围栏或解释：\n" + self._schema_text
        )
        raw = super().chat(system_instruction=system_instruction, history=history, user_text=user_text)
        try:
            payload = parse_json_lenient(raw)
        except ValueError as exc:
            raise LLMError("background task returned invalid JSON", kind="bad_output") from exc
        value = payload.get(self._result_key) if isinstance(payload, dict) else None
        if not isinstance(value, self._expected):
            raise LLMError("background task returned an invalid result slot", kind="bad_output")
        return json.dumps(value, ensure_ascii=False)


def build_background_openai_client(
    config: Config, *, json_schema: dict | None = None, tail: str = "", result_key: str = "facts",
    validated_schema: dict | None = None, client_factory: Callable[..., Any] | None = None,
) -> OpenAICompatClient:
    """Use raw text for legacy purify, or return the JSON-encoded slot for a task card."""
    kwargs = background_openai_kwargs(config)
    if client_factory is not None:
        kwargs["client_factory"] = client_factory
    schema = validated_schema if validated_schema is not None else json_schema
    if schema is None:
        return OpenAICompatClient(**kwargs)
    return _StructuredBackgroundClient(json_schema=schema, result_key=result_key, tail=tail, **kwargs)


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
            # Keep legacy guards, then deny every observed init.tools entry except finish.
            "command(*)", "read_file(*)", "write_file(*)", "read_url(*)", "execute_url(*)",
            "mcp(*)", "unsandboxed(*)",
            "read_url_content(*)", "search_web(*)", "open_browser_url(*)", "read_browser_page(*)",
            "execute_browser_javascript(*)", "browser_click_element(*)", "browser_drag_pixel_to_pixel(*)",
            "browser_get_dom(*)", "browser_get_network_request(*)", "browser_input(*)",
            "browser_list_network_requests(*)", "browser_mouse_down(*)", "browser_mouse_up(*)",
            "browser_move_mouse(*)", "browser_press_key(*)", "browser_refresh_page(*)",
            "browser_resize_window(*)", "browser_scroll(*)", "browser_scroll_dom(*)",
            "browser_select_option(*)", "browser_subagent(*)", "capture_browser_console_logs(*)",
            "capture_browser_screenshot(*)", "click_browser_pixel(*)", "list_browser_pages(*)",
            "run_command(*)", "command_status(*)", "send_command_input(*)",
            "view_file(*)", "write_to_file(*)", "replace_file_content(*)", "multi_replace_file_content(*)",
            "sed_file(*)", "list_dir(*)", "grep_search(*)", "find_by_name(*)",
            "notebook_edit(*)", "notebook_execution(*)", "read_resource(*)", "list_resources(*)",
            "call_mcp_tool(*)", "schedule(*)", "manage_task(*)", "manage_inbox(*)", "send_message(*)",
            "search_marketplace(*)", "generate_image(*)", "delete_knowledge(*)", "define_subagent(*)",
            "invoke_subagent(*)", "manage_subagents(*)", "run_workflow(*)", "list_plugin_accounts(*)",
            "ask_permission(*)", "ask_custom_permission(*)", "ask_question(*)", "list_permissions(*)",
            "wait(*)", "wait_5_seconds(*)",
        ],
    },
    "toolPermission": "strict",
    "disableSlashCommands": True,
}

# Windows CreateProcess allows 32767 UTF-16 code units including the final NUL.
# Apply the same ceiling after argv escaping on all platforms for consistent preflight.
MAX_ARGV_CHARS = 32766


def validate_agy_schema(schema: Any) -> dict:
    # Keep optional task-card validation out of the main chat client's import chain.
    from app.agy_schema import validate_agy_schema as validate

    return validate(schema)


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


# --------------------------------------------------------------------------- 事后工具校验
#
# 这是**第二道防线**，不是执行前拦截：``subprocess.run`` 一次性跑完才返回，``init.tools`` 只能在
# 进程结束之后拿到，所以无法在模型启动前检查。静态 deny 清单是第一道防线（若 agy 尊重 deny，
# 副作用不会发生）；这里只保证「deny 若未生效，能发现并整次丢弃产出」，绝不声称副作用不会发生。
# 校验失败时一律走既有失败隔离路径（``LLMError(kind="tool_attempt")``），不向外抛新异常类型。

#: 联网通道唯一允许出现在 **tool steps**（模型实际尝试调用的工具）里的工具名。
#: 注意：``init.tools`` 是 agy 会话的**环境注册表**（CLI 里存在的全部内置工具），不是「本次允许
#: 调用的清单」；``--settings`` 的 ``permissions.deny`` 只影响权限审批，从不裁剪注册表。
_AGY_DEFAULT_ALLOWED_TOOLS = frozenset({"finish"})


def _agy_channel_policy(settings: dict | None) -> tuple[frozenset[str], bool]:
    """Return ``(allowed_tools, allow_tool_steps)`` for the channel identified by ``settings``.

    The C6c read-only network channel is recognised **only** by the exact
    ``app.net_explore.NET_EXPLORE_SETTINGS`` object (or an equal copy). Everything else — the
    default settings, ``None`` and any unknown custom settings — falls back to the strictest
    default policy, so an unknown configuration can never widen the permission set.
    """
    if settings is not None:
        try:
            from app.net_explore import NET_EXPLORE_ALLOWED_TOOLS, NET_EXPLORE_SETTINGS
        except Exception:  # pragma: no cover - defensive: the net channel module is optional
            return _AGY_DEFAULT_ALLOWED_TOOLS, False
        try:
            is_net_channel = settings is NET_EXPLORE_SETTINGS or settings == NET_EXPLORE_SETTINGS
        except Exception:  # pragma: no cover - defensive: exotic mapping types
            is_net_channel = False
        if is_net_channel:
            return frozenset(NET_EXPLORE_ALLOWED_TOOLS), True
    return _AGY_DEFAULT_ALLOWED_TOOLS, False


def _agy_documents(stdout: str) -> list[Any]:
    """Every JSON document in ``stdout`` (a superset of what ``_parse_agy_output`` inspects)."""
    documents: list[Any] = list(_iter_json_lines(stdout))
    try:
        whole = json.loads(stdout)
    except (json.JSONDecodeError, ValueError):
        whole = None
    if isinstance(whole, dict) and whole not in documents:
        documents.append(whole)
    return documents


def _collect_init_tools(documents) -> tuple[list[str] | None, bool]:
    """Return ``(registered_tool_names, malformed)`` from every ``init`` envelope.

    ``None`` means no ``init`` document listed ``tools`` at all: legacy output shapes stay
    compatible and keep relying on the static deny list. ``malformed`` is ``True`` when an
    ``init`` envelope carried a ``tools`` value that cannot be verified.
    """
    names: list[str] | None = None
    malformed = False
    stack = list(documents)
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            init = node.get("init")
            is_envelope = node.get("event") == "init" or node.get("type") == "init"
            # 只有 init 信封才读 tools：结果载荷里的任意 "init" 字段是模型数据，不能当注册表。
            if is_envelope or (
                isinstance(init, dict) and "tools" in init
                and node.get("event") != "result" and "structured_output" not in node
            ):
                holders = [init] if isinstance(init, dict) else []
                if not holders and is_envelope:
                    holders = [node]
                for holder in holders:
                    if "tools" not in holder:
                        continue
                    tools = holder["tools"]
                    if not isinstance(tools, (list, tuple)):
                        malformed = True
                        continue
                    if names is None:
                        names = []
                    for tool in tools:
                        if isinstance(tool, str):
                            names.append(tool)
                        elif isinstance(tool, dict) and isinstance(tool.get("name"), str):
                            names.append(tool["name"])
                        else:
                            malformed = True
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return names, malformed


def _tool_step_name(node: dict) -> str | None:
    """Best-effort tool name of a ``step_type == "tool"`` step; ``None`` when it cannot be read."""
    for key in ("tool_name", "name"):
        value = node.get(key)
        if isinstance(value, str) and value.strip():
            return value
    for key in ("tool_info", "tool_call", "tool"):
        holder = node.get(key)
        if isinstance(holder, str) and holder.strip():
            return holder
        if isinstance(holder, dict):
            for inner in ("name", "tool_name"):
                value = holder.get(inner)
                if isinstance(value, str) and value.strip():
                    return value
            function = holder.get("function")
            if isinstance(function, dict):
                value = function.get("name")
                if isinstance(value, str) and value.strip():
                    return value
    return None


def _collect_tool_step_names(documents) -> list[str | None]:
    """Names of every tool step anywhere in the documents (``None`` = name could not be read)."""
    names: list[str | None] = []
    stack = list(documents)
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if node.get("step_type") == "tool":
                names.append(_tool_step_name(node))
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return names


def _agy_tool_violation(
    stdout: str, allowed_tools: frozenset[str], allow_tool_steps: bool,
) -> str | None:
    """Audit one finished agy run; ``None`` means the run may be adopted.

    ``init.tools`` 是 agy 会话的**环境注册表**（CLI 里存在的全部内置工具，实测 59 项），
    **不是**「本次允许模型调用的清单」；``--settings`` 的 ``permissions.deny`` 只影响权限审批，
    从不裁剪注册表。因此**注册表不参与越权判定** —— 真正的安全边界是「模型实际尝试调用的
    tool steps」。``init.tools`` 不可解析时只记一条脱敏 WARNING，仍然只按 steps 判定
    （2026-12-19 真机事故：按注册表判定会把所有 agy 通道的产出 100% 丢弃）。

    The returned reason is a fixed, sanitized phrase carrying counts only — never raw output,
    tool arguments or credentials.
    """
    documents = _agy_documents(stdout)
    _registered, malformed = _collect_init_tools(documents)
    if malformed:
        logger.warning("agy cli init.tools could not be verified; relying on tool steps")
    steps = _collect_tool_step_names(documents)
    if steps:
        if not allow_tool_steps:
            return f"agy cli attempted {len(steps)} tool step(s)"
        unauthorized = [name for name in steps if name is None or name not in allowed_tools]
        if unauthorized:
            return f"agy cli attempted {len(unauthorized)} unauthorized tool step(s)"
    return None


# Direct synchronous callers and queued jobs share agy-settings.json and agy.log.
# Re-entrant so that a queue worker which already holds this lock as an ``extra_locks`` entry can
# still run the client on the same thread; every other thread stays strictly excluded.
_AGY_RUN_LOCK = threading.RLock()


class _AgyQueueBudgetExhausted(Exception):
    """Internal sentinel: the queued task's deadline left no budget (never escapes this module).

    It is deliberately NOT an ``OSError``/``TimeoutError`` subclass, so it cannot be swallowed or
    re-wrapped by the client's own error mapping; it is converted to ``FastWorkerTimeoutError``
    outside the mapped ``try`` block.
    """


def _current_queue_deadline() -> float | None:
    """Monotonic deadline of the running fast-worker task, or ``None`` for direct synchronous calls.

    The import is lazy and defensive: no queue and no worker thread is created here, and an
    unavailable executor simply means "no deadline" (byte-for-byte legacy behaviour).
    """
    try:
        from app.fast_worker_queue import current_task_deadline
    except Exception:  # pragma: no cover - defensive: the executor base is optional at runtime
        return None
    try:
        deadline = current_task_deadline()
    except Exception:  # pragma: no cover - defensive
        return None
    if isinstance(deadline, bool) or not isinstance(deadline, (int, float)):
        return None
    return float(deadline)


def _queue_timeout_error(message: str) -> BaseException:
    """Build the queue-level timeout error (``FastWorkerTimeoutError``, a ``TimeoutError``/``OSError``).

    It must be raised outside the client's ``except (OSError, ValueError)`` mapping so a queue budget
    exhaustion is never re-wrapped into ``LLMError(kind="api_error")``.
    """
    from app.fast_worker_queue import FastWorkerTimeoutError

    return FastWorkerTimeoutError(message)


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
        validated_schema: dict | None = None,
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
        # Keep the caller's object identity for legacy static-schema consumers; validation returns
        # a separate per-call snapshot.
        self._json_schema = PURIFY_JSON_SCHEMA if json_schema is None else json_schema
        self._tail = tail
        self._settings = _AGY_DEFAULT_SETTINGS if settings is None else settings
        self._result_key = result_key
        # A supplied host snapshot marks a dynamic card (CC-06); even a malformed snapshot must
        # reach the strict revalidation path rather than silently reverting to legacy dispatch.
        self._validated_schema = validated_schema

    @property
    def model(self) -> str:
        """Configured model name, mirrored for archive provenance (read-only)."""
        return self._model

    def _prepare_workdir(self, workdir: Path, settings_file: Path) -> None:
        settings = json.dumps(self._settings, ensure_ascii=False)
        workdir.mkdir(parents=True, exist_ok=True)
        settings_file.write_text(settings, encoding="utf-8")

    def _argv(self, settings_file: Path, workdir: Path, schema: dict | None = None) -> list[str]:
        schema = self._json_schema if schema is None else schema
        return [
            *self._command,
            "--model", self._model,
            "--effort", self._effort,
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--json-schema", json.dumps(schema, ensure_ascii=False, separators=(",", ":")),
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

        # Revalidate the host snapshot on each call; only legacy static callers may fall back to
        # an out-of-subset schema (e.g. {}). Object slots always require a validated snapshot.
        dynamic = self._validated_schema is not None
        source = self._validated_schema if dynamic else self._json_schema
        allows_object = False
        try:
            schema = validate_agy_schema(source)
            if isinstance(schema, dict):
                from app.agy_schema import schema_allows_object_slot

                allows_object = schema_allows_object_slot(schema, self._result_key)
        except (ConfigError, ImportError, SyntaxError):
            schema = None
        except Exception:
            raise _agy_error("bad_output", "agy cli json schema validation failed") from None
        if not isinstance(schema, dict):
            schema = None
        if dynamic:
            properties = schema.get("properties") if schema is not None else None
            if (
                schema is None or schema.get("type") != "object"
                or not isinstance(properties, dict) or not isinstance(properties.get(self._result_key), dict)
            ):
                raise _agy_error("bad_output", "agy cli dynamic json schema is invalid")
        sent_schema = self._json_schema if schema is None else schema

        # Preflight and launch must use the same resolved paths. Do not create the directory or
        # start the model until the escaped command line and stdin payload have been checked.
        try:
            workdir = self._workdir.resolve()
            settings_path = workdir / "agy-settings.json"
        except (OSError, ValueError, RuntimeError):
            raise _agy_error("api_error", "agy cli workdir resolution failed") from None
        try:
            argv = self._argv(settings_path, workdir, sent_schema)
            cmdline = subprocess.list2cmdline(argv)
            if "\0" in cmdline:
                raise ValueError("embedded NUL")
            argv_units = len(cmdline.encode("utf-16-le")) // 2
        except UnicodeError:
            raise _agy_error("bad_output", "agy cli command line is not valid UTF-16") from None
        except (OSError, TypeError, ValueError, RuntimeError, OverflowError):
            raise _agy_error("api_error", "agy cli command line preparation failed") from None
        if argv_units > MAX_ARGV_CHARS:
            raise _agy_error(
                "api_error",
                f"agy cli command line exceeds {MAX_ARGV_CHARS} UTF-16 code units",
            )

        try:
            payload = self._stdin_payload(system_instruction, user_text, self._tail)
            payload.encode("utf-8")  # subprocess otherwise encodes stdin after process creation.
        except (TypeError, ValueError):
            raise _agy_error("bad_output", "agy cli input is not valid UTF-8 text") from None

        # A queued task (CC-07) carries a monotonic deadline; a direct synchronous call has none and
        # keeps the legacy behaviour (blocking lock, original subprocess timeout, no queue/thread).
        deadline = _current_queue_deadline()
        budget_limited = False
        try:
            if deadline is None:
                _AGY_RUN_LOCK.acquire()
            else:
                remaining = deadline - time.monotonic()
                # Never wait behind another agy run once the budget is gone: no workdir setup, no process.
                if remaining <= 0 or not _AGY_RUN_LOCK.acquire(timeout=remaining):
                    raise _AgyQueueBudgetExhausted()
            try:
                if deadline is not None and time.monotonic() >= deadline:
                    # The budget may have been consumed while waiting for the lock.
                    raise _AgyQueueBudgetExhausted()
                try:
                    self._prepare_workdir(workdir, settings_path)
                except (OSError, TypeError, ValueError, RuntimeError):
                    raise _agy_error("api_error", "agy cli workdir setup failed") from None

                cwd = str(workdir)
                env = self._environment(cwd)
                run_timeout: float = self._timeout_seconds
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        # Re-check right before launching: an expired task never starts a process.
                        raise _AgyQueueBudgetExhausted()
                    if remaining < run_timeout:
                        run_timeout = remaining
                        budget_limited = True

                process = subprocess.run(
                    argv, cwd=cwd, env=env, input=payload,
                    capture_output=True, text=True, encoding="utf-8", timeout=run_timeout,
                )
            finally:
                _AGY_RUN_LOCK.release()
        except _AgyQueueBudgetExhausted:
            raise _queue_timeout_error(
                "fast worker task deadline exhausted before the agy run started"
            ) from None
        except subprocess.TimeoutExpired as exc:
            if budget_limited:
                # The subprocess timeout was shortened by the queue budget, not by the client itself:
                # report it as a task timeout without echoing argv/stderr (dynamic cards stay redacted).
                raise _queue_timeout_error(
                    "fast worker task deadline exhausted during the agy run"
                ) from None
            # The exception can include argv, and stderr can echo a task card.
            raise _agy_error("timeout", "agy cli subprocess timed out", None if dynamic else exc.stderr) from (
                None if dynamic else exc
            )
        except UnicodeError:
            raise _agy_error("bad_output", "agy cli input or output is not valid UTF-8") from None
        except (OSError, ValueError) as exc:
            kind = "not_found" if isinstance(exc, (FileNotFoundError, PermissionError)) else "api_error"
            message = "agy cli could not start" if dynamic else f"agy cli could not start: {exc}"
            raise _agy_error(kind, message) from (None if dynamic else exc)

        stderr = process.stderr
        diagnostic_stderr = None if dynamic else stderr
        if process.returncode != 0:
            raise _agy_error(
                _agy_failure_kind(stderr), f"agy cli exited with code {process.returncode}", diagnostic_stderr,
            )

        result, tool_steps = _parse_agy_output(process.stdout)
        if result is None:
            if "AGY_ERROR" in stderr:
                raise _agy_error("api_error", "agy cli reported an API error", diagnostic_stderr)
            raise _agy_error("bad_output", "agy cli returned no JSON result", diagnostic_stderr)
        if result.get("finished_reason") is not None:
            raise _agy_error("timeout", "agy cli reported an unfinished result", diagnostic_stderr)
        if "AGY_ERROR" in stderr:
            raise _agy_error("api_error", "agy cli reported an API error", diagnostic_stderr)
        if result.get("status") != "SUCCESS":
            raise _agy_error("api_error", "agy cli result status was not SUCCESS", diagnostic_stderr)
        # 事后解析拦截：丢弃整次产出并走既有失败隔离路径，恰一条脱敏日志（不含原始输出 / 工具参数 / 凭据）。
        allowed_tools, allow_tool_steps = _agy_channel_policy(self._settings)
        violation = _agy_tool_violation(process.stdout, allowed_tools, allow_tool_steps)
        if violation is not None:
            logger.warning("agy cli run discarded after post-hoc tool audit: %s", violation)
            raise _agy_error("tool_attempt", "agy cli attempted to call a tool", diagnostic_stderr)
        if tool_steps and not allow_tool_steps:
            raise _agy_error("tool_attempt", "agy cli attempted to call a tool", diagnostic_stderr)
        structured = result.get("structured_output")
        value = structured.get(self._result_key) if isinstance(structured, dict) else None
        # "facts" keeps the original list-only contract (purify); other keys accept str or list, and
        # additionally a JSON object when the validated schema explicitly declares that slot as object.
        if self._result_key == "facts":
            expected: tuple[type, ...] = (list,)
        elif allows_object:
            expected = (str, list, dict)
        else:
            expected = (str, list)
        if not isinstance(value, expected):
            slot = "result slot" if dynamic else self._result_key
            raise _agy_error("bad_output", f"agy cli result did not contain a valid {slot}", diagnostic_stderr)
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
