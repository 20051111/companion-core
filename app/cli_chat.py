"""Terminal adapter and production assembly for Companion Core."""

import argparse
import ctypes
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
import unicodedata

try:
    import msvcrt
except ImportError:  # pragma: no cover - exercised on non-Windows hosts.
    msvcrt = None
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from functools import partial, wraps
from pathlib import Path
from types import MappingProxyType

# Allow both `python app/cli_chat.py` and `python -m app.cli_chat`.
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.async_worker import AsyncWorker as _AsyncWorker
from app.capabilities import MEDIA_DESCRIBE, declared_capabilities, negotiate
from app.config import Config, ConfigError, LoggingCfg, find_repo_root, load_config as _load_config
from app.context_builder import ContextBuildError, ContextBuilder, format_local_time
from app.core import CompanionCore, CoreError, split_bubbles
from app.deterministic_state import c7e_enabled
from app.embedder import (
    Embedder, EmbeddingRequestError, EmbeddingResponseError, FastEmbedEmbedder, OpenAICompatEmbedder,
)
from app.hard_facts import HardFact, HardFactStore
from app.llm import (
    AgyCliClient, ChatClient, GeminiClient, LLMError, OpenAICompatClient,
    background_openai_kwargs, build_background_openai_client, build_fallback_client,
)
from app.media import MediaLibrary
from app.media_descriptions import MediaDescriptionLog, build_kernel_media_describer
from app.memory_pager import EvictResult, MemoryPager, PURIFY_DRAIN_INTERVAL_SECONDS
from app.mod_host import ModHost
from app.rawlog import RawLog, RawLogError, RawMessage
from app.reembed import embedding_model, ensure_embedding_lock, reembed
from app.retrieval import Hit, Retriever
from app.session import TurnCoordinator
from app.session_digest import SUMMARIES_FILENAME, format_digest, load_summaries, run_session_digest, start_idle_digest
from app.store import Store, StoreError
from app.command_names import RESERVED_COMMAND_NAMES
from app.commands import CommandRegistry, build_default_registry as _build_default_registry
from app.snapshot import SnapshotError, SnapshotMetadata, SnapshotService, load_snapshot_config
from app.prompts import (
    PURIFY_AGY_TAIL, PURIFY_INSTRUCTION, PURIFY_V8_AGY_TAIL, PURIFY_V8_INSTRUCTION, PURIFY_V8_JSON_SCHEMA,
    purify_v8_api_schema,
)
from app.purify_v8 import v8_enabled

logger = logging.getLogger(__name__)
_interactive = False
NOISY_LOG_PREFIXES = ("httpx", "httpcore", "openai", "urllib3")


class _DropNoisyHTTP(logging.Filter):
    """Drop third-party HTTP client records, whenever their logger is created."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not record.name.startswith(NOISY_LOG_PREFIXES)


def _now() -> int:
    return int(time.time())


def _alert(message: str) -> None:
    logger.warning("提纯积压告警：%s", message)


def _purify_instruction_for(config) -> str:
    """The purify instruction actually in use.

    C7: v8 is opt-in; both backends (agy_cli / openai) are equivalent, so the closed state
    (c7_enabled off) keeps returning the legacy instruction object unchanged.
    """
    return PURIFY_V8_INSTRUCTION if v8_enabled(config) else PURIFY_INSTRUCTION


def _upcoming_provider(store: Store, facts: HardFactStore | None) -> Callable[[], list[HardFact]]:
    def upcoming() -> list[HardFact]:
        nonlocal facts
        # Non-agy backends have no context-side store. Initialize only on first read.
        if facts is None:
            facts = HardFactStore(store._require_open())
        return facts.upcoming(now=_now(), horizon_hours=48, limit=8)

    return upcoming


class _CoreView:
    """Read-only mod view, bound after the core is assembled."""

    def __init__(self) -> None:
        self._core: CompanionCore | None = None

        self._upcoming_facts: Callable[[], list[HardFact]] | None = None

    def bind(self, core: CompanionCore, *, upcoming_facts: Callable[[], list[HardFact]] | None = None) -> None:
        self._core = core
        self._upcoming_facts = upcoming_facts

    def active_window(self) -> tuple[RawMessage, ...]:
        if self._core is None:
            return ()
        try:
            return tuple(self._core.raw_log.active_window(self._core.store.get_active_cursor()))
        except (RawLogError, StoreError):
            logger.warning("mod_host: active window unavailable")
            return ()

    def last_recalled(self) -> tuple[str, ...]:
        prompt = getattr(self._core, "_last_prompt", None)
        return prompt.recalled_ids if prompt is not None else ()

    def system_state_keys(self) -> tuple[str, ...]:
        """Read-only key list: the synthetic c7 key plus the store's ``system_state`` keys."""
        keys = {"c7.upcoming_facts"}
        if self._core is not None:
            try:
                keys.update(self._core.store.state_keys())
            except Exception:
                logger.warning("mod_host: system state keys unavailable")
        return tuple(sorted(keys))

    def system_state(self, key: str) -> object:
        """With c7_enabled, enabled mods implementing bind_view(view) can read
        view.system_state("c7.upcoming_facts"): up to 8 immutable mappings for the
        next 48 hours (fact_id, text, target_time, reminded, status). Reminders belong to mods.
        """
        if key == "c7.upcoming_facts":
            if self._upcoming_facts is None:
                return ()
            try:
                return tuple(
                    MappingProxyType({
                        "fact_id": fact.fact_id,
                        "text": fact.text,
                        "target_time": fact.target_time,
                        "reminded": fact.reminded,
                        "status": fact.status,
                    })
                    for fact in self._upcoming_facts()[:8]
                )
            except Exception:
                logger.warning("mod_host: upcoming facts unavailable")
                return ()
        if self._core is None:
            return None
        try:
            return self._core.store.get_state(key)
        except StoreError:
            logger.warning("mod_host: system state unavailable")
            return None


class _CoreLifecycle:
    """Dispatch lifecycle hooks on behalf of the turn coordinator."""

    def __init__(self, host: ModHost, *, close_on_stop: bool = False) -> None:
        self._host = host
        self._close_on_stop = close_on_stop

    def __call__(self, name: str, args: tuple) -> None:
        try:
            self._host.call_hook(name, *args)
        finally:
            # CLI and QQ both dispatch the last hook while the store is still open.
            if self._close_on_stop and name == "on_process_stop":
                self._host.close()


def _default_client_factory(cfg: Config, *, capabilities: frozenset[str] = frozenset()) -> ChatClient:
    if cfg.models.main_chat_protocol == "google":
        client = GeminiClient(
            api_key=cfg.api_keys.gemini, model=cfg.models.main_chat, endpoint=cfg.endpoints.gemini,
            capabilities=capabilities,
        )
    else:
        client = OpenAICompatClient(
            api_key=cfg.api_keys.gemini, model=cfg.models.main_chat,
            base_url=cfg.endpoints.gemini, provider="gemini",
            disable_thinking_kwargs=cfg.models.disable_thinking_kwargs,
            capabilities=capabilities,
            web_search=False,
            web_search_form=cfg.models.main_chat_web_search_form,
        )
    return client


def _build_media_describer_client(cfg: Config, *, capabilities: frozenset[str]) -> ChatClient | None:
    """Build an independent, thinking-off client for C3 direct-media short descriptions."""
    if not capabilities:
        return None
    api_key = getattr(getattr(cfg, "api_keys", None), "gemini", "")
    if not isinstance(api_key, str) or not api_key.strip():
        return None
    if cfg.models.main_chat_protocol == "google":
        return GeminiClient(
            api_key=api_key, model=cfg.models.main_chat, endpoint=cfg.endpoints.gemini,
            capabilities=capabilities,
        )
    return OpenAICompatClient(
        api_key=api_key, model=cfg.models.main_chat,
        base_url=cfg.endpoints.gemini, provider="gemini",
        disable_thinking_kwargs=True,
        capabilities=capabilities,
        web_search=False,
    )


def _night_digest_channel_available(mod_host: object, cfg: Config) -> bool:
    """Whether night_digest has both a background driver and a usable background model channel."""
    worker = getattr(cfg, "async_worker", None)
    if not (bool(getattr(worker, "enabled", False)) or bool(getattr(worker, "mod_jobs_enabled", False))):
        return False
    has_loaded = getattr(mod_host, "has_loaded", None)
    if not callable(has_loaded) or not has_loaded("night_digest"):
        return False
    mod_openai = getattr(mod_host, "_mod_openai_backend", None)
    if callable(mod_openai) and mod_openai():
        try:
            kwargs = background_openai_kwargs(cfg)
            return bool(str(kwargs.get("api_key", "")).strip())
        except Exception:
            return False
    get_backend = getattr(mod_host, "_mod_backend", None)
    backend = get_backend() if callable(get_backend) else getattr(cfg, "purify_backend", None)
    if backend is None or getattr(backend, "kind", None) != "agy_cli":
        return False
    models = getattr(cfg, "models", None)
    values = (
        getattr(backend, "command", ""),
        getattr(backend, "workdir", ""),
        getattr(models, "fast_worker_a", ""),
        getattr(models, "fast_worker_a_effort", ""),
    )
    return all(isinstance(v, str) and bool(v.strip()) for v in values)


class _CoreRemoteEmbedder(OpenAICompatEmbedder):
    """Report remote failures through the core's startup and turn error handlers."""

    def embed(self, texts: Sequence[str]):
        try:
            return super().embed(texts)
        except (EmbeddingRequestError, EmbeddingResponseError) as exc:
            raise CoreError(str(exc)) from exc


def build_embedder(cfg: Config) -> Embedder:
    """Construct the configured embedder without running an embedding probe."""
    backend = cfg.embedding_backend
    if backend.kind == "openai_api":
        return _CoreRemoteEmbedder(
            endpoint=backend.endpoint,
            api_key=backend.api_key,
            model=backend.model,
            timeout_seconds=backend.timeout_seconds,
            batch_size=backend.batch_size,
        )
    return FastEmbedEmbedder(cfg.models.embedding)


def load_config(config_path: str | Path | None = None) -> Config:
    """Resolve relative paths against the same workspace for chat and offline rebuilds."""
    if config_path is None:
        return _load_config("config.yaml")
    path = Path(config_path).resolve()
    return _load_config(path, repo_root=path.parent)


def build_core(
    config_path: str | Path | None = None, *, embedder: Embedder | None = None,
    mods_root: str | Path | None = None,
) -> CompanionCore:
    """Use the config directory as workspace; mods_root overrides only the Mod source tree."""
    cfg = load_config(config_path)
    repo_root = find_repo_root() if config_path is None else Path(config_path).resolve().parent
    view = _CoreView()
    host_kwargs = {"mods_root": mods_root} if mods_root is not None else {}
    mod_host = ModHost(repo_root, cfg, view=view, **host_kwargs)
    # Inbound (direct read) and outbound/service-port sides of media are independent switches on
    # top of the master ``media.enabled``. Both default to true, so the default build is
    # byte-identical to the previous single-switch behaviour.
    media_inbound = bool(cfg.media.enabled and getattr(cfg.media, "inbound_enabled", True))
    caps = declared_capabilities(cfg) if media_inbound else frozenset()
    backend = cfg.mod_host.backend
    if backend and (factory := mod_host.backend_registry.get(backend)) is not None:
        try:
            client = factory(config=cfg)
        except Exception:
            logger.error("mod_host: backend %s failed to construct client", backend, exc_info=True)
            client = _default_client_factory(cfg, capabilities=caps)
    else:
        if backend:
            logger.warning("mod_host: backend %s is not registered; using default client", backend)
        client = _default_client_factory(cfg, capabilities=caps)
    # B6: only the *main* chat client is bound to the thinking tier and the reasoning debug
    # switch. Background workers (purify / fallback / mod backends) keep their explicit
    # thinking-off contract, so they are never configured here.
    if (configure_main_chat := getattr(client, "configure_main_chat", None)) is not None:
        try:
            configure_main_chat(
                thinking_effort=cfg.models.main_chat_thinking_effort,
                reasoning_debug=cfg.logging.reasoning_debug,
                thinking_budget=getattr(cfg.models, "main_chat_thinking_budget", 0),
                prompt_cache=getattr(cfg.models, "main_chat_prompt_cache", "none"),
                stream_cancel=getattr(cfg.models, "main_chat_stream_cancel", False),
            )
        except TypeError:
            configure_main_chat(
                thinking_effort=cfg.models.main_chat_thinking_effort,
                reasoning_debug=cfg.logging.reasoning_debug,
            )
    # C7: the v8 three-route contract is opt-in and agy-only. The closed state keeps the
    # legacy construction call verbatim (same keywords, same tail, no schema keyword at all).
    purify_v8 = v8_enabled(cfg)
    purify_instruction = _purify_instruction_for(cfg)
    if cfg.purify_backend.kind == "agy_cli":
        if purify_v8:
            purify_client = AgyCliClient(
                command=cfg.purify_backend.command, model=cfg.models.fast_worker_a,
                effort=cfg.models.fast_worker_a_effort, workdir=cfg.purify_backend.workdir,
                timeout_seconds=cfg.purify_backend.timeout_seconds, print_timeout=cfg.purify_backend.print_timeout,
                json_schema=PURIFY_V8_JSON_SCHEMA, tail=PURIFY_V8_AGY_TAIL,
            )
        else:
            purify_client = AgyCliClient(
                command=cfg.purify_backend.command, model=cfg.models.fast_worker_a,
                effort=cfg.models.fast_worker_a_effort, workdir=cfg.purify_backend.workdir,
                timeout_seconds=cfg.purify_backend.timeout_seconds, print_timeout=cfg.purify_backend.print_timeout,
                tail=PURIFY_AGY_TAIL,
            )
    else:  # Explicitly configured "openai" backend, not a fallback.
        if purify_v8:
            # 与 agy 等价的硬约束：同一份 v8 契约（API 通道用去掉 oneOf 的提示词 Schema，
            # 分支级约束同样由 validate_purify_v8_batch 强制）+ 结果槽校验（result_key=facts）。
            purify_client = build_background_openai_client(
                cfg, json_schema=purify_v8_api_schema(), tail=PURIFY_V8_AGY_TAIL, result_key="facts",
            )
        else:
            purify_client = OpenAICompatClient(**background_openai_kwargs(cfg))
    fallback_client = build_fallback_client(cfg)
    if embedder is None:
        embedder = build_embedder(cfg)

    memory_dir = Path(cfg.paths.memory_dir)
    # Built only while media is enabled, and without any filesystem access: a disabled config
    # never constructs or probes the library, so startup stays identical to a media-free build.
    media_library = MediaLibrary(
        memory_dir, clock=_now,
        max_image_bytes=cfg.media.max_image_bytes, max_audio_bytes=cfg.media.max_audio_bytes,
        max_image_pixels=cfg.media.max_image_pixels, max_audio_seconds=cfg.media.max_audio_seconds,
    ) if cfg.media.enabled else None
    # C3: wire the short-description log when a mod registered ``media.describe`` OR when the
    # kernel's own default describer (backed by an independent thinking-off multimodal client) is available.
    # Mod-owned backend_registry stays untouched so C0 capability equality is preserved.
    kernel_describer = None
    describer_client = None
    media_descriptions = None
    if cfg.media.enabled:
        input_caps = negotiate(declared_capabilities(cfg), getattr(client, "capabilities", frozenset()))
        describer_client = _build_media_describer_client(cfg, capabilities=input_caps)
        if describer_client is not None:
            kernel_describer = build_kernel_media_describer(describer_client, capabilities=input_caps)
        try:
            service = getattr(mod_host, "media_service", None)
            has_mod_describer = callable(getattr(service, "has", None)) and service.has(MEDIA_DESCRIBE)
        except (Exception, SystemExit):
            has_mod_describer = False
        if has_mod_describer or kernel_describer is not None:
            media_descriptions = MediaDescriptionLog(memory_dir)
    raw_log = RawLog(memory_dir / "raw_logs.jsonl", clock=_now)
    store = Store(cfg.paths.db_path, categories=cfg.pager.categories, clock=_now)
    try:
        retriever = Retriever(store=store, embedder=embedder, retrieval_cfg=cfg.retrieval, clock=_now)
        # The anchor matrix gives the actual width even for embed-only implementations.
        anchors = getattr(retriever, "_recall_vecs", None)
        dim = anchors.shape[1] if anchors is not None else getattr(embedder, "dim", None)
        if dim is not None:
            ensure_embedding_lock(store, embedding_model(cfg, embedder), dim, config_path=config_path)
        # C7 Stage 6: the hard-fact consumption side (出口① upcoming + FTS search) shares the
        # pager's database and connection convention, so no extra SQLite handle is opened.
        # The switch is the very same ``v8_enabled(cfg)`` predicate used for the purify client:
        # closed state / OpenAI purify backend forward no keyword and create no fact table.
        hard_facts_kwargs: dict = {}
        if purify_v8:
            require_open = getattr(store, "_require_open", None)
            if callable(require_open):
                hard_facts_kwargs["hard_facts"] = HardFactStore(require_open())
            else:
                # Only a duck-typed stand-in for Store can land here; production always injects.
                logger.warning("C7: store 未提供连接，硬事实消费端未注入")
        context_builder = ContextBuilder(
            raw_log=raw_log, store=store, retriever=retriever, memory_dir=memory_dir,
            timezone_name=cfg.timezone, clock=_now,
            turn_diagnostics=cfg.logging.turn_diagnostics,
            # B6 (方案 A): the bubble contract and the four output guards are bound to the
            # thinking tier. ``none`` keeps the head byte-identical to the pre-B6 build.
            bubble_contract=cfg.models.main_chat_thinking_effort != "none",
            # C2a: history/pending media rows render as a placeholder only while media is on;
            # a disabled config keeps the prompt byte-identical to the pre-C2a build.
            media_placeholder=media_inbound,
            **hard_facts_kwargs,
        )
        # The closed state forwards no extra keyword at all, so the pager construction call
        # stays exactly what it was before C3.
        descriptions_kwargs = {"descriptions": media_descriptions} if media_descriptions is not None else {}
        hooks_on = cfg.mod_host.enabled
        nightly_replaces = bool(
            hooks_on and getattr(cfg.window, "nightly_evict_replaces_threshold", True)
        )
        pager_extra: dict = dict(descriptions_kwargs)
        if nightly_replaces:
            pager_extra["suppress_threshold_evict"] = lambda: _night_digest_channel_available(mod_host, cfg)
        pager = MemoryPager(
            raw_log=raw_log, store=store, embedder=embedder, client=purify_client,
            config=cfg, clock=_now, purify_instruction=purify_instruction,
            alert_callback=_alert, probe=None, media_library=media_library,
            **pager_extra,
        )
        if nightly_replaces:
            def _on_mod_event_done(name: str, payload: dict) -> None:
                if name != "on_night_digest_done":
                    return
                end_id = payload.get("end_id") if isinstance(payload, dict) else None
                if isinstance(end_id, bool) or not isinstance(end_id, int) or end_id <= 0:
                    return
                try:
                    result = pager.evict_up_to(end_id)
                except Exception:
                    logger.warning("nightly paging failed after night_digest", exc_info=True)
                    return
                if not result.skipped:
                    logger.info(
                        "nightly paging done: evicted=%d reason=%s cursor=%s",
                        result.evicted_count, result.reason,
                        result.cut.cut_msg_id if result.cut else None,
                    )

            mod_host.bind_post_event_listener(_on_mod_event_done)
        gate = mod_host.gate_decision if hooks_on and cfg.mod_host.gate_enabled else None
        inject = mod_host.collect_dynamic_blocks if hooks_on and cfg.mod_host.inject_enabled else None
        core = CompanionCore(
            config=cfg, raw_log=raw_log, store=store, retriever=retriever,
            context_builder=context_builder, client=client, pager=pager, purify_client=purify_client,
            fallback_client=fallback_client, gate=gate, inject=inject,
            media_library=media_library,
        )
        if kernel_describer is not None:
            core._media_describer = kernel_describer
        if describer_client is not None:
            core._media_describer_client = describer_client
        core._workspace_root = repo_root
        # Reading existing facts is independent of the agy-only v8 extraction contract.
        upcoming_facts = None
        if getattr(cfg, "c7_enabled", False) is True:
            upcoming_facts = _upcoming_provider(store, hard_facts_kwargs.get("hard_facts"))
        view.bind(core, upcoming_facts=upcoming_facts)
        mod_host.set_capabilities(core.capabilities())
        core.mod_host = mod_host if hooks_on else None
        core.lifecycle = _CoreLifecycle(mod_host, close_on_stop=c7e_enabled(cfg)) if hooks_on else None
        return core
    except BaseException:
        store.close()
        raise


def build_snapshot_service(core: CompanionCore, repo_root: str | Path) -> SnapshotService:
    config_error = None
    try:
        config = load_snapshot_config(Path(repo_root) / "data" / "snapshot.json")
    except SnapshotError as exc:
        config, config_error = None, exc

    def metadata() -> SnapshotMetadata:
        cfg = core.config
        return SnapshotMetadata(
            timezone=cfg.timezone,
            models={name: getattr(cfg.models, name) for name in ("main_chat", "fast_worker_a", "fast_worker_b", "embedding")},
            window={name: getattr(cfg.window, name) for name in ("hard_limit_tokens", "evict_target_tokens")},
            purify_instruction_sha=hashlib.sha256(_purify_instruction_for(cfg).encode("utf-8")).hexdigest()[:12],
            active_cursor_id=core.store.get_active_cursor(),
            retrieval={name: getattr(cfg.retrieval, name) for name in (
                "sim_threshold", "top_k_recent", "top_k_far", "anchor_threshold",
                "recall_anchor_sim_threshold", "recall_anchor_top_k",
            )},
            qq_enabled=cfg.qq.enabled,
        )

    return SnapshotService(repo_root, config=config, config_error=config_error, metadata=metadata)


def format_stats(stats: dict[str, int]) -> str:
    return (
        f"window_tokens: {stats['window_tokens']}\n"
        f"active_cursor_id: {stats['active_cursor_id']}\n"
        f"memory_count: {stats['memory_count']}\n"
        f"memories_event: {stats['memories_event']}; memories_glossary: {stats['memories_glossary']}\n"
        f"fallback_active: {stats['fallback_active']}"
    )


def format_evict(result: EvictResult) -> str:
    if result.skipped:
        if result.backup_path is not None:
            return f"evict: {result.reason}; backup: {result.backup_path}"
        return f"evict: {result.reason}"
    extra = ""
    if result.hard_fact_count or result.profile_count:
        extra = f"hard_facts: {result.hard_fact_count}; profiles: {result.profile_count}; "
    return (
        f"evict: {result.reason}; evicted_count: {result.evicted_count}; "
        f"inserted: {len(result.inserted_ids)}; updated: {len(result.updated_ids)}; "
        f"{extra}backup: {result.backup_path}"
    )


def format_purify(result: tuple[int, int]) -> str:
    succeeded, failed = result
    if failed:
        return f"purify: 已补齐 {succeeded} 条归档记忆；仍有 {failed} 条失败，已继续缓存"
    if succeeded:
        return f"purify: 已补齐 {succeeded} 条归档记忆"
    return "purify: 没有待补的记忆"


def format_search(hits: list[Hit]) -> str:
    return "\n".join(
        f"[{hit.channel}] cosine={hit.cosine:.3f} score={hit.score:.3f} {hit.memory.fact_text}"
        for hit in hits
    ) or "未召回记忆。"


def format_prompt(prompt: dict) -> str:
    history = json.dumps(prompt["history"], ensure_ascii=False, indent=2)
    return (
        f"tags: {', '.join(prompt['tags'])}\n"
        f"system_instruction:\n{prompt['system_instruction']}\n"
        f"history:\n{history}\n"
        f"user_text:\n{prompt['user_text']}"
    )


def format_history(messages: list[RawMessage], timezone_name: str) -> str:
    """Render raw messages as a local-time transcript for terminal browsing."""
    if not messages:
        return "（还没有对话记录）"
    lines = []
    for message in messages:
        who = "你" if message.role == "user" else "TA"
        try:
            when = format_local_time(message.ts, timezone_name)
        except ContextBuildError:
            when = str(message.ts)
        text = message.text.replace("\n", " ⏎ ")
        if len(text) > 300:
            text = text[:300] + "…"
        media = f"  [媒体 {len(message.media_refs)} 个]" if message.media_refs else ""
        lines.append(f"#{message.msg_id} {who} {when}{media}\n    {text}")
    return "\n".join(lines)


def digest_command(core, argument: str) -> str:
    argument = argument.strip().lower()
    if argument not in {"", "now"}:
        return "用法：/digest [now]"
    summaries_path = Path(core.config.paths.memory_dir) / SUMMARIES_FILENAME
    head = ""
    if argument == "now":
        code = str(run_session_digest(core))
        head = {
            "ok": "已生成近况摘要：\n",
            "too_few_turns": "近况摘要未生成：user 消息不足 3 条\n",
            "disabled": "近况摘要未生成：开关关闭\n",
            "client_unavailable": "近况摘要未生成：客户端不可用\n",
            "quota": "近况摘要未生成：agy 配额耗尽\n",
            "auth": "近况摘要未生成：agy 认证失效，请重新登录\n",
        }.get(code, f"近况摘要未生成：生成失败（{code.removeprefix('error:')}）\n")
    summaries = load_summaries(summaries_path)
    return head + format_digest(summaries, core.config.timezone)


def read_assistant_name(memory_dir: str | Path) -> str:
    """Read <name>…</name> from SOUL.md; fall back to "TA" when absent or unreadable."""
    try:
        soul = (Path(memory_dir) / "SOUL.md").read_text(encoding="utf-8")
    except (OSError, ValueError):  # Includes UnicodeDecodeError.
        return "TA"
    match = re.search(r"<name>\s*(.*?)\s*</name>", soul, re.S)
    if match is None:
        return "TA"
    return match.group(1).strip() or "TA"


def read_user_name(memory_dir: str | Path) -> str:
    """Read <name>…</name> from USER.md; fall back to "你" when absent or unreadable."""
    try:
        profile = (Path(memory_dir) / "USER.md").read_text(encoding="utf-8")
    except (OSError, ValueError):  # Includes UnicodeDecodeError.
        return "你"
    match = re.search(r"<name>\s*(.*?)\s*</name>", profile, re.S)
    if match is None:
        return "你"
    return match.group(1).strip() or "你"


def outbound_media_hint(refs: tuple[str, ...]) -> str:
    """Render committed outbound media refs as one terminal hint line.

    Pure string work: no file is opened, read, stat-ed or decoded, so the terminal adapter
    adds no IO and can never print media bytes or Base64. Anything that looks like a URL or an
    inline data payload is dropped, so no credential (rkey etc.) can reach the terminal.
    """
    hints: list[str] = []
    for ref in refs:
        if not isinstance(ref, str):
            continue
        candidate = ref.strip()
        if not candidate or "://" in candidate or candidate.lower().startswith("data:"):
            continue
        hints.append(candidate)
    return f"媒体已保存：{'；'.join(hints)}" if hints else ""


def with_speaker(name: str, text: str) -> list[str]:
    """Prefix every physical line of text with the speaker name; drop blank lines."""
    lines = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not raw.strip():
            continue
        lines.append(f"{name}：{raw}")
    return lines


def format_replay(messages: list[RawMessage], assistant_name: str, user_name: str = "你") -> list[str]:
    """Render past messages like a live session, without ids, timestamps or banners."""
    lines: list[str] = []
    for message in messages:
        speaker = user_name if message.role == "user" else assistant_name
        for bubble in ([message.text] if message.role == "user" else split_bubbles(message.text)):
            lines.extend(with_speaker(speaker, bubble))
    return lines


PROMPT = "你："
_CLEAR_LINE = "\r\033[2K"
_UP_CLEAR_LINE = "\033[1A\r\033[2K"
_ENABLE_PROCESSED_INPUT = 0x0001


class _WinConsoleInput:
    @staticmethod
    def _input_handle(kernel32):
        get_handle = kernel32.GetStdHandle
        get_handle.restype = ctypes.c_void_p
        return ctypes.c_void_p(get_handle(ctypes.c_uint32(-10)))  # STD_INPUT_HANDLE

    def get_mode(self) -> int | None:
        try:
            kernel32 = ctypes.windll.kernel32
            mode = ctypes.c_uint32()
            if kernel32.GetConsoleMode(self._input_handle(kernel32), ctypes.byref(mode)):
                return mode.value
        except Exception:
            pass  # Console mode is best-effort, including on non-Windows hosts.
        return None

    def set_mode(self, mode: int) -> None:
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.SetConsoleMode(self._input_handle(kernel32), ctypes.c_uint32(mode))
        except Exception:
            pass


_console = _WinConsoleInput()


def _should_take_over(input_fn: Callable[[str], str]) -> bool:
    if os.environ.get("COMPANION_RAW_INPUT") != "1":
        return False
    if isinstance(input_fn, _ReplCommandInput):
        input_fn = input_fn.read
    if not _interactive or msvcrt is None or input_fn is not input or sys.stdin is None:
        return False
    try:
        return sys.stdin.isatty()
    except (OSError, ValueError):
        return False


def _write_stdout(text: str) -> None:
    sys.stdout.write(text)
    sys.stdout.flush()


def _clear_input_line(shown_text: str) -> str:
    try:
        cols = shutil.get_terminal_size().columns
        if not isinstance(cols, int) or cols <= 0:
            cols = 80
    except Exception:
        cols = 80
    width = sum(
        2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1
        for ch in shown_text
        if not unicodedata.combining(ch) and unicodedata.category(ch) != "Cf"
    )
    # The cursor is on the last visual row. End on the first row's left edge.
    return _CLEAR_LINE + _UP_CLEAR_LINE * max(0, (width - 1) // cols)


class _RawLineEditor:
    """Own the displayed input line; serialize its edits and all block writes."""

    def __init__(
        self,
        prompt: str,
        output_lock: threading.Lock,
        write_fn: Callable[[str], None],
        read_key: Callable[[], str],
        poll_key: Callable[[], bool],
    ) -> None:
        self._prompt = prompt
        self._lock = output_lock
        self._write_fn = write_fn
        self._read_key = read_key
        self._poll_key = poll_key
        self._output_failed = threading.Event()
        self._buffer: list[str] = []
        self._visible = False

    def _write(self, text: str) -> None:
        if not self._output_failed.is_set():
            try:
                self._write_fn(text)
            except (Exception, KeyboardInterrupt):
                # A failed write leaves the cursor position unknown. Stop reading
                # and don't attempt more terminal writes from either thread.
                self._output_failed.set()

    def _shown_text(self) -> str:
        return (self._prompt if self._visible else "") + "".join(self._buffer)

    def start(self, replay_lines: list[str]) -> None:
        with self._lock:
            if replay_lines:
                self._write("\n".join(replay_lines) + "\n")
            self._visible = True
            self._write(self._prompt)

    def finish_input(self, output: str) -> None:
        with self._lock:
            clear = _clear_input_line(self._shown_text())
            self._visible = False
            self._buffer.clear()
            self._write(clear + output)

    def show_output(self, block: str, *, consume_input: bool = False) -> None:
        with self._lock:
            clear = _clear_input_line(self._shown_text())
            if consume_input:
                self._buffer.clear()
            # on_reply runs before the coordinator marks the turn idle.
            self._visible = True
            self._write(clear + block + self._shown_text())

    def close_line(self) -> None:
        with self._lock:
            if self._visible or self._buffer:
                self._write(_clear_input_line(self._shown_text()))

    def _next_key(self) -> str:
        while not self._output_failed.is_set():
            if self._poll_key():
                key = self._read_key()
                if key:
                    return key
                break
            time.sleep(0.01)
        raise EOFError

    def read_line(self) -> str:
        high_surrogate = None
        while True:
            key = self._next_key()
            code = ord(key)
            high, high_surrogate = high_surrogate, None
            if 0xD800 <= code <= 0xDBFF:
                high_surrogate = code
                continue
            if 0xDC00 <= code <= 0xDFFF:
                if high is None:
                    continue
                key = chr(0x10000 + ((high - 0xD800) << 10) + code - 0xDC00)
            elif key in ("\x00", "\xe0"):
                self._next_key()  # Consume the extended key's scan code.
                continue
            elif key in ("\r", "\n"):
                with self._lock:
                    # Leave the displayed line intact until the submit callback
                    # (or the command/empty-line handler) replaces it atomically.
                    text = "".join(self._buffer)
                adapter = _repl_input.get()
                return adapter.route(text, self) if adapter is not None else text
            elif key in ("\x03", "\x1a", "\x04"):
                self.finish_input("\n")
                if key == "\x03":
                    raise KeyboardInterrupt
                raise EOFError
            elif key == "\b":
                with self._lock:
                    if self._buffer:
                        clear = _clear_input_line(self._shown_text())
                        self._buffer.pop()
                        self._write(clear + self._shown_text())
                continue

            if key.isprintable() or unicodedata.category(key) == "Cf":
                with self._lock:
                    self._buffer.append(key)
                    self._write(key)


def emit_with_prompt(
    output_fn: Callable[[str], None],
    message: str,
    *,
    interactive: bool,
    awaiting_input: bool,
    prompt: str = PROMPT,
) -> None:
    """Print one line; when the user is mid-typing in a real terminal, redraw the prompt."""
    if interactive and awaiting_input:
        sys.stdout.write(_CLEAR_LINE)
        sys.stdout.flush()
    output_fn(message)
    if interactive and awaiting_input:
        sys.stdout.write(prompt)
        sys.stdout.flush()


def echo_user_line(
    output_fn: Callable[[str], None],
    text: str,
    *,
    user_name: str,
    interactive: bool,
) -> None:
    """Replace the terminal's raw echo of a typed line with a named line."""
    if interactive:
        sys.stdout.write(_UP_CLEAR_LINE)
        sys.stdout.flush()
    for line in with_speaker(user_name, text):
        output_fn(line)


def set_interactive(flag: bool) -> None:
    """Enable terminal line redraw; main() turns it on only for a real TTY."""
    global _interactive
    _interactive = bool(flag)


class _ReplCommandInput:
    """Route host commands through the REPL's existing post-barrier registry call.

    /snapshot is the only registry slot in the legacy loop. Keep the actual
    request out of band so typed snapshot arguments can never invoke a mod.
    """

    def __init__(self, read: Callable[[str], str], dispatch: Callable[..., str | None]) -> None:
        self.read = read
        self.dispatch = dispatch
        self.pending: tuple[str, str, _RawLineEditor | None] | None = None

    def __call__(self, prompt: str) -> str:
        return self.route(self.read(prompt))

    def route(self, text: str, editor: _RawLineEditor | None = None) -> str:
        self.pending = None
        line = text.strip()
        if not line.startswith("/"):
            return text
        name, *args = line.split(maxsplit=1)
        if name in RESERVED_COMMAND_NAMES and name != "/match":
            return text
        self.pending = (name, args[0] if args else "", editor)
        return "/snapshot"

    def bind(self, snapshot: Callable[[str], str]) -> Callable[[str], str]:
        def handle(argument: str) -> str:
            if self.pending is None:
                return snapshot(argument)
            name, args, editor = self.pending
            self.pending = None
            response = self.dispatch(name, args, is_admin=True)
            if response is None:
                return f"未知命令：{name}"
            if not response and editor is not None:
                # No emit() will consume the submitted line for a silent command.
                editor.show_output("", consume_input=True)
            return response

        return handle


def reembed_command(core: CompanionCore, argument: str) -> str:
    argument = argument.strip().lower()
    if argument not in {"dry", ""}:
        return "用法：/reembed [dry]"
    dry_run = argument == "dry"
    try:
        embedder = core.retriever._embedder
        model = embedding_model(core.config, embedder)
        count = reembed(core.store, embedder, model, dry_run=dry_run)
    except Exception as exc:
        return f"Re-embed 失败：{exc}"
    return f"Re-embed {'预览（dry-run）' if dry_run else '完成'}：{count} 条记忆"


_repl_input: ContextVar[_ReplCommandInput | None] = ContextVar("repl_input", default=None)
_repl_reembed: ContextVar[Callable[[str], str] | None] = ContextVar("repl_reembed", default=None)


def build_default_registry(
    snapshot_service: Callable[[str], str],
    reembed_service: Callable[[str], str] | None = None,
) -> CommandRegistry:
    adapter = _repl_input.get()
    if reembed_service is None:
        reembed_service = _repl_reembed.get()
    return _build_default_registry(
        adapter.bind(snapshot_service) if adapter is not None else snapshot_service,
        reembed_service=reembed_service,
    )


def _with_mod_commands(repl):
    @wraps(repl)
    def run(core, input_fn=input, *args, **kwargs):
        dispatch = getattr(getattr(core, "mod_host", None), "dispatch_mod_command", None)
        adapter = _ReplCommandInput(input_fn, dispatch) if callable(dispatch) else None
        token = _repl_input.set(adapter)
        reembed_token = _repl_reembed.set(partial(reembed_command, core))
        try:
            return repl(core, adapter or input_fn, *args, **kwargs)
        finally:
            _repl_reembed.reset(reembed_token)
            _repl_input.reset(token)

    return run


@_with_mod_commands
def run_repl(
    core: CompanionCore,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    *,
    replay: int | None = None,
    assistant_name: str = "TA",
    user_name: str = "你",
    base_window: float = 2.0,
    write_fn: Callable[[str], None] | None = None,
    read_key: Callable[[], str] | None = None,
    poll_key: Callable[[], bool] | None = None,
    snapshot_service: SnapshotService | None = None,
) -> None:
    user_prompt = f"{user_name}："
    last_shown_prompt = ""
    output_lock = threading.Lock()
    prompt_visible = False
    reading_input = False
    interrupted_input = False
    editor = None
    if _should_take_over(input_fn):
        editor = _RawLineEditor(
            user_prompt,
            output_lock,
            _write_stdout if write_fn is None else write_fn,
            msvcrt.getwch if read_key is None else read_key,
            msvcrt.kbhit if poll_key is None else poll_key,
        )

    replay_lines = format_replay(core.history(replay), assistant_name, user_name) if replay is not None else []
    if editor is None:
        for line in replay_lines:
            output_fn(line)

    def write_block(message: str, *, whole: bool = False, submitted_text: str | None = None) -> None:
        nonlocal interrupted_input
        with output_lock:
            if not _interactive:
                if submitted_text is not None and last_shown_prompt:
                    return  # The prompt already prefixes the input echo.
                if whole:
                    output_fn(message)
                elif message:
                    # Match with_speaker's CR/LF boundaries without splitting other Unicode characters.
                    lines = message.replace("\r\n", "\n").replace("\r", "\n").removesuffix("\n")
                    for line in lines.split("\n"):
                        output_fn(line)
                return

            prompt = last_shown_prompt if prompt_visible else ""
            if reading_input and submitted_text is None:
                interrupted_input = True
                clear = _clear_input_line(prompt)
            elif interrupted_input:
                # Async output already wiped the echoed draft; Enter only left one stale row above.
                interrupted_input = False
                clear = _UP_CLEAR_LINE
            elif submitted_text is None:
                clear = _clear_input_line(prompt)
            else:
                # input() has moved below the echoed text; step back before clearing its wrapped rows.
                clear = _UP_CLEAR_LINE + _clear_input_line(last_shown_prompt + submitted_text)
            _write_stdout(clear + message.rstrip("\r\n") + "\n" + prompt)

    def emit(message: str, *, is_error: bool = False, consume_input: bool = True) -> None:
        if editor is not None:
            editor.show_output(message.rstrip("\r\n") + "\n", consume_input=consume_input)
            return
        write_block(message, whole=not is_error)

    def snapshot_command(argument: str) -> str:
        argument = argument.strip().lower()
        if argument not in {"dry", ""}:
            return "用法：/snapshot [dry]"
        if snapshot_service is None:
            return "快照功能未启用"
        acknowledged = threading.Event()

        def on_done(message: str) -> None:
            acknowledged.wait()
            emit(message, consume_input=False)

        try:
            emit(snapshot_service.run(argument == "dry", on_done=on_done))
        finally:
            acknowledged.set()
        return ""

    commands: CommandRegistry = build_default_registry(snapshot_command)

    def on_user_message(text: str) -> None:
        block = "\n".join(with_speaker(user_name, text))
        if editor is not None:
            editor.finish_input(block + "\n")
        else:
            write_block(block, submitted_text=text)

    def on_reply(raw: str) -> None:
        lines = [line for bubble in split_bubbles(raw) for line in with_speaker(assistant_name, bubble)]
        if editor is not None:
            editor.show_output("\n".join(lines) + "\n" if lines else "")
        else:
            write_block("\n".join(lines))

    def on_error(message: str) -> None:
        if editor is not None:
            editor.show_output(f"错误：{message}".rstrip("\r\n") + "\n")
        else:
            write_block(f"错误：{message}")

    def on_outbound_media(reply: str, refs: tuple[str, ...]) -> None:
        """C4': print the committed caption like a normal reply, then one local-path hint.

        The callback never touches the media files and never raises into the main loop: a
        terminal problem degrades to a single warning without path, text or exception detail.
        """
        try:
            on_reply(reply)
            hint = outbound_media_hint(refs)
            if hint:
                emit(hint, consume_input=False)
        except Exception:
            logger.warning("CLI 出站媒体提示输出失败")

    # C4': wired only when media is enabled *and* a library exists. Both are plain attribute
    # reads, so the closed state keeps its byte-identical output with no dispatch, IO or log.
    outbound_media = None
    if (
        bool(getattr(getattr(getattr(core, "config", None), "media", None), "enabled", False))
        and getattr(core, "media_library", None) is not None
    ):
        outbound_media = on_outbound_media

    # The closed state forwards no extra keyword at all, so the coordinator construction call
    # stays exactly what it was before C4'.
    outbound_kwargs = {"on_outbound_media": outbound_media} if outbound_media is not None else {}
    coordinator = TurnCoordinator(
        core, base_window=base_window, on_user_message=on_user_message, on_reply=on_reply, on_error=on_error,
        gate=getattr(core, "gate", None), inject=getattr(core, "inject", None),
        host=getattr(core, "mod_host", None), lifecycle=getattr(core, "lifecycle", None),
        **outbound_kwargs,
    )
    just_empty = False
    original_mode = None
    previous_on_fallback = core.on_fallback
    core.on_fallback = lambda: emit("系统：已切换兜底模型", consume_input=False)
    try:
        if editor is not None:
            original_mode = _console.get_mode()
            if original_mode is not None:
                _console.set_mode(original_mode & ~_ENABLE_PROCESSED_INPUT)
            editor.start(replay_lines)
        while True:
            if editor is not None:
                text = editor.read_line()
            else:
                busy = coordinator.is_busy()
                show_prompt = not busy and not just_empty
                prompt = user_prompt if show_prompt else ""
                with output_lock:
                    last_shown_prompt = prompt
                    prompt_visible = show_prompt
                    reading_input = True
                    interrupted_input = False
                try:
                    text = input_fn(prompt)
                finally:
                    with output_lock:
                        prompt_visible = False
                        reading_input = False

            stripped = text.strip()
            just_empty = not stripped
            if just_empty:
                if editor is not None:
                    editor.finish_input("\n")
                coordinator.flush()
                continue
            try:
                if not stripped.startswith("/"):
                    coordinator.submit(text)
                    continue

                command, *arguments = stripped.split(maxsplit=1)
                if command in {"/exit", "/quit"}:
                    if editor is not None:
                        editor.finish_input("")
                    return  # The finally block drains accepted turns before returning.
                coordinator.barrier()
                if command == "/stats":
                    emit(format_stats(core.stats()))
                elif command == "/evict":
                    emit(format_evict(core.evict(force=True)))
                elif command == "/purify":
                    emit(format_purify(core.pager.drain_pending()))
                elif command == "/search":
                    emit(format_search(core.search(arguments[0])) if arguments else "用法：/search <关键词>")
                elif command == "/prompt":
                    emit(format_prompt(core.prompt_preview()))
                elif command == "/history":
                    argument = stripped[len("/history"):].strip()
                    limit = 20
                    if argument:
                        if not argument.isdigit() or int(argument) < 1:
                            emit("用法：/history [正整数]，默认 20")
                            continue
                        limit = min(int(argument), 500)
                    emit(format_history(core.history(limit), core.config.timezone))
                elif (spec := commands.get(command)) is not None:
                    response = spec.handler(arguments[0] if arguments else "")
                    if response:
                        emit(response)
                elif command == "/digest":
                    response = digest_command(core, arguments[0] if arguments else "")
                    if response:
                        emit(response)
                else:
                    emit(f"未知命令：{command}")
            except (CoreError, LLMError, RawLogError) as exc:
                if editor is not None and not stripped.startswith("/"):
                    # Ingestion failed before the synchronous submit callback.
                    on_user_message(text)
                emit(f"错误：{exc}", is_error=True)
    except (EOFError, StopIteration, KeyboardInterrupt):
        return
    finally:
        try:
            while True:
                try:
                    coordinator.close()
                    break
                except KeyboardInterrupt:
                    # Keep waiting so the caller cannot close the store mid-turn.
                    continue
            if editor is not None:
                editor.close_line()
        finally:
            core.on_fallback = previous_on_fallback
            if original_mode is not None:
                _console.set_mode(original_mode)


def _configure_logging(cfg: LoggingCfg) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if cfg.file:
        log_path = Path(cfg.file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_path, encoding="utf-8"))
    for handler in handlers:
        handler.addFilter(_DropNoisyHTTP())
    logging.basicConfig(level=cfg.level, format=cfg.format, handlers=handlers)
    # Also mute noisy loggers that already exist.
    for name in list(logging.root.manager.loggerDict):
        if name.startswith(NOISY_LOG_PREFIXES):
            logging.getLogger(name).setLevel(logging.WARNING)


def _bind_profile_backup(core: CompanionCore, worker: _AsyncWorker) -> None:
    if v8_enabled(core.config):
        core.pager.bind_profile_backup(worker._commit_memory)
    # Explicit requests do not depend on v8 extraction or its periodic polling window.
    if c7e_enabled(core.config):
        bind = getattr(getattr(core, "mod_host", None), "bind_settlement_backup", None)
        if callable(bind) and callable(commit_memory := getattr(worker, "_commit_memory", None)):
            bind(commit_memory)


def AsyncWorker(core: CompanionCore, **kwargs) -> _AsyncWorker:
    """Bind the CLI worker's backup callback before the worker starts."""
    worker = _AsyncWorker(core, **kwargs)
    _bind_profile_backup(core, worker)
    return worker


class _PurifyDrainStop(threading.Event):
    """Preserve the CLI's set() API and let workspace owners wait for an active drain."""

    def __init__(self, thread: threading.Thread) -> None:
        super().__init__()
        self._thread = thread

    def join(self, timeout: float | None = None) -> None:
        self._thread.join(timeout)


def _start_purify_drain_timer(pager: MemoryPager) -> _PurifyDrainStop:
    """Start the daemon periodic-drain thread; the returned Event stops it."""

    def drain_loop() -> None:
        while not stop_event.wait(PURIFY_DRAIN_INTERVAL_SECONDS):
            try:
                pager.periodic_drain()
            except Exception as exc:
                logger.warning("后台提纯补齐失败：%s", exc)

    thread = threading.Thread(target=drain_loop, name="purify-drain", daemon=True)
    stop_event = _PurifyDrainStop(thread)
    thread.start()
    return stop_event


def _parse_config_arg(argv: Sequence[str] | None, *, description: str) -> str | None:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--config", default=None, help="配置文件路径（默认使用 config.yaml）")
    if argv is None:
        args, _ = parser.parse_known_args()
    else:
        args = parser.parse_args(argv)
    return args.config


def main(argv: Sequence[str] | None = None) -> int:
    try:
        config_arg = _parse_config_arg(argv, description="Companion Core 终端聊天入口")
        config_path = Path(config_arg).resolve() if config_arg else None
        core = build_core() if config_path is None else build_core(config_path)
        workspace_root = find_repo_root() if config_path is None else config_path.parent
        with core.store:
            _configure_logging(core.config.logging)
            set_interactive(sys.stdout.isatty())
            host = getattr(core, "mod_host", None)
            if host is not None:
                host.call_hook("on_process_start")
            async_enabled = bool(getattr(getattr(core.config, "async_worker", None), "enabled", False))
            timer_stop = None if async_enabled else _start_purify_drain_timer(core.pager)
            worker = AsyncWorker(core, is_busy=lambda: False)
            digest_stop = None
            try:
                worker.start()
                if not async_enabled:
                    digest_stop = start_idle_digest(core)
                run_repl(
                    core,
                    replay=20,
                    assistant_name=read_assistant_name(core.config.paths.memory_dir),
                    user_name=read_user_name(core.config.paths.memory_dir),
                    base_window=2.0,
                    snapshot_service=build_snapshot_service(core, workspace_root),
                )
            finally:
                if timer_stop is not None:
                    timer_stop.set()
                if digest_stop is not None:
                    digest_stop.set()
                worker.stop()
                if host is not None:
                    core.lifecycle("on_session_end", ())
                    core.lifecycle("on_process_stop", ())
    except (ConfigError, ContextBuildError, CoreError, StoreError, OSError) as exc:
        print(f"启动失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
