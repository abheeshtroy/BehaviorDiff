"""HTTP lists: unordered detection, regression visibility, and ordered lists stay ordered."""
import random

from hypothesis import HealthCheck, given, settings, strategies as st

from engine.bodies import calibrate, compare_step
from engine.identity import Identity, Overlay
from engine.manifest import NormalizeConfig

S = settings(suppress_health_check=list(HealthCheck), database=None)
CFG = NormalizeConfig()
g = lambda p, n: f"{p}-0000-4000-8000-{n:012d}"
P1, P2 = g("11111111", 1), g("22222222", 2)


def test_R9_unordered_list_regression_is_not_hidden():
    runs = [[{"id": g("aaaaaaaa", 1), "total": 5}, {"id": g("aaaaaaaa", 2), "total": 10}],
            [{"id": g("aaaaaaaa", 4), "total": 10}, {"id": g("aaaaaaaa", 3), "total": 5}],
            [{"id": g("aaaaaaaa", 5), "total": 5}, {"id": g("aaaaaaaa", 6), "total": 10}]]
    unstable, unordered = calibrate(runs, CFG)
    assert unstable == set() and unordered == {""}
    same = compare_step(runs[0], list(reversed(runs[1])), CFG, unstable=unstable, unordered=unordered)
    assert same == []
    bug = compare_step([{"id": g("bbbbbbbb", 1), "total": 5}, {"id": g("bbbbbbbb", 2), "total": 10}],
                       [{"id": g("cccccccc", 2), "total": 11}, {"id": g("cccccccc", 1), "total": 5}],
                       CFG, unstable=unstable, unordered=unordered)
    assert bug == ["[*].total"]


def test_R3_R5_R8_still_hold():
    i = Identity(CFG)
    assert compare_step({"order_id": g("aaaaaaaa", 1), "cart_id": g("aaaaaaaa", 2)},
                        {"cart_id": g("bbbbbbbb", 2), "order_id": g("bbbbbbbb", 1)}, CFG) == []
    assert compare_step({"product_id": P1}, {"product_id": P2}, CFG, fixed={P1, P2}) == ["product_id"]
    assert compare_step({"active": True, "qty": 2}, {"active": 1, "qty": 2.0}, CFG) == ["active", "qty"]


def test_stable_order_stays_ordered_and_a_reorder_is_reported():
    """If every run lists items in the same order, order is part of behaviour."""
    runs = [[{"sku": "a"}, {"sku": "b"}]] * 3
    unstable, unordered = calibrate(runs, CFG)
    assert unordered == set()
    assert compare_step([{"sku": "a"}, {"sku": "b"}], [{"sku": "b"}, {"sku": "a"}], CFG,
                        unstable=unstable, unordered=unordered) == ["[order]"]


@st.composite
def list_bodies(draw):
    n = draw(st.integers(0, 6))
    return {"count": n, "orders": [
        {"id": g("aaaaaaaa", k), "total": draw(st.sampled_from([5, 10])), "tags": draw(st.sampled_from([["x"], []])),
         "product_id": draw(st.sampled_from([P1, P2]))} for k in range(n)]}


def renamed_shuffled(body, prefix, rnd):
    orders = [{k: (v.replace("aaaaaaaa", prefix) if isinstance(v, str) else v) for k, v in o.items()}
              for o in body["orders"]]
    rnd.shuffle(orders)
    return {"count": body["count"], "orders": orders}


@S
@given(list_bodies(), st.integers(0, 2**32))
def test_shuffled_runs_measure_no_noise_and_compare_clean(body, seed):
    rnd = random.Random(seed)
    runs = [body] + [renamed_shuffled(body, p, rnd) for p in ("dddddddd", "eeeeeeee")]
    unstable, unordered = calibrate(runs, CFG, fixed={P1, P2})
    assert unstable == set()
    target = renamed_shuffled(body, "ffffffff", rnd)
    # Calibration only learns what it sees. If it never saw the order vary, the honest
    # result is "order changed, contents identical" - never invented field changes.
    assert compare_step(body, target, CFG, {P1, P2}, unstable, unordered) in ([], ["orders[order]"])


@S
@given(list_bodies(), st.integers(0, 2**32), st.data())
def test_shuffled_runs_regression_in_any_order_field_is_reported(body, seed, data):
    if not body["orders"]:
        return
    rnd = random.Random(seed)
    runs = [body] + [renamed_shuffled(body, p, rnd) for p in ("dddddddd", "eeeeeeee")]
    unstable, unordered = calibrate(runs, CFG, fixed={P1, P2})
    target = renamed_shuffled(body, "ffffffff", rnd)
    victim = data.draw(st.sampled_from(target["orders"]))
    field = data.draw(st.sampled_from(["total", "product_id", "tags"]))
    victim[field] = {"total": 999, "product_id": g("99999999", 9), "tags": ["changed"]}[field]
    changed = compare_step(body, target, CFG, {P1, P2}, unstable, unordered)
    assert changed and all(p.startswith("orders") for p in changed)
