"""Load config.yaml into nested frozen dataclasses.

Relative paths resolve against the repository root. Missing required fields,
invalid types, and out-of-range values raise ConfigError. Omitted optional fields
use their dataclass defaults; no environment fallbacks are applied.
"""

import math
from collections.abc import Iterator, Mapping
from dataclasses import MISSING, dataclass, field, fields, is_dataclass
from pathlib import Path

import yaml


class ConfigError(Exception):
    """An invalid configuration, identified by its dotted field path."""


@dataclass(frozen=True, slots=True)
class PathsCfg:
    memory_dir: str
    db_path: str


@dataclass(frozen=True, slots=True)
class ApiKeysCfg:
    gemini: str
    glm: str
    minimax: str


@dataclass(frozen=True, slots=True)
class EndpointsCfg:
    gemini: str
    glm: str
    minimax: str


@dataclass(frozen=True, slots=True)
class ModelsCfg:
    main_chat: str
    fast_worker_a: str
    fast_worker_a_effort: str
    fast_worker_b: str
    main_chat_protocol: str
    disable_thinking_kwargs: bool
    embedding: str
    main_chat_input: tuple[str, ...] = ("image", "audio")
    main_chat_thinking_effort: str = "low"
    # OpenAI-compat main chat only: opt-in server-side web search tool. Off by default so the
    # request body is byte-identical to the pre-patch build; ignored for the google protocol.
    main_chat_web_search: bool = False
    # Wire form used when main_chat_web_search is true: "web_search_options" (default, verified
    # working) or "openai_tools" (tools=[{type: web_search}], silently dropped by some relays).
    main_chat_web_search_form: str = "web_search_options"
    # Optional explicit thinking token ceiling (0 = use tier default: 1024/4096/8192).
    main_chat_thinking_budget: int = 0
    # Bypass thinking on trivial short chitchat turns (keeps B6 guardrails active).
    main_chat_adaptive_thinking: bool = True
    # Stream OpenAI-compat main-chat calls while cancellable and close HTTP stream on cancel.
    main_chat_stream_cancel: bool = True
    # Explicit prompt caching for OpenAI-compat relays: none | openrouter | key | both.
    main_chat_prompt_cache: str = "none"
    # Background worker thinking tier: none (default, keep explicitly disabling thinking) |
    # low | medium | high (only reasoning_effort is sent, no thinking.type=disabled).
    # Main chat is unaffected; legacy config.yaml without this field stays on "none".
    background_thinking_effort: str = "none"


@dataclass(frozen=True, slots=True)
class WindowCfg:
    hard_limit_tokens: int
    evict_target_tokens: int
    token_estimator: str
    tiktoken_encoding: str
    archive_backups: int
    nightly_evict_replaces_threshold: bool = True


@dataclass(frozen=True, slots=True)
class AnchorPhrases:
    recall: tuple[str, ...]
    decision: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RetrievalCfg:
    noise_gate_max_len: int
    sim_threshold: float
    top_k_recent: int
    top_k_far: int
    anchor_threshold: float
    recall_anchor_sim_threshold: float
    recall_anchor_top_k: int
    event_neighbor_window_seconds: int
    event_neighbor_max: int
    event_neighbor_min_cosine: float
    glossary_top_k: int
    glossary_fts_enabled: bool
    glossary_fts_min_cosine: float
    recency_half_life_days: int
    access_count_boost: float
    weight_sim: float
    weight_recency: float
    weight_importance: float
    anchor_phrases: AnchorPhrases


@dataclass(frozen=True, slots=True)
class PagerCfg:
    boundary_buffer_turns: int
    boundary_gap_cap_seconds: int
    dedup_threshold: float
    glossary_upsert_threshold: float
    glossary_upsert_cross_term_threshold: float
    purify_max_retries: int
    categories: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PurifyBackendCfg:
    kind: str
    command: str
    workdir: str
    timeout_seconds: int
    print_timeout: str
    max_attempts: int
    backoff_seconds: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class LoggingCfg:
    level: str
    format: str
    file: str
    turn_diagnostics: bool = False
    reasoning_debug: bool = False


@dataclass(frozen=True, slots=True)
class QQCfg:
    enabled: bool
    admin_user_ids: tuple[int, ...]
    allow_private: bool
    allow_group_ids: tuple[int, ...]
    debounce_window: float
    onebot_ws_url: str
    onebot_access_token: str
    reply_delay_base: float
    reply_delay_per_char: float
    reply_delay_max: float


@dataclass(frozen=True, slots=True)
class OutputCfg:
    strip_bubbles: bool = False
    collapse_inner_newlines: bool = False
    drop_lone_pipes: bool = False
    drop_cjk_inner_spaces: bool = False
    drop_trailing_reminder: bool = False
    strip_rich_media: bool = False
    bubble_whitelist: bool = True
    meta_guard: bool = True


@dataclass(frozen=True, slots=True)
class FallbackCfg:
    enabled: bool = False
    protocol: str = "openai"
    model: str = ""
    endpoint: str = ""
    api_key: str = ""
    timeout_seconds: int = 60
    max_consecutive_failures: int = 2


@dataclass(frozen=True, slots=True)
class AsyncWorkerCfg:
    enabled: bool = False
    # 0 = disable automatic git commits entirely (no commit on any cycle).
    git_commit_interval_seconds: int = 3600
    drain_interval_seconds: int = 600
    # Whether Mod scheduled_jobs / fast_worker submissions are driven; independent of the git
    # commit switch. Default false keeps the current server shape.
    mod_jobs_enabled: bool = False


@dataclass(frozen=True, slots=True)
class ModHostCfg:
    enabled: bool = False
    config_dir: str = "config/mods"
    data_dir: str = "modsdata"
    gate_enabled: bool = False
    inject_enabled: bool = False
    backend: str = ""
    host_turn_enabled: bool = True
    admin_commands_enabled: bool = True
    host_turn_timeout_seconds: float = 0.0
    # Opt-in switch for the explicit URL body reading mode (C6c) and the URL read-aloud request
    # hook. Default false keeps the existing search semantics and the media-only read-aloud path
    # byte-identical; it never affects ordinary retrieval or media handling.
    url_body_enabled: bool = False


@dataclass(frozen=True, slots=True)
class SessionDigestCfg:
    # Idle digest switch; default true keeps the current behaviour.
    enabled: bool = True


@dataclass(frozen=True, slots=True)
class ModBackendCfg:
    # Empty values mean "inherit from purify_backend"; no behaviour change by default.
    kind: str = ""
    command: str = ""
    workdir: str = ""
    timeout_seconds: int = 0
    print_timeout: str = ""


@dataclass(frozen=True, slots=True)
class MediaCfg:
    enabled: bool = False
    inbound_enabled: bool = True
    outbound_enabled: bool = True
    input: tuple[str, ...] = ("image", "audio")
    max_image_bytes: int = 10485760
    max_audio_seconds: int = 60
    history_turns: int = 0
    max_items: int = 4
    max_audio_bytes: int = 10485760
    max_image_pixels: int = 40000000


@dataclass(frozen=True, slots=True)
class BackgroundApiCfg:
    # Empty fields inherit the corresponding main chat settings at assembly time.
    api_key: str = ""
    endpoint: str = ""
    model: str = ""


@dataclass(frozen=True, slots=True)
class EmbeddingBackendCfg:
    kind: str = "fastembed"
    endpoint: str = ""
    api_key: str = ""
    model: str = ""  # Remote only; fastembed uses models.embedding.
    timeout_seconds: int = 60
    batch_size: int = 32


@dataclass(frozen=True, slots=True)
class Config:
    paths: PathsCfg
    api_keys: ApiKeysCfg
    endpoints: EndpointsCfg
    models: ModelsCfg
    window: WindowCfg
    retrieval: RetrievalCfg
    pager: PagerCfg
    purify_backend: PurifyBackendCfg
    logging: LoggingCfg
    timezone: str
    qq: QQCfg
    output: OutputCfg = field(default_factory=OutputCfg)
    fallback: FallbackCfg = field(default_factory=FallbackCfg)
    async_worker: AsyncWorkerCfg = field(default_factory=AsyncWorkerCfg)
    mod_host: ModHostCfg = field(default_factory=ModHostCfg)
    session_digest: SessionDigestCfg = field(default_factory=SessionDigestCfg)
    mod_backend: ModBackendCfg = field(default_factory=ModBackendCfg)
    media: MediaCfg = field(default_factory=MediaCfg)
    # C7 记忆双轨开关（默认关闭 = 现状行为逐字节不变）。
    # c7_enabled：v8 提纯契约（硬事实 / 画像入队）；agy_cli 与 openai 两种提纯后端等价生效。
    # c7e_enabled：确定性状态写入、过期清理与画像显式日结；独立于 v8。
    c7_enabled: bool = False
    c7e_enabled: bool = False
    background_api: BackgroundApiCfg = field(default_factory=BackgroundApiCfg)
    embedding_backend: EmbeddingBackendCfg = field(default_factory=EmbeddingBackendCfg)


def find_repo_root(start: Path | None = None) -> Path:
    """Find the nearest ancestor containing both project marker files, or cwd with config.yaml."""
    try:
        directory = Path(__file__).resolve().parent.parent if start is None else start.resolve()
        for candidate in (directory, *directory.parents):
            if (candidate / "ARCHITECTURE.md").is_file() and (candidate / "config.example.yaml").is_file():
                return candidate
        if start is None:
            cwd = Path.cwd().resolve()
            if (cwd / "config.yaml").is_file():
                return cwd
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigError(f"repo_root: {exc}") from exc
    raise ConfigError(f"repo_root: no directory with ARCHITECTURE.md and config.example.yaml above {directory}")


def _field_path(prefix: str, name: str) -> str:
    return f"{prefix}.{name}" if prefix else name


def _walk_fields(schema: type, prefix: str = "") -> Iterator[tuple[str, type]]:
    for field in fields(schema):
        path = _field_path(prefix, field.name)
        if is_dataclass(field.type):
            yield from _walk_fields(field.type, path)
        else:
            yield path, field.type


def iter_leaf_fields() -> Iterator[tuple[str, type]]:
    """Yield each leaf's dotted path and annotation in declaration order."""
    yield from _walk_fields(Config)


def _read_group(schema: type, raw: object, prefix: str, root: Path):
    if not isinstance(raw, Mapping):
        raise ConfigError(f"{prefix or '<root>'}: expected a mapping")
    schema_fields = fields(schema)
    expected = {field.name for field in schema_fields}
    for key in raw:
        if key not in expected:
            raise ConfigError(f"{_field_path(prefix, str(key))}: unknown field")
    values = {}
    for field in schema_fields:
        path = _field_path(prefix, field.name)
        if field.name not in raw:
            if field.type is ModHostCfg:
                values[field.name] = _read_group(ModHostCfg, {}, path, root)
            elif schema is ModHostCfg:
                values[field.name] = _read_leaf(field.type, field.default, path, root)
            elif field.default is not MISSING:
                values[field.name] = field.default
            elif field.default_factory is not MISSING:
                values[field.name] = field.default_factory()
            else:
                raise ConfigError(f"{path}: required field missing")
            continue
        value = raw[field.name]
        if is_dataclass(field.type):
            values[field.name] = _read_group(field.type, value, path, root)
        else:
            values[field.name] = _read_leaf(field.type, value, path, root)
    return schema(**values)


def _read_leaf(kind: type, value: object, path: str, root: Path):
    if kind is str:
        if not isinstance(value, str):
            raise ConfigError(f"{path}: expected a string")
        if path in {
            "models.embedding", "window.token_estimator", "window.tiktoken_encoding", "timezone",
            "models.fast_worker_a_effort", "purify_backend.command", "purify_backend.workdir",
            "purify_backend.print_timeout", "mod_host.config_dir", "mod_host.data_dir",
        } and not value.strip():
            raise ConfigError(f"{path}: expected a non-empty string")
        if path == "purify_backend.kind" and value not in ("openai", "agy_cli"):
            raise ConfigError(f"{path}: must be 'openai' or 'agy_cli'")
        if path == "qq.onebot_ws_url":
            if not value.strip():
                raise ConfigError(f"{path}: expected a non-empty string")
            if not value.startswith(("ws://", "wss://")):
                raise ConfigError(f"{path}: must start with ws:// or wss://")
        if path == "models.main_chat_protocol" and value not in ("google", "openai"):
            raise ConfigError(f"{path}: must be 'google' or 'openai'")
        if path == "models.main_chat_thinking_effort" and value not in ("none", "low", "medium", "high"):
            raise ConfigError(f"{path}: must be 'none', 'low', 'medium' or 'high'")
        if path == "models.background_thinking_effort" and value not in ("none", "low", "medium", "high"):
            raise ConfigError(f"{path}: must be 'none', 'low', 'medium' or 'high'")
        if path == "models.main_chat_web_search_form" and value not in ("web_search_options", "openai_tools"):
            raise ConfigError(f"{path}: must be 'web_search_options' or 'openai_tools'")
        if path == "models.main_chat_prompt_cache" and value not in ("none", "openrouter", "key", "both"):
            raise ConfigError(f"{path}: must be 'none', 'openrouter', 'key' or 'both'")
        if path == "mod_backend.kind" and value not in ("", "agy_cli", "openai"):
            raise ConfigError(f"{path}: must be '', 'agy_cli' or 'openai'")
        if path == "embedding_backend.kind" and value not in ("fastembed", "openai_api"):
            raise ConfigError(f"{path}: must be 'fastembed' or 'openai_api'")
        if path == "fallback.protocol" and value not in ("openai", "google"):
            raise ConfigError(f"{path}: must be 'openai' or 'google'")
        if path == "logging.level":
            value = value.upper()
            if value not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
                raise ConfigError(f"{path}: expected DEBUG, INFO, WARNING, ERROR, or CRITICAL")
        if (
            path.startswith("paths.") or path in {"mod_host.config_dir", "mod_host.data_dir"}
            or path == "purify_backend.workdir" or (path == "logging.file" and value)
            or (path == "mod_backend.workdir" and value)
        ):
            try:
                candidate = Path(value)
                if not candidate.is_absolute():
                    return str((root / candidate).resolve())
            except (OSError, RuntimeError, ValueError) as exc:
                raise ConfigError(f"{path}: {exc}") from exc
        return value

    if kind is bool:
        if not isinstance(value, bool):
            raise ConfigError(f"{path}: expected a boolean")
        return value

    if kind is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{path}: expected an integer")
        minimum = 1 if path.startswith("window.") or path == "retrieval.recency_half_life_days" else 0
        if path in {
            "purify_backend.timeout_seconds", "purify_backend.max_attempts",
            "fallback.timeout_seconds", "fallback.max_consecutive_failures",
            "async_worker.drain_interval_seconds",
            "embedding_backend.timeout_seconds", "embedding_backend.batch_size",
        }:
            minimum = 1
        if path == "retrieval.event_neighbor_window_seconds":
            minimum = 1
        if path == "media.max_image_bytes":
            minimum = 1024
        elif path in {"media.max_audio_seconds", "media.max_items", "media.max_audio_bytes", "media.max_image_pixels"}:
            minimum = 1
        if value < minimum:
            raise ConfigError(f"{path}: must be at least {minimum}")
        maximum = {
            "media.max_audio_seconds": 600,
            "media.history_turns": 10,
        }.get(path)
        if maximum is not None and value > maximum:
            raise ConfigError(f"{path}: must be at most {maximum}")
        return value

    if kind is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{path}: expected a number")
        if path in {
            "qq.debounce_window", "qq.reply_delay_base", "qq.reply_delay_per_char", "qq.reply_delay_max",
            "mod_host.host_turn_timeout_seconds",
        }:
            try:
                number = float(value)
            except OverflowError as exc:
                raise ConfigError(f"{path}: must be a finite number >= 0") from exc
            if not math.isfinite(number) or number < 0:
                raise ConfigError(f"{path}: must be a finite number >= 0")
            return number
        if path in {"pager.glossary_upsert_threshold", "pager.glossary_upsert_cross_term_threshold"}:
            if not 0.0 < value <= 1.0:
                raise ConfigError(f"{path}: must be in (0, 1]")
        elif not 0.0 <= value <= 1.0:
            raise ConfigError(f"{path}: must be in [0, 1]")
        return float(value)

    if path in {"qq.admin_user_ids", "qq.allow_group_ids"}:
        if not isinstance(value, list):
            raise ConfigError(f"{path}: expected a list of integers")
        for index, item in enumerate(value):
            if not isinstance(item, int) or isinstance(item, bool):
                raise ConfigError(f"{path}[{index}]: expected an integer")
        return tuple(value)

    if path in {"media.input", "models.main_chat_input"}:
        if not isinstance(value, list):
            raise ConfigError(f"{path}: expected a list")
        for index, item in enumerate(value):
            if not isinstance(item, str) or not item.strip():
                raise ConfigError(f"{path}[{index}]: expected a non-empty string")
            if item not in {"image", "audio"}:
                raise ConfigError(f"{path}[{index}]: must be 'image' or 'audio'")
        return tuple(value)

    if kind == tuple[str, ...]:
        if not isinstance(value, list) or not value:
            raise ConfigError(f"{path}: expected a non-empty list")
        for index, item in enumerate(value):
            if not isinstance(item, str) or not item.strip():
                raise ConfigError(f"{path}[{index}]: expected a non-empty string")
        return tuple(value)

    if kind == tuple[float, ...]:
        if not isinstance(value, list) or not value:
            raise ConfigError(f"{path}: expected a non-empty list")
        numbers = []
        for index, item in enumerate(value):
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                raise ConfigError(f"{path}[{index}]: expected a number")
            try:
                number = float(item)
            except OverflowError as exc:
                raise ConfigError(f"{path}[{index}]: must be a finite number >= 0") from exc
            if not math.isfinite(number) or number < 0:
                raise ConfigError(f"{path}[{index}]: must be a finite number >= 0")
            numbers.append(number)
        return tuple(numbers)

    raise TypeError(f"{path}: unsupported schema type {kind}")


def load_config(path: str | Path, *, repo_root: str | Path | None = None) -> Config:
    """Read, normalize, and validate a YAML configuration without touching its targets."""
    if repo_root is None:
        root = find_repo_root()
    else:
        try:
            root = Path(repo_root).resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise ConfigError(f"repo_root: {exc}") from exc

    try:
        source = (root / path).resolve()
        raw = yaml.safe_load(source.read_text(encoding="utf-8"))
    except (OSError, RuntimeError, ValueError, yaml.YAMLError) as exc:
        raise ConfigError(f"<root>: cannot load {path}: {exc}") from exc

    cfg = _read_group(Config, raw, "", root)
    if cfg.window.evict_target_tokens >= cfg.window.hard_limit_tokens:
        raise ConfigError("window.evict_target_tokens: must be less than window.hard_limit_tokens")
    retrieval = cfg.retrieval
    if abs(retrieval.weight_sim + retrieval.weight_recency + retrieval.weight_importance - 1.0) > 1e-9:
        raise ConfigError(
            "retrieval.weight_sim, retrieval.weight_recency, retrieval.weight_importance: must sum to 1"
        )
    pager = cfg.pager
    if pager.glossary_upsert_cross_term_threshold < pager.glossary_upsert_threshold:
        raise ConfigError(
            "pager.glossary_upsert_cross_term_threshold: must be at least pager.glossary_upsert_threshold"
        )
    if cfg.models.main_chat_protocol == "openai" and not cfg.endpoints.gemini:
        raise ConfigError("endpoints.gemini: required when models.main_chat_protocol is 'openai'")
    backend = cfg.embedding_backend
    if backend.kind == "openai_api":
        for name in ("endpoint", "api_key", "model"):
            if not getattr(backend, name).strip():
                raise ConfigError(
                    f"embedding_backend.{name}: required when embedding_backend.kind is 'openai_api'"
                )
    return cfg
