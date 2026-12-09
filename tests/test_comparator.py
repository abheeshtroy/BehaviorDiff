"""Unit tests for the comparator.

compare() is a pure function over already-computed observer diffs (HttpDiff,
PostgresDiff, OutboundCallDiff) plus a NormalizeConfig, so these tests build
diffs with the same observers used elsewhere in the suite and hand them to
compare() directly — no live app, database, or proxy is needed.
"""

from __future__ import annotations

from typing import Any

from engine.calibration import MeasuredInstability, PathKinds
from engine.comparator import compare
from engine.manifest import NormalizeConfig
from engine.identity import changed
from engine.observers.datastore import DatasetDiff, DBDiff, RecordChange
from engine.observers.http import HttpObserver
from engine.observers.postgres import PostgresObserver, PostgresSnapshot
from engine.observers.proxy import OutboundCall, ProxyObserver
from engine.runner import ResponseCapture, StepResult, WorkflowResult


def _config(
    ignore_fields: list[str] | None = None,
    uuid_fields: list[str] | None = None,
    numeric_tolerance: float = 0.0,
) -> NormalizeConfig:
    return NormalizeConfig(
        ignore_fields=ignore_fields or [],
        uuid_fields=uuid_fields or [],
        numeric_tolerance=numeric_tolerance,
    )


def _capture(status_code: int = 200, body=None, headers: dict[str, str] | None = None) -> ResponseCapture:
    return ResponseCapture(status_code=status_code, headers=headers or {}, body=body, latency_ms=1.0)


def _workflow_result(
    name: str,
    method: str = "GET",
    path: str = "/x",
    base: ResponseCapture | None = None,
    target: ResponseCapture | None = None,
) -> WorkflowResult:
    step = StepResult(
        method=method,
        path=path,
        body=None,
        captured={},
        base_response=base or _capture(),
        target_response=target or _capture(),
    )
    return WorkflowResult(name=name, steps=[step])


def _http_diffs(workflow_result: WorkflowResult):
    base_obs, target_obs = HttpObserver().observe([workflow_result])
    return HttpObserver.diff(base_obs, target_obs)


def _snapshot(datasets: dict[str, list[dict]], key_fields: dict[str, list[str]]) -> PostgresSnapshot:
    return PostgresSnapshot(datasets=datasets, key_fields=key_fields)


def _metadata_kwargs() -> dict[str, float | int]:
    return {"total_workflows": 1, "total_steps": 1, "duration_seconds": 1.5}


# -- http findings ------------------------------------------------------------


def test_http_status_diff_produces_finding() -> None:
    workflow_result = _workflow_result("wf", base=_capture(status_code=200), target=_capture(status_code=500))

    result = compare(
        http_diffs=_http_diffs(workflow_result),
        database_diff=None,
        outbound_diff=None,
        normalize_config=_config(),
        **_metadata_kwargs(),
    )

    [finding] = result.findings
    assert finding.category == "http"
    assert finding.severity == "changed"
    assert finding.workflow_name == "wf"
    assert finding.step_index == 0
    assert "status 200 -> 500" in finding.summary
    assert finding.evidence_base["status_code"] == 200
    assert finding.evidence_target["status_code"] == 500


def test_ignored_header_alone_does_not_produce_a_finding() -> None:
    # Date moves whenever two responses land either side of a second boundary,
    # which says nothing about behaviour.
    workflow_result = _workflow_result(
        "wf",
        base=_capture(headers={"date": "Mon, 01 Jan 2035 00:00:00 GMT", "server": "uvicorn"}),
        target=_capture(headers={"date": "Mon, 01 Jan 2035 00:00:01 GMT", "server": "uvicorn"}),
    )

    result = compare(
        http_diffs=_http_diffs(workflow_result),
        database_diff=None,
        outbound_diff=None,
        normalize_config=_config(ignore_fields=["headers.date"]),
        **_metadata_kwargs(),
    )

    assert result.findings == []
    assert result.noise_summary.http_suppressed == 1


def test_header_not_covered_by_ignore_rules_is_still_reported() -> None:
    workflow_result = _workflow_result(
        "wf",
        base=_capture(headers={"date": "Mon, 01 Jan 2035 00:00:00 GMT", "x-cache": "hit"}),
        target=_capture(headers={"date": "Mon, 01 Jan 2035 00:00:01 GMT", "x-cache": "miss"}),
    )

    result = compare(
        http_diffs=_http_diffs(workflow_result),
        database_diff=None,
        outbound_diff=None,
        normalize_config=_config(ignore_fields=["headers.date"]),
        **_metadata_kwargs(),
    )

    [finding] = result.findings
    assert "headers changed: x-cache" in finding.summary
    assert "date" not in finding.summary


def test_ignored_header_does_not_hide_a_real_difference() -> None:
    workflow_result = _workflow_result(
        "wf",
        base=_capture(status_code=500, headers={"date": "Mon, 01 Jan 2035 00:00:00 GMT"}),
        target=_capture(status_code=400, headers={"date": "Mon, 01 Jan 2035 00:00:01 GMT"}),
    )

    result = compare(
        http_diffs=_http_diffs(workflow_result),
        database_diff=None,
        outbound_diff=None,
        normalize_config=_config(ignore_fields=["headers.date"]),
        **_metadata_kwargs(),
    )

    [finding] = result.findings
    assert "status 500 -> 400" in finding.summary
    assert "headers changed" not in finding.summary


def test_wildcard_ignore_pattern_covers_headers() -> None:
    workflow_result = _workflow_result(
        "wf",
        base=_capture(headers={"date": "Mon, 01 Jan 2035 00:00:00 GMT"}),
        target=_capture(headers={"date": "Mon, 01 Jan 2035 00:00:01 GMT"}),
    )

    result = compare(
        http_diffs=_http_diffs(workflow_result),
        database_diff=None,
        outbound_diff=None,
        normalize_config=_config(ignore_fields=["*.date"]),
        **_metadata_kwargs(),
    )

    assert result.findings == []


# -- postgres findings ---------------------------------------------------------


def test_postgres_record_change_produces_finding() -> None:
    before = _snapshot({"orders": [{"id": 1, "status": "pending"}]}, {"orders": ["id"]})
    after = _snapshot({"orders": [{"id": 1, "status": "shipped"}]}, {"orders": ["id"]})
    # Only target changed the record: base's delta is empty.
    postgres_diff = PostgresObserver.compare_deltas(
        PostgresObserver.diff(before, before), PostgresObserver.diff(before, after), _config()
    )

    result = compare(
        http_diffs=[],
        database_diff=postgres_diff,
        database_type="postgres",
        outbound_diff=None,
        normalize_config=_config(),
        **_metadata_kwargs(),
    )

    [finding] = result.findings
    assert finding.category == "database"
    assert finding.severity == "changed"
    assert finding.evidence_base == {"id": 1, "status": "pending"}
    assert finding.evidence_target == {"id": 1, "status": "shipped"}


def test_postgres_inserted_and_deleted_records_produce_findings() -> None:
    before = _snapshot({"orders": [{"id": 1, "status": "pending"}]}, {"orders": ["id"]})
    after = _snapshot({"orders": [{"id": 2, "status": "pending"}]}, {"orders": ["id"]})
    postgres_diff = PostgresObserver.diff(before, after)

    result = compare(
        http_diffs=[],
        database_diff=postgres_diff,
        database_type="postgres",
        outbound_diff=None,
        normalize_config=_config(),
        **_metadata_kwargs(),
    )

    severities = {f.severity for f in result.findings}
    assert severities == {"added", "removed"}


# -- outbound findings ---------------------------------------------------------


def test_outbound_call_only_in_target_produces_finding() -> None:
    base_calls: list[OutboundCall] = []
    target_calls = [OutboundCall(method="POST", path="/v1/authorize", body={"amount": 10})]
    outbound_diff = ProxyObserver.diff(base_calls, target_calls, _config(), service="payments")

    result = compare(
        http_diffs=[],
        database_diff=None,
        outbound_diff=outbound_diff,
        normalize_config=_config(),
        **_metadata_kwargs(),
    )

    [finding] = result.findings
    assert finding.category == "outbound"
    assert finding.severity == "added"
    assert finding.evidence_target["path"] == "/v1/authorize"
    assert finding.evidence_base is None


def test_outbound_calls_in_both_produce_no_finding() -> None:
    call = OutboundCall(method="GET", path="/v1/status")
    outbound_diff = ProxyObserver.diff([call], [call], _config(), service="payments")

    result = compare(
        http_diffs=[],
        database_diff=None,
        outbound_diff=outbound_diff,
        normalize_config=_config(),
        **_metadata_kwargs(),
    )

    assert result.findings == []


# -- normalization suppresses noise --------------------------------------------


def test_normalized_fields_do_not_produce_findings() -> None:
    workflow_result = _workflow_result(
        "wf",
        base=_capture(body={"order_id": 1, "created_at": "2026-01-01T00:00:00Z"}),
        target=_capture(body={"order_id": 1, "created_at": "2026-01-02T00:00:00Z"}),
    )

    result = compare(
        http_diffs=_http_diffs(workflow_result),
        database_diff=None,
        outbound_diff=None,
        normalize_config=_config(ignore_fields=["*.created_at"]),
        **_metadata_kwargs(),
    )

    assert result.findings == []
    assert result.noise_summary.http_suppressed == 1
    assert result.noise_summary.total_suppressed == 1


def test_normalized_uuid_record_change_does_not_produce_finding() -> None:
    before = _snapshot(
        {"carts": [{"id": 1, "cart_id": "3fa85f64-5717-4562-b3fc-2c963f66afa6"}]},
        {"carts": ["id"]},
    )
    after = _snapshot(
        {"carts": [{"id": 1, "cart_id": "11111111-1111-1111-1111-111111111111"}]},
        {"carts": ["id"]},
    )
    postgres_diff = PostgresObserver.diff(before, after)

    result = compare(
        http_diffs=[],
        database_diff=postgres_diff,
        database_type="postgres",
        outbound_diff=None,
        normalize_config=_config(),
        **_metadata_kwargs(),
    )

    assert result.findings == []
    assert result.noise_summary.database_suppressed == 1


# -- clean comparison -----------------------------------------------------------


def test_clean_comparison_returns_empty_findings_list() -> None:
    workflow_result = _workflow_result(
        "wf", base=_capture(status_code=200, body={"ok": True}), target=_capture(status_code=200, body={"ok": True})
    )

    result = compare(
        http_diffs=_http_diffs(workflow_result),
        database_diff=None,
        outbound_diff=None,
        normalize_config=_config(),
        **_metadata_kwargs(),
    )

    assert result.findings == []
    assert result.noise_summary.total_suppressed == 0


def test_metadata_is_carried_through_to_result() -> None:
    result = compare(
        http_diffs=[],
        database_diff=None,
        outbound_diff=None,
        normalize_config=_config(),
        total_workflows=3,
        total_steps=7,
        duration_seconds=12.5,
    )

    assert result.metadata.total_workflows == 3
    assert result.metadata.total_steps == 7
    assert result.metadata.duration_seconds == 12.5


# -- measured instability (calibration) -------------------------------------------


def _measured(
    http: dict | None = None, database: dict | None = None, kinds: dict[str, set[str]] | None = None
) -> MeasuredInstability:
    """Measured noise; kinds names the kinds of value calibration saw at each unstable path."""
    kinds = kinds or {}
    measured = MeasuredInstability(runs=3, http=http or {}, database=database or {})
    for workflow, steps in (http or {}).items():
        for step_index, paths in steps.items():
            measured.http_kinds.setdefault(workflow, {})[step_index] = PathKinds(
                base={p: set(kinds.get(p, ())) for p in paths}
            )
    for dataset, columns in (database or {}).items():
        measured.database_kinds[dataset] = PathKinds(base={c: set(kinds.get(c, ())) for c in columns})
    return measured


def test_a_body_difference_only_in_measured_noise_is_suppressed() -> None:
    workflow_result = _workflow_result(
        "wf", base=_capture(body={"total": 10, "nonce": 1}), target=_capture(body={"total": 10, "nonce": 2})
    )

    result = compare(
        http_diffs=_http_diffs(workflow_result),
        database_diff=None,
        outbound_diff=None,
        normalize_config=_config(),
        instability=_measured(http={"wf": {0: {"body.nonce"}}}, kinds={"body.nonce": {"int"}}),
        **_metadata_kwargs(),
    )

    assert result.findings == []
    assert result.noise_summary.http_suppressed == 1


def test_a_stable_difference_beside_measured_noise_is_still_a_finding() -> None:
    workflow_result = _workflow_result(
        "wf", base=_capture(body={"total": 10, "nonce": 1}), target=_capture(body={"total": 11, "nonce": 2})
    )

    result = compare(
        http_diffs=_http_diffs(workflow_result),
        database_diff=None,
        outbound_diff=None,
        normalize_config=_config(),
        instability=_measured(http={"wf": {0: {"body.nonce"}}}, kinds={"body.nonce": {"int"}}),
        **_metadata_kwargs(),
    )

    [finding] = result.findings
    assert finding.summary == "GET /x: body changed: total"
    assert finding.changed_paths == ["total"]
    # Evidence stays raw: the noise is set aside for the decision, not removed.
    assert finding.evidence_target["body"] == {"total": 11, "nonce": 2}


def test_measured_noise_in_another_step_does_not_suppress_this_one() -> None:
    workflow_result = _workflow_result(
        "wf", base=_capture(body={"nonce": 1}), target=_capture(body={"nonce": 2})
    )

    result = compare(
        http_diffs=_http_diffs(workflow_result),
        database_diff=None,
        outbound_diff=None,
        normalize_config=_config(),
        instability=_measured(http={"wf": {1: {"body.nonce"}}}, kinds={"body.nonce": {"int"}}),
        **_metadata_kwargs(),
    )

    assert len(result.findings) == 1


def test_an_unstable_status_and_header_are_dropped_from_the_finding() -> None:
    workflow_result = _workflow_result(
        "wf",
        base=_capture(status_code=200, body={"a": 1}, headers={"x-trace": "1"}),
        target=_capture(status_code=503, body={"a": 2}, headers={"x-trace": "2"}),
    )

    result = compare(
        http_diffs=_http_diffs(workflow_result),
        database_diff=None,
        outbound_diff=None,
        normalize_config=_config(),
        instability=_measured(
            http={"wf": {0: {"status", "headers.x-trace"}}}, kinds={"status": {"int"}, "headers.x-trace": {"string"}}
        ),
        **_metadata_kwargs(),
    )

    [finding] = result.findings
    assert finding.summary == "GET /x: body changed: a"


def test_a_database_modification_only_in_measured_noise_is_suppressed() -> None:
    before = _snapshot({"orders": [{"id": 1, "token": "a", "total": 5}]}, {"orders": ["id"]})
    base_after = _snapshot({"orders": [{"id": 1, "token": "b", "total": 6}]}, {"orders": ["id"]})
    target_after = _snapshot({"orders": [{"id": 1, "token": "c", "total": 6}]}, {"orders": ["id"]})
    db_diff = PostgresObserver.compare_deltas(
        PostgresObserver.diff(before, base_after), PostgresObserver.diff(before, target_after), _config()
    )

    rules_only = compare(
        http_diffs=[], database_diff=db_diff, outbound_diff=None, normalize_config=_config(),
        database_type="postgres", **_metadata_kwargs(),
    )
    measured = compare(
        http_diffs=[], database_diff=db_diff, outbound_diff=None, normalize_config=_config(),
        database_type="postgres", instability=_measured(database={"orders": {"token"}}, kinds={"token": {"string"}}),
        **_metadata_kwargs(),
    )

    assert len(rules_only.findings) == 1
    assert measured.findings == []
    assert measured.noise_summary.database_suppressed == 1


def test_an_empty_measurement_is_the_rules_only_comparison() -> None:
    workflow_result = _workflow_result("wf", base=_capture(body={"n": 1}), target=_capture(body={"n": 2}))
    kwargs = dict(
        http_diffs=_http_diffs(workflow_result), database_diff=None, outbound_diff=None,
        normalize_config=_config(), **_metadata_kwargs(),
    )

    assert compare(**kwargs, instability=_measured()).findings == compare(**kwargs).findings


def test_a_body_measured_as_varying_text_still_reports_turning_into_an_object() -> None:
    """bench03's shape: calibration saw the body vary as text, never switch from an object."""
    workflow_result = _workflow_result(
        "wf", base=_capture(body={"order_id": "o1", "total": "10.0"}), target=_capture(body="order_id=o2 total=10.0")
    )

    result = compare(
        http_diffs=_http_diffs(workflow_result),
        database_diff=None,
        outbound_diff=None,
        normalize_config=_config(),
        instability=_measured(http={"wf": {0: {"body"}}}, kinds={"body": {"string"}}),
        **_metadata_kwargs(),
    )

    [finding] = result.findings
    assert "body changed: (body)" in finding.summary


def test_an_unstable_header_that_disappears_is_still_reported() -> None:
    workflow_result = _workflow_result(
        "wf", base=_capture(headers={"x-trace": "1"}), target=_capture(headers={})
    )

    result = compare(
        http_diffs=_http_diffs(workflow_result),
        database_diff=None,
        outbound_diff=None,
        normalize_config=_config(),
        instability=_measured(http={"wf": {0: {"headers.x-trace"}}}, kinds={"headers.x-trace": {"string"}}),
        **_metadata_kwargs(),
    )

    [finding] = result.findings
    assert finding.summary.endswith("headers changed: x-trace")


def test_noise_summary_tells_measured_from_rule_suppression() -> None:
    rule_noise = _workflow_result(
        "wf-rule", base=_capture(body={"created_at": "t1"}), target=_capture(body={"created_at": "t2"})
    )
    measured_noise = _workflow_result(
        "wf-measured", base=_capture(body={"nonce": 1}), target=_capture(body={"nonce": 2})
    )

    result = compare(
        http_diffs=_http_diffs(rule_noise) + _http_diffs(measured_noise),
        database_diff=None,
        outbound_diff=None,
        normalize_config=_config(ignore_fields=["*.created_at"]),
        instability=_measured(http={"wf-measured": {0: {"body.nonce"}}}, kinds={"body.nonce": {"int"}}),
        **_metadata_kwargs(),
    )

    noise = result.noise_summary
    assert result.findings == []
    assert noise.total_suppressed == 2
    assert noise.rule_suppressed == 1
    assert noise.measured_suppressed == 1
    assert noise.measured_http_suppressed == 1
    assert noise.calibration_runs == 3


def test_a_difference_rules_already_suppress_is_never_counted_as_measured() -> None:
    workflow_result = _workflow_result(
        "wf", base=_capture(body={"created_at": "t1"}), target=_capture(body={"created_at": "t2"})
    )

    result = compare(
        http_diffs=_http_diffs(workflow_result),
        database_diff=None,
        outbound_diff=None,
        normalize_config=_config(ignore_fields=["*.created_at"]),
        instability=_measured(http={"wf": {0: {"body.created_at"}}}),
        **_metadata_kwargs(),
    )

    assert result.noise_summary.rule_suppressed == 1
    assert result.noise_summary.measured_suppressed == 0


def test_a_rules_only_comparison_reports_one_run_and_nothing_measured() -> None:
    result = compare(
        http_diffs=[], database_diff=None, outbound_diff=None, normalize_config=_config(), **_metadata_kwargs()
    )

    assert result.noise_summary.calibration_runs == 1
    assert result.noise_summary.measured_suppressed == 0


# -- database findings read the matcher's changed paths ---------------------------


def _modified(changed_paths: list[str]) -> DBDiff:
    before, after = {"id": 1, "token": "a", "total": 5}, {"id": 1, "token": "b", "total": 6}
    change = RecordChange.of({"id": 1}, before, after, [changed(p, before[p], after[p]) for p in changed_paths])
    return DBDiff(datasets={"orders": DatasetDiff(modified=[change])}, key_fields={"orders": ["id"]})


def test_a_database_modification_names_its_changed_paths() -> None:
    result = compare(
        http_diffs=[], database_diff=_modified(["token", "total"]), outbound_diff=None,
        normalize_config=_config(), database_type="postgres", **_metadata_kwargs(),
    )

    [finding] = result.findings
    assert finding.summary == "record modified in orders (key={'id': 1}): token, total"
    assert finding.changed_paths == ["token", "total"]


def test_a_database_modification_partly_in_measured_noise_reports_only_the_rest() -> None:
    result = compare(
        http_diffs=[], database_diff=_modified(["token", "total"]), outbound_diff=None,
        normalize_config=_config(), database_type="postgres",
        instability=_measured(database={"orders": {"token"}}, kinds={"token": {"string"}}),
        **_metadata_kwargs(),
    )

    [finding] = result.findings
    assert finding.changed_paths == ["total"]
    assert finding.summary.endswith(": total")


def test_a_database_column_measured_as_varying_text_still_reports_a_change_of_kind() -> None:
    """Calibration only excuses differences of the kind it observed."""
    change = RecordChange.of(
        {"id": 1}, {"id": 1, "token": "a"}, {"id": 1, "token": 7}, [changed("token", "a", 7)]
    )
    result = compare(
        http_diffs=[], database_diff=DBDiff(datasets={"orders": DatasetDiff(modified=[change])},
                                            key_fields={"orders": ["id"]}),
        outbound_diff=None, normalize_config=_config(), database_type="postgres",
        instability=_measured(database={"orders": {"token"}}, kinds={"token": {"string"}}),
        **_metadata_kwargs(),
    )

    [finding] = result.findings
    assert finding.changed_paths == ["token"]


def test_a_database_modification_with_no_changed_paths_is_no_finding() -> None:
    result = compare(
        http_diffs=[], database_diff=_modified([]), outbound_diff=None,
        normalize_config=_config(), database_type="postgres", **_metadata_kwargs(),
    )

    assert result.findings == []
    assert result.noise_summary.database_suppressed == 1
    assert result.noise_summary.measured_database_suppressed == 0


# -- http bodies under the identity rules -------------------------------------------


def _body_finding(base: Any, target: Any, **kwargs: Any) -> list:
    workflow_result = _workflow_result("wf", base=_capture(body=base), target=_capture(body=target))
    return compare(
        http_diffs=_http_diffs(workflow_result), database_diff=None, outbound_diff=None,
        normalize_config=kwargs.pop("config", _config()), **_metadata_kwargs(), **kwargs,
    ).findings


def test_body_paths_are_summarized_in_star_form_once() -> None:
    [finding] = _body_finding({"items": [{"price": 1}, {"price": 2}], "total": 3},
                              {"items": [{"price": 5}, {"price": 6}], "total": 4})

    assert finding.summary == "GET /x: body changed: items[*].price, total"
    assert finding.changed_paths == ["items[0].price", "items[1].price", "total"]


def test_a_reordered_list_with_the_same_contents_is_reported_as_list_order() -> None:
    [finding] = _body_finding({"orders": [{"sku": "a"}, {"sku": "b"}]}, {"orders": [{"sku": "b"}, {"sku": "a"}]})

    assert finding.summary == "GET /x: body changed: list order (orders)"


def test_a_declared_unordered_list_is_matched_as_a_bag() -> None:
    config = NormalizeConfig(unordered_lists=["orders"])

    assert _body_finding({"orders": [{"sku": "a"}, {"sku": "b"}]}, {"orders": [{"sku": "b"}, {"sku": "a"}]},
                         config=config) == []
    [finding] = _body_finding({"orders": [{"sku": "a"}, {"sku": "b"}]}, {"orders": [{"sku": "b"}, {"sku": "c"}]},
                              config=config)
    assert finding.summary == "GET /x: body changed: orders[*].sku"


def test_measured_unordered_lists_reach_the_comparison() -> None:
    measured = MeasuredInstability(runs=3, http_unordered={"wf": {0: {"orders"}}})

    assert _body_finding({"orders": [1, 2]}, {"orders": [2, 1]}, instability=measured) == []


def test_fixed_identifiers_compare_exactly_and_generated_ones_bind() -> None:
    p1, p2 = "11111111-0000-4000-8000-000000000001", "22222222-0000-4000-8000-000000000002"

    assert _body_finding({"product_id": p1}, {"product_id": p2}) == []
    [finding] = _body_finding({"product_id": p1}, {"product_id": p2}, fixed={p1, p2})
    assert finding.changed_paths == ["product_id"]


def test_a_call_made_differently_is_one_changed_outbound_finding() -> None:
    base_calls = [OutboundCall(method="POST", path="/v1/authorize", body={"amount": 10})]
    target_calls = [OutboundCall(method="POST", path="/v1/authorize", body={"amount": 0})]

    result = compare(
        http_diffs=[], database_diff=None,
        outbound_diff=ProxyObserver.diff(base_calls, target_calls, _config(), service="payments"),
        normalize_config=_config(), **_metadata_kwargs(),
    )

    [finding] = result.findings
    assert finding.severity == "changed"
    assert finding.summary == "outbound call POST /v1/authorize changed: body.amount"
    assert finding.changed_paths == ["body.amount"]
    assert finding.evidence_base["body"] == {"amount": 10}
    assert finding.evidence_target["body"] == {"amount": 0}


# -- notices ------------------------------------------------------------------------


def _notices(**kwargs: Any) -> list[str]:
    return compare(http_diffs=[], normalize_config=_config(), **_metadata_kwargs(), **kwargs).notices


def test_without_calibration_or_a_database_identities_are_unclassified() -> None:
    assert _notices(database_diff=None, outbound_diff=None) == ["identity_unclassified"]
    assert _notices(database_diff=None, outbound_diff=None, instability=MeasuredInstability(runs=1)) == [
        "identity_unclassified"
    ]


def test_calibration_or_a_database_classifies_identities() -> None:
    assert _notices(database_diff=None, outbound_diff=None, instability=MeasuredInstability(runs=3)) == []
    empty = DBDiff(datasets={})
    assert _notices(database_diff=empty, database_type="postgres", outbound_diff=None) == []


def test_matching_that_gave_up_anywhere_is_inconclusive() -> None:
    measured = MeasuredInstability(runs=3)
    gave_up_db = DBDiff(datasets={}, matching_exhausted=True)
    gave_up_calls = ProxyObserver.diff([], [], _config(), service="payments")
    gave_up_calls.matching_exhausted = True

    assert _notices(database_diff=gave_up_db, database_type="postgres", outbound_diff=None,
                    instability=measured) == ["matching_inconclusive"]
    assert _notices(database_diff=None, outbound_diff=gave_up_calls, instability=measured) == ["matching_inconclusive"]
    assert _notices(database_diff=None, outbound_diff=None,
                    instability=MeasuredInstability(runs=3, matching_exhausted=True)) == ["matching_inconclusive"]


def test_notices_the_run_raised_follow_the_comparison_s_own_with_the_names_they_concern() -> None:
    result = compare(
        http_diffs=[], normalize_config=_config(), **_metadata_kwargs(), database_diff=None, outbound_diff=None,
        run_notices={"unobserved_database_written": ["shop", "audit", "shop"], "dataset_never_seen": ["ordres"]},
    )
    assert result.notices == ["identity_unclassified", "dataset_never_seen", "unobserved_database_written"]
    assert result.notice_subjects == {"dataset_never_seen": ["ordres"], "unobserved_database_written": ["audit", "shop"]}
    saved = result.model_dump(mode="json")
    assert saved["notice_subjects"]["unobserved_database_written"] == ["audit", "shop"]


def test_every_notice_code_has_words_for_a_reader() -> None:
    from engine import comparator

    codes = {value for name, value in vars(comparator).items() if name.startswith("NOTICE_") and isinstance(value, str)}
    assert codes <= set(comparator.NOTICE_MESSAGES)


def test_compare_deltas_reports_a_match_that_gave_up(monkeypatch: Any) -> None:
    from engine.observers import datastore

    real = datastore.match_items

    def giving_up(*args: Any) -> Any:
        match = real(*args)
        match.exhausted = True
        return match

    monkeypatch.setattr(datastore, "match_items", giving_up)
    delta = DBDiff(datasets={"orders": DatasetDiff(inserted=[{"id": 1}])}, key_fields={"orders": ["id"]})

    assert PostgresObserver.compare_deltas(delta, delta, _config()).matching_exhausted


def test_a_body_list_match_that_gave_up_is_inconclusive(monkeypatch: Any) -> None:
    from engine import bodies

    real = bodies.match_items

    def giving_up(*args: Any) -> Any:
        match = real(*args)
        match.exhausted = True
        return match

    monkeypatch.setattr(bodies, "match_items", giving_up)
    workflow_result = _workflow_result("wf", base=_capture(body=[{"a": 1}, {"a": 2}]), target=_capture(body=[{"a": 2}, {"a": 1}]))

    result = compare(http_diffs=_http_diffs(workflow_result), database_diff=None, outbound_diff=None,
                     normalize_config=_config(), instability=MeasuredInstability(runs=3), **_metadata_kwargs())

    assert result.notices == ["matching_inconclusive"]
