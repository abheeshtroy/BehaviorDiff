"""R1-R10 against the real engine, end to end through the comparator.

Each test asserts the correct behaviour. On main before the identity-aware
port these failed: that is the evidence for each bug (see
docs/design/identity-matching.md). Lines marked `# PORT:` are where the port
changed a signature; the assertions are the reference's, unchanged.
"""
from engine.calibration import CalibrationSamples
from engine.comparator import compare
from engine.manifest import NormalizeConfig
from engine.observers.datastore import DBDiff, DatasetDiff, RecordChange, compare_deltas
from engine.observers.http import HttpDiff, HttpObservation
from engine.observers.proxy import OutboundCall, ProxyObserver

CFG = NormalizeConfig()
g = lambda p, n: f"{p}-0000-4000-8000-{n:012d}"
P1, P2 = g("11111111", 1), g("22222222", 2)   # seeded records: identical in both databases


# ------------------------------------------------------------------ helpers over today's API

def db_findings(base, target, cfg=CFG, fixed=frozenset(), instability=None):
    diff = compare_deltas(base, target, cfg, fixed=fixed)          # PORT: pass fixed=fixed
    return compare(http_diffs=[], database_diff=diff, outbound_diff=None, normalize_config=cfg,
                   total_workflows=1, total_steps=1, duration_seconds=0, database_type="postgres",
                   instability=instability).findings              # PORT: pass fixed ids


def http_findings(base_body, target_body, cfg=CFG, fixed=frozenset(), instability=None, path="/x"):
    obs = lambda body: HttpObservation(workflow="w", step_index=0, method="GET", path=path,
                                       status_code=200, body=body)
    d = HttpDiff(workflow="w", step_index=0, method="GET", path=path, status_changed=False,
                 body_changed=base_body != target_body, base=obs(base_body), target=obs(target_body))
    return compare(http_diffs=[d], database_diff=None, outbound_diff=None, normalize_config=cfg,
                   total_workflows=1, total_steps=1, duration_seconds=0,
                   instability=instability).findings              # PORT: pass fixed ids


def outbound_findings(base_calls, target_calls, cfg=CFG, fixed=frozenset()):
    diff = ProxyObserver.diff(base_calls, target_calls)            # PORT: pass config, fixed, unstable
    return compare(http_diffs=[], database_diff=None, outbound_diff=diff, normalize_config=cfg,
                   total_workflows=1, total_steps=1, duration_seconds=0).findings


delta = lambda ds, key, **kinds: DBDiff(datasets={ds: DatasetDiff(**kinds)}, key_fields={ds: [key]})
call = lambda body=None, path="/v1/charges": OutboundCall(method="POST", path=path, headers={}, body=body)


# ------------------------------------------------------------------ R1-R10

def test_R1_same_new_records_in_a_different_order_are_not_a_change():
    f = db_findings(delta("orders", "_id", inserted=[{"_id": "aaa", "total": 5}, {"_id": "zzz", "total": 10}]),
                    delta("orders", "_id", inserted=[{"_id": "bbb", "total": 10}, {"_id": "yyy", "total": 5}]),
                    NormalizeConfig(uuid_fields=["_id"]))
    assert f == []


def test_R2_skipped_update_on_a_seeded_record_names_that_record():
    inv = lambda pid, a, b: RecordChange(key={"id": pid}, before={"id": pid, "stock": a}, after={"id": pid, "stock": b})
    f = db_findings(delta("inventory", "id", modified=[inv(P1, 10, 9), inv(P2, 5, 4)]),
                    delta("inventory", "id", modified=[inv(P2, 5, 4)]), fixed={P1, P2})
    assert len(f) == 1
    assert f[0].evidence_base == {"id": P1, "stock": 9} and f[0].evidence_target == {"id": P1, "stock": 10}


def test_R6_new_row_pointing_at_a_different_existing_record_is_caught():
    f = db_findings(delta("orders", "id", inserted=[{"id": 4, "product_id": P1}]),
                    delta("orders", "id", inserted=[{"id": 4, "product_id": P2}]), fixed={P1, P2})
    assert len(f) == 1


def test_R7_calibration_does_not_call_a_real_column_noise_because_of_record_order():
    cfg = NormalizeConfig(uuid_fields=["_id"])
    d = lambda rows: delta("orders", "_id", inserted=rows)
    samples = CalibrationSamples()
    for rows in ([{"_id": "a1", "total": 5}, {"_id": "b1", "total": 10}],
                 [{"_id": "a2", "total": 10}, {"_id": "b2", "total": 5}],
                 [{"_id": "a3", "total": 5}, {"_id": "b3", "total": 10}]):
        samples.add_run([], [], d(rows), d(rows))
    measured = samples.measure(cfg, fixed=frozenset())             # PORT: pass fixed ids
    assert measured.database_columns("orders") == set()
    f = db_findings(d([{"_id": "x1", "total": 5}, {"_id": "x2", "total": 10}]),
                    d([{"_id": "y1", "total": 5}, {"_id": "y2", "total": 11}]), cfg, instability=measured)
    assert len(f) == 1
