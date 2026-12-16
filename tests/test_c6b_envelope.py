"""C6b：C4' 成品包裹只透传场景标记，不解释或记录其内容。"""

import logging
from unittest.mock import Mock

import pytest

from app.capabilities import MEDIA_OUT_IMAGE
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
