"""Pipeline: one comparison run, expressed as a stream of events.

This holds the logic that used to live inline in cli.py's main(): stand up
both versions, run the workflows, observe HTTP and the database, compare, run the
advisory AI layer, persist. It is a generator so a caller can react to
progress as it happens — the CLI turns each event back into the log line it
always printed, and the web layer can stream the same events to a browser.

Stages, in the order a successful run yields them:

    environments_starting        about to start (or attach to) both versions
    environments_ready           both versions are reachable
    database_observation_skipped a dsn is missing, so no DB observation
    calibration_skipped          calibration_runs > 1 but the versions can't be
                                 reset between runs (attached, not orchestrated)
    calibrating                  one extra run of every workflow against both
                                 versions, to measure nondeterminism (one event
                                 per run; none when calibration_runs is 1)
    observing_database           snapshotting datasets (data.phase before/after)
    workflow_started             one workflow is about to run
    workflow_completed           that workflow finished
    workflows_complete           every workflow has run
    observing_http               structuring and diffing HTTP observations
    observing_outbound           diffing recorded outbound calls (only when
                                 outbound proxies ran)
    calibration_complete         fields measured as nondeterministic across the
                                 runs (only when calibration ran)
    comparing                    turning observer diffs into findings
    classifying                  advisory AI layer (only when a diff is given)
    persisting                   writing the run to the store
    done                         terminal, carries the full result
    error                        terminal, carries the failure

The generator always ends with exactly one terminal event: a caller can rely
on seeing "done" or "error" and never has to handle an exception escaping
mid-iteration. Teardown happens in a finally block regardless.

Every event a successful run yields is also stored with the run, so a caller
reading it back from the store later has the same progress stream a live
watcher saw. The stored stream ends at "persisting" — the store call is what
mints the run id, so nothing after it can be inside the row it wrote.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

import httpx
import structlog
from pydantic import BaseModel, ConfigDict

from ai.classifier import ClassificationError, ClassificationResult, classify_findings
from ai.intent import ChangeIntent, IntentExtractionError, extract_intent
from ai.scaffold import extract_routes_from_diff, extract_tables_from_diff
from ai.workflow_gen import (
    WorkflowGenerationError,
    WorkflowProposal,
    generate_workflows,
)
from engine.calibration import CalibrationSamples, MeasuredInstability
from engine.comparator import NOTICE_DATABASE_UNTOUCHED, NOTICE_DATASET_NEVER_SEEN, NOTICE_UNKEYED_DATASET, compare
from engine.datastores.base import DatastoreAdapter
from engine.datastores.registry import get_adapter
from engine.manifest import Manifest, NormalizeConfig
from engine.matching import document_identifiers, fixed_from_identifiers
from engine.observers.http import HttpObservation, HttpObserver
from engine.observers.datastore import DatastoreObserver, DBDiff, Snapshot, UnobservableDatasetError
from engine.observers.proxy import OutboundCall, OutboundCallDiff, ProxyObserver, call_items
from engine.orchestrator import Orchestrator, OrchestratorError, RunHandles
from engine.runner import RunnerError, WorkflowResult, run_workflows
from web.store import save_run

log = structlog.get_logger(__name__)

# Keys in RunEvent.data that carry live Python objects for an in-process
# caller (the CLI prints from the pydantic models, and re-raises the original
# exception). Anything serializing an event must drop them — json_data() does.
_LOCAL_ONLY_KEYS = frozenset({"models", "exception"})


class RunEvent(BaseModel):
    """One step of a run, as it happens."""

    model_config = ConfigDict(extra="forbid")

    stage: str
    message: str
    timestamp: float
    data: dict | None = None

    def json_data(self) -> dict[str, Any] | None:
        """The event's data without the in-process-only keys.

        Use this instead of ``data`` when sending an event over the wire.
        """
        if self.data is None:
            return None
        return {key: value for key, value in self.data.items() if key not in _LOCAL_ONLY_KEYS}


def _event(stage: str, message: str, data: dict[str, Any] | None = None) -> RunEvent:
    return RunEvent(stage=stage, message=message, timestamp=time.time(), data=data)


def run_pipeline(
    manifest: Manifest,
    *,
    manifest_path: str | Path | None = None,
    base_url: str | None = None,
    target_url: str | None = None,
    base_db_dsn: str | None = None,
    target_db_dsn: str | None = None,
    diff_text: str | None = None,
    pr_description: str | None = None,
    generate_workflows: bool = False,
) -> Iterator[RunEvent]:
    """Run one comparison of the manifest's base and target, yielding progress.

    Passing both base_url and target_url attaches to already-running versions
    and skips orchestration entirely; the database dsns are then the caller's
    to supply, and DB observation is skipped without them.

    diff_text enables the advisory AI layer (intent extraction and finding
    classification), and generate_workflows additionally asks for suggested
    workflows. Neither can fail the run — the findings are already final by
    the time either runs.

    manifest_path is recorded with the persisted run so the dashboard can show
    where the run came from.
    """
    orchestrator: Orchestrator | None = None

    # Every event this run has yielded, in wire-safe form, so the stored run
    # carries its own progress stream and the detail view can reconstruct the
    # run's shape in time once the live socket is gone. Persisting happens
    # before the terminal event by necessity, so "persisting" is the last stage
    # in here — "done" carries what the store already has.
    emitted_events: list[dict[str, Any]] = []

    def emit(stage: str, message: str, data: dict[str, Any] | None = None) -> RunEvent:
        event = _event(stage, message, data)
        emitted_events.append(
            {
                "stage": event.stage,
                "message": event.message,
                "timestamp": event.timestamp,
                # json_data(), not data: the live models and the raw exception
                # ride along for an in-process caller and cannot be stored.
                "data": event.json_data(),
            }
        )
        return event

    try:
        start = time.monotonic()
        use_direct = base_url and target_url
        if use_direct:
            yield emit(
                "environments_starting",
                "Attaching to the running base and target versions",
                {"direct": True},
            )
            handles = RunHandles(
                base_url=base_url.rstrip("/"),
                target_url=target_url.rstrip("/"),
                base_database_dsn=base_db_dsn or None,
                target_database_dsn=target_db_dsn or None,
            )
        else:
            yield emit(
                "environments_starting",
                "Building and starting both versions",
                {"direct": False},
            )
            orchestrator = Orchestrator(manifest)
            handles = orchestrator.start()

        yield emit(
            "environments_ready",
            f"Environments ready: base {handles.base_url}, target {handles.target_url}",
            {"base_url": handles.base_url, "target_url": handles.target_url},
        )

        # Each version has its own database, so there's no single "base-state vs
        # target-state" snapshot to diff directly — the records live in separate
        # databases entirely. Instead we snapshot each database before and after
        # the workflows run, diff each version against its own seed to get that
        # version's delta, then compare the two deltas. Since both databases were
        # seeded identically, a change both versions made in the same way cancels
        # out and only real behavioral differences remain.
        observe_db = bool(manifest.database and handles.base_database_dsn and handles.target_database_dsn)
        if manifest.database and not observe_db:
            yield emit(
                "database_observation_skipped",
                f"Skipping {manifest.database.type} observation: a dsn is missing for one or both versions",
                {"reason": "a dsn is missing for one or both versions", "database_type": manifest.database.type},
            )

        db: _DatabaseObservation | None = None
        if observe_db:
            assert manifest.database is not None
            db = _resolve_datasets(manifest, handles)

        # Calibration: run the workflows N-1 extra times against both versions,
        # resetting both to their seeded state after each, then count the
        # comparison run below as the Nth. Whatever varies across those
        # identical runs of one version is nondeterministic, and the comparator
        # sets it aside. N=1 adds no runs at all.
        calibration_runs = manifest.normalize.calibration_runs
        samples: CalibrationSamples | None = None
        # Every run's observations, calibration runs first and the comparison
        # run last, for learning which identifiers are fixed.
        observed_runs: list[_RunObservation] = []
        if calibration_runs > 1 and orchestrator is None:
            yield emit(
                "calibration_skipped",
                "Skipping calibration: attached versions can't be reset between runs",
                {
                    "reason": "attached to already-running versions, whose state can't be reset between runs",
                    "calibration_runs": calibration_runs,
                },
            )
        elif calibration_runs > 1:
            assert orchestrator is not None
            samples = CalibrationSamples()
            for run in range(1, calibration_runs):
                yield emit(
                    "calibrating",
                    f"Calibration run {run} of {calibration_runs}: measuring nondeterminism",
                    {"run": run, "runs": calibration_runs},
                )
                observation = _observe_once(manifest, handles, db)
                observed_runs.append(observation)
                samples.add_run(
                    observation.base_http,
                    observation.target_http,
                    observation.base_delta,
                    observation.target_delta,
                    observation.base_calls,
                    observation.target_calls,
                )
                handles = orchestrator.reset()

        base_db_before = target_db_before = None
        # The named datasets either version had at some point of the comparison run.
        seen_datasets: set[str] = set()
        if db is not None:
            assert manifest.database is not None
            yield emit(
                "observing_database",
                f"Snapshotting {len(db.all_datasets)} dataset(s) before the workflows run",
                {
                    "phase": "before",
                    "datasets": db.all_datasets,
                    "discovered": db.discovered,
                    "database_type": manifest.database.type,
                },
            )
            base_db_before = db.adapter.observer(handles.base_database_dsn).snapshot(db.base_datasets)
            target_db_before = db.adapter.observer(handles.target_database_dsn).snapshot(db.target_datasets)
            seen_datasets = _named_datasets_present(db, handles)

        # Run workflows. One shared client across all of them, the same way
        # run_workflows would if it were handed the whole list at once; the
        # loop exists only so progress can be reported per workflow.
        workflow_results = []
        total = len(manifest.workflows)
        with httpx.Client() as client:
            for index, workflow in enumerate(manifest.workflows):
                yield emit(
                    "workflow_started",
                    f"Running workflow: {workflow.name}",
                    {"name": workflow.name, "index": index, "total": total},
                )
                result = run_workflows([workflow], handles, client=client)[0]
                workflow_results.append(result)
                yield emit(
                    "workflow_completed",
                    f"Finished workflow: {workflow.name} ({len(result.steps)} step(s))",
                    {
                        "name": workflow.name,
                        "index": index,
                        "total": total,
                        "steps": len(result.steps),
                    },
                )

        yield emit(
            "workflows_complete",
            f"Ran {len(workflow_results)} workflow(s)",
            {"count": len(workflow_results)},
        )

        # Count total steps
        total_steps = sum(len(wr.steps) for wr in workflow_results)

        # Observe HTTP
        yield emit("observing_http", "Comparing HTTP responses")
        http_observer = HttpObserver()
        base_obs, target_obs = http_observer.observe(workflow_results)
        http_diffs = HttpObserver.diff(base_obs, target_obs)

        # Observe the database
        base_delta = target_delta = None
        run_notices: dict[str, set[str]] = {}
        database_version: str | None = None
        if db is not None:
            assert manifest.database is not None
            assert base_db_before is not None and target_db_before is not None
            base_after_datasets = _datasets_after(db, handles.base_database_dsn, db.base_datasets)
            target_after_datasets = _datasets_after(db, handles.target_database_dsn, db.target_datasets)
            after_datasets = sorted(set(base_after_datasets) | set(target_after_datasets))
            yield emit(
                "observing_database",
                f"Snapshotting {len(after_datasets)} dataset(s) after the workflows ran",
                {
                    "phase": "after",
                    "datasets": after_datasets,
                    "discovered": db.discovered,
                    "database_type": manifest.database.type,
                },
            )
            base_db_before, base_db_after = _snapshot_after(
                db.adapter.observer(handles.base_database_dsn), base_db_before, db.base_datasets,
                base_after_datasets, manifest,
            )
            target_db_before, target_db_after = _snapshot_after(
                db.adapter.observer(handles.target_database_dsn), target_db_before, db.target_datasets,
                target_after_datasets, manifest,
            )
            base_delta = DatastoreObserver.diff(base_db_before, base_db_after)
            target_delta = DatastoreObserver.diff(target_db_before, target_db_after)
            run_notices = _database_notices(db, handles, seen_datasets | _named_datasets_present(db, handles))
            if _untouched(base_delta) and _untouched(target_delta):
                hint = db.adapter.connection_hint() if orchestrator is not None else (
                    "check that --base-db-dsn and --target-db-dsn name the databases the running versions write to"
                )
                log.info("database_untouched", hint=hint)
                run_notices[NOTICE_DATABASE_UNTOUCHED] = {hint}
            assert handles.base_database_dsn is not None
            database_version = db.adapter.database_version(handles.base_database_dsn)
        observed_runs.append(
            _RunObservation(base_obs, target_obs, base_delta, target_delta, *_recorded_calls(handles))
        )

        # The comparison run is fully observed. Everything below needs every run:
        # which identifiers are fixed (the same in both environments) is learned
        # from the seed and from what repeats across runs, and calibration
        # measures over all of them, the comparison run included.
        fixed = _collect_fixed(manifest, base_db_before, target_db_before, observed_runs)
        instability: MeasuredInstability | None = None
        if samples is not None:
            comparison_run = observed_runs[-1]
            samples.add_run(
                base_obs, target_obs, base_delta, target_delta, comparison_run.base_calls, comparison_run.target_calls
            )
            instability = samples.measure(
                manifest.normalize,
                fixed=fixed,
                declared_lists=manifest.database.unordered_lists if manifest.database else None,
            )

        db_diff = None
        if db is not None:
            assert base_delta is not None and target_delta is not None
            assert manifest.database is not None
            db_diff = DatastoreObserver.compare_deltas(
                base_delta,
                target_delta,
                manifest.normalize,
                fixed=fixed,
                unordered=instability.database_unordered if instability is not None else None,
                declared=manifest.database.unordered_lists,
                noise=instability.database if instability is not None else None,
            )

        # Observe outbound calls. One proxy pair per manifest outbound service,
        # paired positionally; compare() takes a single diff, so the per-service
        # diffs are concatenated into one.
        outbound_diff = _outbound_diff(handles, manifest.normalize, fixed, instability)
        if outbound_diff is not None:
            yield emit(
                "observing_outbound",
                f"Comparing {len(handles.base_proxy_observers)} outbound service(s)",
                {
                    "services": [o.service.name for o in handles.base_proxy_observers],
                    "only_in_base": len(outbound_diff.only_in_base),
                    "only_in_target": len(outbound_diff.only_in_target),
                    "changed": len(outbound_diff.changed),
                },
            )

        if instability is not None:
            yield emit(
                "calibration_complete",
                f"Calibrated over {instability.runs} run(s) per version: "
                f"{instability.unstable_field_count} nondeterministic field(s)",
                {
                    "runs": instability.runs,
                    "unstable_fields": instability.unstable_field_count,
                    "http": {
                        workflow: {str(step): sorted(paths) for step, paths in steps.items()}
                        for workflow, steps in instability.http.items()
                    },
                    "database": {dataset: sorted(paths) for dataset, paths in instability.database.items()},
                    "database_unordered": {
                        dataset: sorted(lists) for dataset, lists in instability.database_unordered.items()
                    },
                    "outbound": {group: sorted(paths) for group, paths in instability.outbound.items()},
                },
            )

        duration = time.monotonic() - start

        # Compare
        yield emit("comparing", "Comparing observations")
        result = compare(
            http_diffs=http_diffs,
            database_diff=db_diff,
            database_type=manifest.database.type if db_diff is not None and manifest.database else None,
            outbound_diff=outbound_diff,
            normalize_config=manifest.normalize,
            total_workflows=len(workflow_results),
            total_steps=total_steps,
            duration_seconds=round(duration, 2),
            instability=instability,
            fixed=fixed,
            database_image=handles.database_image,
            database_version=database_version,
            run_notices={code: sorted(names) for code, names in run_notices.items()},
        )

        # AI layer: intent extraction + finding classification. Advisory only —
        # the findings above are already final, so any failure here degrades to
        # plain output rather than failing the run.
        intent = None
        classification = None
        proposal = None
        if diff_text is not None:
            yield emit(
                "classifying",
                f"Classifying {len(result.findings)} finding(s) against the change's intent",
                {"findings": len(result.findings)},
            )
            intent, classification = _classify(diff_text, pr_description, result.findings)
            if generate_workflows:
                proposal = _propose_workflows(diff_text, pr_description)

        # Persist the run for the web dashboard
        result_payload = result.model_dump(mode="json")
        intent_payload = intent.model_dump(mode="json") if intent else None
        classification_payload = classification.model_dump(mode="json") if classification else None
        proposal_payload = proposal.model_dump(mode="json") if proposal else None

        yield emit("persisting", "Saving the run")
        run_id = save_run(
            manifest_path=str(manifest_path) if manifest_path is not None else "",
            app_name=manifest.app.name,
            result=result_payload,
            intent=intent_payload,
            classification=classification_payload,
            # A copy: the generator keeps emitting after this call, and what was
            # persisted must not change under the store afterwards.
            events=list(emitted_events),
        )

        yield emit(
            "done",
            f"Run complete: {len(result.findings)} finding(s)",
            {
                "result": result_payload,
                "intent": intent_payload,
                "classification": classification_payload,
                "proposed_workflows": proposal_payload,
                "run_id": run_id,
                # Live models, for an in-process caller that wants to render
                # them rather than re-parse the payloads above.
                "models": {
                    "result": result,
                    "intent": intent,
                    "classification": classification,
                    "proposal": proposal,
                },
            },
        )

    except (OrchestratorError, RunnerError) as exc:
        yield _error_event(exc)
    except Exception as exc:  # noqa: BLE001 - re-raised by the caller via data["exception"]
        yield _error_event(exc)
    finally:
        if orchestrator:
            orchestrator.cleanup()


@dataclass(frozen=True)
class _DatabaseObservation:
    """Which adapter reads the database, and which datasets each version observes."""

    adapter: DatastoreAdapter
    base_datasets: list[str]
    target_datasets: list[str]
    # True when the manifest named no datasets and these were discovered.
    discovered: bool

    @property
    def all_datasets(self) -> list[str]:
        return sorted(set(self.base_datasets) | set(self.target_datasets))


def _resolve_datasets(manifest: Manifest, handles: RunHandles) -> _DatabaseObservation:
    """The datasets to observe: the manifest's list, or every keyed dataset each version has.

    Discovery runs once, per version, before anything is snapshotted: a
    migration the target runs on startup can give it a dataset base doesn't
    have, and each version must snapshot only datasets that exist in its own
    database. The deltas are compared per dataset, so a dataset one side
    lacks reads as "no change" on that side. A dataset a workflow creates
    mid-run is found by listing again after the workflows (_datasets_after).
    """
    assert manifest.database is not None
    adapter = get_adapter(manifest.database.type)
    if manifest.database.observe_datasets:
        datasets = list(manifest.database.observe_datasets)
        return _DatabaseObservation(adapter, datasets, datasets, discovered=False)

    base_datasets = adapter.observer(handles.base_database_dsn).discover_datasets()
    target_datasets = adapter.observer(handles.target_database_dsn).discover_datasets()
    if not base_datasets and not target_datasets:
        log.warning(
            "database_observation_empty", reason="no keyed user datasets were discovered in either database"
        )
    undiscovered = sorted(set(manifest.database.unordered_lists) - set(base_datasets) - set(target_datasets))
    if undiscovered:
        log.warning(
            "database.unordered_lists names datasets discovery did not find; their entries have no effect",
            datasets=undiscovered,
        )
    return _DatabaseObservation(adapter, base_datasets, target_datasets, discovered=True)


@dataclass(frozen=True)
class _RunObservation:
    """What one run of every workflow observed on each version."""

    base_http: list[HttpObservation]
    target_http: list[HttpObservation]
    base_delta: DBDiff | None
    target_delta: DBDiff | None
    # Outbound service name -> the calls its proxy recorded in this run.
    base_calls: dict[str, list[OutboundCall]] = field(default_factory=dict)
    target_calls: dict[str, list[OutboundCall]] = field(default_factory=dict)

    def documents(self, side: str) -> list[Any]:
        """Each document the run observed on one side, for finding identifiers.

        A document is read with paths relative to itself, the same paths the
        comparison uses: a response body, each record of the database delta (a
        modified record's key, before and after values), and each outbound
        call's path segments, query and body.
        """
        http = self.base_http if side == "base" else self.target_http
        delta = self.base_delta if side == "base" else self.target_delta
        calls = self.base_calls if side == "base" else self.target_calls
        documents: list[Any] = [observation.body for observation in http]
        if delta is not None:
            for dataset_diff in delta.datasets.values():
                documents += dataset_diff.inserted + dataset_diff.deleted
                for change in dataset_diff.modified:
                    documents += [change.key, change.before, change.after]
        for item in call_items([call for service_calls in calls.values() for call in service_calls], ""):
            documents += [value for _, value in item.parts]
        return documents


def _collect_fixed(
    manifest: Manifest,
    base_seed: Snapshot | None,
    target_seed: Snapshot | None,
    runs: list[_RunObservation],
) -> frozenset[str]:
    """The identifier values known to be the same in both environments (see matching.collect_fixed).

    The seed is both versions' before-snapshot of the comparison run; the runs
    are every calibration run plus the comparison run.
    """
    config = manifest.normalize

    def seed_identifiers(seed: Snapshot | None) -> set[str] | None:
        if seed is None:
            return None
        return document_identifiers((record for records in seed.datasets.values() for record in records), config)

    fixed = fixed_from_identifiers(
        seed_base=seed_identifiers(base_seed),
        seed_target=seed_identifiers(target_seed),
        runs_base=[document_identifiers(run.documents("base"), config) for run in runs],
        runs_target=[document_identifiers(run.documents("target"), config) for run in runs],
    )
    log.info("fixed identifiers collected", fixed=len(fixed), runs=len(runs))
    return frozenset(fixed)


def _datasets_after(db: _DatabaseObservation, dsn: str | None, before: list[str]) -> list[str]:
    """The datasets one version's after-snapshot reads: those it read before, then any found since.

    Only when the manifest names no datasets: a dataset a workflow created
    (some databases create one on its first write) is discovered after the
    workflows, and read against an empty before.
    """
    if not db.discovered:
        return before
    found = db.adapter.observer(dsn).discover_datasets()
    new = sorted(set(found) - set(before))
    if new:
        log.info("datasets created during the workflows", datasets=new)
    return [*before, *new]


def _snapshot_after(
    observer: DatastoreObserver,
    before: Snapshot,
    before_datasets: list[str],
    after_datasets: list[str],
    manifest: Manifest,
) -> tuple[Snapshot, Snapshot]:
    """The after-snapshot, and the before it is diffed against: a dataset first seen after is empty before."""
    after = _settled(observer, after_datasets, manifest)
    new = after_datasets[len(before_datasets):]
    if new:
        before = Snapshot(
            datasets={**before.datasets, **{dataset: [] for dataset in new}},
            key_fields={**before.key_fields, **{dataset: after.key_fields[dataset] for dataset in new}},
        )
    return before, after


def _named_datasets_present(db: _DatabaseObservation, handles: RunHandles) -> set[str]:
    """Which of the manifest's observe_datasets either version has right now; nothing to check when discovered."""
    if db.discovered:
        return set()
    present: set[str] = set()
    for dsn in (handles.base_database_dsn, handles.target_database_dsn):
        present |= set(db.adapter.observer(dsn).list_datasets())
    return present & set(db.base_datasets)


def _database_notices(db: _DatabaseObservation, handles: RunHandles, seen: set[str]) -> dict[str, set[str]]:
    """What the comparison run could not observe in the database, as notice code -> names.

    seen is the named datasets either version had before or after the
    workflows; a named one never seen gets dataset_never_seen. When datasets
    are discovered, each one discovery skipped for having no key fields gets
    unkeyed_dataset. Then whatever the adapter reports
    (DatastoreAdapter.run_notices), for both versions.
    """
    notices: dict[str, set[str]] = {}
    if not db.discovered:
        never_seen = set(db.base_datasets) - seen
        if never_seen:
            log.warning("observe_datasets names datasets neither version has", datasets=sorted(never_seen))
            notices[NOTICE_DATASET_NEVER_SEEN] = never_seen
    else:
        for dsn in (handles.base_database_dsn, handles.target_database_dsn):
            assert dsn is not None
            observer = db.adapter.observer(dsn)
            datasets = observer.list_datasets()
            keys = observer.key_fields(datasets)
            unkeyed = {dataset for dataset in datasets if not keys.get(dataset)}
            if unkeyed:
                notices.setdefault(NOTICE_UNKEYED_DATASET, set()).update(unkeyed)
    for dsn in (handles.base_database_dsn, handles.target_database_dsn):
        assert dsn is not None
        for code, names in db.adapter.run_notices(dsn).items():
            notices.setdefault(code, set()).update(names)
    if notices:
        log.warning("database surface not fully observed", notices={c: sorted(n) for c, n in notices.items()})
    return notices


def _untouched(delta: DBDiff) -> bool:
    """Whether a version's comparison-run delta holds no change in any observed dataset."""
    return not any(d.inserted or d.deleted or d.modified for d in delta.datasets.values())


def _observe_once(
    manifest: Manifest,
    handles: RunHandles,
    db: _DatabaseObservation | None,
) -> _RunObservation:
    """One silent calibration run: every workflow against both versions, observed.

    Observes the same surfaces the comparison run does — HTTP responses and,
    when db is given, each version's database delta.
    """
    if db is not None:
        base_before = db.adapter.observer(handles.base_database_dsn).snapshot(db.base_datasets)
        target_before = db.adapter.observer(handles.target_database_dsn).snapshot(db.target_datasets)

    with httpx.Client() as client:
        workflow_results: list[WorkflowResult] = run_workflows(manifest.workflows, handles, client=client)
    base_http, target_http = HttpObserver().observe(workflow_results)
    base_calls, target_calls = _recorded_calls(handles)

    if db is None:
        return _RunObservation(base_http, target_http, None, None, base_calls, target_calls)
    base_before, base_after = _snapshot_after(
        db.adapter.observer(handles.base_database_dsn), base_before, db.base_datasets,
        _datasets_after(db, handles.base_database_dsn, db.base_datasets), manifest,
    )
    target_before, target_after = _snapshot_after(
        db.adapter.observer(handles.target_database_dsn), target_before, db.target_datasets,
        _datasets_after(db, handles.target_database_dsn, db.target_datasets), manifest,
    )
    return _RunObservation(
        base_http,
        target_http,
        DatastoreObserver.diff(base_before, base_after),
        DatastoreObserver.diff(target_before, target_after),
        base_calls,
        target_calls,
    )


def _recorded_calls(handles: RunHandles) -> tuple[dict[str, list[OutboundCall]], dict[str, list[OutboundCall]]]:
    """Each version's recorded outbound calls, per service name, copied.

    Copied because a reset clears what the proxies recorded: a calibration run
    has to keep its calls before the versions are reset for the next run.
    """
    return (
        {observer.service.name: list(observer.calls) for observer in handles.base_proxy_observers},
        {observer.service.name: list(observer.calls) for observer in handles.target_proxy_observers},
    )


def _settled(observer: DatastoreObserver, datasets: list[str], manifest: Manifest) -> Snapshot:
    """An after-snapshot taken once the version's writes have landed (see settled_snapshot)."""
    assert manifest.database is not None
    return observer.settled_snapshot(
        datasets,
        timeout_s=manifest.database.settle_timeout,
        interval_s=manifest.database.settle_interval,
    )


def _outbound_diff(
    handles: RunHandles,
    config: NormalizeConfig,
    fixed: frozenset[str],
    instability: MeasuredInstability | None,
) -> OutboundCallDiff | None:
    """Diff each service's base proxy against its target proxy, merged into one.

    Each service is its own identity scope. Paths calibration measured as
    unstable for an endpoint are set aside.

    Returns None when no proxies ran — a manifest without outbound services, or
    a direct-attach run, has nothing to compare, which is different from having
    compared and found no calls.

    The two lists are paired positionally, as the orchestrator builds them. A
    mismatch in length would mean the pair no longer describes the same service,
    so it fails rather than silently comparing the wrong ones.
    """
    base_observers = handles.base_proxy_observers
    target_observers = handles.target_proxy_observers
    if not base_observers and not target_observers:
        return None
    if len(base_observers) != len(target_observers):
        raise ValueError(
            "proxy observers are not paired: "
            f"{len(base_observers)} for base, {len(target_observers)} for target"
        )

    merged = OutboundCallDiff()
    unstable = instability.outbound_noise() if instability is not None else None
    for base_observer, target_observer in zip(base_observers, target_observers):
        diff = ProxyObserver.diff(
            base_observer.calls,
            target_observer.calls,
            config,
            service=base_observer.service.name,
            fixed=fixed,
            unstable=unstable,
        )
        merged.in_both.extend(diff.in_both)
        merged.changed.extend(diff.changed)
        merged.suppressed += diff.suppressed
        merged.matching_exhausted = merged.matching_exhausted or diff.matching_exhausted
        merged.only_in_base.extend(diff.only_in_base)
        merged.only_in_target.extend(diff.only_in_target)
    return merged


def _error_event(exc: Exception) -> RunEvent:
    """Terminal event for a failed run, carrying the exception for the caller.

    The exception object rides along under a local-only key so an in-process
    caller can decide what to do with it — the CLI re-raises anything that
    isn't an OrchestratorError, RunnerError or UnobservableDatasetError (a
    manifest naming a dataset that can't be observed) rather than swallowing a bug.
    """
    return _event(
        "error",
        str(exc),
        {
            "error": str(exc),
            "error_type": type(exc).__name__,
            "expected": isinstance(exc, (OrchestratorError, RunnerError, UnobservableDatasetError)),
            "exception": exc,
        },
    )


def _classify(
    diff: str,
    pr_description: str | None,
    findings: list,
) -> tuple[ChangeIntent | None, ClassificationResult | None]:
    """Extract intent from the diff and classify findings against it.

    Returns (None, None) when the AI layer can't run or fails — the engine's
    findings are complete without it, so a missing API key or a bad reply
    should not cost the user their comparison.
    """
    if not os.environ.get("ANTHROPIC_API_KEY"):
        log.warning(
            "ai_classification_skipped",
            reason="ANTHROPIC_API_KEY is not set",
        )
        return None, None

    try:
        intent = extract_intent(diff, pr_description)
    except IntentExtractionError as exc:
        log.error("intent_extraction_failed", error=str(exc))
        return None, None

    try:
        return intent, classify_findings(findings, intent)
    except ClassificationError as exc:
        log.error("classification_failed", error=str(exc))
        return intent, None


def _propose_workflows(
    diff: str,
    pr_description: str | None,
) -> WorkflowProposal | None:
    """Suggest workflows that exercise the change described by the diff.

    Advisory like the rest of the AI layer: returns None on any failure so a bad
    reply costs the suggestion, not the run.
    """
    if not os.environ.get("ANTHROPIC_API_KEY"):
        log.warning(
            "workflow_generation_skipped",
            reason="ANTHROPIC_API_KEY is not set",
        )
        return None

    routes = extract_routes_from_diff(diff)
    tables = extract_tables_from_diff(diff)
    log.info("scaffold_extracted", routes=len(routes), tables=len(tables))

    try:
        return generate_workflows(diff, routes, tables, pr_description)
    except WorkflowGenerationError as exc:
        log.error("workflow_generation_failed", error=str(exc))
        return None
