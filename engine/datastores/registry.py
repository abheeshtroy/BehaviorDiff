"""The datastore adapters the engine can run, by manifest database.type.

This is the only place that lists them. Adapters are imported on first use:
the manifest validates database.type against adapter_names() while it is
itself being imported by the observers an adapter depends on.
"""

from __future__ import annotations

import importlib

from engine.datastores.base import DatastoreAdapter

# database.type -> "module:Class". Adding a datastore is one line here plus
# its module in engine/datastores/ (see CONTRIBUTING.md).
_BUILTIN: dict[str, str] = {
    "postgres": "engine.datastores.postgres:PostgresAdapter",
    "mysql": "engine.datastores.mysql:MySQLAdapter",
    "mongodb": "engine.datastores.mongodb:MongoAdapter",
    "sqlite": "engine.datastores.sqlite:SqliteAdapter",
}

_loaded: dict[str, DatastoreAdapter] = {}
# Adapters registered at runtime (tests); they take precedence over _BUILTIN.
_registered: dict[str, DatastoreAdapter] = {}


def adapter_names() -> list[str]:
    """Every database.type the engine supports, in registration order."""
    return [*_BUILTIN, *(name for name in _registered if name not in _BUILTIN)]


def get_adapter(name: str) -> DatastoreAdapter:
    """The adapter for one database.type; KeyError naming the supported types if there is none."""
    if name in _registered:
        return _registered[name]
    if name not in _BUILTIN:
        raise KeyError(f"unsupported database type {name!r}; supported: {', '.join(adapter_names())}")
    if name not in _loaded:
        module_name, _, class_name = _BUILTIN[name].partition(":")
        adapter = getattr(importlib.import_module(module_name), class_name)()
        if adapter.name != name:
            raise RuntimeError(f"adapter {_BUILTIN[name]} is named {adapter.name!r}, registered as {name!r}")
        _loaded[name] = adapter
    return _loaded[name]


def register_adapter(adapter: DatastoreAdapter) -> None:
    """Make an adapter available under adapter.name. For tests and extensions."""
    _registered[adapter.name] = adapter


def unregister_adapter(name: str) -> None:
    """Undo register_adapter; a name that was never registered is ignored."""
    _registered.pop(name, None)
