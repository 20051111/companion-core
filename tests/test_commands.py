from dataclasses import FrozenInstanceError

import pytest

from app.commands import CommandRegistry, build_default_registry


def test_register_lookup_names_and_membership():
    registry = CommandRegistry()
    assert registry.names() == ()
    assert registry.get("/unknown") is None
    registry.register("/hello", str.upper, admin_only=False, usage="/hello WORD")
    registry.register("/farewell", str.lower, admin_only=True, usage="/farewell WORD")
    assert registry.names() == ("/hello", "/farewell")
    assert "/hello" in registry and "/unknown" not in registry
    spec = registry.get("/hello")
    assert spec.name == "/hello" and spec.handler("abc") == "ABC" and not spec.admin_only
    with pytest.raises(ValueError):
        registry.register("/hello", str.lower, admin_only=True, usage="/hello")
    assert registry.get("/hello") is spec
    with pytest.raises(FrozenInstanceError):
        spec.admin_only = True


def test_default_registry_delegates_admin_snapshot():
    registry = build_default_registry(lambda argument: f"receipt: {argument}")
    spec = registry.get("/snapshot")
    assert registry.names() == ("/snapshot",)
    assert spec.admin_only and spec.usage == "/snapshot [dry]"
    assert spec.handler("dry") == "receipt: dry"
