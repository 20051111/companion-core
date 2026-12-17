"""C3：内核短描述只增落盘 ``memory/media/descriptions.jsonl``。

钉死四条：
1. 只增——新记录只能追加在末尾，既有行一个字节都不改；
2. 字段确定性——固定六个字段、``source=kernel``、``note`` 固定含「机器生成，非原文」；
3. 绝不写入 Base64 / 媒体原件字节，也绝不写入用户事实语义；
4. 读取容错——损坏行、非 UTF-8、非预期字段一律跳过，绝不抛异常。
"""

from __future__ import annotations

import json
import threading

import pytest

from app.media_descriptions import (
    MACHINE_GENERATED_NOTE,
    MAX_TEXT_CHARS,
    PURIFY_MEDIA_PLACEHOLDER,
    RECORD_FIELDS,
    SOURCE_KERNEL,
    MediaDescriptionError,
    MediaDescriptionLog,
    descriptions_path,
    render_purify_media_line,
)

BASE64_PREFIX = "data:image/png;base64," + "QUJD"


def _log(tmp_path, **kwargs):
    return MediaDescriptionLog(tmp_path, **kwargs)


def _lines(log):
    return [line for line in log.path.read_text(encoding="utf-8").splitlines() if line]


def test_path_is_fixed_under_memory_media(tmp_path):
    log = _log(tmp_path)
    assert log.path == tmp_path / "media" / "descriptions.jsonl"
    assert log.path == descriptions_path(tmp_path)
    # 只读路径时不得创建任何目录或文件。
    assert not (tmp_path / "media").exists()


def test_append_is_append_only_and_keeps_existing_lines(tmp_path):
    log = _log(tmp_path, clock=lambda: 1765121400)
    first = log.append(ref="media/a.png", kind="image", text="一张白底截图")
    before = log.path.read_bytes()
    second = log.append(ref="media/b.wav", kind="audio", text="一段 3 秒语音")

    after = log.path.read_bytes()
    assert after.startswith(before)  # 既有行一个字节都没动
    assert len(after) > len(before)
    assert [record.ref for record in log.read_all()] == [first.ref, second.ref]
    assert len(_lines(log)) == 2
    # 每一行都是单行 JSON 对象。
    for line in _lines(log):
        assert isinstance(json.loads(line), dict)
    assert log.path.read_text(encoding="utf-8").endswith("\n")


def test_record_fields_are_deterministic_and_machine_generated(tmp_path):
    log = _log(tmp_path, clock=lambda: 1765121400)
    record = log.append(ref="media/a.png", kind="image", text="一张白底截图")
    (line,) = _lines(log)
    payload = json.loads(line)

    assert tuple(payload) == RECORD_FIELDS
    assert payload == {
        "ref": "media/a.png", "kind": "image", "ts": 1765121400,
        "source": SOURCE_KERNEL, "text": "一张白底截图", "note": MACHINE_GENERATED_NOTE,
    }
    assert "机器生成，非原文" in payload["note"]
    assert record.as_dict() == payload
    # 记录里没有任何“用户事实”字段。
    assert set(payload) == set(RECORD_FIELDS)


def test_append_rejects_invalid_values(tmp_path):
    log = _log(tmp_path, clock=lambda: 1)
    bad_texts = [
        None, 42, b"bytes", "", "   ", "第一行\n第二行", "回车\r", "tab\t分隔",
        "x" * (MAX_TEXT_CHARS + 1), BASE64_PREFIX, "lone \ud800 surrogate",
    ]
    for bad in bad_texts:
        with pytest.raises(MediaDescriptionError):
            log.append(ref="media/a.png", kind="image", text=bad)
    for bad_ref in [None, 7, "", "media/\na.png", BASE64_PREFIX]:
        with pytest.raises(MediaDescriptionError):
            log.append(ref=bad_ref, kind="image", text="ok")
    for bad_kind in [None, 7, "", "image\n", "k" * 64]:
        with pytest.raises(MediaDescriptionError):
            log.append(ref="media/a.png", kind=bad_kind, text="ok")
    for bad_ts in [True, "1765121400", float("nan"), float("inf"), object()]:
        with pytest.raises(MediaDescriptionError):
            log.append(ref="media/a.png", kind="image", text="ok", ts=bad_ts)
    # 一次都没写出去，目录也不该被创建。
    assert not log.path.exists()


def test_append_rejects_when_record_limit_is_reached(tmp_path):
    log = _log(tmp_path, clock=lambda: 1, max_records=2)
    log.append(ref="media/a.png", kind="image", text="一")
    log.append(ref="media/b.png", kind="image", text="二")
    before = log.path.read_bytes()

    with pytest.raises(MediaDescriptionError):
        log.append(ref="media/c.png", kind="image", text="三")

    assert log.path.read_bytes() == before
    assert len(log.read_all()) == 2


def test_append_never_writes_base64_or_media_bytes(tmp_path):
    log = _log(tmp_path, clock=lambda: 1)
    log.append(ref="media/a.png", kind="image", text="一张截图里的表格")
    blob = log.path.read_text(encoding="utf-8")
    assert "base64" not in blob.lower()
    assert "data:" not in blob.lower()
    assert "\ud800" not in blob


def test_read_tolerates_damaged_and_foreign_lines(tmp_path):
    log = _log(tmp_path, clock=lambda: 5)
    log.path.parent.mkdir(parents=True, exist_ok=True)
    good = json.dumps(
        {"ref": "media/a.png", "kind": "image", "ts": 5, "source": SOURCE_KERNEL,
         "text": "一张截图", "note": MACHINE_GENERATED_NOTE},
        ensure_ascii=False,
    )
    raw = b"\n".join([
        b"not json at all",
        b"[1, 2, 3]",
        b"\xff\xfe\x00broken",
        json.dumps({"ref": "media/x.png", "kind": "image", "ts": 5, "source": "mod",
                    "text": "外来来源", "note": MACHINE_GENERATED_NOTE}).encode("utf-8"),
        json.dumps({"ref": "media/y.png", "kind": "image", "ts": 5, "source": SOURCE_KERNEL,
                    "text": "缺 note"}).encode("utf-8"),
        json.dumps({"ref": "media/z.png", "kind": "image", "ts": 5, "source": SOURCE_KERNEL,
                    "text": "带换行\n的描述", "note": MACHINE_GENERATED_NOTE}).encode("utf-8"),
        json.dumps({"ref": "media/w.png", "kind": "image", "ts": 5, "source": SOURCE_KERNEL,
                    "text": BASE64_PREFIX, "note": MACHINE_GENERATED_NOTE}).encode("utf-8"),
        json.dumps({"ref": "media/v.png", "kind": "image", "ts": "nan", "source": SOURCE_KERNEL,
                    "text": "坏时间戳", "note": MACHINE_GENERATED_NOTE}).encode("utf-8"),
        b"",
        good.encode("utf-8"),
        b"{",
    ]) + b"\n"
    log.path.write_bytes(raw)

    records = log.read_all()

    assert [record.ref for record in records] == ["media/a.png"]
    assert records[0].text == "一张截图"


def test_read_of_missing_or_unreadable_file_returns_empty(tmp_path):
    assert _log(tmp_path).read_all() == []
    assert _log(tmp_path).lookup_many(["media/a.png"]) == {}
    # 路径被一个目录占位时同样不得抛异常。
    blocked = _log(tmp_path / "blocked")
    blocked.path.mkdir(parents=True)
    assert blocked.read_all() == []


def test_lookup_many_returns_latest_description_and_ignores_unknown(tmp_path):
    log = _log(tmp_path, clock=lambda: 1)
    log.append(ref="media/a.png", kind="image", text="旧描述")
    log.append(ref="media/a.png", kind="image", text="新描述")
    log.append(ref="media/b.png", kind="image", text="另一张")

    found = log.lookup_many(["media/a.png", "media/missing.png"])

    assert found == {"media/a.png": "新描述"}
    assert log.lookup_many([]) == {}
    assert log.lookup_many(None) == {}
    assert log.lookup_many([None, 3, ""]) == {}


def test_concurrent_appends_keep_every_line_intact(tmp_path):
    log = _log(tmp_path, clock=lambda: 1)
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        try:
            for step in range(5):
                log.append(ref=f"media/{index}-{step}.png", kind="image", text=f"描述 {index}-{step}")
        except BaseException as exc:  # pragma: no cover - 只在实现回归时触发
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    lines = _lines(log)
    assert len(lines) == 40
    assert all(isinstance(json.loads(line), dict) for line in lines)
    assert len({record.ref for record in log.read_all()}) == 40


def test_render_purify_line_never_claims_the_media_was_read():
    with_description = render_purify_media_line("media/a.png", "一张白底截图")
    without = render_purify_media_line("media/a.png")

    for line in (with_description, without):
        assert line.startswith(PURIFY_MEDIA_PLACEHOLDER)
        assert MACHINE_GENERATED_NOTE in line
        assert "\n" not in line and "\r" not in line
        assert "base64" not in line.lower()
        for claim in ("我看了", "我听到了", "已读", "已查看"):
            assert claim not in line
    assert "一张白底截图" in with_description
    assert "无短描述" in without and "一张白底截图" not in without


def test_render_purify_line_sanitizes_hostile_input():
    assert render_purify_media_line(BASE64_PREFIX, BASE64_PREFIX).count("base64") == 0
    assert "（引用不可用）" in render_purify_media_line(BASE64_PREFIX)
    assert "\n" not in render_purify_media_line("media/a.png", "第一行\n第二行")
    assert "第二行" in render_purify_media_line("media/a.png", "第一行\n第二行")
    assert "无短描述" in render_purify_media_line("media/a.png", 42)
    assert "无短描述" in render_purify_media_line("media/a.png", "   ")
