from concurrent.futures import Future
from datetime import datetime, timedelta
from threading import Lock
from types import SimpleNamespace

import pytest

from app.host_turn import HostTurnOutcome
from mods.routine_keeper.engine import ReminderEngine
from mods.routine_keeper.params import Params
from mods.routine_keeper.state import ReminderStore
from mods.routine_keeper.vocab import habit_rule


DAY = '2026-12-14'  # 周一


class Ports:
    def __init__(self):
        self.now = datetime.fromisoformat(DAY + 'T09:00')
        self.states = {}
        self.messages = []
        self.scans = []
        self.jobs = []
        self.prompts = []
        self.turns = []
        self.status = 'planned'

    def peer_state(self, name):
        return self.states.get(name, {})

    def message(self, role, text, days=0):
        ts = int((self.now + timedelta(days=days)).timestamp())
        self.messages.append(SimpleNamespace(role=role, text=text, ts=ts))

    def active_window(self):
        return tuple(self.messages)

    def scan_history(self, texts):
        self.scans.append(texts)
        return tuple(tuple(SimpleNamespace(rule_id=habit_rule(key, word)['rule_id'], fragment=word)
                           for key, word in [('1', '运动'), ('2', '读书')] if word in text)
                     for text in texts)

    def submit(self, callback):
        future = Future()
        self.jobs.append((callback, future))
        return future

    def run(self):
        callback, future = self.jobs.pop(0)
        future.set_result(callback())

    def factory(self, *, json_schema, result_key, tail):
        assert result_key == 'check' and result_key in json_schema['properties']
        return self

    def chat(self, *, system_instruction, history, user_text):
        assert system_instruction and not history
        self.prompts.append(user_text)
        return {'status': self.status, 'reason': '用户说明', 'evidence': '运动'}

    def request_proactive(self, brief, *, scene):
        receipt = Future()
        self.turns.append((brief, receipt))
        return receipt

    def settle(self, status='ok'):
        self.turns[-1][1].set_result(HostTurnOutcome(status))


@pytest.fixture
def setup_engine(tmp_path):
    ports = Ports()
    store = ReminderStore(tmp_path)
    engine = ReminderEngine(store, host_turn=ports, view=ports, rules=ports, peer=ports,
                            submit=ports.submit, factory=ports.factory, clock=lambda: ports.now,
                            lock=Lock(), params=Params(ignore_threshold=2))
    return engine, store, ports


def test_once_independent_and_actual_receipt(setup_engine, tmp_path):
    engine, store, ports = setup_engine
    engine.peer = engine.submit = engine.factory = None
    store.add(text='关火', date=DAY, time='09:01')
    assert engine.tick()['1'] == 'not_yet'
    ports.now += timedelta(minutes=1)
    assert engine.tick()['1'] == 'submitted'
    assert engine.fire('1') == 'pending'
    assert not store.get('1').archived and len(ports.turns) == 1
    assert '关火' in ports.turns[0][0]
    assert not ports.scans and not ports.jobs
    ports.settle()
    assert ReminderStore(tmp_path).get('1').archived
    assert not engine.tick() and len(ports.turns) == 1


def test_sleep_only_once_then_wake_and_calendar_override(setup_engine):
    engine, store, ports = setup_engine
    ports.states['sleep_rhythm'] = {'state': 'SLEEPING'}
    store.add(text='买票', date=DAY, time='08:00')
    store.add(text='读书', date=DAY, time='08:00', repeat='workday')
    assert engine.tick() == {'1': 'submitted', '2': 'sleep_deferred'}
    assert engine.fire('2') == 'sleep_deferred'
    brief = ports.turns[0][0]
    assert '买票' in brief and '不开启闲聊' in brief and '读书' not in brief
    ports.settle()
    assert ports.states['sleep_rhythm']['state'] == 'SLEEPING'
    ports.states['sleep_rhythm']['state'] = 'AWAKE'
    ports.states['life_calendar'] = {'date': DAY, 'is_rest_day': True}
    assert engine.tick()['2'] == 'not_today'
    ports.now += timedelta(days=5)  # 调休周六
    ports.states['life_calendar'] = {'date': '2026-12-19', 'is_rest_day': False}
    assert engine.tick()['2'] == 'submitted'
    ports.settle()
    assert store.get('2').last_handled == '2026-12-19'


def test_weekly_start_and_unrelated_hit_zero_worker(setup_engine):
    engine, store, ports = setup_engine
    engine.peer = None
    store.add(text='运动', date='2026-12-15', time='09:00', repeat='weekly', weekdays=(0,))
    assert engine.tick()['1'] == 'not_yet'
    ports.now += timedelta(days=1)
    assert engine.tick()['1'] == 'not_today'
    ports.now += timedelta(days=6)
    ports.message('user', '运动了', days=-1)
    ports.message('user', '读书')
    ports.message('assistant', '好呀')
    assert engine.tick()['1'] == 'submitted'
    assert ports.scans == [['读书', '好呀']]
    assert not ports.jobs and not ports.prompts
    ports.settle()
    assert engine.fire('1') == 'already_fired'
    assert store.get('1').active and len(ports.turns) == 1


@pytest.mark.parametrize(('status', 'result'), [('completed', 'done'), ('skipped', 'skipped'),
                                               ('planned', 'sent'), ('uncertain', 'sent')])
def test_two_levels_and_force(setup_engine, status, result):
    engine, store, ports = setup_engine
    store.add(text='运动', date=DAY, time='22:00', repeat='daily')
    ports.message('user', '昨天运动过', days=-1)
    ports.message('assistant', '运动呢？')
    ports.message('user', '今天运动')
    ports.status = status
    assert engine.fire('1') == 'checking'
    assert engine.fire('1') == 'pending' and len(ports.jobs) == 1
    assert not ports.prompts and not ports.turns
    ports.run()
    prompt, = ports.prompts
    assert '助手：运动呢？' in prompt and '用户：今天运动' in prompt and '昨天' not in prompt
    if result == 'sent':
        assert len(ports.turns) == 1 and store.get('1').last_handled is None
        assert engine.fire('1') == 'pending'
        ports.settle()
    else:
        assert not ports.turns
    item = store.get('1')
    assert item.last_result == result and item.last_handled == DAY
    assert engine.fire('1') == 'already_fired'


@pytest.mark.parametrize('change', ['pause', 'delete', 'modify', 'sleep', 'tomorrow'])
def test_recheck_before_worker_and_before_send(setup_engine, change):
    engine, store, ports = setup_engine
    store.add(text='运动', date=DAY, time='09:00', repeat='daily')
    ports.message('user', '想运动')
    assert engine.tick()['1'] == 'checking'
    callback, future = ports.jobs.pop()
    if change == 'pause':
        store.pause('1')
        assert engine.fire('1') == 'paused'
        future.set_result(callback())
        assert not ports.prompts
    else:
        result = callback()
        if change == 'modify':
            store.update('1', time='19:00')
        elif change == 'delete':
            store.delete('1')
        elif change == 'sleep':
            ports.states['sleep_rhythm'] = {'state': 'SLEEPING'}
        else:
            ports.now += timedelta(days=1)
        future.set_result(result)
    assert not ports.turns
    assert not store.get('1') or store.get('1').last_handled is None


@pytest.mark.parametrize('status', ['rejected', 'failed', 'exception'])
def test_retry_and_stale_receipt(setup_engine, status):
    engine, store, ports = setup_engine
    store.add(text='买票', date=DAY, time='12:00')
    assert engine.fire('1') == 'submitted'
    if status == 'exception':
        ports.turns[-1][1].set_exception(RuntimeError())
    else:
        ports.settle(status)
    assert store.get('1').last_result is None
    assert engine.fire('1') == 'submitted'
    store.update('1', time='13:00')
    ports.settle()
    assert store.get('1').active and store.get('1').time == '13:00'


def test_immediate_rejection_is_visible_to_command(setup_engine):
    engine, store, ports = setup_engine
    store.add(text='买票', date=DAY, time='12:00')
    receipt = Future()
    receipt.set_result(HostTurnOutcome('rejected'))
    ports.request_proactive = lambda brief, *, scene: receipt
    assert engine.fire('1') == 'rejected'
    assert store.get('1').active and store.get('1').last_handled is None


def test_check_failure_does_not_block_other_reminders(setup_engine):
    engine, store, ports = setup_engine
    store.add(text='运动', date=DAY, time='09:00', repeat='daily')
    store.add(text='买票', date=DAY, time='09:00')
    ports.message('user', '运动')
    assert engine.tick() == {'1': 'checking', '2': 'submitted'}
    ports.jobs.pop()[1].set_exception(RuntimeError())
    ports.settle()
    assert store.get('2').archived and not store.get('1').last_result
    # 失败后进入指数退避（5 分钟内不再狂刷重试）；推进时间越过退避后恢复检查。
    assert engine.tick()['1'] == 'backoff'
    ports.now += timedelta(minutes=6)
    engine.submit = lambda callback: None
    assert engine.tick()['1'] == 'rejected'
    assert engine.tick()['1'] == 'backoff'
    ports.now += timedelta(minutes=16)
    engine.submit = ports.submit
    assert engine.tick()['1'] == 'checking'


def test_null_client_and_null_host_turn_backoff_without_storm(setup_engine):
    """P1-1：client 为 None 与 host_turn 为 None 时安全退避，且按 5m→15m→60m 指数退避并在当日封顶。"""
    engine, store, ports = setup_engine
    store.add(text='运动', date=DAY, time='09:00', repeat='daily')
    store.add(text='买票', date=DAY, time='09:00')
    ports.message('user', '今天想运动')

    # client is None → 不抛 AttributeError，记录失败并进入 5m 退避
    engine.factory = lambda **kwargs: None
    engine.host_turn = None
    res = engine.tick()
    assert res == {'1': 'checking', '2': 'no_host_turn'}
    ports.run()
    assert store.get('1').last_handled is None

    # 10 秒后 tick（模拟 tick_seconds=10）一律命中退避，不再重复派发
    ports.now += timedelta(seconds=10)
    assert engine.tick() == {'1': 'backoff', '2': 'backoff'}
    assert not ports.jobs

    # 连续失败阶梯：5m → 15m → 60m → 60m → 达到当日上限（5 次）当天不再重试
    for wait_minutes in (6, 16, 61, 61):
        ports.now += timedelta(minutes=wait_minutes)
        assert engine.tick()['2'] == 'no_host_turn'
        assert engine.tick()['2'] == 'backoff'
    # 已达 5 次当日上限，即便再推进 2 小时仍被当天退避拦截
    ports.now += timedelta(hours=2)
    assert engine.tick()['2'] == 'backoff'
    # 跨到次日自动解除当日上限
    ports.now += timedelta(days=1)
    assert engine.tick()['2'] == 'no_host_turn'


def test_asked_habit_recovers_naturally_on_keyword_or_continue_reply(setup_engine):
    """P1-6：处于 asked 冻结态的习惯，在用户后续提及习惯关键词或自然语言答复继续时自动解除冻结。"""
    engine, store, ports = setup_engine
    store.add(text='运动', date=DAY, time='09:00', repeat='daily')
    for _ in range(3):
        assert engine.tick()['1'] == 'submitted'
        ports.settle()
        ports.now += timedelta(days=1)
    assert store.get('1').last_result == 'asked'
    assert engine.tick()['1'] == 'awaiting_response'

    # 用户说「不用暂停，继续提醒吧」→ 自动重置 ignored_count=0、last_result='sent'，恢复发送
    ports.message('user', '不用暂停，继续吧')
    assert engine.tick()['1'] == 'submitted'
    ports.settle()
    item = store.get('1')
    assert item.ignored_count == 0 and item.last_result == 'sent'


def test_ask_once_after_ignored_then_wait_for_response(setup_engine):
    engine, store, ports = setup_engine
    store.add(text='运动', date=DAY, time='09:00', repeat='daily')
    for count in (0, 1, 2):
        assert engine.tick()['1'] == 'submitted'
        ports.settle()
        assert store.get('1').ignored_count == count
        ports.now += timedelta(days=1)
    assert '暂停' in ports.turns[-1][0] and store.get('1').last_result == 'asked'
    assert engine.tick()['1'] == 'awaiting_response'
    assert len(ports.turns) == 3 and not store.get('1').paused
    store.resume('1')
    assert engine.tick()['1'] == 'submitted'
    assert '暂停' not in ports.turns[-1][0]
