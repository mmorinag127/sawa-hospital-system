"""Regression tests for CompatFacadeModule live_attrs descriptor and monkeypatch safety."""

from __future__ import annotations

import sys
import types
from unittest.mock import patch

from _pytest.monkeypatch import MonkeyPatch, _is_data_descriptor

from src.services._compat_facade import CompatFacadeModule, install_compat_facade


def _build_synthetic_facade(monkeypatch):
    owner_name = "_synthetic_compat_owner"
    consumer_name = "_synthetic_compat_consumer"
    facade_name = "_synthetic_compat_facade"

    owner = types.ModuleType(owner_name)
    owner._STATE_FLAG = False
    consumer = types.ModuleType(consumer_name)
    consumer._STATE_FLAG = owner._STATE_FLAG
    facade = types.ModuleType(facade_name)
    facade._STATE_FLAG = owner._STATE_FLAG

    for mod_name, mod in ((owner_name, owner), (consumer_name, consumer), (facade_name, facade)):
        monkeypatch.setitem(sys.modules, mod_name, mod)

    install_compat_facade(
        facade_name,
        (owner, consumer),
        live_attrs={"_STATE_FLAG": (owner, "_STATE_FLAG")},
    )
    return facade, owner, consumer


def test_live_attr_descriptor_preserves_attributes_across_monkeypatch_and_mock(monkeypatch):
    facade, owner, consumer = _build_synthetic_facade(monkeypatch)

    assert isinstance(facade, CompatFacadeModule)
    assert isinstance(facade, types.ModuleType)
    assert _is_data_descriptor(type(facade), "_STATE_FLAG")
    assert "_STATE_FLAG" not in object.__getattribute__(facade, "__dict__")

    owner._STATE_FLAG = True
    assert facade._STATE_FLAG is True

    inner = MonkeyPatch()
    inner.setattr(facade, "_STATE_FLAG", False)
    assert facade._STATE_FLAG is False
    assert owner._STATE_FLAG is False
    assert consumer._STATE_FLAG is False
    inner.undo()

    assert hasattr(facade, "_STATE_FLAG")
    assert hasattr(owner, "_STATE_FLAG")
    assert hasattr(consumer, "_STATE_FLAG")
    assert facade._STATE_FLAG is True
    assert owner._STATE_FLAG is True
    assert consumer._STATE_FLAG is True

    with patch.object(facade, "_STATE_FLAG", False):
        assert facade._STATE_FLAG is False
        assert owner._STATE_FLAG is False
        assert consumer._STATE_FLAG is False

    assert hasattr(facade, "_STATE_FLAG")
    assert hasattr(owner, "_STATE_FLAG")
    assert hasattr(consumer, "_STATE_FLAG")
    assert facade._STATE_FLAG is True
    assert owner._STATE_FLAG is True
    assert consumer._STATE_FLAG is True


def test_hospital_facades_preserve_live_attrs_across_monkeypatch_context(tmp_path):
    from src.services import menu_service, order_service, output_builder
    from src.services.menu import state as menu_state
    from src.services.orders import runtime as order_runtime
    from src.services.output import state as output_state

    cases = [
        (menu_service, menu_state, "_MENU_SCHEMA_INITIALIZED", not menu_service._MENU_SCHEMA_INITIALIZED),
        (output_builder, output_state, "OUTPUT_DIR", tmp_path / "outputs"),
        (order_service, order_runtime, "_daily_override_boundary", lambda *_a, **_k: None),
    ]
    for facade, owner, attr, replacement in cases:
        assert _is_data_descriptor(type(facade), attr)
        original = getattr(owner, attr)
        with MonkeyPatch.context() as mp:
            mp.setattr(facade, attr, replacement)
            assert getattr(facade, attr) == replacement
            assert getattr(owner, attr) == replacement
        assert hasattr(facade, attr)
        assert hasattr(owner, attr)
        assert getattr(facade, attr) == original
        assert getattr(owner, attr) == original
