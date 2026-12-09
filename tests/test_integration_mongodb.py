"""End-to-end MongoDB run against real containers.

Builds demo/orders-api-mongo's repository with the demo builder and runs the
real pipeline over a mongodb-type manifest for bug/stock-inc-as-int64: real
mongod replica sets seeded from seed.json, real app images (whose orders are
written in a transaction), the real MongoObserver and comparator. The int32
stock promoted to int64 must surface as two database findings, each showing
both kinds in its saved evidence; the collections the app creates on its first
write must be observed without being named.

Opt-in, since it pulls images and builds containers:

    BEHAVIORDIFF_INTEGRATION=1 pytest tests/test_integration_mongodb.py
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from engine import pipeline as pipeline_module
from engine.manifest import load_manifest
from engine.pipeline import run_pipeline

pytestmark = pytest.mark.skipif(
    os.environ.get("BEHAVIORDIFF_INTEGRATION") != "1",
    reason="set BEHAVIORDIFF_INTEGRATION=1 to run tests against real Docker containers",
)

BUILDER = Path(__file__).resolve().parent.parent / "demo" / "build_demo_repo.py"


def _build_repo(repo: Path) -> None:
    spec = importlib.util.spec_from_file_location("build_demo_repo_for_mongo", BUILDER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    module.build_mongo(repo)


def test_mongodb_manifest_runs_end_to_end_and_surfaces_a_type_only_change(tmp_path: Path) -> None:
    repo = tmp_path / "app"
    _build_repo(repo)
    manifest_path = tmp_path / "behaviordiff.yaml"
    manifest_path.write_text(
        yaml.safe_dump(
            {
                "app": {"name": "orders-api", "start": "uvicorn app.main:app --host 0.0.0.0 --port 8000",
                        "port": 8000, "healthcheck": "/health"},
                "database": {"type": "mongodb", "seed": "seed.json"},
                "compare": {"base_ref": "main", "target_ref": "bug/stock-inc-as-int64", "repo": "app"},
                "workflows": [
                    {
                        "name": "place-an-order",
                        "steps": [{"method": "POST", "path": "/api/orders",
                                   "body": {"items": [{"sku": "MUG-BLACK", "qty": 1}, {"sku": "HAT-RED", "qty": 2}],
                                            "tags": ["gift"]}}],
                    }
                ],
                "normalize": {"ignore_fields": ["*.created_at", "headers.date"], "calibration_runs": 2},
            }
        )
    )

    with patch.object(pipeline_module, "save_run", return_value="integration-run"):
        events = list(run_pipeline(load_manifest(manifest_path), manifest_path=manifest_path))

    done = events[-1]
    assert done.stage == "done", f"run did not finish: {done.stage}: {done.message}"
    after = [e for e in events if e.stage == "observing_database"][-1]
    assert after.data["datasets"] == ["order_events", "orders", "products"]

    result = done.data["models"]["result"]
    assert result.notices == []
    assert len(result.findings) == 2
    saved = result.model_dump(mode="json")["findings"]
    for finding, stored in zip(result.findings, saved):
        assert finding.database_type == "mongodb"
        assert finding.changed_paths == ["stock"]
        assert type(stored["evidence_base"]["stock"]) is int
        assert set(stored["evidence_target"]["stock"]) == {"$numberLong"}
