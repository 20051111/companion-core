"""Generate and store short digests without modifying the raw conversation log."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from app.config import Config, ConfigError
from app.llm import AgyCliClient, ChatClient, LLMError, _agy_failure_kind, build_background_openai_client
from app.rawlog import RawMessage

logger = logging.getLogger(__name__)

SESSION_GAP_SECONDS = 6 * 3600
MIN_TURNS = 3
MAX_SUMMARIES = 3
DIGEST_MAX_MESSAGES = 60
DIGEST_MAX_CHARS = 12000
DIGEST_MAX_CHARS_SOFT = 230
DIGEST_TIMEOUT_SECONDS = 60
SUMMARIES_FILENAME = "session_summaries.jsonl"
PERSISTENT_FAILURE_CODES = frozenset({"quota", "auth"})
PERSIST_WARNING_INTERVAL_SECONDS = 600
_last_persist_warning_ts: dict[str, float] = {}
_persist_warning_lock = threading.Lock()
_RESET_CLOCK_PATTERN = (
    r"\b(?:\d{4}-\d{2}-\d{2}[T ])?\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?"
    r"(?:Z|[+-]\d{2}:?\d{2}|[ \t]+(?:UTC|GMT|AM|PM))?(?!\d)"
)
_RESET_CLOCK = re.compile(_RESET_CLOCK_PATTERN, re.IGNORECASE)
_RESET_HINT = re.compile(
    r"\b(?:resets?\s+(?:at|in|after)|will\s+reset|retry\s+after)\s+(?:at\s+|in\s+)?"
    rf"(?:{_RESET_CLOCK_PATTERN}|(?:\d+(?:\.\d+)?\s*(?:hours?|hrs?|h|minutes?|mins?|m|"
    r"seconds?|secs?|s|am|pm)\b\s*)+)",
    re.IGNORECASE,
)

DIGEST_JSON_SCHEMA: dict = {
    "type": "object", "additionalProperties": False, "required": ["digest"],
    "properties": {"digest": {"type": "string"}},
}
DIGEST_AGY_TAIL: str = (
    "补充要求：禁止调用任何工具，只做文本摘要。输出 JSON 对象，键为 digest，值为单行摘要字符串；"
    "不要代码围栏或任何解释。"
)

DIGEST_SYSTEM_INSTRUCTION = (
    "你负责生成近况摘要。输入每行以 [MM-DD HH:MM] 时间开头，随后是说话人角色和全角冒号。\n"
    "用第三人称，只写对话中的事实和近况，不编造，不超过 200 字。\n"
    "只输出单行纯文本，不得输出 XML 标签、代码围栏、解释或任何前后缀。"
)
DIGEST_USER_PROMPT = "请把上面这段对话压成一条第三人称近况摘要。"

_SUMMARY_FIELDS = {
    "ts": int, "text": str, "first_msg_id": int, "last_msg_id": int, "user_turns": int, "model": str,
}


def select_session(
    messages: list[RawMessage], *, last_summarized_msg_id: int = 0,
) -> list[RawMessage]:
    remaining = [message for message in messages if message.msg_id > last_summarized_msg_id]
    for index in range(len(remaining) - 1, 0, -1):
        if remaining[index].ts - remaining[index - 1].ts >= SESSION_GAP_SECONDS:
            return remaining[index:]
    return remaining


def render_digest_input(messages: list[RawMessage], *, timezone_name: str) -> str:
    if not messages:
        return ""
    timezone = ZoneInfo(timezone_name)
    lines = []
    for message in messages[-DIGEST_MAX_MESSAGES:]:
        when = datetime.fromtimestamp(message.ts, timezone).strftime("%m-%d %H:%M")
        text = " ".join(message.text.replace("|||", " ").split())
        lines.append(f"[{when}] {message.role}：{text}")

    size = sum(map(len, lines)) + len(lines) - 1
    first = 0
    while size > DIGEST_MAX_CHARS and first < len(lines) - 1:
        size -= len(lines[first]) + 1
        first += 1
    return "\n".join(lines[first:])[:DIGEST_MAX_CHARS]


def build_digest_request(
    session: list[RawMessage], *, timezone_name: str,
) -> tuple[str, list[dict], str]:
    rendered = render_digest_input(session, timezone_name=timezone_name)
    return DIGEST_SYSTEM_INSTRUCTION, [], f"<conversation>\n{rendered}\n</conversation>\n\n{DIGEST_USER_PROMPT}"


def clean_digest_text(raw: str) -> str:
    result = " ".join(raw.strip().split())
    result = " ".join(result.replace("|||", " ").split())
    result = re.sub(r"<[^>]*>", "", result).strip()
    if len(result) > DIGEST_MAX_CHARS_SOFT:
        logger.warning("近况摘要超出 %d 字，已截断", DIGEST_MAX_CHARS_SOFT)
        return result[:DIGEST_MAX_CHARS_SOFT]
    return result


def build_digest_client(config: Config) -> ChatClient:
    from app.async_worker import RedlineGuardClient

    backend = config.purify_backend
    if getattr(backend, "kind", "agy_cli") == "openai":
        inner: ChatClient = build_background_openai_client(
            config, json_schema=DIGEST_JSON_SCHEMA, tail=DIGEST_AGY_TAIL, result_key="digest",
        )
        return RedlineGuardClient(inner)
    values = (backend.command, backend.workdir, config.models.fast_worker_a, config.models.fast_worker_a_effort)
    if not all(isinstance(value, str) and value.strip() for value in values):
        raise ConfigError(
            "session digest disabled: purify_backend.command/workdir or models.fast_worker_a(_effort) is empty"
        )
    inner = AgyCliClient(
        command=backend.command, model=config.models.fast_worker_a,
        effort=config.models.fast_worker_a_effort, workdir=backend.workdir,
        timeout_seconds=backend.timeout_seconds, print_timeout=backend.print_timeout,
        json_schema=DIGEST_JSON_SCHEMA, tail=DIGEST_AGY_TAIL, result_key="digest",
    )
    return RedlineGuardClient(inner)


def load_summaries(path: str | Path) -> list[dict]:
    summaries = []
    try:
        with Path(path).open("rb") as source:
            for line_number, line in enumerate(source, 1):
                try:
                    record = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError):
                    record = None
                if (
                    not isinstance(record, dict)
                    or record.keys() != _SUMMARY_FIELDS.keys()
                    or any(
                        type(record[key]) is not int or record[key] <= 0
                        for key, kind in _SUMMARY_FIELDS.items() if kind is int
                    )
                    or any(
                        not isinstance(record[key], str)
                        for key, kind in _SUMMARY_FIELDS.items() if kind is str
                    )
                ):
                    logger.warning("跳过无效近况摘要：%s 第 %d 行", path, line_number)
                    continue
                summaries.append(record)
    except FileNotFoundError:
        return []
    return summaries


def append_summary(path: str | Path, record: dict) -> None:
    """Append one record and retain the newest summaries, ignoring I/O failures."""
    _append_summary(path, record)


def _append_summary(path: str | Path, record: dict) -> bool:
    """Return whether the atomic replacement actually succeeded."""
    path = Path(path)
    temporary = None
    try:
        summaries = load_summaries(path)
        summaries.append(record)
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False,
        ) as target:
            temporary = Path(target.name)
            for summary in summaries[-MAX_SUMMARIES:]:
                ordered = {key: summary[key] for key in _SUMMARY_FIELDS}
                target.write(json.dumps(ordered, ensure_ascii=False, separators=(",", ":")) + "\n")
        os.replace(temporary, path)
        temporary = None
        return True
    except OSError:
        logger.warning("写入近况摘要失败：%s", path, exc_info=True)
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                logger.warning("清理近况摘要临时文件失败：%s", temporary, exc_info=True)


_digest_threads: set[threading.Thread] = set()
_digest_threads_lock = threading.Lock()
_digest_run_lock = threading.Lock()


def wait_for_digest_threads() -> None:
    """After stopping digest producers, join model calls that outlived their timeout."""
    with _digest_threads_lock:
        pending = tuple(_digest_threads)
    for thread in pending:
        thread.join()


def _chat_with_timeout(client: ChatClient, *, timeout: float, **kwargs) -> str:
    result = ""
    error = None

    def chat() -> None:
        nonlocal result, error
        try:
            result = client.chat(**kwargs)
        except Exception as exc:
            error = exc
        finally:
            with _digest_threads_lock:
                _digest_threads.discard(threading.current_thread())

    worker = threading.Thread(target=chat, name="session-digest", daemon=True)
    with _digest_threads_lock:
        worker.start()
        _digest_threads.add(worker)
    worker.join(timeout)
    if worker.is_alive():
        raise TimeoutError(f"近况摘要模型调用超过 {timeout} 秒")
    if error is not None:
        raise error
    return result


def _warn_persistent_failure(code: str, exc: LLMError, *, now_ts: float | None = None) -> None:
    if code not in PERSISTENT_FAILURE_CODES:
        return
    if now_ts is None:
        now_ts = time.time()
    with _persist_warning_lock:
        last_ts = _last_persist_warning_ts.get(code)
        if last_ts is not None and now_ts - last_ts < PERSIST_WARNING_INTERVAL_SECONDS:
            return
        _last_persist_warning_ts[code] = now_ts

    reset_hint = ""
    try:
        message, delimiter, stderr = str(exc).partition("; stderr: ")
        detail = stderr if delimiter else message
        match = _RESET_HINT.search(detail) or _RESET_CLOCK.search(detail)
        if match is not None:
            reset_hint = "；" + " ".join(match.group().split())
    except Exception:
        pass  # Diagnostic details must not interfere with failure handling or throttling.
    logger.warning("生成近况摘要失败：agy %s%s", code, reset_hint)


def _digest_failure_code(exc: Exception, *, from_model: bool = False) -> str:
    kind = exc.kind if isinstance(exc, LLMError) else ""
    if not kind:
        try:
            kind = _agy_failure_kind(str(exc))
        except Exception:
            pass  # Even an exception whose text cannot be rendered needs a reason code.
    if from_model and isinstance(exc, LLMError) and kind in PERSISTENT_FAILURE_CODES:
        _warn_persistent_failure(kind, exc)
        return kind
    logger.warning("生成近况摘要失败", exc_info=True)
    return f"error:{kind or type(exc).__name__}"


def _digest_disabled() -> bool:
    return os.environ.get("COMPANION_SESSION_DIGEST", "").strip().lower() in {"0", "false"}


def digest_disabled_for(config) -> bool:
    """Whether the idle digest is off for this config.

    The environment variable keeps its exact meaning and stays authoritative on its own; the
    ``session_digest.enabled`` config item only adds a second way to close the feature. A missing
    config or section counts as enabled, so the default behaviour is unchanged.
    """
    if _digest_disabled():
        return True
    section = getattr(config, "session_digest", None)
    return getattr(section, "enabled", True) is False


def run_session_digest(core, *, client=None, raw_log=None, memory_dir=None) -> str:
    """Generate and persist one eligible digest; return its outcome as a reason code."""
    with _digest_run_lock:
        return _run_session_digest_locked(core, client=client, raw_log=raw_log, memory_dir=memory_dir)


def _run_session_digest_locked(core, *, client=None, raw_log=None, memory_dir=None) -> str:
    try:
        if digest_disabled_for(getattr(core, "config", None)):
            return "disabled"
        raw_log = raw_log or getattr(core, "raw_log", None)
        if raw_log is None:
            return "disabled"
        messages = raw_log.read_all()
        path = Path(core.config.paths.memory_dir if memory_dir is None else memory_dir) / SUMMARIES_FILENAME
        summaries = load_summaries(path)
        last_id = summaries[-1]["last_msg_id"] if summaries else 0
        max_id = max((message.msg_id for message in messages), default=0)
        if last_id > max_id:
            logger.warning("近况摘要游标 %d 超过日志最大 msg_id %d，已重置", last_id, max_id)
            last_id = 0
        session = select_session(messages, last_summarized_msg_id=last_id)
        user_turns = sum(message.role == "user" for message in session)
        if user_turns < MIN_TURNS:
            return "too_few_turns"
        if client is None:
            try:
                client = build_digest_client(core.config)
            except Exception:
                logger.warning("近况摘要功能已降级关闭：客户端构造失败", exc_info=True)
                return "client_unavailable"
        system_instruction, history, user_text = build_digest_request(session, timezone_name=core.config.timezone)
        try:
            raw = _chat_with_timeout(
                client, timeout=DIGEST_TIMEOUT_SECONDS,
                system_instruction=system_instruction, history=history, user_text=user_text,
            )
        except LLMError as exc:
            return _digest_failure_code(exc, from_model=True)
        payload = json.loads(raw)
        text = clean_digest_text(payload)
        if not text:
            logger.warning("近况摘要为空，判废")
            return "error:empty_digest"
        record = {
            "ts": session[-1].ts,
            "text": text,
            "first_msg_id": session[0].msg_id,
            "last_msg_id": session[-1].msg_id,
            "user_turns": user_turns,
            "model": getattr(client, "model", ""),
        }
        return "ok" if _append_summary(path, record) else "error:write_failed"
    except Exception as exc:
        return _digest_failure_code(exc)


def format_digest(summaries: list[dict], timezone_name: str) -> str:
    if not summaries:
        return "（还没有近况摘要）"
    timezone = ZoneInfo(timezone_name)
    return "\n".join(
        f"- [{datetime.fromtimestamp(record['ts'], timezone):%Y-%m-%d %H:%M}] {record['text']}"
        for record in summaries[-MAX_SUMMARIES:]
    )


DIGEST_IDLE_POLL_SECONDS = 60


class IdleDigestStop(threading.Event):
    """Signal shutdown with set(), then join() to wait for the polling thread."""

    def __init__(self, thread: threading.Thread) -> None:
        super().__init__()
        self._thread = thread

    def join(self, timeout: float | None = None) -> None:
        self._thread.join(timeout)


def start_idle_digest(
    core, *, is_busy: Callable[[], bool] | None = None, clock: Callable[[], int] | None = None,
    poll_seconds: float = DIGEST_IDLE_POLL_SECONDS, client=None,
) -> IdleDigestStop:
    """Start a daemon thread that digests once the log has been idle for SESSION_GAP_SECONDS.

    The thread never raises and stops when disabled or when ``stop_event.set()`` is called.
    Idleness is measured from the last raw-log message, never from process start.
    """
    now = clock if clock is not None else (lambda: int(time.time()))
    busy = is_busy if is_busy is not None else (lambda: False)

    def loop() -> None:
        while not stop_event.wait(poll_seconds):
            try:
                if digest_disabled_for(getattr(core, "config", None)):
                    return
                if busy():
                    continue
                raw_log = getattr(core, "raw_log", None)
                if raw_log is None:
                    return
                messages = raw_log.read_all()
                if not messages or now() - messages[-1].ts < SESSION_GAP_SECONDS:
                    continue
                if run_session_digest(core, client=client) == "disabled":
                    return
            except Exception:
                logger.warning("空闲近况摘要失败", exc_info=True)

    thread = threading.Thread(target=loop, name="session-digest-idle", daemon=True)
    stop_event = IdleDigestStop(thread)
    thread.start()
    return stop_event
