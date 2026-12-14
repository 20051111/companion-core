"""Emoji-tone mod entry: a startup-only, deterministic emoji hint for the dynamic prompt region.

Boundary notes (DESIGN.md / LINKAGE.md / MOD_SPEC.md):

- The hint is one plain-text block. The host wraps it with ``<injected_blocks>`` and
  XML-escapes it; it is appended right before the newest user message and never
  enters ``system_instruction``. There is no string post-processing of replies and no
  QQ sticker images.
- Importing this module performs no file IO. ``params.yaml`` is read only inside
  ``on_process_start()``, which always starts from a clean slate, so a repeated start
  never reuses stale parameters.
- ``mood_climate`` / ``sleep_rhythm`` are optional. They are reached only through the
  ``Peer.peer_state`` copy injected by ``bind_peer``; each read is isolated, and a
  missing / disabled / malformed peer leaves the base tier untouched. No other mod
  is imported, no state is exposed, no event is broadcast.

Local peer mapping (deliberately kept here; the producers' final key names are not
frozen yet, so only named postures are read and no numeric threshold is invented):

- ``mood_climate``: ``mood`` (暖 / 平 / 闷 posture) and ``clinginess``
  (贴近 / 常态 / 收着 posture). A canonical English posture name or its Chinese
  label is accepted; numeric axis values are ignored on purpose.
- ``sleep_rhythm``: ``state`` holding one of the four canonical states; only
  ``WINDING_DOWN`` changes the hint.
"""
from __future__ import annotations

import logging
from pathlib import Path

from .params import DEFAULTS as DEFAULTS
from .params import FREQUENCIES as FREQUENCIES
from .params import Params as Params
from .params import load_params as load_params

__all__ = (
    "DEFAULTS", "EmojiTone", "FREQUENCIES", "MAX_BLOCK_CHARS", "Params", "bind_peer",
    "dynamic_blocks", "load_params", "on_process_start", "on_process_stop", "render_block",
)

logger = logging.getLogger(__name__)

# Tiers ordered from quietest to most lively; ``off`` is handled before stepping.
TIERS: tuple[str, ...] = ("rare", "moderate", "lively")

# The host truncates a block at 2000 chars; the worst legal configuration
# (lively + 60-char style + 32 blacklisted items of 16 chars) stays far below this.
MAX_BLOCK_CHARS = 2000

_GUARDRAIL = "固定护栏：话题严肃、沉重，或在安抚情绪低落的对方时，这条回复不用任何 emoji，也别用表情冲淡气氛。"
_ANTI_SPAM = "不是每条都要带；宁缺毋滥，别连续几条都发，也别像客服或微商那样靠表情撑场面。"
_WINDING = "现在临近离线休息，整体放轻：只用安静的小表情，不要亢奋、夸张的大表情。"

_WARM_MOODS = frozenset({"warm", "偏暖", "暖"})
_GLOOMY_MOODS = frozenset({"gloomy", "偏闷", "闷"})
_HIGH_CLING = frozenset({"close", "贴近", "高粘人"})
_LOW_CLING = frozenset({"distant", "收着", "低粘人"})
_WINDING_DOWN = frozenset({"winding_down", "WINDING_DOWN"})


def find_repo_root(source: Path) -> Path | None:
    for parent in source.resolve().parents:
        if (parent / "ARCHITECTURE.md").is_file() and (parent / "config.example.yaml").is_file():
            return parent
    return None


def _posture(state: dict, key: str) -> str | None:
    value = state.get(key)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _step(tier: str, delta: int) -> str:
    """Move ``delta`` steps along ``TIERS``; clamped, never reaches ``off``."""
    index = TIERS.index(tier)
    return TIERS[max(0, min(len(TIERS) - 1, index + delta))]


def mood_adjust(tier: str, state: dict) -> str:
    """偏闷 / 收着 → 降一档（已是最抵挡则退回纯文字）；偏暖 / 高粘人 → 略微放开一档；平稳 → 原档。"""
    mood, cling = _posture(state, "mood"), _posture(state, "clinginess")
    if mood in _GLOOMY_MOODS or cling in _LOW_CLING:
        return "off" if tier == TIERS[0] else _step(tier, -1)
    if mood in _WARM_MOODS or cling in _HIGH_CLING:
        return _step(tier, 1)
    return tier


def sleep_adjust(state: dict) -> bool:
    """Only the ``WINDING_DOWN`` posture matters; everything else is left alone."""
    return _posture(state, "state") in _WINDING_DOWN


def render_block(params: Params, tier: str, *, winding_down: bool = False) -> str | None:
    """Build the single plain-text hint; ``None`` means plain text, inject nothing."""
    if params.frequency == "off" or params.max_per_reply == 0 or tier == "off":
        return None
    # Peer adjustments never raise the per-reply ceiling above the user's setting.
    ceiling = min(params.max_per_reply, TIERS.index(tier) + 1)
    pace = {
        "rare": "极少点缀：大多数回复只用文字，偶尔在确实顺手的地方带一个",
        "moderate": "适中：想带就带，但别每句都挂",
        "lively": "偏活泼：可以比平时多带一点，想表达情绪时顺手就用",
    }[tier]
    parts = [f"<emoji_tone>\nemoji 使用提示（本轮）：{pace}，单条回复最多 {ceiling} 个。",
             f"风格：{params.style}。"]
    if params.blacklist:
        parts.append(f"这些 emoji 不要用：{''.join(params.blacklist)}。")
    if winding_down:
        parts.append(_WINDING)
    parts.extend((_ANTI_SPAM, _GUARDRAIL, "\n</emoji_tone>"))
    block = "".join(parts)
    return block if len(block) <= MAX_BLOCK_CHARS else None


class EmojiTone:
    """Startup parameters plus the optional peer handle; exposes no state of its own."""

    __slots__ = ("params", "_peer")

    def __init__(self, params: Params, peer: object | None = None) -> None:
        self.params = params
        self._peer = peer

    def bind_peer(self, peer: object | None) -> None:
        self._peer = peer

    def _peer_copy(self, name: str) -> dict:
        peer = self._peer
        if peer is None:
            return {}
        try:
            state = peer.peer_state(name)
        except Exception:
            logger.warning("emoji_tone: could not read %s peer state; using base tier", name)
            return {}
        return state if isinstance(state, dict) else {}

    def dynamic_blocks(self, turn: object) -> tuple[str, ...]:
        params = self.params
        if params.frequency not in FREQUENCIES or params.frequency == "off" or params.max_per_reply == 0:
            return ()
        tier = mood_adjust(params.frequency, self._peer_copy("mood_climate"))
        winding_down = sleep_adjust(self._peer_copy("sleep_rhythm"))
        block = render_block(params, tier, winding_down=winding_down)
        return () if block is None else (block,)


_instance: EmojiTone | None = None
_peer: object | None = None


def bind_peer(peer: object | None) -> None:
    """Injected by the host right after a successful import; ``None`` means no channel."""
    global _peer
    _peer = peer


def on_process_start() -> None:
    """Locate ``modsdata/emoji_tone/params.yaml`` inside the repo and load it; never raises."""
    global _instance
    _instance = None
    try:
        root = find_repo_root(Path(__file__))
        if root is None:
            logger.warning("emoji_tone: repository root not found; module stays inactive")
            return
        _instance = EmojiTone(load_params(root / "modsdata" / "emoji_tone" / "params.yaml"), _peer)
    except Exception:
        logger.exception("emoji_tone: initialization failed; module stays inactive")


def on_process_stop() -> None:
    global _instance
    _instance = None


def dynamic_blocks(turn: object) -> tuple[str, ...]:
    if _instance is None:
        return ()
    try:
        return _instance.dynamic_blocks(turn)
    except Exception:
        logger.exception("emoji_tone: dynamic block failed")
        return ()
