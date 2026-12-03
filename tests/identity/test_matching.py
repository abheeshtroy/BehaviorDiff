"""The matcher must pass everything: repros, exact referee, large-world no-false-alarm, locality, calibration."""
import random

from hypothesis import HealthCheck, given, settings, strategies as st

from engine.calibration import unstable_columns
from engine.identity import Identity
from engine.manifest import NormalizeConfig
from engine.observers.datastore import DBDiff, DatasetDiff, RecordChange, match_deltas
from referee import CFG, FIX, GEN_B, GEN_T, PLAIN, make_target, same_world, worlds, _gen_ids

S = settings(suppress_health_check=list(HealthCheck), database=None)
P1 = "11111111-1111-4111-8111-111111111111"
P2 = "22222222-2222-4222-8222-222222222222"


def run(base: dict, target: dict, cfg=CFG, fixed=FIX, kinds="inserted"):
    kf = {d: ["id"] for d in set(base) | set(target)}
    diff, m = match_deltas(
        DBDiff(datasets={d: DatasetDiff(**{kinds: r}) for d, r in base.items()}, key_fields=kf),
        DBDiff(datasets={d: DatasetDiff(**{kinds: r}) for d, r in target.items()}, key_fields=kf),
        Identity(cfg, fixed))
    paths = {id(rc): rc.changed_paths for dd in diff.datasets.values() for rc in dd.modified}
    return diff, paths, m.structurally_different


def changes(diff):
    return sum(len(x.inserted) + len(x.deleted) + len(x.modified) for x in diff.datasets.values())


# ------------------------------------------------------------------ repros

def test_R1_same_inserts_any_order():
    d, _, _ = run({"o": [{"id": "aaa", "total": 5}, {"id": "zzz", "total": 10}]},
                  {"o": [{"id": "bbb", "total": 10}, {"id": "yyy", "total": 5}]}, NormalizeConfig(uuid_fields=["id"]))
    assert changes(d) == 0


def test_R2_skipped_update_on_seeded_record():
    inv = lambda pid, a, b: RecordChange(key={"id": pid}, before={"id": pid, "stock": a}, after={"id": pid, "stock": b})
    d, paths, _ = run({"inv": [inv(P1, 10, 9), inv(P2, 5, 4)]}, {"inv": [inv(P2, 5, 4)]},
                      fixed={P1, P2}, kinds="modified")
    mods = d.datasets["inv"].modified
    assert len(mods) == 1 and mods[0].key == {"id": P1}
    assert (mods[0].before["stock"], mods[0].after["stock"]) == (9, 10) and paths[id(mods[0])] == ["stock"]


def test_R4_skipped_insert_with_integer_keys():
    order = lambda oid, cart: {"id": oid, "cart_id": cart, "total": 10}
    d, _, _ = run({"o": [order(4, GEN_B[4]), order(5, GEN_B[5])]}, {"o": [order(5, GEN_T[5])]})
    assert changes(d) == 1 and d.datasets["o"].deleted[0]["id"] == 4


def test_R6_new_row_references_wrong_existing_record():
    d, paths, _ = run({"o": [{"id": 4, "product_id": P1}]}, {"o": [{"id": 4, "product_id": P2}]}, fixed={P1, P2})
    mods = d.datasets["o"].modified
    assert len(mods) == 1 and paths[id(mods[0])] == ["product_id"]


def test_R7_calibration_keeps_real_fields_and_regression_surfaces():
    cfg = NormalizeConfig(uuid_fields=["id"])
    delta = lambda rows: DBDiff(datasets={"o": DatasetDiff(inserted=rows)}, key_fields={"o": ["id"]})
    runs = [delta([{"id": "a1", "total": 5}, {"id": "b1", "total": 10}]),
            delta([{"id": "a2", "total": 10}, {"id": "b2", "total": 5}]),
            delta([{"id": "a3", "total": 5}, {"id": "b3", "total": 10}])]
    assert unstable_columns(runs, cfg) == {}
    d, _, _ = run({"o": [{"id": "x1", "total": 5}, {"id": "x2", "total": 10}]},
                  {"o": [{"id": "y1", "total": 5}, {"id": "y2", "total": 11}]}, cfg)
    assert changes(d) == 1


# ------------------------------------------------------------------ exact referee, small worlds

@S
@given(worlds(), st.integers(0, 2**32), st.booleans())
def test_agrees_with_exact_referee(base, seed, mutate):
    target = make_target(base, random.Random(seed), mutate)
    d, _, different = run(base, target)
    truth_same = same_world(base, target)
    assert (changes(d) == 0) == truth_same
    if not truth_same:
        assert different or changes(d) > 0   # a real difference is never lost


# ------------------------------------------------------------------ large worlds

@st.composite
def big_worlds(draw):
    """Up to 25 orders / 60 items with heavy duplication and shared + seeded references."""
    n_o, n_i = draw(st.integers(1, 25)), draw(st.integers(0, 60))
    gid = iter(GEN_B * 3)
    ids = [f"aaaaaaaa-0000-4000-8000-{n:012d}" for n in range(n_o + n_i)]
    orders = [{"id": ids[k], "status": draw(st.sampled_from(["new", "paid"])), "total": draw(st.sampled_from([5, 10])),
               "ref": draw(st.sampled_from([FIX[0], None]))} for k in range(n_o)]
    items = [{"id": ids[n_o + k], "order_id": draw(st.sampled_from([o["id"] for o in orders])),
              "sku": draw(st.sampled_from(["a", "b"])), "qty": draw(st.sampled_from([1, 2]))} for k in range(n_i)]
    return {"orders": orders, "items": items}


def rename_shuffle(base, rnd):
    ids = set()
    _gen_ids(base, {i for recs in base.values() for r in recs for i in r.values() if isinstance(i, str)}, ids)
    gen = sorted(v for v in ids if v.startswith("aaaaaaaa"))
    fresh = [f"bbbbbbbb-0000-4000-8000-{n:012d}" for n in range(len(gen))]
    rnd.shuffle(fresh)
    m = dict(zip(gen, fresh))
    out = {}
    for d, recs in base.items():
        rs = [{k: m.get(v, v) for k, v in sorted(r.items(), key=lambda kv: rnd.random())} for r in recs]
        rnd.shuffle(rs)
        out[d] = rs
    return out, m


@S
@given(big_worlds(), st.integers(0, 2**32))
def test_large_worlds_no_false_alarms(base, seed):
    target, _ = rename_shuffle(base, random.Random(seed))
    d, _, different = run(base, target)
    assert changes(d) == 0 and not different


@S
@given(big_worlds(), st.integers(0, 2**32), st.data())
def test_large_worlds_single_field_change_is_reported_exactly_once(base, seed, data):
    """Locality: change one plain field on one record -> one finding, that record, that field."""
    rnd = random.Random(seed)
    target, m = rename_shuffle(base, rnd)
    ds = data.draw(st.sampled_from([d for d in target if target[d]]))
    rec = data.draw(st.sampled_from(target[ds]))
    field = "total" if ds == "orders" else "qty"
    rec[field] = {"total": 999, "qty": 999}[field]          # a value used nowhere else
    d, paths, _ = run(base, target)
    assert changes(d) == 1
    mod = d.datasets[ds].modified
    assert len(mod) == 1 and paths[id(mod[0])] == [field] and mod[0].after["id"] == rec["id"]


@S
@given(big_worlds(), st.integers(0, 2**32), st.data())
def test_large_worlds_reattached_item_is_reported(base, seed, data):
    """Moving one item to a different order (with different content) must be reported, on that item."""
    rnd = random.Random(seed)
    target, m = rename_shuffle(base, rnd)
    orders = target["orders"]
    candidates = [(it, o) for it in target["items"] for o in orders
                  if o["id"] != it["order_id"]
                  and (o["status"], o["total"], o["ref"]) != next((x["status"], x["total"], x["ref"]) for x in orders if x["id"] == it["order_id"])]
    if not candidates:
        return
    item, new_order = data.draw(st.sampled_from(candidates))
    item["order_id"] = new_order["id"]
    d, paths, different = run(base, target)
    # Exactly one finding: an item's order_id changed, on an item with the moved item's content.
    # (Which of several identical items "moved" is unknowable: generated ids carry no identity.)
    assert different and changes(d) == 1
    mod = d.datasets["items"].modified
    assert len(mod) == 1 and paths[id(mod[0])] == ["order_id"]
    assert (mod[0].before["sku"], mod[0].before["qty"]) == (item["sku"], item["qty"])


@S
@given(big_worlds(), st.integers(0, 2**32))
def test_calibration_no_noise_when_runs_only_differ_in_ids_and_order(base, seed):
    rnd = random.Random(seed)
    kf = {d: ["id"] for d in base}
    as_delta = lambda w: DBDiff(datasets={d: DatasetDiff(inserted=r) for d, r in w.items()}, key_fields=kf)
    runs = [as_delta(base)] + [as_delta(rename_shuffle(base, rnd)[0]) for _ in range(2)]
    assert unstable_columns(runs, CFG, FIX) == {}
