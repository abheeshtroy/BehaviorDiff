"""Runs stored before the database surface was renamed still load and render.

tests/fixtures/legacy_run_postgres_v0.json is a real shop-api run as the store
held it before the rename: category "postgres", noise_summary.postgres_suppressed
and observing_postgres events. It is written into the runs table exactly as the
old code wrote it, then read back through get_run() — the one place the old
names are translated.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from ai.classifier import ClassificationResult
from engine.comparator import ComparisonResult
from engine.report import render_report
from web.api import app
from web.store import _connect, _upgrade_legacy_names, get_run, list_runs, save_run

FIXTURE = Path(__file__).parent / "fixtures" / "legacy_run_postgres_v0.json"


@pytest.fixture
def legacy() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text())


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "runs.db"


def _insert_as_old_code_did(db_path: Path, legacy: dict[str, Any]) -> str:
    """Write the row the way the pre-rename save_run did, postgres_suppressed included."""
    result = legacy["result"]
    noise = result["noise_summary"]
    conn = _connect(db_path)
    try:
        conn.execute(
            """INSERT INTO runs
               (id, manifest_path, app_name, status, created_at, duration_seconds,
                total_findings, total_suppressed, total_workflows, total_steps,
                result_json, intent_json, classification_json, events_json)
               VALUES (?, ?, ?, 'completed', '2026-11-30T19:56:06+00:00', ?, ?, ?, ?, ?, ?, NULL, ?, ?)""",
            (
                "legacy000001",
                legacy["manifest_path"],
                legacy["app_name"],
                result["metadata"]["duration_seconds"],
                len(result["findings"]),
                noise["http_suppressed"] + noise["postgres_suppressed"],
                result["metadata"]["total_workflows"],
                result["metadata"]["total_steps"],
                json.dumps(result),
                json.dumps(legacy["classification"]),
                json.dumps(legacy["events"]),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return "legacy000001"


def test_fixture_is_in_the_old_format(legacy: dict[str, Any]) -> None:
    # Guards the fixture itself: if it were ever "fixed" to the new names, every
    # test below would pass without exercising the translation at all.
    assert {f["category"] for f in legacy["result"]["findings"]} == {"postgres", "outbound"}
    assert "postgres_suppressed" in legacy["result"]["noise_summary"]
    assert "observing_postgres" in [e["stage"] for e in legacy["events"]]


def test_legacy_run_loads_with_neutral_names(db_path: Path, legacy: dict[str, Any]) -> None:
    run = get_run(_insert_as_old_code_did(db_path, legacy), db_path=db_path)
    assert run is not None

    findings = run["result"]["findings"]
    database = [f for f in findings if f["category"] == "database"]
    assert len(database) == 1
    assert database[0]["database_type"] == "postgres"
    assert all(f["category"] != "postgres" for f in findings)
    assert [f.get("database_type") for f in findings if f["category"] == "outbound"] == [None]

    assert run["result"]["noise_summary"] == {"http_suppressed": 2, "database_suppressed": 1}
    assert run["result"]["metadata"]["database_type"] == "postgres"

    stages = [e["stage"] for e in run["events"]]
    assert stages.count("observing_database") == 2
    assert not any("postgres" in stage for stage in stages)
    snapshots = [e for e in run["events"] if e["stage"] == "observing_database"]
    assert [e["data"]["database_type"] for e in snapshots] == ["postgres", "postgres"]
    assert [e["data"]["phase"] for e in snapshots] == ["before", "after"]


def test_legacy_run_validates_against_the_current_models(db_path: Path, legacy: dict[str, Any]) -> None:
    run = get_run(_insert_as_old_code_did(db_path, legacy), db_path=db_path)
    assert run is not None

    result = ComparisonResult.model_validate(run["result"])
    ClassificationResult.model_validate(run["classification"])
    assert result.noise_summary.total_suppressed == 3
    assert result.findings[0].database_type == "postgres"


def test_legacy_run_renders_as_a_report(db_path: Path, legacy: dict[str, Any]) -> None:
    run = get_run(_insert_as_old_code_did(db_path, legacy), db_path=db_path)

    html = render_report(run)

    assert 'id="database"' in html
    assert '<span class="badge database-type">Postgres</span>' in html
    assert "Other / uncategorized" not in html


def test_legacy_run_is_served_translated_by_the_api(db_path: Path, legacy: dict[str, Any]) -> None:
    run_id = _insert_as_old_code_did(db_path, legacy)
    with (
        patch("web.api.get_run", lambda rid, **kw: get_run(rid, db_path=db_path)),
        patch("web.api.list_runs", lambda **kw: list_runs(db_path=db_path, **kw)),
    ):
        client = TestClient(app)
        detail = client.get(f"/api/runs/{run_id}").json()
        listing = client.get("/api/runs").json()

    assert detail["result"]["findings"][0]["category"] == "database"
    assert detail["result"]["noise_summary"]["database_suppressed"] == 1
    assert listing[0]["total_suppressed"] == 3


def test_translation_is_idempotent_and_leaves_current_runs_alone(
    db_path: Path, legacy: dict[str, Any]
) -> None:
    once = _upgrade_legacy_names(copy.deepcopy({"result": legacy["result"], "events": legacy["events"]}))
    twice = _upgrade_legacy_names(copy.deepcopy(once))
    assert once == twice

    current = {
        "findings": [
            {"category": "database", "database_type": "mysql", "summary": "row inserted into orders", "severity": "added"}
        ],
        "noise_summary": {"http_suppressed": 0, "database_suppressed": 0},
        "metadata": {"total_workflows": 1, "total_steps": 1, "duration_seconds": 1.0, "database_type": "mysql"},
    }
    run_id = save_run(
        manifest_path="m.yaml",
        app_name="a",
        result=copy.deepcopy(current),
        events=[{"stage": "observing_database", "message": "", "timestamp": 1.0, "data": {"database_type": "mysql"}}],
        db_path=db_path,
    )
    run = get_run(run_id, db_path=db_path)
    assert run is not None
    assert run["result"] == current
    assert run["events"][0]["data"] == {"database_type": "mysql"}


def test_legacy_dsn_keys_in_event_data_are_renamed() -> None:
    run = _upgrade_legacy_names(
        {
            "result": None,
            "events": [
                {"stage": "environments_ready", "data": {"base_postgres_dsn": "b", "target_postgres_dsn": "t"}},
                {"stage": "postgres_observation_skipped", "data": {"reason": "a dsn is missing"}},
            ],
        }
    )

    assert run["events"][0]["data"] == {"base_database_dsn": "b", "target_database_dsn": "t"}
    assert run["events"][1]["stage"] == "database_observation_skipped"
