from datetime import datetime
from types import SimpleNamespace

import pytest

from app import purify_v8 as v8
from app.hard_facts import HardFact
from app.profile_writer import ProfileDelta


UPSERT = dict(route='hard_fact', action='upsert', kind='日程约定', text='复诊')
INVALIDATE = dict(route='hard_fact', action='invalidate', fact_id='a')
PROFILE = dict(route='profile', section='Current_Context', action='add', entry='早睡')
EVENT = dict(route='episode', channel='event', fact=' 已搬家 ', category='fact', importance=3, ts='')
GLOSSARY = dict(EVENT, channel='glossary', fact='', term='盘点', aliases=[], definition='每天回顾待办')


def legacy(item):
    assert 'route' not in item
    if not 1 <= item['importance'] <= 5:
        raise ValueError('invalid importance')
    return dict(item, fact=item['fact'].strip())


def parse(items, ids=frozenset({'a'})):
    return v8.parse_batch(items, active_ids=ids, source_msg_ids=[12, 13], validate_episode=legacy)


def test_opt_in_for_both_backends(monkeypatch):
    config = SimpleNamespace(purify_backend=SimpleNamespace(kind='agy_cli'))
    assert not v8.v8_enabled(config)
    config.c7_enabled = True
    assert v8.v8_enabled(config)
    # 2026-12-22 用户拍板：API 通道与 agy 是等价的提纯后端，同样启用 v8 契约。
    config.purify_backend.kind = 'openai'
    assert v8.v8_enabled(config)
    # 未知后端仍然关闭。
    config.purify_backend.kind = 'unknown_backend'
    assert not v8.v8_enabled(config)
    del config.c7_enabled
    monkeypatch.setattr(v8, 'C7_ENABLED', True)
    config.purify_backend.kind = 'openai'
    assert v8.v8_enabled(config)
    config.purify_backend.kind = 'agy_cli'
    assert v8.v8_enabled(config)


def test_context_only_authorizes_visible_active_facts():
    def fact(fid, status='active'):
        return HardFact(fid, '日程约定', '复诊', status, 0, None, 0, 0, 0, (12,))

    now = datetime.fromisoformat('2026-12-18T09:10:11+08:00')
    rows = [fact('gone', 'invalidated'), fact('a'), fact('hidden')]
    context = v8.render_context(rows, now=now, limit=1)
    assert '2026-12-18T09:10:11+08:00 星期五' in context.text
    assert '1970-01-01T08:00:00+08:00' in context.text
    assert '复诊' in context.text and '"a"' in context.text
    assert 'gone' not in context.text and 'hidden' not in context.text
    assert context.active_ids == {'a'}
    assert parse([INVALIDATE], context.active_ids).hard_facts == [dict(action='invalidate', fact_id='a')]
    with pytest.raises(ValueError):
        parse([dict(INVALIDATE, fact_id='hidden')], context.active_ids)
    many = (fact(str(i)) for i in range(100))
    assert len(v8.render_context(many, now=now, limit=100).active_ids) == v8.ACTIVE_LIMIT


def test_mixed_batch_normalizes_without_mutating_model_output():
    update = dict(UPSERT, fact_id='a', target_time='1970-01-01T08:01:00+08:00',
                  valid_until='1970-01-01T00:02:00Z')
    profile = dict(PROFILE, action='update', previous='晚睡', entry=' 早睡 ')
    result = parse([update, profile, EVENT])
    assert result.counts == {'hard_fact': 1, 'profile': 1, 'episode': 1}
    assert result.hard_facts == [dict(action='upsert', fact_id='a', kind='日程约定', text='复诊',
                                      source_msg_ids=(12, 13), target_time=60, valid_until=120)]
    assert result.profiles == [ProfileDelta('Current_Context', 'update', '早睡', '晚睡')]
    assert result.episodes == [dict(channel='event', fact='已搬家', category='fact', importance=3, ts='')]
    assert EVENT['fact'] == ' 已搬家 ' and update['route'] == 'hard_fact'
    assert update['target_time'] == '1970-01-01T08:01:00+08:00'


def test_legacy_episode_rejection_aborts_batch():
    def reject(item):
        raise ValueError('assistant speech')

    with pytest.raises(ValueError, match='assistant speech'):
        v8.parse_batch([UPSERT, EVENT], active_ids=frozenset(), source_msg_ids=[12], validate_episode=reject)


def test_empty_new_and_glossary_batches():
    assert parse([]).counts == dict(hard_fact=0, profile=0, episode=0)
    new = parse([dict(UPSERT, valid_until=None)]).hard_facts[0]
    assert new['fact_id'] is new['valid_until'] is new['target_time'] is None
    assert parse([GLOSSARY]).episodes == [legacy({k: v for k, v in GLOSSARY.items() if k != 'route'})]
    assert parse([PROFILE, PROFILE]).profiles == [ProfileDelta('Current_Context', 'add', '早睡')]


@pytest.mark.parametrize('bad', [
    None, {}, dict(EVENT, route='other'), dict(EVENT, channel='profile'), dict(EVENT, importance=9),
    dict(EVENT, term='盘点'), dict(GLOSSARY, fact_id='a'), dict(EVENT, action='upsert'),
    dict(UPSERT, channel='glossary'), dict(UPSERT, source_msg_ids=[99]), dict(UPSERT, kind='event'),
    dict(UPSERT, text=' '), dict(UPSERT, action='remove'), dict(UPSERT, fact_id='unknown'),
    dict(UPSERT, target_time=123), dict(UPSERT, target_time='2026-12-18T10:00:00'),
    dict(UPSERT, valid_until='明天'), dict(INVALIDATE, fact_id=None), dict(INVALIDATE, text='新内容'),
    dict(PROFILE, section='Soul'), dict(PROFILE, action='replace'), dict(PROFILE, action='update'),
    dict(PROFILE, entry='[Current_Context]\n- 全文'), dict(PROFILE, kind='短期状态'),
])
def test_one_bad_item_rejects_whole_batch(bad):
    with pytest.raises(ValueError):
        parse([EVENT, bad])


@pytest.mark.parametrize('items', [
    {'facts': []}, [PROFILE, dict(PROFILE, action='remove')],
    [INVALIDATE, dict(UPSERT, fact_id='a')],
])
def test_reject_wrapped_or_conflicting_batches(items):
    with pytest.raises(ValueError):
        parse(items)


def test_hard_fact_upsert_and_glossary_coexist_in_one_batch():
    upsert = dict(UPSERT, fact_id='a')
    glossary = dict(GLOSSARY)
    result = parse([upsert, glossary])
    assert result.counts == {'hard_fact': 1, 'profile': 0, 'episode': 1}
    assert result.hard_facts == [dict(action='upsert', fact_id='a', kind='日程约定', text='复诊',
                                      source_msg_ids=(12, 13), target_time=None, valid_until=None)]
    assert result.episodes == [legacy({k: v for k, v in GLOSSARY.items() if k != 'route'})]
    assert upsert['route'] == 'hard_fact' and glossary['route'] == 'episode'
    assert upsert == dict(UPSERT, fact_id='a') and 'source_msg_ids' not in upsert
    assert glossary == dict(GLOSSARY)
    assert glossary['fact'] == '' and glossary['aliases'] == []
