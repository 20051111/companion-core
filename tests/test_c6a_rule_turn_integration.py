"""CC-11: drive the CLI lifecycle through real coordinator batches and a local Mod."""

import sys
from contextlib import closing
from types import SimpleNamespace

import pytest

from app.cli_chat import _CoreLifecycle
from app.config import AsyncWorkerCfg, ModHostCfg
from app.mod_host import ModHost
from app.rule_matcher import RuleHit, RuleMatcher
from app.session import TurnCoordinator


_PROBE = '''
from app.mod_host import GATE_SLEEPING, GateSignal

events = []
by_id = {}

def bind_rules(rules):
    global handle
    handle = rules

def on_rule_hits(turn, hits):
    by_id[turn.msg_ids[-1]] = hits
    if hits:
        events.append(('hits', turn.text, hits))

def record(stage, turn):
    hits = by_id.get(turn.msg_ids[-1], ())
    events.append((stage, turn.text, hits))
    return hits

def on_turn_start(turn):
    record('start', turn)

def gate_signal(turn):
    if record('gate', turn) and turn.msg_ids == (1, 2):
        return GateSignal(GATE_SLEEPING)

def dynamic_blocks(turn):
    return ('matched',) if record('inject', turn) else ()

def on_turn_end(turn, reply):
    record('end', turn)
'''


@pytest.fixture
def local_host(tmp_path, monkeypatch):
    for key in tuple(sys.modules):
        if key == 'mods' or key.startswith('mods.'):
            monkeypatch.delitem(sys.modules, key)
    package = tmp_path / 'mods' / 'probe'
    package.mkdir(parents=True)
    (package / '__init__.py').write_text(_PROBE, encoding='utf-8')
    directory = tmp_path / ModHostCfg().config_dir
    directory.mkdir(parents=True)
    (directory / 'probe.yaml').write_text('enabled: true\nmodule: mods.probe\n', encoding='utf-8')
    hosts = []

    def build(*, enabled=True, hooks=False):
        cfg = ModHostCfg(enabled=enabled, gate_enabled=hooks, inject_enabled=hooks)
        host = ModHost(tmp_path, SimpleNamespace(mod_host=cfg, async_worker=AsyncWorkerCfg()))
        hosts.append(host)
        return host, sys.modules.get('mods.probe')

    yield build
    for host in hosts:
        host.close()
    for key in tuple(sys.modules):
        if key == 'mods' or key.startswith('mods.'):
            sys.modules.pop(key)


@pytest.fixture
def scans(monkeypatch):
    texts = []
    original = RuleMatcher.scan_turn

    def counted(self, text):
        texts.append(text)
        return original(self, text)

    monkeypatch.setattr(RuleMatcher, 'scan_turn', counted)
    return texts


class _FakeCore:
    def __init__(self):
        self.config = SimpleNamespace()
        self.pager = SimpleNamespace(evict=lambda: None)
        self.injected_blocks = ()
        self.next_id = 0
        self.requests = []

    def ingest_user(self, text, media):
        self.next_id += 1
        return SimpleNamespace(msg_id=self.next_id)

    def prepare(self, text, *, mark_accessed, cancel, last_msg_id):
        self.requests.append((text, self.injected_blocks))
        self.injected_blocks = ()
        return text

    def generate(self, ctx, *, cancel):
        return '回复：' + ctx

    def commit(self, ctx, reply):
        return reply


def _run(batches, host=None, *, hooks=False):
    core = _FakeCore()
    replies, errors = [], []
    with closing(TurnCoordinator(
        core, base_window=60, host=host, now=lambda: 123,
        lifecycle=_CoreLifecycle(host) if host is not None else None,
        gate=host.gate_decision if hooks else None,
        inject=host.collect_dynamic_blocks if hooks else None,
        on_reply=replies.append, on_error=errors.append,
    )) as coordinator:
        for batch in batches:
            for text in batch:
                coordinator.submit(text)
            coordinator.barrier()
            assert errors == []
    return core.requests, replies


def test_blocked_batch_scanned_once_and_not_replayed_with_pending(local_host, scans):
    host, probe = local_host(hooks=True)
    assert probe.handle.register('topic', keywords=('a+b',), carry_turns=2)
    requests, replies = _run([('开头', 'a+b'), ('继续',), ('再问',), ('结束',)], host, hooks=True)

    first = '开头\na+b'
    joined = first + '\n继续'
    assert scans == [first, '继续', '再问', '结束']
    direct = (RuleHit('probe', 'topic', False, 'a+b'),)
    carry = (RuleHit('probe', 'topic', True),)
    assert probe.events == [
        ('hits', first, direct), ('start', first, direct), ('gate', first, direct),
        ('hits', '继续', carry), ('start', '继续', carry), ('gate', '继续', carry),
        ('inject', joined, carry), ('end', '继续', carry),
        ('hits', '再问', carry), ('start', '再问', carry), ('gate', '再问', carry),
        ('inject', '再问', carry), ('end', '再问', carry),
        ('start', '结束', ()), ('gate', '结束', ()), ('inject', '结束', ()), ('end', '结束', ()),
    ]
    assert requests == [(joined, ('matched',)), ('再问', ('matched',)), ('结束', ())]
    assert replies == ['回复：' + joined, '回复：再问', '回复：结束']


def test_lifecycle_alone_advances_once_per_turn_not_at_end(local_host, scans):
    host, probe = local_host()
    assert probe.handle.register('topic', keywords=('命中',), carry_turns=1)
    batches = [('命中', '补充'), ('追问',), ('无关',)]
    assert _run(batches, host) == _run(batches)
    assert scans == ['命中\n补充', '追问', '无关']
    direct = (RuleHit('probe', 'topic', False, '命中'),)
    carry = (RuleHit('probe', 'topic', True),)
    assert probe.events == [
        ('hits', '命中\n补充', direct), ('start', '命中\n补充', direct), ('end', '命中\n补充', direct),
        ('hits', '追问', carry), ('start', '追问', carry), ('end', '追问', carry),
        ('start', '无关', ()), ('end', '无关', ()),
    ]


@pytest.mark.parametrize('enabled', [False, True], ids=['disabled', 'no-rules'])
def test_idle_rule_path_preserves_baseline(local_host, scans, enabled):
    host, probe = local_host(enabled=enabled)
    batches = [('原文', 'a+b'), ('追问',)]
    baseline = _run(batches)
    assert baseline[1] == ['回复：原文\na+b', '回复：追问']
    assert _run(batches, host) == baseline
    assert scans == []
    if enabled:
        assert probe.by_id == {}
        assert probe.events == [
            ('start', '原文\na+b', ()), ('end', '原文\na+b', ()),
            ('start', '追问', ()), ('end', '追问', ()),
        ]
    else:
        assert probe is None
