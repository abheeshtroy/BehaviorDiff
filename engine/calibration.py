"""Calibration: learn which observed fields are nondeterministic by measuring them.

Rules in the manifest (ignore_fields, uuid_fields, ...) suppress noise someone
predicted. Calibration suppresses noise that was observed: the workflows run
against each version several times from the same starting state, and any field
whose normalized value differs between those identical runs is
nondeterministic — it cannot be evidence of a behavioral difference between
base and target, so the comparator must not report it.

This module is the pure half of that. It collects per-run observations,
runs normalizer.detect_instability over them per surface, and answers "is this
path unstable?" for the comparator. Standing the versions back up between runs
is the orchestrator's job; deciding when to run is the pipeline's.

Instability is scoped as narrowly as it was measured:

  - HTTP, per (workflow, step_index). Each run of a step is observed as
    {"status": ..., "headers": {...}, "body": ...}, so unstable paths read
    "status", "headers.date", "body.items[0].price".
  - Database, per dataset. Each run's delta for a dataset is observed as
    {"inserted": [...], "deleted": [...], "modified": [...after records...]},
    and an unstable path is reduced to the column it ends in, since a delta's
    record positions mean nothing to the comparator.

A field unstable in one step or dataset is suppressed only there. The unstable
sets of base and target are unioned: noise in either version is noise.
"""

from __future__ import annotations

import re
from typing import Any

import structlog
from pydantic import BaseModel, Field

from engine.manifest import NormalizeConfig
from engine.normalizer import detect_instability
from engine.observers.datastore import DatasetDiff, DBDiff
from engine.observers.http import HttpObservation

log = structlog.get_logger(__name__)

# A database delta path is "<kind>[<record>].<column path>"; the column path is
# what the comparator can act on.
_DELTA_RECORD_PREFIX = re.compile(r"^(?:inserted|deleted|modified)\[\d+\]\.?")


class MeasuredInstability(BaseModel):
    """Field paths shown to vary across identical runs of the same version."""

    # Total runs per version the measurement came from, the comparison run included.
    runs: int = 1
    # workflow name -> step index -> unstable paths in the step's
    # {"status", "headers", "body"} observation.
    http: dict[str, dict[int, set[str]]] = Field(default_factory=dict)
    # dataset -> unstable column paths.
    database: dict[str, set[str]] = Field(default_factory=dict)

    def http_paths(self, workflow: str, step_index: int) -> set[str]:
        return self.http.get(workflow, {}).get(step_index, set())

    def database_columns(self, dataset: str) -> set[str]:
        return self.database.get(dataset, set())

    @property
    def unstable_field_count(self) -> int:
        http = sum(len(paths) for steps in self.http.values() for paths in steps.values())
        return http + sum(len(columns) for columns in self.database.values())


def http_sample(observation: HttpObservation) -> dict[str, Any]:
    """One step's response as calibration sees it: the surface the comparator diffs."""
    return {"status": observation.status_code, "headers": observation.headers, "body": observation.body}


def database_sample(dataset_diff: DatasetDiff) -> dict[str, Any]:
    """One dataset's delta as calibration sees it.

    A modified record is represented by its after values: every run starts from
    the same seed, so the before side is the seed and cannot vary.
    """
    return {
        "inserted": dataset_diff.inserted,
        "deleted": dataset_diff.deleted,
        "modified": [change.after for change in dataset_diff.modified],
    }


class CalibrationSamples:
    """Observations from repeated runs of both versions, one entry per run."""

    def __init__(self) -> None:
        self._http: dict[str, list[list[HttpObservation]]] = {"base": [], "target": []}
        self._database: dict[str, list[DBDiff]] = {"base": [], "target": []}

    @property
    def runs(self) -> int:
        return len(self._http["base"])

    def add_run(
        self,
        base_http: list[HttpObservation],
        target_http: list[HttpObservation],
        base_delta: DBDiff | None = None,
        target_delta: DBDiff | None = None,
    ) -> None:
        """Record one run of the workflows against both versions."""
        self._http["base"].append(list(base_http))
        self._http["target"].append(list(target_http))
        if (base_delta is None) != (target_delta is None):
            raise ValueError("a calibration run needs a database delta for both versions or for neither")
        if base_delta is not None and target_delta is not None:
            self._database["base"].append(base_delta)
            self._database["target"].append(target_delta)

    def measure(self, config: NormalizeConfig) -> MeasuredInstability:
        """Find the fields that varied across runs of the same version, unioned over both versions.

        Each run is normalized with the manifest's rules first (inside
        detect_instability), so a field a rule already handles is never
        counted as measured noise.
        """
        measured = MeasuredInstability(runs=self.runs)
        if self.runs < 2:
            return measured

        for label in ("base", "target"):
            for (workflow, step_index), runs in _group_http(self._http[label]).items():
                if len(runs) != self.runs:
                    raise ValueError(
                        f"calibration: {label} step {workflow}[{step_index}] was observed in "
                        f"{len(runs)} of {self.runs} runs; every run must execute the same steps"
                    )
                unstable = detect_instability(runs, config)
                if unstable:
                    measured.http.setdefault(workflow, {}).setdefault(step_index, set()).update(unstable)

            deltas = self._database[label]
            if not deltas:
                continue
            datasets = sorted({dataset for delta in deltas for dataset in delta.datasets})
            for dataset in datasets:
                runs = [database_sample(delta.datasets.get(dataset, DatasetDiff())) for delta in deltas]
                columns = {_column_of(path) for path in detect_instability(runs, config)}
                columns.discard("")
                if columns:
                    measured.database.setdefault(dataset, set()).update(columns)

        log.info(
            "calibration measured",
            runs=self.runs,
            unstable_http_steps=sum(len(steps) for steps in measured.http.values()),
            unstable_datasets=len(measured.database),
            unstable_fields=measured.unstable_field_count,
        )
        return measured


def _group_http(runs: list[list[HttpObservation]]) -> dict[tuple[str, int], list[dict[str, Any]]]:
    grouped: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for observations in runs:
        for observation in observations:
            grouped.setdefault((observation.workflow, observation.step_index), []).append(
                http_sample(observation)
            )
    return grouped


def _column_of(delta_path: str) -> str:
    return _DELTA_RECORD_PREFIX.sub("", delta_path, count=1)


def _leaves(value: Any, path: str, out: dict[str, Any]) -> None:
    """Flatten to leaf paths, the way detect_instability names them.

    Unlike the normalizer's flattening, an empty container is kept as a leaf
    of its own, so {} vs [] vs a missing key still compare unequal.
    """
    if isinstance(value, dict) and value:
        for key, child in value.items():
            _leaves(child, f"{path}.{key}" if path else str(key), out)
    elif isinstance(value, list) and value:
        for index, child in enumerate(value):
            _leaves(child, f"{path}[{index}]", out)
    else:
        out[path] = value


def _with_ancestors(paths: set[str]) -> set[str]:
    """Each path plus every container path above it.

    detect_instability reports leaves. A container that was empty in one run
    and populated in another shows up as unstable leaves beneath it, so the
    container's own (empty) leaf must count as unstable too.
    """
    covered: set[str] = set()
    for path in paths:
        covered.add(path)
        for index, char in enumerate(path):
            if char in ".[" and index > 0:
                covered.add(path[:index])
    return covered


def differs_outside(base: Any, target: Any, unstable: set[str], prefix: str = "") -> bool:
    """True when base and target still differ once every unstable path is set aside.

    Both values should already be normalized by the manifest's rules. prefix
    names the values' own path in the space the unstable paths were measured
    in ("body" for an HTTP body, "" for a database record).
    """
    covered = _with_ancestors(unstable)
    if unstable and (prefix == "" or any(path.startswith((f"{prefix}.", f"{prefix}[")) for path in unstable)):
        # The values themselves, when empty, sit above every unstable leaf.
        covered.add(prefix)
    base_leaves: dict[str, Any] = {}
    target_leaves: dict[str, Any] = {}
    _leaves(base, prefix, base_leaves)
    _leaves(target, prefix, target_leaves)
    for path in base_leaves.keys() | target_leaves.keys():
        if path in covered:
            continue
        if base_leaves.get(path, _ABSENT) != target_leaves.get(path, _ABSENT):
            return True
    return False


_ABSENT = object()
