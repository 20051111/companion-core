"""运行时接线测试：手动推进宿主串行任务和送达回执，不用真实队列或模型。"""
import json
from concurrent.futures import Future
from datetime import datetime
from types import SimpleNamespace

import pytest

from mods.mind_spark.analysis import Line
from mods.mind_spark.commands import handle_command
from mods.mind_spark.gates import ENTER_SLEEP, WAKE, WIND_DOWN
from mods.mind_spark.runtime import SparkRuntime
from mods.mind_spark.state import SparkStore
from mods.mind_spark.vocab import RULE_IDS

NOW = datetime(2026, 5, 12, 12).timestamp()
PLAN = '今天下午有个汇报好紧张'
FACT = '傍晚有暴雨预警'
PASS = {'authentic': True, 'natural': True, 'necessary': True}
LOOP = {'msg_id': 1, 'evidence': PLAN, 'topic': '汇报', 'delay_minutes': 30}


def signal(label='rain', **more):
    return dict(source='unknown_source', fact=FACT, generated_at=NOW, ttl_seconds=86400,
                cooldown_label=label, **more)


class Host:
    def __init__(self):
        self.now = NOW
        self.rows = [Line(1, NOW - 1800, 'user', '看了本书'), Line(2, NOW - 1200, 'assistant', '哪本呀')]
        self.rules = {}
        self.scans = []
        self.peers = {}
        self.events = []
        self.tasks = []
        self.calls = []
        self.requests = []

    def active_window(self):
        return tuple(self.rows)

    def peer_state(self, name):
        return self.peers.get(name, {})

    def publish(self, name, payload):
        self.events.append((name, payload))

    def register(self, rule_id, *, keywords, carry_turns):
        assert carry_turns == 0
        self.rules[rule_id] = keywords
        return True

    def unregister(self, key):
        del self.rules[key]

    def scan_history(self, texts):
        self.scans.append(texts)
        return tuple(tuple(SimpleNamespace(rule_id=key, carried=False) for key, words in self.rules.items()
                           if any(w in text for w in words)) for text in texts)

    def submit(self, job, *, priority):
        future = Future()
        self.tasks.append((job, future))
        return future

    def factory(self, *, json_schema, result_key, tail):
        assert json_schema['required'] == [result_key]

        def chat(*, system_instruction, history, user_text):
            assert not history and not system_instruction
            self.calls.append((result_key, user_text))
            return self.result

        return SimpleNamespace(chat=chat)

    def run(self, data=PASS):
        # 模拟 CC-06 返回结果槽本身的 JSON 字符串。
        self.result = json.dumps(data, ensure_ascii=False)
        job, future = self.tasks.pop(0)
        future.set_result(job())

    def request_proactive(self, brief, *, scene):
        future = Future()
        self.requests.append((scene, brief, future))
        return future

    def receipt(self, status='ok'):
        self.requests[-1][2].set_result(SimpleNamespace(status=status))

    def runtime(self, path, *, peers=True):
        rt = SparkRuntime(clock=lambda: self.now)
        rt.bind_rules(self)
        rt.bind_view(self)
        if peers:
            rt.bind_peer(self)
        rt.bind_host_turn(self)
        rt.bind_fast_worker(self.submit)
        rt.bind_background_client_factory(self.factory)
        assert rt.start(path) is rt
        return rt


def test_cool_then_extract_and_echo_without_peers(tmp_path):
    h = Host()
    h.rows = [Line(1, NOW - 30, 'user', PLAN), Line(2, NOW, 'assistant', '慢慢说')]
    rt = h.runtime(tmp_path, peers=False)
    assert (tmp_path / 'params.yaml').is_file() and set(h.rules) == RULE_IDS
    ((interval, tick),) = rt.scheduled_jobs()
    assert interval == rt.params.tick_seconds
    turn = SimpleNamespace(msg_ids=(1,), text=PLAN, now=NOW - 30)
    rt.on_rule_hits(turn, (SimpleNamespace(rule_id='mind_spark_plan', carried=False),))
    rt.on_turn_start(turn)
    assert rt.dynamic_blocks(turn) == ()
    rt.on_turn_end(turn, '慢慢说')
    tick()
    assert not h.scans and not h.tasks and not h.calls
    h.now += 12 * 60
    tick()
    tick()
    assert h.scans == [[PLAN, '慢慢说']] and len(h.tasks) == 1 and not h.calls
    h.run(LOOP)
    assert h.calls[0][0] == 'loop' and '慢慢说' in h.calls[0][1]
    assert PLAN in rt.status() and len(SparkStore(tmp_path).load(h.now).open_loops) == 1
    h.now += 18 * 60
    tick()
    h.run()
    scene, brief, _ = h.requests[0]
    assert scene == 'echo' and PLAN in brief and '内部念头简报' in brief
    assert not rt.state.awaiting_reply and len(rt.state.open_loops) == 1
    tick()
    assert not h.tasks and len(h.requests) == 1
    h.receipt()
    rt.stop()
    assert not h.rules and rt.scheduled_jobs() == () and rt.exposed_state() == {}
    rt.start(tmp_path)
    assert rt.exposed_state() == {'awaiting_reply': True, 'last_replied': False, 'last_proactive_at': h.now}
    assert not rt.state.open_loops and set(h.rules) == RULE_IDS


def test_manual_extract_still_screens_and_rechecks_cancellation(tmp_path):
    h = Host()
    rt = h.runtime(tmp_path)
    assert '未命中' in rt.extract() and not h.tasks
    h.rows += [Line(3, NOW, 'user', PLAN), Line(4, NOW, 'assistant', '祝顺利')]
    assert '入队' in rt.extract() and not h.calls
    h.rows += [Line(5, NOW, 'user', '汇报取消了'), Line(6, NOW, 'assistant', '好')]
    h.run({'loop': {**LOOP, 'msg_id': 3}})
    assert not rt.state.open_loops and not h.requests


def test_signal_rechecks_new_window_and_mood_before_delivery(tmp_path):
    h = Host()
    rt = h.runtime(tmp_path)
    rt.on_event('other', signal())
    rt.on_event('spark_signal', {'fact': FACT})
    assert not h.tasks
    rt.on_event('spark_signal', signal())
    rt.on_event('spark_signal', signal())
    assert len(h.tasks) == 1 and not h.calls
    h.peers['mood_climate'] = {'clinginess': '收着'}
    h.run()
    assert not h.requests and 'withdrawn' in rt.trigger('normal')
    h.peers.clear()
    rt.tick()
    h.rows.append(Line(3, NOW, 'user', '回来了'))
    h.run()
    assert not h.requests and not rt.state.awaiting_reply
    assert '入队' in rt.trigger('normal')
    h.run({'verdict': {**PASS, 'necessary': False}})
    assert not h.requests and rt.state.notes[0].summary == FACT
    assert 'repeat' in rt.trigger() and rt.dynamic_blocks() == ()


def test_success_fuses_all_scenes_until_new_user_and_publishes_once(tmp_path):
    h = Host()
    rt = h.runtime(tmp_path)
    rt.on_event('spark_signal', signal())
    h.run()
    assert h.requests[0][0] == 'signal' and FACT in h.requests[0][1]
    h.rows.append(Line(3, NOW, 'user', '刚好回来'))
    h.receipt()
    assert rt.state.cooldowns['rain'] > NOW and not h.events
    rt.on_event('spark_signal', signal('second'))
    rt.on_event(WAKE, {'has_pending': False})
    rt.on_event(ENTER_SLEEP, {})
    rt.on_turn_start(SimpleNamespace(msg_ids=(3,), text='谢谢', now=NOW))
    assert rt.state.awaiting_reply and not h.tasks and not h.events
    turn = SimpleNamespace(msg_ids=(5,), text='谢谢你还记得', now=NOW + 60)
    rt.on_turn_start(turn)
    rt.on_turn_start(turn)
    assert not rt.state.awaiting_reply and rt.state.last_replied
    assert [(name, event['outcome']) for name, event in h.events] == [('on_proactive_outcome', 'engaged')]
    assert rt.dynamic_blocks(turn) and FACT not in rt.dynamic_blocks(turn)[0]
    rt.on_turn_end(turn, '好')
    assert not rt.dynamic_blocks(turn)
    assert SparkStore(tmp_path).load(NOW + 60).last_replied


def test_unanswered_timeout_persists_without_followup_and_late_reply_only_unlocks(tmp_path):
    h = Host()
    rt = h.runtime(tmp_path)
    rt.on_event('spark_signal', signal())
    h.run()
    h.receipt()
    h.now += rt.params.unanswered_minutes * 60
    rt.tick()
    rt.stop()
    rt.start(tmp_path)
    h.now += 4 * 3600
    rt.tick()
    rt.on_event('spark_signal', signal('another'))
    assert 'awaiting_reply' in rt.trigger() and not h.tasks
    assert len(h.events) == 1 and h.events[0][1]['outcome'] == 'unanswered'
    h.rows.append(Line(4, h.now, 'user', '谢谢你'))
    rt.tick()
    assert not rt.state.awaiting_reply and len(h.events) == 1 and len(h.requests) == 1


def test_wind_cancels_queued_judge_and_sleep_only_allows_real_closing(tmp_path):
    h = Host()
    rt = h.runtime(tmp_path)
    h.peers['mood_climate'] = {'mood': '暖', 'clinginess': '贴近'}
    rt.on_event('spark_signal', signal(kind='strong', scene='routine_keeper', bypass_sleep=True))
    rt.on_event(WIND_DOWN, {})
    h.run()
    assert not h.calls and not h.requests and 'winding_down' in rt.trigger()
    h.peers['sleep_rhythm'] = {'state': 'SLEEPING'}
    rt.on_event(ENTER_SLEEP, {'bilateral_farewell': True})
    assert not h.tasks and 'sleeping' in rt.trigger('night')
    rt.on_event(ENTER_SLEEP, {'bilateral_farewell': False})
    h.run()
    assert h.requests[0][0] == 'goodnight' and FACT not in h.requests[0][1]
    h.receipt()
    assert not rt.state.cooldowns and rt.state.awaiting_reply


def test_morning_yields_to_catchup_then_uses_real_context(tmp_path):
    h = Host()
    h.rows = [Line(1, NOW - 16 * 3600, 'user', '昨天的展览太棒了'),
              Line(2, NOW - 15 * 3600, 'assistant', '喜欢哪幅？')]
    h.peers['mood_climate'] = {'mood': '暖'}
    rt = h.runtime(tmp_path)
    rt.on_event(WAKE, {'has_pending': True})
    assert not h.tasks and not h.requests
    assert 'catchup' in rt.trigger('morning')
    rt.on_event(WAKE, {'has_pending': False})
    rt.on_event(WAKE, {'has_pending': False})
    assert len(h.tasks) == 1
    h.run()
    assert h.requests[0][0] == 'goodmorning' and h.rows[0].text in h.requests[0][1]
    h.receipt()
    assert '清除' in rt.reset_lock() and 'proactive_interval' in rt.trigger('morning')
    assert not rt.state.last_replied and not h.events


@pytest.mark.parametrize('failure', ['worker', 'receipt', 'rejected'])
def test_failure_releases_slot_and_retry_requires_fresh_judgment(tmp_path, failure):
    h = Host()
    rt = h.runtime(tmp_path)
    rt.on_event('spark_signal', signal())
    if failure == 'worker':
        h.tasks.pop()[1].set_exception(RuntimeError('worker failed'))
    else:
        h.run()
        if failure == 'receipt':
            h.requests[0][2].set_exception(RuntimeError('failed'))
        else:
            h.receipt('rejected')
    assert not rt.state.awaiting_reply and not rt.state.cooldowns
    assert '入队' in rt.trigger()
    h.run()
    h.receipt()
    assert rt.state.awaiting_reply and rt.state.cooldowns['rain'] > NOW


def test_queue_refusal_and_immediate_rejection_can_recover(tmp_path):
    h = Host()
    rt = h.runtime(tmp_path)
    rt.bind_fast_worker(lambda job, **kwargs: None)
    rt.on_event('spark_signal', signal())
    assert not h.calls and not h.requests
    rt.bind_fast_worker(h.submit)
    rejected = Future()
    rejected.set_result(SimpleNamespace(status='rejected'))
    rt.bind_host_turn(SimpleNamespace(request_proactive=lambda brief, *, scene: rejected))
    assert '入队' in rt.trigger()
    h.run()
    assert not rt.state.awaiting_reply and not rt.state.cooldowns
    rt.bind_host_turn(h)
    assert '入队' in rt.trigger()
    h.run()
    h.receipt()
    assert rt.state.awaiting_reply and 'rain' in rt.status()
    assert isinstance(rt.status(), str) and 'rain' in handle_command(rt, 'status')


def test_stopped_generation_ignores_old_worker_and_delivery(tmp_path):
    h = Host()
    rt = h.runtime(tmp_path)
    rt.on_event('spark_signal', signal())
    rt.stop()
    rt.start(tmp_path)
    rt.on_event('spark_signal', signal())
    h.run()
    assert not h.calls and not h.requests
    h.run()
    assert len(h.requests) == 1
    rt.stop()
    rt.start(tmp_path)
    h.receipt()
    assert not rt.state.awaiting_reply and not rt.state.cooldowns
