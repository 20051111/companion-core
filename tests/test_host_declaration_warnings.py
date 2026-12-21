"""A-23: declaration rejection warnings carry a fixed reason token (parse / import).

All fixtures live in tmp_path; no real mods directory and no network are touched.
"""

import logging
import sys
from pathlib import Path

import pytest
import yaml

from app import mod_host
from app.config import load_config

EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.yaml"


def _warnings(caplog, token):
    return [record for record in caplog.records
            if record.name == "app.mod_host" and record.levelno == logging.WARNING
            and token in record.getMessage()]


@pytest.fixture
def make_host(tmp_path, monkeypatch):
    for name in tuple(sys.modules):
        if name == "mods" or name.startswith("mods."):
            monkeypatch.delitem(sys.modules, name)
    config_dir = tmp_path / "config/mods"
    config_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "mods").mkdir(exist_ok=True)

    def build(declarations):
        for name, text in declarations.items():
            (config_dir / f"{name}.yaml").write_text(text, encoding="utf-8")
        raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
        raw.setdefault("mod_host", {})
        raw["mod_host"].update(enabled=True, config_dir="config/mods")
        (tmp_path / "config.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
        cfg = load_config("config.yaml", repo_root=tmp_path)
        return mod_host.ModHost(tmp_path, cfg)

    yield build
    for name in tuple(sys.modules):
        if name == "mods" or name.startswith("mods."):
            del sys.modules[name]


def test_parse_rejection_logs_fixed_reason_token(make_host, monkeypatch, caplog):
    def broken_declaration(name, path):
        raise ValueError("secret parse detail")

    monkeypatch.setattr(mod_host, "_declaration", broken_declaration)
    with caplog.at_level(logging.WARNING, logger="app.mod_host"):
        host = make_host({"broken_parse": yaml.safe_dump({"enabled": True, "module": "mods.x"})})

    assert host.mods() == {}
    records = _warnings(caplog, "reason=parse")
    assert len(records) == 1
    message = records[0].getMessage()
    assert "broken_parse" in message and "ValueError" in message
    assert "secret parse detail" not in caplog.text
    assert not _warnings(caplog, "reason=import")


def test_import_rejection_logs_fixed_reason_token(make_host, tmp_path, caplog):
    package = tmp_path / "mods" / "broken_import"
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text("raise RuntimeError('secret import detail')\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="app.mod_host"):
        host = make_host({"broken_import": yaml.safe_dump({"enabled": True, "module": "mods.broken_import"})})

    assert host.mods() == {}
    records = _warnings(caplog, "reason=import")
    assert len(records) == 1
    message = records[0].getMessage()
    assert "broken_import" in message and "RuntimeError" in message
    assert "secret import detail" not in caplog.text
    assert not _warnings(caplog, "reason=parse")
