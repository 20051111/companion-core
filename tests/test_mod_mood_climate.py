"""M1 双轴演化与活跃窗口切片：固定时钟，纯离线。"""

import pytest

from app.rawlog import RawMessage
from mods.mood_climate.climate import (
    ClimateParams, ClimateState, apply_assessment, decay, dynamic_blocks,
    initial_state, overnight, snapshot,
)
from mods.mood_climate.window import select_batch

NOW = 1_800_000_000
REASON = "对方明确提出暂停聊天"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def params():
    return ClimateParams()


def _state(v, c):
    return ClimateState(valence=v, clinginess=c, reason=REASON, cursor=7,
                        updated_at=NOW, last_eval_at=NOW)


def _assessment(v, c):
    return {"valence": v, "clinginess": c, "reason": REASON}


def test_personal_baselines_and_decay():
    p = ClimateParams(valence_base=65, clinginess_base=35)
    base = initial_state(p, NOW)
    assert (base.valence, base.clinginess, base.cursor) == (65, 35, 0)
    assert not base.reason and not dynamic_blocks(base, p)
    state = _state(20, 80)
    assert decay(state, p, NOW - 3600) == state
    later = decay(state, p, NOW + 3600)
    assert 20 < later.valence <= 65 and 35 <= later.clinginess < 80
    assert (later.cursor, later.last_eval_at) == (7, NOW)
    settled = decay(state, p, NOW + 30 * 86400)
    assert not settled.reason and not dynamic_blocks(settled, p)


def test_direction_damping_and_cursor(params):
    base = initial_state(params, NOW)
    down = apply_assessment(base, params, _assessment(-2, 0), 7, NOW)
    up = apply_assessment(base, params, _assessment(2, 0), 7, NOW)
    assert 0 < up.valence - 50 < 50 - down.valence < 50
    assert 50 - down.valence <= params.max_delta
    assert down.clinginess == up.clinginess == 50
    assert (down.cursor, down.last_eval_at, down.reason) == (7, NOW, REASON)
    assert apply_assessment(down, params, _assessment(2, 2), 7, NOW) == down
    cleared = apply_assessment(down, params, _assessment(0, 0), 8, NOW)
    assert not cleared.reason and cleared.valence == down.valence
    mixed = apply_assessment(base, params, _assessment(-1, 1), 9, NOW)
    assert mixed.valence < 50 < mixed.clinginess


@pytest.mark.parametrize("direction", [-2, 2])
def test_repeated_changes_stay_bounded(params, direction):
    state = initial_state(params, NOW)
    for end in range(1, 101):
        state = apply_assessment(state, params, _assessment(direction, direction), end, NOW)
        assert 0 <= state.valence <= 100 and 0 <= state.clinginess <= 100


@pytest.mark.parametrize("bad", [
    {}, _assessment(-3, 0), _assessment(0, 3), _assessment(True, 1),
    _assessment(1, 0.5), _assessment("2", 0), {**_assessment(1, 1), "reason": []},
])
def test_invalid_assessment_is_atomic(params, bad):
    state = _state(20, 30)
    with pytest.raises(ValueError):
        apply_assessment(state, params, bad, 8, NOW + 60)
    assert state == _state(20, 30)


@pytest.mark.parametrize("v,c", [(-2, 0), (0, 1)])
@pytest.mark.parametrize("reason", ["", "   "])
def test_nonzero_direction_requires_reason_before_advancing(params, v, c, reason):
    state = _state(20, 30)
    result = {**_assessment(v, c), "reason": reason}
    with pytest.raises(ValueError, match="原因"):
        apply_assessment(state, params, result, 8, NOW + 60)
    assert state == _state(20, 30)
    assert apply_assessment(state, params, result, 7, NOW + 60) is state


@pytest.mark.parametrize("reason", ["", "   "])
def test_zero_directions_allow_blank_reason(params, reason):
    result = {**_assessment(0, 0), "reason": reason}
    state = apply_assessment(_state(20, 30), params, result, 8, NOW + 60)
    assert (state.cursor, state.last_eval_at, state.reason) == (8, NOW + 60, "")


def test_overnight_clears_minor_reason_but_preserves_deep_residue(params):
    morning = NOW + 8 * 3600
    mild = overnight(_state(47, 53), params, morning)
    assert (mild.valence, mild.clinginess) == (50, 50)
    assert not mild.reason and not dynamic_blocks(mild, params)
    deep = overnight(_state(5, 10), params, morning)
    assert 5 < deep.valence < 50 and 10 < deep.clinginess < 50
    assert deep.cursor == 7


def test_snapshot_is_detached_and_dynamic_text_hides_scores(params):
    neutral = initial_state(params, NOW)
    assert not dynamic_blocks(neutral, params)
    state = _state(17, 23)
    view = snapshot(state, params)
    assert (view["valence"], view["clinginess"], view["reason"]) == (17, 23, REASON)
    assert (view["valence_label"], view["clinginess_label"]) == ("闷", "收着")
    view["valence"] = 99
    assert snapshot(state, params)["valence"] == 17
    text = "".join(dynamic_blocks(state, params))
    assert REASON in text and not any(ch.isdigit() for ch in text)


def _turn(start, end, at):
    return [
        RawMessage(start, at - 10, "user", "我想认真聊聊昨天讨论的那件事，之前还有些话没说完。", ()),
        RawMessage(end, at, "assistant", "好，我们接着昨天的话题聊，先从你没说完的部分开始。", ()),
    ]


def test_force_requires_fresh_bilateral_evidence():
    pair = _turn(2, 5, NOW)
    for messages in ([], pair[:1], pair[1:]):
        assert select_batch(messages, cursor=0, now=NOW, force=True) is None
    assert select_batch(pair, cursor=5, now=NOW, force=True) is None
    assert select_batch(pair, cursor=2, now=NOW, force=True) is None


def test_context_gaps_and_unanswered_tail():
    old = _turn(10, 14, NOW - 60)
    fresh = _turn(21, 32, NOW - 30)
    tail = _turn(40, 49, NOW)
    messages = old + fresh + tail[:1]
    batch = select_batch(messages, cursor=14, now=NOW, force=True)
    assert list(batch.context) == old and list(batch.new) == fresh
    assert batch.end_id == 32
    assert select_batch(messages, cursor=batch.end_id, now=NOW, force=True) is None
    resumed = select_batch(messages + tail[1:], cursor=batch.end_id, now=NOW, force=True)
    assert list(resumed.new) == tail and resumed.end_id == 49
    truncated = select_batch(fresh, cursor=3, now=NOW, force=True)
    assert not truncated.context and list(truncated.new) == fresh


def test_quiet_cooldown_and_trivial_exchange():
    pair = _turn(1, 2, NOW - 60) + _turn(3, 4, NOW)
    assert select_batch(pair, cursor=0, now=NOW + 899) is None
    ready = select_batch(pair, cursor=0, now=NOW + 901)
    assert list(ready.new) == pair and ready.end_id == 4
    assert select_batch(pair, cursor=ready.end_id, now=NOW + 1800) is None
    short = [RawMessage(1, NOW - 10, "user", "几点？", ()),
             RawMessage(2, NOW, "assistant", "三点。", ())]
    assert select_batch(short, cursor=0, now=NOW + 901) is None


def test_active_chat_requires_elapsed_interval_and_enough_new_turns():
    messages = []
    for i in range(8):
        messages.extend(_turn(2 * i + 1, 2 * i + 2, NOW - (7 - i) * 520))
    assert select_batch(messages, cursor=0, now=NOW, last_eval_at=NOW - 3599) is None
    assert select_batch(messages, cursor=2, now=NOW, last_eval_at=NOW - 3700) is None
    ready = select_batch(messages, cursor=0, now=NOW, last_eval_at=NOW - 3700)
    assert list(ready.new) == messages and ready.end_id == 16
    assert select_batch(messages, cursor=0, now=NOW).end_id == 16


@pytest.mark.parametrize("users,replies", [(8, 1), (1, 8), (8, 8)])
def test_same_role_runs_count_as_one_thin_turn(users, replies):
    roles = ["user"] * users + ["assistant"] * replies
    messages = [RawMessage(i, NOW, role, "嗯", ()) for i, role in enumerate(roles, 1)]
    assert select_batch(messages, cursor=0, now=NOW, last_eval_at=NOW - 3600) is None
    assert select_batch(messages, cursor=0, now=NOW + 900) is None
    forced = select_batch(messages, cursor=0, now=NOW, force=True)
    assert list(forced.new) == messages and forced.end_id == len(messages)


def test_complete_turns_preserve_groups_in_context_and_new_slice():
    roles = ["user", "user", "assistant", "assistant"] * 12 + ["user", "user"]
    messages = [RawMessage(i, NOW, role, "嗯", ()) for i, role in enumerate(roles, 1)]
    unordered = messages[::-1] + messages[4:20]
    assert select_batch(unordered, cursor=20, now=NOW, last_eval_at=NOW - 3600) is None
    ready = select_batch(unordered, cursor=16, now=NOW, last_eval_at=NOW - 3600)
    assert list(ready.context) == messages[4:16]
    assert list(ready.new) == messages[16:48] and ready.end_id == 48
    reply = RawMessage(51, NOW, "assistant", "好", ())
    resumed = select_batch(unordered + [reply], cursor=ready.end_id, now=NOW, force=True)
    assert list(resumed.new) == messages[48:] + [reply]


@pytest.mark.parametrize("fraction,ready", [(0.25, False), (0.5, True), (0.75, True)])
def test_fractional_assessment_time_anchors_long_chat(params, fraction, ready):
    at = NOW - 3600 + 0.5
    state = apply_assessment(initial_state(params, at), params, _assessment(0, 0), 2, at)
    assert state.last_eval_at == at
    messages = []
    for i in range(8):
        messages.extend(_turn(2 * i + 3, 2 * i + 4, NOW - (7 - i) * 60))
    now = NOW + fraction
    assert select_batch(messages, cursor=state.cursor, now=now) is None
    batch = select_batch(messages, cursor=state.cursor, now=now, last_eval_at=state.last_eval_at)
    assert (batch is not None) is ready


@pytest.mark.parametrize("bad", [True, False, float("nan"), float("inf"), -float("inf")])
def test_invalid_evaluation_times_are_rejected(params, bad):
    pair = _turn(1, 2, NOW)
    assert select_batch(pair, cursor=0, now=bad, force=True) is None
    assert select_batch(pair, cursor=0, now=NOW, last_eval_at=bad, force=True) is None
    with pytest.raises(ValueError):
        apply_assessment(initial_state(params, NOW), params, _assessment(0, 0), 2, bad)
