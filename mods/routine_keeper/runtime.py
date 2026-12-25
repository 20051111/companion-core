"""routine_keeper 的宿主编排；不启动执行器，模型调用只由宿主队列执行。"""
from __future__ import annotations

import logging
from _thread import RLock
from collections import deque
from datetime import datetime, timedelta

from . import intake, schedule, vocab
from .engine import ReminderEngine
from .params import DEFAULTS, load_params
from .state import ReminderStore

logger = logging.getLogger(__name__)


def _field(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


# A-22：假确认硬禁令。提示词级「不要声称已设置」压不住主模型，仍会回「好，我收到你的提醒了」。
_NO_FALSE_CONFIRM = (
    '若本轮回复出现「已设好 / 已记下 / 收到你的提醒 / 已安排」等表述即视为错误，'
    '必须如实说明「还没确认生效」。'
)


def _message(outcome):
    if outcome.status == intake.STATUS_UNAVAILABLE:
        return '后台解析队列或模型不可用，这次托付未生效，不要承诺已设置。' + _NO_FALSE_CONFIRM
    if outcome.status == intake.STATUS_FAILED:
        return ('本次托付处理失败，未确认生效，请如实告知并请用户稍后重试。'
                + _NO_FALSE_CONFIRM)
    if outcome.status == intake.STATUS_ASK:
        if outcome.reason in intake._REASON_QUESTIONS or outcome.reason == 'time_conflict':
            detail = outcome.feedback or outcome.question
        else:
            detail = outcome.question
        return f'尚未设置或更改提醒，请自然追问：{detail}'
    return outcome.feedback


def _classify_question_kind(text: str) -> str:
    """判断追问文案属于“缺钟点”还是“缺上午/晚上”，用于避免前后台重复发问。"""
    if not isinstance(text, str) or not text:
        return ''
    has_am = any(w in text for w in ('上午', '早上', '清晨', '凌晨', '早'))
    has_pm = any(w in text for w in ('下午', '晚上', '傍晚', '夜里', '晚'))
    if has_am and has_pm:
        return 'ambiguous_time'
    if any(w in text for w in ('几点', '具体时间', '具体钟点', '什么时候', '啥时候')):
        return 'missing_time'
    return ''


def _reply_asked_kind(reply: object, expected_hint: str) -> str:
    if not isinstance(reply, str) or not reply.strip() or not expected_hint:
        return ''
    has_q = any(ch in reply for ch in ('？', '?', '呀', '吗', '呢'))
    if not has_q:
        return ''
    kind = _classify_question_kind(reply)
    return kind if kind == expected_hint else ''


class Runtime:
    """一个宿主实例共用一个清单和锁。可先绑定句柄再 start，也可直接传数据目录。"""

    def __init__(self, data_dir=None, params=None, *, clock=None, view=None, peer=None,
                 rules=None, host_turn=None, submit=None, factory=None, client_factory=None,
                 fast_followup: bool = True):
        self.lock = RLock()
        self.clock = clock or datetime.now
        self._params_override = params
        self.params = params or DEFAULTS
        self.view, self.peer, self.host_turn = view, peer, host_turn
        self.submit = submit
        self.factory = factory if factory is not None else client_factory
        self._fast_followup = bool(fast_followup)
        self.store = self.engine = self.intake = None
        self.rules = None
        self._registered = set()
        self._recent_turns = deque(maxlen=32)
        self._waiting = deque()
        self._notes = []
        self._fallback = []
        self._last_asked_key = None
        self._queued = False
        self._pending_hint = ''
        self._recent_reply_asked = None
        if rules is not None:
            self.bind_rules(rules)
        if data_dir is not None:
            self.start(data_dir, params=params)

    @property
    def active(self):
        return self.engine is not None

    @property
    def tick_seconds(self):
        return self.params.tick_seconds

    def now(self):
        return schedule.coerce_now(self.clock())

    def start(self, data_dir, params=None):
        with self.lock:
            if self.active:
                self.stop()
            try:
                self.params = params or self._params_override or load_params(data_dir)
                self.store = ReminderStore(data_dir)
            except Exception as exc:
                # 清单损坏时保持停用，绝不用空清单回写覆盖用户原件。
                self._unregister_all()
                logger.warning('routine_keeper: startup failed (%s)', type(exc).__name__)
                return None
            self.intake = intake.Intake(
                self.store, clock=self.clock, submit=self.submit, client_factory=self.factory, lock=self.lock,
                clarification_minutes=self.params.clarification_minutes, refresh_rules=self.refresh_rule,
                fast_followup=self._fast_followup,
            )
            self.engine = ReminderEngine(
                self.store, host_turn=self.host_turn, view=self.view, rules=self.rules, peer=self.peer,
                submit=self.submit, factory=self.factory, clock=self.clock, params=self.params,
                lock=self.lock,
            )
            self._restore_rules()
            self.intake.pending()  # 启动时清理过期追问，仍有效的保留原始时间锚点。
        return self

    def stop(self):
        with self.lock:
            if self.active:
                self.engine.close()
                self.intake.bind_worker(None, None)
            self._unregister_all()
            self.store = self.intake = self.engine = None
            self._recent_turns.clear()
            self._queued = False
            self._waiting.clear()
            self._notes.clear()
            self._fallback.clear()
            self._last_asked_key = None
            self._pending_hint = ''
            self._recent_reply_asked = None

    close = stop
    on_process_start = start
    on_process_stop = stop

    def bind_view(self, view):
        with self.lock:
            self.view = view
            if self.active:
                self.engine.view = view

    def bind_peer(self, peer):
        with self.lock:
            self.peer = peer
            if self.active:
                self.engine.peer = peer

    def bind_host_turn(self, handle):
        with self.lock:
            self.host_turn = handle
            if self.active:
                self.engine.host_turn = handle

    def bind_background_client_factory(self, factory):
        with self.lock:
            self.factory = factory
            self._update_worker()

    def bind_fast_worker(self, submit):
        with self.lock:
            self.submit = submit
            self._update_worker()

    def _update_worker(self):
        if self.active:
            self.engine.submit, self.engine.factory = self.submit, self.factory
            self.intake.bind_worker(self.submit, self.factory)

    def bind_rules(self, handle):
        with self.lock:
            if self.rules is not handle:
                self._unregister_all()
            self.rules = handle
            if self.active:
                self.engine.rules = handle
            self._restore_rules()

    def _register(self, spec):
        key = spec['rule_id']
        try:
            if self.rules.register(**spec) is False:
                logger.warning('routine_keeper: rule registration rejected (%s)', key)
                return
            self._registered.add(key)
        except Exception as exc:
            logger.warning('routine_keeper: rule registration failed (%s)', type(exc).__name__)

    def _unregister(self, key):
        if key in self._registered:
            try:
                self.rules.unregister(key)
            except Exception as exc:
                logger.warning('routine_keeper: rule removal failed (%s)', type(exc).__name__)
            self._registered.discard(key)

    def _unregister_all(self):
        for key in tuple(self._registered):
            self._unregister(key)

    def _restore_rules(self):
        if self.rules is None:
            return
        for spec in vocab.intent_rule_specs():
            if spec['rule_id'] not in self._registered:
                self._register(spec)
        for item in self.list():
            if item.recurring and item.active:
                self.refresh_rule(item.id)

    def refresh_rule(self, reminder_id):
        """同 ID register 是宿主的原子替换；暂停、删除或转为单次才注销。"""
        with self.lock:
            if not self.active or self.rules is None:
                return
            item = self.store.get(reminder_id)
            if not item or not item.recurring or not item.active:
                self._unregister(vocab.HABIT_RULE_PREFIX + reminder_id)
                return
            try:
                self._register(vocab.habit_rule(item.id, item.text, item.keywords))
            except ValueError:
                logger.warning('routine_keeper: invalid habit rule')

    def on_rule_hits(self, turn, hits):
        # 顺延命中并不是新托付；是否有待补充的问题由持久化的 Intake 判定。
        direct = tuple(_field(hit, 'rule_id', hit) for hit in hits
                       if not _field(hit, 'carried') and _field(hit, 'owner', 'routine_keeper') == 'routine_keeper')
        return self.on_turn_start(turn, direct)

    def _check_pending_expired(self, now=None):
        stale = self.store.pending
        if stale is not None and self.intake.pending(now) is None:
            self._discard_questions()
            self._fallback.append(intake.IntakeOutcome(
                intake.STATUS_IGNORED,
                feedback=f'上一项待澄清托付「{stale.text}」已超时未确认，未创建提醒；如仍需提醒请再说一次。',
                reason='pending_expired',
            ))

    def _precheck_hint(self, text, direct, now, *, busy_followup: bool = False):
        """0ms 只读时间缺口预检，指导主模型本轮自然接话，不替用户猜时段、不与后台重复提问。"""
        normalized = schedule._normalize(text)
        if busy_followup:
            pre = schedule.parse_time_expression(text, now=now)
            if pre.reason == schedule.ASK_AMBIGUOUS_TIME and intake._has_date_or_cycle_anchor(normalized):
                return 'ambiguous_time'
            return ''
        pending = self.store.pending
        if pending is not None:
            pre = schedule.parse_time_expression(text, now=now)
            if (pre.reason == schedule.ASK_AMBIGUOUS_TIME
                    and not intake._extract_context_hints(pending.text, pending.question)[1]):
                return 'ambiguous_time'
            return ''
        if vocab.CREATE_RULE_ID in direct:
            pre = schedule.parse_time_expression(text, now=now)
            if pre.reason == schedule.ASK_MISSING_TIME:
                return 'missing_time'
            if pre.reason == schedule.ASK_AMBIGUOUS_TIME:
                return 'ambiguous_time'
        return ''

    def on_turn_start(self, turn, rule_ids=()):
        with self.lock:
            if not self.active:
                return None
            ids = _field(turn, 'msg_ids')
            key = tuple(ids) if ids else turn
            if key in self._recent_turns:
                return None
            self._recent_turns.append(key)
            self._queued = False
            self._pending_hint = ''
            self.poll()
            text = _field(turn, 'text', '')
            if not isinstance(text, str) or not text.strip():
                return None
            all_direct = tuple(
                rule for rule in rule_ids
                if isinstance(rule, str)
                and (rule in vocab.INTENT_RULE_IDS or rule.startswith(vocab.HABIT_RULE_PREFIX))
            )
            direct = tuple(rule for rule in all_direct if rule in vocab.INTENT_RULE_IDS)
            timestamp = _field(turn, 'now')
            now = schedule.coerce_now(timestamp) if timestamp is not None else self.now()
            self._check_pending_expired(now)
            if self.intake.busy:
                # 先保留原时间：前一条可能返回追问，下一条即使没有命中也可能是答案。
                if len(self._waiting) >= 32:
                    outcome = intake.IntakeOutcome(intake.STATUS_UNAVAILABLE, reason='backlog_full')
                    self._notes.append(outcome)
                    return outcome
                self._waiting.append((text, all_direct, now))
                normalized = schedule._normalize(text)
                has_time_cue = bool(
                    schedule._CLOCK_RE.search(normalized)
                    or intake._has_date_or_cycle_anchor(normalized)
                    or any(word in normalized for word in schedule._MERIDIEM_ALL)
                )
                self._queued = bool(direct or self.store.pending or has_time_cue)
                if self._queued:
                    self._pending_hint = self._precheck_hint(text, direct, now, busy_followup=True)
                return intake.IntakeOutcome(intake.STATUS_QUEUED, reason='busy')
            outcome = self._receive(text, all_direct, now)
            self._queued = outcome.status == intake.STATUS_QUEUED
            if self._queued:
                self._pending_hint = self._precheck_hint(text, direct, now, busy_followup=False)
            return outcome

    def _receive(self, text, direct, now):
        try:
            outcome = self.intake.receive(text, rule_ids=direct, now=now)
        except Exception as exc:
            logger.warning('routine_keeper: intake failed (%s)', type(exc).__name__)
            outcome = intake.IntakeOutcome(intake.STATUS_FAILED, reason='intake_failed')
        if _message(outcome):
            self._discard_questions()
            self._append_note(outcome)
        return outcome

    def _append_note(self, outcome):
        """同一回执只排队一次；新追问替换同待澄清的未发送旧追问，避免重复拼接。"""
        if outcome.status == intake.STATUS_ASK and outcome.pending and outcome.question:
            self._notes[:] = [
                note for note in self._notes
                if not (note.status == intake.STATUS_ASK and note.pending and note.question == outcome.question)
            ]
        key = (outcome.status, _message(outcome), outcome.reason)
        if any((note.status, _message(note), note.reason) == key
               for note in (*self._fallback, *self._notes)):
            return
        self._notes.append(outcome)

    def _discard_questions(self):
        pending = self.store.pending
        if pending is None:
            self._last_asked_key = None
        for notes in (self._notes, self._fallback):
            notes[:] = [note for note in notes if note.status != intake.STATUS_ASK or (
                note.pending and pending is not None and pending.question == note.question
            )]

    def poll(self, now=None):
        """只收已完成的解析回执，不等待队列，也不在前台请求主动回合。"""
        with self.lock:
            if not self.active:
                return None
            try:
                outcome = self.intake.poll(now)
            except Exception as exc:
                logger.warning('routine_keeper: parse receipt failed (%s)', type(exc).__name__)
                outcome = intake.IntakeOutcome(intake.STATUS_FAILED, reason='receipt_failed')
            if outcome and _message(outcome):
                self._discard_questions()
                self._append_note(outcome)
            while self._waiting and not self.intake.busy:
                self._receive(*self._waiting.popleft())
            return outcome

    def _take_notes(self, notes):
        # 等补充解析完成再决定是否仍需追问；若仅是闲聊，不丢掉尚未发出的原问题。
        ready, held = [], []
        for note in notes:
            if note.status == intake.STATUS_ASK:
                pending = self.store.pending
                if note.pending and (pending is None or pending.question != note.question):
                    continue
                if self.intake.busy:
                    held.append(note)
                    continue
            ready.append(note)
        notes[:] = held
        return ready

    def on_turn_end(self, turn=None, reply=None):
        with self.lock:
            hint = self._pending_hint
            self._queued = False
            self._pending_hint = ''
            asked = _reply_asked_kind(reply, hint)
            if asked:
                self._recent_reply_asked = (asked, self.now())
            return self.poll()

    def dynamic_blocks(self, turn=None):
        with self.lock:
            if not self.active:
                return ()
            self.poll()
            ready = self._take_notes(self._fallback) + self._take_notes(self._notes)
            lines = [_message(note) for note in ready]
            if self._queued and self.intake.busy:
                if self._pending_hint == 'missing_time':
                    lines.append(
                        '本轮托付尚在后台解析，未确认生效；对方未说明具体钟点：'
                        '请顺口自然问一句具体几点（不要声称已设置，不要抱怨系统没存上）。'
                        + _NO_FALSE_CONFIRM
                    )
                elif self._pending_hint == 'ambiguous_time':
                    lines.append(
                        '本轮时间尚在后台解析，未确认生效；未说明上午还是晚上：'
                        '请顺口自然确认一下是上午还是晚上（不要擅自替对方定成上午或晚上，不要声称已设置）。'
                        + _NO_FALSE_CONFIRM
                    )
                else:
                    lines.append(
                        '本轮托付尚在后台解析，未确认生效：自然简短应一句即可，不要声称已设置、更改或完成，'
                        '不要抱怨还没存上或让用户别指望你，也不要替后台追问具体时间（解析完成后会自动跟进）。'
                        + _NO_FALSE_CONFIRM
                    )
            if not lines:
                return ()
            text = '提醒托付反馈（只据以下事实自然回应）：\n' + '\n'.join(lines)
            return tuple(text[i:i + 2000] for i in range(0, min(len(text), 8000), 2000))

    def _already_asked_in_main_turn(self, note) -> bool:
        if note.status != intake.STATUS_ASK:
            return False
        # 补答触发的新确定性失败（含“本次未存上”）或冲突/过期/缺日期，绝不可被旧追问去重吞掉。
        if note.reason in ('time_conflict', schedule.ASK_EXPIRED, schedule.ASK_MISSING_ANCHOR,
                           schedule.ASK_INVALID_DATE, schedule.ASK_CONFLICT):
            return False
        if note.feedback and note.feedback != note.question:
            return False
        recent = self._recent_reply_asked
        if recent is None:
            return False
        asked_kind, asked_at = recent
        if self.now() - asked_at > timedelta(seconds=90):
            self._recent_reply_asked = None
            return False
        note_kind = _classify_question_kind(note.question)
        return bool(note_kind and note_kind == asked_kind)

    def _flush_notes(self):
        # 若解析晚于动态区构建，不要求用户再发一条消息才能收到确认或追问。
        with self.lock:
            if not self.active or not self._notes or self.engine.sleeping() or self.host_turn is None:
                return
            source = self.engine
            pending = self.store.pending
            candidates = self._take_notes(self._notes)
            # A-17（窄口径）：只有迟到失败回执不走主动补发——宿主回合绝不伪造 user 行，
            # 改由下一轮 dynamic_blocks 注入；成功确认与追问仍维持 proactive。
            deferred = []
            for note in candidates:
                if note.status in (intake.STATUS_FAILED, intake.STATUS_UNAVAILABLE):
                    self._fallback.append(note)
                else:
                    deferred.append(note)
            candidates = deferred
            notes = []
            asked_keys = []
            for note in candidates:
                if note.status == intake.STATUS_ASK and pending is not None:
                    ask_key = (pending.created_at, _message(note))
                    if ask_key == self._last_asked_key:
                        continue
                    if self._already_asked_in_main_turn(note):
                        self._last_asked_key = ask_key
                        self._recent_reply_asked = None
                        continue
                    asked_keys.append(ask_key)
                notes.append(note)
            if not notes:
                return
            sent_ask_key = asked_keys[-1] if asked_keys else None
            if sent_ask_key is not None:
                self._last_asked_key = sent_ask_key
            text = '\n'.join(_message(note) for note in notes)

        def received(future):
            try:
                if future is not None and future.result().status == 'ok':
                    return
            except Exception as exc:
                logger.warning('routine_keeper: feedback receipt failed (%s)', type(exc).__name__)
            # 拒绝或失败时只向下一轮动态区退回，不在每个 tick 再次主动打扰。
            with self.lock:
                if source is self.engine:
                    if sent_ask_key is not None and self._last_asked_key == sent_ask_key:
                        self._last_asked_key = None
                    pending = self.store.pending
                    for note in notes:
                        # 迟到的失败回执不能恢复已回答或被取代的追问。
                        if note.status == intake.STATUS_ASK and (
                            not pending or pending.question != note.question
                        ):
                            continue
                        self._fallback.append(note)

        try:
            receipt = source.host_turn.request_proactive(
                '仅就用户刚才的提醒托付自然简短跟进一句，不另开话题，不虚构经历，不要质疑或抱怨记录结果。\n' + text,
                scene='routine_keeper_feedback',
            )
            receipt.add_done_callback(received)
        except Exception as exc:
            logger.warning('routine_keeper: feedback submission failed (%s)', type(exc).__name__)
            received(None)

    def tick(self):
        with self.lock:
            if not self.active:
                return {}
            self.poll()
            self._check_pending_expired()
            engine = self.engine
        try:
            results = engine.tick()
        except Exception as exc:
            logger.warning('routine_keeper: tick failed (%s)', type(exc).__name__)
            results = {}
        self._flush_notes()
        return results

    def scheduled_jobs(self):
        return ((float(self.tick_seconds), self.tick),) if self.active else ()

    def list(self, *, include_archived=False):
        with self.lock:
            return self.store.list(include_archived=include_archived) if self.active else ()

    def manual_add(self, subject, *, time_rule, recurrence='once', keywords=(), now=None):
        with self.lock:
            if not self.active:
                return intake.IntakeOutcome(intake.STATUS_UNAVAILABLE, reason='inactive')
            return self.intake.manual_add(subject, time_rule=time_rule, recurrence=recurrence,
                                          keywords=keywords, now=now)

    def manage(self, action, target, *, request=None, now=None):
        with self.lock:
            if not self.active:
                return intake.IntakeOutcome(intake.STATUS_UNAVAILABLE, reason='inactive')
            action = {'del': 'cancel', 'delete': 'cancel', 'done': 'complete'}.get(action, action)
            return self.intake.manage(action, target, request=request, now=now)

    def fire(self, reminder_id):
        engine = self.engine
        return engine.fire(reminder_id) if engine else 'inactive'

    def simulate(self, reminder_id, now=None, *, sleeping=None, calendar_state=None):
        engine = self.engine
        if not engine:
            return 'inactive'
        reason = engine.simulate(reminder_id, now=now, sleeping=sleeping, calendar_state=calendar_state)
        return f'模拟（只读，不发送、不改状态）：#{reminder_id} 调度判定：{reason}'

    def exposed_state(self):
        with self.lock:
            if not self.active:
                return {}
            active = [item for item in self.list() if item.active]
            once = [f'{item.date}T{item.time}:00' for item in active if not item.recurring]
            habits = [{'id': item.id, 'text': item.text, 'time': item.time,
                       'repeat': item.repeat, 'weekdays': list(item.weekdays)}
                      for item in active if item.recurring]
            return {'active_once_count': len(once), 'next_once_at': min(once, default=None),
                    'habits': habits}

    def status(self):
        with self.lock:
            if not self.active:
                return 'routine_keeper 未启动'
            state = self.exposed_state()
            worker = '可用' if callable(self.submit) and callable(self.factory) else '不可用'
            lines = [f"单次提醒：{state['active_once_count']}，周期习惯：{len(state['habits'])}，"
                     f"最近单次：{state['next_once_at'] or '无'}，后台解析：{worker}"]
            if self.intake.busy:
                lines.append('正在解析托付')
            pending = self.intake.pending()
            if pending:
                lines.append('待澄清：' + pending.question)
            return '\n'.join(lines)
