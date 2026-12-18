"""mind_spark 宿主编排。只有宿主串行队列里的任务可以创建和调用后台模型。"""
from __future__ import annotations

import json
import logging
import time
from _thread import RLock
from dataclasses import asdict
from datetime import datetime
from math import ceil
from pathlib import Path

from . import analysis, engine, gates, vocab
from .intake import SIGNAL_NAME, SignalInbox
from .params import DEFAULTS, load_params
from .reminders import FACTS_KEY, ReminderCandidate, ReminderLedger
from .state import SparkStore

logger = logging.getLogger(__name__)
_SCENES = {'normal': '', 'morning': gates.WAKE, 'night': gates.ENTER_SLEEP}
_PHASES = {gates.WIND_DOWN: 'WINDING_DOWN', gates.ENTER_SLEEP: 'SLEEPING', gates.WAKE: 'AWAKE'}
_INACTIVE = 'mind_spark 未启动'


def _positive(text):
    # 新用户行足以解锁；只有明确的感谢或正向回应才给情绪侧正反馈。
    return text.strip().startswith(('谢谢', '多谢', '太贴心了', '好开心', '真贴心', '好感动'))


class _StatusText(str):
    """可直接展示的状态文本，同时给 /spark 的结构化格式器提供同一时刻的只读快照。"""


class SparkRuntime:
    def __init__(self, data_dir=None, params=None, *, clock=None, view=None, peer=None,
                 rules=None, host_turn=None, submit=None, factory=None, client_factory=None):
        self.lock = RLock()
        self.clock = clock or time.time
        self._override = params
        self.params = params or DEFAULTS
        self.view, self.peer, self.host_turn = view, peer, host_turn
        self.submit = submit
        self.factory = factory if factory is not None else client_factory
        self.rules = self.state = self.store = None
        self.ledger = None
        self._next_fact_scan = 0
        self._registered = set()
        self._jobs = {}
        self._judging = None
        self.inbox = SignalInbox()
        self._phase = ''
        self._cursor = self._reply_id = 0
        if rules is not None:
            self.bind_rules(rules)
        if data_dir is not None:
            self.start(data_dir)

    @property
    def active(self):
        return self.state is not None

    def now(self):
        value = self.clock()
        return value.timestamp() if isinstance(value, datetime) else float(value)

    def start(self, data_dir, params=None):
        with self.lock:
            if self.active:
                self.stop()
            try:
                self.params = params or self._override or load_params(Path(data_dir))
                self.store = SparkStore(data_dir, loop_limit=self.params.loop_limit,
                                        max_rolls=self.params.note_max_attempts)
                self.state = self.store.load(self.now())
                self._saved = asdict(self.state)
                self.bind_rules(self.rules)
            except Exception:
                # 读取失败不能用空状态覆盖原有熔断。
                self.state = self.store = None
                self._unregister()
                logger.exception('mind_spark: 启动失败')
                return None
            try:
                self.ledger = ReminderLedger(data_dir)
            except Exception:
                logger.exception('mind_spark: 提醒账本启动失败，暂停提醒')
            return self

    def _save(self):
        if self._saved != asdict(self.state):
            self.store.save(self.state, self.now())
            self._saved = asdict(self.state)

    def stop(self):
        with self.lock:
            self._jobs.clear()
            self._judging = None
            self._unregister()
            try:
                if self.active:
                    self._save()
            finally:
                self.state = self.store = None
                self.ledger = None
                self._next_fact_scan = 0
                self.inbox = SignalInbox()
                self._phase = ''
                self._cursor = self._reply_id = 0

    on_process_start = start
    on_process_stop = stop
    close = stop

    def bind_view(self, view):
        self.view = view

    def bind_peer(self, peer):
        self.peer = peer

    def bind_host_turn(self, handle):
        self.host_turn = handle

    def bind_background_client_factory(self, factory):
        self.factory = factory

    def bind_fast_worker(self, submit):
        self.submit = submit

    def _unregister(self):
        for key in self._registered:
            try:
                self.rules.unregister(key)
            except Exception:
                logger.exception('mind_spark: 注销规则失败')
        self._registered.clear()

    def bind_rules(self, handle):
        with self.lock:
            if self.rules is not handle:
                self._unregister()
                self.rules = handle
            if handle is None:
                return
            for spec in vocab.RULE_SPECS:
                key = spec['rule_id']
                if key in self._registered:
                    continue
                try:
                    if handle.register(**spec) is not False:
                        self._registered.add(key)
                    else:
                        logger.warning('mind_spark: 规则注册被拒 %s', key)
                except Exception:
                    logger.exception('mind_spark: 规则注册失败')

    def _rows(self):
        if self.view is None:
            return ()
        try:
            return analysis._lines(self.view.active_window() or ())
        except Exception:
            logger.exception('mind_spark: 活跃窗口暂不可用')
            return ()

    def _peer_state(self, name):
        if self.peer is not None:
            try:
                value = self.peer.peer_state(name)
                if isinstance(value, dict):
                    return value
            except Exception:
                logger.exception('mind_spark: 读取 %s 状态失败', name)
        return {}

    def _moment(self):
        sleep = self._peer_state('sleep_rhythm')
        if self._phase and not sleep.get('state'):
            sleep = dict(sleep, state=self._phase)
        # 上游数值是 0–100，裁决与提示只消费姿态标签。
        mood = self._peer_state('mood_climate')
        posture = {k: mood[k] for k in ('mood', 'clinginess', 'reason') if isinstance(mood.get(k), str)}
        return engine.Moment(self.now(), self._rows(), posture, sleep)

    def _outcome(self, result):
        if not result.changed:
            return
        self._save()
        if result.event_name and self.peer is not None:
            try:
                self.peer.publish(result.event_name, result.payload)
            except Exception:
                logger.exception('mind_spark: 主动结果发布失败')

    def _observe(self, mid, text, at):
        if mid <= self.state.last_user_msg_id:
            return
        # 两次定时检查之间或重启后收到迟到回复，也只按其真实时间结算一次。
        self._outcome(engine.poll_unanswered(self.state, at, self.params))
        result = engine.observe_user_message(self.state, mid, 'user', at, positive=_positive(text))
        if result.unlocked:
            self._reply_id = mid
        self._outcome(result)

    def on_rule_hits(self, turn, hits):
        # CC-11 先于 on_turn_start 分发；同一行按游标去重，提取仍须冷却后双边快筛。
        if any(hit.rule_id in vocab.RULE_IDS and not hit.carried for hit in hits):
            self.on_turn_start(turn)

    def on_turn_start(self, turn):
        with self.lock:
            if not self.active or not turn.msg_ids:
                return
            # TurnInfo 只含本轮真实用户行；主动回合不会产生该钩子。
            self._jobs.pop('verdict', None)
            if self.state.awaiting_reply:
                self._observe(max(turn.msg_ids), turn.text, turn.now)

    def on_turn_end(self, turn=None, reply=None):
        with self.lock:
            self._reply_id = 0

    def dynamic_blocks(self, turn=None):
        with self.lock:
            if self.active and self._reply_id and self._reply_id in getattr(turn, 'msg_ids', ()):
                return ('上一条主动消息之后已收到新消息。顺着对方这次实际说的内容回应，不催问、不猜测回应原因。',)
            return ()

    def _watch(self, key, start, complete):
        """每个在途位置只认本次令牌；先占位再绑定，兼容已完成的 Future。"""
        token = self._jobs[key] = object()

        def done(future):
            with self.lock:
                if self._jobs.get(key) is not token:
                    return
                del self._jobs[key]
                try:
                    complete(future.result())
                except Exception as exc:
                    logger.warning('mind_spark: %s 回调失败 (%s)', key, type(exc).__name__)

        try:
            future = start(token)
            if future is None:
                raise RuntimeError('submission rejected')
            future.add_done_callback(done)
            return True
        except Exception as exc:
            self._jobs.pop(key, None)
            logger.warning('mind_spark: %s 提交失败 (%s)', key, type(exc).__name__)
            return False

    def _enqueue(self, key, schema, prompt, complete):
        factory, submit = self.factory, self.submit
        if not callable(factory) or not callable(submit):
            return '后台队列或模型不可用'

        def start(token):
            def run():
                with self.lock:
                    if self._jobs.get(key) is not token:
                        return None
                client = factory(json_schema=schema, result_key=key, tail='仅按任务卡返回结构化结果。')
                if client is None:
                    raise RuntimeError('client unavailable')
                return client.chat(system_instruction='', history=[], user_text=prompt)

            return submit(run, priority='normal')

        def decoded(raw):
            # CC-06 的 chat 返回结果槽自身的 JSON 文本；也兼容已解码的任务根对象。
            value = json.loads(raw) if isinstance(raw, str) else raw
            complete(value if isinstance(value, dict) and key in value else {key: value})

        return '已入队' if self._watch(key, start, decoded) else '后台提交失败'

    def _extract(self, moment, *, force=False):
        if 'loop' in self._jobs:
            return '挂念提取中'
        if self.rules is None:
            return '规则快筛不可用'
        batch = analysis.screen_window(moment.window, self.rules, moment.now, self.params,
                                       cursor=self._cursor, force=force)
        if not batch:
            return '暂无可提取的双边对话'
        prompt = analysis.build_extract_prompt(batch, self.params)
        if not prompt:
            self._cursor = batch.end_id
            return '快筛未命中'

        def extracted(result):
            now = self.now()
            loop = analysis.parse_extract_result(result, batch, now, self.params)
            if loop and analysis.remember_loop(self.state, loop, now, self.params):
                # 排队期间可能已经取消或聊完，不能让过时挂念入池。
                analysis.due_loops(self.state, self._rows(), now, self.params)
                self._save()
            self._cursor = batch.end_id

        return self._enqueue('loop', analysis.EXTRACT_TASK_CARD, prompt, extracted)

    def extract(self):
        with self.lock:
            return self._extract(self._moment(), force=True) if self.active else _INACTIVE

    def _reminders(self, now):
        try:
            read = getattr(self.view, 'system_state', None)
            if not callable(read) or self.ledger is None or not self.ledger.available:
                return ()
            return self.ledger.candidates(
                read(FACTS_KEY), now=now, window_hours=self.params.fact_window_hours,
                followup_enabled=self.params.fact_followup_enabled,
                followup_cooldown_hours=self.params.fact_followup_cooldown_hours)
        except Exception:
            logger.exception('mind_spark: 近期事实扫描失败')
            return ()

    def pending_reminders(self):
        with self.lock:
            return self._reminders(self.now()) if self.active else ()

    def list_reminders(self):
        with self.lock:
            if not self.active:
                return _INACTIVE
            return '\n'.join(f'{"跟进" if item.followup else "提醒"}：{item.text}'
                             for item in self.pending_reminders()) or '暂无待提醒事项'

    def scan_reminders(self):
        with self.lock:
            if not self.active:
                return _INACTIVE
            moment = self._moment()
            reminders = self._reminders(moment.now)
            if not reminders:
                return '暂无待提醒事项'
            return self._evaluate(moment, reminders=reminders, reminders_only=True)

    def reset_reminders(self):
        with self.lock:
            if not self.active:
                return _INACTIVE
            try:
                if self.ledger is not None and self.ledger.reset():
                    self._next_fact_scan = 0
                    return '已清空提醒账本，保留未回复熔断与主动冷却'
            except Exception:
                logger.exception('mind_spark: 清空提醒账本失败')
            return '清空提醒账本失败'

    def _deliver(self, ready):
        def settled(receipt):
            # 生成期间到达的用户行并非对这次发言的回复。
            latest = max((r.msg_id for r in self._rows() if r.role == 'user'), default=0)
            now = self.now()
            if engine.settle(self.state, self.inbox, ready, receipt, now, self.params,
                             latest_user_msg_id=latest):
                if isinstance(ready.origin, ReminderCandidate):
                    try:
                        if not self.ledger.record_success(ready.origin, now):
                            logger.warning('mind_spark: 提醒已送达但账本未保存')
                    except Exception:
                        logger.exception('mind_spark: 提醒送达记账失败')
                self._save()
            else:
                logger.warning('mind_spark: 主动回合未送达')

        self._watch('delivery', lambda _: self.host_turn.request_proactive(
            ready.brief, scene=ready.scene), settled)

    def _evaluate(self, moment, event='', payload=None, *, force=False, reminders=(),
                  reminders_only=False):
        if 'verdict' in self._jobs or 'delivery' in self._jobs:
            return '评估或送达中'
        pending = engine.prepare(self.state, self.inbox, moment, self.params,
                                 event=event, payload=payload, force=force, reminders=reminders)
        self._save()
        if not pending.prompt:
            return f'保持沉默：{pending.reason}'
        is_reminder = isinstance(pending.origin, ReminderCandidate)
        if reminders_only and not is_reminder:
            return '暂无可送达的提醒'
        if self.host_turn is None:
            return '主动回合不可用'

        def judged(result):
            latest = self._moment()
            current = self._reminders(latest.now) if is_reminder else ()
            if is_reminder and pending.origin not in current:
                return
            ready = engine.finish(self.state, self.inbox, latest, pending, result,
                                  self.params, payload=payload, reminders=current)
            self._save()
            if ready.reason == 'ready' and ready.brief:
                self._deliver(ready)

        self._judging = (event, payload)
        return self._enqueue('verdict', engine.JUDGE_TASK_CARD, pending.prompt, judged)

    def trigger(self, scene='normal'):
        with self.lock:
            if not self.active:
                return _INACTIVE
            if scene not in _SCENES:
                return '场景应为 normal / morning / night'
            moment = self._moment()
            # 模拟收尾不是实际入睡节点，不能用它穿透已生效的睡眠静音。
            if scene == 'night':
                gate = gates.check_gate(self.state, moment.window, moment.now, self.params,
                                        sleep=moment.sleep, mood=moment.mood, force=True)
                if not gate.allowed:
                    return f'保持沉默：{gate.reason}'
            return self._evaluate(moment, _SCENES[scene], force=True)

    def on_event(self, name, payload):
        with self.lock:
            if not self.active or not isinstance(payload, dict):
                return
            if name == SIGNAL_NAME:
                if self.inbox.receive(payload, self.state, self.now()):
                    self._evaluate(self._moment())
            elif name in _PHASES:
                # 节点切换废弃旧评估，但已经递交宿主的回合必须等真实终态。
                if 'verdict' in self._jobs and self._judging == (name, payload):
                    return
                self._jobs.pop('verdict', None)
                self._phase = _PHASES[name]
                if name == gates.WAKE and (payload.get('has_pending') or payload.get('defer_proactive')):
                    self._phase = 'WAKING_UP'
                if name != gates.WIND_DOWN:
                    self._evaluate(self._moment(), name, dict(payload))

    def tick(self):
        with self.lock:
            if not self.active:
                return
            try:
                moment = self._moment()
                if self.state.awaiting_reply:
                    # 重启后先补看未观察到的新用户行，再结算超时，不能把旧窗口当成回应。
                    for row in moment.window:
                        if (row.role == 'user' and row.msg_id > self.state.last_user_msg_id
                                and int(self.state.last_proactive_at or 0) <= row.ts <= moment.now):
                            self._observe(row.msg_id, row.text, row.ts)
                            break
                self._outcome(engine.poll_unanswered(self.state, moment.now, self.params))
                self.state.prune(moment.now, **self.store.limits)
                self._save()
                if not self.state.awaiting_reply:
                    self._extract(moment)
                    reminders = ()
                    if (moment.now >= self._next_fact_scan and 'verdict' not in self._jobs
                            and 'delivery' not in self._jobs):
                        self._next_fact_scan = moment.now + self.params.fact_scan_seconds
                        reminders = self._reminders(moment.now)
                    self._evaluate(moment, reminders=reminders)
            except Exception:
                logger.exception('mind_spark: 定时检查失败')

    def scheduled_jobs(self):
        return ((float(self.params.tick_seconds), self.tick),) if self.active else ()

    def exposed_state(self):
        with self.lock:
            if not self.active:
                return {}
            return {'awaiting_reply': self.state.awaiting_reply,
                    'last_proactive_at': self.state.last_proactive_at,
                    'last_replied': self.state.last_replied}

    def status(self):
        with self.lock:
            if not self.active:
                return _INACTIVE
            now = self.now()
            last = self.state.last_proactive_at
            interval = self.params.min_proactive_interval_minutes * 60
            wait = max(0, ceil(last + interval - now)) if last is not None else 0
            recent = max((r.ts for r in self._rows()), default=0)
            quiet = max(0, ceil(recent + self.params.conversation_cooldown_minutes * 60 - now))
            loops = tuple(x for x in self.state.open_loops if x.expires_at > now)
            notes = tuple(n for n in self.state.notes if n.expires_at > now)
            cooldowns = {k: end for k, end in self.state.cooldowns.items()
                         if end > now and not k.startswith('loop_seen:')}
            labels = '；'.join(f'{k} 剩余 {ceil(end - now)} 秒' for k, end in cooldowns.items())
            sent = datetime.fromtimestamp(last).strftime('%m-%d %H:%M') if last is not None else '无'
            text = _StatusText(
                f'mind_spark 状态\n未回复熔断：{"锁定" if self.state.awaiting_reply else "未锁定"}；'
                f'上次主动：{sent}\n主动冷却剩余 {wait} 秒，对话冷却剩余 {quiet} 秒\n'
                f'同类冷却：{labels or "无"}\n短期挂念：{"；".join(x.evidence for x in loops) or "无"}\n'
                f'滚动笔记：{"；".join(n.summary for n in notes) or "无"}')
            text.now, text.last_proactive_at = now, last
            text.awaiting_reply = self.state.awaiting_reply
            text.open_loops, text.notes = loops, notes
            text.cooldowns = cooldowns
            if wait:
                text.cooldowns['主动间隔'] = now + wait
            if quiet:
                text.cooldowns['对话冷却'] = now + quiet
            return text

    def reset_lock(self):
        with self.lock:
            if not self.active:
                return _INACTIVE
            if not self.state.awaiting_reply:
                return '当前无未回复熔断'
            self.state.awaiting_reply = False
            self._save()
            return '已清除未回复熔断，保留主动冷却'
