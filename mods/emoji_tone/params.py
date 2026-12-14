"""Startup-only parameters for the emoji-tone mod.

Importing this module performs no file IO; ``load_params`` is the only entry point that touches
``params.yaml`` and is meant to be called from ``on_process_start`` only (no hot reload).

Parameter contract (``modsdata/emoji_tone/params.yaml``):

- ``frequency``: one of ``off`` / ``rare`` / ``moderate`` / ``lively`` (default ``rare``). The unquoted
  YAML 1.1 scalar ``off`` resolves to ``False`` in PyYAML and is honoured as the ``off`` tier.
- ``max_per_reply``: int in ``0..3`` (default ``1``); booleans are rejected.
- ``style``: non-empty single-line str, at most ``STYLE_MAX_CHARS`` chars (default ``自然克制``).
- ``blacklist``: list of str, at most ``BLACKLIST_MAX_ITEMS`` items of at most
  ``BLACKLIST_ITEM_MAX_CHARS`` chars each; empty items and control characters are rejected.
  Stored internally as an immutable tuple (default empty).

Lengths are capped so the complete dynamic block stays well below the host truncation limit.
"""
from __future__ import annotations

import logging
import os
import tempfile
import unicodedata
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

FREQUENCIES: tuple[str, ...] = ("off", "rare", "moderate", "lively")
STYLE_MAX_CHARS = 60
BLACKLIST_MAX_ITEMS = 32
BLACKLIST_ITEM_MAX_CHARS = 16


@dataclass(frozen=True, slots=True)
class Params:
    frequency: str = "rare"
    max_per_reply: int = 1
    style: str = "自然克制"
    blacklist: tuple[str, ...] = ()


DEFAULTS = Params()
_DESCRIPTIONS = {
    "frequency": "基础频率档位（off 关闭 / rare 极少点缀 / moderate 适中 / lively 偏活泼）",
    "max_per_reply": "单条回复 emoji 上限（0–3，0 表示不用）",
    "style": "风格偏好（自由描述，60 字以内）",
    "blacklist": "禁用 emoji 黑名单（每项一个表情，最多 32 项）",
}


def _has_control_characters(text: str) -> bool:
    return any(unicodedata.category(character) == "Cc" for character in text)


def _is_single_line(text: str) -> bool:
    # ``splitlines`` also splits on the Unicode line separators that are not in the ``Cc`` category.
    return len(text.splitlines()) <= 1


def _describe_default(value: object) -> str:
    if isinstance(value, tuple):
        return " ".join(value) if value else "空"
    return str(value)


def _render_template(values: dict[str, object]) -> str:
    """Render the template: one ``# 说明（默认 X）`` line directly above each setting line."""
    blocks: list[str] = []
    for key, value in values.items():
        # Force block style so every key sits on its own line, even for an empty blacklist.
        body = yaml.safe_dump({key: list(value) if isinstance(value, tuple) else value},
                              sort_keys=False, allow_unicode=True, default_flow_style=False)
        blocks.append(f"# {_DESCRIPTIONS[key]}（默认 {_describe_default(value)}）\n{body}")
    return "\n".join(blocks)


def _write_template(path: Path, values: dict[str, object]) -> None:
    body = _render_template(values)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".params-", suffix=".yaml",
                                         encoding="utf-8", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(body)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _parse_frequency(value: object) -> str | None:
    if value is False:
        # YAML 1.1: an unquoted ``off`` arrives here as ``False``; treat it as the "off" tier.
        return "off"
    return value if type(value) is str and value in FREQUENCIES else None


def _parse_max_per_reply(value: object) -> int | None:
    # ``bool`` is a subclass of ``int``; ``type(...) is int`` keeps ``true`` / ``false`` out.
    return value if type(value) is int and 0 <= value <= 3 else None


def _parse_style(value: object) -> str | None:
    if type(value) is not str:
        return None
    stripped = value.strip()
    if not stripped or len(stripped) > STYLE_MAX_CHARS:
        return None
    if _has_control_characters(stripped) or not _is_single_line(stripped):
        return None
    return stripped


def _parse_blacklist(value: object) -> tuple[str, ...] | None:
    if type(value) is not list or len(value) > BLACKLIST_MAX_ITEMS:
        return None
    items: list[str] = []
    for entry in value:
        if type(entry) is not str:
            return None
        stripped = entry.strip()
        if not stripped or len(stripped) > BLACKLIST_ITEM_MAX_CHARS:
            return None
        if _has_control_characters(stripped) or not _is_single_line(stripped):
            return None
        items.append(stripped)
    return tuple(items)


_PARSERS = {
    "frequency": _parse_frequency,
    "max_per_reply": _parse_max_per_reply,
    "style": _parse_style,
    "blacklist": _parse_blacklist,
}
_EXPECTED = {
    "frequency": "one of " + " / ".join(FREQUENCIES),
    "max_per_reply": "int in [0, 3]",
    "style": f"non-empty single-line str up to {STYLE_MAX_CHARS} chars",
    "blacklist": (f"list of up to {BLACKLIST_MAX_ITEMS} non-empty str items, "
                  f"each up to {BLACKLIST_ITEM_MAX_CHARS} chars"),
}


def load_params(path: Path, defaults: Params = DEFAULTS) -> Params:
    """Read ``params.yaml`` at ``path``; never raises and never logs file contents.

    - Missing file → atomically write the commented template and return ``defaults``.
    - Unknown keys → ignored, one WARNING per key (key name only, never the value).
    - Invalid type / range → that key falls back to its default, one WARNING per key.
    - Unreadable / corrupted file or a non-mapping top level → all defaults, one WARNING;
      an existing damaged file is never overwritten.
    """
    try:
        path = Path(path)
    except TypeError:
        logger.warning("Invalid params.yaml path; using defaults")
        return defaults

    try:
        for entry in (path, path.parent, path.parent.parent):
            if entry.is_symlink() or (hasattr(entry, "is_junction") and entry.is_junction()):
                raise OSError("linked params path")
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        try:
            _write_template(path, asdict(defaults))
        except Exception:
            logger.warning("Could not write params.yaml template; using defaults")
        return defaults
    except Exception:
        # Never log parser details: YAML errors can embed source text.
        raw = None
    if not isinstance(raw, dict):
        logger.warning("Unreadable or invalid params.yaml; using defaults")
        return defaults

    overrides: dict[str, object] = {}
    for key in sorted(raw.keys(), key=repr):
        if key not in _PARSERS:
            logger.warning("Ignoring unknown params.yaml key %r; not a recognized setting", key)
            continue
        parsed = _PARSERS[key](raw[key])
        if parsed is None:
            logger.warning("Invalid params.yaml key %s; expected %s; using default", key, _EXPECTED[key])
            continue
        overrides[key] = parsed
    return replace(defaults, **overrides)
