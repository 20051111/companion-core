import json

import pytest

from mods.mind_spark.state import Note, OpenLoop, SparkState, SparkStore


def test_first_load_and_explicit_save(tmp_path):
    directory = tmp_path / 'mind_spark'
    store = SparkStore(directory)
    assert store.load(100) == SparkState()
    assert not directory.exists()
    store.save(SparkState(), 100)
    assert {p.name for p in directory.iterdir()} == {'state.json', 'open_loops.json', 'notes.json'}
    assert store.load(101) == SparkState()


def test_restart_timeout_is_not_a_reply(tmp_path):
    state = SparkState(cooldowns={'降温': 200, '节日': 900})
    assert not state.observe_user(42)
    state.mark_sent(100)
    state.outcome_settled = True
    SparkStore(tmp_path).save(state, 101)
    store = SparkStore(tmp_path)
    assert store.load(200).cooldowns == {'节日': 900}
    restored = store.load(1_000_000)
    assert restored.cooldowns == {}
    assert restored.last_proactive_at == 100
    assert not restored.observe_user(42)
    assert restored.awaiting_reply and not restored.last_replied
    assert restored.observe_user(45)
    assert restored.last_replied and not restored.awaiting_reply
    assert restored.outcome_settled
    store.save(restored, 1_000_001)
    assert store.load(1_000_002) == restored
    restored.mark_sent(1_000_003)
    assert restored.awaiting_reply and not restored.outcome_settled and not restored.last_replied


def test_loop_window_evidence_dedup_and_capacity(tmp_path):
    store = SparkStore(tmp_path, loop_limit=2)
    with pytest.raises(ValueError):
        OpenLoop('汇报', ' ', 20, 50)
    with pytest.raises(ValueError):
        OpenLoop('汇报', '下午有汇报', 50, 50)
    report = OpenLoop('汇报', '下午有汇报', 20, 50)
    exam = OpenLoop('考试', '明早考试', 60, 90)
    state = SparkState(open_loops=[OpenLoop('取件', '稍后取件', 12, 40), report, exam,
                                   OpenLoop('汇报', '下午有汇报', 30, 100)])
    store.save(state, 10)
    assert store.load(19).open_loops == [report, exam]
    assert not report.due(19) and report.due(20) and not report.due(50)
    assert store.load(50).open_loops == [exam]
    store.save(state, 90)
    assert json.loads((tmp_path / 'open_loops.json').read_text(encoding='utf-8')) == []


def test_notes_roll_only_on_evaluation_and_never_refresh_duplicates(tmp_path):
    store = SparkStore(tmp_path, note_limit=2)
    note = Note('汇报', '下午汇报', 80)
    state = SparkState(notes=[Note('取件', '待取件', 60), note, Note('考试', '考试时间', 20)])
    store.save(state, 10)
    state = store.load(11)
    assert state.notes == [note, Note('考试', '考试时间', 20)]
    state.roll_notes(20)
    state.notes.append(Note('汇报', '重复角度', 100))
    store.save(state, 21)
    state = store.load(22)
    assert state.notes == [Note('汇报', '下午汇报', 80, rolls=1)]
    assert set(json.loads((tmp_path / 'notes.json').read_text(encoding='utf-8'))[0]) == {
        'key', 'summary', 'expires_at', 'rolls'
    }
    state.roll_notes(23)
    assert state.notes[0].rolls == 2
    state.roll_notes(24)
    assert state.notes == []


@pytest.mark.parametrize(('name', 'content'), [
    ('state.json', '{'), ('state.json', '{}'), ('state.json', '{"awaiting_reply": "false"}'),
    ('open_loops.json', '{}'), ('notes.json', '[{"key":"missing"}]'),
])
def test_bad_file_is_not_silently_reset(tmp_path, caplog, name, content):
    path = tmp_path / name
    path.write_text(content, encoding='utf-8')
    with pytest.raises((ValueError, TypeError)):
        SparkStore(tmp_path).load(10)
    assert 'mind_spark' in caplog.text
    assert path.read_text(encoding='utf-8') == content


def test_write_error_is_reported(tmp_path, caplog):
    occupied = tmp_path / 'occupied'
    occupied.touch()
    with pytest.raises(OSError):
        SparkStore(occupied).save(SparkState(), 10)
    assert 'mind_spark' in caplog.text
