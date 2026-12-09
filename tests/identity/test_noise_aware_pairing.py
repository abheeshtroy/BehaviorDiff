"""Pairing on stable fields: per-run noise never decides which items are the same item.

Two shapes broke this before. Shape A: every run inserts two different notes,
each with its own clock. Calibration paired run against run on raw values, so
the clock kept every note apart and body, ids and clock were all measured as
noise; two unchanged versions then gave two inserted and two deleted records.
Shape B: a duplicated insert whose copies each carry their own clock gave one
deleted and two inserted records, since the clock kept any copy from pairing.

Now calibration pairs without its noise candidates (paths whose values are
not the same multiset in every run) and measures only what paired items
really differ in; the comparison pairs without the measured paths. Each pair
is still compared on every path, and only measured paths with measured kinds
are excused. The same holds for outbound calls and for an unordered list's
elements in a response body.
"""
import random
from contextlib import contextmanager
from typing import Any
from unittest import mock

from hypothesis import HealthCheck, given, settings, strategies as st

from engine.bodies import calibrate, compare_step
from engine.calibration import CalibrationSamples, MeasuredInstability
from engine.comparator import NOTICE_ITEMS_UNPAIRED, compare
from engine.identity import combine
from engine.manifest import NormalizeConfig
from engine.observers import datastore
from engine.observers.datastore import DBDiff, DatasetDiff, compare_deltas
from engine.observers.proxy import OutboundCall, ProxyObserver, unstable_call_paths

S = settings(suppress_health_check=list(HealthCheck), database=None)
CFG = NormalizeConfig(uuid_fields=["*.id", "id", "*.cart_id", "cart_id"])
g = lambda p, n: f"{p}-0000-4000-8000-{n:012d}"
CART = g("11111111", 1)  # seeded: the same id in both databases
FIXED = frozenset({CART})
ITEMS = ["pack", "label", "ship"]


def clock(run: int, n: int) -> str:
    """A per-row timestamp: different in every run and for every row."""
    return f"2026-12-08T10:{run:02d}:{n:02d}.{run * 7 + n:06d}"


# ------------------------------------------------------------------ database

def note(prefix: str, n: int, body: str, at: str) -> dict[str, Any]:
    return {"id": g(prefix, n), "cart_id": CART, "body": body, "noted_at": at}


def notes(*records: dict[str, Any]) -> DBDiff:
    return DBDiff(datasets={"notes": DatasetDiff(inserted=list(records))}, key_fields={"notes": ["id"]})


def shape_a(prefix: str, run: int, bodies: list[str] = ITEMS) -> DBDiff:
    """One run's delta: one note per body, each with its own clock."""
    return notes(*(note(prefix, run * 10 + n, body, clock(run, n)) for n, body in enumerate(bodies)))


def measure(runs: list[DBDiff], base_runs: list[DBDiff] | None = None) -> MeasuredInstability:
    samples = CalibrationSamples()
    for b, t in zip(base_runs or runs, runs):
        samples.add_run([], [], b, t)
    return samples.measure(CFG, fixed=FIXED)


def result(base: DBDiff, target: DBDiff, measured: MeasuredInstability):
    diff = compare_deltas(base, target, CFG, fixed=FIXED, unordered=measured.database_unordered,
                          noise=measured.database)
    return compare(http_diffs=[], database_diff=diff, outbound_diff=None, normalize_config=CFG,
                   total_workflows=1, total_steps=1, duration_seconds=0, database_type="postgres",
                   instability=measured, fixed=FIXED)


def kinds(res) -> list[tuple[str, tuple[str, ...]]]:
    return sorted((f.summary.split(" ")[1] if f.category == "database" else f.severity, tuple(f.changed_paths or ()))
                  for f in res.findings)


def a_runs(prefix: str = "aaaaaaaa", count: int = 3, bodies: list[str] = ITEMS) -> list[DBDiff]:
    return [shape_a(prefix, r + 1, bodies) for r in range(count)]


def test_a_calibration_measures_only_the_clock():
    assert measure(a_runs()).database_paths("notes") == {"noted_at"}


def test_a_unchanged_versions_give_no_findings_and_no_notice():
    runs = a_runs()
    res = result(runs[-1], shape_a("bbbbbbbb", 9), measure(runs))
    assert res.findings == []
    assert NOTICE_ITEMS_UNPAIRED not in res.notices


def test_a_a_real_change_is_one_modified_record_naming_the_body():
    runs = a_runs()
    res = result(runs[-1], shape_a("bbbbbbbb", 9, ["pack", "label", "shp"]), measure(runs))
    assert kinds(res) == [("modified", ("body",))]
    assert res.findings[0].evidence_base["body"] == "ship" and res.findings[0].evidence_target["body"] == "shp"


def test_b_a_duplicated_insert_with_its_own_clock_is_one_inserted_record():
    runs = a_runs()
    target = notes(*shape_a("bbbbbbbb", 9).datasets["notes"].inserted, note("bbbbbbbb", 99, "pack", clock(9, 50)))
    res = result(runs[-1], target, measure(runs))
    assert kinds(res) == [("inserted", ())]
    assert res.findings[0].evidence_target["body"] == "pack"
    assert NOTICE_ITEMS_UNPAIRED not in res.notices


def test_a_kind_change_at_a_noisy_path_is_still_reported():
    """The clock is noise as a string; a clock that becomes an int is a change."""
    runs = a_runs()
    target = shape_a("bbbbbbbb", 9)
    target.datasets["notes"].inserted[1]["noted_at"] = 1765188000
    res = result(runs[-1], target, measure(runs))
    assert kinds(res) == [("modified", ("noted_at",))]


def test_values_permuted_between_items_fall_back_with_a_notice():
    """The clocks trade places between the notes from run to run: each path's values are the
    same multiset in every run, so nothing is a candidate and pairing is as it always was.
    Calibration can't pair the notes, measures every path, and the run says so."""
    t1, t2 = "2026-12-08T10:00:01", "2026-12-08T10:00:02"
    runs = [notes(note("aaaaaaaa", 1, "pack", t1), note("aaaaaaaa", 2, "label", t2)),
            notes(note("aaaaaaaa", 3, "pack", t2), note("aaaaaaaa", 4, "label", t1)),
            notes(note("aaaaaaaa", 5, "pack", t1), note("aaaaaaaa", 6, "label", t2))]
    measured = measure(runs)
    assert measured.database_paths("notes") == {"id", "cart_id", "body", "noted_at"}
    res = result(runs[-1], notes(note("bbbbbbbb", 1, "pack", t2), note("bbbbbbbb", 2, "label", t1)), measured)
    assert res.findings == []
    assert NOTICE_ITEMS_UNPAIRED in res.notices
    assert res.notice_subjects[NOTICE_ITEMS_UNPAIRED] == [
        "calibration, base database notes inserted", "calibration, target database notes inserted"
    ]


def test_without_calibration_pairing_is_as_before():
    """calibration_runs 1: nothing is measured, nothing is left out of pairing; the clock keeps
    the notes apart and the comparison says it could not pair them."""
    res = result(shape_a("aaaaaaaa", 1), shape_a("bbbbbbbb", 9), MeasuredInstability())
    assert kinds(res) == [("deleted", ())] * 3 + [("inserted", ())] * 3
    assert res.notice_subjects[NOTICE_ITEMS_UNPAIRED] == ["database notes inserted (base 3, target 3)"]


# ------------------------------------------------------------------ sabotage

@contextmanager
def no_prepass():
    with mock.patch.object(datastore, "noise_candidates", lambda runs, i: frozenset()):
        yield


@contextmanager
def no_stable_pairing():
    with mock.patch.object(datastore, "dataset_noise", lambda noise: {}):
        yield


def test_sabotage_without_the_prepass_calibration_measures_everything():
    with no_prepass():
        assert measure(a_runs()).database_paths("notes") != {"noted_at"}


def test_sabotage_without_stable_pairing_the_duplicate_is_three_findings():
    runs = a_runs()
    target = notes(*shape_a("bbbbbbbb", 9).datasets["notes"].inserted, note("bbbbbbbb", 99, "pack", clock(9, 50)))
    measured = measure(runs)
    with no_stable_pairing():
        assert kinds(result(runs[-1], target, measured)) != [("inserted", ())]


# ------------------------------------------------------------------ outbound calls

def call(n: int, item: str, at: str) -> OutboundCall:
    return OutboundCall(method="POST", path=f"/v1/carts/{CART}/events", body={"item": item, "at": at, "seq": n})


def call_run(run: int, items: list[str] = ITEMS) -> list[OutboundCall]:
    return [call(n, item, clock(run, n)) for n, item in enumerate(items)]


def outbound(runs: list[list[OutboundCall]], target: list[OutboundCall]):
    noise = unstable_call_paths(runs, CFG, service="events", fixed=FIXED)
    unstable = {group: combine(paths, paths) for group, paths in noise.items()}
    return noise, ProxyObserver.diff(runs[-1], target, CFG, service="events", fixed=FIXED, unstable=unstable)


def test_outbound_a_calibration_measures_only_the_clock_and_unchanged_is_quiet():
    noise, diff = outbound([call_run(r) for r in (1, 2, 3)], call_run(9))
    assert [set(p) for p in noise.values()] == [{"body.at"}]
    assert (diff.changed, diff.only_in_base, diff.only_in_target, diff.unpaired) == ([], [], [], {})


def test_outbound_a_a_real_change_is_one_changed_call():
    _, diff = outbound([call_run(r) for r in (1, 2, 3)], call_run(9, ["pack", "label", "shp"]))
    assert [c.changed_paths for c in diff.changed] == [["body.item"]]
    assert (diff.only_in_base, diff.only_in_target) == ([], [])


def test_outbound_b_a_duplicated_call_is_one_extra_call():
    target = call_run(9) + [call(0, "pack", clock(9, 50))]
    _, diff = outbound([call_run(r) for r in (1, 2, 3)], target)
    assert diff.changed == [] and diff.only_in_base == []
    assert [c.body["item"] for c in diff.only_in_target] == ["pack"]


# ------------------------------------------------------------------ an unordered list in a body

BODY_CFG = NormalizeConfig(unordered_lists=["items"])


def body(run: int, items: list[str] = ITEMS) -> dict[str, Any]:
    return {"items": [{"name": item, "at": clock(run, n)} for n, item in enumerate(items)]}


def body_compare(runs: list[dict[str, Any]], target: dict[str, Any]) -> tuple[set[str], list[str]]:
    noise, unordered = calibrate(runs, BODY_CFG)
    return set(noise), compare_step(runs[-1], target, BODY_CFG, unstable=combine(noise, noise), unordered=unordered)


def test_body_a_calibration_measures_only_the_clock_and_unchanged_is_quiet():
    measured, found = body_compare([body(r) for r in (1, 2, 3)], body(9))
    assert measured == {"items[*].at"}
    assert found == []


def test_body_a_a_real_change_names_the_element_field():
    _, found = body_compare([body(r) for r in (1, 2, 3)], body(9, ["pack", "label", "shp"]))
    assert [str(p) for p in found] == ["items[*].name"]


def test_body_b_a_duplicated_element_is_one_added_element():
    target = body(9)
    target["items"].append({"name": "pack", "at": clock(9, 50)})
    _, found = body_compare([body(r) for r in (1, 2, 3)], target)
    assert [(str(p), sorted(p.kinds)) for p in found] == [("items[*]", [("absent", "object")])]


# ------------------------------------------------------------------ determinism

@S
@given(st.integers(0, 2**32), st.booleans())
def test_findings_never_depend_on_the_order_items_arrive_in(seed, duplicated):
    rnd = random.Random(seed)
    runs = a_runs()
    target_records = shape_a("bbbbbbbb", 9, ["pack", "label", "shp"]).datasets["notes"].inserted
    if duplicated:
        target_records.append(note("bbbbbbbb", 99, "pack", clock(9, 50)))
    expected = kinds(result(runs[-1], notes(*target_records), measure(runs)))
    shuffled_runs = []
    for r in runs:
        records = list(r.datasets["notes"].inserted)
        rnd.shuffle(records)
        shuffled_runs.append(notes(*records))
    rnd.shuffle(target_records)
    assert kinds(result(shuffled_runs[-1], notes(*target_records), measure(shuffled_runs))) == expected
