"""Unit tests for calibration: measuring nondeterminism across repeated runs.

CalibrationSamples is pure over already-captured observations, so these build
HttpObservations and DBDiffs by hand.
"""

from __future__ import annotations

from typing import Any

import pytest

from engine.calibration import CalibrationSamples, MeasuredInstability
from engine.manifest import NormalizeConfig
from engine.observers.datastore import DBDiff, RecordChange, DatasetDiff
from engine.observers.http import HttpObservation


def _obs(body: Any, *, status: int = 200, headers: dict[str, str] | None = None, step: int = 0) -> HttpObservation:
    return HttpObservation(
        workflow="wf", step_index=step, method="GET", path="/x",
        status_code=status, body=body, headers=headers or {},
    )


def _delta(inserted: list[dict[str, Any]] | None = None, modified: list[RecordChange] | None = None) -> DBDiff:
    return DBDiff(
        datasets={"orders": DatasetDiff(inserted=inserted or [], modified=modified or [])},
        key_fields={"orders": ["id"]},
    )


def _measure(runs: list[tuple[list[HttpObservation], list[HttpObservation]]], config: NormalizeConfig | None = None) -> MeasuredInstability:
    samples = CalibrationSamples()
    for base, target in runs:
        samples.add_run(base, target)
    return samples.measure(config or NormalizeConfig())


# -- http ---------------------------------------------------------------------


def test_identical_runs_measure_nothing() -> None:
    run = ([_obs({"total": 10})], [_obs({"total": 12})])

    measured = _measure([run, run, run])

    assert measured.runs == 3
    assert measured.http == {}
    assert measured.unstable_field_count == 0


def test_a_single_run_measures_nothing() -> None:
    measured = _measure([([_obs({"n": 1})], [_obs({"n": 2})])])

    assert measured.runs == 1
    assert measured.http == {}


def test_a_field_varying_across_runs_of_one_version_is_unstable() -> None:
    measured = _measure([
        ([_obs({"total": 10, "nonce": 1})], [_obs({"total": 12})]),
        ([_obs({"total": 10, "nonce": 2})], [_obs({"total": 12})]),
    ])

    assert measured.http_paths("wf", 0) == {"body.nonce"}


def test_base_and_target_instability_is_unioned() -> None:
    measured = _measure([
        ([_obs({"a": 1, "b": 1})], [_obs({"a": 1, "b": 1}, headers={"x-trace": "t1"})]),
        ([_obs({"a": 2, "b": 1})], [_obs({"a": 1, "b": 1}, headers={"x-trace": "t2"})]),
    ])

    assert measured.http_paths("wf", 0) == {"body.a", "headers.x-trace"}


def test_difference_between_versions_is_not_instability() -> None:
    # base and target disagree, but each agrees with itself every run.
    run = ([_obs({"total": 10}, status=200)], [_obs({"total": 99}, status=500)])

    measured = _measure([run, run])

    assert measured.http == {}


def test_a_varying_status_is_unstable() -> None:
    measured = _measure([
        ([_obs(None, status=200)], [_obs(None)]),
        ([_obs(None, status=503)], [_obs(None)]),
    ])

    assert measured.http_paths("wf", 0) == {"status"}


def test_instability_is_scoped_to_the_step_it_was_measured_in() -> None:
    measured = _measure([
        ([_obs({"t": 1}, step=0), _obs({"t": 5}, step=1)], [_obs({"t": 1}, step=0), _obs({"t": 5}, step=1)]),
        ([_obs({"t": 2}, step=0), _obs({"t": 5}, step=1)], [_obs({"t": 1}, step=0), _obs({"t": 5}, step=1)]),
    ])

    assert measured.http_paths("wf", 0) == {"body.t"}
    assert measured.http_paths("wf", 1) == set()


def test_rules_apply_before_measurement() -> None:
    config = NormalizeConfig(ignore_fields=["*.created_at"])

    measured = _measure(
        [
            ([_obs({"created_at": "t1"})], [_obs({})]),
            ([_obs({"created_at": "t2"})], [_obs({})]),
        ],
        config,
    )

    assert measured.http == {}


def test_a_step_missing_from_some_runs_fails_loudly() -> None:
    samples = CalibrationSamples()
    samples.add_run([_obs(1), _obs(1, step=1)], [_obs(1), _obs(1, step=1)])
    samples.add_run([_obs(1)], [_obs(1)])

    with pytest.raises(ValueError, match="observed in 1 of 2 runs"):
        samples.measure(NormalizeConfig())


# -- database -------------------------------------------------------------------


def test_a_column_varying_across_runs_is_unstable_for_its_dataset() -> None:
    samples = CalibrationSamples()
    for token in ("a", "b", "c"):
        samples.add_run([], [], _delta([{"id": 1, "token": token, "total": 5}]), _delta([{"id": 1, "token": "x", "total": 5}]))

    measured = samples.measure(NormalizeConfig())

    assert measured.database == {"orders": {"token"}}
    assert measured.database_paths("payments") == set()


def test_a_varying_column_records_the_kinds_each_version_showed() -> None:
    samples = CalibrationSamples()
    for n, token in enumerate(("a", None, "c")):
        samples.add_run([], [], _delta([{"id": 1, "token": token, "total": 5}]),
                        _delta([{"id": 1, "token": f"t{n}", "total": 5}]))

    measured = samples.measure(NormalizeConfig())

    assert measured.database_kinds["orders"].base == {"token": {"string", "null"}}
    assert measured.database_kinds["orders"].target == {"token": {"string"}}
    noise = measured.database_noise("orders")
    assert noise == {"token"} and noise.versions == [{"token": {"string", "null"}}, {"token": {"string"}}]


def test_a_modified_record_is_measured_by_its_after_values() -> None:
    samples = CalibrationSamples()
    for seen in (1, 2):
        change = RecordChange(key={"id": 1}, before={"id": 1, "seen": 0}, after={"id": 1, "seen": seen})
        samples.add_run([], [], _delta(modified=[change]), _delta(modified=[change]))

    measured = samples.measure(NormalizeConfig())

    assert measured.database == {"orders": {"seen"}}


def test_a_delta_for_only_one_version_is_rejected() -> None:
    with pytest.raises(ValueError, match="both versions or for neither"):
        CalibrationSamples().add_run([], [], _delta(), None)


# -- identity-aware measurement -------------------------------------------------


def test_list_order_varying_across_runs_is_measured_as_unordered_not_as_noise() -> None:
    first = [{"sku": "a", "qty": 1}, {"sku": "b", "qty": 2}]
    measured = _measure([
        ([_obs(first)], [_obs(first)]),
        ([_obs(list(reversed(first)))], [_obs(first)]),
    ])

    assert measured.http_paths("wf", 0) == set()
    assert measured.http_unordered_paths("wf", 0) == {""}


def test_unstable_body_paths_are_stored_in_star_form() -> None:
    measured = _measure([
        ([_obs({"items": [{"price": 1}, {"price": 2}]})], [_obs({})]),
        ([_obs({"items": [{"price": 3}, {"price": 4}]})], [_obs({})]),
    ])

    assert measured.http_paths("wf", 0) == {"body.items[*].price"}


def test_freshly_generated_ids_are_not_noise() -> None:
    gen = lambda n: f"aaaaaaaa-0000-4000-8000-{n:012d}"
    measured = _measure([([_obs({"order_id": gen(n)}, headers={"x-request-id": gen(10 + n)})], [_obs({})])
                         for n in range(3)])

    assert measured.http == {}


def test_outbound_calls_are_measured_per_service_and_endpoint() -> None:
    from engine.observers.proxy import OutboundCall

    samples = CalibrationSamples()
    for nonce in ("x1", "x2", "x3"):
        base = {"payments": [OutboundCall(method="POST", path="/v1/charges", body={"amount": 10, "nonce": nonce})]}
        target = {"payments": [OutboundCall(method="POST", path="/v1/charges", body={"amount": 10, "nonce": "y"})]}
        samples.add_run([], [], base_calls=base, target_calls=target)

    measured = samples.measure(NormalizeConfig())

    assert measured.outbound == {"payments POST /v1/charges": {"body.nonce"}}


def test_a_record_list_reordered_with_values_python_calls_equal_is_measured_as_unordered() -> None:
    # [True, 1] and [1, True] are == in Python, but not the same list type for
    # type: the gate that sends a pair of records to list-order detection is
    # type-strict, so this one is detected as an unordered list, not missed.
    samples = CalibrationSamples()
    for tags in ([True, 1], [1, True], [True, 1]):
        delta = _delta(inserted=[{"id": 1, "tags": tags}])
        samples.add_run([], [], delta, delta)

    measured = samples.measure(NormalizeConfig())

    assert measured.database_unordered == {"orders": {"tags"}}
    assert measured.database == {}
