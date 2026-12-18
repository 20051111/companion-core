"""C7e：临时声明走真实宿主加载，状态仅写入测试库。"""

import json
import sys
from contextlib import closing
from types import SimpleNamespace

import pytest

from app.config import ModHostCfg
from app.mod_host import ModHost
from tests.test_c4_host_media import local_mods
from tests.test_c7e_state_cleanup import db_path, physical_key, rows


PROBE = '''
handle = None

def bind_state(value):
    global handle
    handle = value
'''


def _config(root, database, *, enabled=True, **flags):
    return SimpleNamespace(
        mod_host=ModHostCfg(enabled=enabled),
        paths=SimpleNamespace(memory_dir=root / 'memory', db_path=database),
        timezone='Asia/Shanghai', **flags,
    )


@pytest.mark.parametrize('enabled, flags', [(False, {'c7e_enabled': True}), (True, {})])
def test_disabled_host_or_default_switch_does_not_inject(tmp_path, local_mods, enabled, flags):
    local_mods('probe', PROBE)
    cfg = _config(tmp_path, tmp_path / 'unused.db', enabled=enabled, **flags)
    with closing(ModHost(tmp_path, cfg)) as host:
        if enabled:
            assert 'probe' in host.mods()
            assert sys.modules['mods.probe'].handle is None
        else:
            assert 'mods.probe' not in sys.modules
        host.bind_settlement_backup(lambda: None)
        assert host._settlement_backup is None
        assert host._daily_settlement is None
    assert not cfg.paths.db_path.exists()


def test_absent_hook_leaves_existing_bindings_alone(tmp_path, local_mods, caplog):
    local_mods('legacy', 'def bind_peer(value):\n    global peer\n    peer = value\n')
    cfg = _config(tmp_path, tmp_path / 'unused.db', c7e_enabled=True)
    with closing(ModHost(tmp_path, cfg)) as host:
        legacy = sys.modules['mods.legacy']
        assert legacy.peer is not None
        assert set(host.mods()) == {'legacy'}
        assert 'bind_state' not in caplog.text
        assert host._daily_settlement is None
    assert not cfg.paths.db_path.exists()


def test_failed_hook_is_sanitized_and_other_bindings_still_work(tmp_path, local_mods, db_path, caplog):
    local_mods('broken', '''
secret = 'sk-' + 'private' * 5

def bind_state(handle):
    raise RuntimeError(secret)

def bind_rules(register):
    global continued
    continued = True
''')
    local_mods('probe', PROBE)
    cfg = _config(tmp_path, db_path, c7e_enabled=True)
    with closing(ModHost(tmp_path, cfg)) as host:
        assert set(host.mods()) == {'broken', 'probe'}
        broken = sys.modules['mods.broken']
        assert broken.continued
        assert 'bind_state' in caplog.text
        assert broken.secret not in caplog.text
        handle = sys.modules['mods.probe'].handle
        assert {name for name in dir(handle) if not name.startswith('_')} == {
            'write_state', 'request_settlement',
        }
        assert handle.write_state('custom', '阶段', {'index': 2}, expires_at=1800000000)
        assert json.loads(rows(db_path)[physical_key('custom', '阶段')]) == {
            'value': {'index': 2}, 'expires_at': 1800000000,
        }
        assert not handle.request_settlement()
        assert host._daily_settlement is None
    assert not handle.write_state('custom', '阶段', 3)
    assert not handle.request_settlement()
