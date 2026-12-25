"""Protocol-independent conversation flow and local diagnostics."""

import json
import logging
import re
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from app.capabilities import MEDIA_STRIPPED_NOTICE, declared_capabilities, negotiate
from app.config import Config, OutputCfg
from app.context_builder import BuiltContext, ContextBuildError, ContextBuilder
from app.host_turn import HostTurnRequest
from app.llm import ChatClient, LLMError, chat_with_deadline, main_chat_call_context
from app.memory_pager import EvictResult, MemoryPager, PagerError, estimate_tokens
from app.media import MediaLibrary, is_local_media_ref
from app.rawlog import RawLog, RawLogError, RawMessage
from app.retrieval import Hit, RetrievalError, Retriever
from app.store import Store, StoreError
from app.tool_search import (
    default_exchange_rate_executor,
    default_fetch_executor,
    default_search_executor,
    default_weather_executor,
    run_tool_search,
)

if TYPE_CHECKING:
    from app.mod_host import OutboundMessage

logger = logging.getLogger(__name__)

_PROMPT_TAGS = ("soul", "user_profile", "recalled_memories", "turn_context")
_REMINDER_PREFIXES = ("早点", "快去", "赶紧", "多穿", "回来跟我说", "回来再", "说一声", "跟我汇报", "回来汇报")
_CJK_INNER_SPACES = re.compile(r"(?<=[\u4e00-\u9fff])[ \u3000]+(?=[\u4e00-\u9fff])")

_THINK_OPEN = re.compile(r"<\s*think\b", re.IGNORECASE)
_THINK_CLOSE = re.compile(r"</think\s*>", re.IGNORECASE)
# Recognize malformed bubble markup too: it must not trigger the legacy fallback.
_BUBBLE_TAG = re.compile(
    r"<(?:(?P<open>bubble>)|(?P<close>/bubble>)|[\s,，、.:：;；]*/?[\s,，、.:：;；]*bubble\b)",
    re.IGNORECASE,
)
_META_BUBBLE = re.compile(
    r"(?a:\b(?:turn_context|system_instruction)\b)|生成回复|待回复|让我看看历史|<\s*/?\s*think\b",
    re.IGNORECASE,
)
_TRIVIAL_REASONING_CUES = re.compile(
    r"[?？]|吗|呢|啥|哪|几|什么|为什么|为啥|怎么|如何|帮我|帮忙|记得|上次|之前|"
    r"建议|分析|查一下|搜一下|算一下|翻译|总结|解释|对比|计划|安排|日程|提醒|https?://",
    re.IGNORECASE,
)
_TRIVIAL_MAX_CORE_CHARS = 12

# Rich-media stripping (output.strip_rich_media). Markdown images keep their alt text; HTML
# media tags go away whole. Plain links, other HTML tags and Markdown tables are never matched.
_HTML_TAG_BODY = r"(?:[^>\"']|\"[^\"]*\"|'[^']*')*"
_MD_IMAGE = re.compile(
    r"!\[((?:[^\[\]\\]|\\.|\[(?:[^\[\]\\]|\\.)*\])*)\]\(\s*"
    r"(?:[^()\\\s]|\\.|\((?:[^()\\]|\\.)*\))*\s*\)"
)
_HTML_MEDIA_BLOCK = re.compile(
    r"<(audio|video)\b" + _HTML_TAG_BODY + r">.*?</\1\s*>", re.IGNORECASE | re.DOTALL
)
_HTML_IMG_TAG = re.compile(r"<img\b" + _HTML_TAG_BODY + r">", re.IGNORECASE)
_HTML_MEDIA_TAG = re.compile(r"</?(?:audio|video)\b" + _HTML_TAG_BODY + r">", re.IGNORECASE)


def _markdown_image_alt(match: "re.Match[str]") -> str:
    """Keep only the alt text of a Markdown image; an empty alt removes the image whole."""
    return match.group(1).strip()


def _strip_rich_media(text: str) -> str:
    """Remove Markdown images and HTML img/audio/video markup from a whole reply."""
    text = _HTML_MEDIA_BLOCK.sub("", text)
    text = _HTML_IMG_TAG.sub("", text)
    text = _HTML_MEDIA_TAG.sub("", text)
    return _MD_IMAGE.sub(_markdown_image_alt, text)


class CoreError(Exception):
    """The core is unconfigured or a local conversation operation failed."""


class HostTurnTimeout(CoreError):
    """The host model exhausted its configured wait budget."""


def split_bubbles(text: str) -> list[str]:
    normalized = re.sub(r"(?:\r?\n){2,}", "|||", text)
    return [bubble for part in re.split(r"\|{3,}", normalized) if (bubble := part.strip())]


def sanitize_reply(text: str, output_cfg: OutputCfg) -> str:
    """Apply opted-in mechanical cleanup before persisting a reply."""
    if not any((
        output_cfg.strip_bubbles,
        output_cfg.collapse_inner_newlines,
        output_cfg.drop_lone_pipes,
        output_cfg.drop_cjk_inner_spaces,
        output_cfg.drop_trailing_reminder,
        output_cfg.strip_rich_media,
    )):
        return text

    if output_cfg.strip_rich_media:
        # Rich media is stripped from the whole reply before any bubble-level cleanup.
        text = _strip_rich_media(text)

    parts = []
    # Splitting first protects all separators, including blank lines, without a sentinel
    # that could collide with model text. The splitter also strips each original bubble.
    for bubble in split_bubbles(text):
        if output_cfg.collapse_inner_newlines:
            bubble = re.sub(r"\r?\n", "", bubble)
        if output_cfg.drop_lone_pipes:
            bubble = bubble.replace("|", "")
        if output_cfg.drop_cjk_inner_spaces:
            bubble = _CJK_INNER_SPACES.sub("", bubble)
        # Deletions can expose separators within a part (e.g. pipes across a newline).
        parts.extend(split_bubbles(bubble))

    # Rejoining stripped parts can extend a separator run at a bubble boundary.
    bubbles = split_bubbles("|||".join(parts))
    if output_cfg.drop_trailing_reminder and bubbles:
        *earlier, last = bubbles
        if earlier and last.rstrip("。！!？?～~").rstrip().startswith(_REMINDER_PREFIXES):
            # Never remove the only nonempty bubble.
            bubbles = earlier
    return "|||".join(bubbles)


def is_meta_bubble(text: str) -> bool:
    """Check one outgoing bubble for high-specificity internal narration markers."""
    return _META_BUBBLE.search(text) is not None


def parse_guarded_reply(
    text: str, output_cfg: OutputCfg, *, log: bool = True, stats: dict | None = None,
) -> str | None:
    """Return safe reply text, or None when the turn was polluted and must be retried.

    Only call in guarded mode; neither output debug switch can bypass these checks.
    The result is already cleaned and ready for storage and legacy splitting.

    ``None`` means the turn yielded no safe bubble at all (reasoning residue, malformed or
    empty tags, or every bubble carrying internal-narration markers). In guarded mode that
    is treated as pollution: the caller re-asks the turn once and sends nothing if it recurs.
    ``log=False`` keeps the legacy-splitting fallback silent for callers that report once.

    ``stats`` is an optional caller-owned observation dict (A-13). When given, only three
    observation keys are written: ``l1_tagged`` / ``l1_fallback`` / ``think_truncated``.
    The return value, the ``None`` semantics and the logging switch are unchanged.
    """
    truncations = 0
    tail_start = 0
    for close in _THINK_CLOSE.finditer(text):
        tail_start = close.end()
        truncations += 1
    if stats is not None:
        stats["l1_tagged"] = False
        stats["l1_fallback"] = False
        stats["think_truncated"] = truncations
    if tail_start:
        text = text[tail_start:]
        if not text.strip():
            return None  # Nothing but reasoning residue survived the truncation.
    if _THINK_OPEN.search(text):
        return None  # Unclosed <think> tag after truncation: treat as polluted.

    bodies: list[str] = []
    body_start: int | None = None
    for tag in _BUBBLE_TAG.finditer(text):
        if tag.group("open") and body_start is None:
            body_start = tag.end()
        elif tag.group("close") and body_start is not None:
            bodies.append(text[body_start:tag.start()])
            body_start = None
        else:
            return None  # Malformed, nested, or unmatched bubble markup.
    if body_start is not None:
        return None

    if bodies:
        # Padding keeps literal boundary pipes from merging into the separator.
        text = " ||| ".join(bodies)
        if stats is not None:
            stats["l1_tagged"] = True
    else:
        if stats is not None:
            stats["l1_fallback"] = True
        if log:
            logger.warning("Guarded reply has no bubble tags; using legacy bubble splitting")

    cleaned = sanitize_reply(text, output_cfg)
    bubbles = split_bubbles(cleaned)
    safe = [bubble for bubble in bubbles if not is_meta_bubble(bubble)]
    if not safe:
        return None
    if not bodies and len(safe) == len(bubbles):
        return cleaned
    separator = " ||| " if any(bubble.startswith("|") or bubble.endswith("|") for bubble in safe) else "|||"
    return separator.join(safe)


class CompanionCore:
    def __init__(
        self,
        *,
        config: Config,
        raw_log: RawLog,
        store: Store,
        retriever: Retriever,
        context_builder: ContextBuilder,
        client: ChatClient,
        pager: MemoryPager,
        purify_client: ChatClient | None = None,
        clock: Callable[[], int] | None = None,
        fallback_client: ChatClient | None = None,
        monotonic: Callable[[], float] | None = None,
        gate: Callable[[Any], bool] | None = None,
        inject: Callable[[Any], tuple[str, ...]] | None = None,
        media_library: MediaLibrary | None = None,
    ) -> None:
        self.gate = gate
        self.inject = inject
        self.injected_blocks: tuple[str, ...] = ()
        self.config = config
        self.raw_log = raw_log
        self.store = store
        self.retriever = retriever
        self.context_builder = context_builder
        self.client = client
        self.pager = pager
        self.purify_client = purify_client
        # C2a: injected by the assembler, only built while media is enabled. Stored by reference
        # here; constructing the core never touches the library or the filesystem.
        self._media_library = media_library
        self._now = clock if clock is not None else (lambda: int(time.time()))
        self._last_prompt: BuiltContext | None = None
        self.fallback_client = fallback_client
        self.fallback_active = 0
        self.on_fallback: Callable[[], None] | None = None
        self._consecutive_main_failures = 0
        self._monotonic = monotonic if monotonic is not None else time.monotonic
        self._rich_request: tuple[dict, ...] = ()
        # C2a: the public ``prepare`` keeps its original five-parameter C0 contract and is never
        # shadowed on the instance. A turn that needs the C2a-only arguments (this batch's live
        # msg_ids, the history placeholder switch) calls ``_prepare_turn`` explicitly.
        # B6 (方案 A): the four output guards exist only while main-chat thinking is on.
        # ``none`` keeps the legacy reply path byte-for-byte; the two output debug switches
        # can never bypass the guards while this flag is true.
        self._guarded = getattr(getattr(config, "models", None), "main_chat_thinking_effort", "none") != "none"
        self._last_turn_retried = False
        # A-13 per-turn observation only: never read by any decision path.
        self._b6_l1_tagged = 0
        self._b6_l1_fallback = 0
        self._b6_think_truncated = 0
        self._turn_started: float | None = None
        self._turn_rich_items = 0
        # K-06 工具调用式联网的本轮观测（只读，不参与任何判定）。
        self._web_search_used = False
        self._web_search_queries: tuple[str, ...] = ()
        self._web_fetch_urls: tuple[str, ...] = ()
        self._web_search_supported = True

    @property
    def media_library(self) -> MediaLibrary | None:
        """The media library shared with the pager, or ``None`` if not supplied."""
        return self._media_library

    def capabilities(self) -> frozenset[str]:
        """Main-model + fallback intersection consumed by ModHost (``requires`` / ``optional``)."""
        sources = [getattr(self.client, "capabilities", frozenset())]
        if self.fallback_client is not None:
            sources.append(getattr(self.fallback_client, "capabilities", frozenset()))
        return negotiate(declared_capabilities(self.config), *sources)

    def main_input_capabilities(self) -> frozenset[str]:
        """Input capabilities of the main model for the media gate ("config → capability → file").

        Only the configuration declaration and ``self.client.capabilities`` take part: the
        fallback never gates input (it receives stripped plain text instead), and nothing is
        inferred from protocol, model name, or the presence of ``chat_rich``. A disabled media
        config short-circuits before the client attribute is touched.
        """
        declared = declared_capabilities(self.config)
        if not declared:
            return frozenset()
        return negotiate(declared, getattr(self.client, "capabilities", frozenset()))

    def _fallback_threshold_reached(self, started: float | None = None) -> bool:
        cfg = self.config.fallback
        return self._consecutive_main_failures >= cfg.max_consecutive_failures or (
            started is not None and self._monotonic() - started > cfg.timeout_seconds
        )

    def _begin_turn_diagnostics(self, rich_items: int = 0) -> None:
        """Reset the A-13 per-turn observation counters (no logs, no behaviour change)."""
        self._b6_l1_tagged = 0
        self._b6_l1_fallback = 0
        self._b6_think_truncated = 0
        self._turn_rich_items = max(0, int(rich_items))
        self._web_search_used = False
        self._web_search_queries = ()
        self._web_fetch_urls = ()
        self._web_search_supported = True
        logging_cfg = getattr(self.config, "logging", None)
        # The stopwatch is only armed while diagnostics are on, so a closed configuration
        # never calls the injected monotonic clock at all.
        self._turn_started = (
            self._monotonic() if getattr(logging_cfg, "turn_diagnostics", False) is True else None
        )

    def _guarded_parse(self, text: str, *, log: bool) -> str | None:
        """Parse a guarded reply while accumulating this turn's observation counters."""
        stats: dict[str, Any] = {}
        safe = parse_guarded_reply(text, self.config.output, log=log, stats=stats)
        self._b6_l1_tagged += int(bool(stats.get("l1_tagged")))
        self._b6_l1_fallback += int(bool(stats.get("l1_fallback")))
        self._b6_think_truncated += int(stats.get("think_truncated") or 0)
        return safe

    def _chat(self, ctx: BuiltContext) -> str:
        request = dict(
            system_instruction=ctx.system_instruction, history=ctx.history, user_text=ctx.user_text,
        )
        fallback = self.fallback_client
        if not self.config.fallback.enabled or fallback is None:
            return self._chat_main(request)
        if self.fallback_active:
            return fallback.chat(**request)

        if not self._fallback_threshold_reached():
            started = self._monotonic()
            try:
                reply = self._chat_main(request)
            except LLMError:
                self._consecutive_main_failures += 1
                if not self._fallback_threshold_reached(started):
                    raise
            else:
                self._consecutive_main_failures = 0
                if not self._fallback_threshold_reached(started):
                    return reply

        self.fallback_active = 1
        logger.warning("Main chat switched to fallback model")
        if (notify := self.on_fallback) is not None:
            try:
                notify()
            except Exception:
                # A terminal output failure must not change the model error contract.
                logger.error("Fallback switch notice could not be displayed")
        return fallback.chat(**request)

    def _chat_main(self, request: dict[str, Any]) -> str:
        """主对话一次调用：开了联网开关就走工具调用式联网，否则走原来的 ``client.chat()``。

        K-06：联网不再依赖各家网关的 ``web_search_options`` 等私有字段，而是把 ``web_search``
        作为 function tool 交给模型，模型决定要不要搜，引擎自己执行并回灌。
        开关关闭（默认）或客户端不支持工具时，行为与改动前逐字节一致。
        """
        models_cfg = getattr(self.config, "models", None)
        if getattr(models_cfg, "main_chat_web_search", False) is not True:
            return self.client.chat(**request)
        result = run_tool_search(
            self.client,
            system_instruction=request["system_instruction"],
            history=request["history"],
            user_text=request["user_text"],
            executor=default_search_executor,
            fetch_executor=default_fetch_executor,
            exchange_rate_executor=default_exchange_rate_executor,
            weather_executor=default_weather_executor,
        )
        self._web_search_used = result.used
        self._web_search_queries = result.queries
        self._web_fetch_urls = result.fetched
        self._web_search_supported = result.supported
        return result.text

    def _chat_rich_fallback(self, ctx: BuiltContext, fallback: ChatClient) -> str:
        return fallback.chat(
            system_instruction=ctx.system_instruction,
            history=ctx.history,
            user_text=MEDIA_STRIPPED_NOTICE + "\n" + ctx.user_text,
        )

    def _chat_rich(self, ctx: BuiltContext) -> str:
        fallback = self.fallback_client
        if self.config.fallback.enabled and fallback is not None and self.fallback_active:
            return self._chat_rich_fallback(ctx, fallback)

        rich = getattr(self.client, "chat_rich", None)
        if not callable(rich):
            raise CoreError("client does not support rich requests")
        request = dict(
            system_instruction=ctx.system_instruction,
            history=ctx.history,
            user_text=ctx.user_text,
            media=self._rich_request,
        )
        if not self.config.fallback.enabled or fallback is None:
            return rich(**request)

        if not self._fallback_threshold_reached():
            started = self._monotonic()
            try:
                reply = rich(**request)
            except LLMError:
                self._consecutive_main_failures += 1
                if not self._fallback_threshold_reached(started):
                    raise
            else:
                self._consecutive_main_failures = 0
                if not self._fallback_threshold_reached(started):
                    return reply

        self.fallback_active = 1
        logger.warning("Main chat switched to fallback model")
        if (notify := self.on_fallback) is not None:
            try:
                notify()
            except Exception:
                logger.error("Fallback switch notice could not be displayed")
        return self._chat_rich_fallback(ctx, fallback)

    def _guarded_call(self, call: Callable[[], str], *, quiet: bool = False) -> str:
        """Run one model call and, in guarded mode, extract the safe reply (retrying once).

        A polluted turn is re-asked exactly once. The retry is a re-ask of the *same* turn,
        so it must not perturb fallback accounting, and it never re-appends a user row.
        ``quiet`` keeps every guard in place but silences their logs, for callers that report
        the terminal failure themselves.
        """
        self._last_turn_retried = False
        reply = call()
        if not self._guarded or not isinstance(reply, str):
            # Non-string replies keep their existing RawLog error path.
            return reply
        safe = self._guarded_parse(reply, log=not quiet)
        if safe is not None:
            return safe
        if not quiet:
            logger.warning("Guarded reply was fully polluted; retrying the turn once")
        self._last_turn_retried = True
        state = (self._consecutive_main_failures, self.fallback_active)
        try:
            retried = call()
        finally:
            self._consecutive_main_failures, self.fallback_active = state
        safe = self._guarded_parse(retried, log=not quiet)
        if safe is None:
            if not quiet:
                logger.error("Guarded reply still polluted after one retry; nothing will be sent")
            raise CoreError("reply rejected by output guard")
        return safe

    def _should_bypass_thinking(
        self, ctx: BuiltContext, *, raw_text: str = "", is_rich: bool = False, is_host: bool = False,
    ) -> bool:
        """Skip thinking on trivial short chitchat turns while keeping B6 guardrails active."""
        if not self._guarded or is_rich or is_host:
            return False
        models_cfg = getattr(self.config, "models", None)
        if getattr(models_cfg, "main_chat_adaptive_thinking", False) is not True:
            return False
        if ctx.recalled_ids:
            return False
        user_text = ctx.user_text
        if "<hard_facts>" in user_text or "【代读结果" in user_text:
            return False
        text = raw_text if raw_text else getattr(ctx, "raw_user_text", "")
        if not isinstance(text, str) or not text.strip():
            return False
        if _TRIVIAL_REASONING_CUES.search(text):
            return False
        core_chars = sum(1 for ch in text if ch.isalnum())
        return 0 < core_chars <= _TRIVIAL_MAX_CORE_CHARS

    def _log_turn_usage(
        self, ctx: BuiltContext, *, thinking_bypassed: bool, is_host: bool = False,
    ) -> None:
        logging_cfg = getattr(self.config, "logging", None)
        if getattr(logging_cfg, "turn_diagnostics", False) is not True:
            return
        active_client = (
            self.fallback_client
            if self.fallback_active == 1 and self.fallback_client is not None
            else self.client
        )
        usage = getattr(active_client, "last_usage", None)
        if isinstance(usage, dict):
            prompt_tok = usage.get("prompt_tokens")
            cached_tok = usage.get("cached_tokens")
            hit_ratio = (
                round(cached_tok / prompt_tok, 4)
                if isinstance(prompt_tok, int) and prompt_tok > 0 and isinstance(cached_tok, int)
                else None
            )
        else:
            usage = None
            hit_ratio = None
        started = self._turn_started
        elapsed_ms = (
            None if started is None else max(0, int(round((self._monotonic() - started) * 1000)))
        )
        logger.info(json.dumps({
            "event": "turn_usage",
            "host_turn": is_host,
            "thinking_bypassed": thinking_bypassed,
            "b6_retried": self._last_turn_retried,
            "system_chars": len(ctx.system_instruction),
            "history_msgs": len(ctx.history),
            "history_chars": sum(len(m.get("text", "")) for m in ctx.history),
            "dynamic_tail_chars": len(ctx.user_text),
            "usage": usage,
            "cache_hit_ratio": hit_ratio,
            "elapsed_ms": elapsed_ms,
            "rich_items": self._turn_rich_items,
            "web_search": bool(getattr(getattr(self.config, "models", None), "main_chat_web_search", False)),
            "web_search_used": self._web_search_used,
            "web_search_queries": list(self._web_search_queries),
            "web_fetch_urls": list(self._web_fetch_urls),
            "web_search_supported": self._web_search_supported,
            "b6_l1_tagged": self._b6_l1_tagged,
            "b6_l1_fallback": self._b6_l1_fallback,
            "b6_reasoning_seen": bool(getattr(active_client, "last_reasoning_seen", False)),
            "b6_think_truncated": self._b6_think_truncated,
        }, ensure_ascii=False))

    def _finalize_reply(self, reply: str, *, log_rejection: bool = True) -> str:
        """Clean a reply that reaches storage, guarding it first when markup is present."""
        if self._guarded and (_BUBBLE_TAG.search(reply) or _THINK_CLOSE.search(reply)):
            safe = self._guarded_parse(reply, log=log_rejection)
            if safe is None:
                if log_rejection:
                    logger.error("Guarded reply was polluted at commit time; nothing will be stored")
                raise CoreError("reply rejected by output guard")
            return safe
        return sanitize_reply(reply, self.config.output)

    def handle_turn(self, text: str, media: list | None = None) -> list[str]:
        self._begin_turn_diagnostics(
            (len(media) if isinstance(media, list) else 0) + len(self._rich_request)
        )
        try:
            self.ingest_user(text, media)
            prompt = self.context_builder.build(text)
            bypass = self._should_bypass_thinking(prompt, raw_text=text)
            with main_chat_call_context(thinking_override="none" if bypass else None):
                reply = self._guarded_call(lambda: self._chat(prompt))
            self._log_turn_usage(prompt, thinking_bypassed=bypass)
            # Leave invalid return types to RawLog so its existing error path stays intact.
            if isinstance(reply, str):
                reply = self._finalize_reply(reply)
            self.raw_log.append("assistant", reply)
        except (RawLogError, ContextBuildError, RetrievalError, StoreError) as exc:
            raise CoreError(str(exc)) from exc

        self._last_prompt = prompt
        try:
            self.pager.evict()
        except Exception:
            # Paging is best-effort: the reply and both raw messages are already saved.
            logger.exception("Memory paging failed after reply")
        return split_bubbles(reply)

    def ingest_user(self, text: str, media: list | None = None) -> RawMessage:
        """立即追加用户日志；启用媒体时，在不可撤销的追加前剔除不安全引用。"""
        if isinstance(media, list) and media and getattr(getattr(self.config, "media", None), "enabled", False):
            safe_refs = [ref for ref in media if is_local_media_ref(ref)]
            if len(safe_refs) != len(media):
                logger.warning("Unsafe user media references stripped (%d item(s))", len(media) - len(safe_refs))
            media = safe_refs
        return self.raw_log.append("user", text, media_refs=media)

    def prepare(
        self, joined_query: str, *, mark_accessed: bool = False, cancel: threading.Event | None = None,
        last_msg_id: int | None = None,
    ) -> BuiltContext | None:
        """为一批消息拼装提示词，取消已置位时返回 None（C0 公开契约，签名不变）。"""
        return self._prepare_turn(
            joined_query, mark_accessed=mark_accessed, cancel=cancel, last_msg_id=last_msg_id,
        )

    def _prepare_turn(
        self, joined_query: str, *, mark_accessed: bool = False, cancel: threading.Event | None = None,
        last_msg_id: int | None = None, turn_msg_ids: tuple[int, ...] = (),
        media_placeholder: bool | None = None, media_note: str = "",
    ) -> BuiltContext | None:
        """协调器专用的准备路径：只在本轮确有需要时才向 build 转发 C2a 参数。

        启用媒体时，``turn_msg_ids`` 标识本批用户行，只有其余带 media_refs 的历史/pending
        用户行追加占位符。``media_placeholder`` 覆盖构造期的开关，不依赖直读所需的媒体库。
        ``media_note``（C2b）是本轮媒体被降级/剥离时给模型的请求内说明，只在非空时转发。
        三者为空/None 时一律不转发，build 收到的参数与 C0 基线完全相同。
        """
        blocks, self.injected_blocks = self.injected_blocks, ()
        if cancel is not None and cancel.is_set():
            return None
        extra: dict[str, Any] = {}
        if blocks:
            extra["injected_blocks"] = blocks
        if turn_msg_ids:
            extra["turn_msg_ids"] = tuple(turn_msg_ids)
        if media_placeholder is not None:
            extra["media_placeholder"] = bool(media_placeholder)
        if media_note:
            extra["media_note"] = media_note
        try:
            ctx = self.context_builder.build(
                joined_query, mark_accessed=mark_accessed, last_msg_id=last_msg_id, **extra,
            )
        except (ContextBuildError, RetrievalError, StoreError) as exc:
            raise CoreError(str(exc)) from exc
        if cancel is not None and cancel.is_set():
            return None
        return ctx

    def generate(self, ctx: BuiltContext, *, cancel: threading.Event | None = None) -> str:
        """发起主模型调用；启用流式取消时会在 cancel 置位后主动中止底层请求。"""
        if cancel is not None and cancel.is_set():
            raise CoreError("turn cancelled")
        is_rich = bool(self._rich_request)
        self._begin_turn_diagnostics(len(self._rich_request))
        bypass = self._should_bypass_thinking(ctx, is_rich=is_rich)
        try:
            with main_chat_call_context(cancel=cancel, thinking_override="none" if bypass else None):
                if is_rich:
                    reply = self._guarded_call(lambda: self._chat_rich(ctx))
                else:
                    reply = self._guarded_call(lambda: self._chat(ctx))
            self._log_turn_usage(ctx, thinking_bypassed=bypass)
            return reply
        except LLMError as exc:
            raise CoreError(str(exc)) from exc

    def commit(
        self, ctx: BuiltContext | None, reply: str, *, media_refs: list[str] | None = None,
    ) -> str:
        """写入清洗后的助手回复并同步补记延后的访问统计，不检查取消。"""
        return self._commit_reply(ctx, reply, media_refs=media_refs).text

    def _commit_reply(
        self, ctx: BuiltContext | None, reply: str, *, media_refs: list[str] | None = None,
    ) -> RawMessage:
        """返回本次追加的行，供协调器在交错提交时直接记录真实 ID。"""
        self._last_prompt = ctx
        if isinstance(reply, str):
            reply = self._finalize_reply(reply)
        return self._store_reply(ctx, reply, media_refs=media_refs)

    def _store_reply(
        self, ctx: BuiltContext | None, reply: str, *, media_refs: list[str] | None = None,
    ) -> RawMessage:
        """持久化已清洗的正文，写入成功后才补记访问统计。"""
        try:
            # C1 only exposes the landing slot: refs are forwarded untouched and validated
            # (including Base64 rejection) by RawLog before anything reaches the log file.
            row = self.raw_log.append("assistant", reply, media_refs=media_refs)
        except RawLogError as exc:
            raise CoreError(str(exc)) from exc
        if ctx is not None and ctx.recalled_ids:
            try:
                self.store.mark_accessed(list(ctx.recalled_ids), accessed_at=self._now())
            except StoreError:
                logger.warning("deferred mark_accessed failed", exc_info=True)
        return row

    def _generate_host_turn(
        self, request: HostTurnRequest, *, last_msg_id: int | None = None,
        cancel: threading.Event | None = None, excluded_user_ids: frozenset[int] = frozenset(),
    ) -> tuple[BuiltContext, str] | None:
        """只生成宿主回合；协调器在日志锁内复查取消后再提交。"""
        if cancel is not None and cancel.is_set():
            return None
        self._begin_turn_diagnostics(0)
        if not isinstance(request, HostTurnRequest) or not (request.brief or request.pending_ids):
            raise CoreError("host turn requires a brief or pending message IDs")
        try:
            ctx = self.context_builder._build_host_turn(
                request, mark_accessed=False, last_msg_id=last_msg_id, excluded_user_ids=excluded_user_ids,
            )
        except (RawLogError, ContextBuildError, RetrievalError, StoreError) as exc:
            raise CoreError(str(exc)) from exc
        if cancel is not None and cancel.is_set():
            return None
        try:
            reply = self._host_chat(ctx)
        except CoreError:
            if cancel is not None and cancel.is_set():
                return None
            raise
        if cancel is not None and cancel.is_set():
            return None
        self._log_turn_usage(ctx, thinking_bypassed=False, is_host=True)
        return ctx, reply

    def _host_chat(self, ctx: BuiltContext) -> str:
        """Main-model-only reply for a host turn: silently guarded, fallback state isolated.

        Unlike an ordinary turn this never switches to the fallback model, never notifies the
        terminal of a switch and never carries the pending rich-media request: the main model
        is asked directly. Fallback accounting and the pending rich request are restored
        afterwards whatever happened, so the next ordinary turn inherits nothing from the host
        turn. The output guards stay on while thinking is not ``none`` but log nothing here;
        the coordinator reports the terminal failure exactly once.
        """
        state = (self.fallback_active, self._consecutive_main_failures, self._rich_request)
        # The host never carries this turn's media bytes and never leaks its own state into the
        # next ordinary turn; everything is restored in ``finally`` whatever happened above.
        self._rich_request = ()
        try:
            request = dict(
                system_instruction=ctx.system_instruction, history=ctx.history, user_text=ctx.user_text,
            )
            timeout = getattr(getattr(self.config, "mod_host", None), "host_turn_timeout_seconds", 0)
            if not timeout:
                return self._guarded_call(lambda: self.client.chat(**request), quiet=True)

            # Only the model call may outlive the wait. Guard retries share one deadline;
            # guard state, fallback restoration and commit stay on the coordinator thread.
            deadline = time.monotonic() + timeout
            try:
                return self._guarded_call(
                    lambda: chat_with_deadline(self.client, deadline=deadline, **request), quiet=True,
                )
            except TimeoutError:
                raise HostTurnTimeout("host turn model timeout") from None
        except LLMError as exc:
            raise CoreError(str(exc)) from exc
        finally:
            self.fallback_active, self._consecutive_main_failures, self._rich_request = state

    def _commit_host_turn(
        self, ctx: BuiltContext, reply: str, *, scene: str = "",
    ) -> "OutboundMessage":
        """整轮只落一条助手日志，出站拆条留给分发侧；护栏拒绝时零日志，由协调层记一条。"""
        message, _ = self._commit_host_reply(ctx, reply, scene=scene)
        return message

    def _commit_host_reply(
        self, ctx: BuiltContext, reply: str, *, scene: str,
    ) -> tuple["OutboundMessage", int]:
        """提交回执只在宿主内部使用，不向出站包裹添加日志字段。"""
        from app.mod_host import OutboundMessage

        # 宿主简报仅当次有效，不留在普通回合的提示词预览中。
        if not isinstance(reply, str):
            raise CoreError("host turn requires a text reply")
        text = self._finalize_reply(reply, log_rejection=False)
        if not split_bubbles(text):
            raise CoreError("host turn produced no valid bubbles")
        message = OutboundMessage(text=text, media=(), scene=scene)
        row = self._store_reply(ctx, text)
        return message, row.msg_id

    def stats(self) -> dict[str, int]:
        try:
            cursor = self.store.get_active_cursor()
            # One accounting for /stats, the 35k/15k threshold and boundary selection alike:
            # the pager's window weight (text plus charged user media, read from the index only).
            # It equals the former text-only sum whenever media is disabled or no user media is charged.
            tokens = self.pager.window_tokens()
            memories = self.store.all_memories()
            glossary_count = sum(memory.channel == "glossary" for memory in memories)
            return {
                "window_tokens": tokens,
                "active_cursor_id": cursor,
                "memory_count": len(memories),
                "memories_event": len(memories) - glossary_count,
                "memories_glossary": glossary_count,
                "fallback_active": self.fallback_active,
            }
        except (RawLogError, StoreError, PagerError) as exc:
            raise CoreError(str(exc)) from exc

    def evict(self, *, force: bool = False) -> EvictResult:
        """Run one paging attempt, optionally bypassing the token threshold."""
        try:
            return self.pager.evict(force=force)
        except (RawLogError, StoreError, PagerError) as exc:
            raise CoreError(str(exc)) from exc

    def search(self, query_text: str) -> list[Hit]:
        try:
            return self.retriever.search(query_text)
        except (RetrievalError, StoreError) as exc:
            raise CoreError(str(exc)) from exc

    def history(self, limit: int = 20) -> list[RawMessage]:
        """Return the most recent raw messages, oldest first, for local browsing."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise CoreError("limit must be a positive integer")
        try:
            messages = self.raw_log.read_all()
        except RawLogError as exc:
            raise CoreError(str(exc)) from exc
        return messages[-limit:]

    def prompt_preview(self) -> dict:
        """Inspect the last completed turn's prompt, or preview an empty input."""
        try:
            prompt = self._last_prompt if self._last_prompt is not None else self.context_builder.build("")
        except (RawLogError, ContextBuildError, RetrievalError, StoreError) as exc:
            raise CoreError(str(exc)) from exc
        return {
            "system_instruction": prompt.system_instruction,
            "history": [message.copy() for message in prompt.history],
            "user_text": prompt.user_text,
            "tags": list(_PROMPT_TAGS),
        }


_default_core: CompanionCore | None = None


def configure(core: CompanionCore | None) -> None:
    """Install (or clear) the instance used by the module-level adapter."""
    global _default_core
    _default_core = core


def handle_turn(text: str, media: list | None = None) -> list[str]:
    core = _default_core
    if core is None:
        raise CoreError("CompanionCore is not configured")
    return core.handle_turn(text, media)
