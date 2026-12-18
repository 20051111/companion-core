from dataclasses import asdict
from pathlib import Path

import pytest
import yaml

from mods.routine_keeper.params import DEFAULTS, load_params
from mods.routine_keeper.state import PendingClarification, ReminderStore


DAY = '2026-12-14'


def test_declaration_and_params(tmp_path):
    example = Path(__file__).parents[2] / 'config/mods/routine_keeper.example.yaml'
    declaration = yaml.safe_load(example.read_text(encoding='utf-8'))
    assert declaration['module'] == 'mods.routine_keeper'
    assert declaration['enabled'] is False
    assert declaration['network'] is False
    assert not declaration.get('requires')
    directory = tmp_path / 'routine_keeper'
    assert load_params(directory) == DEFAULTS
    path = directory / 'params.yaml'
    assert yaml.safe_load(path.read_text(encoding='utf-8')) == asdict(DEFAULTS)
    assert not (directory / 'reminders.yaml').exists()
    path.write_text('tick_seconds: 5\nignore_threshold: true\nclarification_minutes: -1\nextra: 1\n',
                    encoding='utf-8')
    params = load_params(directory)
    assert params.tick_seconds == 5
    assert params.ignore_threshold == DEFAULTS.ignore_threshold == 3
    assert params.clarification_minutes == DEFAULTS.clarification_minutes


@pytest.mark.parametrize('content', ['bad: [', '[]'])
def test_bad_params_preserved(tmp_path, content, caplog):
    path = tmp_path / 'params.yaml'
    path.write_text(content, encoding='utf-8')
    assert load_params(tmp_path) == DEFAULTS
    assert path.read_text(encoding='utf-8') == content
    assert 'params.yaml' in caplog.text


def test_once_lifecycle(tmp_path):
    store = ReminderStore(tmp_path)
    assert store.list() == ()
    item = store.add(text='关火', date=DAY, time='18:03')
    assert item.active and not item.recurring
    store.update(item.id, time='18:05')
    store.pause(item.id)
    store = ReminderStore(tmp_path)
    paused = store.get(item.id)
    assert paused.paused and not paused.active and paused.time == '18:05'
    assert store.resume(item.id).active
    sent = store.mark_handled(item.id, DAY)
    assert sent.archived and not sent.active and sent.last_result == 'sent'
    store.reload()
    assert not store.list()
    assert store.list(include_archived=True) == (sent,)
    assert store.delete(item.id) == sent
    store.reload()
    assert store.get(item.id) is None
    new = store.add(text='抢票', date=DAY, time='19:30')
    assert new.id != item.id
    assert store.complete(new.id, DAY).archived
    with pytest.raises(KeyError):
        store.pause(item.id)


def test_weekly_history_and_cache(tmp_path):
    store = ReminderStore(tmp_path)
    item = store.add(text='运动', date=DAY, time='20:00', repeat='weekly',
                     weekdays=(2, 0, 2), keywords=('跑步', '练完', '跑步'))
    store.mark_handled(item.id, DAY)
    store.record_response(item.id, ignored=True)
    store = ReminderStore(tmp_path)
    saved = store.get(item.id)
    assert saved.active and saved.recurring and saved.last_handled == DAY
    assert saved.weekdays == (0, 2) and saved.keywords == ('跑步', '练完')
    assert saved.ignored_count == 1
    assert store.mark_handled(item.id, DAY) == saved
    store.mark_handled(item.id, '2026-12-16')
    assert store.record_response(item.id, ignored=True).ignored_count == 2
    done = store.complete(item.id, '2026-12-16')
    assert done.active and done.last_result == 'done' and done.ignored_count == 0
    assert store.mark_handled(item.id, '2026-12-16') == done
    changed = store.update(item.id, text='阅读', repeat='daily')
    assert changed.keywords == changed.weekdays == ()
    store.update(item.id, keywords=('读书',))
    store.reload()
    assert store.get(item.id).keywords == ('读书',)


def test_clarification_survives_restart_and_clears_on_delete(tmp_path):
    store = ReminderStore(tmp_path)
    item = store.add(text='背单词', date=DAY, time='08:00', repeat='workday')
    pending = PendingClarification('改一下提醒时间', '改到几点？', DAY + 'T07:15:00', item.id)
    store.set_pending(pending)
    store = ReminderStore(tmp_path)
    assert store.pending == pending
    store.delete(item.id)
    assert ReminderStore(tmp_path).pending is None
    store.set_pending(PendingClarification('提醒我喝水', '几点？', DAY + 'T08:00:00'))
    store.set_pending(None)
    assert ReminderStore(tmp_path).pending is None


@pytest.mark.parametrize('changes', [
    {'date': '2026-02-29'}, {'time': '24:00'}, {'time': '8:00'}, {'text': ' '},
    {'repeat': 'sometimes'}, {'repeat': 'weekly'}, {'repeat': 'weekly', 'weekdays': (7,)},
])
def test_invalid_edit_preserves_reminder(tmp_path, changes):
    store = ReminderStore(tmp_path)
    item = store.add(text='跑步', date=DAY, time='09:00', repeat='weekend')
    with pytest.raises(ValueError):
        store.update(item.id, **changes)
    assert store.get(item.id) == ReminderStore(tmp_path).get(item.id) == item


def test_invalid_reload_preserves_file_and_snapshot(tmp_path):
    store = ReminderStore(tmp_path)
    item = store.add(text='关火', date=DAY, time='17:00')
    store.path.write_text('reminders: [', encoding='utf-8')
    with pytest.raises(ValueError, match='reminders.yaml'):
        store.reload()
    assert store.get(item.id) == item
    assert store.path.read_text(encoding='utf-8') == 'reminders: ['
