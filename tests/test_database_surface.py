"""The database surface is named neutrally; the concrete engine rides in database_type.

Covers every producer and consumer of that split outside the frontend: the
comparator labels findings and the run, the HTML report badges by engine, the
CLI's renamed DSN flags (and their deprecated aliases), and the benchmark's
optional per-engine expectations.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

import cli
from engine.comparator import Finding, compare
from engine.manifest import NormalizeConfig
from engine.observers.datastore import DBDiff, DatasetDiff
from engine.report import render_report

ROOT = Path(__file__).resolve().parent.parent


def _diff() -> DBDiff:
    return DBDiff(
        datasets={"orders": DatasetDiff(inserted=[{"id": 2, "status": "pending"}])},
        key_fields={"orders": ["id"]},
    )


def _compare(**kwargs: Any):
    return compare(
        http_diffs=[],
        outbound_diff=None,
        normalize_config=NormalizeConfig(),
        total_workflows=1,
        total_steps=1,
        duration_seconds=0.1,
        **kwargs,
    )


# -- comparator -----------------------------------------------------------------


@pytest.mark.parametrize("database_type", ["postgres", "mysql"])
def test_database_findings_are_neutral_and_carry_their_engine(database_type: str) -> None:
    result = _compare(database_diff=_diff(), database_type=database_type)

    [finding] = result.findings
    assert finding.category == "database"
    assert finding.database_type == database_type
    assert result.metadata.database_type == database_type


def test_a_run_without_a_database_has_no_database_type() -> None:
    result = _compare(database_diff=None)

    assert result.metadata.database_type is None


def test_a_database_diff_without_its_engine_fails_loudly() -> None:
    with pytest.raises(ValueError, match="database_type"):
        _compare(database_diff=_diff())


def test_non_database_findings_have_no_database_type() -> None:
    finding = Finding(category="http", summary="GET /: status 200 -> 500", severity="changed")

    assert finding.database_type is None


# -- report -----------------------------------------------------------------------


def test_report_groups_database_findings_and_badges_the_engine() -> None:
    result = _compare(database_diff=_diff(), database_type="mysql").model_dump()

    html = render_report(result)

    assert 'id="database"' in html
    assert '<span class="badge category">database</span>' in html
    assert '<span class="badge database-type">MySQL</span>' in html
    assert "Other / uncategorized" not in html


# -- CLI --------------------------------------------------------------------------


class _Stop(Exception):
    """Raised by the fake pipeline once it has recorded what the CLI passed."""


@pytest.fixture
def manifest_path(tmp_path: Path) -> Path:
    path = tmp_path / "behaviordiff.yaml"
    path.write_text(
        "app: {name: a, start: run, port: 8000, healthcheck: /health}\n"
        "compare: {base_ref: main, target_ref: b, repo: .}\n"
        "workflows: [{name: w, steps: [{method: GET, path: /health}]}]\n"
    )
    return path


def _run_cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def fake_pipeline(manifest: Any, **kwargs: Any):
        seen.update(kwargs)
        raise _Stop
        yield  # pragma: no cover - makes this a generator like the real one

    monkeypatch.setattr(cli, "run_pipeline", fake_pipeline)
    monkeypatch.setattr("sys.argv", ["behaviordiff", *argv])
    with pytest.raises(_Stop):
        cli.main()
    return seen


def test_cli_passes_the_new_db_dsn_flags(monkeypatch: pytest.MonkeyPatch, manifest_path: Path) -> None:
    seen = _run_cli(
        monkeypatch, str(manifest_path), "--base-db-dsn", "mysql://b", "--target-db-dsn", "mysql://t"
    )

    assert seen["base_db_dsn"] == "mysql://b"
    assert seen["target_db_dsn"] == "mysql://t"


def test_cli_deprecated_pg_dsn_flags_still_work(monkeypatch: pytest.MonkeyPatch, manifest_path: Path) -> None:
    seen = _run_cli(
        monkeypatch, str(manifest_path), "--base-pg-dsn", "postgresql://b", "--target-pg-dsn", "postgresql://t"
    )

    assert seen["base_db_dsn"] == "postgresql://b"
    assert seen["target_db_dsn"] == "postgresql://t"


def test_cli_rejects_old_and_new_flags_that_disagree(
    monkeypatch: pytest.MonkeyPatch, manifest_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["behaviordiff", str(manifest_path), "--base-db-dsn", "a", "--base-pg-dsn", "b"])

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 2
    assert "disagree" in capsys.readouterr().err


def test_cli_hides_the_deprecated_flags_from_help(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["behaviordiff", "--help"])

    with pytest.raises(SystemExit):
        cli.main()

    out = capsys.readouterr().out
    assert "--base-db-dsn" in out
    assert "--base-pg-dsn" not in out


# -- benchmark ----------------------------------------------------------------------


@pytest.fixture(scope="module")
def bench() -> Any:
    spec = importlib.util.spec_from_file_location("bench_eval", ROOT / "bench" / "eval.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Dataclasses resolve their module through sys.modules while the class body runs.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _record_inserted(database_type: str) -> Finding:
    return Finding(
        category="database", summary="record inserted into orders", severity="added", database_type=database_type
    )


def test_bench_expectation_with_an_engine_only_matches_that_engine(bench: Any) -> None:
    expected = bench._parse_expected(
        {"surface": "database", "type": "record_inserted", "database_type": "mysql"}, "case", 0
    )

    assert expected.fits(_record_inserted("mysql"))
    assert not expected.fits(_record_inserted("postgres"))


def test_bench_expectation_without_an_engine_matches_any(bench: Any) -> None:
    expected = bench._parse_expected({"surface": "database", "type": "record_inserted"}, "case", 0)

    assert expected.fits(_record_inserted("mysql"))
    assert expected.fits(_record_inserted("postgres"))


@pytest.mark.parametrize(
    ("item", "message"),
    [
        ({"surface": "http", "type": "status_change", "database_type": "mysql"}, "only applies"),
        ({"surface": "database", "type": "record_inserted", "database_type": "oracle"}, "must be one of"),
        ({"surface": "postgres", "type": "record_inserted"}, "'surface' must be one of"),
    ],
)
def test_bench_rejects_bad_database_expectations(bench: Any, item: dict[str, Any], message: str) -> None:
    with pytest.raises(bench.BenchError, match=message):
        bench._parse_expected(item, "case", 0)


def test_bench_spec_loads_with_the_neutral_surface(bench: Any) -> None:
    cases = bench.load_spec(bench.DEFAULT_SPEC)

    database_entries = [e for c in cases for e in c.expected if e.surface == "database"]
    assert database_entries
    assert all(e.database_type is not None for e in database_entries)
