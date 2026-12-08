"""Only the datastore adapters and observers may name a database.

Everything else reaches a database through engine.datastores.registry, so
adding one is a new adapter module and a registry line, not edits across the
engine. This test fails when a module outside engine/datastores/ and
engine/observers/ names a database or its driver.
"""

from __future__ import annotations

import re
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

_NAMES = re.compile(r"postgres|mysql|psycopg|pymysql", re.IGNORECASE)

# Where database-specific code belongs.
_ALLOWED_DIRS = ("engine/datastores/", "engine/observers/")

# Not engine source: the suite itself, and the demo apps the benchmark runs
# (they are apps under test, and are written for a particular database).
_NOT_SOURCE_DIRS = ("tests/", "demo/")
# Vendored or generated trees, wherever they sit.
_SKIPPED_PARTS = {"node_modules", "__pycache__", ".venv", "venv", ".git"}

# Modules that may name a database anyway. Keep this short; every entry needs
# its reason.
_ALLOWLIST = {
    # Migrates runs stored before the database surface had a neutral name,
    # when Postgres was the only datastore: it rewrites "postgres" field
    # names and fills database_type with "postgres".
    "web/store.py",
    # Rebuilds the benchmark's demo repositories through the demo builder,
    # whose MySQL demo app has its own entry point (build_mysql).
    "bench/eval.py",
    # LLM prompt text describing what the engine observes. Rewording a prompt
    # changes what the AI layer produces, which a no-behaviour-change refactor
    # must not do; to be made database-neutral in its own change.
    "ai/intent.py",
    "ai/classifier.py",
    "ai/workflow_gen.py",
    "ai/manifest_gen.py",
}


def _source_modules() -> list[str]:
    modules = []
    for path in PROJECT_ROOT.rglob("*.py"):
        rel = path.relative_to(PROJECT_ROOT).as_posix()
        if rel.startswith(_NOT_SOURCE_DIRS) or _SKIPPED_PARTS & set(path.relative_to(PROJECT_ROOT).parts):
            continue
        modules.append(rel)
    return sorted(modules)


def _names_a_database(rel: str) -> bool:
    return bool(_NAMES.search((PROJECT_ROOT / rel).read_text(encoding="utf-8")))


def test_no_module_outside_the_adapters_and_observers_names_a_database() -> None:
    offenders = [
        rel
        for rel in _source_modules()
        if not rel.startswith(_ALLOWED_DIRS) and rel not in _ALLOWLIST and _names_a_database(rel)
    ]
    assert offenders == [], (
        "these modules name a database or its driver; reach it through "
        f"engine.datastores.registry instead: {offenders}"
    )


def test_every_allowlist_entry_is_still_needed() -> None:
    stale = sorted(rel for rel in _ALLOWLIST if not (PROJECT_ROOT / rel).is_file() or not _names_a_database(rel))
    assert stale == [], f"remove these from the allowlist; they no longer name a database: {stale}"


def test_the_guard_sees_the_engine() -> None:
    # A scan that found nothing would pass vacuously.
    modules = _source_modules()
    assert "engine/orchestrator.py" in modules
    assert "engine/datastores/postgres.py" in modules
    assert "cli.py" in modules
