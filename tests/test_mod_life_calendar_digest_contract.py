"""测试侧显式装配两个 Mod 的公开接口，不代表宿主已自动挂卡。"""
from datetime import date
from types import SimpleNamespace

import pytest

from mods import life_calendar, night_digest
from mods.life_calendar.digest_card import build_card
from mods.life_calendar.runtime import Runtime
from mods.night_digest import cards, digest


@pytest.fixture
def isolated_registry():
    previous = cards.registered_cards()
    cards.clear_digest_cards()
    try:
        yield
    finally:
        cards.clear_digest_cards()
        for card in previous:
            assert cards.register_digest_card(card.slot, card.prompt_fragment, card.schema)


def test_explicit_digest_registration_and_calendar_delivery(tmp_path, monkeypatch, isolated_registry):
    data_dir = tmp_path / 'modsdata' / 'life_calendar'
    data_dir.mkdir(parents=True)
    runtime = Runtime(data_dir, clock=lambda: date(2026, 3, 11))
    window = []
    monkeypatch.setattr(life_calendar, '_runtime', runtime)
    monkeypatch.setattr(life_calendar, '_view', SimpleNamespace(active_window=lambda: tuple(window)))

    assert life_calendar.bind_digest_card(night_digest.register_digest_card)
    (group,) = cards.group_cards()
    (registered,) = group
    declaration = build_card()
    assert registered.slot == 'life_calendar'
    joint = cards.build_task_card(group)['properties']['result']
    assert set(joint['required']) == {'impression', 'life_calendar'}
    assert joint['properties']['life_calendar'] == declaration['schema']

    def deliver(kind, text, *, day='', old=''):
        cursor = len(window)
        batch = (
            SimpleNamespace(msg_id=cursor + 1, role='user', text=text),
            SimpleNamespace(msg_id=cursor + 2, role='assistant', text='知道了。'),
        )
        window.extend(batch)
        _, prompt = digest.build_prompt(new=batch, cards=group)
        assert declaration['prompt_fragment'] in prompt
        assert all(row.text in prompt for row in batch)

        action = {'action': kind, 'name': '出差', 'source_msg_id': batch[0].msg_id,
                  'date': day, 'old_date': old, 'end_date': ''}
        slots = {'life_calendar': {'actions': [action]}}
        parsed = cards.parse_group_result({'result': {'impression': '', **slots}}, group)
        assert parsed is not None and not parsed.dropped
        assert parsed.slots == slots
        life_calendar.on_event('on_night_digest_done', {
            'trigger': 'sleep', 'at': 1_773_200_000.0 + cursor,
            'start_id': cursor, 'end_id': batch[-1].msg_id,
            'impression': parsed.impression, 'slots': parsed.slots, 'dropped': list(parsed.dropped),
        })

    deliver('add', '3月20日我要出差。', day='2026-03-20')
    assert [(e.name, e.date) for e in runtime.events()] == [('出差', date(2026, 3, 20))]
    deliver('reschedule', '3月20日的出差改到3月25日。', day='2026-03-25', old='2026-03-20')
    assert [(e.name, e.date) for e in runtime.events()] == [('出差', date(2026, 3, 25))]
    deliver('cancel', '3月25日的出差取消了。', old='2026-03-25')
    assert runtime.events() == ()
