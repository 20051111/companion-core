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
    assert params.fact_scan_seconds == 300
    assert params.fact_window_hours == 24
    assert params.fact_followup_enabled is False
    assert params.fact_followup_cooldown_hours == 24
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
    assert load_params(tmp_path).fact_followup_enabled is False
    assert path.read_text(encoding='utf-8') == text


@pytest.mark.parametrize('window', [1, 48])
def test_fact_settings_override_defaults(tmp_path, window):
    (tmp_path / 'params.yaml').write_text(
        f'fact_scan_seconds: 600\nfact_window_hours: {window}\n'
        'fact_followup_enabled: true\nfact_followup_cooldown_hours: 72\n',
        encoding='utf-8',
    )
    assert load_params(tmp_path) == Params(
        fact_scan_seconds=600, fact_window_hours=window,
        fact_followup_enabled=True, fact_followup_cooldown_hours=72,
    )


@pytest.mark.parametrize(('window', 'enabled'), [('0', '1'), ('49', '"true"'), ('true', 'null')])
def test_invalid_fact_settings_fall_back_individually(tmp_path, window, enabled):
    (tmp_path / 'params.yaml').write_text(
        f'fact_window_hours: {window}\nfact_followup_enabled: {enabled}\n'
        'fact_scan_seconds: 600\nfact_followup_cooldown_hours: true\n',
        encoding='utf-8',
    )
    params = load_params(tmp_path)
    assert params == Params(fact_scan_seconds=600)
    assert params.fact_followup_enabled is False


def test_invalid_scan_interval_preserves_followup_settings(tmp_path):
    (tmp_path / 'params.yaml').write_text(
        'fact_scan_seconds: 0\nfact_followup_enabled: true\nfact_followup_cooldown_hours: 0\n',
        encoding='utf-8',
    )
    assert load_params(tmp_path) == Params(fact_followup_enabled=True)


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
