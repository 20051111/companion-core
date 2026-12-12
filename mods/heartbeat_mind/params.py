"""Startup-only parameters for heartbeat_mind."""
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
    scan_interval_sec: int = 1800
    silence_threshold_sec: int = 1800
    recent_n: int = 8
    min_brainstorm_gap_sec: int = 1800
    min_ideas: int = 5
    send_threshold: int = 7
    min_outbound_gap_sec: int = 21600
    max_pool_size: int = 50
    idea_ttl_sec: int = 604800
    max_text_chars: int = 120
    time_mention_max_age_sec: int = 43200


DEFAULTS = Params()
_DESCRIPTIONS = {
    "scan_interval_sec": "两次调度检查的间隔秒数",
    "silence_threshold_sec": "视为未完话题前所需的静默秒数",
    "recent_n": "纳入互动轮廓和时间提及扫描的最近用户消息条数",
    "min_brainstorm_gap_sec": "成功寻思之后最少等待的秒数",
    "min_ideas": "每轮有效点子至少需要的条数",
    "send_threshold": "允许出站的最低自评分（0–10，含门槛）",
    "min_outbound_gap_sec": "两次出站至少相隔的秒数",
    "max_pool_size": "点子池条数上限（已发送条目保留）",
    "idea_ttl_sec": "搁置点子的有效秒数",
    "max_text_chars": "点子正文的最大字数",
    "time_mention_max_age_sec": "从提及到所指时间的最大间隔秒数",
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
        except Exception:
            logger.warning("Could not write params.yaml template; using defaults")
        return defaults
    except Exception:
        # Do not log YAML parser details, which can include source text.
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
        threshold = key == "send_threshold"
        if type(value) is int and (0 <= value <= 10 if threshold else value > 0):
            overrides[key] = value
        else:
            logger.warning("Invalid params.yaml key %s; expected %s; using default", key,
                           "int in [0, 10]" if threshold else "positive int")
    return replace(defaults, **overrides)
