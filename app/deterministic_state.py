"""C7e：调用方提供的确定性状态，复用已初始化的 system_state。"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing

C7E_ENABLED = False
_PREFIX = "c7e:state:"
_LOG = logging.getLogger(__name__)


def c7e_enabled(config: object) -> bool:
    return getattr(config, "c7e_enabled", C7E_ENABLED) is True


def _timestamp(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class DeterministicState:
    def __init__(self, config, *, clock: Callable[[], float] = time.time):
        self._config = config
        self._clock = clock

    def write_state(
        self, namespace: str, key: str, value: object, *, expires_at: float | None = None,
    ) -> bool:
        """同键最后一次成功写入生效；内容相同时不更新记录。"""
        try:
            if not c7e_enabled(self._config):
                return False
            if not all(isinstance(part, str) and part.strip() for part in (namespace, key)):
                raise ValueError("invalid state key")
            if expires_at is not None and not _timestamp(expires_at):
                raise ValueError("invalid expiry")
            state_key = _PREFIX + json.dumps([namespace, key], ensure_ascii=False, separators=(",", ":"))
            payload = json.dumps(
                {"value": value, "expires_at": expires_at}, ensure_ascii=False,
                allow_nan=False, sort_keys=True, separators=(",", ":"),
            )
            with closing(sqlite3.connect(self._config.paths.db_path)) as conn, conn:
                conn.execute("""
                    INSERT INTO system_state (key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    WHERE system_state.value <> excluded.value
                """, (state_key, payload))
            return True
        except Exception:
            _LOG.warning("C7e state write failed")
            return False

    def cleanup(self) -> int | None:
        """在同一条 DELETE 中检查当前记录的到期时间，避免误删已续期的值。"""
        try:
            if not c7e_enabled(self._config):
                return 0
            now = self._clock()
            if not _timestamp(now):
                raise ValueError("invalid clock")
            with closing(sqlite3.connect(self._config.paths.db_path)) as conn, conn:
                cursor = conn.execute("""
                    DELETE FROM system_state
                    WHERE key GLOB ? AND CASE WHEN json_valid(value) THEN
                        json_type(value, '$.expires_at') IN ('integer', 'real')
                        AND json_extract(value, '$.expires_at') <= ?
                    END
                """, (_PREFIX + "*", now))
                return cursor.rowcount
        except Exception:
            _LOG.warning("C7e state cleanup failed")
            return None
