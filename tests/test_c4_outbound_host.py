"""C4'：宿主只转交已校验的媒体引用，不再生成、导入或快照原件。"""

import base64
import json
import logging
import sys
from collections import namedtuple
from dataclasses import replace
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from app.capabilities import MEDIA_OUT_IMAGE, MEDIA_OUT_TTS
from app.media import MediaLibrary
from app.mod_host import ModHost, OutboundMessage
from app.rawlog import RawLog
from app.session import TurnCoordinator
from app.snapshot import SnapshotConfig, SnapshotService
from app.store import Store
from tests.test_c4_host_media import local_mods, make_host  # noqa: F401
from tests.test_c4_media_service import _fake_av, _png, _wav  # noqa: F401


@pytest.fixture
def generated(make_host):
    return _generate(make_host())


def _generate(host):
    draw = Mock(return_value=_png())
    voice = Mock(return_value=_wav())
    assert host.backend_registry.register(MEDIA_OUT_IMAGE, lambda: draw)
    assert host.backend_registry.register(MEDIA_OUT_TTS, lambda: voice)
    image = host.media_service.render('画图')
    audio = host.media_service.speak('朗读')
    return host, image, audio, draw, voice


def _poll(monkeypatch, host, *groups):
    hook = Mock(return_value=groups)
    monkeypatch.setattr(host, 'call_hook', hook)
    return hook


def test_poll_preserves_order_and_reuses_originals(local_mods, make_host, tmp_path, monkeypatch, caplog):
    local_mods('sender', 'def poll_outbound(): return messages\n')
    host, image, audio, draw, voice = _generate(make_host())
    messages = (OutboundMessage('  开头\n'), OutboundMessage('图文', (audio, image)), OutboundMessage('结尾'))
    assert 'sender' in host.mods()
    sys.modules['mods.sender'].messages = messages
    root = tmp_path / 'memory'
    index = root / 'media/index.jsonl'
    before = index.read_bytes()
    assert len(before.splitlines()) == 2
    forbidden = Mock(side_effect=AssertionError('unexpected second import'))
    monkeypatch.setattr(MediaLibrary, 'import_bytes', forbidden)
    caplog.clear()
    caplog.set_level(logging.DEBUG)
    assert host.collect_outbound() == messages
    assert host.collect_outbound() == messages
    draw.assert_called_once_with('画图')
    voice.assert_called_once_with('朗读')
    forbidden.assert_not_called()
    assert index.read_bytes() == before
    assert (root / image).read_bytes() == _png()
    assert (root / audio).read_bytes() == _wav()
    assert not caplog.records


@pytest.mark.parametrize('case', [
    'legacy', 'traversal', 'absolute', 'url', 'data_uri', 'base64', 'bytes', 'list',
    'missing', 'corrupt', 'wrong_hash', 'unsupported', 'too_many', 'image_limit', 'audio_limit',
])
def test_bad_media_rejects_entire_poll_group_only(case, generated, tmp_path, monkeypatch, caplog):
    host, image, audio, draw, voice = generated
    memory = tmp_path / 'memory'
    path = memory / image
    secret = 'sk-' + 'private' * 5
    encoded = base64.b64encode(_png()).decode('ascii')
    bad = {
        'legacy': ('image.png',),
        'traversal': ('media/../' + image,),
        'absolute': (str(path),),
        'url': ('https://invalid.example/file?' + 'rkey=' + secret,),
        'data_uri': ('data:image/png;base64,' + encoded,),
        'base64': (encoded,),
        'bytes': (_png(),),
        'list': [image],
        'too_many': (image,) * (host._config.media.max_items + 1),
    }.get(case, (image,))
    if case == 'missing':
        path.unlink()
    elif case == 'corrupt':
        path.write_bytes(b'broken')
    elif case in ('wrong_hash', 'unsupported'):
        target = path.with_name('0' * 64 + '.png') if case == 'wrong_hash' else path.with_suffix('.mp4')
        target.write_bytes(_png())
        bad = (target.relative_to(memory).as_posix(),)
    elif case in ('image_limit', 'audio_limit'):
        # Already imported under the original limits; enforce the current host's limits at poll time.
        limits = {'max_image_pixels': 1} if case == 'image_limit' else {'max_audio_bytes': 1024}
        cfg = host._config
        host = ModHost(tmp_path, replace(cfg, media=replace(cfg.media, **limits)))
        assert host.backend_registry.register(MEDIA_OUT_IMAGE, lambda: draw)
        assert host.backend_registry.register(MEDIA_OUT_TTS, lambda: voice)
        bad = (image,) if case == 'image_limit' else (audio,)

    invalid = (OutboundMessage('first'), OutboundMessage('second', bad))
    other = (OutboundMessage('另一组'),)
    _poll(monkeypatch, host, invalid, other)
    caplog.clear()
    assert host.collect_outbound() == other
    warning, = caplog.records
    assert warning.levelno == logging.WARNING
    assert warning.exc_info is None
    for marker in (secret, encoded, 'rkey', 'base64', 'invalid.example', str(tmp_path), image, audio):
        assert marker not in caplog.text
    draw.assert_called_once_with('画图')
    voice.assert_called_once_with('朗读')


@pytest.mark.parametrize('registered', [MEDIA_OUT_IMAGE, MEDIA_OUT_TTS])
def test_valid_file_needs_matching_output_backend(registered, generated, make_host, monkeypatch, caplog):
    _, image, audio, _, _ = generated
    host = make_host()
    factory = Mock(side_effect=AssertionError('poll must not instantiate a backend'))
    assert host.backend_registry.register(registered, factory)
    good, bad = (image, audio) if registered == MEDIA_OUT_IMAGE else (audio, image)
    accepted = (OutboundMessage('支持', (good,)),)
    _poll(monkeypatch, host, (OutboundMessage('不支持', (bad,)),), accepted)
    caplog.clear()
    assert host.collect_outbound() == accepted
    warning, = caplog.records
    assert warning.levelno == logging.WARNING
    assert bad not in caplog.text
    factory.assert_not_called()


@pytest.mark.parametrize('enabled,media', [(False, True), (True, False)])
def test_disabled_host_or_media_never_reads_existing_ref(
    enabled, media, generated, make_host, monkeypatch,
):
    _, image, _, _, _ = generated
    host = make_host(enabled=enabled, media=media)
    factory = Mock()
    assert host.backend_registry.register(MEDIA_OUT_IMAGE, factory)
    init = Mock(side_effect=AssertionError('unexpected library construction'))
    monkeypatch.setattr(MediaLibrary, '__init__', init)
    hook = _poll(monkeypatch, host, (OutboundMessage('附件', (image,)),))
    assert host.collect_outbound() == ()
    if not enabled:
        hook.assert_not_called()
    init.assert_not_called()
    factory.assert_not_called()


@pytest.mark.parametrize('enabled,media,backend', [
    (False, True, True), (True, False, True), (True, True, False), (True, True, True),
])
def test_text_poll_is_lazy_and_byte_exact(enabled, media, backend, make_host, tmp_path, monkeypatch, caplog):
    init = Mock(side_effect=AssertionError('unexpected library construction'))
    monkeypatch.setattr(MediaLibrary, '__init__', init)
    host = make_host(enabled=enabled, media=media)
    factory = Mock()
    if backend:
        assert host.backend_registry.register(MEDIA_OUT_IMAGE, factory)
    messages = (OutboundMessage('  原文\r\n🙂\t'), OutboundMessage('|||'))
    hook = _poll(monkeypatch, host, messages)
    caplog.clear()
    caplog.set_level(logging.DEBUG)
    assert host.collect_outbound() == (messages if enabled else ())
    if enabled:
        hook.assert_called_once_with('poll_outbound')
    else:
        hook.assert_not_called()
    init.assert_not_called()
    factory.assert_not_called()
    assert not (tmp_path / 'memory').exists()
    assert not caplog.records


_MessagePair = namedtuple('_MessagePair', 'first second')


class _DerivedMessage(OutboundMessage):
    pass


def _outbound_session(host):
    """Exercise the real outbound helpers with a side-effect-free core double.

    Text-only polls must never need media or config IO. The echoing commit makes the
    persisted/dispatched value observable while ``submit`` remains a hard-failure sentinel.
    """
    session = TurnCoordinator.__new__(TurnCoordinator)
    session._host = host
    session._core = SimpleNamespace(
        commit=Mock(side_effect=lambda _ctx, text, **_kwargs: text),
    )
    session._log_lock = Lock()
    session._on_reply = Mock()
    session._on_outbound_media = Mock()
    session.submit = Mock(side_effect=AssertionError('outbound text must not become user input'))
    return session


def _assert_text_outbound(session, *texts):
    session.submit.assert_not_called()
    assert session._core.commit.call_args_list == [call(None, text) for text in texts]
    assert session._on_reply.call_args_list == [call(text) for text in texts]
    session._on_outbound_media.assert_not_called()


@pytest.mark.parametrize('media', [False, True], ids=['media-disabled', 'no-backend'])
@pytest.mark.parametrize('subclass', ['group', 'message'])
def test_text_subclasses_pass_through_without_media_io(
    media, subclass, make_host, tmp_path, monkeypatch, caplog,
):
    init = Mock(side_effect=AssertionError('unexpected library construction'))
    monkeypatch.setattr(MediaLibrary, '__init__', init)
    host = make_host(enabled=True, media=media)
    factory = Mock()
    if not media:
        assert host.backend_registry.register(MEDIA_OUT_IMAGE, factory)
    lookup = Mock(wraps=host.backend_registry.get)
    monkeypatch.setattr(host.backend_registry, 'get', lookup)
    first, second = '  原文\r\n🙂\t', '||| 尾声  '
    if subclass == 'group':
        messages = _MessagePair(OutboundMessage(first), OutboundMessage(second))
    else:
        messages = (OutboundMessage(first), _DerivedMessage(second))
    _poll(monkeypatch, host, messages)
    session = _outbound_session(host)
    opened = Mock(side_effect=AssertionError('unexpected file access'))
    caplog.clear()
    caplog.set_level(logging.DEBUG)
    with monkeypatch.context() as guard:
        guard.setattr('builtins.open', opened)
        guard.setattr('io.open', opened)
        collected = host.collect_outbound()
        TurnCoordinator._poll_outbound(session, Event())
    assert collected == messages
    assert collected[0] is messages[0] and collected[1] is messages[1]
    _assert_text_outbound(session, first, second)
    assert not caplog.records
    init.assert_not_called()
    lookup.assert_not_called()
    factory.assert_not_called()
    opened.assert_not_called()
    assert not (tmp_path / 'memory').exists()


@pytest.mark.parametrize('iterator', ['switch', 'raises'])
@pytest.mark.parametrize('invalid', [False, True], ids=['real-text', 'real-invalid-media'])
def test_poll_uses_only_underlying_group_items(iterator, invalid, make_host, monkeypatch, caplog):
    host = make_host()
    path = 'media/../private-outbound.png'
    attachment = OutboundMessage('私密附件', (path,))
    disguise = (OutboundMessage('伪装文本'),)
    if iterator == 'switch':
        iterate = Mock(side_effect=[iter(disguise), iter(disguise), iter((attachment,))])
    else:
        iterate = Mock(side_effect=RuntimeError('unexpected-group-iteration'))
    group_type = type('MisleadingGroup', (tuple,), {'__iter__': iterate})
    first = OutboundMessage('  真实原文\r\n🙂\t')
    second = attachment if invalid else OutboundMessage('真实尾声')
    later = OutboundMessage('后续合法组')
    _poll(monkeypatch, host, group_type((first, second)), (later,))
    caplog.clear()
    caplog.set_level(logging.DEBUG)
    collected = host.collect_outbound()
    iterate.assert_not_called()
    assert collected[-1] is later
    if invalid:
        assert collected == (later,)
        warning, = caplog.records
        assert warning.levelno == logging.WARNING
        assert warning.exc_info is None
        for marker in (path, first.text, attachment.text, 'unexpected-group-iteration'):
            assert marker not in caplog.text
    else:
        assert collected == (first, second, later)
        assert collected[0] is first and collected[1] is second
        assert not caplog.records


@pytest.mark.parametrize('route', ['host', 'session'])
@pytest.mark.parametrize('case', [
    'switch', 'raises', 'text-property', 'media-property', 'mock-group', 'mock-media', 'mock-message',
])
def test_dynamic_or_spoofed_envelope_rejects_only_its_group(route, case, make_host, monkeypatch, caplog):
    host = make_host()
    secret = 'sk-' + 'private' * 5
    path = 'https://invalid.example/file?' + 'rkey=' + secret
    first = OutboundMessage('同组私密文本')
    later = OutboundMessage('  后续合法组\r\n🙂\t')
    text = '私密消息' + secret

    if case in ('switch', 'raises'):
        reads = 0

        class DynamicMessage(OutboundMessage):
            def __getattribute__(self, name):
                nonlocal reads
                if name == 'media':
                    if case == 'raises':
                        raise RuntimeError(path)
                    reads += 1
                    return () if reads <= 4 else (path,)
                return super().__getattribute__(name)

        second = DynamicMessage(text)
    elif case in ('text-property', 'media-property'):
        class ShadowMessage(OutboundMessage):
            pass

        # Install after construction so the frozen dataclass can initialize its slots.
        second = ShadowMessage(text)
        if case == 'text-property':
            ShadowMessage.text = property(lambda self: text)
        else:
            ShadowMessage.media = property(lambda self: ())
    elif case == 'mock-media':
        second = OutboundMessage(text, Mock(spec=tuple, name=secret))
    elif case == 'mock-message':
        second = Mock(spec=OutboundMessage, text=text, media=())
    else:
        second = OutboundMessage(text)

    invalid = (first, second)
    if case == 'mock-group':
        invalid = Mock(spec=tuple, name=secret, __iter__=Mock(return_value=iter(invalid)))
    hook = _poll(monkeypatch, host, invalid, (later,))
    caplog.clear()
    caplog.set_level(logging.DEBUG)
    if route == 'host':
        collected, = host.collect_outbound()
        assert collected is later and collected.media == ()
    else:
        session = _outbound_session(host)
        TurnCoordinator._poll_outbound(session, Event())
        _assert_text_outbound(session, later.text)
    hook.assert_called_once_with('poll_outbound')
    warning, = caplog.records
    assert warning.levelno == logging.WARNING
    assert warning.exc_info is None and warning.stack_info is None
    for marker in (secret, 'invalid.example', 'rkey', first.text, '私密消息', 'Traceback'):
        assert marker not in caplog.text


@pytest.mark.parametrize('subclass', ['group', 'message', 'media'])
def test_nonempty_media_rejects_subclass_envelopes(subclass, generated, monkeypatch, caplog):
    host, image, audio, _, _ = generated
    first = OutboundMessage('同组消息')
    refs = _MessagePair(image, audio) if subclass == 'media' else (image, audio)
    message_type = _DerivedMessage if subclass == 'message' else OutboundMessage
    second = message_type('附件', refs)
    invalid = _MessagePair(first, second) if subclass == 'group' else (first, second)
    other = (OutboundMessage('另一组'),)
    _poll(monkeypatch, host, invalid, other)
    caplog.clear()
    assert host.collect_outbound() == other
    warning, = caplog.records
    assert warning.levelno == logging.WARNING
    assert image not in caplog.text and audio not in caplog.text


@pytest.mark.parametrize('method,result', [
    ('__bool__', False), ('__bool__', None), ('__len__', 0), ('__len__', None),
], ids=['bool-false', 'bool-raises', 'len-zero', 'len-raises'])
def test_nonempty_media_subclass_cannot_hide_refs(method, result, make_host, monkeypatch, caplog):
    host = make_host()
    validate = Mock()
    monkeypatch.setattr(host.media_service, 'validate_outbound', validate)
    sentinel = 'unexpected-media-truth-check'
    truth = Mock(side_effect=RuntimeError(sentinel)) if result is None else Mock(return_value=result)
    refs_type = type('MisleadingRefs', (tuple,), {method: truth})
    path = 'media/../private-outbound.png'
    invalid = (OutboundMessage('同组消息'), OutboundMessage('附件', refs_type((path,))))
    other = (OutboundMessage('另一组'),)
    _poll(monkeypatch, host, invalid, other)
    caplog.clear()
    assert host.collect_outbound() == other
    warning, = caplog.records
    assert warning.levelno == logging.WARNING
    assert warning.exc_info is None
    assert path not in caplog.text and sentinel not in caplog.text
    truth.assert_not_called()
    validate.assert_not_called()


@pytest.mark.parametrize('method', ['__bool__', '__len__'])
def test_empty_media_subclass_passes_as_text_without_truth_check(method, make_host, monkeypatch, caplog):
    host = make_host()
    validate = Mock()
    monkeypatch.setattr(host.media_service, 'validate_outbound', validate)
    truth = Mock(side_effect=RuntimeError('unexpected-media-truth-check'))
    refs_type = type('EmptyRefs', (tuple,), {method: truth})
    text = '  纯文本\r\n🙂\t'
    refs = refs_type()
    message = OutboundMessage(text, refs)
    later = OutboundMessage('后续合法消息')
    _poll(monkeypatch, host, (message,), (later,))
    collected, following = host.collect_outbound()
    assert collected is not message
    assert type(collected.media) is tuple and collected.media == ()
    assert collected.text.encode('utf-8') == text.encode('utf-8')
    assert following is later
    session = _outbound_session(host)
    TurnCoordinator._poll_outbound(session, Event())
    _assert_text_outbound(session, text, later.text)
    assert message.media is refs and message.text == text
    assert not caplog.records
    truth.assert_not_called()
    validate.assert_not_called()


@pytest.mark.parametrize('media', [False, True], ids=['media-disabled', 'no-backend'])
def test_mixed_text_poll_rejects_empty_only_in_session(media, make_host, tmp_path, monkeypatch, caplog):
    init = Mock(side_effect=AssertionError('unexpected library construction'))
    monkeypatch.setattr(MediaLibrary, '__init__', init)
    host = make_host(enabled=True, media=media)
    factory = Mock()
    if not media:
        assert host.backend_registry.register(MEDIA_OUT_IMAGE, factory)
    lookup = Mock(wraps=host.backend_registry.get)
    monkeypatch.setattr(host.backend_registry, 'get', lookup)
    text = '  有效原文\r\n🙂\t'
    messages = (OutboundMessage(text), OutboundMessage(''))
    _poll(monkeypatch, host, messages)
    caplog.clear()
    caplog.set_level(logging.DEBUG)
    assert host.collect_outbound() == messages
    assert not caplog.records

    session = _outbound_session(host)
    TurnCoordinator._poll_outbound(session, Event())
    _assert_text_outbound(session, text)
    assert caplog.record_tuples == [('app.session', logging.WARNING, 'Outbound message rejected')]
    init.assert_not_called()
    lookup.assert_not_called()
    factory.assert_not_called()
    assert not (tmp_path / 'memory').exists()


@pytest.mark.parametrize('route', ['host', 'session'])
@pytest.mark.parametrize('case', ['__bool__', '__len__', 'non-str'])
def test_bad_text_before_valid_media_rejects_only_its_group(route, case, generated, monkeypatch, caplog):
    host, image, _, _, _ = generated
    validate = Mock(wraps=host.media_service.validate_outbound)
    monkeypatch.setattr(host.media_service, 'validate_outbound', validate)
    secret = 'sk-' + 'private' * 5
    truth = Mock(side_effect=RuntimeError(secret))
    if case == 'non-str':
        text = secret.encode('ascii')
    else:
        bad_text = type('BadText', (str,), {case: truth})
        text = bad_text('私密正文' + secret)
    attachment = OutboundMessage('同组私密附件', (image,))
    later = OutboundMessage('  后续合法组\r\n🙂\t')
    hook = _poll(monkeypatch, host, (OutboundMessage(text), attachment), (later,))
    caplog.clear()
    caplog.set_level(logging.DEBUG)
    if route == 'host':
        collected, = host.collect_outbound()
        assert collected is later
    else:
        session = _outbound_session(host)
        TurnCoordinator._poll_outbound(session, Event())
        _assert_text_outbound(session, later.text)
    hook.assert_called_once_with('poll_outbound')
    truth.assert_not_called()
    validate.assert_not_called()
    warning, = caplog.records
    assert warning.name == 'app.mod_host' and warning.levelno == logging.WARNING
    assert warning.exc_info is None and warning.stack_info is None
    for marker in (secret, '私密正文', attachment.text, image, '后续合法组', 'Traceback'):
        assert marker not in caplog.text


@pytest.mark.parametrize('text', ['', None, 42])
def test_invalid_text_with_valid_media_rejects_whole_group(text, generated, monkeypatch, caplog):
    host, image, _, _, _ = generated
    invalid = (OutboundMessage('同组消息'), OutboundMessage(text, (image,)))
    other = (OutboundMessage('另一组'),)
    _poll(monkeypatch, host, invalid, other)
    caplog.clear()
    assert host.collect_outbound() == other
    warning, = caplog.records
    assert warning.levelno == logging.WARNING


def test_snapshot_links_outbound_refs_without_copying_payloads(generated, tmp_path, monkeypatch):
    host, image, audio, _, _ = generated
    message = OutboundMessage('附件', (image, audio))
    _poll(monkeypatch, host, (message,))
    collected, = host.collect_outbound()
    memory = tmp_path / 'memory'
    for name in ('SOUL.md', 'USER.md'):
        (memory / name).write_text('fixture', encoding='utf-8')
    RawLog(memory / 'raw_logs.jsonl').append('assistant', collected.text, list(collected.media))
    with Store(tmp_path / 'data/episodic.db', categories=('fact', 'lesson')):
        service = SnapshotService(tmp_path, config=SnapshotConfig('https://example.invalid/test.git', 'main'),
                                  subprocess_runner=Mock(return_value=Mock(returncode=0, stdout='', stderr='')))
        assert 'dry-run 完成' in service.run_sync(dry=True)
    snapshot, = (tmp_path / 'data/snapshot-repo/snapshots').iterdir()
    manifest = json.loads((snapshot / 'manifest.json').read_text(encoding='utf-8'))
    assert manifest['media']['includes_original'] is False
    items = json.loads((snapshot / 'media-manifest.json').read_text(encoding='utf-8'))
    linked = {item['path'] for item in items if item['references']}
    assert linked == {'memory/' + image, 'memory/' + audio}
    for path in snapshot.rglob('*'):
        if path.is_file():
            data = path.read_bytes()
            for payload in (_png(), _wav()):
                assert payload not in data
                assert base64.b64encode(payload) not in data
