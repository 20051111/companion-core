"""到期执行。接线层负责注册 habit_rule，并与本引擎共用 store 和 lock。

view / rules / peer / host_turn 为宿主公开句柄，submit / factory 分别为串行队列
提交函数和动态 Schema 客户端工厂。tick 返回按 ID 的受理状态，不代表送达。
"""
from __future__ import annotations

import logging
from _thread import RLock
from datetime import date, datetime

from . import analysis, schedule, vocab
from .params import DEFAULTS, Params
from .state import Reminder, ReminderStore

logger = logging.getLogger(__name__)
_STALE = object()


def _spec(item: Reminder) -> schedule.TimeSpec:
    hour, minute = map(int, item.time.split(':'))
    kind = {'workday': schedule.KIND_WORKDAYS, 'weekend': schedule.KIND_WEEKENDS}.get(
        item.repeat, item.repeat)
    return schedule.TimeSpec(kind, hour, minute, date.fromisoformat(item.date),
                             tuple(day + 1 for day in item.weekdays))


def _field(row, key):
    return row.get(key) if isinstance(row, dict) else getattr(row, key, None)


class ReminderEngine:
    def __init__(self, store: ReminderStore, *, host_turn, view, rules, peer=None,
                 submit=None, factory=None, params: Params = DEFAULTS, clock=datetime.now,
                 lock=None):
        self.store = store
        self.host_turn, self.view, self.rules, self.peer = host_turn, view, rules, peer
        self.submit, self.factory = submit, factory
        self.params, self.clock = params, clock
        self.lock = lock if lock is not None else RLock()
        self._pending: set[str] = set()
        self._closed = False

    def close(self) -> None:
        """已提交的核查可能晚于卸载返回，不再发起回合或覆盖新运行态。"""
        with self.lock:
            self._closed = True

    def simulate(self, reminder_id: str, *, now=None, sleeping=None, calendar_state=None) -> str:
        """只读预演同一套调度判定，不占用在途位、不核查、不出站。"""
        with self.lock:
            item = self.store.get(reminder_id)
            if not item or item.archived:
                return 'not_found'
            if item.paused:
                return 'paused'
            if reminder_id in self._pending:
                return 'pending'
        moment = schedule.coerce_now(self.clock() if now is None else now)
        return self._blocked(item, moment, moment.date().isoformat(), False,
                             sleeping=sleeping, calendar=calendar_state) or schedule.DUE

    def tick(self) -> dict[str, str]:
        with self.lock:
            if self._closed:
                return {}
            active = [item for item in self.store.list() if item.active]
        # 强托付先投递，不让周期习惯的双边窗口读取和历史扫描挡住它。
        return {item.id: self._start(item.id, force=False)
                for item in sorted(active, key=lambda item: item.recurring)}

    def fire(self, reminder_id: str) -> str:
        """仅越过日期/时间限制，不绕过暂停、当日去重、睡眠与核查。"""
        return self._start(reminder_id, force=True)

    def _peer(self, name):
        if self.peer is None:
            return {}
        try:
            state = self.peer.peer_state(name)
            return state if isinstance(state, dict) else {}
        except Exception as exc:
            logger.warning('routine_keeper: %s state unavailable (%s)', name, type(exc).__name__)
            return {}

    def sleeping(self):
        return self._peer('sleep_rhythm').get('state') == 'SLEEPING'

    def _release(self, item):
        with self.lock:
            self._pending.discard(item.id)

    def _current(self, item, day):
        with self.lock:
            if self._closed or self.store.get(item.id) != item or not item.active:
                return False
        return not item.recurring or (schedule.coerce_now(self.clock()).date().isoformat() == day
                                      and not self.sleeping())

    def _start(self, key, *, force):
        with self.lock:
            if self._closed:
                return 'inactive'
            item = self.store.get(key)
            if not item or item.archived:
                return 'not_found'
            if item.paused:
                return 'paused'
            if key in self._pending:
                return 'pending'
            self._pending.add(key)
        try:
            now = schedule.coerce_now(self.clock())
            day = now.date().isoformat()
            reason = self._blocked(item, now, day, force)
            if reason:
                self._release(item)
                return reason
            if not item.recurring:
                return self._send(item, day, 0)
            rows, hits, ignored = self._scan(item, now)
            if not hits:
                return self._send(item, day, ignored)
            if not self.submit or not self.factory:
                self._release(item)
                return 'no_queue' if not self.submit else 'no_factory'

            def check():
                if not self._current(item, day):
                    return _STALE
                client = self.factory(json_schema=analysis.build_check_task_card(),
                                      result_key=analysis.CHECK_RESULT_KEY,
                                      tail=analysis.CHECK_TASK_TAIL)
                system, prompt = analysis.build_check_prompt(item.text, rows, matched_words=hits)
                raw = client.chat(system_instruction=system, history=[], user_text=prompt)
                return analysis.normalize_check_result(raw)

            future = self.submit(check)
            if future is None:
                self._release(item)
                return 'rejected'
            future.add_done_callback(lambda f: self._checked(item, day, ignored, f))
            return 'checking'
        except Exception:
            self._release(item)
            logger.warning('routine_keeper: reminder dispatch failed')
            return 'failed'

    def _blocked(self, item, now, day, force, *, sleeping=None, calendar=None):
        if item.recurring:
            if item.last_handled and item.last_handled >= day:
                return schedule.ALREADY_FIRED
            if not force and item.last_result == 'asked' and item.ignored_count:
                return 'awaiting_response'
            if not force and day < item.date:
                return schedule.NOT_YET
        if not force:
            if calendar is None and item.repeat in ('workday', 'weekend'):
                calendar = self._peer('life_calendar')
            decision = schedule.evaluate_due(_spec(item), now, last_fired_day=item.last_handled,
                                             calendar_state=calendar)
            if not decision.fire:
                return decision.reason
        if item.recurring and (self.sleeping() if sleeping is None else sleeping):
            return schedule.SLEEP_DEFERRED
        return None

    def _scan(self, item, now):
        # 上一轮只用来核对回应，不把昨天的完成证据带入今日任务卡。
        start = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        previous = None
        if item.last_result == 'sent' and item.last_handled:
            previous = datetime.fromisoformat(f'{item.last_handled}T{item.time}').timestamp()
        rows, earlier = [], []
        end = now.timestamp()
        for row in self.view.active_window() if self.view is not None else ():
            ts, role = _field(row, 'ts'), _field(row, 'role')
            if role not in ('user', 'assistant') or not isinstance(ts, (int, float)) or ts > end:
                continue
            if ts >= start:
                rows.append(row)
            elif previous is not None and ts > previous and role == 'user':
                earlier.append(row)
        rule_id = vocab.HABIT_RULE_PREFIX + item.id
        answered = False
        hits = []
        messages = rows + earlier
        matches = self.rules.scan_history([_field(row, 'text') for row in messages]) if messages else ()
        for index, group in enumerate(matches):
            for hit in group:
                if _field(hit, 'rule_id') != rule_id:
                    continue
                if _field(messages[index], 'role') == 'user':
                    answered = True
                if index < len(rows):
                    hits.append(_field(hit, 'fragment') or item.text)
        # 只在下一次成功送达时提交计数，重试不累加，首次送达不算无视。
        ignored = 0 if answered else item.ignored_count + int(previous is not None)
        return rows, hits, ignored

    def _checked(self, item, day, ignored, future):
        try:
            result = future.result()
            if result is _STALE or not self._current(item, day):
                self._release(item)
                return
            if analysis.should_skip_reminder(result):
                status = 'done' if result.status == analysis.CHECK_COMPLETED else 'skipped'
                with self.lock:
                    if not self._closed and self.store.get(item.id) == item:
                        self.store.mark_handled(item.id, day, status)
                self._release(item)
                return
            self._send(item, day, ignored)
        except Exception:
            self._release(item)
            logger.warning('routine_keeper: habit verification failed')

    def _send(self, item, day, ignored):
        if not self._current(item, day):
            self._release(item)
            return 'stale'
        ask = item.recurring and ignored >= self.params.ignore_threshold
        if ask:
            instruction = '只温和询问是否想先暂停这个习惯，不催促，不猜原因，未经同意不暂停。'
        elif item.recurring:
            instruction = '只自然轻提这项习惯，不说教，不假定已经或尚未完成。'
        else:
            instruction = '只简短送达这一条单次提醒，保持原作息状态，不开启闲聊，不追问。'
        brief = f'用户真实托付的事项：{item.text}\n{instruction}不得虚构经历或借口。'
        receipt = self.host_turn.request_proactive(brief, scene='routine_keeper')
        if receipt.done():  # 宿主未绑定 requester 等拒绝情形会同步返回终态。
            return self._received(item, day, ignored, ask, receipt)
        receipt.add_done_callback(lambda f: self._received(item, day, ignored, ask, f))
        return 'submitted'

    def _received(self, item, day, ignored, ask, future):
        try:
            outcome = future.result()
            if outcome.status != 'ok':
                logger.warning('routine_keeper: proactive turn not delivered')
                return outcome.status
            with self.lock:
                if self._closed or self.store.get(item.id) != item:
                    return 'stale'
                if item.recurring:
                    self.store.update(item.id, last_handled=day, last_result='asked' if ask else 'sent',
                                      ignored_count=ignored)
                else:
                    self.store.mark_handled(item.id, day)
            return 'delivered'
        except Exception:
            logger.warning('routine_keeper: receipt processing failed')
            return 'failed'
        finally:
            self._release(item)
