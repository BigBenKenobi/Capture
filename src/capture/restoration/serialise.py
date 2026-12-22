"""Plain-data (JSON-ready) conversion for the frozen settings dataclasses.

Loading is deliberately forgiving about *missing* and *unknown* keys, so
settings written by an older or newer version still open, and strict about
*wrong types*, so a damaged file is reported instead of being half-applied.
"""

from __future__ import annotations

from dataclasses import asdict, fields, is_dataclass


class SettingsError(ValueError):
    """Saved settings could not be understood."""


def to_plain(settings) -> dict:
    return asdict(settings)


def from_plain(cls, data, where: str = ""):
    """Build ``cls`` from a dictionary, taking defaults for anything absent.

    A field may carry ``metadata={"kind": ...}`` to describe an optional
    value: ``"dict"``, ``"int"`` or a dataclass type, each of which also
    accepts ``None``.
    """
    label = where or cls.__name__
    if not isinstance(data, dict):
        raise SettingsError(f"{label} should be a group of settings, not {type(data).__name__}.")
    defaults = cls()
    values = {}
    for item in fields(cls):
        if item.name not in data:
            continue
        value, default = data[item.name], getattr(defaults, item.name)
        name = f"{label}.{item.name}"
        kind = item.metadata.get("kind")
        if kind is not None:
            if value is None:
                pass
            elif kind == "dict":
                if not isinstance(value, dict):
                    raise SettingsError(f"{name} should be a group of values.")
            elif kind == "int":
                if not isinstance(value, int) or isinstance(value, bool):
                    raise SettingsError(f"{name} should be a whole number.")
            else:
                value = from_plain(kind, value, name)
        elif is_dataclass(default):
            value = from_plain(type(default), value, name)
        elif isinstance(default, bool):
            if not isinstance(value, bool):
                raise SettingsError(f"{name} should be true or false.")
        elif isinstance(default, int):
            if not isinstance(value, int) or isinstance(value, bool):
                raise SettingsError(f"{name} should be a whole number.")
        elif isinstance(default, float):
            if not isinstance(value, (int, float)) or isinstance(value, bool) or value != value:
                raise SettingsError(f"{name} should be a number.")
            value = float(value)
        elif isinstance(default, str):
            if not isinstance(value, str):
                raise SettingsError(f"{name} should be text.")
        values[item.name] = value
    return cls(**values)
