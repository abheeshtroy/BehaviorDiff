"""Comparator: ties observer diffs together into a unified list of findings.

Each observer (http, database, proxy) already knows how to diff its own kind
of observation; this module doesn't re-derive those diffs. Its job is to turn
each observer's diff output into Finding objects with consistent shape, each
naming the paths that changed.

What counts as a difference follows the identity rules
(docs/design/identity-matching.md): generated ids may differ between the
versions so long as they map one-to-one, fixed ids compare exactly, values
compare type-strictly, and records, calls and unordered list elements are
paired by identity, never by position. Database records and outbound calls
arrive already matched, with their changed paths; HTTP bodies are compared
here (engine/bodies.py), each step's body being its own identity scope.
Response headers are compared by value, with the manifest's ignore_fields
applied under the path "headers.<name>".

Suppression has two inputs. The manifest's rules (NormalizeConfig) are applied
first. Then, when calibration measured them, fields shown to vary across
identical runs of one version (engine/calibration.py's MeasuredInstability)
are set aside for the step, dataset or endpoint they were measured in: a
difference that only touches nondeterministic fields is noise, never a
finding. Without a measurement the comparison is rules-only.

A run can also carry notices: plain statements about what this comparison
could not establish (see NOTICE_* below).
"""

from __future__ import annotations

from typing import Any, Iterable, Literal, Mapping

import structlog
from pydantic import BaseModel, Field, field_serializer

from engine.bodies import body_diff
from engine.calibration import MeasuredInstability, body_path
from engine.identity import _ABSENT, Identity, Noise, Overlay, excused, tagged_value
from engine.identity import changed as changed_value
from engine.manifest import NormalizeConfig
from engine.matching import star
from engine.normalizer import is_ignored_field
from engine.observers.http import HttpDiff
from engine.observers.datastore import DBDiff, RecordChange
from engine.observers.proxy import OutboundCall, OutboundCallDiff

log = structlog.get_logger(__name__)

# "database" is the surface, whatever engine backs it; which one is recorded
# separately, in Finding.database_type, so the category stays stable as more
# datastores are added.
FindingCategory = Literal["http", "database", "outbound", "latency"]
FindingSeverity = Literal["changed", "added", "removed"]

# Calibration ran once and no database was observed, so a reference to an
# existing record can't be told apart from an id the run generated.
NOTICE_IDENTITY_UNCLASSIFIED = "identity_unclassified"
# A match gave up its bounded search: some findings may not be real.
NOTICE_MATCHING_INCONCLUSIVE = "matching_inconclusive"
# observe_datasets names a dataset neither version had at any point of the
# comparison run (a typo, most likely: some databases read a missing dataset
# as empty, so it would otherwise observe nothing in silence).
NOTICE_DATASET_NEVER_SEEN = "dataset_never_seen"
# The database holds collections that are not observed: views and time-series
# collections, which have no documents of their own to diff.
NOTICE_UNOBSERVED_COLLECTION = "unobserved_collection"
# After the workflows, a database other than the observed one held data: the
# app wrote somewhere the run does not observe.
NOTICE_UNOBSERVED_DATABASE_WRITTEN = "unobserved_database_written"
# A group of items (a dataset's records, an endpoint's calls, an unordered
# list's elements) ended with unpaired items on both sides: an item reported
# added and another reported removed may be one item seen twice.
NOTICE_ITEMS_UNPAIRED = "items_unpaired"
# Datasets were discovered, and some had no key fields, so they were skipped:
# records are compared by key, and nothing else identifies one.
NOTICE_UNKEYED_DATASET = "unkeyed_dataset"
# The database holds SQL views, which are not observed.
NOTICE_UNOBSERVED_VIEW = "unobserved_view"
# Values in a JSON-declared column that are not JSON: compared as text.
NOTICE_JSON_UNPARSED = "json_unparsed"
# In the comparison run, no observed dataset changed in either version: the
# workflows only read, or the app writes to a database the run doesn't
# observe. Informational, never a finding.
NOTICE_DATABASE_UNTOUCHED = "database_untouched"

# What each notice means, for a person reading the run.
NOTICE_MESSAGES: dict[str, str] = {
    NOTICE_IDENTITY_UNCLASSIFIED: (
        "Calibration ran once and no database was observed, so a reference to an existing record "
        "can't be told apart from an id this run generated: a response that points at a different "
        "existing record may go unreported. Run with calibration_runs of 2 or more to cover this."
    ),
    NOTICE_MATCHING_INCONCLUSIVE: (
        "Matching gave up on a very large, highly symmetric structure, so some of these findings "
        "may not be real differences. Treat them as leads to check, not as fact."
    ),
    NOTICE_DATASET_NEVER_SEEN: (
        "observe_datasets names datasets that neither version had at any point of the run, so "
        "nothing was observed in them. Check the names for typos."
    ),
    NOTICE_UNOBSERVED_COLLECTION: (
        "The database holds views or time-series collections, which are not observed: a change "
        "behind them shows only through the collections they read from, if those are observed."
    ),
    NOTICE_UNOBSERVED_DATABASE_WRITTEN: (
        "After the workflows ran, databases other than the observed one held data: the app wrote "
        "somewhere this run does not observe, so changes there are not compared."
    ),
    NOTICE_ITEMS_UNPAIRED: (
        "Some records, outbound calls or list elements could not all be paired between the "
        "versions: a group was left with unpaired items on both sides. An item reported as added "
        "and another reported as removed there may be the same item, changed."
    ),
    NOTICE_UNKEYED_DATASET: (
        "Some tables have no primary key, so they were not observed: a row is compared by its key, "
        "and nothing else identifies it across snapshots (an implicit row id can be reassigned). "
        "Declare a primary key to observe them."
    ),
    NOTICE_UNOBSERVED_VIEW: (
        "The database holds views, which are not observed: a change behind them shows only through "
        "the tables they read from, if those are observed."
    ),
    NOTICE_DATABASE_UNTOUCHED: (
        "No workflow changed the observed database: every observed dataset held the same records "
        "before and after the workflows, in both versions. If the app writes data, check that it "
        "uses the connection the engine gives it."
    ),
    NOTICE_JSON_UNPARSED: (
        "Some values in columns declared JSON are not valid JSON, so they were compared as text: "
        "a change anywhere inside one is reported as a change of the whole value."
    ),
}


class Finding(BaseModel):
    """One observed behavioral difference between base and target, with evidence."""

    category: FindingCategory
    workflow_name: str | None = None
    step_index: int | None = None
    summary: str
    evidence_base: Any = None
    evidence_target: Any = None
    severity: FindingSeverity
    # Set on database findings only: the concrete engine the records came from.
    database_type: str | None = None
    # The paths that differ, when the surface names them: relative to the
    # record, the response body, or the outbound call. None on findings that
    # predate them, and on findings about a whole item (added, removed).
    changed_paths: list[str] | None = None

    @field_serializer("evidence_base", "evidence_target", when_used="json")
    def _evidence_keeps_its_kinds(self, value: Any) -> Any:
        # A datastore's own kinds (an ObjectId, a 64-bit int) extend str or
        # int, and would save as the plain value they print as: a type-only
        # change would read as no change at all. They save in tagged form.
        return tagged_value(value)


class NoiseSummary(BaseModel):
    """How many would-be differences were suppressed entirely, and by what.

    http_suppressed and database_suppressed count everything suppressed on
    that surface. The measured_* counts are the part of each that only
    calibration's measurement suppressed — the manifest's rules alone would
    have reported it; the rest was suppressed by rule.
    """

    http_suppressed: int = 0
    database_suppressed: int = 0
    measured_http_suppressed: int = 0
    measured_database_suppressed: int = 0
    # Runs per version calibration measured over; 1 means rules only.
    calibration_runs: int = 1

    @property
    def total_suppressed(self) -> int:
        return self.http_suppressed + self.database_suppressed

    @property
    def measured_suppressed(self) -> int:
        return self.measured_http_suppressed + self.measured_database_suppressed

    @property
    def rule_suppressed(self) -> int:
        return self.total_suppressed - self.measured_suppressed


class ComparisonMetadata(BaseModel):
    total_workflows: int
    total_steps: int
    duration_seconds: float
    # The engine behind the run's database surface; None when none was observed.
    database_type: str | None = None
    # The image that engine ran from; None when none was observed, or when the
    # run attached to databases it did not start.
    database_image: str | None = None
    # The database software's version, for an engine whose image doesn't
    # settle it (an embedded database: the library that read it); None when
    # not recorded.
    database_version: str | None = None


class ComparisonResult(BaseModel):
    """Full output of comparing base and target: findings, suppressed noise, run stats."""

    findings: list[Finding] = Field(default_factory=list)
    noise_summary: NoiseSummary = Field(default_factory=NoiseSummary)
    metadata: ComparisonMetadata
    # What this comparison could not establish, as NOTICE_* codes. Empty on
    # runs stored before notices existed.
    notices: list[str] = Field(default_factory=list)
    # For a notice about particular datasets or databases: its code -> their names.
    notice_subjects: dict[str, list[str]] = Field(default_factory=dict)


def _body_relative(unstable: Iterable[str]) -> set[str]:
    """A step's unstable body paths ("body.items[*].at"), relative to the body ("items[*].at")."""
    out: set[str] = set()
    for p in unstable:
        if p.startswith("body."):
            out.add(p[len("body."):])
        elif p.startswith("body["):
            out.add(p[len("body"):])
    return out


def describe_body_paths(paths: list[str]) -> str:
    """Changed body paths for a summary: star form, each once, list reorders said plainly.

    "items[0].price", "items[2].price", "total" -> "items[*].price, total";
    "orders[order]" -> "list order (orders)".
    """
    described: list[str] = []
    for path in paths:
        form = star(path)
        if form.endswith("[order]"):
            form = f"list order ({form[: -len('[order]')] or 'body'})"
        elif not form:
            form = "(body)"
        if form not in described:
            described.append(form)
    return ", ".join(described)


def _compare_http(
    diff: HttpDiff,
    config: NormalizeConfig,
    fixed: Iterable[str],
    unstable: Noise,
    unordered: set[str],
    flags: dict[str, bool],
    unpaired: list[str],
) -> tuple[Finding | None, bool]:
    """The step's finding, or None when it was noise; the flag says measurement suppressed it.

    flags["exhausted"] is set when matching the body's lists gave up its search;
    a bag list whose elements ended unpaired on both sides is added to unpaired.
    A bag's elements pair without the step's unstable paths.

    The body is compared path by path under the identity rules
    (engine/bodies.py): each step's body is its own identity scope, generated
    ids must map one-to-one, fixed ids compare exactly, values compare
    type-strictly, and lists calibration measured (or the manifest declares)
    as unordered are matched as a bag.
    """
    identity = Identity(config, fixed)
    changed = body_diff(diff.base.body, diff.target.body, identity, Overlay(identity), set(unordered),
                        noise=_body_relative(unstable))
    flags["exhausted"] = flags["exhausted"] or identity.exhausted
    for path, (nb, nt) in identity.unpaired.items():
        unpaired.append(f"http {diff.workflow}[{diff.step_index}] {body_path(path)} (base {nb}, target {nt})")

    # A header is a field like any other, so the manifest's ignore rules apply
    # to it under the path "headers.<name>". Without this, a volatile header
    # (Date being the obvious one) reports a finding whenever two responses
    # land either side of a second boundary — a difference in the clock, not
    # in the behaviour.
    changed_headers = [
        name for name in diff.changed_headers if not is_ignored_field(f"headers.{name}", config)
    ]

    status_changed = diff.status_changed
    if not (status_changed or changed or changed_headers):
        return None, False

    # Measured noise: whatever varied across identical runs of this step, as
    # long as the change is of a kind calibration observed there.
    if unstable:
        status_changed = status_changed and not excused(
            unstable, "status", changed_value("status", diff.base.status_code, diff.target.status_code)
        )
        changed_headers = [
            name for name in changed_headers
            if not excused(unstable, f"headers.{name}", changed_value(
                f"headers.{name}", diff.base.headers.get(name, _ABSENT), diff.target.headers.get(name, _ABSENT)
            ))
        ]
        changed = [path for path in changed if not excused(unstable, body_path(star(path)), path)]
        if not (status_changed or changed or changed_headers):
            return None, True

    parts: list[str] = []
    if status_changed:
        parts.append(f"status {diff.base.status_code} -> {diff.target.status_code}")
    if changed:
        parts.append(f"body changed: {describe_body_paths(changed)}")
    if changed_headers:
        parts.append(f"headers changed: {', '.join(changed_headers)}")

    finding = Finding(
        category="http",
        workflow_name=diff.workflow,
        step_index=diff.step_index,
        summary=f"{diff.method} {diff.path}: {'; '.join(parts)}",
        evidence_base=diff.base.model_dump(),
        evidence_target=diff.target.model_dump(),
        severity="changed",
        changed_paths=changed or None,
    )
    return finding, False


def _compare_database_modified(
    dataset: str,
    record_change: RecordChange,
    database_type: str,
    unstable_paths: Noise,
) -> tuple[Finding | None, bool]:
    """The record's finding, or None when it was noise; the flag says measurement suppressed it.

    What changed was decided by the matcher (record_change.changed_paths),
    under the manifest's rules and the identity rules; nothing is re-derived
    here. A changed path is set aside only when calibration measured that
    same path as unstable ("meta.touched_at"; "meta.tags[*]" for an element
    of a bag list), and only if the change is of a kind it observed there.
    A sibling of a noisy field is never excused by it.
    """
    if not record_change.changed_paths:
        return None, False
    changed = [str(path) for path in record_change.changes() if not excused(unstable_paths, str(path), path)]
    if not changed:
        return None, True

    finding = Finding(
        category="database",
        summary=f"record modified in {dataset} (key={record_change.key}): {', '.join(changed)}",
        evidence_base=record_change.before,
        evidence_target=record_change.after,
        severity="changed",
        database_type=database_type,
        changed_paths=changed,
    )
    return finding, False


def _compare_database(
    diff: DBDiff, database_type: str, instability: MeasuredInstability
) -> tuple[list[Finding], int, int]:
    """Findings, plus how many modifications were suppressed in all and by measurement."""
    findings: list[Finding] = []
    suppressed = 0
    measured_suppressed = 0

    for dataset, dataset_diff in diff.datasets.items():
        for record in dataset_diff.inserted:
            findings.append(
                Finding(
                    category="database",
                    summary=f"record inserted into {dataset}",
                    evidence_base=None,
                    evidence_target=record,
                    severity="added",
                    database_type=database_type,
                )
            )
        for record in dataset_diff.deleted:
            findings.append(
                Finding(
                    category="database",
                    summary=f"record deleted from {dataset}",
                    evidence_base=record,
                    evidence_target=None,
                    severity="removed",
                    database_type=database_type,
                )
            )
        for record_change in dataset_diff.modified:
            finding, by_measurement = _compare_database_modified(
                dataset, record_change, database_type, instability.database_noise(dataset)
            )
            if finding is None:
                suppressed += 1
                measured_suppressed += by_measurement
            else:
                findings.append(finding)

    return findings, suppressed, measured_suppressed


def _compare_outbound(diff: OutboundCallDiff) -> list[Finding]:
    findings: list[Finding] = []
    for change in diff.changed:
        findings.append(
            Finding(
                category="outbound",
                summary=f"outbound call {change.endpoint} changed: {', '.join(change.changed_paths)}",
                evidence_base=change.base.model_dump(),
                evidence_target=change.target.model_dump(),
                severity="changed",
                changed_paths=change.changed_paths,
            )
        )
    for call in diff.only_in_base:
        findings.append(_outbound_finding(call, only_in="base"))
    for call in diff.only_in_target:
        findings.append(_outbound_finding(call, only_in="target"))
    return findings


def _outbound_finding(call: OutboundCall, only_in: Literal["base", "target"]) -> Finding:
    if only_in == "base":
        return Finding(
            category="outbound",
            summary=f"outbound call {call.method} {call.path} made only by base",
            evidence_base=call.model_dump(),
            evidence_target=None,
            severity="removed",
        )
    return Finding(
        category="outbound",
        summary=f"outbound call {call.method} {call.path} made only by target",
        evidence_base=None,
        evidence_target=call.model_dump(),
        severity="added",
    )


def compare(
    *,
    http_diffs: list[HttpDiff],
    database_diff: DBDiff | None,
    outbound_diff: OutboundCallDiff | None,
    normalize_config: NormalizeConfig,
    total_workflows: int,
    total_steps: int,
    duration_seconds: float,
    database_type: str | None = None,
    instability: MeasuredInstability | None = None,
    database_image: str | None = None,
    database_version: str | None = None,
    fixed: Iterable[str] = frozenset(),
    run_notices: Mapping[str, Iterable[str]] | None = None,
) -> ComparisonResult:
    """Combine every observer's diff output into one ComparisonResult.

    database_diff and outbound_diff are optional since a manifest may not
    configure a database or outbound services at all. database_type names the
    engine database_diff came from, and is required alongside it;
    database_image the image it ran from, when the engine started it;
    database_version the database software's version, when the adapter
    records one.

    instability is what calibration measured; None (or an empty measurement)
    leaves the comparison to the manifest's rules alone.

    fixed names the identifier values known to be the same in both
    environments (matching.collect_fixed); every other identifier is treated
    as generated by its own version.

    run_notices are notices the run itself raised (what it could not observe),
    code -> the names they concern; they follow the comparison's own.
    """
    findings: list[Finding] = []
    measured = instability or MeasuredInstability()
    noise = NoiseSummary(calibration_runs=measured.runs)
    flags = {"exhausted": measured.matching_exhausted}
    unpaired: list[str] = []

    for http_diff in http_diffs:
        finding, by_measurement = _compare_http(
            http_diff,
            normalize_config,
            fixed,
            measured.http_noise(http_diff.workflow, http_diff.step_index),
            measured.http_unordered_paths(http_diff.workflow, http_diff.step_index),
            flags,
            unpaired,
        )
        if finding is None:
            noise.http_suppressed += 1
            noise.measured_http_suppressed += by_measurement
        else:
            findings.append(finding)

    if database_diff is not None:
        if database_type is None:
            raise ValueError("compare() needs database_type to label findings from database_diff")
        database_findings, suppressed, measured_suppressed = _compare_database(
            database_diff, database_type, measured
        )
        findings.extend(database_findings)
        noise.database_suppressed += suppressed
        noise.measured_database_suppressed += measured_suppressed
        flags["exhausted"] = flags["exhausted"] or database_diff.matching_exhausted
        unpaired += [f"database {group} (base {nb}, target {nt})" for group, (nb, nt) in database_diff.unpaired.items()]

    if outbound_diff is not None:
        findings.extend(_compare_outbound(outbound_diff))
        flags["exhausted"] = flags["exhausted"] or outbound_diff.matching_exhausted
        unpaired += [f"outbound {group} (base {nb}, target {nt})" for group, (nb, nt) in outbound_diff.unpaired.items()]

    notices: list[str] = []
    if measured.runs <= 1 and database_diff is None:
        notices.append(NOTICE_IDENTITY_UNCLASSIFIED)
    if flags["exhausted"]:
        notices.append(NOTICE_MATCHING_INCONCLUSIVE)
    subjects: dict[str, list[str]] = {}
    unpaired += [f"calibration, {where}" for where in measured.unpaired]
    if unpaired:
        notices.append(NOTICE_ITEMS_UNPAIRED)
        subjects[NOTICE_ITEMS_UNPAIRED] = sorted(set(unpaired))
    for code, names in sorted((run_notices or {}).items()):
        notices.append(code)
        if names:
            subjects[code] = sorted(set(names))

    metadata = ComparisonMetadata(
        total_workflows=total_workflows,
        total_steps=total_steps,
        duration_seconds=duration_seconds,
        database_type=database_type,
        database_image=database_image if database_diff is not None else None,
        database_version=database_version if database_diff is not None else None,
    )

    log.info(
        "comparison complete",
        findings=len(findings),
        noise_suppressed=noise.total_suppressed,
        suppressed_by_rule=noise.rule_suppressed,
        suppressed_by_measurement=noise.measured_suppressed,
        notices=notices,
    )
    return ComparisonResult(
        findings=findings, noise_summary=noise, metadata=metadata, notices=notices, notice_subjects=subjects
    )
