"""``night_digest`` 宿主入口：纯后台联合反刍 + 动态区阶段印象。

模块级零 IO / 零日志 / 零并发原语；不 import ``app``、其它 Mod 或模型 SDK。
只经 ``bind_view`` 的只读窗口取双边消息，经 ``bind_fast_worker`` 把模型工作投递到
CC-07 串行队列，经 ``bind_background_client_factory`` 按 CC-06 动态任务卡现造 client。
不实现 ``poll_outbound`` / ``gate_signal``，不使用宿主主动回合或出站投递，不写主记忆库。

游标已知限制：只能覆盖宿主活跃窗口内可见的消息，窗口外历史按 L1 裁决降级，详见 DESIGN.md。
"""
from __future__ import annotations

import logging
import time
from dataclasses import replace
from pathlib import Path

from . import digest
from .cards import (
    RESULT_KEY,
    TASK_TAIL,
    build_task_card,
    clear_digest_cards,
    group_cards,
    register_digest_card,
    registered_cards,
)
from .store import (
    HISTORY_FILE_NAME,
    IMPRESSIONS_FILE_NAME,
    PARAMS_FILE_NAME,
    DigestState,
    Params,
    load_history,
    load_params,
    load_state,
    save_history,
    save_slot_result,
    save_state,
)
from .window import select_batch

logger = logging.getLogger(__name__)

__all__ = (
    "COMMAND_NAME", "COMMAND_NAMES", "MOD_NAME", "USAGE",
    "bind_background_client_factory", "bind_commands",
    "bind_fast_worker", "bind_peer", "bind_view", "clear_digest_cards", "dynamic_blocks",
    "exposed_state", "find_repo_root", "on_event", "on_process_start", "on_process_stop",
    "register_digest_card", "registered_cards", "scheduled_jobs",
)

MOD_NAME = "night_digest"
# 唯一命令名：宿主允许 Mod 注册的名字，匹配 `/[A-Za-z0-9][A-Za-z0-9_.-]{0,31}`，不在任何保留表内。
COMMAND_NAME = "/night_digest"
COMMAND_NAMES = (COMMAND_NAME,)
USAGE = f"{COMMAND_NAME} status | run"
_PENDING_TTL = 3600

_view: object | None = None
_peer: object | None = None
_submit: object | None = None
_factory: object | None = None
_runtime: "_Runtime | None" = None
_model_warned = False


def _now() -> float:
    return time.time()


def find_repo_root(source: Path) -> Path | None:
    """向上定位仓库根，不读写业务文件。"""
    try:
        for parent in Path(source).resolve().parents:
            if (parent / "ARCHITECTURE.md").is_file() and (parent / "config.example.yaml").is_file():
                return parent
    except Exception:
        return None
    return None


class _Runtime:
    """无锁运行态：状态对象整体替换，排队标记单次赋值；模型只存在于 ``run_digest``。"""

    __slots__ = (
        "params", "state", "data_dir", "state_path", "history_path", "pending_since",
        "last_attempt_key", "last_summary",
    )

    def __init__(self, params: Params, state: DigestState, data_dir: Path) -> None:
        self.params = params
        self.state = state
        self.data_dir = data_dir
        self.state_path = data_dir / IMPRESSIONS_FILE_NAME
        self.history_path = data_dir / HISTORY_FILE_NAME
        self.pending_since = 0.0
        self.last_attempt_key = ""
        self.last_summary = self._initial_summary(state)

    def window(self) -> tuple:
        view = _view
        if view is None:
            return ()
        try:
            messages = view.active_window()
        except Exception:
            logger.warning("night_digest: active_window failed; empty window used")
            return ()
        return messages if isinstance(messages, tuple) else tuple(messages or ())

    def batch(self, window: tuple):
        return select_batch(
            window, cursor=self.state.cursor,
            min_substantive_chars=self.params.min_substantive_chars,
        )

    def request(self, *, trigger: str, window: tuple | None = None) -> bool:
        """轻量预检 + CC-07 投递；不创建 client，不在同步钩子内调模型。"""
        now = _now()
        if self.pending_since and now - self.pending_since < _PENDING_TTL:
            return False
        submit = _submit
        if not callable(submit):
            return False
        if window is None:
            window = self.window()
        try:
            if self.batch(window) is None:
                return False  # 无新增/未回应/零散字符：不占用队列且零模型调用
        except Exception:
            return False
        self.pending_since = now

        def job() -> None:
            try:
                self.run_digest(trigger=trigger)
            except Exception:
                logger.warning("night_digest: queued digest failed; previous state retained")
            finally:
                self.pending_since = 0.0

        try:
            future = submit(job, priority="low")
        except Exception:
            self.pending_since = 0.0
            logger.warning("night_digest: fast worker submission failed")
            return False
        if future is None:
            self.pending_since = 0.0
            return False
        return True

    def _client(self, cards: tuple) -> object | None:
        global _model_warned
        factory = _factory
        if not callable(factory):
            if not _model_warned:
                _model_warned = True
                logger.warning("night_digest: no background client factory; digest stays off")
            return None
        try:
            return factory(
                json_schema=build_task_card(cards), result_key=RESULT_KEY, tail=TASK_TAIL,
            )
        except Exception:
            logger.warning("night_digest: background client construction failed; group abandoned")
            return None

    def run_digest(self, *, trigger: str) -> bool:
        """队列内执行全组反刍；状态原子提交后才回传与广播。"""
        now = _now()
        batch = self.batch(self.window())
        if batch is None or self.state.cursor >= batch.end_id:
            return False
        old_state = self.state
        history = load_history(self.history_path)
        history_text = [
            item["summary"] for item in history
            if item.get("summary") and 0 <= now - item["at"] <= self.params.lookback_days * 86400
        ][-self.params.lookback_days:]
        groups = group_cards()
        slots: dict[str, dict] = {}
        dropped: list[str] = []
        impressions = []
        attempted = 0
        completed = 0
        for cards in groups:
            client = self._client(cards)
            if client is None:
                dropped.extend(card.slot for card in cards)
                continue
            attempted += 1
            result = digest.run_group(
                client, new=batch.new, old_impression=old_state.impression,
                cards=cards, history=history_text,
            )
            if result is None:
                dropped.extend(card.slot for card in cards)
                continue
            completed += 1
            if result.impression is not None:
                normalized = digest.normalize_impression(result.impression)
                if normalized is not None:
                    impressions.append(normalized)
            slots.update(result.slots)
            dropped.extend(result.dropped)

        if not attempted:
            self.last_summary = "反刍未提交（后台模型不可用）"
            return False
        if not completed:
            self.last_summary = "反刍未提交（全部分组调用或解包失败）"
            return False
        # 后组若有更新印象则覆盖前组；无效/缺失绝不清空旧印象。
        impression = impressions[-1] if impressions else old_state.impression
        updated = replace(
            old_state,
            impression=impression,
            cursor=batch.end_id,
            last_digest_at=now,
            last_start_id=batch.start_id,
            last_end_id=batch.end_id,
            last_slots=tuple(slots),
            last_dropped=tuple(dropped),
        )
        if not save_state(self.state_path, updated):
            logger.warning("night_digest: cursor not advanced because state write failed")
            self.last_summary = "反刍结果未提交（状态写入失败）"
            return False

        self.state = updated
        persisted = []
        for slot, value in slots.items():
            try:
                if save_slot_result(self.data_dir, slot, value):
                    persisted.append(slot)
            except Exception:
                # store 已负责常规错误；这里仍隔离自定义/异常 Path，不连累其它槽。
                logger.warning("night_digest: slot result persistence failed; slot dropped from delivery")
        record = {
            "at": now, "start_id": batch.start_id, "end_id": batch.end_id,
            "summary": impression, "slots": persisted, "dropped": dropped,
        }
        history_saved = save_history(
            self.history_path, (*history, record), max_records=self.params.max_history_records,
        )
        if not history_saved:
            logger.warning("night_digest: history not saved; successful slots are still returned by event")
        delivered = persisted
        self.last_summary = self._summary(trigger=trigger, delivered=delivered, dropped=dropped)
        self._publish(
            trigger=trigger, now=now, start_id=batch.start_id, end_id=batch.end_id,
            slots={slot: slots[slot] for slot in delivered}, dropped=dropped,
        )
        return True

    def _publish(self, *, trigger: str, now: float, start_id: int, end_id: int,
                 slots: dict, dropped: list[str]) -> None:
        peer = _peer
        if peer is None or not callable(getattr(peer, "publish", None)):
            return
        payload = {
            "trigger": trigger, "at": now, "start_id": start_id, "end_id": end_id,
            "impression": self.state.impression, "slots": slots, "dropped": list(dropped),
        }
        try:
            peer.publish("on_night_digest_done", payload)
        except Exception:
            logger.warning("night_digest: completion event not published; committed state retained")

    @classmethod
    def _initial_summary(cls, state: DigestState) -> str:
        if state.last_digest_at:
            return cls._summary(
                trigger="上次反刍（已恢复）",
                delivered=list(state.last_slots),
                dropped=list(state.last_dropped),
            )
        return "尚未执行夜间反刍"

    @staticmethod
    def _summary(*, trigger: str, delivered: list[str], dropped: list[str]) -> str:
        ok = "、".join(delivered) or "仅本体"
        bad = "、".join(dropped) or "无"
        return f"{trigger} 已完成｜回传：{ok}｜隔离丢弃：{bad}"

    def tick(self) -> None:
        """固定安静时刻轻量兜底；每日最多成功投递一次，不在此同步调模型。"""
        now = _now()
        stamp = time.localtime(now)
        scheduled_start = stamp.tm_hour == self.params.digest_hour and stamp.tm_min >= self.params.digest_minute
        # 给配置小时留出余量：刚结束聊天时先等安静，同小时稍后的 tick 仍可兜底。
        if not scheduled_start:
            return
        key = f"scheduled:{stamp.tm_year}:{stamp.tm_yday}"
        if self.last_attempt_key == key:
            return
        window = self.window()
        timestamps = [
            getattr(message, "ts", 0) for message in window
            if type(getattr(message, "ts", None)) in (int, float)
        ]
        if timestamps and now - max(timestamps) < self.params.quiet_seconds:
            return
        if self.request(trigger="scheduled", window=window):
            self.last_attempt_key = key


def bind_view(view: object | None) -> None:
    global _view
    _view = view


def bind_peer(peer: object | None) -> None:
    global _peer
    _peer = peer


def bind_fast_worker(submit: object | None) -> None:
    global _submit
    _submit = submit


def bind_background_client_factory(factory: object | None) -> None:
    global _factory
    _factory = factory


def bind_commands(register: object) -> None:
    """CC-03 管理员命令；权限与名字校验由宿主负责，但拒绝绝不静默。

    只注册唯一命令名 ``/night_digest``：注册被接受（``register`` 返回真值）时不打任何日志；
    返回假值（宿主拒绝）或抛异常时记恰 1 条 WARNING（异常时把异常类型与文本拼进同一条文案，
    不额外打第二条日志），不向宿主抛异常，后台反刍照常工作。
    """
    if not callable(register):
        return
    detail = ""
    try:
        accepted = register(COMMAND_NAME, _command, usage=USAGE)
    except Exception as exc:  # 宿主抛异常：仍只聚合为 1 条 WARNING，不向宿主抛出
        accepted = False
        detail = f" ({type(exc).__name__}: {exc})"
    if not accepted:
        logger.warning(
            "night_digest: host rejected command registration for %s%s; background operation continues",
            COMMAND_NAME,
            detail,
        )


def on_process_start() -> None:
    global _runtime, _model_warned
    _runtime = None
    _model_warned = False
    try:
        root = find_repo_root(Path(__file__))
        if root is None:
            logger.warning("night_digest: repository root not found; module inactive")
            return
        data_dir = root / "modsdata" / MOD_NAME
        params = load_params(data_dir / PARAMS_FILE_NAME)
        state = load_state(data_dir / IMPRESSIONS_FILE_NAME)
        _runtime = _Runtime(params, state, data_dir)
    except Exception:
        _runtime = None
        logger.warning("night_digest: initialization failed; module inactive")


def on_process_stop() -> None:
    global _runtime
    _runtime = None


def scheduled_jobs() -> tuple[tuple[float, object], ...]:
    try:
        runtime = _runtime
        if runtime is None:
            return ()
        return ((float(runtime.params.tick_seconds), runtime.tick),)
    except Exception:
        logger.warning("night_digest: scheduled_jobs failed")
        return ()


def on_event(name: object, payload: object) -> None:
    """可选消费入睡事件；未收到时固定时刻兜底完全独立可用。"""
    if name != "on_entering_sleep":
        return
    try:
        runtime = _runtime
        if runtime is None:
            return
        cycle = payload.get("cycle_id") if isinstance(payload, dict) else None
        if isinstance(cycle, str) and cycle.strip():
            key = f"sleep:{cycle.strip()}"
        else:
            stamp = time.localtime(_now())
            key = f"sleep:{stamp.tm_year}:{stamp.tm_yday}"
        if runtime.last_attempt_key == key:
            return
        if runtime.request(trigger="sleep_rhythm"):
            runtime.last_attempt_key = key
    except Exception:
        logger.warning("night_digest: sleep trigger failed; scheduled fallback remains available")


def dynamic_blocks(turn: object) -> tuple[str, ...]:
    try:
        runtime = _runtime
        if runtime is None:
            return ()
        return digest.render_dynamic_block(runtime.state.impression)
    except Exception:
        logger.warning("night_digest: dynamic block failed; nothing injected")
        return ()


def exposed_state() -> dict:
    try:
        runtime = _runtime
        if runtime is None:
            return {}
        state = runtime.state
        return {
            "impression": state.impression,
            "last_digest_at": state.last_digest_at,
            "cursor": state.cursor,
            "cursor_start": state.last_start_id,
            "cursor_end": state.last_end_id,
            "slots": list(registered_slots()),
            "last_returned_slots": list(state.last_slots),
            "last_dropped_slots": list(state.last_dropped),
            "queued": bool(runtime.pending_since),
            "last_summary": runtime.last_summary,
        }
    except Exception:
        logger.warning("night_digest: exposed_state failed")
        return {}


def registered_slots() -> tuple[str, ...]:
    return tuple(card.slot for card in registered_cards())


def _command(argument: object) -> str:
    """管理员调试入口；自身不吞异常，宿主 CC-03 统一鉴权与失败隔离。"""
    runtime = _runtime
    if runtime is None:
        return "night_digest 未激活"
    parts = (argument if isinstance(argument, str) else "").split()
    if not parts:
        return USAGE
    if parts[0].lower() == "status" and len(parts) == 1:
        state = runtime.state
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(state.last_digest_at)) if state.last_digest_at else "从未"
        slots = "、".join(registered_slots()) or "无"
        return (
            f"最近反刍：{stamp}｜游标：{state.last_start_id} → {state.last_end_id}\n"
            f"已挂载槽位：{slots}\n最新阶段印象：{state.impression or '（留空，零注入）'}\n"
            f"{runtime.last_summary}"
        )
    if parts[0].lower() == "run" and len(parts) == 1:
        accepted = runtime.request(trigger="manual")
        if accepted:
            return "已提交夜间联合反刍（跳过时间等待；仅消费新增实质双边对话），完成后按槽位回传"
        return runtime.last_summary + "\n本次未提交（无实质新增 / 已排队 / 队列不可用）"
    return USAGE
