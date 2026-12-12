"""Startup-only parameters for the human-state mod."""
from __future__ import annotations

import logging
import os
import tempfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Params:
    silence_threshold_sec: int = 5400
    sleep_start_hour: int = 0
    sleep_end_hour: int = 8
    late_night_start_hour: int = 0
    late_night_end_hour: int = 6


DEFAULTS = Params()
_DESCRIPTIONS = {
    "silence_threshold_sec": "判定睡眠所需的静默秒数",
    "sleep_start_hour": "入睡时段开始小时（含）",
    "sleep_end_hour": "入睡时段结束小时（不含）",
    "late_night_start_hour": "熬夜时段开始小时（含）",
    "late_night_end_hour": "熬夜时段结束小时（不含）",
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
        hour = key.endswith("_hour")
        if type(value) is int and (0 <= value <= 24 if hour else value > 0):
            overrides[key] = value
        else:
            logger.warning("Invalid params.yaml key %s; expected %s; using default", key,
                           "int in [0, 24]" if hour else "positive int")
    return replace(defaults, **overrides)
