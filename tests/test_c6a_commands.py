"""CC-03: administrator command registry and host-owned binding lifetime."""

import logging
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from app import mod_host
from app.commands import CommandRegistry, ModCommandRegistry, build_default_registry, _safe
from app.config import AsyncWorkerCfg, ModHostCfg
from app.mod_command_state import ModCommandState


def test_legacy_registry_contract():
    snapshot = Mock(return_value='preview')
    registry = build_default_registry(snapshot)
    assert isinstance(registry, CommandRegistry)
    assert registry.names() == ('/snapshot',)
    spec = registry.get('/snapshot')
    assert spec.admin_only is True and spec.usage == '/snapshot [dry]'
    assert spec.handler('dry') == 'preview'
    snapshot.assert_called_once_with('dry')
    assert registry.register('/local', str, admin_only=False, usage='/local') is None
    assert registry.get('/local').admin_only is False
    with pytest.raises(ValueError):
        registry.register('/local', str, admin_only=True, usage='')
    assert registry.get('/local').admin_only is False


def test_registry_dispatch_preserves_argument_and_empty_reply():
    registry = ModCommandRegistry()
    handler = Mock(side_effect=['done', ''])
    assert registry.register('demo', '/probe', handler, usage='/probe [text]') is True
    argument = 'simulate  明天 下午 3 点'
    assert registry.dispatch('/unknown', argument, is_admin=True) is None
    assert registry.dispatch('', '', is_admin=True) is None
    denied = registry.dispatch('/probe', argument, is_admin=False)
    assert denied is None or isinstance(denied, str) and denied != 'done'
    handler.assert_not_called()
    assert registry.dispatch('/probe', argument, is_admin=True) == 'done'
    handler.assert_called_once_with(argument)
    assert registry.dispatch('/probe', '', is_admin=True) == ''
    handler.assert_called_with('')


@pytest.mark.parametrize('name', ['', '/', 'probe', '/two words', '/a/b', '/a\nb', None])
def test_invalid_command_rejected(name):
    registry = ModCommandRegistry()
    assert registry.register('demo', name, str) is False
    assert registry.register('demo', '/probe', None) is False
    assert registry.register('demo', '/probe', str) is True


def test_reserved_names_and_duplicate_owners_cannot_shadow_commands():
    registry = ModCommandRegistry()
    replacement = Mock(return_value='wrong')
    for name in ('/snapshot', '/exit', '/quit', '/stats', '/evict', '/purify',
                 '/search', '/prompt', '/history', '/digest', '/match'):
        assert registry.register('demo', name, replacement) is False
        assert registry.dispatch(name, '', is_admin=True) is None
    assert registry.register('demo', '/probe', lambda arg: 'original') is True
    for owner in ('demo', 'other'):
        assert registry.register(owner, '/probe', replacement) is False
    assert registry.dispatch('/probe', '', is_admin=True) == 'original'
    replacement.assert_not_called()


def test_registry_preserves_chinese_owner_and_dispatches():
    registry = ModCommandRegistry()
    handler = Mock(return_value='ok')
    assert registry.register('日程提醒', '/probe', handler) is True
    assert registry.get('/probe').owner == '日程提醒'
    assert registry.dispatch('/probe', 'status', is_admin=True) == 'ok'
    handler.assert_called_once_with('status')


def test_bad_handler_isolated_without_disclosing_payload(caplog):
    caplog.set_level(logging.DEBUG)
    secret = 'sk-' + 'x' * 32
    registry = ModCommandRegistry()
    handler = Mock(side_effect=[RuntimeError(secret), {'value': secret}, None, 'recovered'])
    assert registry.register('demo', '/probe', handler) is True
    for _ in range(3):
        reply = registry.dispatch('/probe', secret, is_admin=True)
        assert reply is None or isinstance(reply, str) and secret not in reply
    assert registry.dispatch('/probe', '', is_admin=True) == 'recovered'
    assert secret not in caplog.text


@pytest.mark.parametrize('code', [0, 2, 'payload'])
def test_handler_system_exit_isolated_without_disclosing_payload(code, caplog):
    caplog.set_level(logging.DEBUG)
    secret = 'sk-' + 'z' * 32
    failure = SystemExit(secret if code == 'payload' else code)
    registry = ModCommandRegistry()
    handler = Mock(side_effect=[failure, 'recovered'])
    assert registry.register('demo', '/probe', handler) is True
    reply = registry.dispatch('/probe', secret, is_admin=True)
    assert reply == '命令执行失败'
    assert secret not in reply
    assert registry.dispatch('/probe', '', is_admin=True) == 'recovered'
    assert secret not in caplog.text


def test_handler_keyboard_interrupt_propagates():
    registry = ModCommandRegistry()
    handler = Mock(side_effect=KeyboardInterrupt())
    assert registry.register('demo', '/probe', handler) is True
    with pytest.raises(KeyboardInterrupt):
        registry.dispatch('/probe', '', is_admin=True)


def _host(root, *, enabled=True):
    config = SimpleNamespace(
        mod_host=ModHostCfg(enabled=enabled), async_worker=AsyncWorkerCfg(enabled=False)
    )
    return mod_host.ModHost(root, config)


@pytest.fixture
def declare(tmp_path, monkeypatch):
    modules = {}
    directory = tmp_path / ModHostCfg(enabled=True).config_dir
    directory.mkdir(parents=True)
    monkeypatch.setattr(mod_host, '_import_mod', lambda root, decl: modules[decl.name])

    def add(name, bind=None, *, enabled=True):
        module = ModuleType(f'mods.{name}')
        if bind is not None:
            module.bind_commands = bind
        modules[name] = module
        (directory / f'{name}.yaml').write_text(
            f'enabled: {str(enabled).lower()}\nmodule: mods.{name}\n', encoding='utf-8'
        )
        return module

    return add


@pytest.mark.parametrize('owner', ['_demo', 'a' * 65])
def test_host_binds_commands_for_valid_declaration_names(tmp_path, declare, owner):
    handler = Mock(return_value='ok')
    declare(owner, lambda register: register('/probe', handler))
    host = _host(tmp_path)
    assert owner in host.mods()
    assert host.dispatch_mod_command('/probe', 'status', is_admin=True) == 'ok'
    handler.assert_called_once_with('status')


@pytest.mark.parametrize('host_first', [False, True], ids=['mod-first', 'host-first'])
def test_host_and_mod_command_names_cannot_shadow_each_other(tmp_path, declare, host_first):
    probe = Mock(return_value='mod reply')
    match = Mock(return_value='host reply')
    rejected = Mock(return_value='wrong')
    attempts = []

    def bind(register):
        attempts.append(register('/match', rejected))
        attempts.append(register('/probe', probe))

    declare('demo', None if host_first else bind)
    host = _host(tmp_path)
    if not host_first:
        assert attempts == [False, True]
    for name in ('/probe', '/snapshot', '/exit', '/quit', '/stats', '/evict',
                 '/purify', '/search', '/prompt', '/history', '/digest'):
        assert host.register_host_command(name, rejected) is False
    assert host.register_host_command('/match', match) is True
    assert host.register_host_command('/match', rejected) is False
    if host_first:
        declare('demo', bind)
        host.set_capabilities(frozenset({'extra'}))
    assert attempts == [False, True]
    dispatch = host.dispatch_mod_command
    for name in ('/probe', '/match'):
        assert dispatch(name, 'test', is_admin=False) is None
    probe.assert_not_called()
    match.assert_not_called()
    assert dispatch('/probe', 'status', is_admin=True) == 'mod reply'
    assert dispatch('/match', 'test', is_admin=True) == 'host reply'
    probe.assert_called_once_with('status')
    match.assert_called_once_with('test')
    rejected.assert_not_called()


@pytest.mark.parametrize('exit_code', [None, 0, 2], ids=['runtime-error', 'exit-0', 'exit-2'])
def test_host_rolls_back_failed_binding_and_keeps_other_mod(tmp_path, declare, caplog, exit_code):
    caplog.set_level(logging.DEBUG)
    secret = 'sk-' + 'y' * 32
    attempts = []
    stale = []
    rejected = Mock(return_value='wrong')
    healthy = Mock(return_value='ok')

    def broken(register):
        stale.append(register)
        attempts.append(register('/partial', rejected))
        attempts.append(register('/probe', rejected))
        if exit_code is not None:
            raise SystemExit(exit_code)
        raise RuntimeError(secret)

    def working(register):
        attempts.append(register('/probe', healthy, usage='/probe [text]'))

    declare('broken', broken)
    declare('working', working)
    host = _host(tmp_path)
    assert attempts == [True, True, True]
    assert stale[0]('/late', rejected) is False
    dispatch = host.dispatch_mod_command
    for name in ('/partial', '/late', '/unknown'):
        assert dispatch(name, '', is_admin=True) is None
    assert dispatch('/probe', 'force now', is_admin=False) != 'ok'
    healthy.assert_not_called()
    assert dispatch('/probe', 'force now', is_admin=True) == 'ok'
    healthy.assert_called_once_with('force now')
    rejected.assert_not_called()
    assert secret not in caplog.text


@pytest.mark.parametrize('exit_code', [0, 2])
def test_bind_commands_lookup_system_exit_isolated(tmp_path, declare, exit_code):
    lookups = []

    def lookup(name):
        if name == 'bind_commands':
            lookups.append(name)
            raise SystemExit(exit_code)
        raise AttributeError(name)

    broken = declare('broken')
    broken.__getattr__ = lookup
    healthy = Mock(return_value='ok')
    declare('working', lambda register: register('/probe', healthy))
    host = _host(tmp_path)
    assert lookups == ['bind_commands']
    assert 'broken' in host.mods()
    assert host.dispatch_mod_command('/probe', 'status', is_admin=True) == 'ok'
    healthy.assert_called_once_with('status')


def test_bind_commands_keyboard_interrupt_propagates(tmp_path, declare):
    bind = Mock(side_effect=KeyboardInterrupt())
    declare('demo', bind)
    with pytest.raises(KeyboardInterrupt):
        _host(tmp_path)
    bind.assert_called_once()


def test_capability_reload_replaces_handlers_and_revokes_old_registration(tmp_path, declare):
    registrations = []
    handlers = []

    def bind(register):
        registrations.append(register)
        handler = Mock(return_value=f'generation {len(registrations)}')
        handlers.append(handler)
        register('/probe', handler)

    declare('demo', bind)
    host = _host(tmp_path)
    dispatch = host.dispatch_mod_command
    assert dispatch('/probe', '', is_admin=True) == 'generation 1'
    host.set_capabilities(frozenset({'extra'}))
    assert registrations[0]('/stale', str) is False
    assert dispatch('/stale', 'x', is_admin=True) is None
    assert dispatch('/probe', '', is_admin=True) == 'generation 2'
    declare('demo', bind, enabled=False)
    host.set_capabilities(frozenset())
    assert 'demo' not in host.mods()
    assert registrations[1]('/late', str) is False
    assert dispatch('/late', 'x', is_admin=True) is None
    assert dispatch('/probe', '', is_admin=True) is None
    assert len(handlers) == 2
    for handler in handlers:
        handler.assert_called_once_with('')


@pytest.mark.parametrize('mode', ['disabled', 'empty', 'no_hook', 'no_registration'])
def test_idle_command_path_has_no_io_or_logging(tmp_path, declare, mode, monkeypatch, caplog):
    bind = Mock(return_value=None)
    if mode != 'empty':
        declare('demo', None if mode == 'no_hook' else bind)
    caplog.set_level(logging.DEBUG)
    host = _host(tmp_path, enabled=mode != 'disabled')
    if mode == 'no_registration':
        bind.assert_called_once()
    else:
        bind.assert_not_called()
    assert not caplog.records
    with monkeypatch.context() as patch:
        for method in ('open', 'iterdir', 'stat', 'mkdir'):
            patch.setattr(Path, method, lambda *a, **kw: pytest.fail('unexpected command IO'))
        for admin in (False, True):
            assert host.dispatch_mod_command('/probe', 'status', is_admin=admin) is None
    assert not caplog.records


def test_failed_command_logs_exactly_one_sanitized_record(caplog):
    """One record, ERROR level, no traceback, no argument and no exception text."""
    caplog.set_level(logging.DEBUG)
    secret = 'sk-' + 'w' * 32
    registry = ModCommandRegistry()
    assert registry.register('demo', '/probe', Mock(side_effect=RuntimeError(secret))) is True
    assert registry.dispatch('/probe', secret, is_admin=True) == '命令执行失败'
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelno == logging.ERROR
    assert record.exc_info is None
    message = record.getMessage()
    assert '/probe' in message and 'RuntimeError' in message
    assert secret not in message


def test_invalid_result_logs_exactly_one_sanitized_record(caplog):
    caplog.set_level(logging.DEBUG)
    secret = 'sk-' + 'v' * 32
    registry = ModCommandRegistry()
    assert registry.register('demo', '/probe', Mock(return_value={'value': secret})) is True
    assert registry.dispatch('/probe', secret, is_admin=True) == '命令返回了无效结果'
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelno == logging.ERROR
    assert record.exc_info is None
    assert secret not in record.getMessage()


@pytest.mark.parametrize('value', [1, 0, 'yes', '', [1], 1.0, None])
def test_only_exact_true_counts_as_admin(value):
    """A truthy-but-not-True flag must never reach mod code: authorization is strict."""
    registry = ModCommandRegistry()
    handler = Mock(return_value='ok')
    assert registry.register('demo', '/probe', handler) is True
    assert registry.dispatch('/probe', 'x', is_admin=value) is None
    handler.assert_not_called()


def test_log_label_sanitizer_is_total_and_strips_control_characters():
    class Hostile:
        def __str__(self):
            raise RuntimeError('sk-' + 't' * 32)

    # A raising __str__ must not turn an isolated failure into an escaping one.
    assert _safe(Hostile()) == '***'
    assert _safe('ok\nforged\r') == 'okforged'
    assert _safe('x' * 300) == 'x' * 64
    assert _safe('') == '***'
    assert _safe(None) == 'None'


def test_adopt_conflict_leaves_the_target_untouched():
    target = ModCommandRegistry()
    original = Mock(return_value='original')
    assert target.register('demo', '/probe', original) is True
    incoming = ModCommandRegistry()
    assert incoming.register('other', '/probe', Mock(return_value='wrong')) is True
    assert incoming.register('other', '/extra', Mock(return_value='extra')) is True
    # A single conflict rejects the whole merge: no partial publication.
    assert target.adopt(incoming) is False
    assert target.names() == ('/probe',)
    assert target.dispatch('/extra', '', is_admin=True) is None
    assert target.dispatch('/probe', '', is_admin=True) == 'original'
    assert target.adopt('not a registry') is False
    assert target.names() == ('/probe',)


def test_state_superseded_building_neither_publishes_nor_cancels_its_successor():
    state = ModCommandState()
    first = state.begin_locked()
    second = state.begin_locked()
    late = Mock(return_value='late')
    attempts = []

    def stale_hook(register):
        attempts.append(register('/probe', late))

    state.bind(first, 'demo', stale_hook)
    # Every registration of a superseded generation is refused.
    assert attempts == [False]
    # It may neither publish nor cancel the successor that replaced it.
    assert state.finish_locked(first, publish=True) is False
    assert state.loading_locked() is True

    handler = Mock(return_value='ok')
    assert state.bind(second, 'demo', lambda register: register('/probe', handler)) is True
    assert state.finish_locked(second, publish=True) is True
    assert state.loading_locked() is False
    assert state.names() == ('/probe',)
    assert state.dispatch('/probe', '', is_admin=True) == 'ok'
    late.assert_not_called()


def test_state_close_revokes_published_and_inflight_tables():
    state = ModCommandState()
    building = state.begin_locked()
    handler = Mock(return_value='ok')
    late = Mock(return_value='late')
    captured = []

    def hook(register):
        captured.append(register)
        assert register('/probe', handler) is True

    assert state.bind(building, 'demo', hook) is True
    assert state.finish_locked(building, publish=True) is True
    assert state.dispatch('/probe', '', is_admin=True) == 'ok'
    handler.reset_mock()

    state.close()
    assert state.loading_locked() is False
    assert state.names() == ()
    for admin in (False, True):
        assert state.dispatch('/probe', '', is_admin=admin) is None
    # The retained register callback of the closed generation stays refused.
    assert captured[0]('/late', late) is False
    assert state.finish_locked(building, publish=True) is False
    assert state.dispatch('/probe', '', is_admin=True) is None
    assert state.dispatch('/late', '', is_admin=True) is None
    handler.assert_not_called()
    late.assert_not_called()


def test_state_host_table_is_replaced_atomically_and_never_shadows_mods():
    state = ModCommandState()
    handler = Mock(return_value='host')
    rejected = Mock(return_value='wrong')
    assert state.register_host('/probe', rejected) is False
    assert state.register_host('/snapshot', rejected) is False
    assert state.register_host('/match', handler) is True
    assert state.register_host('/match', rejected) is False
    # The host slot is reserved for mods too: a mod can never take it over.
    building = state.begin_locked()
    attempts = []
    state.bind(building, 'demo', lambda register: attempts.append(register('/match', rejected)))
    assert attempts == [False]
    assert state.finish_locked(building, publish=True) is True
    assert state.dispatch('/match', 'test 甲', is_admin=True) == 'host'
    handler.assert_called_once_with('test 甲')
    rejected.assert_not_called()
    # A non-admin never reaches the host handler either.
    assert state.dispatch('/match', 'test 甲', is_admin=False) is None
    handler.assert_called_once_with('test 甲')
