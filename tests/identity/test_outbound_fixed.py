"""Outbound calls (R10) and fixed-identifier collection, through the generic matcher."""
from engine.bodies import compare_step
from engine.manifest import NormalizeConfig
from engine.matching import collect_fixed

CFG = NormalizeConfig()
g = lambda p, n: f"{p}-0000-4000-8000-{n:012d}"
CUST1, CUST2 = g("11111111", 1), g("22222222", 2)   # seeded customers: fixed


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
