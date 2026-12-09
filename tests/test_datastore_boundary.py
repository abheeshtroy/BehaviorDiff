"""Only the datastore adapters and observers may name a database.

Everything else reaches a database through engine.datastores.registry, so
adding one is a new adapter module and a registry line, not edits across the
engine. This test fails when a module outside engine/datastores/ and
engine/observers/ names a database or its driver.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path, PurePosixPath

PROJECT_ROOT = Path(__file__).resolve().parent.parent

_NAMES = re.compile(r"postgres|mysql|psycopg|pymysql|mongo|bson|sqlite", re.IGNORECASE)

# Where database-specific code belongs.
_ALLOWED_DIRS = ("engine/datastores/", "engine/observers/")

# Not engine source: the suite itself, and the demo apps the benchmark runs
# (they are apps under test, and are written for a particular database).
_NOT_SOURCE_DIRS = ("tests/", "demo/")
# Vendored or generated trees, wherever they sit.
_SKIPPED_PARTS = {"node_modules", "__pycache__", ".venv", "venv", ".git"}
# Packaging output, skipped only when scanning the disk (git never tracks it).
_BUILD_OUTPUT = {"build", "dist"}

# Modules that may name a database anyway. Keep this short; every entry needs
# its reason.
_ALLOWLIST = {
    # Migrates runs stored before the database surface had a neutral name,
    # when Postgres was the only datastore: it rewrites "postgres" field
    # names and fills database_type with "postgres". It also names SQLite:
    # it keeps the dashboard's saved runs in a SQLite file
    # (~/.behaviordiff/runs.db), the web app's own storage, not a database
    # under test.
    "web/store.py",
    # Rebuilds the benchmark's demo repositories through the demo builder,
    # whose MySQL, MongoDB and SQLite demo apps have their own entry points
    # (build_mysql, build_mongo, build_sqlite).
    "bench/eval.py",
    # The manifest generator writes a database section only for an app that
    # appears to use Postgres. That is a limit on what it generates, not
    # wording: widening it to every adapter would also need the prompt to
    # choose database.type, which is a change of its own.
    "ai/manifest_gen.py",
}


def _tracked_python_files() -> list[str] | None:
    """The .py files git tracks, or None when this is not a git checkout.

    The guard is about the project's source, which is what git tracks. A scan
    of the disk also finds files that are not source: `pip install .` copies
    the package into build/lib/ (so CI, which installs before testing, flagged
    every adapter twice), and a developer's untracked scratch scripts.
    """
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z", "--", "*.py"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            check=True,
            text=True,
        ).stdout
    except (FileNotFoundError, subprocess.CalledProcessError):
        return None
    return [rel for rel in out.split("\0") if rel]


def _source_modules() -> list[str]:
    tracked = _tracked_python_files()
    if tracked is None:
        # Not a git checkout (e.g. an unpacked sdist): scan the disk, skipping
        # build output as well.
        tracked = [
            path.relative_to(PROJECT_ROOT).as_posix()
            for path in PROJECT_ROOT.rglob("*.py")
            if not (_SKIPPED_PARTS | _BUILD_OUTPUT) & set(path.relative_to(PROJECT_ROOT).parts)
            and not any(part.endswith(".egg-info") for part in path.relative_to(PROJECT_ROOT).parts)
        ]
    return sorted(
        rel
        for rel in tracked
        if not rel.startswith(_NOT_SOURCE_DIRS)
        and not _SKIPPED_PARTS & set(PurePosixPath(rel).parts)
        # A tracked file deleted in the working tree is not source any more.
        and (PROJECT_ROOT / rel).is_file()
    )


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
