"""Compatibility facade module helper for decomposed service modules."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any, Iterable, Mapping

_INTERNAL_ATTRS = frozenset({"_facade_live", "_facade_targets", "_facade_submodules"})
_IMMUTABLE_EQUALITY_TYPES = (bool, int, float, str, bytes, Path, tuple, frozenset)


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


class CompatFacadeModule(types.ModuleType):
    """Module subclass that propagates monkeypatches across decomposed submodules."""

    def __getattr__(self, name: str) -> Any:
        live = object.__getattribute__(self, "_facade_live")
        if name in live:
            owner, attr = live[name]
            return getattr(owner, attr)
        raise AttributeError(f"module {self.__name__!r} has no attribute {name!r}")

    def __dir__(self) -> list[str]:
        own = object.__getattribute__(self, "__dict__").keys()
        live = object.__getattribute__(self, "_facade_live").keys()
        return sorted((set(own) | set(live)) - _INTERNAL_ATTRS)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in _INTERNAL_ATTRS:
            object.__setattr__(self, name, value)
            return
        if _is_dunder(name):
            super().__setattr__(name, value)
            return
        live = object.__getattribute__(self, "_facade_live")
        targets = object.__getattribute__(self, "_facade_targets")
        if name in live:
            owner, attr = live[name]
            setattr(owner, attr, value)
        else:
            super().__setattr__(name, value)
        seen: set[tuple[int, str]] = set()
        for mod, target_attr in targets.get(name, ()):
            key = (id(mod), target_attr)
            if key not in seen:
                seen.add(key)
                setattr(mod, target_attr, value)
        for mod in object.__getattribute__(self, "_facade_submodules"):
            mod_dict = object.__getattribute__(mod, "__dict__")
            if name in mod_dict and (id(mod), name) not in seen:
                seen.add((id(mod), name))
                setattr(mod, name, value)

    def __delattr__(self, name: str) -> None:
        if _is_dunder(name) or name in _INTERNAL_ATTRS:
            super().__delattr__(name)
            return
        live = object.__getattribute__(self, "_facade_live")
        targets = object.__getattribute__(self, "_facade_targets")
        if name in live:
            owner, attr = live[name]
            delattr(owner, attr)
        else:
            super().__delattr__(name)
        seen: set[tuple[int, str]] = set()
        for mod, target_attr in targets.get(name, ()):
            key = (id(mod), target_attr)
            if key not in seen and hasattr(mod, target_attr):
                seen.add(key)
                delattr(mod, target_attr)
        for mod in object.__getattribute__(self, "_facade_submodules"):
            mod_dict = object.__getattribute__(mod, "__dict__")
            if name in mod_dict and (id(mod), name) not in seen:
                seen.add((id(mod), name))
                delattr(mod, name)


def install_compat_facade(
    module_name: str,
    submodules: Iterable[types.ModuleType],
    live_attrs: Mapping[str, tuple[types.ModuleType, str]] | None = None,
    extra_targets: Mapping[str, Iterable[tuple[types.ModuleType, str]]] | None = None,
) -> CompatFacadeModule:
    """Install CompatFacadeModule in-place on an already-imported service facade."""
    module = sys.modules[module_name]
    mods = tuple(dict.fromkeys(submodules))
    live = dict(live_attrs or {})
    facade_dict = object.__getattribute__(module, "__dict__")

    targets: dict[str, list[tuple[types.ModuleType, str]]] = {}
    if extra_targets:
        for attr, dests in extra_targets.items():
            targets[attr] = list(dests)

    candidate_names = {
        name for name in facade_dict.keys() if not _is_dunder(name) and name not in _INTERNAL_ATTRS
    } | set(live.keys())

    for name in candidate_names:
        dests = targets.setdefault(name, [])
        if name in live:
            owner, owner_attr = live[name]
            if (owner, owner_attr) not in dests:
                dests.append((owner, owner_attr))
        facade_val = (
            getattr(live[name][0], live[name][1]) if name in live else facade_dict.get(name)
        )
        for sub in mods:
            sub_dict = object.__getattribute__(sub, "__dict__")
            if name not in sub_dict:
                continue
            sub_val = sub_dict[name]
            matched = (
                name in live
                or sub_val is facade_val
                or (
                    isinstance(facade_val, _IMMUTABLE_EQUALITY_TYPES)
                    and type(sub_val) is type(facade_val)
                    and sub_val == facade_val
                )
            )
            if matched and (sub, name) not in dests:
                dests.append((sub, name))

    for name in live:
        facade_dict.pop(name, None)

    object.__setattr__(module, "_facade_live", live)
    object.__setattr__(
        module,
        "_facade_targets",
        {name: tuple(dests) for name, dests in targets.items() if dests},
    )
    object.__setattr__(module, "_facade_submodules", mods)
    module.__class__ = CompatFacadeModule
    return module  # type: ignore[return-value]
