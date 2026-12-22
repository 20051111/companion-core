"""C7e：显式请求触发的通用后台日结（默认关闭，零 Mod 语义）。

调用方（Mod 注入句柄或宿主代码）只负责「请求一次日结」；本服务负责：

1. 开关判断（复用 Stage 1 的 ``c7e_enabled``）与配置时区自然日窗口去重；
2. 把实际工作放到后台线程，**不在调用线程**执行清理、SQLite 结算或 Git；
3. 后台串行执行：先 ``DeterministicState.cleanup()``，再调用
   ``app.profile_settlement.settle_requested_profiles(...)``（写 USER.md 前的
   Git 提交核验由结算侧负责，本模块只透传 ``commit_memory``）。

成功口径：结算状态为 ``updated`` / ``unchanged`` / ``empty`` / ``already_settled``。
其余状态或任何异常都视为失败：记录 1 条脱敏日志并释放窗口，允许同一窗口重试。

本模块不识别任何事件名、不认识任何调用方语义，也不硬编码任何业务状态名。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime
from zoneinfo import ZoneInfo

from app import profile_settlement
from app.deterministic_state import DeterministicState, c7e_enabled

_LOG = logging.getLogger(__name__)

#: 结算侧视为成功的状态集合（其余一律释放窗口允许重试）。
_SUCCESS_STATUSES = frozenset({"updated", "unchanged", "empty", "already_settled"})

_THREAD_NAME = "c7e-daily-settlement"


class DailySettlement:
    """单实例后台日结服务；同一宿主的所有调用方共享同一个实例。

    ``request_settlement()`` 只做开关判断、自然日窗口去重与线程调度；
    ``wait()`` / ``close()`` 供测试与宿主生命周期管理使用。
    """

    def __init__(
        self,
        config,
        *,
        commit_memory: Callable[[], None],
        clock: Callable[[], float] = time.time,
    ):
        self._config = config
        self._commit_memory = commit_memory
        self._clock = clock
        self._state = DeterministicState(config, clock=clock)
        self._lock = threading.Lock()  # 保护在途/已完成窗口与线程表
        self._exec_lock = threading.Lock()  # 串行执行，不同自然日也不并发
        self._threads: list[threading.Thread] = []
        self._pending_days: set[str] = set()
        self._done_days: set[str] = set()
        self._closed = False

    # ------------------------------------------------------------------ 请求

    def request_settlement(self) -> bool:
        """请求一次后台日结；已调度/已完成同一窗口、关闭态或关闭开关时返回 False。"""
        try:
            with self._lock:
                if self._closed or not c7e_enabled(self._config):
                    return False
                day = self._window_day()
                if day in self._pending_days or day in self._done_days:
                    return False
                self._pending_days.add(day)
                thread = threading.Thread(
                    target=self._run, args=(day,), name=_THREAD_NAME, daemon=True
                )
                try:
                    thread.start()
                except Exception:
                    self._pending_days.discard(day)
                    raise
                self._threads = [t for t in self._threads if t.is_alive()] + [thread]
                return True
        except Exception as exc:
            _LOG.warning("C7e settlement request failed error=%s", type(exc).__name__)
            return False

    # ------------------------------------------------------------------ 生命周期

    def wait(self, timeout: float | None = None) -> bool:
        """等待已调度的后台任务结束；全部结束返回 True，超时返回 False。"""
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        with self._lock:
            threads = list(self._threads)
        for thread in threads:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                break
            thread.join(remaining)
        return not any(thread.is_alive() for thread in threads)

    def close(self, timeout: float | None = None) -> bool:
        """停止接受新请求，并（可选）等待在途任务结束。"""
        with self._lock:
            self._closed = True
        return self.wait(timeout)

    def status(self) -> dict[str, object]:
        """Read-only snapshot for the developer panel (no scheduling, no IO)."""
        with self._lock:
            return {
                "closed": self._closed,
                "pending_days": tuple(sorted(self._pending_days)),
                "done_days": tuple(sorted(self._done_days)),
                "in_flight": sum(1 for thread in self._threads if thread.is_alive()),
            }

    # ------------------------------------------------------------------ 内部

    def _window_day(self) -> str:
        """配置时区下的自然日，作为去重窗口键。"""
        return datetime.fromtimestamp(
            self._clock(), ZoneInfo(self._config.timezone)
        ).date().isoformat()

    def _run(self, day: str) -> None:
        settled = False
        try:
            with self._exec_lock:
                # 顺序固定：先清理确定性状态，再结算画像队列。
                if self._state.cleanup() is None:
                    return  # 清理失败已记录日志；零条则继续结算。
                result = profile_settlement.settle_requested_profiles(
                    self._config, commit_memory=self._commit_memory, clock=self._clock
                )
            status = getattr(result, "status", result)
            settled = isinstance(status, str) and status in _SUCCESS_STATUSES
            if not settled:
                _LOG.warning("C7e settlement not settled")
        except Exception as exc:
            # 只记录异常类型名：不泄漏任何业务值、路径或凭据。
            _LOG.warning("C7e settlement failed error=%s", type(exc).__name__)
        finally:
            with self._lock:
                self._pending_days.discard(day)
                if settled:
                    self._done_days.add(day)
