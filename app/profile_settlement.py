"""后台轮询与显式请求共用的画像日结；不修改当前进程的静态提示头。"""

from __future__ import annotations

import logging
import os
import sqlite3
import subprocess
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any
from zoneinfo import ZoneInfo

from app.deterministic_state import c7e_enabled
from app.profile_queue import ProfileQueue
from app.profile_writer import apply_profile_deltas, apply_profile_deltas_tolerant
from app.purify_v8 import v8_enabled

logger = logging.getLogger(__name__)
_LAST_DAY = "profile_settlement_last_day"
_poll_lock = Lock()


@dataclass(frozen=True)
class SettlementResult:
    status: str
    batch_size: int = 0
    acknowledged: int = 0


def _backup(user: Path, commit_memory: Callable[[], None]) -> bool:
    """_commit_memory 会吞掉提交错误；只有 HEAD 确实保护写前内容才放行。"""
    root = user.parent
    git_dir = root / ".git"
    try:
        if not git_dir.is_dir() or git_dir.resolve() != git_dir or (git_dir / "commondir").exists():
            return False
        before = user.read_bytes()
        commit_memory()
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}

        def git(*args: str, data: bytes | None = None) -> bytes:
            result = subprocess.run(
                ["git", f"--git-dir={git_dir}", f"--work-tree={root}", *args],
                cwd=root, env=env, input=data, capture_output=True, check=True, timeout=30,
            )
            return result.stdout.strip()

        # 使用 Git 自己的入库规则（包括 Windows 换行转换），不能只检查暂存区或 status。
        head = git("rev-parse", "--verify", "HEAD:USER.md")
        blob = git("hash-object", "--path=USER.md", "--stdin", data=before)
        return bool(head) and head == blob and user.read_bytes() == before
    except Exception:
        # Git 诊断可能含私有内容；写入器会把未确认的备份报告为失败。
        return False


def settle_profiles(
    config: Any, *, commit_memory: Callable[[], None], clock: Callable[[], float] = time.time,
) -> SettlementResult:
    """在配置时区的 03:00–05:00 结算一次非空批次，失败可在同一窗口重试。

    commit_memory 注入绑定的 AsyncWorker._commit_memory。使用独立连接，避免
    在后台提交主对话的事务；Git 操作期间不持有 SQLite 写锁。
    """
    if not v8_enabled(config):
        return SettlementResult("disabled")
    now = datetime.fromtimestamp(clock(), ZoneInfo(config.timezone))
    if not 3 <= now.hour < 5:
        return SettlementResult("outside_window")
    return _settle_day(config, now.date().isoformat(), commit_memory)


def settle_requested_profiles(
    config: Any, *, commit_memory: Callable[[], None], clock: Callable[[], float] = time.time,
) -> SettlementResult:
    """供 C7e 后台任务显式调用，不受自动轮询开关和时段限制。"""
    if not c7e_enabled(config):
        return SettlementResult("disabled")
    now = datetime.fromtimestamp(clock(), ZoneInfo(config.timezone))
    return _settle_day(config, now.date().isoformat(), commit_memory)


def _settle_day(config: Any, day: str, commit_memory: Callable[[], None]) -> SettlementResult:
    size = 0
    failure = "database_failed"
    try:
        with _poll_lock:
            # 第一段短连接：只读状态与待结快照，立刻释放连接，避免在 Git 备份期间持有任何 SQLite 锁。
            with closing(sqlite3.connect(config.paths.db_path, timeout=15.0)) as conn, conn:
                last = conn.execute("SELECT value FROM system_state WHERE key = ?", (_LAST_DAY,)).fetchone()
                if last and last[0] >= day:
                    return SettlementResult("already_settled")
                rows = ProfileQueue(conn).pending()
                if not rows:
                    return SettlementResult("empty")

            size = len(rows)
            failure = "write_failed"
            user = Path(config.paths.memory_dir).resolve() / "USER.md"
            deltas = tuple(row.delta for row in rows)
            backup = lambda: _backup(user, commit_memory)
            try:
                changed = apply_profile_deltas(user, deltas, backup=backup)
            except RuntimeError:
                failure = "backup_failed"
                raise
            except ValueError:
                logger.warning(
                    "profile settlement batch conflict; falling back to sequential tolerant fold (batch=%d)",
                    size,
                )
                try:
                    changed = apply_profile_deltas_tolerant(user, deltas, backup=backup)
                except RuntimeError:
                    failure = "backup_failed"
                    raise
                except ValueError:
                    failure = "conflict"
                    raise

            # 第二段短连接：只确认本次快照；写入期间新入队的记录留给下一次日结。
            failure = "database_failed"
            with closing(sqlite3.connect(config.paths.db_path, timeout=15.0)) as conn, conn:
                acked = ProfileQueue(conn).ack(row.queue_id for row in rows)
                conn.execute("INSERT OR REPLACE INTO system_state (key, value) VALUES (?, ?)", (_LAST_DAY, day))
    except Exception as exc:
        logger.warning("profile settlement %s batch=%d error=%s", failure, size, type(exc).__name__)
        return SettlementResult(failure, size)

    status = "updated" if changed else "unchanged"
    logger.info("profile settlement %s batch=%d acknowledged=%d", status, size, acked)
    return SettlementResult(status, size, acked)
