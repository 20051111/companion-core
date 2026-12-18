"""C7d 运行时：只手动完成模拟队列和主动回执。"""
from concurrent.futures import Future
from dataclasses import replace
from datetime import datetime
from types import MappingProxyType, SimpleNamespace

import pytest

from mods.mind_spark.analysis import Line
from mods.mind_spark.params import DEFAULTS
from mods.mind_spark.runtime import SparkRuntime


NOW = datetime(2026, 5, 12, 12).timestamp()
TEXT = '下午一点有设计评审'
FACT = MappingProxyType(dict(fact_id='meeting', text=TEXT, target_time=NOW + 3600,
                             reminded=0, status='active'))


class Host:
    def __init__(self):
        self.now = NOW
        self.facts = (FACT,)
        self.reads = []
        self.jobs = []
        self.requests = []
        self.peers = {}
        self.rows = (Line(1, NOW - 1800, 'user', '买了本书'),
                     Line(2, NOW - 1200, 'assistant', '哪本呀'))

    def runtime(self, path, **params):
        return SparkRuntime(path, replace(DEFAULTS, **params), clock=lambda: self.now,
                            view=self, peer=self, host_turn=self, submit=self.submit,
                            factory=lambda **kwargs: self)

    def peer_state(self, name):
        return self.peers.get(name, {})

    def active_window(self):
        return self.rows

    def system_state(self, key):
        self.reads.append(key)
        if isinstance(self.facts, Exception):
            raise self.facts
        return self.facts

    def submit(self, job, *, priority):
        future = Future()
        self.jobs.append((job, future))
        return future

    def chat(self, **kwargs):
        return dict(authentic=True, natural=True, necessary=True)

    def judge(self):
        job, future = self.jobs.pop(0)
        future.set_result(job())

    def request_proactive(self, brief, *, scene):
        future = Future()
        self.requests.append((brief, future))
        return future

    def receipt(self, status='ok'):
        self.requests[-1][1].set_result(SimpleNamespace(status=status))


def test_single_tick_throttles_empty_view_and_manual_scan_rechecks(tmp_path):
    h = Host()
    h.facts = ()
    rt = h.runtime(tmp_path, fact_scan_seconds=600)
    ((interval, tick),) = rt.scheduled_jobs()
    assert interval == rt.params.tick_seconds
    tick()
    h.now += 599
    tick()
    assert h.reads == ['c7.upcoming_facts'] and not h.jobs
    h.now += 1
    tick()
    assert len(h.reads) == 2 and not h.jobs
    h.facts = (FACT,)
    assert '入队' in rt.scan_reminders()
    h.facts = (dict(FACT, status='invalidated'),)
    h.judge()
    assert not h.requests and rt.ledger.get('meeting') is None
    rt.stop()
    count = len(h.reads)
    tick()
    assert not rt.scheduled_jobs() and not rt.pending_reminders()
    assert '未启动' in rt.scan_reminders() and len(h.reads) == count


def test_delivery_mutex_failure_retry_and_restart(tmp_path):
    h = Host()
    rt = h.runtime(tmp_path)
    rt.tick()
    rt.scan_reminders()
    assert len(h.jobs) == 1 and not h.requests
    h.judge()
    assert TEXT in h.requests[0][0] and rt.ledger.get('meeting') is None
    rt.scan_reminders()
    assert not h.jobs and len(h.requests) == 1
    h.receipt('failed')
    assert not rt.state.awaiting_reply and TEXT in rt.list_reminders()
    h.now += rt.params.fact_scan_seconds
    rt.tick()
    h.judge()
    h.receipt()
    assert rt.state.awaiting_reply and rt.ledger.get('meeting').reminded_at == h.now
    rt.stop()
    rt = h.runtime(tmp_path)
    assert rt.ledger.get('meeting').text == TEXT and not rt.pending_reminders()
    assert FACT['reminded'] == 0
    assert '清空' in rt.reset_reminders() and TEXT in rt.list_reminders()
    assert 'awaiting_reply' in rt.scan_reminders() and not h.jobs


def test_manual_scan_keeps_gates_and_async_mood_recheck(tmp_path):
    h = Host()
    rt = h.runtime(tmp_path)
    h.peers['sleep_rhythm'] = {'state': 'SLEEPING'}
    rt.tick()
    assert 'sleeping' in rt.scan_reminders() and not h.jobs
    h.peers.clear()
    h.rows += (Line(3, NOW, 'user', '在吗'),)
    assert 'conversation' in rt.scan_reminders() and not h.jobs
    h.now += 900
    assert '入队' in rt.scan_reminders()
    h.peers['mood_climate'] = {'mood': '闷'}
    h.judge()
    assert not h.requests and rt.pending_reminders()


def test_manual_scan_does_not_fall_back_to_signal_when_fact_already_discussed(tmp_path):
    h = Host()
    h.rows += (Line(3, NOW - 1000, 'assistant', TEXT),)
    rt = h.runtime(tmp_path)
    signal = dict(source='weather', fact='傍晚有暴雨预警', generated_at=NOW,
                  ttl_seconds=86400, cooldown_label='rain')
    assert rt.inbox.receive(signal, rt.state, NOW)
    rt.scan_reminders()
    assert not h.jobs and not h.requests
    rt.tick()
    h.judge()
    assert signal['fact'] in h.requests[0][0]
    assert len(h.reads) == 2  # 普通引信的异步复核不再次读取事实。


@pytest.mark.parametrize('failure', ['view', 'missing', 'ledger'])
def test_unavailable_facts_do_not_break_ordinary_signal(tmp_path, failure):
    h = Host()
    if failure == 'ledger':
        (tmp_path / 'reminders.json').write_text('{', encoding='utf-8')
    elif failure == 'view':
        h.facts = OSError('unavailable')
    rt = h.runtime(tmp_path)
    if failure == 'missing':
        rt.bind_view(None)
    signal = dict(source='weather', fact='傍晚有暴雨预警', generated_at=NOW,
                  ttl_seconds=86400, cooldown_label='rain')
    assert rt.inbox.receive(signal, rt.state, NOW)
    rt.scan_reminders()
    assert not h.jobs and not rt.pending_reminders()
    rt.tick()
    h.judge()
    assert signal['fact'] in h.requests[0][0]
    h.receipt()
    assert rt.state.awaiting_reply and rt.ledger.get('meeting') is None


def test_followup_opt_in_cooldown_and_once_across_restart(tmp_path):
    h = Host()
    rt = h.runtime(tmp_path)
    rt.tick()
    h.judge()
    h.receipt()
    rt.reset_lock()
    # 宿主只给未来事实；另一条在窗口外的日程让视图保持可用。
    h.now = FACT['target_time'] + 24 * 3600
    h.facts = (dict(FACT, fact_id='later', target_time=h.now + 36 * 3600),)
    assert not rt.params.fact_followup_enabled and not rt.pending_reminders()
    rt.stop()
    rt = h.runtime(tmp_path, fact_followup_enabled=True, fact_followup_cooldown_hours=25)
    assert not rt.pending_reminders()
    h.now += 3600
    assert rt.pending_reminders()[0].followup
    assert '入队' in rt.scan_reminders()
    h.judge()
    assert TEXT in h.requests[-1][0] and len(h.requests) == 2
    h.receipt()
    rt.stop()
    rt = h.runtime(tmp_path, fact_followup_enabled=True)
    assert rt.ledger.get('meeting').followed_up_at == h.now and not rt.pending_reminders()
