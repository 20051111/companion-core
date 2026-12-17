"""C6b：C4' 成品包裹只透传场景标记，不解释或记录其内容。"""

import logging
from unittest.mock import Mock

import pytest

from app.capabilities import MEDIA_OUT_IMAGE, MEDIA_OUT_TTS
from app.media import MediaLibrary
from app.mod_host import OutboundMessage
from tests.test_c4_host_media import make_host  # noqa: F401
from tests.test_c4_media_service import _png


SCENE = '  未知场景 / <opaque>\n'


def _poll(monkeypatch, host, *groups):
    hook = Mock(return_value=groups)
    monkeypatch.setattr(host, 'call_hook', hook)
    validate = Mock(wraps=host.media_service.validate_outbound)
    monkeypatch.setattr(host.media_service, 'validate_outbound', validate)
    result = host.collect_outbound()
    hook.assert_called_once_with('poll_outbound')
    return result, validate


@pytest.mark.parametrize('media', [False, True])
def test_text_scene_and_legacy_arguments_without_media_io(make_host, tmp_path, monkeypatch, caplog, media):
    class Empty(tuple):
        def __bool__(self):
            raise AssertionError('must not consult tuple subclass truthiness')

    host = make_host(media=media)
    legacy = OutboundMessage('旧文本')
    plain = OutboundMessage('纯文字', scene=SCENE)
    wrapped = OutboundMessage('空附件', Empty(), SCENE)
    result, validate = _poll(monkeypatch, host, (legacy, plain, wrapped))
    old, text, normalized = result
    assert old is legacy and old.scene == '' and old.media == ()
    assert text is plain and text.scene == SCENE and text.media == ()
    assert normalized is not wrapped
    assert normalized.text == '空附件' and normalized.scene == SCENE
    assert type(normalized.media) is tuple and normalized.media == ()
    validate.assert_not_called()
    assert not (tmp_path / 'memory').exists()
    assert not caplog.records


def test_valid_media_rebuild_preserves_scene_and_positional_media(make_host, monkeypatch, caplog):
    host = make_host()
    draw = Mock(return_value=_png())
    assert host.backend_registry.register(MEDIA_OUT_IMAGE, lambda: draw)
    refs = (host.media_service.render('画图'),)
    legacy = OutboundMessage('旧图文', refs)
    marked = OutboundMessage('图文', refs, SCENE)
    assert legacy.media == refs and legacy.scene == ''
    result, validate = _poll(monkeypatch, host, (legacy, marked))
    assert result == (legacy, marked)
    assert result[1] is not marked and result[1].scene == SCENE
    assert validate.call_count == 2
    draw.assert_called_once_with('画图')
    assert not caplog.records


@pytest.mark.parametrize('case', ['none', 'bytes', 'str_subclass', 'descriptor'])
def test_invalid_scene_rejects_group_before_media_io(make_host, monkeypatch, caplog, case):
    host = make_host()
    secret = 'sk-' + 'private' * 5
    getter = Mock(return_value=secret)

    class Shadow(OutboundMessage):
        scene = property(getter)

    class Marker(str):
        pass

    if case == 'descriptor':
        bad = object.__new__(Shadow)
        OutboundMessage.text.__set__(bad, secret)
        OutboundMessage.media.__set__(bad, ())
        OutboundMessage.scene.__set__(bad, secret)
    else:
        scene = {'none': None, 'bytes': secret.encode(), 'str_subclass': Marker(secret)}[case]
        bad = OutboundMessage(secret, scene=scene)

    first = OutboundMessage('组内前缀', (secret,), SCENE)
    other = (OutboundMessage('另一组', scene=SCENE),)
    caplog.clear()
    result, validate = _poll(monkeypatch, host, (first, bad), other)
    assert result == other
    getter.assert_not_called()
    validate.assert_not_called()
    warning, = caplog.records
    assert warning.levelno == logging.WARNING and warning.exc_info is None
    assert warning.getMessage() == 'mod_host: poll_outbound must return a tuple of OutboundMessage'
    assert secret not in caplog.text and SCENE not in caplog.text


def test_disabled_host_polls_nothing_with_zero_io(make_host, tmp_path, monkeypatch, caplog):
    """关闭态：宿主停用时出站轮询零 hook 调用、零媒体校验、零媒体库构造、零日志。"""
    host = make_host(enabled=False)
    init = Mock(side_effect=AssertionError('unexpected media library construction'))
    monkeypatch.setattr(MediaLibrary, '__init__', init)
    hook = Mock(side_effect=AssertionError('disabled host must not poll mods'))
    monkeypatch.setattr(host, 'call_hook', hook)
    validate = Mock(side_effect=AssertionError('disabled host must not validate media'))
    monkeypatch.setattr(host.media_service, 'validate_outbound', validate)
    caplog.clear()
    caplog.set_level(logging.DEBUG)
    assert host.collect_outbound() == ()
    hook.assert_not_called()
    validate.assert_not_called()
    init.assert_not_called()
    assert not (tmp_path / 'memory').exists()
    assert not caplog.records


@pytest.mark.parametrize('scene', [MEDIA_OUT_IMAGE, MEDIA_OUT_TTS, '  语音 / 图片 <opaque>\n'])
def test_scene_is_opaque_and_never_triggers_media_io(make_host, tmp_path, monkeypatch, caplog, scene):
    """scene 只透传不解释：即使内容与媒体端口同名，也不查后端表、不构造后端、不做媒体校验。"""
    host = make_host()
    factory = Mock(side_effect=AssertionError('scene must never construct a backend'))
    assert host.backend_registry.register(MEDIA_OUT_IMAGE, factory)
    lookup = Mock(side_effect=AssertionError('scene must never reach the backend registry'))
    monkeypatch.setattr(host.backend_registry, 'get', lookup)
    message = OutboundMessage('纯文字', scene=scene)
    caplog.clear()
    result, validate = _poll(monkeypatch, host, (message,))
    assert result == (message,) and result[0] is message
    assert type(result[0].scene) is str and result[0].scene == scene
    assert result[0].media == ()
    validate.assert_not_called()
    lookup.assert_not_called()
    factory.assert_not_called()
    assert not (tmp_path / 'memory').exists()
    assert not caplog.records


def test_rejected_scene_group_is_isolated_and_host_stays_usable(make_host, monkeypatch, caplog):
    """失败隔离：非法 scene 组只落 1 条脱敏 WARNING，其余组原样返回，宿主下一轮仍可用。"""
    host = make_host()
    secret = 'sk-' + 'private' * 5
    bad = (OutboundMessage('同组正文', scene=secret.encode()),)
    good = (OutboundMessage('保留', scene=SCENE),)
    hook = Mock(side_effect=[(bad, good), (good,)])
    monkeypatch.setattr(host, 'call_hook', hook)
    validate = Mock(wraps=host.media_service.validate_outbound)
    monkeypatch.setattr(host.media_service, 'validate_outbound', validate)
    caplog.clear()
    collected = host.collect_outbound()
    assert collected == good and collected[0] is good[0]
    warning, = caplog.records
    assert warning.levelno == logging.WARNING
    assert warning.exc_info is None and warning.stack_info is None
    assert warning.getMessage() == 'mod_host: poll_outbound must return a tuple of OutboundMessage'
    for marker in (secret, SCENE, '同组正文'):
        assert marker not in caplog.text
    validate.assert_not_called()

    caplog.clear()
    assert host.collect_outbound() == good
    assert hook.call_count == 2
    assert not caplog.records
    validate.assert_not_called()


def test_media_rejection_never_logs_scene(make_host, tmp_path, monkeypatch, caplog):
    """媒体校验失败同样只落 1 条脱敏 WARNING，scene 与引用都不入日志，且不构造媒体库。"""
    host = make_host()
    init = Mock(side_effect=AssertionError('unexpected media library construction'))
    monkeypatch.setattr(MediaLibrary, '__init__', init)
    secret = 'sk-' + 'private' * 5
    path = 'media/../private-outbound.png'
    bad = (OutboundMessage('图文', (path,), secret),)
    good = (OutboundMessage('保留', scene=SCENE),)
    hook = Mock(return_value=(bad, good))
    monkeypatch.setattr(host, 'call_hook', hook)
    caplog.clear()
    collected = host.collect_outbound()
    assert collected == good and collected[0] is good[0]
    warning, = caplog.records
    assert warning.levelno == logging.WARNING
    assert warning.exc_info is None and warning.stack_info is None
    assert warning.getMessage() == 'mod_host: invalid outbound media rejected'
    for marker in (secret, SCENE, path, '图文'):
        assert marker not in caplog.text
    init.assert_not_called()
    assert not (tmp_path / 'memory').exists()


def test_scene_never_leaks_through_envelope_repr(make_host):
    """scene 不进任何渲染：repr/str 都不得暴露该标记，字段本身仍原样可读。"""
    host = make_host()
    marker = 'scene-marker-' + 'z9'
    message = OutboundMessage('正文', (), marker)
    assert message.scene == marker and type(message.scene) is str
    assert marker not in repr(message)
    assert marker not in str(message)
    assert '正文' in repr(message)
