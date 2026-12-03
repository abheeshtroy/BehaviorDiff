"""Hard cases, sabotage, and scale for v2."""
import random, time

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from engine import identity, matching
from engine.identity import Identity
from engine.manifest import NormalizeConfig
from engine.observers.datastore import DBDiff, DatasetDiff
from referee import CFG, FIX, make_target, same_world, worlds
from test_matching import big_worlds, rename_shuffle, run, changes

S = settings(suppress_health_check=list(HealthCheck), database=None)
g = lambda p, n: f"{p}-0000-4000-8000-{n:012d}"


def cycles(prefix, sizes, start=0):
    """Records pointing at each other in loops: the classic case colour refinement cannot see."""
    out, n = [], start
    for size in sizes:
        ids = [g(prefix, n + k) for k in range(size)]
        out += [{"id": ids[k], "next": ids[(k + 1) % size], "kind": "x"} for k in range(size)]
        n += size
    return out


def test_cycles_same_structure_no_false_alarm():
    d, _, _ = run({"ring": cycles("aaaaaaaa", [3, 3])}, {"ring": cycles("bbbbbbbb", [3, 3], 10)})
    assert changes(d) == 0


def test_cycles_two_triangles_vs_hexagon_is_reported():
    # Every record looks identical and has one in, one out: fingerprints cannot tell
    # these apart. The "no misses" guarantee must still hold.
    d, _, different = run({"ring": cycles("aaaaaaaa", [3, 3])}, {"ring": cycles("bbbbbbbb", [6])})
    assert not different            # fingerprints really are blind here
    assert changes(d) >= 1          # ...and the difference is still reported


def test_cycles_hexagon_shuffled_no_false_alarm():
    rnd = random.Random(7)
    t = cycles("bbbbbbbb", [6])
    rnd.shuffle(t)
    d, _, _ = run({"ring": cycles("aaaaaaaa", [6])}, {"ring": t})
    assert changes(d) == 0


# ------------------------------------------------------------------ sabotage must fail

def _referee_agrees(base, seed, mutate):
    target = make_target(base, random.Random(seed), mutate)
    d, _, _ = run(base, target)
    return (changes(d) == 0) == same_world(base, target)


def _large_no_false_alarm(base, seed):
    target, _ = rename_shuffle(base, random.Random(seed))
    d, _, _ = run(base, target)
    return changes(d) == 0


def _expect_failure(check, strategy_args, patch):
    undo = patch()
    failures = 0
    try:
        @settings(max_examples=600, deadline=None, suppress_health_check=list(HealthCheck), database=None)
        @given(st.tuples(*strategy_args))
        def probe(args):
            nonlocal failures
            if not check(*args):
                failures += 1
        probe()
    finally:
        undo()
    return failures


def _patch(module, name, value):
    orig = getattr(module, name)
    setattr(module, name, value)
    return lambda: setattr(module, name, orig)


def _with(module, name, value, fn):
    undo = _patch(module, name, value)
    try:
        return fn()
    finally:
        undo()


# Each guard is deterministic: a hand-built case that one mechanism is responsible
# for, asserted both ways - right with the mechanism on, wrong with it off.

def test_SABOTAGE_one_to_one_is_load_bearing():
    """A new item attached to the wrong new order must be reported."""
    H = lambda n: g("bbbbbbbb", n)
    base = {"orders": [{"id": g("aaaaaaaa", 1), "total": 5}, {"id": g("aaaaaaaa", 2), "total": 5}],
            "items": [{"id": g("aaaaaaaa", 3), "order_id": g("aaaaaaaa", 1), "sku": "a"},
                      {"id": g("aaaaaaaa", 4), "order_id": g("aaaaaaaa", 2), "sku": "b"}]}
    bug = {"orders": [{"id": H(9), "total": 5}, {"id": H(8), "total": 5}],
           "items": [{"id": H(7), "order_id": H(8), "sku": "b"}, {"id": H(6), "order_id": H(8), "sku": "a"}]}
    reported = lambda: changes(run(base, bug)[0]) >= 1
    assert reported()
    assert not _with(identity.Overlay, "bind", lambda self, x, y: True, reported)


def test_SABOTAGE_type_strictness_is_load_bearing():
    """true -> 1 and 2 -> 2.0 must be reported."""
    cases = [({"o": [{"id": 1, "active": True}]}, {"o": [{"id": 1, "active": 1}]}),
             ({"o": [{"id": 1, "qty": 2}]}, {"o": [{"id": 1, "qty": 2.0}]})]
    reported = lambda: [changes(run(b, t)[0]) == 1 for b, t in cases]
    assert reported() == [True, True]
    assert _with(identity, "same_value", lambda a, b: a == b, reported) == [False, False]


def test_SABOTAGE_neighbourhood_fingerprints_are_load_bearing():
    """One big connected structure (everything hangs off a shared store): no false alarms."""
    rnd = random.Random(50)
    ids = [g("aaaaaaaa", k) for k in range(1 + 40 + 80)]
    orders = [{"id": ids[1 + k], "store_id": ids[0], "status": rnd.choice(["new", "paid"]),
               "total": rnd.choice([5, 10])} for k in range(40)]
    items = [{"id": ids[41 + k], "order_id": rnd.choice(orders)["id"], "sku": rnd.choice("ab"), "qty": 1}
             for k in range(80)]
    base = {"stores": [{"id": ids[0], "name": "s"}], "orders": orders, "items": items}
    target, _ = rename_shuffle(base, random.Random(7))

    def flat_refine(gb, gt, anchor):  # own content only, no neighbourhood
        intern = {}
        tag = lambda s: intern.setdefault(s, len(intern))
        rc = {(side, r.n): tag(("R", r.label, anchor.get((side, r.n))))
              for side, (recs, _) in (("b", gb), ("t", gt)) for r in recs}
        ic = {(side, gid): 0 for side, (_, ids_) in (("b", gb), ("t", gt)) for gid in ids_}
        return rc, ic, [rc]

    false_alarms = lambda: changes(run(base, target)[0])
    assert false_alarms() == 0
    assert _with(matching, "_refine", flat_refine, false_alarms) > 0


def test_SABOTAGE_parent_first_ordering_matters_for_locality():
    """An item that moved between two different orders is one finding on the item, not two on the orders."""
    a, b = (lambda n: g("aaaaaaaa", n)), (lambda n: g("bbbbbbbb", n))
    base = {"orders": [{"id": a(0), "status": "new", "total": 5, "ref": FIX[0]},
                       {"id": a(1), "status": "new", "total": 5, "ref": None}],
            "items": [{"id": a(2), "order_id": a(0), "sku": "a", "qty": 1}]}
    moved = {"orders": [{"id": b(0), "status": "new", "total": 5, "ref": FIX[0]},
                        {"id": b(1), "status": "new", "total": 5, "ref": None}],
             "items": [{"id": b(2), "order_id": b(1), "sku": "a", "qty": 1}]}

    def described():
        d, paths, _ = run(base, moved)
        return sorted((ds, tuple(paths[id(rc)])) for ds, dd in d.datasets.items() for rc in dd.modified)

    assert described() == [("items", ("order_id",))]

    orig = matching._localise
    def no_order(left_b, left_t, rb, rt, history, anchored, i):
        for r in rb + rt:
            r.refs = 0
        return orig(left_b, left_t, rb, rt, history, anchored, i)
    assert _with(matching, "_localise", no_order, described) != [("items", ("order_id",))]


@st.composite
def giant_worlds(draw):
    """Everything hangs off one shared record (tenant/store/session): one big connected structure."""
    n_o, n_i = draw(st.integers(2, 30)), draw(st.integers(0, 60))
    ids = [g("aaaaaaaa", k) for k in range(1 + n_o + n_i)]
    store = {"id": ids[0], "name": "s"}
    orders = [{"id": ids[1 + k], "store_id": ids[0], "status": draw(st.sampled_from(["new", "paid"])),
               "total": draw(st.sampled_from([5, 10]))} for k in range(n_o)]
    items = [{"id": ids[1 + n_o + k], "order_id": draw(st.sampled_from([o["id"] for o in orders])),
              "sku": draw(st.sampled_from(["a", "b"])), "qty": 1} for k in range(n_i)]
    return {"stores": [store], "orders": orders, "items": items}


@S
@given(giant_worlds(), st.integers(0, 2**32))
def test_giant_structure_no_false_alarms(base, seed):
    target, _ = rename_shuffle(base, random.Random(seed))
    d, _, _ = run(base, target)
    assert changes(d) == 0


@S
@given(giant_worlds(), st.integers(0, 2**32), st.data())
def test_giant_structure_single_field_change_reported_exactly_once(base, seed, data):
    target, _ = rename_shuffle(base, random.Random(seed))
    rec = data.draw(st.sampled_from(target["orders"]))
    rec["total"] = 999
    d, paths, _ = run(base, target)
    assert changes(d) == 1 and paths[id(d.datasets["orders"].modified[0])] == ["total"]


# ------------------------------------------------------------------ scale

@pytest.mark.slow
def test_scale_report():
    def world(n, prefix, rnd, dup):
        gid = lambda k: f"{prefix}-0000-4000-8000-{k:012d}"
        orders = [{"id": gid(k), "status": rnd.choice(["new", "paid"]),
                   "total": rnd.randint(1, 50) if rnd.random() > dup else 10} for k in range(n)]
        items = [{"id": gid(n + k), "order_id": rnd.choice(orders)["id"], "sku": rnd.choice("abc"), "qty": 1}
                 for k in range(2 * n)]
        return {"orders": orders, "items": items}

    print()
    for n, dup in [(100, 0.0), (500, 0.0), (500, 0.9), (1000, 0.5), (2000, 0.5)]:
        rnd = random.Random(n)
        b = world(n, "aaaaaaaa", rnd, dup)
        t = {d: [{k: (v.replace("aaaaaaaa", "bbbbbbbb") if isinstance(v, str) else v) for k, v in r.items()}
                 for r in recs] for d, recs in b.items()}
        for recs in t.values():
            rnd.shuffle(recs)
        t0 = time.time()
        d, _, _ = run(b, t, fixed=())
        elapsed = time.time() - t0
        # one real change in the middle: an item moves
        t["items"][0]["order_id"] = next(o["id"] for o in t["orders"] if o["id"] != t["items"][0]["order_id"])
        d2, _, _ = run(b, t, fixed=())
        print(f"  {n:>5} orders + {2*n:>5} items, {int(dup*100):>2}% dup: {elapsed:5.2f}s, "
              f"false changes {changes(d)}, after moving one item: {changes(d2)} finding(s)")
        assert changes(d) == 0 and changes(d2) >= 1
