"""四道活人滤网与主动冲突裁决的离线单测：零宿主、零模型、零 IO。"""
from types import SimpleNamespace

import pytest

from mods.mind_spark.deliberation import (
    JUDGE_TASK_CARD, REASON_AWAITING, REASON_CATCHUP, REASON_COLD, REASON_COOLDOWN,
    REASON_ERROR, REASON_FAREWELL, REASON_HOT, REASON_MENTIONED, REASON_NO_ANCHOR,
    REASON_NO_CANDIDATE, REASON_NO_CHAT_TODAY, REASON_OFFLINE, REASON_REPEAT, REASON_SLEEPING,
    REASON_TALKED_TODAY, REASON_VETOED, REASON_WINDING, SCENE_ECHO, SCENE_GOODMORNING,
    SCENE_GOODNIGHT, SCENE_SIGNAL, SCENE_SILENCE, Candidate, Moment, absolute_gate,
    build_brief, build_candidates, build_judge_prompt, deliberate, evaluate, goodmorning,
    goodnight, judge, observe_reply, parse_judge_result, screen_bilateral, settle_unanswered,
)
from mods.mind_spark.intake import SparkSignal
from mods.mind_spark.params import Params
from mods.mind_spark.state import Note, OpenLoop, SparkState

EVIDENCE = '今天下午 4 点有个汇报好紧张'
ANSWER = '我听着呢，慢慢说。'
FACT = '今日最高温下降 10℃'


def at(hour, minute=0, day=1):
    """本机本地时刻，避免时区影响在线窗口判定。"""
    from datetime import datetime
    return datetime(2024, 5, day, hour, minute).timestamp()


NOW = at(12)
YESTERDAY_NOON = NOW - 86400


def rows(*items):
    return [SimpleNamespace(msg_id=mid, ts=ts, role=role, text=text)
            for mid, ts, role, text in items]


def turn(text=EVIDENCE, answer=ANSWER, mid=1, ts=None):
    ts = NOW - 3600 if ts is None else ts
    return rows((mid, ts, 'user', text), (mid + 1, ts + 60, 'assistant', answer))


def loop(now=NOW, key='loop:1:汇报', evidence=EVIDENCE):
    return OpenLoop(key, evidence, now - 60, now + 3600)


def signal(now=NOW, label='weather:cliff_drop', fact=FACT, source='weather_sense'):
    return SparkSignal(source, fact, label, now - 600, now + 3600, 'cliff_drop')


def verdict(**changes):
    return {'verdict': dict({'authentic': True, 'natural': True, 'necessary': True}, **changes)}


def moment(now=NOW, window=(), mood=None, sleep=None):
    return Moment(now, window, mood or {}, sleep or {})


# ------------------------------------------------------------------ 第一道：绝对门禁

def test_fuse_outranks_every_signal_and_chance_window():
    state = SparkState(awaiting_reply=True)
    m = moment(window=turn(), sleep={'state': 'AWAKE'})
    assert deliberate(state, Params(), m, loops=(loop(),), signals=(signal(),)).reason == REASON_AWAITING
    assert goodnight(state, Params(), m).reason == REASON_AWAITING
    assert goodmorning(state, Params(), m, anchors=(FACT,)).reason == REASON_AWAITING
    # 门禁阶段连笔记都不滚动、不产生任何副作用。
    assert state.notes == [] and state.cooldowns == {} and state.last_proactive_at is None


@pytest.mark.parametrize(('sleep', 'mood', 'window', 'state', 'expected'), [
    ({'state': 'SLEEPING'}, {}, turn(), SparkState(), REASON_SLEEPING),
    ({'state': 'WINDING_DOWN'}, {}, turn(), SparkState(), REASON_WINDING),
    ({'state': 'WAKING_UP'}, {}, turn(), SparkState(), REASON_CATCHUP),
    ({}, {}, turn(), SparkState(), None),
    ({}, {}, turn(ts=NOW - 60), SparkState(), REASON_HOT),
    ({}, {}, turn(), SparkState(last_proactive_at=NOW - 600), REASON_COOLDOWN),
    ({}, {'clinginess_value': 0.1}, turn(), SparkState(), REASON_COLD),
    ({}, {'clinginess': '偏低'}, turn(), SparkState(), REASON_COLD),
    ({}, {'mood': '闷'}, turn(), SparkState(), REASON_COLD),
    ({}, {'clinginess_value': 0.7}, turn(), SparkState(), None),
])
def test_absolute_gate_reasons(sleep, mood, window, state, expected):
    got = absolute_gate(state, Params(), moment(window=window, mood=mood, sleep=sleep))
    assert got == (expected or '')


def test_offline_hours_only_when_sleep_rhythm_absent():
    night = at(3)
    window = turn(ts=night - 3600)
    assert absolute_gate(SparkState(), Params(), moment(night, window)) == REASON_OFFLINE
    # 上游在位时以作息状态为准，不再叠加默认在线窗口。
    assert absolute_gate(SparkState(), Params(),
                         moment(night, window, sleep={'state': 'AWAKE'})) == ''


def test_sleep_state_outranks_warm_mood():
    """作息硬上限 > 情绪粘滞：粘人度再高也拦在睡眠态。"""
    state = SparkState()
    m = moment(window=turn(), mood={'clinginess_value': 0.95}, sleep={'state': 'SLEEPING'})
    assert deliberate(state, Params(), m, loops=(loop(),)).reason == REASON_SLEEPING


# ------------------------------------------------------------------ 候选与第二道

def test_echo_wins_over_signal_and_only_yields_a_brief():
    state = SparkState()
    decision = deliberate(state, Params(), moment(window=turn()), loops=(loop(),),
                          signals=(signal(),))
    assert decision.speak and decision.scene == SCENE_ECHO
    assert decision.candidate.anchor == EVIDENCE and decision.candidate.source == 'open_loop'
    assert EVIDENCE in decision.brief and '表达意图' in decision.brief and '语气分寸' in decision.brief
    assert '不得编造' in decision.brief and '不得伪造用户发言' in decision.brief
    # 第四道止于简报：不标记已发送、不解锁、不落成品稿。
    assert not state.awaiting_reply and state.last_proactive_at is None
    assert state.notes == [] and state.cooldowns == {}


def test_signal_scene_when_no_loop():
    decision = deliberate(SparkState(), Params(), moment(window=turn()), signals=(signal(),))
    assert decision.speak and decision.scene == SCENE_SIGNAL
    assert decision.candidate.source == 'weather_sense' and FACT in decision.brief


def test_expired_or_unanchored_inputs_never_become_candidates():
    stale = SparkSignal('weather_sense', FACT, 'weather:cliff_drop', NOW - 7200, NOW - 60)
    assert build_candidates((), (stale,), (), NOW, Params()) == ()
    assert build_candidates((OpenLoop('loop:1:汇报', EVIDENCE, NOW + 60, NOW + 3600),), (), (), NOW) == ()
    assert build_candidates((), (SparkSignal('s', '  ', 'l', NOW - 10, NOW + 10),), (), NOW) == ()
    assert deliberate(SparkState(), Params(), moment(window=turn())).reason == REASON_NO_CANDIDATE


def test_bilateral_screen_drops_already_mentioned_and_repeats():
    state = SparkState(notes=[Note(SCENE_SILENCE, '上次聊到的事', NOW + 3600)])
    window = turn(text='今天降温了，' + FACT)
    screened = screen_bilateral(state, tuple(window), (
        Candidate(SCENE_SIGNAL, 'weather:cliff_drop', FACT, 'i', 'weather_sense', fresh=True),
        Candidate(SCENE_SILENCE, SCENE_SILENCE, EVIDENCE, 'i'),
        Candidate(SCENE_ECHO, 'loop:1:汇报', '  ', 'i'),
    ))
    assert [reason for _, reason in screened] == [REASON_MENTIONED, REASON_REPEAT, REASON_NO_ANCHOR]


def test_mentioned_signal_is_noted_and_stays_silent():
    state = SparkState()
    window = turn(text='今天降温了，' + FACT)
    decision = deliberate(state, Params(), moment(window=window), signals=(signal(),))
    assert not decision.speak and decision.reason == REASON_MENTIONED
    assert [n.summary for n in state.notes] == [FACT]


# ------------------------------------------------------------------ 第三道：三连否决

@pytest.mark.parametrize('change', [{'authentic': False}, {'natural': False}, {'necessary': False}])
def test_single_veto_keeps_silent(change):
    state = SparkState()
    decision = deliberate(state, Params(), moment(window=turn()), signals=(signal(),),
                          assessments={'weather:cliff_drop': verdict(**change)})
    assert not decision.speak and decision.reason == REASON_VETOED
    assert state.notes and state.notes[0].summary == FACT


@pytest.mark.parametrize('bad', [
    None, [], {}, {'verdict': []}, {'verdict': {'authentic': True, 'natural': True}},
    verdict(authentic='yes'), verdict(natural=1), verdict(necessary=None),
    {'verdict': dict(verdict()['verdict'], extra=True)},
])
def test_hesitant_or_malformed_assessment_means_silence(bad):
    assert parse_judge_result(bad) is None
    decision = deliberate(SparkState(), Params(), moment(window=turn()), signals=(signal(),),
                          assessments={'weather:cliff_drop': bad})
    assert not decision.speak and decision.reason == REASON_VETOED


def test_only_missing_assessment_falls_back_to_rules():
    def decide(**kwargs):
        return deliberate(SparkState(), Params(), moment(window=turn()), signals=(signal(),), **kwargs)

    offline = decide()
    assert offline.speak
    assert decide(assessments={'other': None}) == offline
    invalid = decide(assessments={'weather:cliff_drop': None})
    assert not invalid.speak and invalid.reason == REASON_VETOED
    valid = decide(assessments={'weather:cliff_drop': verdict()})
    assert valid.speak and valid.verdict == parse_judge_result(verdict())


def test_null_assessment_notes_veto_and_continues_to_next_candidate():
    state = SparkState()
    decision = deliberate(state, Params(), moment(window=turn()), loops=(loop(),),
                          signals=(signal(),), assessments={'loop:1:汇报': None})
    assert decision.speak and decision.scene == SCENE_SIGNAL
    assert [note.key for note in state.notes] == ['loop:1:汇报']


def test_all_three_questions_must_pass_explicitly():
    ok = parse_judge_result(verdict())
    assert ok.passed and ok.notes == ('后台评估',)
    assert not parse_judge_result(verdict(necessary=False)).passed
    assert JUDGE_TASK_CARD['required'] == ['verdict']
    assert JUDGE_TASK_CARD['properties']['verdict']['required'] == ['authentic', 'natural', 'necessary']
    prompt = build_judge_prompt(Candidate(SCENE_SIGNAL, 'l', FACT, 'i', 'weather_sense'),
                                tuple(turn()), Params())
    assert FACT in prompt and '不代写' in prompt and ANSWER in prompt


def test_rule_verdict_requires_real_anchor():
    rows_now = tuple(turn())
    assert not judge(Candidate(SCENE_ECHO, 'k', '   ', 'i'), rows_now, moment()).passed
    silence = Candidate(SCENE_SILENCE, SCENE_SILENCE, EVIDENCE, 'i')
    assert judge(silence, rows_now, moment(NOW)).passed is False  # 静默未满
    late = moment(NOW + 13 * 3600)
    assert judge(silence, rows_now, late, Params()).passed


def test_silence_scene_needs_real_bilateral_context():
    params = Params()
    quiet = turn(ts=NOW - 13 * 3600)
    decision = deliberate(SparkState(), params, moment(window=quiet))
    assert decision.speak and decision.scene == SCENE_SILENCE
    assert decision.candidate.anchor == EVIDENCE
    assert deliberate(SparkState(), params,
                      moment(window=turn(ts=NOW - 2 * 3600))).reason == REASON_NO_CANDIDATE
    assert deliberate(SparkState(), params, moment(window=())).reason == REASON_NO_CANDIDATE


# ------------------------------------------------------------------ 滚动笔记

def test_notes_roll_merge_and_fade():
    params = Params(note_max_attempts=2, note_ttl_hours=1)
    state = SparkState()
    m = moment(window=turn())
    veto = {'weather:cliff_drop': verdict(necessary=False)}
    assert deliberate(state, params, m, signals=(signal(),), assessments=veto).reason == REASON_VETOED
    assert [(n.key, n.rolls) for n in state.notes] == [('weather:cliff_drop', 0)]
    assert deliberate(state, params, m, signals=(signal(),), assessments=veto).reason == REASON_VETOED
    assert [(n.key, n.rolls) for n in state.notes] == [('weather:cliff_drop', 1)]
    # 滚满次数即自然淡忘，下一次从新念头重新计。
    assert deliberate(state, params, m, signals=(signal(),), assessments=veto).reason == REASON_VETOED
    assert [(n.key, n.rolls) for n in state.notes] == [('weather:cliff_drop', 0)]
    # 只保留事实摘要，不存任何成品稿。
    assert all(len(n.summary) <= 160 and '语气分寸' not in n.summary for n in state.notes)
    # 过期即清空。
    later = moment(NOW + 2 * 3600, window=turn(ts=NOW - 3600))
    assert deliberate(state, params, later).reason == REASON_NO_CANDIDATE
    assert state.notes == []


def test_fresh_signal_merges_into_existing_note():
    state = SparkState(notes=[Note('weather:cliff_drop', '旧事实', NOW + 3600)])
    decision = deliberate(state, Params(), moment(window=turn()), signals=(signal(),),
                          assessments={'weather:cliff_drop': verdict(natural=False)})
    assert not decision.speak
    assert len(state.notes) == 1 and state.notes[0].summary == f'旧事实；{FACT}'


def test_speaking_clears_the_matching_note():
    state = SparkState(notes=[Note('weather:cliff_drop', FACT, NOW + 3600)])
    decision = deliberate(state, Params(), moment(window=turn()), signals=(signal(),))
    assert decision.speak and state.notes == []


# ------------------------------------------------------------------ 晚安

def test_goodnight_requires_real_chat_today_and_no_farewell():
    state = SparkState()
    params = Params()
    old = turn(ts=YESTERDAY_NOON)
    assert goodnight(state, params, moment(window=old)).reason == REASON_NO_CHAT_TODAY
    farewell = turn(text='先睡啦，晚安', answer='晚安，好梦', ts=NOW - 3600)
    assert goodnight(state, params, moment(window=farewell)).reason == REASON_FAREWELL
    assert goodnight(state, params, moment(window=turn()),
                     event={'suppress_goodnight': True}).reason == REASON_FAREWELL
    assert goodnight(state, params, moment(window=turn()),
                     event={'bilateral_farewell': True}).reason == REASON_FAREWELL
    assert goodnight(SparkState(awaiting_reply=True), params,
                     moment(window=farewell)).reason == REASON_AWAITING
    assert goodnight(state, params, moment(window=turn(),
                                           mood={'clinginess_value': 0.05})).reason == REASON_COLD


def test_goodnight_brief_is_anchored_and_not_a_template():
    decision = goodnight(SparkState(), Params(), moment(window=turn(), mood={'clinginess_value': 0.8}))
    assert decision.speak and decision.scene == SCENE_GOODNIGHT
    assert EVIDENCE in decision.brief and '晚安' in decision.brief
    assert '不得编造' in decision.brief and decision.candidate.anchor == EVIDENCE


def test_goodnight_passes_while_sleep_state_already_applied():
    m = moment(window=turn(), sleep={'state': 'SLEEPING'})
    assert goodnight(SparkState(), Params(), m).speak


# ------------------------------------------------------------------ 早安

def test_catchup_outranks_wake_proactive():
    state = SparkState()
    params = Params()
    warm = {'clinginess_value': 0.9}
    old = turn(ts=NOW - 20 * 3600)
    assert goodmorning(state, params, moment(window=old, mood=warm),
                       event={'has_pending': True}).reason == REASON_CATCHUP
    assert goodmorning(state, params, moment(window=old, mood=warm),
                       event={'defer_proactive': True}).reason == REASON_CATCHUP
    assert goodmorning(state, params, moment(window=old, mood=warm,
                                             sleep={'state': 'WAKING_UP'})).reason == REASON_CATCHUP
    assert goodmorning(state, params, moment(window=old, mood=warm,
                                             sleep={'has_pending': True})).reason == REASON_CATCHUP
    assert goodmorning(SparkState(awaiting_reply=True), params,
                       moment(window=old, mood=warm),
                       event={'has_pending': True}).reason == REASON_AWAITING


def test_goodmorning_needs_warmth_or_a_real_anchor():
    params = Params()
    old = turn(ts=NOW - 20 * 3600)
    assert goodmorning(SparkState(), params, moment(window=old)).reason == REASON_NO_ANCHOR
    assert goodmorning(SparkState(), params, moment(window=())).reason == REASON_NO_ANCHOR
    warm = goodmorning(SparkState(), params, moment(window=old, mood={'clinginess_value': 0.8}))
    assert warm.speak and warm.scene == SCENE_GOODMORNING and EVIDENCE in warm.brief
    anchored = goodmorning(SparkState(), params, moment(window=old), anchors=(FACT,))
    assert anchored.speak and anchored.candidate.anchor == FACT
    # 当天已经互动过就不必再补一句早安。
    talked = old + turn(mid=3, ts=NOW - 1800)
    assert goodmorning(SparkState(), params,
                       moment(window=talked, mood={'clinginess_value': 0.8})).reason == REASON_TALKED_TODAY


def test_goodmorning_never_bypasses_cold_or_fuse():
    old = turn(ts=NOW - 20 * 3600)
    assert goodmorning(SparkState(), Params(),
                       moment(window=old, mood={'clinginess': '低'}), anchors=(FACT,)).reason == REASON_COLD
    assert goodmorning(SparkState(awaiting_reply=True), Params(),
                       moment(window=old), anchors=(FACT,)).reason == REASON_AWAITING


# ------------------------------------------------------------------ 主动结果结算

def test_unanswered_settlement_keeps_the_fuse_locked():
    params = Params(unanswered_minutes=120)
    state = SparkState()
    state.mark_sent(NOW)
    assert settle_unanswered(state, params, NOW + 60 * 60) is None
    outcome = settle_unanswered(state, params, NOW + 120 * 60)
    assert outcome.kind == 'unanswered' and outcome.last_proactive_at == NOW
    assert outcome.payload()['outcome'] == 'unanswered'
    assert state.awaiting_reply and state.outcome_settled and not state.last_replied
    # 单向负反馈收敛：结算只落定一次，绝不解除熔断、绝不追发。
    assert settle_unanswered(state, params, NOW + 300 * 60) is None
    assert state.awaiting_reply


def test_reply_settles_the_outcome_once():
    state = SparkState()
    state.mark_sent(NOW)
    assert observe_reply(state, 0, NOW) is None
    outcome = observe_reply(state, 7, NOW + 60)
    assert outcome.kind == 'replied' and not state.awaiting_reply and state.last_replied
    assert observe_reply(state, 7, NOW + 120) is None
    assert settle_unanswered(state, Params(), NOW + 10 * 3600) is None


# ------------------------------------------------------------------ 降级与隔离

def test_runs_alone_without_any_upstream_mod():
    state = SparkState()
    decision = deliberate(state, Params(), moment(window=turn()), loops=(loop(),))
    assert decision.speak and decision.scene == SCENE_ECHO
    assert build_brief(decision.candidate, decision.verdict, moment()) == decision.brief


def test_evaluate_isolates_internal_failure():
    class Boom:
        awaiting_reply = False

        def prune(self, *args, **kwargs):
            raise RuntimeError('boom')

    decision = evaluate(Boom(), Params(), moment(window=turn()), loops=(loop(),))
    assert not decision.speak and decision.reason == REASON_ERROR
    assert evaluate(SparkState(), Params(), moment(window=turn()),
                    scene=SCENE_GOODNIGHT).scene == SCENE_GOODNIGHT


# ------------------------------------------------------------------ P1-4 回归：情绪标签对齐与跨零点早晚安


def test_mood_climate_labels_cold_and_warm_aligned():
    """P1-4：mood_climate 真实输出标签「收着」阻断主动，「贴近」判定偏暖。"""
    old = turn(ts=NOW - 20 * 3600)
    assert absolute_gate(SparkState(), Params(), moment(window=old, mood={'clinginess': '收着'})) == REASON_COLD
    warm_morning = goodmorning(SparkState(), Params(), moment(window=old, mood={'clinginess': '贴近'}))
    assert warm_morning.speak and warm_morning.scene == SCENE_GOODMORNING
    assert '偏暖' in warm_morning.brief


def test_goodnight_and_goodmorning_across_midnight():
    """P1-4：跨零点晚睡（23:30 聊完 00:30 入睡）允许晚安；凌晨聊完后醒来（00:30 聊完 07:30 醒）不被当成醒来后已聊过。"""
    late_chat = turn(ts=at(23, 30, day=1))
    after_midnight_sleep = at(0, 30, day=2)
    gn = goodnight(SparkState(), Params(), moment(now=after_midnight_sleep, window=late_chat))
    assert gn.speak and gn.scene == SCENE_GOODNIGHT

    # 凌晨 00:30 聊完后去睡，07:30 醒来：早于 wake_at 的同日凌晨对话不阻断早安
    midnight_chat = turn(ts=at(0, 30, day=2))
    wake_ts = at(7, 30, day=2)
    gm = goodmorning(
        SparkState(), Params(),
        moment(now=wake_ts, window=midnight_chat, mood={'clinginess': '贴近'},
               sleep={'state': 'AWAKE', 'state_since': wake_ts}),
        event={'offline_to': wake_ts},
    )
    assert gm.speak and gm.scene == SCENE_GOODMORNING

    # 醒来之后（07:35）若已互动，则正确拦截早安
    after_wake = midnight_chat + turn(mid=3, ts=at(7, 35, day=2))
    gm_after = goodmorning(
        SparkState(), Params(),
        moment(now=at(8, 20, day=2), window=after_wake, mood={'clinginess': '贴近'},
               sleep={'state': 'AWAKE', 'state_since': wake_ts}),
        event={'offline_to': wake_ts},
    )
    assert not gm_after.speak and gm_after.reason == REASON_TALKED_TODAY
