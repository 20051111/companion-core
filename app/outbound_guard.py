"""Outbound caption guard shared by the session poller and the core commit path.

This module is deliberately dependency-free (standard library only) and must never import
``app.core`` or ``app.session``: both of those import it, so any import back would create a
cycle. It only answers one question — "does this outbound caption look like it carries a
credential, a Base64 blob or a URL secret?" — and never performs IO or logging.

History: the rules used to live in ``app/session.py`` as ``_SENSITIVE_CAPTION`` /
``_sensitive_caption``. They moved here so the same detector can be reused by the commit
path (after sanitising, before ``raw_log.append``) without duplicating regexes.
"""

import base64
import re
from html import unescape
from urllib.parse import unquote

# Explicit markers, long opaque runs and credential shapes. Kept byte-for-byte equivalent to
# the historical session rules (same flags: IGNORECASE + ASCII) so nothing regresses.
_SENSITIVE_CAPTION = re.compile(
    r"base64(?:\s|[,;:/=])|(?<![a-z0-9])data:\S+?,"
    r"|[a-z0-9+/_-]{80,}"
    r"|(?<![a-z0-9])(?:sk-|ghp_|github_pat_|AIza)[a-z0-9_-]+"
    r"|(?<![a-z0-9])bearer\s+\S|https?://[^/\s?#]+@"
    r"|(?<![a-z0-9])(?:rkey|(?:(?:access|refresh|id)[_-]?)?token|api[_-]?key|secret|password|auth(?:orization)?|sig(?:nature)?)"
    r"['\"]?\s*[:=]|[?&](?:key|credential|accesskeyid)\s*=",
    re.IGNORECASE | re.ASCII,
)

# A padded Base64 candidate must be a *complete* token: neither side may touch another
# Base64 alphabet character (including '='), otherwise ordinary prose such as ``result=``
# would be read as a padded blob.
_PADDED_BASE64 = re.compile(
    r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{6,}={1,2}(?![A-Za-z0-9+/=])"
)

_MIN_BASE64_BODY = 6
_MAX_DECODE_ROUNDS = 3


def _is_padded_base64(candidate: str) -> bool:
    """Whether ``candidate`` is a canonically encoded, padded Base64 blob.

    Shape alone is not enough: ``result=`` and ``note=ok`` look padded. A candidate only
    qualifies when its total length is a multiple of four, its padding count matches the body
    length, it decodes under ``validate=True`` and re-encoding the bytes reproduces the
    candidate exactly (which also rejects non-zero trailing bits). Anything else is ordinary
    text and is let through.
    """
    padding = len(candidate) - len(candidate.rstrip("="))
    if padding not in (1, 2):
        return False
    body = candidate[: len(candidate) - padding]
    if len(body) < _MIN_BASE64_BODY or len(candidate) % 4:
        return False
    if padding == 1 and len(body) % 4 != 3:
        return False
    if padding == 2 and len(body) % 4 != 2:
        return False
    try:
        decoded = base64.b64decode(candidate, validate=True)
    except ValueError:
        # binascii.Error (bad padding / alphabet) and UnicodeEncodeError are both ValueError.
        return False
    return base64.b64encode(decoded).decode("ascii") == candidate


def _matches(text: str) -> bool:
    if _SENSITIVE_CAPTION.search(text):
        return True
    return any(_is_padded_base64(match.group(0)) for match in _PADDED_BASE64.finditer(text))


def is_sensitive_caption(text: str) -> bool:
    """Whether an outbound caption carries a credential, Base64 payload or URL secret.

    Percent- and HTML-encoded variants are inspected too (at most
    ``_MAX_DECODE_ROUNDS`` rounds, so a hostile nesting cannot loop); exceeding the bound is
    treated as suspicious and rejected rather than decoded without limit.
    """
    for _ in range(_MAX_DECODE_ROUNDS):
        if _matches(text):
            return True
        decoded = unescape(unquote(text))
        if decoded == text:
            return False
        text = decoded
    return True  # Reject excessive nesting rather than decoding without a bound.
