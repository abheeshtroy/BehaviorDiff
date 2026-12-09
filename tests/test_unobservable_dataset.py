"""A dataset named in observe_datasets that can't be observed fails the run cleanly, on every adapter.

A table without a primary key (or, on MongoDB, a view: no documents of its
own) is a problem with the manifest or the app's schema, not a bug: the
pipeline ends with an expected error naming it, and the CLI prints its
"Error: ..." line and exits 2, with no traceback.

Each adapter's real observer runs against a stand-in: the Postgres, MySQL and
MongoDB drivers are mocked, and SQLite reads a real file on this host (an
attach-mode dsn), so nothing here needs Docker.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest.mock import MagicMock, patch

import pytest

import cli
from engine import pipeline as pipeline_module
from engine.manifest import Manifest, parse_manifest
from engine.observers import mongodb as mongo_observer
from engine.observers import mysql as mysql_observer
from engine.observers import postgres as pg_observer
from engine.orchestrator import RunHandles
from engine.pipeline import run_pipeline


def _cursor(*, fetchall: list[Any] | None = None, fetchone: Any = None) -> MagicMock:
    cursor = MagicMock()
    cursor.__enter__.return_value = cursor
    cursor.__exit__.return_value = False
    cursor.fetchall.return_value = fetchall or []
    cursor.fetchone.return_value = fetchone
    return cursor


def _connection(*cursors: MagicMock) -> MagicMock:
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.__exit__.return_value = False
    conn.cursor.side_effect = list(cursors)
    return conn


def _postgres(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    # No primary key columns, then the catalog: a base table.
    monkeypatch.setattr(
        pg_observer.psycopg, "connect",
        lambda dsn: _connection(_cursor(fetchall=[]), _cursor(fetchone=("BASE TABLE",))),
    )
    return "postgresql://u:p@localhost:5433/shop"


def _mysql(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    monkeypatch.setattr(
        mysql_observer.pymysql, "connect",
        lambda **kwargs: _connection(_cursor(fetchall=[]), _cursor(fetchone={"TABLE_TYPE": "BASE TABLE"})),
    )
    return "mysql://u:p@localhost:3307/shop"


def _sqlite(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    path = tmp_path / "app.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("CREATE TABLE audit_log (entry TEXT); INSERT INTO audit_log VALUES ('seeded');")
    conn.close()
    return f"sqlite:///{path}"


def _mongodb(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    # MongoDB keys every document by _id; what it can't observe is a view.
    monkeypatch.setattr(mongo_observer, "MongoClient", MagicMock())
    monkeypatch.setattr(mongo_observer, "_collection_types", lambda db: {"audit_log": "view"})
    return "mongodb://localhost:27018/shop"


ADAPTERS: dict[str, tuple[Callable[[pytest.MonkeyPatch, Path], str], str]] = {
    "postgres": (_postgres, r"table 'audit_log' has no primary key.*Add a primary key to 'audit_log'"),
    "mysql": (_mysql, r"table 'audit_log' has no primary key.*Add a primary key to 'audit_log'"),
    "sqlite": (_sqlite, r"table 'audit_log' has no declared primary key.*Declare a PRIMARY KEY on 'audit_log'"),
    "mongodb": (_mongodb, r"'audit_log' is a view, not a collection.*remove it from observe_datasets"),
}


def _manifest(db_type: str) -> Manifest:
    return parse_manifest(
        {
            "app": {"name": "shop", "start": "s", "port": 8000, "healthcheck": "/health"},
            "database": {
                "type": db_type,
                "seed": "seed.json" if db_type == "mongodb" else "seed.sql",
                "observe_datasets": ["audit_log"],
            },
            "compare": {"base_ref": "main", "target_ref": "fix"},
            "workflows": [{"name": "w", "steps": [{"method": "GET", "path": "/health"}]}],
            "normalize": {"calibration_runs": 1},
        }
    )


@pytest.fixture(params=sorted(ADAPTERS))
def adapter(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[tuple[str, str]]:
    """(database type, the message expected) with the orchestrator standing in for Docker."""
    db_type = request.param
    setup, message = ADAPTERS[db_type]
    dsn = setup(monkeypatch, tmp_path)
    orchestrator = MagicMock()
    orchestrator.return_value.start.return_value = RunHandles(
        base_url="http://base.local", target_url="http://target.local",
        base_database_dsn=dsn, target_database_dsn=dsn,
    )
    with (
        patch.object(pipeline_module, "Orchestrator", orchestrator),
        patch.object(pipeline_module, "run_workflows", MagicMock(side_effect=AssertionError("no workflow runs"))),
        patch.object(pipeline_module, "save_run", MagicMock(side_effect=AssertionError("nothing is saved"))),
    ):
        yield db_type, message
    orchestrator.return_value.cleanup.assert_called()


def test_the_pipeline_ends_with_an_expected_error_naming_the_dataset(adapter: tuple[str, str]) -> None:
    db_type, message = adapter

    events = list(run_pipeline(_manifest(db_type)))

    error = events[-1]
    assert error.stage == "error"
    assert error.data["expected"] is True
    assert error.data["error_type"] == "UnobservableDatasetError"
    assert "audit_log" in error.data["error"]
    assert re.search(message, error.data["error"]), error.data["error"]


def test_the_cli_prints_an_error_line_and_exits_2_without_a_traceback(
    adapter: tuple[str, str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db_type, message = adapter
    monkeypatch.setattr(cli, "load_manifest", lambda path: _manifest(db_type))
    monkeypatch.setattr("sys.argv", ["behaviordiff", "behaviordiff.yaml"])

    code = cli.main()

    err = capsys.readouterr().err
    assert code == 2
    assert "Traceback" not in err
    lines = [line for line in err.splitlines() if line.startswith("Error: ")]
    assert len(lines) == 1, err
    assert re.search(message, lines[0]), lines[0]
