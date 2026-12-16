"""C4' Stage 3：出站媒体落盘后的离线快照回归（媒体原件永不进快照）。

范围（Stage 3 快照隔离）：
* 用**真实** ``MediaService`` + 假输出后端，把图片与语音原件落到 ``tmp_path`` 下的
  ``memory/media/``（宿主落盘，mod 不写 ``memory/``、``data/``）；
* 经**既有** ``core.commit(ctx, reply, media_refs=...)`` 追加 assistant 行；
* 用**真实** ``SnapshotService`` 做一次 dry-run 导出（``FakeGit``，绝不真实推送、绝不联网、
  绝不触碰生产 ``memory/`` 与 ``data/``）。

断言：快照内没有任何媒体原件（字节与 Base64 均不出现）；``media-manifest.json`` 只保留既有
允许的元数据（path / bytes / sha256 / msg_id / ts / references）；``manifest["media"]
["includes_original"]`` 恒为 ``False``；``raw_logs``、``config/``、``modsdata/`` 不被媒体原件
污染；任何位置都不出现运行期拼接的 URL 凭据哨兵。既有快照元数据契约（合法路径与摘要）保持
不变，本文件不要求移除它们。
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import struct
import sys
import wave
import zlib
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from app import cli_chat
from app.capabilities import MEDIA_OUT_IMAGE, MEDIA_OUT_TTS
from app.config import load_config
from app.context_builder import ContextBuilder
from app.core import CompanionCore, CoreError
from app.embedder import FakeEmbedder
from app.llm import FakeClient
from app.media import MediaLibrary, is_local_media_ref
from app.media_service import MediaCapabilityError, MediaService
from app.memory_pager import MemoryPager
from app.mod_host import BackendRegistry
from app.rawlog import RawLog
from app.retrieval import Retriever
from app.snapshot import SnapshotConfig, SnapshotMetadata, SnapshotService
from app.store import Store
from tests.test_snapshot import FakeGit

_NOW = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
_TS = 1767225600  # 2026-01-01T00:00:00Z
_SNAPSHOT_CONFIG = SnapshotConfig("https://example.invalid/test/snapshots.git", "main")

# 凭据/载荷哨兵一律运行期拼接，避免出现形态字面量。
_MARKER = "c4-private-original-" + "marker"
_SECRET = "sk-" + "privateSentinelValue1234"
_URL = "https://example.invalid/media?" + "rkey" + "=" + _SECRET
_FORBIDDEN_TEXT = (_MARKER, _SECRET, "rkey" + "=", "base64,")


def _png() -> bytes:
    """一张结构合法、且带有可检索私有标记的最小 PNG。"""

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload))

    header = struct.pack(">IIBBBBB", 2, 1, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"tEXt", b"note\0" + _MARKER.encode("ascii") + b"x" * 1024)
            + chunk(b"IDAT", zlib.compress(bytes(7))) + chunk(b"IEND", b""))


def _wav() -> bytes:
    """一段结构合法、且带有可检索私有标记的最小单声道 WAV。"""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setparams((1, 1, 8000, 0, "NONE", "not compressed"))
        audio.writeframes(_MARKER.encode("ascii").ljust(16000, b"\0"))
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def _fake_av(monkeypatch):
    """音频时长保持离线：受控 PyAV 替身，绝不加载真实解码器。"""
    stream = SimpleNamespace(duration=1600, time_base=Fraction(1, 8000))

    @contextmanager
    def open_buffer(buffer, *, mode, format, options):
        assert mode == "r" and options == {"protocol_whitelist": "none"}
        yield SimpleNamespace(streams=SimpleNamespace(audio=[stream], video=[]), duration=1600)

    monkeypatch.setitem(sys.modules, "av", SimpleNamespace(open=open_buffer, time_base=1000000))


@pytest.fixture
def repo(tmp_path, example_yaml_path):
    """一个与快照导出布局一致的隔离仓库根：memory/ + data/ + config/ + modsdata/。"""
    root = tmp_path / "repo"
    memory = root / "memory"
    memory.mkdir(parents=True)
    (memory / "SOUL.md").write_text("静态角色", encoding="utf-8")
    (memory / "USER.md").write_text("静态档案", encoding="utf-8")
    (root / "config" / "mods").mkdir(parents=True)
    (root / "config" / "mods" / "a.yaml").write_text("mode: example\n", encoding="utf-8")
    (root / "modsdata" / "a").mkdir(parents=True)
    (root / "modsdata" / "a" / "state.json").write_text("{}\n", encoding="utf-8")

    cfg = load_config(example_yaml_path, repo_root=root)
    cfg = replace(cfg, media=replace(cfg.media, enabled=True),
                  mod_host=replace(cfg.mod_host, enabled=True))

    def clock() -> int:
        return _TS

    with Store(root / "data" / "episodic.db", categories=cfg.pager.categories, clock=clock) as store:
        store.insert("离线快照样本", np.ones(4, dtype=np.float32) / 2)
        assert (root / "data" / "episodic.db-wal").exists()
        raw_log = RawLog(memory / "raw_logs.jsonl", clock=clock)
        retriever = Retriever(store=store, embedder=FakeEmbedder(8), retrieval_cfg=cfg.retrieval, clock=clock)
        context_builder = ContextBuilder(
            raw_log=raw_log, store=store, retriever=retriever, memory_dir=memory,
            timezone_name=cfg.timezone, clock=clock,
        )
        core = CompanionCore(
            config=cfg, raw_log=raw_log, store=store, retriever=retriever,
            context_builder=context_builder, client=FakeClient(("ok",)),
            pager=MemoryPager(
                raw_log=raw_log, store=store, embedder=FakeEmbedder(8), client=FakeClient(("[]",)),
                config=cfg, clock=clock, purify_instruction=cli_chat.PURIFY_INSTRUCTION,
            ),
            purify_client=FakeClient(("[]",)), clock=clock,
        )
        yield SimpleNamespace(root=root, memory=memory, cfg=cfg, core=core, raw_log=raw_log, store=store)


def _media_service(cfg, memory: Path, *, outputs: dict[str, bytes], library_factory=None):
    """真实 MediaService + 假输出后端；后端只回字节，从不触网、从不写 memory/ 以外。"""
    registry = BackendRegistry()
    for name, payload in outputs.items():
        assert registry.register(name, lambda payload=payload: (lambda argument: payload)) is True
    factory = library_factory if library_factory is not None else (
        lambda: MediaLibrary(memory, clock=lambda: _TS)
    )
    return MediaService(config=cfg, registry=registry, library_factory=factory)


def _export(root: Path) -> Path:
    """真实 SnapshotService 的 dry-run 导出；FakeGit 保证零真实推送。"""
    service = SnapshotService(root, config=_SNAPSHOT_CONFIG, clock=lambda: _NOW,
                              subprocess_runner=FakeGit(), metadata=SnapshotMetadata())
    reply = service.run_sync(True)
    assert reply.startswith("dry-run 完成："), reply
    # SnapshotService 自己 resolve 根目录，导出路径必须按同一口径计算。
    return (Path(root).resolve() / "data" / "snapshot-repo" / "snapshots"
            / _NOW.strftime("%Y%m%d-%H%M%S"))


def _assert_no_original(text: str, data: bytes, original: bytes, where: str) -> None:
    assert original not in data, f"媒体原件泄漏到 {where}"
    assert base64.b64encode(original) not in data, f"媒体原件 Base64 泄漏到 {where}"
    for marker in _FORBIDDEN_TEXT:
        assert marker not in text, f"载荷/凭据哨兵 {marker!r} 出现在 {where}"


def test_outbound_media_originals_never_reach_the_snapshot(repo):
    image, audio = _png(), _wav()
    service = _media_service(repo.cfg, repo.memory,
                             outputs={MEDIA_OUT_IMAGE: image, MEDIA_OUT_TTS: audio})

    # 1) 宿主落盘：出站原件由宿主写入 memory/media/，引用是安全本地路径。
    image_ref = service.render("画一张图 " + _URL)
    audio_ref = service.speak("念一句话 " + _URL)
    assert is_local_media_ref(image_ref) and image_ref.endswith(".png")
    assert is_local_media_ref(audio_ref) and audio_ref.endswith(".wav")
    assert (repo.memory / image_ref).read_bytes() == image
    assert (repo.memory / audio_ref).read_bytes() == audio
    assert {p.relative_to(repo.memory).as_posix() for p in (repo.memory / "media").rglob("*")
            if p.is_file()} == {image_ref, audio_ref, "media/index.jsonl"}

    # 2) 记账：经既有 core.commit(media_refs=...) 追加 assistant 行（只存本地路径）。
    repo.core.ingest_user("给我一张图和一段语音")
    reply = repo.core.commit(None, "好的，这是图片和语音", media_refs=[image_ref, audio_ref])
    assert reply == "好的，这是图片和语音"
    rows = repo.raw_log.read_all()
    assert [row.role for row in rows] == ["user", "assistant"]
    assert rows[-1].media_refs == (image_ref, audio_ref)

    raw_bytes = repo.raw_log.path.read_bytes()
    raw_text = raw_bytes.decode("utf-8")
    for original in (image, audio):
        _assert_no_original(raw_text, raw_bytes, original, "memory/raw_logs.jsonl")

    # 3) 导出：媒体原件永不进快照。
    snapshot = _export(repo.root)
    files = {p.relative_to(snapshot).as_posix() for p in snapshot.rglob("*") if p.is_file()}
    assert files == {
        "persona/SOUL.md", "persona/USER.md", "logs/raw_logs.jsonl", "db/episodic.sqlite",
        "media-manifest.json", "manifest.json", "config/mods/a.yaml", "modsdata/a/state.json",
    }
    assert not [p for p in snapshot.rglob("*") if p.suffix.lower() in {".png", ".wav", ".bin"}]
    for path in snapshot.rglob("*"):
        if not path.is_file():
            continue
        data = path.read_bytes()
        text = data.decode("utf-8", errors="ignore")
        for original in (image, audio):
            _assert_no_original(text, data, original, f"快照文件 {path.name}")

    # 4) 媒体清单只保留既有允许的元数据（路径/大小/摘要/引用），不含原件内容。
    media_manifest = json.loads((snapshot / "media-manifest.json").read_text(encoding="utf-8"))
    by_path = {item["path"]: item for item in media_manifest}
    assert set(by_path) == {"memory/" + image_ref, "memory/" + audio_ref, "memory/media/index.jsonl"}
    assistant_msg_id = rows[-1].msg_id
    for ref, original in ((image_ref, image), (audio_ref, audio)):
        item = by_path["memory/" + ref]
        assert set(item) == {"path", "bytes", "sha256", "msg_id", "ts", "references"}
        assert item["bytes"] == len(original)
        assert item["sha256"] == hashlib.sha256(original).hexdigest()
        assert item["msg_id"] == assistant_msg_id and item["ts"] == _TS
        assert item["references"] == [{"msg_id": assistant_msg_id, "ts": _TS}]
    index_item = by_path["memory/media/index.jsonl"]
    assert set(index_item) == {"path", "bytes", "sha256", "msg_id", "ts", "references"}
    assert index_item["references"] == [] and index_item["msg_id"] is None

    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["media"] == {
        "count": len(media_manifest), "includes_original": False,
        "refs": [item["path"] for item in media_manifest],
    }
    assert manifest["secrets_scan"]["clean"] is True
    assert manifest["raw_logs"] == {
        "lines": 2, "first_msg_id": 1, "last_msg_id": assistant_msg_id,
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
    }

    # 5) config/ 与 modsdata/ 不被媒体原件污染。
    for directory in (repo.root / "config", repo.root / "modsdata"):
        for path in directory.rglob("*"):
            if not path.is_file():
                continue
            data = path.read_bytes()
            text = data.decode("utf-8", errors="ignore")
            for original in (image, audio):
                _assert_no_original(text, data, original, f"{directory.name}/{path.name}")


def test_commit_refuses_base64_media_refs(repo):
    encoded = base64.b64encode(_png()).decode("ascii")
    with pytest.raises(CoreError):
        repo.core.commit(None, "回复", media_refs=["data:image/png;base64," + encoded])
    assert repo.raw_log.read_all() == []
    assert not repo.raw_log.path.exists()


@pytest.mark.parametrize("disabled", [
    {"media": False},
    {"mod_host": False},
    {"media": False, "mod_host": False},
])
def test_disabled_host_exports_no_media_and_touches_nothing(repo, caplog, disabled):
    cfg = repo.cfg
    if not disabled.get("media", True):
        cfg = replace(cfg, media=replace(cfg.media, enabled=False))
    if not disabled.get("mod_host", True):
        cfg = replace(cfg, mod_host=replace(cfg.mod_host, enabled=False))

    def library_factory():
        raise AssertionError("关闭态不得构造媒体库")

    service = _media_service(cfg, repo.memory, outputs={MEDIA_OUT_IMAGE: _png(), MEDIA_OUT_TTS: _wav()},
                             library_factory=library_factory)
    caplog.set_level(logging.DEBUG)
    caplog.clear()
    assert service.has(MEDIA_OUT_IMAGE) is False and service.has(MEDIA_OUT_TTS) is False
    assert not (repo.memory / "media").exists()
    assert caplog.records == []

    repo.core.ingest_user("普通一轮")
    assert repo.core.commit(None, "普通回复") == "普通回复"
    rows = repo.raw_log.read_all()
    assert rows[-1].media_refs == ()

    snapshot = _export(repo.root)
    assert not (repo.memory / "media").exists()
    assert json.loads((snapshot / "media-manifest.json").read_text(encoding="utf-8")) == []
    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["media"] == {"count": 0, "includes_original": False, "refs": []}
    assert {p.relative_to(snapshot).as_posix() for p in snapshot.rglob("*") if p.is_file()} == {
        "persona/SOUL.md", "persona/USER.md", "logs/raw_logs.jsonl", "db/episodic.sqlite",
        "media-manifest.json", "manifest.json", "config/mods/a.yaml", "modsdata/a/state.json",
    }
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


def test_missing_backend_keeps_snapshot_clean(repo, caplog):
    """无注册后端 = 无输出能力：硬调抛异常且恰 1 条 ERROR，快照侧零媒体。"""
    service = _media_service(repo.cfg, repo.memory, outputs={})
    caplog.set_level(logging.DEBUG)
    caplog.clear()
    assert service.has(MEDIA_OUT_IMAGE) is False

    with pytest.raises(MediaCapabilityError):
        service.render("画一张图 " + _URL)
    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert len(errors) == 1
    message = errors[0].getMessage()
    assert MEDIA_OUT_IMAGE in message
    for marker in _FORBIDDEN_TEXT:
        assert marker not in caplog.text
    assert not (repo.memory / "media").exists()

    repo.core.ingest_user("普通一轮")
    repo.core.commit(None, "普通回复")
    snapshot = _export(repo.root)
    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["media"] == {"count": 0, "includes_original": False, "refs": []}
