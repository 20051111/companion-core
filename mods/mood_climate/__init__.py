"""``mood_climate`` 宿主入口（唯一入口；模块级零 IO / 零日志 / 零并发原语）。

边界（mods/AGENTS.md 红线 + DESIGN.md / LINKAGE.md / MOD_SPEC.md §3）：

- **模块级零副作用**：import 本模块不读文件、不写文件、不打日志、不起后台执行体 / 定时器；
  ``params.yaml`` 与 ``state.json`` 只在 ``on_process_start()`` 读取。
- **只读内核数据**：只经 ``bind_view`` 注入的只读句柄调 ``active_window()`` / ``system_state()``；
  **绝不**自开 ``memory/``（含 ``raw_logs.jsonl``）与 ``data/episodic.db``。
- **零主动通道**：不实现 ``poll_outbound`` / ``gate_signal``，不调用任何宿主主动回合或出站投递，
  不伪造 user 行；本 mod 只做「纯状态演化 + 后台评估 + 动态区尾部注入 + 只读状态 / 事件暴露」。
- **主线程同步钩子零模型调用**（MOD_SPEC §3.4 fast_worker 规范）：``on_turn_start`` /
  ``on_turn_end`` / ``dynamic_blocks`` 只读规则与标记；评估一律经 ``bind_fast_worker`` 注入的
  ``submit`` 投递到宿主 CC-07 独立串行队列。
- **无锁并发模型**：模块级句柄与运行态只做**单次引用读取**到局部变量；``ClimateState`` 为不可变
  数据类，任何演化都用 ``dataclasses.replace`` 生成新实例后**整体替换引用**，绝不原地改；
  ``pending_since`` / ``settled_day`` / ``turn_seen`` / ``blocked_end_id`` 均为单次赋值语义。
- **动态区注入**：只走 ``dynamic_blocks``（宿主包裹 + ``xml_escape``，位于最新用户消息之前），
  **绝不进 ``system_instruction``**；平稳区零注入。
- **失败隔离**：任何钩子异常 → 1 条日志 + 就地降级，绝不抛给宿主；命令 handler 自身不吞异常
  （由宿主统一记 1 条 ERROR）。
- **不 import** ``app``、其它 mod、``google.genai``、``openai``。

已知限制（DESIGN.md §九）：游标只覆盖 ``host.active_window()`` 内的消息；窗口外历史无法重读，
按降级处理，不自造读取通道。
"""
from __future__ import annotations

import logging
import time
from dataclasses import replace
from pathlib import Path

from . import evaluator
from .climate import (
    ClimateParams,
    ClimateState,
    apply_assessment,
    apply_proactive_outcome,
    decay,
    dynamic_blocks as _climate_blocks,
    is_unix_time,
    overnight,
    snapshot,
)
from .params import PARAMS_FILE_NAME, Params, load_params
from .store import load_state, save_state, state_file
from .window import select_batch

logger = logging.getLogger(__name__)

__all__ = (
    "COMMAND_NAME", "MOD_NAME", "USAGE", "bind_background_client_factory", "bind_commands",
    "bind_fast_worker", "bind_peer", "bind_view", "dynamic_blocks", "exposed_state", "find_repo_root",
    "on_event", "on_process_start", "on_process_stop", "on_turn_end", "scheduled_jobs",
)

MOD_NAME = "mood_climate"
COMMAND_NAME = "/mood"
USAGE = "/mood status | eval | set <心情> <粘人度> [reason] | overnight"

#: ``/mood set`` 允许的姿态标签（映射为相对基线的偏移方向）。
_MOOD_LABELS = {"暖": 1, "平": 0, "闷": -1}
_CLINGINESS_LABELS = {"贴近": 1, "常态": 0, "收着": -1}

#: ``mind_spark`` 广播的主动结果事件名与合法结果值。
_PROACTIVE_OUTCOME_EVENT = "on_proactive_outcome"
_PROACTIVE_OUTCOMES = ("engaged", "unanswered")

#: 事件缺 ``reason`` / 原因非法时的固定客观文案（不编造任何线下经历）。
_PROACTIVE_FALLBACK_REASON = {
    "engaged": "用户明确回应了上一条主动消息",
    "unanswered": "上一条主动消息发出后长时间未收到新用户回复",
}

#: 事件原因长度上限（与 ``apply_assessment`` / 存储层口径一致）。
_PROACTIVE_REASON_MAX_CHARS = 60

#: 排队中的评估任务最长保留时间；超时视为队列已丢弃，允许重新提交（防永久卡死）。
_PENDING_TTL_SECONDS = 1800

#: ``/mood eval`` 未投递时的**原因码 → 即时回复**（每条都必须含「未提交」，便于联调定位）。
_EVAL_REJECT_TEXT = {
    "queued": "评估未提交（已有一次评估在排队，未过保留期）",
    "no_queue": (
        "评估未提交（宿主后台队列不可用：未注入 fast_worker 提交句柄）。"
        "后台队列未启用（async_worker.enabled=false），评估功能不可用；详见 config.yaml"
    ),
    "no_view": "评估未提交（宿主只读视图未绑定）",
    "unavailable": "评估未提交（宿主活跃窗口读取失败或返回值不可用）",
    "empty_window": "评估未提交（宿主活跃窗口为空：宿主游标已推进，窗口外历史不可重读）",
    "no_new": "评估未提交（无新增双边对话：窗口内消息均不高于当前水位）",
    "no_bilateral": "评估未提交（新增消息尚未构成完整双边轮次）",
    "not_ready": "评估未提交（未到冷却 / 长聊阈值）",
    "submit_failed": "评估未提交（宿主队列拒绝了本次投递）",
    "rejected": "评估未提交（宿主队列未返回任务句柄）",
}

#: 已提示过「无后台模型」之后不再重复刷日志。
_model_warned = False

_view: object | None = None
_peer: object | None = None
_factory: object | None = None
_submit: object | None = None
_runtime: "_Runtime | None" = None


def _now() -> float:
    return time.time()


def find_repo_root(source: Path) -> Path | None:
    """向上寻找同时含 ``ARCHITECTURE.md`` 与 ``config.example.yaml`` 的仓库根；不做任何写操作。"""
    try:
        for parent in Path(source).resolve().parents:
            if (parent / "ARCHITECTURE.md").is_file() and (parent / "config.example.yaml").is_file():
                return parent
    except Exception:
        return None
    return None


class _Runtime:
    """启动期固化的参数 + 可变状态；**无锁**：状态靠不可变实例整体替换，标记靠单次赋值。"""

    __slots__ = ("params", "climate", "state", "path", "pending_since", "settled_day", "turn_seen",
                 "blocked_end_id")

    def __init__(self, params: Params, climate: ClimateParams, state: ClimateState, path: Path) -> None:
        self.params = params
        self.climate = climate
        self.state = state
        self.path = path
        self.pending_since = 0.0
        self.settled_day: tuple[int, int] | None = None
        self.turn_seen = False
        #: 内存态「放弃水位」：本轮切出批次后被放弃时记录 ``batch.end_id``。
        #: 不落盘、不进 ``exposed_state``、不打日志；只有 ``msg_id`` 更大的新消息出现才放行。
        self.blocked_end_id = 0

    # ------------------------------------------------------------------ 只读视图
    def window_state(self) -> tuple[tuple, str]:
        """读一次宿主活跃窗口，返回 ``(消息元组, 状态码)``。

        状态码：``ok`` / ``no_view``（宿主未注入只读视图）/ ``unavailable``（读取抛异常或返回值不可用）。
        失败一律按空窗口降级，**绝不**自造读取通道；状态码只用于把真实原因回报给管理员命令。
        """
        view = _view
        if view is None:
            return (), "no_view"
        try:
            messages = view.active_window()
        except Exception:
            logger.warning("mood_climate: active_window() failed; treating window as empty")
            return (), "unavailable"
        if messages is None:
            return (), "unavailable"
        try:
            return (messages if isinstance(messages, tuple) else tuple(messages)), "ok"
        except TypeError:
            logger.warning("mood_climate: active_window() returned an unusable value; treating window as empty")
            return (), "unavailable"

    def window(self) -> tuple:
        return self.window_state()[0]

    def current(self, now: float) -> ClimateState:
        """按客观时间结算自然衰减后的**临时副本**（不落盘、不改游标）。"""
        return decay(self.state, self.climate, now)

    def view(self, now: float) -> dict:
        return snapshot(self.current(now), self.climate)

    def blocks(self, now: float) -> tuple[str, ...]:
        blocks = _climate_blocks(self.current(now), self.climate)
        return blocks if isinstance(blocks, tuple) else tuple(blocks)

    # ------------------------------------------------------------------ 落盘
    def commit(self, state: ClimateState) -> bool:
        """原子落盘成功后整体替换内存状态引用；失败 → 1 条 WARNING 且**不推进游标**。"""
        if not save_state(self.path, state):
            logger.warning("mood_climate: state not persisted; keeping previous state and cursor")
            return False
        self.state = state
        return True

    # ------------------------------------------------------------------ 隔夜沉淀（纯规则）
    def settle(self, now: float) -> bool:
        settled = overnight(self.state, self.climate, now)
        return self.commit(settled)

    # ------------------------------------------------------------------ 评估
    def watermark(self, *, force: bool = False) -> int:
        """有效游标：已落盘游标与内存态放弃水位取大者；``force=True`` 忽略内存态放弃水位。"""
        state = self.state
        if force:
            return state.cursor
        blocked = self.blocked_end_id
        return state.cursor if state.cursor >= blocked else blocked

    def has_new(self, window: tuple, *, force: bool = False) -> bool:
        limit = self.watermark(force=force)
        for message in window:
            msg_id = getattr(message, "msg_id", None)
            if type(msg_id) is int and msg_id > limit:
                return True
        return False

    def select(self, window: tuple, now: float, *, force: bool):
        """纯切片 / 预检：零模型调用、零写盘、零日志。预检与任务内用**完全相同**的参数。"""
        state = self.state
        params = self.params
        return select_batch(
            window,
            cursor=self.watermark(force=force),
            now=now,
            last_eval_at=max(state.last_eval_at, state.updated_at),
            cooldown_seconds=params.cooldown_seconds,
            long_chat_seconds=params.long_chat_seconds,
            min_turns=params.min_turns,
            force=force,
        )

    def run_evaluation(self, *, force: bool) -> None:
        """在 CC-07 串行队列内执行：先切批次（游标防重 + 双边必需），再造 client 调模型。"""
        global _model_warned
        now = _now()
        window = self.window()
        try:
            batch = self.select(window, now, force=force)
        except Exception:
            logger.warning("mood_climate: batch selection failed; round abandoned")
            return
        if batch is None:
            return  # 无新增 / 未冷却 / 非双边 / 单薄交互 → 零模型调用

        def abandon() -> None:
            # 记内存态放弃水位：同一窗口不重复投递，出现更新消息后自动放行。零日志。
            self.blocked_end_id = batch.end_id

        try:
            factory = _factory
            if not callable(factory):
                abandon()
                if not _model_warned:
                    _model_warned = True
                    logger.warning("mood_climate: no background client factory; evaluation stays off")
                return
            try:
                client = factory(
                    json_schema=evaluator.build_task_card(),
                    result_key=evaluator.RESULT_KEY,
                    tail=evaluator.TASK_TAIL,
                )
            except Exception:
                abandon()
                logger.warning("mood_climate: background client construction failed; round abandoned")
                return
            if client is None:
                abandon()
                return  # 宿主已限频告警；无模型可用时该功能停摆，不假装有

            assessment = evaluator.evaluate(
                client, context=batch.context, new=batch.new, state_view=self.view(now),
            )
            if assessment is None:
                abandon()
                return  # 失败 / 非法 → 放弃本轮，游标不动

            if self.state.cursor >= batch.end_id:
                return  # 已被其它轮次消费；不算放弃
            try:
                updated = apply_assessment(self.state, self.climate, assessment, batch.end_id, now)
            except Exception:
                abandon()
                logger.warning("mood_climate: assessment rejected by climate rules; cursor not advanced")
                return
            if not self.commit(updated):
                abandon()
                return
            self.blocked_end_id = 0
        except Exception:
            abandon()
            logger.warning("mood_climate: background evaluation job failed; round abandoned")

    def submit_evaluation(self, *, force: bool, window: tuple | None = None,
                          window_status: str = "ok") -> str:
        """把一次评估投递到宿主串行队列，返回**原因码**（``submitted`` = 已投递）。

        ``request_evaluation`` 只保留布尔契约；本方法额外区分未投递的真实原因，供 ``/mood eval``
        即时回报，避免「评估未提交」把宿主侧窗口为空 / 队列未注入 / 排队中混为一谈。
        """
        now = _now()
        pending = self.pending_since
        if pending and now - pending < _PENDING_TTL_SECONDS:
            return "queued"
        submit = _submit
        if not callable(submit):
            return "no_queue"
        if window is None:
            window, window_status = self.window_state()
        if window_status != "ok":
            return window_status
        if not window:
            return "empty_window"
        if not self.has_new(window, force=force):
            return "no_new"
        # 投递前就绪预检：纯函数、零模型调用、零写盘、零日志；未就绪则队列保持为空。
        # 预检与任务内用**完全相同**的参数（force 档位一致），因此不会误报「已提交」。
        try:
            if self.select(window, now, force=force) is None:
                return "no_bilateral" if force else "not_ready"
        except Exception:
            return "not_ready"
        self.pending_since = now

        def job() -> None:
            try:
                self.run_evaluation(force=force)
            except Exception:
                # 绝不把异常抛给调度器：只记 1 条日志，本轮放弃、游标不动。
                logger.warning("mood_climate: background evaluation job failed; round abandoned")
            finally:
                self.pending_since = 0.0

        try:
            future = submit(job, priority="low")
        except Exception:
            self.pending_since = 0.0
            logger.warning("mood_climate: fast worker submission failed")
            return "submit_failed"
        if future is None:
            self.pending_since = 0.0
            return "rejected"
        return "submitted"

    def request_evaluation(self, *, force: bool, window: tuple | None = None) -> bool:
        """把一次评估投递到宿主串行队列；``False`` = 未投递（无新增 / 未就绪 / 队列不可用 / 排队中）。"""
        return self.submit_evaluation(force=force, window=window) == "submitted"

    # ------------------------------------------------------------------ 定时轻量检查
    def tick(self) -> None:
        now = _now()
        stamp = time.localtime(now)
        day = (stamp.tm_year, stamp.tm_yday)
        if stamp.tm_hour == self.params.overnight_hour and self.settled_day != day:
            self.settled_day = day
            try:
                self.settle(now)
            except Exception:
                logger.warning("mood_climate: scheduled overnight settle failed")
        window, status = self.window_state()
        self.submit_evaluation(force=False, window=window, window_status=status)


# ---------------------------------------------------------------------- 宿主句柄注入
def bind_view(view: object | None) -> None:
    """只读数据口；``None`` = 无视图（退回独立运行，绝不自造读取通道）。"""
    global _view
    _view = view


def bind_peer(peer: object | None) -> None:
    """mod 间协作口；本 mod 只暴露状态、不发布事件，句柄仅保留备用。"""
    global _peer
    _peer = peer


def bind_background_client_factory(factory: object | None) -> None:
    """per-task 后台 client 工厂（CC-06 动态任务卡）；``None`` = 无模型可用。"""
    global _factory
    _factory = factory


def bind_fast_worker(submit: object | None) -> None:
    """CC-07 串行队列提交句柄；``None`` = 队列不可用，评估功能停摆。"""
    global _submit
    _submit = submit


def bind_commands(register: object) -> None:
    """CC-03：只经宿主 ``register`` 回调注册管理员命令；名称必须匹配宿主命令名规则。"""
    if not callable(register):
        return
    register(COMMAND_NAME, _command, usage=USAGE)


# ---------------------------------------------------------------------- 生命周期
def on_process_start() -> None:
    """读取 ``modsdata/mood_climate/params.yaml`` 与 ``state.json``；任何失败 → 本 mod 保持未激活。"""
    global _runtime, _model_warned
    _runtime = None
    _model_warned = False
    try:
        root = find_repo_root(Path(__file__))
        if root is None:
            logger.warning("mood_climate: repository root not found; module stays inactive")
            return
        data_dir = root / "modsdata" / MOD_NAME
        params = load_params(data_dir / PARAMS_FILE_NAME)
        climate = params.climate_params()
        path = state_file(data_dir)
        state = load_state(path, climate, _now())
        _runtime = _Runtime(params, climate, state, path)
    except Exception:
        logger.warning("mood_climate: initialization failed; module stays inactive")
        _runtime = None


def on_process_stop() -> None:
    global _runtime
    _runtime = None


def on_turn_end(turn: object, reply: object) -> None:
    """主线程同步钩子：只记标记，**绝不**在此同步调模型。"""
    runtime = _runtime
    if runtime is not None:
        runtime.turn_seen = True


# ---------------------------------------------------------------------- 动态区注入 / 状态暴露
def dynamic_blocks(turn: object) -> tuple[str, ...]:
    """情绪底色块（平稳区返回 ``()``）；只走动态区尾部注入，绝不进 ``system_instruction``。"""
    try:
        runtime = _runtime
        if runtime is None:
            return ()
        return runtime.blocks(_now())
    except Exception:
        logger.warning("mood_climate: dynamic block failed")
        return ()


def exposed_state() -> dict:
    """纯 JSON 只读状态；``mood`` / ``clinginess`` 为姿态标签（供其它 Mod 只读消费）。"""
    try:
        runtime = _runtime
        if runtime is None:
            return {}
        view = runtime.view(_now())
        return {
            "mood": view["valence_label"],
            "clinginess": view["clinginess_label"],
            "reason": view["reason"],
            "cursor": view["cursor"],
            "updated_at": view["updated_at"],
            "last_eval_at": view["last_eval_at"],
            "valence_value": view["valence"],
            "clinginess_value": view["clinginess"],
            "valence_base": view["valence_base"],
            "clinginess_base": view["clinginess_base"],
        }
    except Exception:
        logger.warning("mood_climate: exposed_state failed")
        return {}


def scheduled_jobs() -> tuple[tuple[float, object], ...]:
    """只做轻量冷却检查并把评估投递到 fast 队列；回调内零模型调用。"""
    try:
        runtime = _runtime
        if runtime is None:
            return ()
        interval = float(runtime.params.tick_seconds)
        if not interval > 0:
            return ()
        return ((interval, runtime.tick),)
    except Exception:
        logger.warning("mood_climate: scheduled_jobs failed")
        return ()


def _proactive_reason(outcome: str, payload: dict) -> str:
    """取事件里的客观原因；非法 / 缺失时用固定客观文案，长度截断到 60 字。"""
    reason = payload.get("reason")
    if not isinstance(reason, str) or not reason.isprintable():
        return _PROACTIVE_FALLBACK_REASON[outcome]
    reason = reason.strip()[:_PROACTIVE_REASON_MAX_CHARS]
    return reason or _PROACTIVE_FALLBACK_REASON[outcome]


def on_event(name: object, payload: object) -> None:
    """消费 ``sleep_rhythm`` 的 ``on_woke_up``（隔夜沉淀）与 ``mind_spark`` 的
    ``on_proactive_outcome``（主动结果落定 → 粘人度确定性微调）；其它事件忽略。"""
    if name == "on_woke_up":
        try:
            runtime = _runtime
            if runtime is None:
                return
            now = _now()
            stamp = time.localtime(now)
            runtime.settled_day = (stamp.tm_year, stamp.tm_yday)
            runtime.settle(now)
        except Exception:
            logger.warning("mood_climate: on_woke_up settle failed")
        return
    if name != _PROACTIVE_OUTCOME_EVENT:
        return
    try:
        runtime = _runtime
        if runtime is None or not isinstance(payload, dict):
            return
        outcome = payload.get("outcome")
        at = payload.get("at")
        if outcome not in _PROACTIVE_OUTCOMES or not is_unix_time(at):
            return  # 非法 payload → 静默忽略：零状态变更、零异常
        updated = apply_proactive_outcome(
            runtime.state,
            runtime.climate,
            direction=1 if outcome == "engaged" else -1,
            reason=_proactive_reason(outcome, payload),
            now=at,
        )
        runtime.commit(updated)  # 落盘失败 → commit 内记 1 条 WARNING 且不动内存态
    except Exception:
        logger.warning("mood_climate: on_proactive_outcome handling failed")


# ---------------------------------------------------------------------- 管理员命令
def _label_value(token: str, labels: dict[str, int], base: float, band: float) -> float | None:
    """姿态标签或 0–100 数值 → 状态值；非法返回 ``None``。"""
    if token in labels:
        span = max(2 * band, 10)
        return max(0.0, min(100.0, base + labels[token] * span))
    try:
        value = float(token)
    except (TypeError, ValueError):
        return None
    if not 0 <= value <= 100:
        return None
    return value


def _command(argument: object) -> str:
    """``/mood`` 处理器：必须返回 ``str``，自身不吞异常（由宿主统一记 1 条 ERROR）。"""
    runtime = _runtime
    if runtime is None:
        return "mood_climate 未激活"
    parts = (argument if isinstance(argument, str) else "").split()
    if not parts:
        return USAGE
    action = parts[0].lower()
    now = _now()

    if action == "status":
        view = runtime.view(now)
        return (
            f"心情 {view['valence_label']}（{view['valence']:.1f}，基线 {view['valence_base']:.1f}）｜"
            f"粘人度 {view['clinginess_label']}（{view['clinginess']:.1f}，基线 {view['clinginess_base']:.1f}）\n"
            f"原因：{view['reason'] or '（无）'}\n"
            f"游标：{view['cursor']}｜最近评估：{view['last_eval_at']:.0f}｜最近更新：{view['updated_at']:.0f}"
        )

    if action == "eval":
        window, status = runtime.window_state()
        code = runtime.submit_evaluation(force=True, window=window, window_status=status)
        if code == "submitted":
            return "已提交一次增量评估（跳过冷却等待）"
        return _EVAL_REJECT_TEXT.get(code, "评估未提交（原因未知）")

    if action == "set":
        if len(parts) < 3:
            return USAGE
        valence = _label_value(parts[1], _MOOD_LABELS, runtime.climate.valence_base,
                               runtime.climate.neutral_band)
        clinginess = _label_value(parts[2], _CLINGINESS_LABELS, runtime.climate.clinginess_base,
                                  runtime.climate.neutral_band)
        if valence is None or clinginess is None:
            return "参数无效：心情用 暖/平/闷 或 0–100，粘人度用 贴近/常态/收着 或 0–100"
        reason = " ".join(parts[3:]).strip()
        if len(reason) > evaluator.MAX_REASON_CHARS or not reason.isprintable():
            return "原因必须是不超过 60 字的单行短句"
        candidate = replace(runtime.state, valence=valence, clinginess=clinginess,
                            reason=reason, updated_at=now)
        labels = snapshot(candidate, runtime.climate)
        if (labels["valence_label"], labels["clinginess_label"]) == ("平", "常态"):
            candidate = replace(candidate, reason="")
        elif not reason:
            return "偏离平稳区时必须给出客观原因"
        if not runtime.commit(candidate):
            return "状态写入失败"
        return f"已设定：心情 {labels['valence_label']}｜粘人度 {labels['clinginess_label']}"

    if action == "overnight":
        stamp = time.localtime(now)
        runtime.settled_day = (stamp.tm_year, stamp.tm_yday)
        if not runtime.settle(now):
            return "隔夜沉淀写入失败"
        return "已执行一次隔夜沉淀"

    return USAGE
