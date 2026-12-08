"""Attach mode: a --*-db-dsn of the wrong kind for database.type is refused before the run."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

import cli
from engine.manifest import parse_manifest


def _manifest(db_type: str) -> Any:
    return parse_manifest(
        {
            "app": {"name": "a", "start": "s", "port": 1, "healthcheck": "/h"},
            "database": {"type": db_type, "seed": "seed.sql"},
            "compare": {"base_ref": "a", "target_ref": "b"},
            "workflows": [{"name": "w", "steps": [{"method": "GET", "path": "/"}]}],
        }
    )


def _main(monkeypatch: pytest.MonkeyPatch, db_type: str, *argv: str) -> tuple[MagicMock, int | None]:
    pipeline = MagicMock(return_value=iter([]))
    monkeypatch.setattr(cli, "load_manifest", lambda path: _manifest(db_type))
    monkeypatch.setattr(cli, "run_pipeline", pipeline)
    monkeypatch.setattr("sys.argv", ["behaviordiff", "manifest.yaml", "--base-url", "http://b", "--target-url", "http://t", *argv])
    try:
        code = cli.main()
    except SystemExit as exc:
        code = exc.code  # type: ignore[assignment]
    return pipeline, code


def test_a_mysql_dsn_for_a_postgres_manifest_is_refused_before_the_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pipeline, code = _main(monkeypatch, "postgres", "--base-db-dsn", "mysql://u:p@h:3306/db")

    assert code == 2
    assert "--base-db-dsn" in capsys.readouterr().err
    pipeline.assert_not_called()


def test_a_postgres_dsn_for_a_mysql_manifest_is_refused_through_the_deprecated_flag_too(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pipeline, code = _main(monkeypatch, "mysql", "--target-pg-dsn", "postgresql://u:p@h:5432/db")

    assert code == 2
    assert "--target-db-dsn" in capsys.readouterr().err
    pipeline.assert_not_called()


def test_matching_dsns_reach_the_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    pipeline, _code = _main(
        monkeypatch,
        "postgres",
        "--base-db-dsn",
        "postgresql://u:p@h:5432/db",
        "--target-db-dsn",
        "host=h dbname=db",
    )

    assert pipeline.call_args.kwargs["base_db_dsn"] == "postgresql://u:p@h:5432/db"
    assert pipeline.call_args.kwargs["target_db_dsn"] == "host=h dbname=db"
