"""Thin LLBot OneBot v11 forward-WebSocket adapter for QQ messages."""

from __future__ import annotations

import hashlib
import json
import logging
import random
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from websockets.exceptions import ConnectionClosed, InvalidStatus

from app.capabilities import MEDIA_IN_AUDIO, MEDIA_IN_IMAGE, declared_capabilities
from app.cli_chat import build_snapshot_service, format_evict, format_history, format_prompt, format_search, format_stats
from app.commands import CommandRegistry, CommandSpec, build_default_registry
from app.core import CoreError, is_meta_bubble, split_bubbles
from app.llm import LLMError
from app.media import (
    AUDIO_UNAVAILABLE_PLACEHOLDER,
    QQ_FACE_PLACEHOLDER,
    MediaLibrary,
    is_local_media_ref,
    sniff_media,
)
from app.rawlog import RawLogError
from app.session import TurnCoordinator
from app.snapshot import SnapshotService

logger = logging.getLogger(__name__)

_TURN_ERROR = "刚才出了点问题，稍后再试"
_EXIT_DELAY = 0.5
_EXIT_NOTICE = "QQ 网关已停止"
# C4': indexed record kind -> OneBot v11 outbound segment type. Any other kind is unsupported
# and degrades to exactly one desensitized WARNING instead of reaching the protocol side.
_OUTBOUND_SEGMENT_TYPES = {"image": "image", "audio": "record"}


class QQGateway:
    """OneBot v11 WebSocket client which adapts QQ events to the core session."""

    def __init__(
        self,
        core,
        cfg,
        *,
        sleep=time.sleep,
        rng=None,
        ws_factory=None,
        downloader=None,
        snapshot_service: SnapshotService | None = None,
        media_library: MediaLibrary | None = None,
    ) -> None:
        self._core = core
        self._cfg = cfg
        self._sleep = sleep
        self._rng = rng if rng is not None else random.Random()
        self._downloader = downloader
        # C2a: QQ images are imported into the content-addressed library only while media is
        # enabled. A disabled config keeps the legacy URL-extension path, its ref shape and
        # the raw_logs byte sequence; nothing here touches the filesystem at construction.
        self._media_library = self._resolve_media_library(core, cfg, media_library)
        # Inbound (download/import into the library) and outbound (attachment segments) are
        # independent switches on top of the master ``media.enabled``. Both default to true, so
        # the default gateway is byte-identical to the previous single-switch behaviour.
        media_cfg = getattr(cfg, "media", None)
        self._inbound_media = bool(
            getattr(media_cfg, "enabled", False) and getattr(media_cfg, "inbound_enabled", True)
        )
        self._outbound_media = bool(
            getattr(media_cfg, "enabled", False) and getattr(media_cfg, "outbound_enabled", True)
        )
        self._stopped = False
        self._stop_event = threading.Event()
        self._stop_schedule_lock = threading.Lock()
        self._stop_scheduled = False
        self._ws = None
        self._ws_lock = threading.Lock()
        self._event_lock = threading.Lock()
        self._pending_target: tuple[str, int] | None = None
        # Keep the route until a barrier drains it: another same-target submit
        # may already be buffered when the previous callback clears pending.
        self._routing_target: tuple[str, int] | None = None
        self._pending_lock = threading.Lock()
        self._echo_seq = 0
        self._last_heartbeat: float | None = None

        if ws_factory is None:
            token = cfg.qq.onebot_access_token

            def default_ws_factory():
                from websockets.sync.client import connect

                headers = {"Authorization": f"Bearer {token}"} if token else None
                return connect(cfg.qq.onebot_ws_url, additional_headers=headers, max_size=None)

            self._ws_factory = default_ws_factory
        else:
            self._ws_factory = ws_factory

        # C4': the outbound media dispatch is wired only while media is enabled and a library
        # exists. In the closed state the coordinator is constructed exactly as before: no
        # callback, no dispatch, no extra IO and no log line.
        outbound_kwargs = (
            {"on_outbound_media": self._on_outbound_media}
            if self._media_library is not None and self._outbound_media
            else {}
        )
        self._coordinator = TurnCoordinator(
            core,
            base_window=cfg.qq.debounce_window,
            on_reply=self._on_reply,
            on_error=self._on_error,
            gate=getattr(core, "gate", None),
            inject=getattr(core, "inject", None),
            host=getattr(core, "mod_host", None),
            lifecycle=getattr(core, "lifecycle", None),
            media_library=self._media_library,
            **outbound_kwargs,
        )
        # The existing QQ entry point need not know about individual commands.
        if snapshot_service is None:
            workspace_root = getattr(core, "_workspace_root", None)
            if workspace_root is None:
                workspace_root = getattr(getattr(core, "mod_host", None), "_root", None)
            if workspace_root is None:
                memory_dir = getattr(getattr(cfg, "paths", None), "memory_dir", None)
                workspace_root = Path(memory_dir).resolve().parent if memory_dir else Path(__file__).resolve().parents[2]
            snapshot_service = build_snapshot_service(core, workspace_root)
        self._snapshot_service = snapshot_service
        self._commands: CommandRegistry = build_default_registry(self._handle_snapshot)
        logger.info("snapshot: %s", "已配置" if snapshot_service is not None and snapshot_service.is_configured else "未配置")

    @property
    def config(self):
        return self._core.config

    @property
    def media_library(self) -> MediaLibrary | None:
        """The library QQ images are imported into, or ``None`` while media is disabled."""
        return self._media_library

    @staticmethod
    def _resolve_media_library(core, cfg, injected: MediaLibrary | None) -> MediaLibrary | None:
        if not cfg.media.enabled:
            return None
        if injected is not None:
            return injected
        exposed = getattr(core, "media_library", None)
        if not isinstance(exposed, MediaLibrary):
            # Built without IO, using the same limits as the core assembler.
            exposed = MediaLibrary(
                cfg.paths.memory_dir,
                max_image_bytes=cfg.media.max_image_bytes, max_audio_bytes=cfg.media.max_audio_bytes,
                max_image_pixels=cfg.media.max_image_pixels, max_audio_seconds=cfg.media.max_audio_seconds,
            )
        return exposed

    @property
    def coordinator(self) -> TurnCoordinator:
        return self._coordinator

    @property
    def last_heartbeat(self) -> float | None:
        return self._last_heartbeat

    @staticmethod
    def _default_downloader(url: str, max_bytes: int) -> bytes:
        if urlsplit(url).scheme not in {"http", "https"}:
            raise ValueError("QQ image URL must use HTTP(S)")
        with urllib.request.urlopen(url, timeout=30) as response:
            data = response.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("QQ media exceeds download limit")
        return data

    def _download(self, url: str, max_bytes: int) -> bytes:
        if self._downloader is None:
            return self._default_downloader(url, max_bytes)
        data = self._downloader(url)
        if not isinstance(data, bytes):
            raise TypeError("downloader must return bytes")
        return data

    @staticmethod
    def _extension(url: str, data: bytes) -> str:
        path = urlsplit(url).path
        suffix = Path(path).suffix.lower()
        if suffix and len(suffix) <= 10 and suffix[1:].isalnum():
            return suffix
        if data.startswith(b"\xff\xd8\xff"):
            return ".jpg"
        if data.startswith(b"\x89PNG"):
            return ".png"
        if data.startswith(b"GIF8"):
            return ".gif"
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return ".webp"
        return ".bin"

    def _save_image(self, url: str) -> str | None:
        try:
            data = self._download(url, self._cfg.media.max_image_bytes)
            library = self._media_library if self._inbound_media else None
            if library is not None:
                # MediaLibrary also accepts audio; reject it before importing a QQ image segment.
                if sniff_media(data).kind != "image":
                    raise ValueError("QQ image payload must be an image")
                return library.import_bytes(data, source="qq").path
            memory_dir = Path(self._cfg.paths.memory_dir)
            date = datetime.now(ZoneInfo(self._cfg.timezone)).strftime("%Y-%m-%d")
            digest = hashlib.sha256(data).hexdigest()[:12]
            destination = memory_dir / "media" / date / f"{digest}{self._extension(url, data)}"
            destination.parent.mkdir(parents=True, exist_ok=True)
            if not destination.exists():
                destination.write_bytes(data)
            return destination.relative_to(memory_dir.parent).as_posix()
        except Exception:
            # Downloader errors may contain the URL, its credentials, or an encoded payload.
            logger.warning("failed to save QQ image")
            return None

    def _save_record(self, url: str) -> str | None:
        """Download one QQ voice segment and store the untouched original via MediaLibrary.

        C2b: the size is taken from the HTTP response bytes only — the segment's ``file_size``
        and every other remote field are untrusted and never consulted. The format is decided by
        magic inside ``MediaLibrary.import_qq_record``, which returns a canonical ``source="qq"``
        reference for compliant audio and an unreadable, non-billable ``.bin`` reference for
        SILK / unknown magic / over-limit / undecodable payloads. Nothing is written here: no
        file, no description, no index row, and no URL, rkey or payload ever reaches the refs,
        the index or the logs.
        """
        library = self._media_library if self._inbound_media else None
        if library is None:
            return None
        try:
            data = self._download(url, self._cfg.media.max_audio_bytes)
            return library.import_qq_record(data)
        except Exception:
            # Downloader/library errors may contain the URL, its credentials, or an encoded payload.
            logger.warning("failed to save QQ record")
            return None

    @staticmethod
    def _message_text(message) -> str:
        if isinstance(message, list):
            parts = []
            for segment in message:
                if not isinstance(segment, dict) or segment.get("type") != "text":
                    continue
                data = segment.get("data")
                if isinstance(data, dict):
                    value = data.get("text")
                    if isinstance(value, str):
                        parts.append(value)
            return "".join(parts)
        if isinstance(message, str):
            return message
        return ""

    def _handle_media(self, message) -> tuple[list[str], str, bool]:
        """Return ``(media refs, face placeholder text, record degraded)`` for one message.

        Only declared inputs reach the library. QQ faces follow image capability but
        contribute text only. With inbound media off, only legacy image downloads remain.

        A declared ``record`` segment that yields no ref sets the third element:
        the turn must still be submitted and the shared ``AUDIO_UNAVAILABLE_PLACEHOLDER`` must
        reach the model through the coordinator's ``media_note`` channel — never through
        ``raw_logs`` and never as a second placeholder. Exactly one desensitized WARNING is
        logged for it (inside ``_save_record`` for a failed download, here for a missing URL).
        """
        media: list[str] = []
        faces: list[str] = []
        record_degraded = False
        if not isinstance(message, list):
            return media, "", record_degraded
        capabilities = declared_capabilities(self._cfg) if self._inbound_media else frozenset()
        for segment in message:
            if not isinstance(segment, dict):
                continue
            kind = segment.get("type")
            data = segment.get("data")
            if kind == "face":
                if (
                    MEDIA_IN_IMAGE in capabilities and isinstance(data, dict) and "id" in data
                ):
                    faces.append(QQ_FACE_PLACEHOLDER)
                continue
            if kind == "record":
                if MEDIA_IN_AUDIO not in capabilities:
                    continue
                url = data.get("url") if isinstance(data, dict) else None
                if not isinstance(url, str) or not url:
                    # Degraded voice: no ref, but the turn still runs and the model is told.
                    logger.warning("QQ record has no usable URL")
                    record_degraded = True
                    continue
                saved = self._save_record(url)
                if saved is not None:
                    media.append(saved)
                else:
                    # _save_record already logged exactly one desensitized WARNING.
                    record_degraded = True
                continue
            if kind != "image" or not isinstance(data, dict):
                continue
            if self._inbound_media and MEDIA_IN_IMAGE not in capabilities:
                continue
            url = data.get("url")
            if not isinstance(url, str) or not url:
                logger.info("QQ image has no URL")
                continue
            saved = self._save_image(url)
            if saved is not None:
                media.append(saved)
        return media, "".join(faces), record_degraded

    @staticmethod
    def _contains_encoded(value: str) -> bool:
        return "data:" in value or "base64," in value

    def handle_event(self, raw: str) -> None:
        try:
            event = json.loads(raw)
        except (TypeError, ValueError):
            logger.warning("invalid OneBot event JSON")
            return
        if not isinstance(event, dict):
            logger.warning("invalid OneBot event: expected object")
            return

        if event.get("post_type") == "meta_event":
            self._last_heartbeat = time.monotonic()
            return
        if event.get("post_type") != "message":
            if "echo" in event:
                logger.debug("received OneBot action response: retcode=%s", event.get("retcode"))
            return

        with self._event_lock:
            if not self._stopped:
                self._handle_message(event)

    @staticmethod
    def _read_id(event: dict, field: str) -> int | None:
        value = event.get(field)
        if type(value) in (int, str):
            try:
                return int(value)
            except ValueError:
                pass
        logger.warning("OneBot message has invalid %s", field)
        return None

    def _handle_message(self, event: dict) -> None:
        message_type = event.get("message_type")
        if message_type not in ("private", "group"):
            return
        user_id = self._read_id(event, "user_id")
        if user_id is None:
            return

        qq = self._cfg.qq
        if message_type == "private":
            group_id = None
            target_id = user_id
            allowed = qq.allow_private and (not qq.admin_user_ids or user_id in qq.admin_user_ids)
        else:
            group_id = self._read_id(event, "group_id")
            if group_id is None:
                return
            target_id = group_id
            allowed = group_id in qq.allow_group_ids

        message = event.get("message")
        if not allowed:
            incoming = event.get("raw_message")
            length = len(incoming if isinstance(incoming, str) else self._message_text(message))
            logger.info(
                "QQ message rejected by allowlist: user_id=%s group_id=%s text_length=%s",
                user_id,
                group_id,
                length,
            )
            return

        text = self._message_text(message).strip()
        media, faces, record_degraded = self._handle_media(message)
        if self._contains_encoded(text):
            logger.warning("rejecting encoded QQ message text")
            text = ""
        # Face markers are plain text, so an enabled face-only message is still submitted.
        text += faces
        clean_media = []
        for item in media:
            if self._contains_encoded(item):
                logger.warning("rejecting encoded QQ media path")
            else:
                clean_media.append(item)
        media = clean_media
        if text == "" and not media and not record_degraded:
            return

        target = (message_type, target_id)
        if text.startswith("/") and (is_admin := user_id in qq.admin_user_ids):
            self._coordinator.barrier()
            with self._pending_lock:
                self._pending_target = self._routing_target = None
            self._send(target, self._handle_command(target, text, is_admin=is_admin))
            return

        # One coordinator can batch messages, but must not mix destinations.
        with self._pending_lock:
            switching_target = self._routing_target not in (None, target)
        if switching_target:
            self._coordinator.barrier()
        with self._pending_lock:
            self._pending_target = self._routing_target = target
        # C2b: a degraded voice segment never enters raw_logs; the shared placeholder rides on
        # the request-only media_note channel so the model knows the audio was not sent.
        self._coordinator.submit(
            text, media if media else None,
            media_note=AUDIO_UNAVAILABLE_PLACEHOLDER if record_degraded else "",
        )

    def _handle_command(self, target: tuple[str, int], text: str, *, is_admin: bool = False) -> str:
        command, *arguments = text.split(maxsplit=1)
        argument = arguments[0] if arguments else ""
        try:
            if command == "/stats":
                return format_stats(self._core.stats())
            if command == "/search":
                if not argument:
                    return "用法：/search <关键词>"
                return format_search(self._core.search(argument))
            if command == "/history":
                if not argument:
                    limit = 20
                else:
                    try:
                        limit = int(argument)
                    except ValueError:
                        return "用法：/history [正整数]，默认 20"
                    if limit < 1:
                        return "用法：/history [正整数]，默认 20"
                return format_history(self._core.history(min(limit, 500)), self._cfg.timezone)
            if command == "/prompt":
                return format_prompt(self._core.prompt_preview())
            if command == "/evict":
                return format_evict(self._core.evict(force=True))
            if command in {"/exit", "/quit"}:
                self._send(target, _EXIT_NOTICE)
                self._schedule_stop()
                return ""
            spec = self._commands.get(command)
            if spec is not None:
                return self._dispatch(spec, target, argument)
            if is_admin:
                dispatch = getattr(getattr(self._core, "mod_host", None), "dispatch_mod_command", None)
                if callable(dispatch):
                    # A Mod can enqueue a host turn before dispatch returns. Keep its
                    # destination until the next command or target switch drains it.
                    with self._pending_lock:
                        self._routing_target = target
                    response = dispatch(command, argument, is_admin=is_admin)
                    if response is not None:
                        return response
            return f"未知命令：{command}"
        except (CoreError, LLMError, RawLogError):
            logger.warning("QQ command failed: %s", command, exc_info=True)
            return _TURN_ERROR

    def _dispatch(self, spec: CommandSpec, target: tuple[str, int], argument: str) -> str:
        if spec.name == "/snapshot":
            return self._handle_snapshot(argument, target=target)
        return spec.handler(argument)

    def _handle_snapshot(self, argument: str, *, target: tuple[str, int] | None = None) -> str:
        argument = argument.strip().lower()
        if argument not in {"dry", ""}:
            return "用法：/snapshot [dry]"
        service = self._snapshot_service
        if service is None:
            return "未配置：缺少 data/snapshot.json"
        if target is None:
            return service.run(argument == "dry")

        acknowledged = threading.Event()

        def on_done(text: str) -> None:
            acknowledged.wait()
            self._send(target, text)

        try:
            receipt = service.run(argument == "dry", on_done=on_done)
            if receipt != "快照生成中…":
                return receipt
            # As with /exit, the handler can send the receipt directly. Only
            # release the completion callback after sending it to this target.
            self._send(target, receipt)
            return ""
        except Exception:
            logger.warning("snapshot: 无法执行指令")
            return _TURN_ERROR
        finally:
            acknowledged.set()

    def _send_locked(
        self, target: tuple[str, int], text: str, *, segments: list[dict] | None = None,
    ) -> None:
        """Send one action with _ws_lock held by the caller.

        ``segments`` (C4') sends a OneBot message-segment array instead of plain text. The
        plain-text path keeps its pre-C4' payload and log lines byte-identical; the media path
        never logs a path, a caption, an exception detail or a traceback.
        """
        media = segments is not None
        message = segments if media else text
        if not message:
            return
        ws = self._ws
        if ws is None:
            if media:
                logger.warning("cannot send QQ media: WebSocket is not connected")
                return
            logger.warning("cannot send QQ reply: WebSocket is not connected")
            return
        message_type, target_id = target
        if message_type == "private":
            action = "send_private_msg"
            params = {"user_id": target_id, "message": message}
        else:
            action = "send_group_msg"
            params = {"group_id": target_id, "message": message}
        self._echo_seq += 1
        if media:
            try:
                payload = json.dumps(
                    {"action": action, "params": params, "echo": str(self._echo_seq)},
                    ensure_ascii=False,
                )
                ws.send(payload)
            except Exception:
                # Exactly one desensitized WARNING: no path, no caption, no exception detail.
                logger.warning("failed to send QQ media segment")
            return
        payload = json.dumps(
            {"action": action, "params": params, "echo": str(self._echo_seq)},
            ensure_ascii=False,
        )
        try:
            ws.send(payload)
        except Exception:
            logger.warning("failed to send QQ reply", exc_info=True)

    def _send(self, target: tuple[str, int], text: str, *, segments: list[dict] | None = None) -> None:
        with self._ws_lock:
            self._send_locked(target, text, segments=segments)

    def _schedule_stop(self) -> None:
        with self._stop_schedule_lock:
            if self._stop_scheduled:
                return
            self._stop_scheduled = True
        threading.Thread(target=self._delayed_stop, name="qq-exit", daemon=True).start()

    def _delayed_stop(self) -> None:
        try:
            self._sleep(_EXIT_DELAY)
        except Exception:
            logger.exception("delayed QQ gateway stop sleep failed")
        try:
            self.stop()
        except Exception:
            logger.exception("delayed QQ gateway stop failed")

    def _on_reply(self, raw: str) -> None:
        with self._pending_lock:
            target = self._pending_target or self._routing_target
        if target is None:
            logger.warning("received QQ reply without a pending target")
            return
        qq = self._cfg.qq
        try:
            # B6 last line of defence: the core already filtered guarded replies, but a bubble
            # that still carries internal-narration markers must never reach the protocol side.
            bubbles = [bubble for bubble in split_bubbles(raw) if not is_meta_bubble(bubble)]
            if not bubbles:
                logger.error("all outgoing bubbles were dropped by the meta guard; nothing sent")
                return
            with self._ws_lock:
                for index, bubble in enumerate(bubbles):
                    if index:
                        delay = min(qq.reply_delay_max, qq.reply_delay_base + qq.reply_delay_per_char * len(bubble))
                        delay *= 1 + (self._rng.random() - 0.5) * 0.4
                        self._sleep(delay)
                    self._send_locked(target, bubble)
        finally:
            with self._pending_lock:
                self._pending_target = None

    def _outbound_segments(self, refs) -> list[dict]:
        """Resolve an outbound envelope into OneBot media segments from index metadata only.

        No media file is ever opened here: the refs are resolved through the gateway's own
        ``MediaLibrary.lookup_many`` and mapped by ``record.kind``. Every rejection — a
        non-tuple envelope, an over-limit envelope, a lookup failure, a missing or aliased
        record, an unsupported kind or a non-local reference — degrades to exactly one
        desensitized WARNING that carries no path, no caption and no payload.
        """
        library = self._media_library if self._outbound_media else None
        if library is None:
            return []
        if type(refs) is not tuple:
            logger.warning("outbound QQ media envelope rejected")
            return []
        limit = getattr(self._cfg.media, "max_items", None)
        if type(limit) is int and len(refs) > limit:
            logger.warning("outbound QQ media exceeds the item limit")
            return []
        try:
            indexed = library.lookup_many(refs)
        except Exception:
            logger.warning("outbound QQ media lookup failed")
            return []
        segments: list[dict] = []
        for ref in refs:
            try:
                if type(ref) is not str or not is_local_media_ref(ref):
                    raise ValueError
                record = indexed.get(ref)
                if record is None or record.path != ref:
                    raise ValueError
                segment_type = _OUTBOUND_SEGMENT_TYPES.get(record.kind)
                if segment_type is None:
                    raise ValueError
                # Local absolute path only: never Base64, never a URL, never a credential.
                file_value = str((library.memory_dir / record.path).absolute())
                if self._contains_encoded(file_value) or "://" in file_value:
                    raise ValueError
            except Exception:
                logger.warning("outbound QQ media segment dropped")
                continue
            segments.append({"type": segment_type, "data": {"file": file_value}})
        return segments

    def _on_outbound_media(self, text: str, refs, target: tuple[str, int] | None = None) -> None:
        """C4': deliver one committed attachment envelope — caption bubbles first, then media.

        Wired only while media is enabled, so the closed state never reaches this method and
        keeps the legacy reply path with no dispatch, no IO and no log line. Each media segment
        is its own action: a failed send never drops the segments behind it and never breaks
        the main reply chain.
        """
        if self._media_library is None or not self._outbound_media:
            return
        if target is None:
            with self._pending_lock:
                target = self._pending_target or self._routing_target
        if target is None:
            logger.warning("received QQ outbound media without a pending target")
            return
        qq = self._cfg.qq
        segments = self._outbound_segments(refs)
        bubbles = [bubble for bubble in split_bubbles(text) if not is_meta_bubble(bubble)]
        with self._ws_lock:
            for index, bubble in enumerate(bubbles):
                if index:
                    delay = min(qq.reply_delay_max, qq.reply_delay_base + qq.reply_delay_per_char * len(bubble))
                    delay *= 1 + (self._rng.random() - 0.5) * 0.4
                    self._sleep(delay)
                self._send_locked(target, bubble)
            if segments:
                # One desensitized WARNING for the whole batch while disconnected, never one
                # per segment; a connected socket sends each segment as its own action.
                if self._ws is None:
                    logger.warning("cannot send QQ media: WebSocket is not connected")
                else:
                    for segment in segments:
                        self._send_locked(target, "", segments=[segment])

    def _on_error(self, message: str) -> None:
        logger.warning("turn failed: %s", message)
        with self._pending_lock:
            target = self._pending_target or self._routing_target
        if target is not None:
            self._send(target, _TURN_ERROR)
        with self._pending_lock:
            self._pending_target = None

    def _recv_loop(self, ws) -> None:
        while not self._stop_event.is_set():
            try:
                raw = ws.recv()
                self.handle_event(raw)
            except (ConnectionClosed, OSError):
                logger.info("onebot receive loop closed")
                return
            except Exception:
                logger.exception("onebot receive loop failed")
                return

    def run(self) -> int:
        attempt = 0
        while not self._stopped:
            try:
                ws = self._ws_factory()
            except Exception as exc:
                if isinstance(exc, InvalidStatus):
                    code = getattr(getattr(exc, "response", None), "status_code", None)
                    if code in {401, 403}:
                        logger.error("onebot handshake rejected: %s", code)
                        return 2
                    logger.warning("onebot handshake failed: HTTP %s", code)
                else:
                    logger.warning("connect failed (attempt %d): %s", attempt, exc)
                if not self._stopped:
                    # Clamp the exponent too: repeated failures cannot grow it indefinitely.
                    delay = min(60, 2 ** min(attempt, 6))
                    logger.info("retrying OneBot connection in %s seconds", delay)
                    self._sleep(delay)
                    attempt += 1
                continue
            attempt = 0
            with ws:
                with self._ws_lock:
                    self._ws = ws
                logger.info("onebot connected")
                try:
                    receiver = threading.Thread(
                        target=self._recv_loop, args=(ws,), name="qq-recv", daemon=True,
                    )
                    receiver.start()
                    # A peer disconnect must also wake run(), without marking it stopped.
                    receiver.join()
                finally:
                    with self._ws_lock:
                        self._ws = None
                    logger.info("onebot disconnected")
        return 0

    def stop(self) -> None:
        self._stopped = True
        self._stop_event.set()
        # Let a handler that passed the stopped check finish submitting before closing.
        with self._event_lock:
            pass
        self._coordinator.close()
        ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                logger.warning("failed to close OneBot WebSocket", exc_info=True)
