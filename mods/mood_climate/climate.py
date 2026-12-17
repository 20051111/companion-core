"""双轴气候纯规则。时间由调用方传入，单位均为 Unix 秒。"""

from dataclasses import asdict, dataclass, replace
from math import isfinite


@dataclass(frozen=True)
class ClimateParams:
    valence_base: float = 50
    clinginess_base: float = 50
    neutral_band: float = 5
    half_life_seconds: float = 86400
    positive_step: float = 4
    negative_step: float = 7
    max_delta: float = 12
    overnight_retention: float = 0.3

    def __post_init__(self) -> None:
        for key, value in asdict(self).items():
            if type(value) not in (int, float) or not isfinite(value):
                raise ValueError(f"{key} 必须是有限数值")
        if not all(0 <= x <= 100 for x in (
            self.valence_base, self.clinginess_base, self.neutral_band
        )):
            raise ValueError("基线与平稳带须在 0–100 之间")
        if self.half_life_seconds <= 0 or not 0 < self.overnight_retention < 1:
            raise ValueError("无效的衰减参数")
        if not (0 < self.positive_step < self.negative_step
                and 2 * self.positive_step < self.max_delta <= 100):
            raise ValueError("负向落差须快于正向回暖，且单次变化须限幅")


@dataclass(frozen=True)
class ClimateState:
    valence: float = 50
    clinginess: float = 50
    reason: str = ""
    cursor: int = 0
    updated_at: float = 0
    last_eval_at: float = 0


def is_unix_time(value: object) -> bool:
    return type(value) is int or (type(value) is float and isfinite(value))


def initial_state(params: ClimateParams, now: float) -> ClimateState:
    return ClimateState(params.valence_base, params.clinginess_base, updated_at=now)


def _labels(state: ClimateState, params: ClimateParams) -> tuple[str, str]:
    def label(delta, low, middle, high):
        if abs(delta) <= params.neutral_band:
            return middle
        return high if delta > 0 else low

    return (
        label(state.valence - params.valence_base, "闷", "平", "暖"),
        label(state.clinginess - params.clinginess_base, "收着", "常态", "贴近"),
    )


def _normalize(state: ClimateState, params: ClimateParams) -> ClimateState:
    if state.reason and _labels(state, params) == ("平", "常态"):
        return replace(state, reason="")
    return state


def decay(state: ClimateState, params: ClimateParams, now: float) -> ClimateState:
    """按半衰期回归；刷新频率不影响累计衰减，时钟倒退不重算。"""
    if now <= state.updated_at:
        return _normalize(state, params)
    retention = 0.5 ** ((now - state.updated_at) / params.half_life_seconds)
    return _normalize(replace(
        state,
        valence=params.valence_base + (state.valence - params.valence_base) * retention,
        clinginess=params.clinginess_base + (state.clinginess - params.clinginess_base) * retention,
        updated_at=now,
    ), params)


def overnight(state: ClimateState, params: ClimateParams, now: float) -> ClimateState:
    """先结算自然流逝，再独立抚平各轴的小偏移。"""
    state = decay(state, params, now)

    def settle(value: float, base: float) -> float:
        delta = value - base
        if abs(delta) <= 2 * params.neutral_band:
            return base
        return base + delta * params.overnight_retention

    return _normalize(replace(
        state,
        valence=settle(state.valence, params.valence_base),
        clinginess=settle(state.clinginess, params.clinginess_base),
    ), params)


def apply_assessment(state: ClimateState, params: ClimateParams, assessment: dict,
                     end_id: int, now: float) -> ClimateState:
    if type(end_id) is not int:
        raise ValueError("end_id 必须是整数")
    if end_id <= state.cursor:
        return state
    if not is_unix_time(now) or not is_unix_time(state.last_eval_at):
        raise ValueError("评估时间必须是有限的 Unix 秒数")
    if not isinstance(assessment, dict):
        raise ValueError("评估结果必须是字典")
    v, c = assessment.get("valence"), assessment.get("clinginess")
    if any(type(x) is not int or not -2 <= x <= 2 for x in (v, c)):
        raise ValueError("方向档位必须是 -2 至 2 的整数")
    reason = assessment.get("reason")
    if not isinstance(reason, str) or len(reason) > 60 or not reason.isprintable():
        raise ValueError("原因必须是不超过 60 字的单行短句")
    reason = reason.strip()
    if (v or c) and not reason:
        raise ValueError("非零方向必须提供客观原因")

    def shift(value: float, direction: int) -> float:
        step = params.negative_step if direction < 0 else params.positive_step
        delta = max(-params.max_delta, min(params.max_delta, direction * step))
        return max(0, min(100, value + delta))

    state = decay(state, params, now)
    return _normalize(replace(
        state,
        valence=shift(state.valence, v),
        clinginess=shift(state.clinginess, c),
        reason=reason if v or c else "",
        cursor=end_id,
        last_eval_at=max(state.last_eval_at, now),
    ), params)


def snapshot(state: ClimateState, params: ClimateParams) -> dict:
    valence, clinginess = _labels(state, params)
    return {
        **asdict(_normalize(state, params)),
        "valence_label": valence,
        "clinginess_label": clinginess,
        "valence_base": params.valence_base,
        "clinginess_base": params.clinginess_base,
    }


def dynamic_blocks(state: ClimateState, params: ClimateParams) -> tuple[str, ...]:
    valence, clinginess = _labels(state, params)
    if (valence, clinginess) == ("平", "常态"):
        return ()
    tone = {"暖": "语气偏暖、自然松弛", "平": "语气平和", "闷": "略有闷意，安静克制"}
    distance = {
        "贴近": "愿意贴近些，顺着话题多接一两句",
        "常态": "保持平常的距离",
        "收着": "礼貌但收着点，不刻意讨好或硬找话题",
    }
    cause = f"（缘由：{state.reason}）" if state.reason else ""
    return (
        f"{tone[valence]}，{distance[clinginess]}{cause}。"
        "只作语气底色，问起时坦诚克制，不揣测心理，不编造经历、感受或借口。",
    )
