"""Unit tests for the run pipeline.

Everything the pipeline touches from outside the process — Docker via the
orchestrator, HTTP via the runner, Postgres via the observer, the SQLite store,
and the Anthropic API — is patched in the ``engine.pipeline`` namespace, so no
test here needs a daemon, a database, a network, or an API key.
"""

from __future__ import annotations

import json
from contextlib import ExitStack, contextmanager
from typing import Any, Iterator
from unittest.mock import ANY, MagicMock, patch

import pytest
from structlog.testing import capture_logs

from ai.classifier import ClassificationResult, ClassifiedFinding
from ai.intent import ChangeIntent
from ai.workflow_gen import ProposedWorkflow, WorkflowProposal
from engine import pipeline as pipeline_module
from engine.datastores import mongodb as mongo_adapter
from engine.datastores import mysql as mysql_adapter
from engine.datastores import postgres as pg_adapter
from engine.datastores import sqlite as sqlite_adapter
from engine.comparator import ComparisonMetadata, ComparisonResult, Finding, NoiseSummary
from engine.manifest import Manifest, parse_manifest
from engine.observers.proxy import OutboundCall
from engine.orchestrator import OrchestratorError, RunHandles
from engine.pipeline import RunEvent, run_pipeline
from engine.runner import ResponseCapture, RunnerError, StepResult, WorkflowResult


@contextmanager
def _patch_observer(observer_class: Any, adapter_module: Any = pg_adapter, name: str = "PostgresObserver") -> Iterator[None]:
    """Stand observer_class in for the datastore observer the pipeline uses.

    The pipeline gets observer instances from the adapter (which builds them
    from its module's observer class) and calls the shared diff and
    compare_deltas through DatastoreObserver, so both are patched.
    """
    with ExitStack() as stack:
        stack.enter_context(patch.object(adapter_module, name, observer_class))
        stack.enter_context(patch.object(pipeline_module, "DatastoreObserver", observer_class))
        yield

BASE_URL = "http://base.local"
TARGET_URL = "http://target.local"
BASE_DSN = "postgresql://u:p@localhost:5433/db"
TARGET_DSN = "postgresql://u:p@localhost:5434/db"


# -- fixtures and builders --------------------------------------------------


def _manifest_dict(
    *, with_database: bool = False, workflows: int = 1, calibration_runs: int = 1
) -> dict[str, Any]:
    # calibration_runs defaults to 1 here, one run per version, so a test that
    # isn't about calibration sees the single-run stage stream.
    data: dict[str, Any] = {
        "normalize": {"calibration_runs": calibration_runs},
        "app": {
            "name": "shop-api",
            "start": "uvicorn app.main:app --host 0.0.0.0 --port 8000",
            "port": 8000,
            "healthcheck": "/health",
        },
        "compare": {"base_ref": "main", "target_ref": "fix/checkout", "repo": "."},
        "workflows": [
            {"name": f"workflow-{i}", "steps": [{"method": "GET", "path": "/health"}]}
            for i in range(workflows)
        ],
    }
    if with_database:
        data["database"] = {
            "type": "postgres",
            "seed": "seed.sql",
            "observe_datasets": ["carts", "orders"],
        }
    return data


def _manifest(**kwargs: Any) -> Manifest:
    return parse_manifest(_manifest_dict(**kwargs))


def _handles(*, with_dsns: bool = False) -> RunHandles:
    return RunHandles(
        base_url=BASE_URL,
        target_url=TARGET_URL,
        base_database_dsn=BASE_DSN if with_dsns else None,
        target_database_dsn=TARGET_DSN if with_dsns else None,
    )


def _workflow_result(name: str, *, steps: int = 1) -> WorkflowResult:
    response = ResponseCapture(
        status_code=200,
        headers={"content-type": "application/json"},
        body={"ok": True},
        latency_ms=1.0,
    )
    return WorkflowResult(
        name=name,
        steps=[
            StepResult(
                method="GET",
                path="/health",
                base_response=response,
                target_response=response,
            )
            for _ in range(steps)
        ],
    )


def _comparison_result(findings: int = 1) -> ComparisonResult:
    return ComparisonResult(
        findings=[
            Finding(
                category="http",
                workflow_name="workflow-0",
                step_index=0,
                summary=f"GET /health: status 200 -> 40{i}",
                evidence_base={"status_code": 200},
                evidence_target={"status_code": 400 + i},
                severity="changed",
            )
            for i in range(findings)
        ],
        noise_summary=NoiseSummary(http_suppressed=2),
        metadata=ComparisonMetadata(total_workflows=1, total_steps=1, duration_seconds=1.5),
    )


class _Patched:
    """The pipeline's collaborators, all mocked, for one test."""

    def __init__(self, orchestrator: MagicMock, run_workflows: MagicMock, compare: MagicMock, save_run: MagicMock):
        self.orchestrator_class = orchestrator
        self.orchestrator = orchestrator.return_value
        self.run_workflows = run_workflows
        self.compare = compare
        self.save_run = save_run


@pytest.fixture
def patched(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Patched]:
    """Patch the orchestrator, runner, comparator, and store with mocks.

    Defaults describe a healthy run with no database: both versions come up,
    every workflow returns one step, and the comparison finds one difference.
    """
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    orchestrator_class = MagicMock()
    orchestrator_class.return_value.start.return_value = _handles()

    run_workflows = MagicMock(
        side_effect=lambda workflows, handles, client=None: [
            _workflow_result(workflow.name) for workflow in workflows
        ]
    )
    compare = MagicMock(return_value=_comparison_result())
    save_run = MagicMock(return_value="run-123")

    with (
        patch.object(pipeline_module, "Orchestrator", orchestrator_class),
        patch.object(pipeline_module, "run_workflows", run_workflows),
        patch.object(pipeline_module, "compare", compare),
        patch.object(pipeline_module, "save_run", save_run),
    ):
        yield _Patched(orchestrator_class, run_workflows, compare, save_run)


def _stages(events: list[RunEvent]) -> list[str]:
    return [event.stage for event in events]


def _only(events: list[RunEvent], stage: str) -> RunEvent:
    matching = [event for event in events if event.stage == stage]
    assert len(matching) == 1, f"expected exactly one {stage!r} event, got {len(matching)}"
    return matching[0]


# -- stage order -------------------------------------------------------------


def test_a_successful_run_yields_its_stages_in_order(patched: _Patched) -> None:
    events = list(run_pipeline(_manifest()))

    assert _stages(events) == [
        "environments_starting",
        "environments_ready",
        "workflow_started",
        "workflow_completed",
        "workflows_complete",
        "observing_http",
        "comparing",
        "persisting",
        "done",
    ]


def test_each_workflow_is_reported_as_it_starts_and_finishes(patched: _Patched) -> None:
    events = list(run_pipeline(_manifest(workflows=3)))

    assert _stages(events).count("workflow_started") == 3
    started = [event for event in events if event.stage == "workflow_started"]
    assert [event.data["name"] for event in started] == ["workflow-0", "workflow-1", "workflow-2"]
    assert [event.data["index"] for event in started] == [0, 1, 2]
    assert {event.data["total"] for event in started} == {3}
    assert started[0].message == "Running workflow: workflow-0"

    # started/completed alternate: nothing is reported complete before it runs.
    workflow_stages = [s for s in _stages(events) if s.startswith("workflow_")]
    assert workflow_stages == [
        "workflow_started",
        "workflow_completed",
        "workflow_started",
        "workflow_completed",
        "workflow_started",
        "workflow_completed",
    ]
    assert _only(events, "workflows_complete").data == {"count": 3}


def test_every_event_carries_a_message_and_a_timestamp(patched: _Patched) -> None:
    events = list(run_pipeline(_manifest()))

    assert all(event.message for event in events)
    timestamps = [event.timestamp for event in events]
    assert timestamps == sorted(timestamps)


def test_postgres_is_observed_before_and_after_the_workflows(patched: _Patched) -> None:
    patched.orchestrator.start.return_value = _handles(with_dsns=True)
    observer_class = MagicMock()

    with _patch_observer(observer_class):
        events = list(run_pipeline(_manifest(with_database=True)))

    assert _stages(events) == [
        "environments_starting",
        "environments_ready",
        "observing_database",
        "workflow_started",
        "workflow_completed",
        "workflows_complete",
        "observing_http",
        "observing_database",
        "comparing",
        "persisting",
        "done",
    ]
    phases = [e.data["phase"] for e in events if e.stage == "observing_database"]
    assert phases == ["before", "after"]
    # One snapshot per version per phase — the after one settled — and the
    # deltas are what gets compared.
    assert observer_class.return_value.snapshot.call_count == 2
    assert observer_class.return_value.settled_snapshot.call_count == 2
    assert patched.compare.call_args.kwargs["database_diff"] is observer_class.compare_deltas.return_value


def test_a_mysql_manifest_is_observed_by_the_mysql_observer(patched: _Patched) -> None:
    patched.orchestrator.start.return_value = _handles(with_dsns=True)
    mysql_class = MagicMock()
    postgres_class = MagicMock()
    data = _manifest_dict(with_database=True)
    data["database"]["type"] = "mysql"

    with (
        _patch_observer(mysql_class, mysql_adapter, "MySQLObserver"),
        patch.object(pg_adapter, "PostgresObserver", postgres_class),
    ):
        list(run_pipeline(parse_manifest(data)))

    assert mysql_class.return_value.snapshot.call_count == 2
    assert mysql_class.return_value.settled_snapshot.call_count == 2
    mysql_class.assert_any_call(BASE_DSN)
    mysql_class.assert_any_call(TARGET_DSN)
    postgres_class.assert_not_called()
    assert patched.compare.call_args.kwargs["database_diff"] is mysql_class.compare_deltas.return_value
    assert patched.compare.call_args.kwargs["database_type"] == "mysql"


def test_postgres_observation_is_skipped_without_dsns(patched: _Patched) -> None:
    events = list(run_pipeline(_manifest(with_database=True)))

    skipped = _only(events, "database_observation_skipped")
    assert skipped.data["reason"] == "a dsn is missing for one or both versions"
    assert "observing_database" not in _stages(events)
    assert patched.compare.call_args.kwargs["database_diff"] is None


def test_a_manifest_without_a_database_reports_nothing_skipped(patched: _Patched) -> None:
    events = list(run_pipeline(_manifest()))

    assert "database_observation_skipped" not in _stages(events)


# -- outbound calls ----------------------------------------------------------


def _proxy(service_name: str, calls: list[tuple[str, str]]) -> MagicMock:
    """A stopped proxy that has already recorded the given (method, path) calls."""
    proxy = MagicMock()
    proxy.service.name = service_name
    proxy.calls = [OutboundCall(method=method, path=path) for method, path in calls]
    return proxy


def test_outbound_calls_recorded_by_the_proxies_reach_the_comparator(patched: _Patched) -> None:
    handles = _handles()
    handles.base_proxy_observers = [_proxy("payments", [("POST", "/v1/authorize"), ("POST", "/v1/capture")])]
    handles.target_proxy_observers = [_proxy("payments", [("POST", "/v1/authorize")])]
    patched.orchestrator.start.return_value = handles

    events = list(run_pipeline(_manifest()))

    diff = patched.compare.call_args.kwargs["outbound_diff"]
    assert [call.path for call in diff.in_both] == ["/v1/authorize"]
    assert [call.path for call in diff.only_in_base] == ["/v1/capture"]
    assert diff.only_in_target == []

    observed = _only(events, "observing_outbound")
    assert observed.data["services"] == ["payments"]
    assert observed.data["only_in_base"] == 1


def test_every_outbound_service_is_diffed_into_one_result(patched: _Patched) -> None:
    handles = _handles()
    handles.base_proxy_observers = [
        _proxy("payments", [("POST", "/v1/authorize")]),
        _proxy("shipping", []),
    ]
    handles.target_proxy_observers = [
        _proxy("payments", []),
        _proxy("shipping", [("GET", "/rates")]),
    ]
    patched.orchestrator.start.return_value = handles

    list(run_pipeline(_manifest()))

    diff = patched.compare.call_args.kwargs["outbound_diff"]
    assert [call.path for call in diff.only_in_base] == ["/v1/authorize"]
    assert [call.path for call in diff.only_in_target] == ["/rates"]


def test_a_run_without_proxies_compares_no_outbound_calls(patched: _Patched) -> None:
    events = list(run_pipeline(_manifest()))

    # None, not an empty diff: nothing was observed, which is not the same as
    # having observed that neither version called out.
    assert patched.compare.call_args.kwargs["outbound_diff"] is None
    assert "observing_outbound" not in _stages(events)


def test_unpaired_proxies_fail_the_run(patched: _Patched) -> None:
    handles = _handles()
    handles.base_proxy_observers = [_proxy("payments", []), _proxy("shipping", [])]
    handles.target_proxy_observers = [_proxy("payments", [])]
    patched.orchestrator.start.return_value = handles

    events = list(run_pipeline(_manifest()))

    error = _only(events, "error")
    assert "not paired" in error.data["error"]
    assert error.data["expected"] is False
    patched.compare.assert_not_called()


# -- the done event ----------------------------------------------------------


def test_done_carries_what_compare_produced(patched: _Patched) -> None:
    result = _comparison_result(findings=2)
    patched.compare.return_value = result

    done = _only(list(run_pipeline(_manifest(), manifest_path="manifest.yaml")), "done")

    assert done.data["result"] == result.model_dump(mode="json")
    assert done.data["run_id"] == "run-123"
    assert done.data["intent"] is None
    assert done.data["classification"] is None
    assert done.data["proposed_workflows"] is None
    assert done.data["models"]["result"] is result


def test_done_carries_what_the_ai_layer_produced(patched: _Patched, monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    intent = ChangeIntent(
        summary="Reject checkouts with no city",
        changed_routes=["POST /api/checkout"],
        expected_behavior_changes=["400 instead of 200 for a missing city"],
    )
    classification = ClassificationResult(
        classifications=[
            ClassifiedFinding(
                finding_index=0,
                classification="intended",
                reasoning="the diff added this validation",
                confidence=0.9,
            )
        ],
        summary="one intended change",
    )

    with (
        patch.object(pipeline_module, "extract_intent", return_value=intent) as extract,
        patch.object(pipeline_module, "classify_findings", return_value=classification) as classify,
    ):
        events = list(run_pipeline(_manifest(), diff_text="--- a/app.py", pr_description="Validate city"))

    assert "classifying" in _stages(events)
    done = _only(events, "done")
    assert done.data["intent"] == intent.model_dump(mode="json")
    assert done.data["classification"] == classification.model_dump(mode="json")
    assert done.data["models"]["intent"] is intent
    assert done.data["models"]["classification"] is classification

    extract.assert_called_once_with("--- a/app.py", "Validate city")
    assert classify.call_args.args[0] == patched.compare.return_value.findings


def test_workflow_proposals_are_only_requested_when_asked_for(patched: _Patched, monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    proposal = WorkflowProposal(
        workflows=[ProposedWorkflow(name="checkout-no-city", rationale="covers the new branch", steps=[])],
        coverage_notes="one route covered",
    )

    with (
        patch.object(pipeline_module, "extract_intent", return_value=ChangeIntent(summary="s")),
        patch.object(pipeline_module, "classify_findings", return_value=ClassificationResult(summary="s")),
        patch.object(pipeline_module, "generate_workflows", return_value=proposal) as generate,
    ):
        without = _only(list(run_pipeline(_manifest(), diff_text="d")), "done")
        with_flag = _only(
            list(run_pipeline(_manifest(), diff_text="d", generate_workflows=True)), "done"
        )

    assert without.data["proposed_workflows"] is None
    assert with_flag.data["proposed_workflows"] == proposal.model_dump(mode="json")
    assert with_flag.data["models"]["proposal"] is proposal
    generate.assert_called_once()


def test_the_ai_layer_is_skipped_without_a_diff(patched: _Patched, monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")

    with patch.object(pipeline_module, "extract_intent") as extract:
        events = list(run_pipeline(_manifest()))

    assert "classifying" not in _stages(events)
    extract.assert_not_called()


def test_the_run_is_persisted_with_the_manifest_path_and_app_name(patched: _Patched) -> None:
    result = _comparison_result()
    patched.compare.return_value = result

    list(run_pipeline(_manifest(), manifest_path="demo/manifests/scenario1.yaml"))

    patched.save_run.assert_called_once_with(
        manifest_path="demo/manifests/scenario1.yaml",
        app_name="shop-api",
        result=result.model_dump(mode="json"),
        intent=None,
        classification=None,
        events=ANY,  # contents asserted below, under the event-stream tests
    )


def test_done_carries_the_id_the_store_minted(patched: _Patched) -> None:
    patched.save_run.return_value = "abc123def456"

    done = _only(list(run_pipeline(_manifest())), "done")

    assert done.data["run_id"] == "abc123def456"
    assert done.json_data()["run_id"] == "abc123def456"


# -- the persisted event stream ----------------------------------------------


def _saved_events(patched: _Patched) -> list[dict[str, Any]]:
    return patched.save_run.call_args.kwargs["events"]


def test_the_run_is_persisted_with_the_events_it_emitted(patched: _Patched) -> None:
    list(run_pipeline(_manifest(workflows=2)))

    # Every stage up to the store call, in the order it was yielded. "done"
    # cannot be in here: save_run is what mints the id that "done" carries.
    assert [event["stage"] for event in _saved_events(patched)] == [
        "environments_starting",
        "environments_ready",
        "workflow_started",
        "workflow_completed",
        "workflow_started",
        "workflow_completed",
        "workflows_complete",
        "observing_http",
        "comparing",
        "persisting",
    ]


def test_persisted_events_match_the_events_that_were_yielded(patched: _Patched) -> None:
    events = list(run_pipeline(_manifest(with_database=True)))
    saved = _saved_events(patched)

    # One stored dict per yielded event, up to and including "persisting".
    yielded = events[: len(saved)]
    assert [event.stage for event in yielded] == [event["stage"] for event in saved]
    for event, stored in zip(yielded, saved):
        assert stored == {
            "stage": event.stage,
            "message": event.message,
            "timestamp": event.timestamp,
            "data": event.json_data(),
        }


def test_persisted_events_are_self_contained(patched: _Patched) -> None:
    list(run_pipeline(_manifest()))

    for stored in _saved_events(patched):
        assert set(stored) == {"stage", "message", "timestamp", "data"}
        assert stored["message"]
        assert isinstance(stored["timestamp"], float)


def test_persisted_events_carry_each_workflow_by_name(patched: _Patched) -> None:
    list(run_pipeline(_manifest(workflows=3)))

    started = [e for e in _saved_events(patched) if e["stage"] == "workflow_started"]
    assert [e["data"]["name"] for e in started] == ["workflow-0", "workflow-1", "workflow-2"]
    assert [e["data"]["index"] for e in started] == [0, 1, 2]


def test_persisted_events_are_json_serializable(patched: _Patched, monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    intent = ChangeIntent(summary="s")

    with (
        patch.object(pipeline_module, "extract_intent", return_value=intent),
        patch.object(pipeline_module, "classify_findings", return_value=ClassificationResult(summary="s")),
    ):
        list(run_pipeline(_manifest(), diff_text="--- a/app.py"))

    saved = _saved_events(patched)
    assert "classifying" in [event["stage"] for event in saved]
    # The store writes these with json.dumps, so anything unserializable here
    # would fail the run at persist time rather than at review time.
    json.dumps(saved)


def test_the_live_only_payload_never_reaches_the_store(patched: _Patched) -> None:
    list(run_pipeline(_manifest()))

    for stored in _saved_events(patched):
        assert "models" not in (stored["data"] or {})
        assert "exception" not in (stored["data"] or {})


def test_a_failed_run_persists_nothing(patched: _Patched) -> None:
    patched.compare.side_effect = ValueError("bug in the comparator")

    events = list(run_pipeline(_manifest()))

    assert events[-1].stage == "error"
    patched.save_run.assert_not_called()


def test_json_data_drops_the_in_process_only_keys(patched: _Patched) -> None:
    done = _only(list(run_pipeline(_manifest())), "done")

    assert "models" in done.data
    assert "models" not in done.json_data()
    assert set(done.json_data()) == {"result", "intent", "classification", "proposed_workflows", "run_id"}


def test_run_event_rejects_unknown_fields() -> None:
    with pytest.raises(Exception):
        RunEvent(stage="done", message="m", timestamp=1.0, data=None, extra="nope")


# -- failures ----------------------------------------------------------------


def test_an_orchestrator_error_ends_the_run_cleanly(patched: _Patched) -> None:
    patched.orchestrator.start.side_effect = OrchestratorError("seed file not found: seed.sql")

    events = list(run_pipeline(_manifest()))

    assert _stages(events) == ["environments_starting", "error"]
    error = events[-1]
    assert error.data["error"] == "seed file not found: seed.sql"
    assert error.data["error_type"] == "OrchestratorError"
    assert error.data["expected"] is True
    assert isinstance(error.data["exception"], OrchestratorError)
    # The run stopped there: nothing was compared or saved.
    patched.compare.assert_not_called()
    patched.save_run.assert_not_called()
    patched.orchestrator.cleanup.assert_called_once_with()


def test_a_runner_error_mid_run_still_tears_the_environment_down(patched: _Patched) -> None:
    patched.run_workflows.side_effect = RunnerError("request failed: GET /health")

    events = list(run_pipeline(_manifest()))

    assert _stages(events) == [
        "environments_starting",
        "environments_ready",
        "workflow_started",
        "error",
    ]
    assert events[-1].data["expected"] is True
    patched.orchestrator.cleanup.assert_called_once_with()


def test_an_unexpected_error_is_reported_as_unexpected(patched: _Patched) -> None:
    patched.compare.side_effect = ValueError("bug in the comparator")

    events = list(run_pipeline(_manifest()))

    error = events[-1]
    assert error.stage == "error"
    assert error.data["error_type"] == "ValueError"
    assert error.data["expected"] is False
    assert isinstance(error.data["exception"], ValueError)
    patched.orchestrator.cleanup.assert_called_once_with()


def test_abandoning_the_generator_still_tears_the_environment_down(patched: _Patched) -> None:
    events = run_pipeline(_manifest())
    next(events)  # environments_starting
    next(events)  # environments_ready, so the orchestrator has started
    events.close()

    patched.orchestrator.cleanup.assert_called_once_with()


# -- direct mode -------------------------------------------------------------


def test_direct_mode_skips_orchestration_entirely(patched: _Patched) -> None:
    events = list(
        run_pipeline(
            _manifest(),
            base_url="http://localhost:8001/",
            target_url="http://localhost:8002/",
        )
    )

    patched.orchestrator_class.assert_not_called()
    assert _stages(events)[0] == "environments_starting"
    assert events[0].data["direct"] is True
    ready = _only(events, "environments_ready")
    # Trailing slashes are stripped so paths append cleanly.
    assert ready.data == {"base_url": "http://localhost:8001", "target_url": "http://localhost:8002"}
    assert _stages(events)[-1] == "done"


def test_direct_mode_passes_the_given_dsns_through(patched: _Patched) -> None:
    observer_class = MagicMock()

    with _patch_observer(observer_class):
        events = list(
            run_pipeline(
                _manifest(with_database=True),
                base_url=BASE_URL,
                target_url=TARGET_URL,
                base_db_dsn=BASE_DSN,
                target_db_dsn=TARGET_DSN,
            )
        )

    assert "database_observation_skipped" not in _stages(events)
    # Before and after the workflows: each version's snapshot, then each
    # version's dataset list (are the named datasets there at all?).
    assert [call.args[0] for call in observer_class.call_args_list] == [BASE_DSN, TARGET_DSN] * 4


def test_direct_mode_without_dsns_skips_database_observation(patched: _Patched) -> None:
    events = list(
        run_pipeline(_manifest(with_database=True), base_url=BASE_URL, target_url=TARGET_URL)
    )

    assert "database_observation_skipped" in _stages(events)
    assert _stages(events)[-1] == "done"


def test_direct_mode_runs_workflows_against_the_given_urls(patched: _Patched) -> None:
    list(run_pipeline(_manifest(), base_url=BASE_URL, target_url=TARGET_URL))

    handles = patched.run_workflows.call_args.args[1]
    assert handles.base_url == BASE_URL
    assert handles.target_url == TARGET_URL


def test_one_http_client_is_shared_across_workflows(patched: _Patched) -> None:
    list(run_pipeline(_manifest(workflows=3)))

    clients = {id(call.kwargs["client"]) for call in patched.run_workflows.call_args_list}
    assert len(clients) == 1


# -- calibration -------------------------------------------------------------


def _varying_runs(bodies: list[Any]) -> MagicMock:
    """A runner whose Nth call answers both versions with bodies[N]."""
    calls = iter(bodies)

    def run(workflows, handles, client=None):  # noqa: ANN001, ANN202 - mirrors run_workflows
        body = next(calls)
        response = ResponseCapture(status_code=200, headers={}, body=body, latency_ms=1.0)
        return [
            WorkflowResult(
                name=workflow.name,
                steps=[StepResult(method="GET", path="/health", base_response=response, target_response=response)],
            )
            for workflow in workflows
        ]

    return MagicMock(side_effect=run)


def test_calibration_runs_one_is_today_s_single_run(patched: _Patched) -> None:
    events = list(run_pipeline(_manifest(calibration_runs=1)))

    assert not [s for s in _stages(events) if s.startswith("calibrat")]
    patched.orchestrator.reset.assert_not_called()
    assert patched.run_workflows.call_count == 1
    assert patched.compare.call_args.kwargs["instability"] is None


def test_calibration_runs_the_workflows_n_times_per_version(patched: _Patched) -> None:
    patched.orchestrator.reset.return_value = _handles()

    events = list(run_pipeline(_manifest(calibration_runs=3)))

    assert _stages(events) == [
        "environments_starting",
        "environments_ready",
        "calibrating",
        "calibrating",
        "workflow_started",
        "workflow_completed",
        "workflows_complete",
        "observing_http",
        "calibration_complete",
        "comparing",
        "persisting",
        "done",
    ]
    assert [e.data["run"] for e in events if e.stage == "calibrating"] == [1, 2]
    # Two calibration runs plus the comparison run, each from a reset state.
    assert patched.run_workflows.call_count == 3
    assert patched.orchestrator.reset.call_count == 2
    complete = _only(events, "calibration_complete")
    assert complete.data["runs"] == 3
    assert complete.data["unstable_fields"] == 0


def test_fields_that_vary_across_runs_reach_the_comparator_as_measured_noise(patched: _Patched) -> None:
    patched.orchestrator.reset.return_value = _handles()
    patched.run_workflows.side_effect = _varying_runs(
        [{"ok": True, "nonce": 1}, {"ok": True, "nonce": 2}, {"ok": True, "nonce": 3}]
    ).side_effect

    events = list(run_pipeline(_manifest(calibration_runs=3)))

    instability = patched.compare.call_args.kwargs["instability"]
    assert instability.runs == 3
    assert instability.http_paths("workflow-0", 0) == {"body.nonce"}
    assert _only(events, "calibration_complete").data["http"] == {"workflow-0": {"0": ["body.nonce"]}}


def test_the_comparison_run_uses_the_handles_from_the_last_reset(patched: _Patched) -> None:
    reset_handles = RunHandles(
        base_url="http://base.reset", target_url="http://target.reset",
        base_database_dsn=None, target_database_dsn=None,
    )
    patched.orchestrator.reset.return_value = reset_handles

    list(run_pipeline(_manifest(calibration_runs=2)))

    assert patched.run_workflows.call_args.args[1] is reset_handles


def test_calibration_observes_the_database_on_every_run(patched: _Patched) -> None:
    patched.orchestrator.start.return_value = _handles(with_dsns=True)
    patched.orchestrator.reset.return_value = _handles(with_dsns=True)
    observer_class = MagicMock()
    observer_class.diff.return_value = pipeline_module.DBDiff(datasets={})

    with _patch_observer(observer_class):
        list(run_pipeline(_manifest(with_database=True, calibration_runs=3)))

    # Before and after (settled), per version, per run.
    assert observer_class.return_value.snapshot.call_count == 6
    assert observer_class.return_value.settled_snapshot.call_count == 6


def test_the_database_comparison_pairs_records_without_the_measured_noise(patched: _Patched) -> None:
    patched.orchestrator.start.return_value = _handles(with_dsns=True)
    patched.orchestrator.reset.return_value = _handles(with_dsns=True)
    observer_class = MagicMock()
    observer_class.diff.return_value = pipeline_module.DBDiff(datasets={})

    with _patch_observer(observer_class):
        list(run_pipeline(_manifest(with_database=True, calibration_runs=3)))

    instability = patched.compare.call_args.kwargs["instability"]
    assert observer_class.compare_deltas.call_args.kwargs["noise"] is instability.database


def test_without_calibration_the_database_comparison_gets_no_noise(patched: _Patched) -> None:
    patched.orchestrator.start.return_value = _handles(with_dsns=True)
    observer_class = MagicMock()
    observer_class.diff.return_value = pipeline_module.DBDiff(datasets={})

    with _patch_observer(observer_class):
        list(run_pipeline(_manifest(with_database=True, calibration_runs=1)))

    assert observer_class.compare_deltas.call_args.kwargs["noise"] is None


def test_attached_runs_skip_calibration_and_say_so(patched: _Patched) -> None:
    events = list(
        run_pipeline(_manifest(calibration_runs=3), base_url=BASE_URL, target_url=TARGET_URL)
    )

    skipped = _only(events, "calibration_skipped")
    assert skipped.data["calibration_runs"] == 3
    assert "calibrating" not in _stages(events)
    assert patched.run_workflows.call_count == 1
    assert patched.compare.call_args.kwargs["instability"] is None


def test_a_failed_reset_ends_the_run_and_tears_down(patched: _Patched) -> None:
    patched.orchestrator.reset.side_effect = OrchestratorError("failed to recreate base postgres database")

    events = list(run_pipeline(_manifest(calibration_runs=3)))

    assert events[-1].stage == "error"
    assert events[-1].data["error_type"] == "OrchestratorError"
    patched.orchestrator.cleanup.assert_called_once()


# -- settling before the after-snapshot ----------------------------------------


class _LiveDataset(pipeline_module.DatastoreObserver):
    """A datastore whose one dataset is a shared list, so a test can write to it late."""

    records: list[dict[str, Any]] = []

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def list_datasets(self) -> list[str]:
        return ["jobs"]

    def key_fields(self, datasets: list[str]) -> dict[str, list[str]]:
        return {dataset: ["id"] for dataset in datasets}

    def snapshot(self, datasets: list[str]) -> Any:
        return pipeline_module.Snapshot(
            datasets={dataset: [dict(record) for record in self.records] for dataset in datasets},
            key_fields={dataset: ["id"] for dataset in datasets},
        )


def test_a_write_landing_after_the_workflow_returns_is_captured(patched: _Patched) -> None:
    import threading

    patched.orchestrator.start.return_value = _handles(with_dsns=True)
    _LiveDataset.records = []
    late_write = threading.Timer(0.3, lambda: _LiveDataset.records.append({"id": 1, "status": "fulfilled"}))
    original = patched.run_workflows.side_effect

    def run_then_write_later(workflows, handles, client=None):  # noqa: ANN001, ANN202
        # The app has answered; its background job writes 300ms later.
        late_write.start()
        return original(workflows, handles, client=client)

    patched.run_workflows.side_effect = run_then_write_later
    data = _manifest_dict(with_database=True)
    data["database"].update({"observe_datasets": ["jobs"], "settle_timeout": 3.0, "settle_interval": 0.2})

    with _patch_observer(_LiveDataset):
        list(run_pipeline(parse_manifest(data)))
    late_write.join()

    db_diff = patched.compare.call_args.kwargs["database_diff"]
    assert db_diff.datasets["jobs"].inserted == [{"id": 1, "status": "fulfilled"}]



# -- dataset discovery ---------------------------------------------------------------


def _discovering_observer(datasets_by_dsn: dict[str, list[str]]) -> MagicMock:
    """An observer class whose instances discover the given datasets for their dsn."""

    def make(dsn: str) -> MagicMock:
        instance = MagicMock()
        instance.discover_datasets.return_value = datasets_by_dsn[dsn]
        return instance

    observer_class = MagicMock(side_effect=make)
    observer_class.diff.return_value = pipeline_module.DBDiff(datasets={})
    return observer_class


def test_a_manifest_without_observe_datasets_observes_every_discovered_dataset(patched: _Patched) -> None:
    patched.orchestrator.start.return_value = _handles(with_dsns=True)
    data = _manifest_dict(with_database=True)
    del data["database"]["observe_datasets"]
    observer_class = _discovering_observer({BASE_DSN: ["carts", "orders"], TARGET_DSN: ["carts", "orders"]})

    with _patch_observer(observer_class):
        events = list(run_pipeline(parse_manifest(data)))

    before = [e for e in events if e.stage == "observing_database"][0]
    assert before.data["datasets"] == ["carts", "orders"]
    assert before.data["discovered"] is True


def test_each_version_snapshots_only_the_datasets_it_has(patched: _Patched) -> None:
    patched.orchestrator.start.return_value = _handles(with_dsns=True)
    data = _manifest_dict(with_database=True)
    data["database"]["observe_datasets"] = []
    instances: dict[str, MagicMock] = {}
    datasets_by_dsn = {BASE_DSN: ["orders"], TARGET_DSN: ["orders", "refunds"]}

    def make(dsn: str) -> MagicMock:
        instance = instances.setdefault(dsn, MagicMock())
        instance.discover_datasets.return_value = datasets_by_dsn[dsn]
        return instance

    observer_class = MagicMock(side_effect=make)
    with _patch_observer(observer_class):
        events = list(run_pipeline(parse_manifest(data)))

    assert instances[BASE_DSN].snapshot.call_args.args[0] == ["orders"]
    assert instances[TARGET_DSN].snapshot.call_args.args[0] == ["orders", "refunds"]
    assert instances[TARGET_DSN].settled_snapshot.call_args.args[0] == ["orders", "refunds"]
    before = [e for e in events if e.stage == "observing_database"][0]
    assert before.data["datasets"] == ["orders", "refunds"]


def test_listed_datasets_are_used_as_given_without_discovery(patched: _Patched) -> None:
    patched.orchestrator.start.return_value = _handles(with_dsns=True)
    observer_class = MagicMock()

    with _patch_observer(observer_class):
        events = list(run_pipeline(_manifest(with_database=True)))

    observer_class.return_value.discover_datasets.assert_not_called()
    assert observer_class.return_value.snapshot.call_args.args[0] == ["carts", "orders"]
    assert [e for e in events if e.stage == "observing_database"][0].data["discovered"] is False


# -- fixed identifiers ------------------------------------------------------------


def _run(base_body: Any, target_body: Any) -> "pipeline_module._RunObservation":
    from engine.observers.http import HttpObservation

    def obs(body: Any) -> HttpObservation:
        return HttpObservation(workflow="w", step_index=0, method="GET", path="/x", status_code=200, body=body)

    return pipeline_module._RunObservation([obs(base_body)], [obs(target_body)], None, None)


def test_an_identifier_repeated_in_every_run_is_fixed_and_a_fresh_one_is_not() -> None:
    manifest = _manifest()
    runs = [_run({"product": "11111111-0000-4000-8000-000000000001", "order": f"aaaaaaaa-0000-4000-8000-00000000000{n}"},
                 {"product": "22222222-0000-4000-8000-000000000002", "order": f"bbbbbbbb-0000-4000-8000-00000000000{n}"})
            for n in range(3)]

    fixed = pipeline_module._collect_fixed(manifest, None, None, runs)

    assert fixed == {"11111111-0000-4000-8000-000000000001", "22222222-0000-4000-8000-000000000002"}


def test_declared_identifier_fields_are_read_relative_to_each_body() -> None:
    manifest = _manifest()
    manifest.normalize.uuid_fields = ["product_id"]
    runs = [_run({"product_id": "sku_1"}, {"product_id": "sku_2"}) for _ in range(2)]

    assert pipeline_module._collect_fixed(manifest, None, None, runs) == {"sku_1", "sku_2"}


def test_seeded_identifiers_are_fixed() -> None:
    from engine.observers.datastore import Snapshot

    seed = Snapshot(datasets={"products": [{"id": "33333333-0000-4000-8000-000000000003"}]},
                    key_fields={"products": ["id"]})

    fixed = pipeline_module._collect_fixed(_manifest(), seed, seed, [_run({}, {})])

    assert fixed == {"33333333-0000-4000-8000-000000000003"}


def test_unordered_lists_naming_an_undiscovered_dataset_warn_and_the_rest_reach_the_comparison(
    patched: _Patched,
) -> None:
    patched.orchestrator.start.return_value = _handles(with_dsns=True)
    data = _manifest_dict(with_database=True)
    del data["database"]["observe_datasets"]
    data["database"]["unordered_lists"] = {"carts": ["tags"], "gone": ["codes"]}
    observer_class = _discovering_observer({BASE_DSN: ["carts"], TARGET_DSN: ["carts"]})

    with _patch_observer(observer_class), capture_logs() as logs:
        list(run_pipeline(parse_manifest(data)))

    warnings = [e for e in logs if e["log_level"] == "warning" and "unordered_lists" in e["event"]]
    assert [w["datasets"] for w in warnings] == [["gone"]]
    assert observer_class.compare_deltas.call_args.kwargs["declared"] == {"carts": ["tags"], "gone": ["codes"]}


def test_the_database_image_the_orchestrator_ran_reaches_the_comparison(patched: _Patched) -> None:
    handles = _handles(with_dsns=True)
    handles.database_image = "postgres:13-alpine"
    patched.orchestrator.start.return_value = handles

    with _patch_observer(MagicMock()):
        list(run_pipeline(parse_manifest(_manifest_dict(with_database=True))))

    assert patched.compare.call_args.kwargs["database_image"] == "postgres:13-alpine"


# -- datasets created at runtime, and what the run could not observe ------------------
#
# A fake datastore whose state is a dict per dsn, so a workflow can create a
# dataset the way a document store does: on its first write.


class _FakeStore(pipeline_module.DatastoreObserver):
    state: dict[str, dict[str, list[dict[str, Any]]]] = {}
    # Datasets with no key fields.
    unkeyed: set[str] = set()

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def list_datasets(self) -> list[str]:
        return sorted(self.state.setdefault(self.dsn, {}))

    def key_fields(self, datasets: list[str]) -> dict[str, list[str]]:
        return {dataset: [] if dataset in self.unkeyed else ["_id"] for dataset in datasets}

    def snapshot(self, datasets: list[str]) -> Any:
        tables = self.state.setdefault(self.dsn, {})
        return pipeline_module.Snapshot(
            datasets={d: [dict(r) for r in tables.get(d, [])] for d in datasets},
            key_fields={d: ["_id"] for d in datasets},
        )


class _FakeAdapter(pg_adapter.PostgresAdapter):
    name = "fakestore"
    label = "FakeStore"
    notices: dict[str, dict[str, list[str]]] = {}

    def observer(self, dsn: str) -> Any:
        return _FakeStore(dsn)

    def run_notices(self, dsn: str) -> dict[str, list[str]]:
        return self.notices.get(dsn, {})

    def database_version(self, dsn: str) -> str | None:
        return f"9.9 at {dsn}"


@pytest.fixture
def fakestore(patched: _Patched) -> Iterator[_Patched]:
    from engine.datastores.registry import register_adapter, unregister_adapter

    register_adapter(_FakeAdapter())
    _FakeStore.state = {BASE_DSN: {"products": [{"_id": "p1", "stock": 5}]},
                        TARGET_DSN: {"products": [{"_id": "p1", "stock": 5}]}}
    _FakeAdapter.notices = {}
    _FakeStore.unkeyed = set()
    patched.orchestrator.start.return_value = _handles(with_dsns=True)
    patched.orchestrator.reset.return_value = _handles(with_dsns=True)
    try:
        yield patched
    finally:
        unregister_adapter("fakestore")


def _fakestore_manifest(*, observe: list[str] | None = None, calibration_runs: int = 1) -> Manifest:
    data = _manifest_dict(with_database=True, calibration_runs=calibration_runs)
    data["database"] = {"type": "fakestore", "seed": "seed.json", "settle_timeout": 0}
    if observe is not None:
        data["database"]["observe_datasets"] = observe
    return parse_manifest(data)


def _writes_on_run(patched: _Patched, writes: dict[str, tuple[str, dict[str, Any]]]) -> list[int]:
    """Each workflow run inserts one record per dsn, into a dataset it may create; returns the run counter."""
    original = patched.run_workflows.side_effect
    runs = [0]

    def run(workflows, handles, client=None):  # noqa: ANN001, ANN202
        runs[0] += 1
        for dsn, (dataset, record) in writes.items():
            _FakeStore.state[dsn].setdefault(dataset, []).append({**record, "_id": f"{record['_id']}-{runs[0]}"})
        return original(workflows, handles, client=client)

    patched.run_workflows.side_effect = run
    return runs


WRITES_PRODUCTS = {BASE_DSN: ("products", {"_id": "p"}), TARGET_DSN: ("products", {"_id": "p"})}


def test_a_dataset_a_workflow_creates_is_observed_against_an_empty_before(fakestore: _Patched) -> None:
    _writes_on_run(fakestore, {BASE_DSN: ("order_events", {"_id": "e"}), TARGET_DSN: ("orders_events", {"_id": "e"})})

    events = list(run_pipeline(_fakestore_manifest()))

    db_diff = fakestore.compare.call_args.kwargs["database_diff"]
    assert db_diff.datasets["order_events"].deleted == [{"_id": "e-1"}]  # base wrote it, target never did
    assert db_diff.datasets["orders_events"].inserted == [{"_id": "e-1"}]
    phases = [e.data for e in events if e.stage == "observing_database"]
    assert phases[0]["datasets"] == ["products"]
    assert phases[1]["datasets"] == ["order_events", "orders_events", "products"]


def test_calibration_runs_discover_runtime_datasets_too(fakestore: _Patched) -> None:
    from engine.calibration import CalibrationSamples

    _writes_on_run(fakestore, {BASE_DSN: ("order_events", {"_id": "e"}), TARGET_DSN: ("order_events", {"_id": "e"})})
    added: list[Any] = []
    real_add = CalibrationSamples.add_run

    def spy(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        added.append(args[2])  # the base delta
        return real_add(self, *args, **kwargs)

    def reset() -> RunHandles:
        # A reset drops what the workflows created, as the real one does.
        for dsn in (BASE_DSN, TARGET_DSN):
            _FakeStore.state[dsn] = {"products": [{"_id": "p1", "stock": 5}]}
        return _handles(with_dsns=True)

    fakestore.orchestrator.reset.side_effect = reset
    with patch.object(CalibrationSamples, "add_run", spy):
        list(run_pipeline(_fakestore_manifest(calibration_runs=2)))

    assert len(added) == 2
    for base_delta in added:  # the calibration run and the comparison run
        assert [r["_id"][:1] for r in base_delta.datasets["order_events"].inserted] == ["e"]


def test_a_named_dataset_neither_version_ever_has_is_a_notice(fakestore: _Patched) -> None:
    _writes_on_run(fakestore, {BASE_DSN: ("orders", {"_id": "o"}), TARGET_DSN: ("orders", {"_id": "o"})})

    list(run_pipeline(_fakestore_manifest(observe=["products", "orders", "ordres"])))

    # "orders" appears only after the workflows; "ordres" never does.
    assert fakestore.compare.call_args.kwargs["run_notices"] == {"dataset_never_seen": ["ordres"]}


def test_named_datasets_that_exist_raise_no_notice(fakestore: _Patched) -> None:
    _writes_on_run(fakestore, WRITES_PRODUCTS)  # a workflow that writes: no database_untouched
    list(run_pipeline(_fakestore_manifest(observe=["products"])))
    assert fakestore.compare.call_args.kwargs["run_notices"] == {}


def test_the_adapter_s_run_notices_from_both_versions_reach_the_comparison(fakestore: _Patched) -> None:
    _FakeAdapter.notices = {
        BASE_DSN: {"unobserved_database_written": ["shop"]},
        TARGET_DSN: {"unobserved_database_written": ["shop", "audit"]},
    }
    _writes_on_run(fakestore, WRITES_PRODUCTS)  # a workflow that writes: no database_untouched
    list(run_pipeline(_fakestore_manifest()))
    assert fakestore.compare.call_args.kwargs["run_notices"] == {"unobserved_database_written": ["audit", "shop"]}


def test_the_default_adapter_hook_adds_no_notices() -> None:
    assert pg_adapter.PostgresAdapter().run_notices(BASE_DSN) == {}
    assert mysql_adapter.MySQLAdapter().run_notices("mysql://u:p@h/db") == {}


def test_discovered_datasets_without_key_fields_are_a_notice_naming_them(fakestore: _Patched) -> None:
    _FakeStore.unkeyed = {"audit_log"}
    _FakeStore.state[BASE_DSN]["audit_log"] = [{"v": 1}]
    _FakeStore.state[TARGET_DSN]["audit_log"] = [{"v": 1}]
    _writes_on_run(fakestore, WRITES_PRODUCTS)  # a workflow that writes: no database_untouched

    events = list(run_pipeline(_fakestore_manifest()))

    assert fakestore.compare.call_args.kwargs["run_notices"] == {"unkeyed_dataset": ["audit_log"]}
    assert [e.data for e in events if e.stage == "observing_database"][-1]["datasets"] == ["products"]


def test_named_datasets_raise_no_unkeyed_notice_for_tables_the_manifest_left_out(fakestore: _Patched) -> None:
    _FakeStore.unkeyed = {"audit_log"}
    _FakeStore.state[BASE_DSN]["audit_log"] = [{"v": 1}]
    _writes_on_run(fakestore, WRITES_PRODUCTS)  # a workflow that writes: no database_untouched
    list(run_pipeline(_fakestore_manifest(observe=["products"])))
    assert fakestore.compare.call_args.kwargs["run_notices"] == {}


def test_the_adapter_s_database_version_reaches_the_comparison(fakestore: _Patched) -> None:
    list(run_pipeline(_fakestore_manifest()))
    assert fakestore.compare.call_args.kwargs["database_version"] == f"9.9 at {BASE_DSN}"


def test_the_default_adapter_hook_records_no_version() -> None:
    assert pg_adapter.PostgresAdapter().database_version(BASE_DSN) is None


# -- database_untouched: no workflow changed the observed database -----------------------


def test_a_run_whose_workflows_change_nothing_in_either_version_is_a_notice(fakestore: _Patched) -> None:
    list(run_pipeline(_fakestore_manifest()))
    hint = _FakeAdapter().connection_hint()
    assert fakestore.compare.call_args.kwargs["run_notices"] == {"database_untouched": [hint]}


@pytest.mark.parametrize("side", [BASE_DSN, TARGET_DSN])
def test_a_write_in_either_version_raises_no_untouched_notice(fakestore: _Patched, side: str) -> None:
    _writes_on_run(fakestore, {side: ("products", {"_id": "p"})})
    list(run_pipeline(_fakestore_manifest()))
    assert "database_untouched" not in fakestore.compare.call_args.kwargs["run_notices"]


def test_a_modified_or_deleted_record_counts_as_a_write(fakestore: _Patched) -> None:
    def run(workflows: Any, handles: Any, client: Any = None) -> list[WorkflowResult]:
        _FakeStore.state[TARGET_DSN]["products"] = [{"_id": "p1", "stock": 4}]
        _FakeStore.state[BASE_DSN]["products"] = []
        return [_workflow_result(workflow.name) for workflow in workflows]

    fakestore.run_workflows.side_effect = run
    list(run_pipeline(_fakestore_manifest()))
    assert "database_untouched" not in fakestore.compare.call_args.kwargs["run_notices"]


def test_only_the_comparison_run_decides_untouched(fakestore: _Patched) -> None:
    """A calibration run that wrote doesn't count: the notice is about the run being compared."""
    runs = {"n": 0}

    def run(workflows: Any, handles: Any, client: Any = None) -> list[WorkflowResult]:
        runs["n"] += 1
        if runs["n"] == 1:  # the calibration run, on base
            _FakeStore.state[BASE_DSN]["products"].append({"_id": "c"})
        return [_workflow_result(workflow.name) for workflow in workflows]

    def reset() -> RunHandles:
        for dsn in (BASE_DSN, TARGET_DSN):
            _FakeStore.state[dsn] = {"products": [{"_id": "p1", "stock": 5}]}
        return _handles(with_dsns=True)

    fakestore.run_workflows.side_effect = run
    fakestore.orchestrator.reset.side_effect = reset
    list(run_pipeline(_fakestore_manifest(calibration_runs=2)))
    assert "database_untouched" in fakestore.compare.call_args.kwargs["run_notices"]


def test_an_attached_run_points_at_the_dsns_it_was_given(fakestore: _Patched) -> None:
    list(run_pipeline(_fakestore_manifest(), base_url=BASE_URL, target_url=TARGET_URL,
                      base_db_dsn=BASE_DSN, target_db_dsn=TARGET_DSN))
    [hint] = fakestore.compare.call_args.kwargs["run_notices"]["database_untouched"]
    assert "--base-db-dsn and --target-db-dsn" in hint


@pytest.mark.parametrize(
    ("adapter", "names"),
    [
        (pg_adapter.PostgresAdapter(), ["DATABASE_URL", "PGHOST"]),
        (mysql_adapter.MySQLAdapter(), ["DATABASE_URL", "MYSQL_HOST"]),
        (mongo_adapter.MongoAdapter(), ["MONGODB_URI", "MONGODB_DB"]),
        (sqlite_adapter.SqliteAdapter(), ["SQLITE_PATH", "not a path in the app's own code"]),
    ],
)
def test_each_adapter_names_the_connection_it_gives_the_app(adapter: Any, names: list[str]) -> None:
    hint = adapter.connection_hint()
    for name in names:
        assert name in hint
