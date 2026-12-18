from dataclasses import asdict
from pathlib import Path

import pytest
import yaml

from mods.mind_spark.params import Params, load_params


def test_example_disabled_by_default():
    example = Path(__file__).resolve().parents[2] / 'config/mods/mind_spark.example.yaml'
    assert yaml.safe_load(example.read_text(encoding='utf-8')) == {
        'enabled': False,
        'module': 'mods.mind_spark',
        'network': False,
        'snapshot_exclude': [],
    }


def test_first_load_creates_complete_template(tmp_path):
    directory = tmp_path / 'mind_spark'
    params = load_params(directory)
    assert params == Params()
    assert params.conversation_cooldown_minutes == 12
    assert (params.loop_limit, params.loop_ttl_hours) == (4, 30)
    template = (directory / 'params.yaml').read_text(encoding='utf-8')
    assert yaml.safe_load(template) == asdict(params)
    assert load_params(directory) == params


def test_repeated_load_preserves_personal_settings(tmp_path):
    path = tmp_path / 'params.yaml'
    text = '# 我的设置\nonline_start_hour: 7\nonline_end_hour: 22\nloop_limit: 3\n'
    path.write_text(text, encoding='utf-8')
    expected = Params(online_start_hour=7, online_end_hour=22, loop_limit=3)
    assert load_params(tmp_path) == expected
    assert load_params(tmp_path) == expected
    assert path.read_text(encoding='utf-8') == text


def test_invalid_fields_do_not_discard_valid_settings(tmp_path):
    (tmp_path / 'params.yaml').write_text(
        'online_start_hour: 19\nonline_end_hour: 9\nloop_limit: true\n'
        'loop_ttl_hours: 60\nsilence_hours: 0\nnote_max_attempts: "2"\n'
        'signal_cooldown_hours: 72\nunknown: 1\n', encoding='utf-8'
    )
    assert load_params(tmp_path) == Params(signal_cooldown_hours=72)


@pytest.mark.parametrize('text', ['', '- item\n', 'loop_limit: ['])
def test_bad_yaml_falls_back_without_rewriting(tmp_path, text):
    path = tmp_path / 'params.yaml'
    path.write_text(text, encoding='utf-8')
    assert load_params(tmp_path) == Params()
    assert path.read_text(encoding='utf-8') == text
