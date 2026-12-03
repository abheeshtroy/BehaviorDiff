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
                   instability=instability, fixed=fixed).findings # PORT: pass fixed ids


def http_findings(base_body, target_body, cfg=CFG, fixed=frozenset(), instability=None, path="/x"):
    obs = lambda body: HttpObservation(workflow="w", step_index=0, method="GET", path=path,
                                       status_code=200, body=body)
    d = HttpDiff(workflow="w", step_index=0, method="GET", path=path, status_changed=False,
                 body_changed=base_body != target_body, base=obs(base_body), target=obs(target_body))
    return compare(http_diffs=[d], database_diff=None, outbound_diff=None, normalize_config=cfg,
                   total_workflows=1, total_steps=1, duration_seconds=0,
                   instability=instability, fixed=fixed).findings # PORT: pass fixed ids


def outbound_findings(base_calls, target_calls, cfg=CFG, fixed=frozenset()):
    diff = ProxyObserver.diff(base_calls, target_calls, cfg, service="payments",
                              fixed=fixed, unstable=None)          # PORT: pass config, fixed, unstable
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


def test_R3_json_key_order_is_not_a_change():
    f = http_findings({"order_id": g("aaaaaaaa", 1), "cart_id": g("aaaaaaaa", 2)},
                      {"cart_id": g("bbbbbbbb", 2), "order_id": g("bbbbbbbb", 1)})
    assert f == []


def test_R5_response_pointing_at_a_different_existing_record_is_caught():
    f = http_findings({"product_id": P1, "qty": 1}, {"product_id": P2, "qty": 1}, fixed={P1, P2})
    assert len(f) == 1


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


def test_R8_type_changes_are_changes():
    assert len(http_findings({"active": True}, {"active": 1})) == 1
    assert len(http_findings({"qty": 2}, {"qty": 2.0})) == 1


def test_R9_list_order_across_calibration_runs_does_not_hide_a_regression():
    obs = lambda body: HttpObservation(workflow="w", step_index=0, method="GET", path="/x", status_code=200, body=body)
    samples = CalibrationSamples()
    for body in ([{"id": g("aaaaaaaa", 1), "total": 5}, {"id": g("aaaaaaaa", 2), "total": 10}],
                 [{"id": g("aaaaaaaa", 4), "total": 10}, {"id": g("aaaaaaaa", 3), "total": 5}],
                 [{"id": g("aaaaaaaa", 5), "total": 5}, {"id": g("aaaaaaaa", 6), "total": 10}]):
        samples.add_run([obs(body)], [obs(body)])
    measured = samples.measure(CFG, fixed=frozenset())             # PORT: pass fixed ids
    assert measured.http_paths("w", 0) == set()
    f = http_findings([{"id": g("bbbbbbbb", 1), "total": 5}, {"id": g("bbbbbbbb", 2), "total": 10}],
                      [{"id": g("cccccccc", 2), "total": 11}, {"id": g("cccccccc", 1), "total": 5}],
                      instability=measured)
    assert len(f) == 1


def test_R10_outbound_calls_with_their_own_new_ids_are_not_a_change():
    assert outbound_findings([call({"order_id": g("aaaaaaaa", 1), "amount": 10})],
                             [call({"order_id": g("bbbbbbbb", 1), "amount": 10})]) == []
    assert outbound_findings([call(path=f"/v1/orders/{g('aaaaaaaa', 1)}/notify")],
                             [call(path=f"/v1/orders/{g('bbbbbbbb', 1)}/notify")]) == []


def test_R10_ignore_fields_reach_outbound_bodies():
    cfg = NormalizeConfig(ignore_fields=["sent_at"])
    assert outbound_findings([call({"amount": 10, "sent_at": "10:00:00"})],
                             [call({"amount": 10, "sent_at": "10:00:01"})], cfg) == []


def test_R10_a_changed_outbound_call_is_one_precise_finding():
    f = outbound_findings([call({"order_id": g("aaaaaaaa", 1), "amount": 10})],
                          [call({"order_id": g("bbbbbbbb", 1), "amount": 0})])
    assert len(f) == 1 and f[0].severity == "changed"


# ------------------------------------------------------------------ calibration excuses only the kind it observed

def test_bench03_a_json_body_becoming_varying_text_is_reported_end_to_end():
    """Target renders the order as a text line embedding its fresh ids, so the text
    differs every run and calibration measures the body as unstable. That excuses
    a different text, never the object base returned."""
    obs = lambda body: HttpObservation(workflow="w", step_index=0, method="GET", path="/x", status_code=200, body=body)
    base = [{"order_id": g("aaaaaaaa", n), "total": "10.0", "status": "confirmed"} for n in range(3)]
    target = [f"order_id={g('bbbbbbbb', n)} total=10.0 status=confirmed" for n in range(3)]
    samples = CalibrationSamples()
    for b, t in zip(base, target):
        samples.add_run([obs(b)], [obs(t)])
    measured = samples.measure(CFG)
    assert measured.http_paths("w", 0) == {"body"}
    f = http_findings(base[-1], target[-1], instability=measured)
    assert len(f) == 1 and f[0].summary.startswith("GET /x: body changed")
    assert http_findings(target[0], target[1], instability=measured) == []


def test_a_database_column_measured_as_text_turning_into_a_number_is_reported():
    rec = lambda token: RecordChange(key={"id": P1}, before={"id": P1, "token": "seed"},
                                     after={"id": P1, "token": token})
    samples = CalibrationSamples()
    for n in range(3):
        samples.add_run([], [], delta("orders", "id", modified=[rec(f"b{n}")]),
                        delta("orders", "id", modified=[rec(f"t{n}")]))
    measured = samples.measure(CFG, fixed={P1})
    assert measured.database == {"orders": {"token"}}
    noise = db_findings(delta("orders", "id", modified=[rec("x")]), delta("orders", "id", modified=[rec("y")]),
                        fixed={P1}, instability=measured)
    assert noise == []
    f = db_findings(delta("orders", "id", modified=[rec("x")]), delta("orders", "id", modified=[rec(7)]),
                    fixed={P1}, instability=measured)
    assert [x.changed_paths for x in f] == [["token"]]


def test_an_outbound_field_measured_as_text_that_disappears_is_reported():
    runs = [[call({"amount": 10, "nonce": f"n{n}"})] for n in range(3)]
    samples = CalibrationSamples()
    for r in runs:
        samples.add_run([], [], base_calls={"payments": r}, target_calls={"payments": r})
    measured = samples.measure(CFG)
    unstable = measured.outbound_noise()
    noisy = ProxyObserver.diff([call({"amount": 10, "nonce": "x"})], [call({"amount": 10, "nonce": "y"})], CFG,
                               service="payments", unstable=unstable)
    assert noisy.changed == [] and noisy.suppressed == 1
    gone = ProxyObserver.diff([call({"amount": 10, "nonce": "x"})], [call({"amount": 10})], CFG,
                              service="payments", unstable=unstable)
    assert [c.changed_paths for c in gone.changed] == [["body.nonce"]]
