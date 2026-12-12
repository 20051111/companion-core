"""Startup-only parameters for the mood-state mod."""
from __future__ import annotations

import logging
import os
import tempfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Params:
    initial_energy: int = 50
    initial_clingy: int = 20
    min_value: int = 0
    max_value: int = 100
    energy_half_life_sec: int = 6 * 3600
    clingy_half_life_sec: int = 3 * 3600
    long_gap_sec: int = 2 * 3600
    burst_threshold: int = 3
    burst_energy_step: int = 8
    long_user_energy_step: int = 6
    long_user_chars: int = 120
    long_gap_clingy_step: int = 10
    burst_clingy_step: int = 8
    short_reply_clingy_step: int = 4
    short_reply_chars: int = 20
    reply_ratio_energy_step: int = 4

    def __post_init__(self) -> None:
        if not 0 <= self.min_value <= self.max_value <= 100:
            raise ValueError("mood-state bounds must lie within 0–100")


DEFAULTS = Params()
_DESCRIPTIONS = {
    "initial_energy": "初始活力",
    "initial_clingy": "初始黏人值",
    "min_value": "活力与黏人值下限",
    "max_value": "活力与黏人值上限",
    "energy_half_life_sec": "活力衰减半衰期（秒）",
    "clingy_half_life_sec": "黏人值衰减半衰期（秒）",
    "long_gap_sec": "长间隔判定阈值（秒）",
    "burst_threshold": "连续输入判定阈值（消息条数）",
    "burst_energy_step": "连续输入增加的活力",
    "long_user_energy_step": "长输入增加的活力",
    "long_user_chars": "长输入判定阈值（字符数）",
    "long_gap_clingy_step": "长间隔增加的黏人值",
    "burst_clingy_step": "连续输入增加的黏人值",
    "short_reply_clingy_step": "短回复增加的黏人值",
    "short_reply_chars": "短回复判定阈值（字符数）",
    "reply_ratio_energy_step": "回复长度比匹配时增加的活力",
}


def _write_template(path: Path, values: dict[str, int]) -> None:
    body = yaml.safe_dump(values, sort_keys=False, allow_unicode=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".params-", suffix=".yaml",
                                         encoding="utf-8", delete=False) as stream:
            temporary = Path(stream.name)
            for line, (key, value) in zip(body.splitlines(), values.items(), strict=True):
                stream.write(f"# {_DESCRIPTIONS[key]}（默认 {value}）\n{line}\n")
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_params(data_dir: Path, defaults: Params = DEFAULTS) -> Params:
    path = data_dir / "params.yaml"
    values = asdict(defaults)
    try:
        for entry in (path, path.parent, path.parent.parent):
            if entry.is_symlink() or entry.is_junction():
                raise OSError("linked params path")
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        try:
            _write_template(path, values)
        except OSError:
            logger.warning("Could not write params.yaml template; using defaults")
        return defaults
    except Exception:
        # Malformed explicit YAML tags can also raise non-YAMLErrors. Do not log input details.
        raw = None
    if not isinstance(raw, dict):
        logger.warning("Unreadable or invalid params.yaml; using defaults")
        return defaults

    unknown = raw.keys() - values.keys()
    if unknown:
        logger.warning("Ignoring unknown params.yaml keys: %s", ", ".join(sorted(map(repr, unknown))))
    overrides = {}
    for key in raw.keys() & values.keys():
        value = raw[key]
        if type(value) is int and value >= 0:
            overrides[key] = value
        else:
            logger.warning("Invalid params.yaml key %s; expected non-negative int; using default", key)
    try:
        return replace(defaults, **overrides)
    except ValueError:
        logger.warning("Invalid params.yaml bounds; expected 0 <= min_value <= max_value <= 100; using defaults")
        return defaults
