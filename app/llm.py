"""统一聊天客户端协议（D14）与三个实现；默认显式关闭 Thinking。"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from app.config import ConfigError


class LLMError(Exception):
    """聊天客户端层错误。"""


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
