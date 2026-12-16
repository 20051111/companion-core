"""CC-11: exercise optional rule handles through real local Mod declarations."""

import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import AsyncWorkerCfg, ModHostCfg
from app.mod_host import ModHost
from app.rule_matcher import RuleHit


_BIND = '''
def bind_rules(rules):
    global handle
    handle = rules

def get_rules():
    return handle
'''


@pytest.fixture
def declare(tmp_path, monkeypatch):
    # The loader validates cached package origins against the temporary root.
    for key in tuple(sys.modules):
        if key == 'mods' or key.startswith('mods.'):
            monkeypatch.delitem(sys.modules, key)
    directory = tmp_path / ModHostCfg(enabled=True).config_dir
    directory.mkdir(parents=True)

    def add(name, source=_BIND):
        package = tmp_path / 'mods' / name
        package.mkdir(parents=True)
        (package / '__init__.py').write_text(source, encoding='utf-8')
        declaration = directory / f'{name}.yaml'
        declaration.write_text(f'enabled: true\nmodule: mods.{name}\n', encoding='utf-8')
        return declaration

    yield add
    for key in tuple(sys.modules):
        if key == 'mods' or key.startswith('mods.'):
            sys.modules.pop(key)


def _host(root, *, enabled=True):
    return ModHost(root, SimpleNamespace(
        mod_host=ModHostCfg(enabled=enabled), async_worker=AsyncWorkerCfg(enabled=False)
    ))


def _unread_history():
    pytest.fail('an empty rule set must not consume history')
    yield 'unused'


def test_binding_registers_and_hot_updates_without_losing_last_valid_rule(tmp_path, declare):
    declare('alpha', '''
def bind_rules(rules):
    global handle
    handle = rules
    rules.register('topic', keywords=('a+b',), carry_turns=2)

def get_rules():
    return handle
''')
    host = _host(tmp_path)
    rules, = host.call_hook('get_rules')
    assert rules.scan_history(iter(['aab', '前a+b后', '继续'])) == (
        (), (RuleHit('alpha', 'topic', False, 'a+b'),), ()
    )
    assert rules.register('topic', regexes=(r'编号[0-9]',), carry_turns=1) is True
    texts = ['a+b', '查编号3', '继续', '编号7']
    expected = ((), (RuleHit('alpha', 'topic', False, '编号3'),), (),
                (RuleHit('alpha', 'topic', False, '编号7'),))
    assert rules.scan_history(texts) == expected
    for invalid in ('[', '(a+)+$'):
        assert rules.register('topic', regexes=(invalid,)) is False
        assert rules.scan_history(texts) == expected
    assert rules.unregister('topic') is True
    assert rules.unregister('topic') is False
    assert rules.scan_history(_unread_history()) == ()


def test_same_rule_id_and_history_are_owner_local(tmp_path, declare):
    for name in ('alpha', 'beta'):
        declare(name, _BIND + f'\ndef get_{name}():\n    return handle\n')
    host = _host(tmp_path)
    alpha, = host.call_hook('get_alpha')
    beta, = host.call_hook('get_beta')
    assert alpha.register('shared', keywords=('红',)) is True
    assert beta.scan_history(_unread_history()) == ()
    assert beta.register('shared', keywords=('蓝',)) is True
    texts = ['红', '蓝', '红蓝']
    red = (RuleHit('alpha', 'shared', False, '红'),)
    blue = (RuleHit('beta', 'shared', False, '蓝'),)
    assert alpha.scan_history(texts) == (red, (), red)
    assert beta.scan_history(texts) == ((), blue, blue)
    assert alpha.unregister('shared') is True
    assert alpha.scan_history(_unread_history()) == ()
    assert beta.scan_history(texts) == ((), blue, blue)


def test_reload_and_close_revoke_old_handles(tmp_path, declare):
    declaration = declare('alpha')
    host = _host(tmp_path)
    old, = host.call_hook('get_rules')
    assert old.register('topic', keywords=('旧',)) is True
    host.set_capabilities(frozenset({'new'}))
    current, = host.call_hook('get_rules')
    assert current.scan_history(_unread_history()) == ()
    assert current.register('topic', keywords=('新',)) is True
    assert old.unregister('topic') is False
    assert old.register('topic', keywords=('旧',)) is False
    assert old.scan_history(_unread_history()) == ()
    assert current.scan_history(['旧', '新']) == ((), (RuleHit('alpha', 'topic', False, '新'),))
    declaration.write_text('enabled: false\nmodule: mods.alpha\n', encoding='utf-8')
    host.set_capabilities(frozenset())
    assert not host.mods()
    assert current.scan_history(_unread_history()) == ()
    assert current.register('topic', keywords=('旧',)) is False

    declaration.write_text('enabled: true\nmodule: mods.alpha\n', encoding='utf-8')
    host.set_capabilities(frozenset({'new'}))
    last, = host.call_hook('get_rules')
    assert last.scan_history(_unread_history()) == ()
    assert last.register('topic', keywords=('新',)) is True
    host.close()
    assert last.scan_history(_unread_history()) == ()
    assert last.register('topic', keywords=('旧',)) is False
    assert last.unregister('topic') is False


def test_failed_binding_revokes_leaked_handle_without_breaking_peer(tmp_path, declare):
    declare('alpha', '''
def bind_rules(rules):
    global leaked
    leaked = rules
    rules.register('topic', keywords=('旧',))
    raise RuntimeError('broken bind')
''')
    declare('beta')
    host = _host(tmp_path)
    leaked = sys.modules['mods.alpha'].leaked
    assert leaked.scan_history(_unread_history()) == ()
    assert leaked.register('topic', keywords=('旧',)) is False
    rules, = host.call_hook('get_rules')
    assert rules.register('topic', keywords=('新',)) is True
    assert rules.scan_history(['新']) == ((RuleHit('beta', 'topic', False, '新'),),)


@pytest.mark.parametrize('enabled', [False, True], ids=['disabled', 'legacy-mod'])
def test_optional_binding_is_quiet(tmp_path, declare, enabled, monkeypatch, caplog):
    declaration = declare('legacy', 'def echo(text):\n    return text\n')
    caplog.set_level(logging.DEBUG)
    opened = []
    original_open = Path.open

    def track_open(path, *args, **kwargs):
        opened.append(path)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', track_open)
    if not enabled:
        monkeypatch.setattr(Path, 'iterdir', lambda path: pytest.fail('disabled host scanned disk'))
    host = _host(tmp_path, enabled=enabled)
    assert tuple(host.mods()) == (('legacy',) if enabled else ())
    assert host.call_hook('echo', '原文') == (('原文',) if enabled else ())
    assert host.mod_command_names() == ()
    host.close()
    assert opened == ([declaration] if enabled else [])
    assert not caplog.records


@pytest.mark.parametrize('enabled', [False, True], ids=['disabled', 'legacy-mod'])
def test_optional_binding_never_probes_module_getattr(tmp_path, declare, enabled, caplog):
    declare('legacy', '''
bind_queries = 0

def __getattr__(name):
    global bind_queries
    if name == 'bind_rules':
        bind_queries += 1
        raise RuntimeError('unexpected bind_rules lookup')
    raise AttributeError(name)

def echo(text):
    return text
''')
    caplog.set_level(logging.DEBUG)
    host = _host(tmp_path, enabled=enabled)
    assert tuple(host.mods()) == (('legacy',) if enabled else ())
    assert host.call_hook('echo', '原文') == (('原文',) if enabled else ())
    if enabled:
        assert sys.modules['mods.legacy'].bind_queries == 0
    else:
        assert 'mods.legacy' not in sys.modules
    host.close()
    assert not caplog.records
