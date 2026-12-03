"""Outbound calls (R10) and fixed-identifier collection, through the generic matcher."""
import random

from hypothesis import HealthCheck, given, settings, strategies as st

from engine.bodies import compare_step
from engine.identity import Identity
from engine.manifest import NormalizeConfig
from engine.matching import collect_fixed
from engine.observers.proxy import OutboundCall, ProxyObserver, unstable_call_paths

S = settings(suppress_health_check=list(HealthCheck), database=None)
CFG = NormalizeConfig()
g = lambda p, n: f"{p}-0000-4000-8000-{n:012d}"
CUST1, CUST2 = g("11111111", 1), g("22222222", 2)   # seeded customers: fixed
call = lambda body=None, path="/v1/charges", method="POST": OutboundCall(method=method, path=path, headers={}, body=body)
SERVICE = "payments"


def compare_calls(base_calls, target_calls, i, unstable=None):
    """The reference's compare_calls result shape, over the engine's ProxyObserver.diff."""
    d = ProxyObserver.diff(base_calls, target_calls, i.config, service=SERVICE, fixed=i.fixed, unstable=unstable)
    return {"changed": [(c.base, c.target, c.endpoint, c.changed_paths) for c in d.changed],
            "only_in_base": d.only_in_base, "only_in_target": d.only_in_target, "suppressed": d.suppressed}


def counts(r):
    return len(r["changed"]), len(r["only_in_base"]), len(r["only_in_target"])


def test_R10_same_call_own_new_ids_is_not_a_difference():
    r = compare_calls([call({"order_id": g("aaaaaaaa", 1), "amount": 10})],
                      [call({"order_id": g("bbbbbbbb", 1), "amount": 10})], Identity(CFG))
    assert counts(r) == (0, 0, 0)


def test_R10_new_id_in_url_path_is_not_a_difference():
    r = compare_calls([call(path=f"/v1/orders/{g('aaaaaaaa', 1)}/notify")],
                      [call(path=f"/v1/orders/{g('bbbbbbbb', 1)}/notify")], Identity(CFG))
    assert counts(r) == (0, 0, 0)


def test_ignore_fields_now_reach_outbound_bodies():
    b = [call({"amount": 10, "sent_at": "2026-12-02T10:00:00Z"})]
    t = [call({"amount": 10, "sent_at": "2026-12-02T10:00:01Z"})]
    assert counts(compare_calls(b, t, Identity(CFG))) == (1, 0, 0)
    assert counts(compare_calls(b, t, Identity(NormalizeConfig(ignore_fields=["sent_at"])))) == (0, 0, 0)


def test_wrong_amount_is_one_precise_finding():
    r = compare_calls([call({"order_id": g("aaaaaaaa", 1), "amount": 10})],
                      [call({"order_id": g("bbbbbbbb", 1), "amount": 0})], Identity(CFG))
    assert counts(r) == (1, 0, 0) and r["changed"][0][3] == ["body.amount"]


def test_charging_a_different_existing_customer_is_caught():
    r = compare_calls([call({"customer": CUST1, "amount": 10})],
                      [call({"customer": CUST2, "amount": 10})], Identity(CFG, {CUST1, CUST2}))
    assert counts(r) == (1, 0, 0) and r["changed"][0][3] == ["body.customer"]
    r = compare_calls([call(path=f"/v1/customers/{CUST1}/charge")],
                      [call(path=f"/v1/customers/{CUST2}/charge")], Identity(CFG, {CUST1, CUST2}))
    assert counts(r) == (1, 0, 0) and r["changed"][0][3] == ["path[2]"]


def test_missing_and_extra_calls():
    one = [call({"order_id": g("aaaaaaaa", 1), "amount": 10})]
    two = [call({"order_id": g("bbbbbbbb", 1), "amount": 10}), call({"order_id": g("bbbbbbbb", 1), "amount": 10})]
    assert counts(compare_calls(one, two, Identity(CFG))) == (0, 0, 1)   # double charge
    assert counts(compare_calls(one, [], Identity(CFG))) == (0, 1, 0)    # never charged


def test_threaded_ids_must_stay_consistent():
    """Base authorizes and captures the same order; target captures a different one."""
    b = [call({"order_id": g("aaaaaaaa", 1)}, "/v1/authorize"), call({"order_id": g("aaaaaaaa", 1)}, "/v1/capture")]
    ok = [call({"order_id": g("bbbbbbbb", 1)}, "/v1/authorize"), call({"order_id": g("bbbbbbbb", 1)}, "/v1/capture")]
    bad = [call({"order_id": g("bbbbbbbb", 1)}, "/v1/authorize"), call({"order_id": g("bbbbbbbb", 2)}, "/v1/capture")]
    assert counts(compare_calls(b, ok, Identity(CFG))) == (0, 0, 0)
    r = compare_calls(b, bad, Identity(CFG))
    assert sum(counts(r)) >= 1


def test_outbound_calibration_measures_and_suppresses_noise():
    runs = [[call({"amount": 10, "nonce": n})] for n in ("x1", "x2", "x3")]
    unstable = unstable_call_paths(runs, CFG, service=SERVICE)           # PORT: the group names its service
    assert unstable == {f"{SERVICE} POST /v1/charges": {"body.nonce"}}
    r = compare_calls([call({"amount": 10, "nonce": "y1"})], [call({"amount": 10, "nonce": "y2"})],
                      Identity(CFG), unstable)
    assert counts(r) == (0, 0, 0) and r["suppressed"] == 1
    r = compare_calls([call({"amount": 10, "nonce": "y1"})], [call({"amount": 11, "nonce": "y2"})],
                      Identity(CFG), unstable)
    assert r["changed"][0][3] == ["body.amount"]


@st.composite
def call_lists(draw):
    n = draw(st.integers(0, 5))
    calls = []
    for k in range(n):
        endpoint = draw(st.sampled_from(["/v1/charges", "/v1/refunds", f"/v1/orders/{g('aaaaaaaa', k)}/notify"]))
        calls.append(call({"order_id": g("aaaaaaaa", k), "amount": draw(st.sampled_from([5, 10])),
                           "customer": draw(st.sampled_from([CUST1, CUST2]))}, endpoint))
    return calls


def rename_shuffle(calls, rnd):
    out = [OutboundCall(method=c.method, path=c.path.replace("aaaaaaaa", "bbbbbbbb"), headers={},
                        body={k: (v.replace("aaaaaaaa", "bbbbbbbb") if isinstance(v, str) else v) for k, v in c.body.items()})
           for c in calls]
    rnd.shuffle(out)
    return out


@S
@given(call_lists(), st.integers(0, 2**32))
def test_calls_renamed_and_reordered_are_the_same(calls, seed):
    assert counts(compare_calls(calls, rename_shuffle(calls, random.Random(seed)), Identity(CFG, {CUST1, CUST2}))) == (0, 0, 0)


@S
@given(call_lists(), st.integers(0, 2**32), st.data())
def test_one_changed_amount_is_exactly_one_finding(calls, seed, data):
    if not calls:
        return
    target = rename_shuffle(calls, random.Random(seed))
    victim = data.draw(st.sampled_from(target))
    victim.body["amount"] = 999
    r = compare_calls(calls, target, Identity(CFG, {CUST1, CUST2}))
    assert counts(r) == (1, 0, 0) and r["changed"][0][3] == ["body.amount"]


# ------------------------------------------------------------------ fixed identifiers

def test_R5_without_a_database_is_caught_when_calibration_runs():
    base_runs = [{"product_id": CUST1, "order": g("aaaaaaaa", n)} for n in range(3)]
    target_runs = [{"product_id": CUST2, "order": g("bbbbbbbb", n)} for n in range(3)]
    fixed = collect_fixed(CFG, runs_base=base_runs, runs_target=target_runs)
    assert fixed == {CUST1, CUST2}            # repeated in every run: fixed. order ids: generated.
    assert compare_step(base_runs[-1], target_runs[-1], CFG, fixed) == ["product_id"]


def test_without_calibration_or_database_it_cannot_know():
    fixed = collect_fixed(CFG, runs_base=[{"product_id": CUST1}], runs_target=[{"product_id": CUST2}])
    assert fixed == set()                    # the information does not exist: the run must say so
    assert compare_step({"product_id": CUST1}, {"product_id": CUST2}, CFG, fixed) == []


def test_seed_values_are_fixed():
    seed = {"customers": [{"id": CUST1}, {"id": CUST2}]}
    assert collect_fixed(CFG, seed_base=seed, seed_target=seed) == {CUST1, CUST2}


def test_value_on_both_sides_of_a_run_is_fixed():
    shared = g("33333333", 3)
    fixed = collect_fixed(CFG, runs_base=[{"a": shared, "b": g("aaaaaaaa", 1)}],
                          runs_target=[{"a": shared, "b": g("bbbbbbbb", 1)}])
    assert fixed == {shared}
