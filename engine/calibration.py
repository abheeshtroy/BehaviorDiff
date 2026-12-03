"""Calibration: learn which observed fields are nondeterministic by measuring them.

Rules in the manifest (ignore_fields, uuid_fields, ...) suppress noise someone
predicted. Calibration suppresses noise that was observed: the workflows run
against each version several times from the same starting state, and any field
whose normalized value differs between those identical runs is
nondeterministic — it cannot be evidence of a behavioral difference between
base and target, so the comparator must not report it.

This module is the pure half of that. It collects per-run observations,
measures what varied between them per surface, and answers "is this path
unstable?" for the comparator. Standing the versions back up between runs
is the orchestrator's job; deciding when to run is the pipeline's.

Instability is scoped as narrowly as it was measured:

  - HTTP, per (workflow, step_index). Each run of a step is observed as
    {"status": ..., "headers": {...}, "body": ...}, so unstable paths read
    "status", "headers.date", "body.items[0].price".
  - Database, per dataset. Each later run's delta is matched against run 1's
    with the same identity-aware matcher the comparison uses
    (observers/datastore.match_deltas), so record order and freshly generated
    ids never make a column look unstable. A changed path is reduced to the
    column it starts at; a record one run has and the other doesn't makes
    every column it holds unstable.

A field unstable in one step or dataset is suppressed only there. The unstable
sets of base and target are unioned: noise in either version is noise.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

import structlog
from pydantic import BaseModel, Field

from engine.manifest import NormalizeConfig
from engine.identity import Identity, Noise, kind_of, record_kinds
from engine.normalizer import detect_instability
from engine.observers.datastore import DBDiff, match_deltas
from engine.observers.http import HttpObservation

log = structlog.get_logger(__name__)


class PathKinds(BaseModel):
    """Per version, the kinds of value seen at each unstable path where it differed."""

    base: dict[str, set[str]] = Field(default_factory=dict)
    target: dict[str, set[str]] = Field(default_factory=dict)

    def add(self, label: str, kinds: dict[str, set[str]]) -> None:
        mine = self.base if label == "base" else self.target
        for path, seen in kinds.items():
            mine.setdefault(path, set()).update(seen)


class MeasuredInstability(BaseModel):
    """Field paths shown to vary across identical runs of the same version."""

    # Total runs per version the measurement came from, the comparison run included.
    runs: int = 1
    # workflow name -> step index -> unstable paths in the step's
    # {"status", "headers", "body"} observation.
    http: dict[str, dict[int, set[str]]] = Field(default_factory=dict)
    # dataset -> unstable column paths.
    database: dict[str, set[str]] = Field(default_factory=dict)
    # dataset -> per version, column -> kinds of value seen where it varied.
    # Calibration only excuses differences of the kind it observed.
    database_kinds: dict[str, PathKinds] = Field(default_factory=dict)

    def http_paths(self, workflow: str, step_index: int) -> set[str]:
        return self.http.get(workflow, {}).get(step_index, set())

    def database_columns(self, dataset: str) -> set[str]:
        return self.database.get(dataset, set())

    def database_noise(self, dataset: str) -> Noise:
        kinds = self.database_kinds.get(dataset, PathKinds())
        return Noise(self.database_columns(dataset), [kinds.base, kinds.target])

    @property
    def unstable_field_count(self) -> int:
        http = sum(len(paths) for steps in self.http.values() for paths in steps.values())
        return http + sum(len(columns) for columns in self.database.values())


def http_sample(observation: HttpObservation) -> dict[str, Any]:
    """One step's response as calibration sees it: the surface the comparator diffs."""
    return {"status": observation.status_code, "headers": observation.headers, "body": observation.body}


def column_of(path: str) -> str:
    """The column a record-relative path starts at: "meta.tags[0]" -> "meta"."""
    return re.split(r"[.\[]", path, maxsplit=1)[0]


def _leaf_paths(value: Any, path: str = "") -> list[tuple[str, Any]]:
    if isinstance(value, dict):
        return [p for k, c in value.items() for p in _leaf_paths(c, f"{path}.{k}" if path else str(k))]
    return [(path, value)]


def unstable_columns(
    deltas: list[DBDiff], config: NormalizeConfig, fixed: Iterable[str] = frozenset()
) -> dict[str, Noise]:
    """Database calibration: match each later run to run 1, collect columns that differ.

    Each dataset's columns come back as a Noise carrying the kinds of value
    this version showed in them where they differed; a record one run has
    and the other doesn't shows "absent" beside its values' kinds.
    """
    result: dict[str, dict[str, set[str]]] = {}
    for later in deltas[1:]:
        diff, _ = match_deltas(deltas[0], later, Identity(config, fixed))
        for ds, dd in diff.datasets.items():
            kinds = result.setdefault(ds, {})
            for rc in dd.modified:
                for p in rc.changes():
                    record_kinds(kinds, column_of(p), p)
            for rec in dd.inserted + dd.deleted:
                for p, leaf in _leaf_paths(rec):
                    kinds.setdefault(column_of(p), set()).update((kind_of(leaf), "absent"))
    return {ds: Noise(k, [k]) for ds, k in result.items() if k}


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

    def measure(self, config: NormalizeConfig, fixed: Iterable[str] = frozenset()) -> MeasuredInstability:
        """Find the fields that varied across runs of the same version, unioned over both versions.

        The manifest's rules apply first, so a field a rule already handles is
        never counted as measured noise. fixed names the identifier values
        known to be the same everywhere (matching.collect_fixed); every other
        identifier is generated, and only its one-to-one consistency counts.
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
            for dataset, columns in unstable_columns(deltas, config, fixed).items():
                measured.database.setdefault(dataset, set()).update(columns)
                for kinds in columns.versions:
                    measured.database_kinds.setdefault(dataset, PathKinds()).add(label, kinds)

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
