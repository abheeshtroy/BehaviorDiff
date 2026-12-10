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
    "status", "headers.date", "body.items[*].price". The body is measured under
    the identity rules (engine/bodies.py), which also find the response lists
    whose order varies while their contents don't: those are compared as
    unordered.
  - Database, per dataset and per path. Each later run's delta is matched
    against run 1's with the same identity-aware matcher the comparison uses
    (observers/datastore.match_deltas), so record order and freshly generated
    ids never make a field look unstable. Records pair without the paths whose
    values are not the same multiset in every run (the pairing pre-pass,
    matching.noise_candidates), so a per-run clock never keeps two copies of
    one record apart; such a path is measured only where pairs differ at it. A record is measured the way a
    response body is: path by path, so one noisy field inside a JSON column
    marks that field and nothing beside it ("meta.touched_at", not "meta").
    The record lists whose order varies while their contents do not are found
    first (bodies.detect_unordered) and compared as bags: their elements'
    paths read "[*]" ("meta.tags[*]"); an ordered list's elements keep their
    index. A flat row's paths are its column names. A record one run has and
    the other doesn't makes every leaf path it holds unstable.

  - Outbound calls, per service and endpoint ("<service> <METHOD> <path
    template>"). Each later run's calls to a service are matched against run
    1's with the same matcher the comparison uses; unstable paths read
    "body.nonce", "query.ts".

A field unstable in one step, dataset or endpoint is suppressed only there. The unstable
sets of base and target are unioned: noise in either version is noise.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

import structlog
from pydantic import BaseModel, Field

from engine.manifest import NormalizeConfig
from engine.bodies import calibrate, detect_unordered, leaf_paths
from engine.identity import Identity, Noise, Overlay, diff_paths, kind_of, record_kinds, strictly_equal
from engine.observers.datastore import DBDiff, dataset_bags, match_deltas, record_noise_candidates
from engine.observers.http import HttpObservation
from engine.observers.proxy import OutboundCall, unstable_call_paths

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
    # {"status", "headers", "body"} observation. Body paths are in star form:
    # "body.items[*].price".
    http: dict[str, dict[int, set[str]]] = Field(default_factory=dict)
    # workflow name -> step index -> body lists (body-relative, star form)
    # whose order varied across identical runs while their contents did not.
    http_unordered: dict[str, dict[int, set[str]]] = Field(default_factory=dict)
    # workflow name -> step index -> per version, path -> kinds of value seen
    # where it varied. Calibration only excuses differences of the kind it observed.
    http_kinds: dict[str, dict[int, PathKinds]] = Field(default_factory=dict)
    # dataset -> unstable record-relative paths: "status", "meta.touched_at",
    # "meta.tags[*]" (an element of an unordered list), "meta.lines[0].qty"
    # (an ordered list keeps its index). A flat row's paths are column names.
    database: dict[str, set[str]] = Field(default_factory=dict)
    # dataset -> record lists (record-relative, star form) whose order varied
    # across identical runs while their contents did not.
    database_unordered: dict[str, set[str]] = Field(default_factory=dict)
    # dataset -> per version, path -> kinds of value seen where it varied.
    # Calibration only excuses differences of the kind it observed.
    database_kinds: dict[str, PathKinds] = Field(default_factory=dict)
    # outbound call group ("<service> <METHOD> <path template>") -> unstable
    # paths in star form, relative to the call: "body.nonce", "query.ts".
    outbound: dict[str, set[str]] = Field(default_factory=dict)
    # outbound call group -> per version, path -> kinds of value seen where it
    # varied. Calibration only excuses differences of the kind it observed.
    outbound_kinds: dict[str, PathKinds] = Field(default_factory=dict)
    # Set when a match gave up its bounded search while measuring: some fields
    # may have been labeled noise that isn't.
    matching_exhausted: bool = False
    # Groups whose items calibration could not all pair between two runs of
    # one version (unpaired on both sides): every path of those items was
    # measured as unstable. "<version> <surface> <group>".
    unpaired: set[str] = Field(default_factory=set)

    def http_paths(self, workflow: str, step_index: int) -> set[str]:
        return self.http.get(workflow, {}).get(step_index, set())

    def http_noise(self, workflow: str, step_index: int) -> Noise:
        kinds = self.http_kinds.get(workflow, {}).get(step_index, PathKinds())
        return Noise(self.http_paths(workflow, step_index), [kinds.base, kinds.target])

    def http_unordered_paths(self, workflow: str, step_index: int) -> set[str]:
        return self.http_unordered.get(workflow, {}).get(step_index, set())

    def database_paths(self, dataset: str) -> set[str]:
        return self.database.get(dataset, set())

    def database_noise(self, dataset: str) -> Noise:
        kinds = self.database_kinds.get(dataset, PathKinds())
        return Noise(self.database_paths(dataset), [kinds.base, kinds.target])

    def outbound_noise(self) -> dict[str, Noise]:
        """Per outbound call group, its unstable paths with the kinds each version showed."""
        return {
            group: Noise(paths, [kinds.base, kinds.target])
            for group, paths in self.outbound.items()
            for kinds in [self.outbound_kinds.get(group, PathKinds())]
        }

    @property
    def unstable_field_count(self) -> int:
        http = sum(len(paths) for steps in self.http.values() for paths in steps.values())
        outbound = sum(len(paths) for paths in self.outbound.values())
        return http + sum(len(paths) for paths in self.database.values()) + outbound


def body_path(path: str) -> str:
    """A body-relative path in the step's observation space: "total" -> "body.total"."""
    if not path:
        return "body"
    return f"body{path}" if path.startswith("[") else f"body.{path}"


def _envelope(observation: HttpObservation) -> dict[str, Any]:
    return {"status": observation.status_code, "headers": observation.headers}


def measure_step(
    observations: list[HttpObservation],
    config: NormalizeConfig,
    fixed: Iterable[str] = frozenset(),
    *,
    flags: dict[str, bool] | None = None,
    unpaired: set[str] | None = None,
) -> tuple[Noise, set[str]]:
    """(unstable paths, unordered body lists) for one HTTP step, from repeated runs of one version.

    The body is measured by bodies.calibrate, under the identity rules, so
    list order and freshly generated ids never make a field look unstable;
    its unstable paths come back in star form with the "body" prefix. Status
    and headers vary or they don't: "status", "headers.<name>". The unstable
    paths are a Noise carrying the kinds of value seen at each.
    """
    body_unstable, unordered = calibrate([o.body for o in observations], config, fixed, flags=flags,
                                         unpaired=unpaired)
    kinds = {body_path(p): seen for v in body_unstable.versions for p, seen in v.items()}
    first = _envelope(observations[0])
    for later in observations[1:]:
        i = Identity(config, fixed)
        for p in diff_paths(first, _envelope(later), i, Overlay(i)):
            record_kinds(kinds, p, p)
    return Noise(kinds, [kinds]), unordered


def _record_value(kind: str, record: Any) -> Any:
    """The values a delta item stands for: a modified record's after values, else the record."""
    return record.after if kind == "modified" else record


def unordered_record_lists(
    deltas: list[DBDiff],
    config: NormalizeConfig,
    fixed: Iterable[str] = frozenset(),
    declared: Mapping[str, Iterable[str]] | None = None,
    *,
    flags: dict[str, bool] | None = None,
) -> dict[str, set[str]]:
    """Per dataset, the record lists whose order varied across runs of one version while their contents held.

    Each later run's delta is paired with run 1's, and each pair of records
    goes through the same detection response bodies use
    (bodies.detect_unordered). A list found unordered can let more records
    pair, so pairing repeats until nothing new is found.
    """
    flags = {} if flags is None else flags
    declared = declared or {}
    candidates = record_noise_candidates(deltas, Identity(config, fixed))
    found: dict[str, set[str]] = {}
    while True:
        before = sum(len(v) for v in found.values())
        for later in deltas[1:]:
            datasets = set(deltas[0].datasets) | set(later.datasets)
            _, m = match_deltas(deltas[0], later, Identity(config, fixed), dataset_bags(datasets, found, declared),
                                candidates)
            flags["exhausted"] = flags.get("exhausted", False) or m.exhausted
            for b, t in m.pairs:
                ds, kind, rec_b = b.payload
                _, _, rec_t = t.payload
                vb, vt = _record_value(kind, rec_b), _record_value(kind, rec_t)
                if not strictly_equal(vb, vt):
                    detect_unordered(vb, vt, config, fixed, found.setdefault(ds, set()), flags,
                                     declared=tuple(declared.get(ds, ())))
        if sum(len(v) for v in found.values()) == before:
            return {ds: paths for ds, paths in found.items() if paths}


def unstable_paths(
    deltas: list[DBDiff],
    config: NormalizeConfig,
    fixed: Iterable[str] = frozenset(),
    unordered: Mapping[str, Iterable[str]] | None = None,
    declared: Mapping[str, Iterable[str]] | None = None,
    *,
    flags: dict[str, bool] | None = None,
    unpaired: set[str] | None = None,
) -> dict[str, Noise]:
    """Database calibration: match each later run to run 1, collect the record paths that differ.

    unordered and declared name, per dataset, the record lists compared as
    bags (measured, and the manifest's database.unordered_lists). Each
    dataset's paths come back as a Noise carrying the kinds of value this
    version showed at them where they differed; a record one run has and the
    other doesn't shows "absent" beside its values' kinds, at every leaf path.
    flags["exhausted"] is set when a match gave up its bounded search;
    unpaired collects the groups ("<dataset> <kind>") whose records could not
    all be paired between two runs, and the unordered lists inside paired
    records ("<dataset> <kind> <list>[*]") whose elements could not.

    Records pair first without their noise candidates (the pairing
    pre-pass, observers/datastore.record_noise_candidates): paths whose
    values are not the same multiset in every run. A candidate is measured as
    unstable only where paired records actually differ at it.
    """
    flags = {} if flags is None else flags
    candidates = record_noise_candidates(deltas, Identity(config, fixed))
    result: dict[str, dict[str, set[str]]] = {}
    for later in deltas[1:]:
        bags = dataset_bags(set(deltas[0].datasets) | set(later.datasets), unordered, declared)
        diff, m = match_deltas(deltas[0], later, Identity(config, fixed), bags, candidates)
        flags["exhausted"] = flags.get("exhausted", False) or m.exhausted
        if unpaired is not None:
            unpaired.update(group.replace("\x00", " ") for group in m.unpaired)
            unpaired.update(diff.unpaired)  # unordered lists inside paired records
        for ds, dd in diff.datasets.items():
            kinds = result.setdefault(ds, {})
            for rc in dd.modified:
                for p in rc.changes():
                    record_kinds(kinds, str(p), p)
            for rec in dd.inserted + dd.deleted:
                for p, leaf in leaf_paths(rec, bags[ds]):
                    kinds.setdefault(p, set()).update((kind_of(leaf), "absent"))
    return {ds: Noise(k, [k]) for ds, k in result.items() if k}


class CalibrationSamples:
    """Observations from repeated runs of both versions, one entry per run."""

    def __init__(self) -> None:
        self._http: dict[str, list[list[HttpObservation]]] = {"base": [], "target": []}
        self._database: dict[str, list[DBDiff]] = {"base": [], "target": []}
        # One dict per run: outbound service name -> the calls it received.
        self._outbound: dict[str, list[dict[str, list[OutboundCall]]]] = {"base": [], "target": []}

    @property
    def runs(self) -> int:
        return len(self._http["base"])

    def add_run(
        self,
        base_http: list[HttpObservation],
        target_http: list[HttpObservation],
        base_delta: DBDiff | None = None,
        target_delta: DBDiff | None = None,
        base_calls: dict[str, list[OutboundCall]] | None = None,
        target_calls: dict[str, list[OutboundCall]] | None = None,
    ) -> None:
        """Record one run of the workflows against both versions.

        base_calls and target_calls are each version's outbound calls in this
        run, per service name; None when no outbound services were observed.
        """
        self._http["base"].append(list(base_http))
        self._http["target"].append(list(target_http))
        self._outbound["base"].append({name: list(calls) for name, calls in (base_calls or {}).items()})
        self._outbound["target"].append({name: list(calls) for name, calls in (target_calls or {}).items()})
        if (base_delta is None) != (target_delta is None):
            raise ValueError("a calibration run needs a database delta for both versions or for neither")
        if base_delta is not None and target_delta is not None:
            self._database["base"].append(base_delta)
            self._database["target"].append(target_delta)

    def measure(
        self,
        config: NormalizeConfig,
        fixed: Iterable[str] = frozenset(),
        declared_lists: Mapping[str, Iterable[str]] | None = None,
    ) -> MeasuredInstability:
        """Find the fields that varied across runs of the same version, unioned over both versions.

        The manifest's rules apply first, so a field a rule already handles is
        never counted as measured noise. fixed names the identifier values
        known to be the same everywhere (matching.collect_fixed); every other
        identifier is generated, and only its one-to-one consistency counts.
        declared_lists is the manifest's database.unordered_lists: per
        dataset, record lists always compared as bags.
        """
        measured = MeasuredInstability(runs=self.runs)
        if self.runs < 2:
            return measured
        flags: dict[str, bool] = {"exhausted": False}

        for label in ("base", "target"):
            for (workflow, step_index), runs in _group_http(self._http[label]).items():
                if len(runs) != self.runs:
                    raise ValueError(
                        f"calibration: {label} step {workflow}[{step_index}] was observed in "
                        f"{len(runs)} of {self.runs} runs; every run must execute the same steps"
                    )
                lost: set[str] = set()
                unstable, unordered = measure_step(runs, config, fixed, flags=flags, unpaired=lost)
                measured.unpaired.update(f"{label} http {workflow}[{step_index}] {body_path(p)}" for p in lost)
                if unstable:
                    measured.http.setdefault(workflow, {}).setdefault(step_index, set()).update(unstable)
                    measured.http_kinds.setdefault(workflow, {}).setdefault(step_index, PathKinds()).add(
                        label, unstable.versions[0]
                    )
                if unordered:
                    measured.http_unordered.setdefault(workflow, {}).setdefault(step_index, set()).update(unordered)

            deltas = self._database[label]
            if not deltas:
                continue
            unordered = unordered_record_lists(deltas, config, fixed, declared_lists, flags=flags)
            for dataset, lists in unordered.items():
                measured.database_unordered.setdefault(dataset, set()).update(lists)
            lost = set()
            for dataset, paths in unstable_paths(
                deltas, config, fixed, unordered, declared_lists, flags=flags, unpaired=lost
            ).items():
                measured.database.setdefault(dataset, set()).update(paths)
                for kinds in paths.versions:
                    measured.database_kinds.setdefault(dataset, PathKinds()).add(label, kinds)
            measured.unpaired.update(f"{label} database {group}" for group in lost)

        for label in ("base", "target"):
            runs = self._outbound[label]
            for service in sorted({name for run in runs for name in run}):
                per_run = [run.get(service, []) for run in runs]
                lost = set()
                for group, paths in unstable_call_paths(
                    per_run, config, service=service, fixed=fixed, flags=flags, unpaired=lost
                ).items():
                    measured.outbound.setdefault(group, set()).update(paths)
                    measured.outbound_kinds.setdefault(group, PathKinds()).add(label, paths.versions[0])
                measured.unpaired.update(f"{label} outbound {group}" for group in lost)

        measured.matching_exhausted = flags["exhausted"]
        log.info(
            "calibration measured",
            runs=self.runs,
            unstable_http_steps=sum(len(steps) for steps in measured.http.values()),
            unstable_datasets=len(measured.database),
            unstable_fields=measured.unstable_field_count,
        )
        return measured


def _group_http(runs: list[list[HttpObservation]]) -> dict[tuple[str, int], list[HttpObservation]]:
    grouped: dict[tuple[str, int], list[HttpObservation]] = {}
    for observations in runs:
        for observation in observations:
            grouped.setdefault((observation.workflow, observation.step_index), []).append(observation)
    return grouped
