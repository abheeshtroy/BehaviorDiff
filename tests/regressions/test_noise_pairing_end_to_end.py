"""Per-run noise never decides which items pair, end to end through calibration and the comparator.

The reproduction (PR #12's verification): a workflow that inserts two different
notes per run, each stamped with its own clock. Calibration paired run against
run on raw values, so no note ever paired; body, ids and clock were all measured
as noise, and comparing two unchanged versions reported two inserted and two
deleted notes, with no notice. A response list of the same shape, and outbound
calls of the same shape, went the same way.
"""
from engine.calibration import CalibrationSamples
from engine.comparator import NOTICE_ITEMS_UNPAIRED, compare
from engine.manifest import NormalizeConfig
from engine.observers.datastore import DBDiff, DatasetDiff, compare_deltas
from engine.observers.http import HttpDiff, HttpObservation

CFG = NormalizeConfig(uuid_fields=["*.id", "id", "cart_id"], unordered_lists=["notes"])
g = lambda p, n: f"{p}-0000-4000-8000-{n:012d}"
CART = g("11111111", 1)
FIXED = frozenset({CART})


def notes(prefix, run, bodies=("pack", "label")):
    return [{"id": g(prefix, run * 10 + n), "cart_id": CART, "body": b, "noted_at": f"2026-12-08T10:{run:02d}:0{n}"}
            for n, b in enumerate(bodies)]


def delta(records):
    return DBDiff(datasets={"notes": DatasetDiff(inserted=records)}, key_fields={"notes": ["id"]})


def obs(body):
    return HttpObservation(workflow="w", step_index=0, method="GET", path="/notes", status_code=200, body=body)


def run_end_to_end(target_bodies):
    samples = CalibrationSamples()
    for run in (1, 2):
        b, t = notes("aaaaaaaa", run), notes("cccccccc", run, target_bodies)
        samples.add_run([obs({"notes": b})], [obs({"notes": t})], delta(b), delta(t))
    base, target = notes("aaaaaaaa", 3), notes("bbbbbbbb", 9, target_bodies)
    samples.add_run([obs({"notes": base})], [obs({"notes": target})], delta(base), delta(target))
    measured = samples.measure(CFG, fixed=FIXED)
    diff = compare_deltas(delta(base), delta(target), CFG, fixed=FIXED, unordered=measured.database_unordered,
                          noise=measured.database)
    http = HttpDiff(workflow="w", step_index=0, method="GET", path="/notes", status_changed=False,
                    body_changed=True, base=obs({"notes": base}), target=obs({"notes": target}))
    return measured, compare(http_diffs=[http], database_diff=diff, outbound_diff=None, normalize_config=CFG,
                             total_workflows=1, total_steps=1, duration_seconds=0, database_type="postgres",
                             instability=measured, fixed=FIXED)


def test_two_unchanged_versions_report_nothing_and_measure_only_the_clock():
    measured, res = run_end_to_end(("pack", "label"))
    assert measured.database_paths("notes") == {"noted_at"}
    assert measured.http_paths("w", 0) == {"body.notes[*].noted_at"}
    assert (res.findings, res.notices) == ([], [])


def test_a_changed_note_is_one_modified_record_and_one_response_change():
    _, res = run_end_to_end(("pack", "lable"))
    assert sorted((f.category, tuple(f.changed_paths or ())) for f in res.findings) == [
        ("database", ("body",)), ("http", ("notes[*].body",)),
    ]
    assert NOTICE_ITEMS_UNPAIRED not in res.notices
