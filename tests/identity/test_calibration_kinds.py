"""Calibration only excuses differences of the kind it actually observed.

A path calibration measured as unstable is set aside at comparison only when
the change there is of a kind some version was seen showing: the same kind on
both sides, seen by either version, or two kinds one version alone was seen
switching between. Kinds: absent, null, bool, int, float, string, array, object.
"""
from hypothesis import HealthCheck, given, settings, strategies as st

from engine.bodies import calibrate, compare_step
from engine.identity import combine
from engine.manifest import NormalizeConfig

S = settings(suppress_health_check=list(HealthCheck), database=None)
CFG = NormalizeConfig()
g = lambda p, n: f"{p}-0000-4000-8000-{n:012d}"


def measure(base_runs, target_runs, cfg=CFG):
    (ub, ob), (ut, ot) = calibrate(base_runs, cfg), calibrate(target_runs, cfg)
    return combine(ub, ut), ob | ot


def test_bench03_object_in_base_varying_text_in_target_is_reported():
    """The response turned from a JSON object into a text line embedding fresh ids."""
    base = [{"order_id": g("aaaaaaaa", n), "total": "10.0", "status": "confirmed"} for n in range(3)]
    target = [f"order_id={g('bbbbbbbb', n)} total=10.0 status=confirmed" for n in range(3)]
    unstable, unordered = measure(base, target)
    assert unstable == {""}                     # target's text varies, so the body is unstable...
    assert compare_step(base[-1], target[-1], CFG, unstable=unstable, unordered=unordered) == [""]
    # ...and a different text in the same place is still noise.
    assert compare_step(target[0], target[1], CFG, unstable=unstable, unordered=unordered) == []


def test_noisy_field_removed_in_target_is_reported():
    base = [{"nonce": f"n{n}", "total": 5} for n in range(3)]
    target = [{"nonce": f"m{n}", "total": 5} for n in range(3)]
    unstable, unordered = measure(base, target)
    assert unstable == {"nonce"}
    assert compare_step(base[-1], {"total": 5}, CFG, unstable=unstable, unordered=unordered) == ["nonce"]
    assert compare_step(base[-1], {"nonce": "zz", "total": 5}, CFG, unstable=unstable, unordered=unordered) == []


def test_noisy_string_field_becoming_an_object_is_reported():
    runs = [{"code": f"c{n}"} for n in range(3)]
    unstable, unordered = measure(runs, runs)
    assert compare_step({"code": "c9"}, {"code": {"value": "c9"}}, CFG,
                        unstable=unstable, unordered=unordered) == ["code"]


def test_field_alternating_null_and_string_within_one_version_is_still_excused():
    base = [{"coupon": None}, {"coupon": "SAVE1"}, {"coupon": None}]
    target = [{"coupon": "SAVE2"}, {"coupon": "SAVE3"}, {"coupon": "SAVE4"}]
    unstable, unordered = measure(base, target)
    assert compare_step({"coupon": None}, {"coupon": "SAVE9"}, CFG, unstable=unstable, unordered=unordered) == []
    assert compare_step({"coupon": "A"}, {"coupon": None}, CFG, unstable=unstable, unordered=unordered) == []
    # Only base was seen switching; a kind neither showed is still reported.
    assert compare_step({"coupon": None}, {"coupon": 7}, CFG, unstable=unstable, unordered=unordered) == ["coupon"]


def test_base_noisy_as_strings_target_noisy_as_objects_is_reported():
    base = [{"meta": f"m{n}"} for n in range(3)]
    target = [{"meta": {"v": n}} for n in range(3)]
    unstable, unordered = measure(base, target)
    assert "meta.v" in unstable and "meta" in unstable
    # Each side varied within its own kind; no version was seen switching from string to object.
    assert compare_step(base[-1], target[-1], CFG, unstable=unstable, unordered=unordered) == ["meta"]


def test_a_plain_set_of_paths_excuses_nothing():
    """Measured noise must say what kinds it saw; bare paths carry no evidence."""
    assert compare_step({"a": "x"}, {"a": "y"}, CFG, unstable={"a"}) == ["a"]


# ------------------------------------------------------------------ property

NOISY_KINDS = [("string",), ("int",), ("float",), ("bool",), ("null", "string"), ("int", "string")]
FOREIGN = {"string": "text", "int": 7, "float": 7.5, "bool": True, "null": None,
           "array": [1, 2], "object": {"x": 1}}


def value(kind, n):
    return {"string": f"v{n}", "int": 1000 + n, "float": 0.5 + n, "bool": n % 2 == 0, "null": None}[kind]


@st.composite
def schemas(draw):
    noisy = draw(st.dictionaries(st.sampled_from(["a", "b", "c", "d", "e"]), st.sampled_from(NOISY_KINDS),
                                 min_size=1, max_size=4))
    stable = draw(st.dictionaries(st.sampled_from(["s", "t"]), st.sampled_from([1, "k", None, [1], {"z": 2}]),
                                  max_size=2))
    return noisy, stable


def body(noisy, stable, n, pick=None):
    """Run n's body: noisy fields alternate between their kinds, so every kind shows up."""
    data = {f: value(pick(kinds) if pick else kinds[n % len(kinds)], n) for f, kinds in noisy.items()}
    return {"data": data, **stable}


@S
@given(schemas(), st.data())
def test_property_kind_changes_and_removals_of_noisy_paths_are_always_reported(schema, data):
    noisy, stable = schema
    base = [body(noisy, stable, n) for n in range(3)]
    target = [body(noisy, stable, n + 10) for n in range(3)]
    unstable, unordered = measure(base, target)

    # Only more noise of the kinds already seen: never reported.
    pick = lambda kinds: data.draw(st.sampled_from(kinds))
    fresh = body(noisy, stable, 50, pick)
    assert compare_step(base[-1], fresh, CFG, unstable=unstable, unordered=unordered) == []

    # A noisy path that changes kind, or disappears: always reported, at that path.
    field = data.draw(st.sampled_from(sorted(noisy)))
    new_kind = data.draw(st.sampled_from(["absent"] + sorted(set(FOREIGN) - set(noisy[field]))))
    mutated = body(noisy, stable, 60, pick)
    if new_kind == "absent":
        del mutated["data"][field]
    else:
        mutated["data"][field] = FOREIGN[new_kind]
    changed = compare_step(base[-1], mutated, CFG, unstable=unstable, unordered=unordered)
    assert f"data.{field}" in changed
