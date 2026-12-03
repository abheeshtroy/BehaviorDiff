"""An exact brute-force referee, and random worlds to feed it (a test helper, not a test module).

The referee decides "do base and target show the same behaviour?" by trying
every possible renaming of generated ids (small worlds only, so this is exact).
The engine must report no changes exactly when the referee says "same" -
no false alarms, no misses.
"""
import itertools
import random

from hypothesis import strategies as st

from engine.manifest import NormalizeConfig

GEN_B = [f"aaaaaaaa-0000-4000-8000-{n:012d}" for n in range(40)]  # base's generated ids
GEN_T = [f"bbbbbbbb-0000-4000-8000-{n:012d}" for n in range(40)]  # target's generated ids
FIX = [f"cccccccc-0000-4000-8000-{n:012d}" for n in range(4)]     # seeded, same in both
CFG = NormalizeConfig()
PLAIN = [0, 1, 2, True, False, 1.5, 2.0, "x", "y", None]


# ----------------------------------------------------------------- referee

def _tag(v):
    if isinstance(v, dict):
        return ("d", tuple(sorted((k, _tag(x)) for k, x in v.items())))
    if isinstance(v, list):
        return ("l", tuple(_tag(x) for x in v))
    return ("v", type(v).__name__, repr(v))


def _rename(v, m):
    if isinstance(v, dict):
        return {k: _rename(x, m) for k, x in v.items()}
    if isinstance(v, list):
        return [_rename(x, m) for x in v]
    return m.get(v, v)


def _gen_ids(v, pool, out):
    if isinstance(v, dict):
        for x in v.values():
            _gen_ids(x, pool, out)
    elif isinstance(v, list):
        for x in v:
            _gen_ids(x, pool, out)
    elif v in pool:
        out.add(v)


def same_world(base: dict, target: dict) -> bool:
    """Exact: is there a renaming of base's generated ids that makes base equal target?"""
    if set(base) != set(target) or any(len(base[d]) != len(target[d]) for d in base):
        return False
    b_ids, t_ids = set(), set()
    _gen_ids(base, set(GEN_B), b_ids)
    _gen_ids(target, set(GEN_T), t_ids)
    if len(b_ids) != len(t_ids):
        return False
    b_ids, t_ids = sorted(b_ids), sorted(t_ids)
    want = {d: sorted(map(_tag, recs)) for d, recs in target.items()}
    for perm in itertools.permutations(t_ids):
        m = dict(zip(b_ids, perm))
        if all(sorted(_tag(_rename(r, m)) for r in base[d]) == want[d] for d in base):
            return True
    return False


# ----------------------------------------------------------------- worlds

@st.composite
def worlds(draw):
    """Brand-new parent/child records, lots of duplicates, shared and seeded references."""
    n_par, n_ch = draw(st.integers(0, 3)), draw(st.integers(0, 3))
    ids = GEN_B[: n_par + n_ch]
    parents = [{"id": ids[k], "label": draw(st.sampled_from([0, 1])),
                "ref": draw(st.sampled_from([FIX[0], FIX[1], None])), "v": draw(st.sampled_from(PLAIN))}
               for k in range(n_par)]
    children = []
    for k in range(n_ch):
        pid = draw(st.sampled_from([p["id"] for p in parents] + [None])) if parents else None
        children.append({"id": ids[n_par + k], "parent_id": pid, "sku": draw(st.sampled_from(["a", "b"])),
                         "tags": draw(st.lists(st.sampled_from(["t1", "t2"]), max_size=2))})
    return {"parents": parents, "children": children}


def make_target(base: dict, rnd: random.Random, mutate: bool) -> dict:
    ids = set()
    _gen_ids(base, set(GEN_B), ids)
    fresh = iter(rnd.sample(GEN_T, len(GEN_T)))
    m = {i: next(fresh) for i in sorted(ids)}
    target = {}
    for d, recs in base.items():
        out = []
        for r in recs:
            keys = list(r)
            rnd.shuffle(keys)  # key order must never matter
            out.append({k: _rename(r[k], m) for k in keys})
        rnd.shuffle(out)       # record order must never matter
        target[d] = out
    if mutate:
        _mutate(target, rnd, fresh)
    return target


def _mutate(t: dict, rnd: random.Random, fresh) -> None:
    datasets = [d for d in t if t[d]]
    choice = rnd.randrange(6)
    if not datasets or choice == 0:          # add a record
        d = rnd.choice(list(t))
        t[d].append({"id": next(fresh), "label": rnd.choice([0, 1]), "ref": None, "v": rnd.choice(PLAIN)}
                    if d == "parents" else
                    {"id": next(fresh), "parent_id": None, "sku": rnd.choice("ab"), "tags": []})
        return
    d = rnd.choice(datasets)
    r = rnd.choice(t[d])
    if choice == 1:                          # drop a record
        t[d].remove(r)
    elif choice == 2:                        # change / retype a plain value
        field = "v" if d == "parents" else "sku"
        r[field] = rnd.choice(PLAIN + ["a", "b"])
    elif choice == 3 and d == "parents":     # point at a different seeded record
        r["ref"] = rnd.choice([FIX[0], FIX[1], FIX[2], None])
    elif choice == 4 and d == "children":    # attach to a different (or no / unknown) parent
        r["parent_id"] = rnd.choice([p["id"] for p in t["parents"]] + [None, next(fresh)])
    else:                                    # change a list
        if d == "children":
            r["tags"] = rnd.choice([[], ["t1"], ["t2"], ["t1", "t2"], ["t2", "t1"]])
        else:
            r["label"] = rnd.choice([0, 1, True])

