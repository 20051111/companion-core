"""C4'：通过真实 ModHost 验证媒体服务、后端注册与声明依赖。"""

import base64
import logging
import sys
from types import ModuleType
from unittest.mock import Mock

import pytest
import yaml

from app import mod_host
from app.capabilities import MEDIA_DESCRIBE, MEDIA_IN_IMAGE, MEDIA_OUT_IMAGE, MEDIA_OUT_TTS
from app.config import load_config
from app.media import MediaLibrary, is_local_media_ref
from app.media_service import MediaCapabilityError
from tests.test_c4_media_service import _Backend, _fake_av, _png, _wav


_PORTS = {MEDIA_DESCRIBE: 'describe', MEDIA_OUT_TTS: 'speak', MEDIA_OUT_IMAGE: 'render'}


@pytest.fixture
def make_host(tmp_path, example_yaml_path):
    def build(*, media=True, enabled=True, enable_factory=False):
        raw = yaml.safe_load(example_yaml_path.read_text(encoding='utf-8'))
        raw['media']['enabled'] = media
        raw['mod_host']['enabled'] = enabled
        if enable_factory:
            raw['async_worker']['enabled'] = True
        (tmp_path / 'config.yaml').write_text(yaml.safe_dump(raw), encoding='utf-8')
        return mod_host.ModHost(tmp_path, load_config('config.yaml', repo_root=tmp_path))

    return build


@pytest.mark.parametrize('media, enabled', [(True, True), (False, True), (True, False)])
def test_unavailable_ports_are_lazy_silent_until_called(
    make_host, tmp_path, monkeypatch, caplog, media, enabled,
):
    caplog.set_level(logging.DEBUG)
    library_init = Mock(side_effect=AssertionError('unexpected media library construction'))
    monkeypatch.setattr(MediaLibrary, '__init__', library_init)
    factory = Mock(side_effect=AssertionError('unexpected backend construction'))
    host = make_host(media=media, enabled=enabled)
    if not (media and enabled):
        for name in _PORTS:
            assert host.backend_registry.register(name, factory)

    # An advertised capability alone must never substitute for an available backend.
    host.set_capabilities(frozenset(_PORTS))
    service = host.media_service
    for name in _PORTS:
        assert host.has(name) is False
        assert name not in host.capabilities()
        assert service.has(name) is False
    assert caplog.records == []
    assert not (tmp_path / 'memory').exists()

    secret = 'sk-' + 'private' * 5
    encoded = base64.b64encode(b'private media payload').decode('ascii')
    argument = 'https://invalid.example/?' + 'rkey=' + secret + '&base64=' + encoded
    for name, method in _PORTS.items():
        caplog.clear()
        with pytest.raises(MediaCapabilityError) as exc:
            getattr(service, method)(argument)
        record, = caplog.records
        assert record.levelno == logging.ERROR
        assert name in record.getMessage()
        for marker in (secret, encoded, 'rkey', 'base64', 'invalid.example'):
            assert marker not in caplog.text
            assert marker not in str(exc.value)
    factory.assert_not_called()
    library_init.assert_not_called()
    assert not (tmp_path / 'memory').exists()


def test_registration_updates_existing_service_without_replacing_other_caps(make_host, tmp_path, caplog):
    host = make_host()
    service = host.media_service
    factory = Mock()
    caplog.set_level(logging.DEBUG)
    external = frozenset({MEDIA_IN_IMAGE, 'custom.input'})
    host.set_capabilities(external)
    assert host.capabilities() == external
    registered = set()
    for name in _PORTS:
        assert host.has(name) is False
        assert host.backend_registry.register(name, factory) is True
        registered.add(name)
        assert service.capabilities() == registered
        assert host.capabilities() == external | registered
        assert all(host.has(cap) for cap in external | registered)

    host.set_capabilities(frozenset())
    assert host.capabilities() == frozenset(_PORTS)
    assert all(host.has(name) for name in _PORTS)
    assert not any(host.has(name) for name in external)
    factory.assert_not_called()
    assert not (tmp_path / 'memory').exists()
    assert caplog.records == []


@pytest.mark.parametrize('name', _PORTS)
def test_requires_and_optional_binding_use_actual_service(
    name, make_host, tmp_path, monkeypatch, caplog,
):
    directory = tmp_path / 'config' / 'mods'
    directory.mkdir(parents=True)
    declaration = {'enabled': True, 'module': 'mods.consumer', 'requires': [name]}
    (directory / 'consumer.yaml').write_text(yaml.safe_dump(declaration), encoding='utf-8')
    consumer = ModuleType('mods.consumer')
    consumer.bind_media_service = Mock()
    importer = Mock(return_value=consumer)
    monkeypatch.setattr(mod_host, '_import_mod', importer)

    host = make_host()
    assert 'consumer' not in host.mods()
    assert name in caplog.text and 'missing capabilities' in caplog.text
    importer.assert_not_called()
    factory = Mock()
    assert host.backend_registry.register(name, factory)
    assert host.has(name) is True
    # Trigger declaration evaluation through the public capability reload path.
    host.set_capabilities(frozenset({'custom.input'}))
    assert host.mods()['consumer'].requires == (name,)
    consumer.bind_media_service.assert_called_with(host.media_service)
    factory.assert_not_called()


@pytest.fixture
def local_mods(tmp_path):
    packages = tmp_path / 'mods'
    packages.mkdir()
    (packages / '__init__.py').touch()
    declarations = tmp_path / 'config' / 'mods'
    declarations.mkdir(parents=True)

    def install(name, source, requires=()):
        package = packages / name
        package.mkdir()
        (package / '__init__.py').write_text(source, encoding='utf-8')
        path = declarations / f'{name}.yaml'
        declaration = {'enabled': True, 'module': f'mods.{name}', 'requires': list(requires)}
        path.write_text(yaml.safe_dump(declaration), encoding='utf-8')
        return path

    def detach_mods():
        return {key: sys.modules.pop(key) for key in tuple(sys.modules)
                if key == 'mods' or key.startswith('mods.')}

    saved = detach_mods()
    try:
        yield install
    finally:
        detach_mods()
        sys.modules.update(saved)


def test_missing_media_in_rule_callback_logs_once_and_keeps_dispatching(make_host, local_mods, caplog):
    local_mods('alpha', '''
def bind_media_service(service):
    global media
    media = service

def bind_rules(rules):
    rules.register('draw', keywords=['画图'])

def on_rule_hits(turn, hits):
    events.append(('alpha', hits[0].rule_id))
    media.render(turn.text)
''')
    local_mods('beta', '''
def bind_rules(rules):
    rules.register('read', keywords=['朗读'])

def on_rule_hits(turn, hits):
    events.append(('beta', hits[0].rule_id))

def on_turn_start(turn):
    events.append(('start', turn.msg_ids))
    return 'started'
''')
    host = make_host()
    alpha, beta = sys.modules['mods.alpha'], sys.modules['mods.beta']
    assert alpha.media is host.media_service
    assert host.has(MEDIA_OUT_IMAGE) is False
    events = alpha.events = beta.events = []
    secret = 'sk-' + 'private' * 5
    encoded = base64.b64encode(b'private rule payload').decode('ascii')
    text = '画图和朗读 https://invalid.example/?' + 'rkey=' + secret + '&base64=' + encoded
    turn = mod_host.TurnInfo(msg_ids=(7,), text=text, now=1)
    caplog.set_level(logging.DEBUG)
    assert host.call_hook('on_turn_start', turn) == ('started',)
    assert events == [('alpha', 'draw'), ('beta', 'read'), ('start', (7,))]
    error, = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert error.levelno == logging.ERROR
    assert MEDIA_OUT_IMAGE in error.getMessage()
    for marker in ('on_rule_hits failed', secret, encoded, 'rkey', 'base64', 'invalid.example'):
        assert marker not in caplog.text


@pytest.fixture
def private_payload():
    secret = 'sk-' + 'private' * 5
    encoded = base64.b64encode(b'private callback payload').decode('ascii')
    argument = 'https://invalid.example/?' + 'rkey=' + secret + '&base64=' + encoded
    return argument, (secret, encoded, 'rkey', 'base64', 'invalid.example')


def _assert_single_media_error(caplog, name, markers):
    error, = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert error.levelno == logging.ERROR
    assert name in error.getMessage()
    for marker in markers:
        assert marker not in caplog.text


@pytest.mark.parametrize('ordinary_failure', [False, True], ids=['missing-render', 'hook-error'])
def test_failed_media_binding_retries_until_success(
    make_host, local_mods, caplog, private_payload, ordinary_failure,
):
    argument, markers = private_payload
    local_mods('alpha', f'''
attempts = []
refs = []
argument = {argument!r}

def bind_media_service(service):
    attempts.append(service)
    if {ordinary_failure!r} and len(attempts) == 1:
        raise RuntimeError(argument)
    refs.append(service.render(argument))
''')
    caplog.set_level(logging.DEBUG)
    host = make_host()
    alpha = sys.modules['mods.alpha']
    assert not host.has(MEDIA_OUT_IMAGE)
    assert alpha.attempts == [host.media_service]
    assert alpha.refs == []
    expected = 'bind_media_service failed' if ordinary_failure else MEDIA_OUT_IMAGE
    _assert_single_media_error(caplog, expected, markers)

    caplog.clear()
    backend = _Backend(_png())
    assert host.backend_registry.register(MEDIA_OUT_IMAGE, backend.factory)
    assert host.has(MEDIA_OUT_IMAGE)
    for capability in ('custom.retry', 'custom.reuse'):
        host.set_capabilities(frozenset({capability}))
        assert host.has(capability)
        assert sys.modules['mods.alpha'] is alpha
        assert alpha.attempts == [host.media_service] * 2
        ref, = alpha.refs
        assert is_local_media_ref(ref)
        assert backend.calls == [argument]
    assert not any(record.levelno >= logging.ERROR for record in caplog.records)
    for marker in markers:
        assert marker not in caplog.text


def test_nested_missing_speak_propagates_through_render_and_admin_command(
    make_host, local_mods, caplog, private_payload,
):
    local_mods('alpha', '''
from app.capabilities import MEDIA_OUT_IMAGE

calls = []

def bind_media_service(service):
    global media
    media = service

def render(argument):
    calls.append(argument)
    return media.speak(argument)

def bind_backends(register):
    register(MEDIA_OUT_IMAGE, lambda: render)

def invoke(argument):
    return media.render(argument)

def bind_commands(register):
    register('/probe', invoke)
''')
    host = make_host()
    alpha = sys.modules['mods.alpha']
    assert host.has(MEDIA_OUT_IMAGE)
    assert not host.has(MEDIA_OUT_TTS)
    argument, markers = private_payload
    caplog.set_level(logging.DEBUG)
    caplog.clear()
    assert host.dispatch_mod_command('/probe', argument, is_admin=True) == '命令执行失败'
    assert alpha.calls == [argument]
    _assert_single_media_error(caplog, MEDIA_OUT_TTS, markers)

    caplog.clear()
    with pytest.raises(MediaCapabilityError) as exc:
        host.media_service.render(argument)
    assert alpha.calls == [argument, argument]
    assert MEDIA_OUT_TTS in str(exc.value)
    for marker in markers:
        assert marker not in str(exc.value)
    _assert_single_media_error(caplog, MEDIA_OUT_TTS, markers)


@pytest.mark.parametrize('name', _PORTS)
def test_missing_media_in_admin_command(make_host, local_mods, caplog, private_payload, name):
    local_mods('alpha', '''
calls = []

def bind_media_service(service):
    global media
    media = service

def invoke(argument):
    calls.append(argument)
    return getattr(media, method)(argument)

def bind_commands(register):
    register('/probe', invoke)
''')
    host = make_host()
    alpha = sys.modules['mods.alpha']
    assert alpha.media is host.media_service
    assert not host.has(name)
    alpha.method = _PORTS[name]
    argument, markers = private_payload
    caplog.set_level(logging.DEBUG)
    caplog.clear()
    assert host.dispatch_mod_command('/probe', argument, is_admin=False) is None
    assert alpha.calls == []
    assert caplog.records == []
    for count in (1, 2):
        caplog.clear()
        assert host.dispatch_mod_command('/probe', argument, is_admin=True) == '命令执行失败'
        assert alpha.calls == [argument] * count
        _assert_single_media_error(caplog, name, markers)


@pytest.mark.parametrize('name', _PORTS)
@pytest.mark.parametrize('hook', ['bind_rules', 'bind_background_client_factory'])
def test_cached_media_failure_isolated_on_reload(
    make_host, local_mods, caplog, private_payload, name, hook,
):
    local_mods('alpha', '''
media = None
calls = []
registrations = []
hits = []

def bind_media_service(service):
    global media
    media = service

def probe(hook):
    calls.append(hook)
    if media is not None and hook == failing_hook:
        getattr(media, method)(argument)

def bind_background_client_factory(factory):
    probe('bind_background_client_factory')

def bind_rules(rules):
    global handle
    handle = rules
    registrations.append(rules.register('draw', keywords=['画图']))
    probe('bind_rules')

def on_rule_hits(turn, matches):
    hits.extend(hit.rule_id for hit in matches)

def on_turn_start(turn):
    return 'alpha'
''')
    local_mods('beta', '''
hits = []

def bind_rules(rules):
    rules.register('read', keywords=['朗读'])

def on_rule_hits(turn, matches):
    hits.extend(hit.rule_id for hit in matches)

def on_turn_start(turn):
    return 'beta'
''')
    host = make_host(enable_factory=True)
    alpha, beta = sys.modules['mods.alpha'], sys.modules['mods.beta']
    assert alpha.media is host.media_service
    assert not host.has(name)
    assert alpha.calls == ['bind_background_client_factory', 'bind_rules']
    alpha.failing_hook, alpha.method = hook, _PORTS[name]
    alpha.argument, markers = private_payload
    caplog.set_level(logging.DEBUG)
    caplog.clear()
    host.set_capabilities(frozenset({'custom.reload'}))
    assert sys.modules['mods.alpha'] is alpha
    assert set(host.mods()) == {'alpha', 'beta'}
    assert alpha.calls == ['bind_background_client_factory', 'bind_rules'] * 2
    assert alpha.registrations == [True, True]
    if hook == 'bind_rules':
        assert alpha.handle.register('late', keywords=['补登']) is False
    turn = mod_host.TurnInfo(msg_ids=(8,), text='画图和朗读', now=2)
    assert host.call_hook('on_turn_start', turn) == ('alpha', 'beta')
    assert alpha.hits == ([] if hook == 'bind_rules' else ['draw'])
    assert beta.hits == ['read']
    _assert_single_media_error(caplog, name, markers)


@pytest.mark.parametrize('still_blocked', [False, True])
def test_registration_before_publication_rechecks_blocked_consumer(
    make_host, local_mods, monkeypatch, caplog, still_blocked,
):
    local_mods('consumer', '''
bindings = []

def bind_media_service(service):
    bindings.append(service)
''', requires=[MEDIA_OUT_IMAGE])
    if still_blocked:
        local_mods('waiting', '', requires=[MEDIA_OUT_IMAGE, MEDIA_OUT_TTS])
    host = make_host()
    assert not host.has(MEDIA_OUT_IMAGE)
    assert 'consumer' not in host.mods()
    backend = _Backend(_png())
    load = host._resolve_declarations
    passes = []

    def register_before_publish(*args, **kwargs):
        assert len(passes) < 2, 'unexpected extra declaration negotiation'
        declarations = load(*args, **kwargs)
        passes.append(set(declarations))
        if len(passes) == 1:
            assert 'consumer' not in declarations
            assert not host.has(MEDIA_OUT_IMAGE)
            assert host.backend_registry.register(MEDIA_OUT_IMAGE, backend.factory)
        return declarations

    monkeypatch.setattr(host, '_resolve_declarations', register_before_publish)
    caplog.clear()
    host.set_capabilities(frozenset({'custom.input'}))
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert not any('consumer' in message for message in warnings)
    if still_blocked:
        assert 'waiting' not in host.mods()
        assert 'mods.waiting' not in sys.modules
        warning, = warnings
        assert 'waiting' in warning and 'missing capabilities' in warning
        assert MEDIA_OUT_TTS in warning and MEDIA_OUT_IMAGE not in warning
    else:
        assert warnings == []
    assert host.has(MEDIA_OUT_IMAGE)
    assert host.mods()['consumer'].requires == (MEDIA_OUT_IMAGE,)
    assert passes == [set(), {'consumer'}]
    consumer = sys.modules['mods.consumer']
    assert consumer.bindings == [host.media_service]
    assert is_local_media_ref(consumer.bindings[0].render('画图'))
    assert backend.calls == ['画图']
    assert backend.constructed == 1


@pytest.mark.parametrize('partial', [False, True], ids=['fully-blocked', 'partially-registered'])
def test_cached_provider_takes_over_after_conflict_clears(make_host, local_mods, partial):
    provider = '''
from app.capabilities import MEDIA_OUT_IMAGE, MEDIA_DESCRIBE

attempts = []
calls = []

def render(text):
    calls.append(text)
    return image

def bind_backends(register):
    results = [register(MEDIA_OUT_IMAGE, lambda: render)]
    if extra:
        results.append(register(MEDIA_DESCRIBE, lambda: lambda data: 'fallback description'))
    attempts.append(results)
'''
    preferred = local_mods('first', provider + 'extra = False\n')
    local_mods('second', provider + f'extra = {partial!r}\n')
    local_mods('consumer', '''
def bind_media_service(service):
    global media
    media = service
''', requires=[MEDIA_OUT_IMAGE])

    host = make_host()
    assert set(host.mods()) == {'first', 'second', 'consumer'}
    first, second, consumer = (sys.modules[f'mods.{name}'] for name in ('first', 'second', 'consumer'))
    first.image = second.image = _png()
    ports = {MEDIA_OUT_IMAGE, MEDIA_DESCRIBE} if partial else {MEDIA_OUT_IMAGE}
    rejected = [False, True] if partial else [False]
    assert host.capabilities() == ports
    assert host.has(MEDIA_OUT_IMAGE)
    assert consumer.media is host.media_service
    ref = consumer.media.render('before')
    assert first.calls == ['before'] and second.calls == []
    if partial:
        assert consumer.media.describe(ref) == 'fallback description'

    # A real reload with unchanged media ownership must reuse even a rejected bind.
    host.set_capabilities(frozenset({'custom.before'}))
    assert host.capabilities() == ports | {'custom.before'}
    assert first.attempts == [[True]]
    assert second.attempts == [rejected]

    preferred.write_text(yaml.safe_dump({'enabled': False, 'module': 'mods.first'}), encoding='utf-8')
    host.set_capabilities(frozenset({'custom.after'}))
    assert sys.modules['mods.second'] is second
    assert sys.modules['mods.consumer'] is consumer
    assert second.attempts == [rejected, [True] * len(ports)]
    assert set(host.mods()) == {'second', 'consumer'}
    assert host.mods()['consumer'].requires == (MEDIA_OUT_IMAGE,)
    assert host.capabilities() == ports | {'custom.after'}
    assert all(host.has(port) for port in ports)
    assert consumer.media is host.media_service
    ref = consumer.media.render('after')
    assert first.calls == ['before'] and second.calls == ['after']
    if partial:
        assert consumer.media.describe(ref) == 'fallback description'

    host.set_capabilities(frozenset())
    assert host.capabilities() == ports
    assert second.attempts == [rejected, [True] * len(ports)]


def test_host_output_refs_round_trip_through_describe(make_host, tmp_path, caplog):
    host = make_host()
    image, audio = _png(), _wav()
    render, speak, describe = _Backend(image), _Backend(audio), _Backend('一张图片')
    for name, backend in ((MEDIA_OUT_IMAGE, render), (MEDIA_OUT_TTS, speak), (MEDIA_DESCRIBE, describe)):
        assert host.backend_registry.register(name, backend.factory)

    caplog.set_level(logging.DEBUG)
    service = host.media_service
    image_ref = service.render('画图')
    audio_ref = service.speak('朗读')
    memory = tmp_path / 'memory'
    for ref, original, suffix in ((image_ref, image, '.png'), (audio_ref, audio, '.wav')):
        assert is_local_media_ref(ref) and ref.endswith(suffix)
        assert (memory / ref).resolve().is_relative_to(memory / 'media')
        assert (memory / ref).read_bytes() == original
        assert base64.b64encode(original).decode('ascii') not in caplog.text
    assert service.describe(image_ref) == '一张图片'
    assert describe.calls == [image]
    assert render.calls == ['画图']
    assert speak.calls == ['朗读']
    assert all(backend.constructed == 1 for backend in (render, speak, describe))
