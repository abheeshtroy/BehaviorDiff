"""End-to-end MySQL run against real containers.

Builds a two-commit git repository from tests/fixtures/mysql_app — the target
commit stores a new order with a different status — and runs the real
pipeline over a mysql-type manifest: real MySQL containers, seeded from the
fixture's seed.sql, real app images, the real MySQLObserver and comparator.
The one seeded mutation must surface as a database finding, and nothing else.

Opt-in, since it pulls images and builds containers:

    BEHAVIORDIFF_INTEGRATION=1 pytest tests/test_integration_mysql.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from engine import pipeline as pipeline_module
from engine.comparator import ComparisonResult
from engine.manifest import load_manifest
from engine.pipeline import run_pipeline

pytestmark = pytest.mark.skipif(
    os.environ.get("BEHAVIORDIFF_INTEGRATION") != "1",
    reason="set BEHAVIORDIFF_INTEGRATION=1 to run tests against real Docker containers",
)

FIXTURE = Path(__file__).parent / "fixtures" / "mysql_app"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=behaviordiff", "-c", "user.email=behaviordiff@example.invalid", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def _build_repo(repo: Path) -> None:
    shutil.copytree(FIXTURE, repo)
    _git(repo, "init", "--quiet", "--initial-branch=main")
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "-m", "base")
    _git(repo, "checkout", "--quiet", "-b", "bug/pending-status")
    app = repo / "app.py"
    app.write_text(app.read_text().replace('ORDER_STATUS = "confirmed"', 'ORDER_STATUS = "pending"'))
    _git(repo, "commit", "--quiet", "-am", "store new orders as pending")


def test_mysql_manifest_runs_end_to_end_and_surfaces_the_seeded_mutation(tmp_path: Path) -> None:
    repo = tmp_path / "app"
    _build_repo(repo)
    manifest_path = repo / "behaviordiff.yaml"
    manifest_path.write_text(
        yaml.safe_dump(
            {
                "app": {"name": "mysql-fixture", "start": "python app.py", "port": 8000, "healthcheck": "/health"},
                "database": {"type": "mysql", "seed": "seed.sql", "observe_datasets": ["orders"]},
                "compare": {"base_ref": "main", "target_ref": "bug/pending-status", "repo": "."},
                "workflows": [
                    {
                        "name": "place-order",
                        "steps": [{"method": "POST", "path": "/orders", "body": {"item": "gizmo"}}],
                    }
                ],
            }
        )
    )

    with patch.object(pipeline_module, "save_run", return_value="integration-run"):
        events = list(run_pipeline(load_manifest(manifest_path), manifest_path=manifest_path))

    stages = [event.stage for event in events]
    assert "database_observation_skipped" not in stages, stages
    assert stages.count("observing_database") == 2, stages
    done = events[-1]
    assert done.stage == "done", f"run did not finish: {done.stage}: {done.message}"
    result = done.data["models"]["result"]
    assert isinstance(result, ComparisonResult)

    [finding] = result.findings
    assert finding.category == "database"
    assert finding.database_type == "mysql"
    assert result.metadata.database_type == "mysql"
    assert finding.severity == "changed"
    assert "orders" in finding.summary
    assert finding.evidence_base["status"] == "confirmed"
    assert finding.evidence_target["status"] == "pending"
    assert finding.evidence_base["item"] == finding.evidence_target["item"] == "gizmo"
