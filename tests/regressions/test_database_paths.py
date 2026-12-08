"""Database records are measured and compared per path, with unordered lists matched as bags.

Before this, database calibration reduced every changed path to its column: one
noisy field inside a JSON column marked the whole column as noise, and a real
change elsewhere in that column, of the same kind, was excused. Record lists
compared by position only, so a list the app builds from a set had its whole
column marked as noise.

Each test drives the real engine: CalibrationSamples measures repeated runs of
one version, compare_deltas matches the comparison run, compare() decides.
"""
from typing import Any

import pytest

from engine.calibration import CalibrationSamples, MeasuredInstability
from engine.comparator import compare
from engine.manifest import ManifestError, NormalizeConfig, parse_manifest
from engine.observers.datastore import DBDiff, DatasetDiff, compare_deltas

CFG = NormalizeConfig(uuid_fields=["*.id", "id"])
g = lambda p, n: f"{p}-0000-4000-8000-{n:012d}"
CART = g("11111111", 1)  # a seeded cart: the same id in both databases
FIXED = frozenset({CART})
TAGS = ["gift", "fragile", "express", "priority"]


def meta_delta(*records: dict[str, Any], dataset: str = "cart_meta", key: str = "cart_id") -> DBDiff:
    return DBDiff(datasets={dataset: DatasetDiff(inserted=list(records))}, key_fields={dataset: [key]})


def meta(n: int = 0, **fields: Any) -> dict[str, Any]:
    """One cart_meta record; fields go inside the meta column."""
    return {"cart_id": CART, "meta": fields}


def measure(runs: list[DBDiff], declared: dict[str, list[str]] | None = None) -> MeasuredInstability:
    """Calibrate over the same runs for base and target (each run is one identical reset)."""
    samples = CalibrationSamples()
    for run in runs:
        samples.add_run([], [], run, run)
    return samples.measure(CFG, fixed=FIXED, declared_lists=declared)


def findings(base: DBDiff, target: DBDiff, measured: MeasuredInstability | None = None,
             declared: dict[str, list[str]] | None = None):
    diff = compare_deltas(base, target, CFG, fixed=FIXED,
                          unordered=measured.database_unordered if measured else None, declared=declared)
    return compare(http_diffs=[], database_diff=diff, outbound_diff=None, normalize_config=CFG,
                   total_workflows=1, total_steps=1, duration_seconds=0, database_type="postgres",
                   instability=measured, fixed=FIXED).findings


# ------------------------------------------------------------------ path-level calibration

def test_a_noisy_field_does_not_excuse_a_real_change_beside_it():
    """The reproduction: meta.added_at varies between identical runs; meta.status paid -> refunded is real."""
    runs = [meta_delta(meta(status="paid", added_at=f"2026-12-07T10:00:0{n}")) for n in range(3)]
    measured = measure(runs)
    assert measured.database_paths("cart_meta") == {"meta.added_at"}

    f = findings(meta_delta(meta(status="paid", added_at="2026-12-07T11:00:00")),
                 meta_delta(meta(status="refunded", added_at="2026-12-07T11:00:01")), measured)
    assert len(f) == 1
    assert f[0].changed_paths == ["meta.status"]


def test_the_noise_alone_is_not_a_finding():
    runs = [meta_delta(meta(status="paid", added_at=f"2026-12-07T10:00:0{n}")) for n in range(3)]
    measured = measure(runs)
    assert findings(meta_delta(meta(status="paid", added_at="2026-12-07T11:00:00")),
                    meta_delta(meta(status="paid", added_at="2026-12-07T11:00:01")), measured) == []


@pytest.mark.parametrize("field, before, after", [
    ("status", "paid", "refunded"),   # string, the same kind as the noisy sibling
    ("count", 1, 2),                  # int
    ("gift", True, False),            # bool
])
def test_a_change_to_a_different_field_under_the_same_column_is_reported(field, before, after):
    runs = [meta_delta(meta(**{field: before}, touched=f"t{n}", spare=n)) for n in range(3)]
    measured = measure(runs)
    assert measured.database_paths("cart_meta") == {"meta.touched", "meta.spare"}

    f = findings(meta_delta(meta(**{field: before}, touched="b", spare=7)),
                 meta_delta(meta(**{field: after}, touched="t", spare=8)), measured)
    assert len(f) == 1
    assert f[0].changed_paths == [f"meta.{field}"]


def test_a_scalar_columns_measured_key_is_exactly_the_column_name():
    runs = [DBDiff(datasets={"orders": DatasetDiff(inserted=[{"id": CART, "total": 100 + n, "status": "new"}])},
                   key_fields={"orders": ["id"]}) for n in range(3)]
    measured = measure(runs)
    assert measured.database_paths("orders") == {"total"}
    assert measured.database_kinds["orders"].base == {"total": {"int"}}


def test_an_index_specific_noisy_field_in_an_ordered_list_marks_only_that_index():
    lines = lambda at0, at1="fixed": [{"sku": "a", "at": at0}, {"sku": "b", "at": at1}]
    runs = [meta_delta(meta(lines=lines(f"t{n}"))) for n in range(3)]
    measured = measure(runs)
    assert measured.database_paths("cart_meta") == {"meta.lines[0].at"}
    assert measured.database_unordered == {}

    # The noisy index is excused; the same field at another index is not.
    assert findings(meta_delta(meta(lines=lines("x"))), meta_delta(meta(lines=lines("y"))), measured) == []
    f = findings(meta_delta(meta(lines=lines("x", "fixed"))), meta_delta(meta(lines=lines("x", "moved"))), measured)
    assert len(f) == 1
    assert f[0].changed_paths == ["meta.lines[1].at"]


def test_a_record_one_run_lacks_marks_each_leaf_path_it_holds():
    extra = {"cart_id": g("22222222", 2), "meta": {"status": "x", "lines": [{"sku": "a"}]}}
    runs = [meta_delta(meta(status="paid")), meta_delta(meta(status="paid"), extra), meta_delta(meta(status="paid"))]
    measured = measure(runs)
    assert measured.database_paths("cart_meta") == {"cart_id", "meta.status", "meta.lines[0].sku"}
    assert measured.database_kinds["cart_meta"].base["meta.status"] == {"string", "absent"}


# ------------------------------------------------------------------ unordered record lists

def set_ordered_runs() -> list[DBDiff]:
    """A tags list built from a set: same contents, a different order every run."""
    orders = [TAGS, list(reversed(TAGS)), TAGS[2:] + TAGS[:2]]
    return [meta_delta(meta(status="paid", tags=list(order))) for order in orders]


def test_a_set_ordered_record_list_is_detected_as_unordered_not_noise():
    measured = measure(set_ordered_runs())
    assert measured.database_unordered == {"cart_meta": {"meta.tags"}}
    assert measured.database_paths("cart_meta") == set()


def test_an_order_only_difference_in_a_detected_list_is_not_a_finding():
    measured = measure(set_ordered_runs())
    assert findings(meta_delta(meta(status="paid", tags=TAGS)),
                    meta_delta(meta(status="paid", tags=sorted(TAGS))), measured) == []


def test_one_element_removed_from_a_detected_list_is_one_finding_at_star():
    measured = measure(set_ordered_runs())
    f = findings(meta_delta(meta(status="paid", tags=TAGS)),
                 meta_delta(meta(status="paid", tags=[t for t in reversed(TAGS) if t != "express"])), measured)
    assert len(f) == 1
    assert f[0].changed_paths == ["meta.tags[*]"]


def test_an_element_changed_in_a_detected_list_is_named_at_star():
    measured = measure(set_ordered_runs())
    f = findings(meta_delta(meta(status="paid", tags=TAGS)),
                 meta_delta(meta(status="paid", tags=["gifts", "priority", "fragile", "express"])), measured)
    assert len(f) == 1
    assert f[0].changed_paths == ["meta.tags[*]"]


def test_a_field_changed_inside_an_object_element_of_a_detected_list_is_named_at_star():
    items = [{"sku": "a", "qty": 1}, {"sku": "b", "qty": 2}, {"sku": "c", "qty": 3}]
    runs = [meta_delta(meta(items=order)) for order in (items, items[::-1], items[1:] + items[:1])]
    measured = measure(runs)
    assert measured.database_unordered == {"cart_meta": {"meta.items"}}
    changed = [dict(items[2]), dict(items[0]), {"sku": "b", "qty": 5}]
    f = findings(meta_delta(meta(items=items)), meta_delta(meta(items=changed)), measured)
    assert len(f) == 1
    assert f[0].changed_paths == ["meta.items[*].qty"]


def test_an_undetected_undeclared_list_reports_an_order_change_not_element_changes():
    f = findings(meta_delta(meta(status="paid", tags=TAGS)), meta_delta(meta(status="paid", tags=sorted(TAGS))))
    assert len(f) == 1
    assert f[0].changed_paths == ["meta.tags[order]"]


def test_a_declared_list_is_a_bag_with_calibration_off():
    declared = {"cart_meta": ["meta.tags"]}
    single = measure([meta_delta(meta(tags=TAGS))], declared)     # calibration_runs: 1
    assert single.runs == 1
    assert findings(meta_delta(meta(tags=TAGS)), meta_delta(meta(tags=sorted(TAGS))), single, declared) == []
    f = findings(meta_delta(meta(tags=TAGS)), meta_delta(meta(tags=TAGS[1:])), single, declared)
    assert len(f) == 1
    assert f[0].changed_paths == ["meta.tags[*]"]


def test_a_declared_pattern_with_a_star_index_matches_nested_lists():
    declared = {"cart_meta": ["meta.lines[*].codes"]}
    lines = lambda *codes: [{"sku": "a", "codes": list(codes)}]
    assert findings(meta_delta(meta(lines=lines("x", "y"))), meta_delta(meta(lines=lines("y", "x"))),
                    declared=declared) == []


def test_records_with_generated_keys_pair_correctly_when_their_lists_differ_only_in_order():
    """The order of a bag list must not throw record pairing off: the change lands on the right record."""
    def run(n: int, tags_a: list[str], tags_b: list[str], total_b: int = 10) -> DBDiff:
        return DBDiff(datasets={"orders": DatasetDiff(inserted=[
            {"id": g("aaaaaaaa", n), "tags": tags_a, "total": 5},
            {"id": g("bbbbbbbb", n), "tags": tags_b, "total": total_b},
        ])}, key_fields={"orders": ["id"]})

    runs = [run(1, ["x", "y", "z"], ["p", "q"]), run(2, ["z", "y", "x"], ["q", "p"]), run(3, ["y", "z", "x"], ["p", "q"])]
    measured = measure(runs)
    assert measured.database_unordered == {"orders": {"tags"}}
    assert measured.database_paths("orders") == set()

    assert findings(run(4, ["x", "y", "z"], ["p", "q"]), run(5, ["z", "x", "y"], ["q", "p"]), measured) == []
    f = findings(run(4, ["x", "y", "z"], ["p", "q"]), run(5, ["z", "x", "y"], ["q", "p"], total_b=11), measured)
    assert len(f) == 1
    assert f[0].changed_paths == ["total"]
    assert f[0].evidence_base["tags"] == ["p", "q"]  # B's record, not A's


# ------------------------------------------------------------------ manifest

def _manifest(database: dict[str, Any]) -> dict[str, Any]:
    return {
        "app": {"name": "a", "start": "run", "port": 8000, "healthcheck": "/health"},
        "database": {"type": "postgres", "seed": "seed.sql", **database},
        "compare": {"base_ref": "main", "target_ref": "x"},
        "workflows": [{"name": "w", "steps": [{"method": "GET", "path": "/"}]}],
    }


def test_database_unordered_lists_is_a_mapping_of_dataset_to_paths():
    m = parse_manifest(_manifest({"unordered_lists": {"shop.cart_meta": ["meta.tags"]}}))
    assert m.database is not None
    assert m.database.unordered_lists == {"shop.cart_meta": ["meta.tags"]}


def test_an_unknown_dataset_in_unordered_lists_is_an_error_when_datasets_are_listed():
    with pytest.raises(ManifestError, match="unordered_lists"):
        parse_manifest(_manifest({"observe_datasets": ["carts"], "unordered_lists": {"cart_meta": ["meta.tags"]}}))


def test_unordered_lists_need_not_name_listed_datasets_when_datasets_are_discovered():
    m = parse_manifest(_manifest({"unordered_lists": {"cart_meta": ["meta.tags"]}}))
    assert m.database is not None and m.database.observe_datasets == []


def test_comparing_a_candidate_record_pair_commits_no_id_binding():
    """The matcher tries candidate pairs on a tentative overlay; settling a bag list must not bind ids early.

    Otherwise a rejected candidate's bindings would stay, and the right pairing
    would then read as a changed id.
    """
    from engine.bodies import record_diff
    from engine.identity import Identity, Overlay
    from engine.matching import Bags

    i = Identity(CFG)
    ov = Overlay(i)
    b = {"id": g("aaaaaaaa", 1), "items": [{"id": g("cccccccc", 1), "q": 1}, {"id": g("cccccccc", 2), "q": 2}], "z": 1}
    t = {"id": g("bbbbbbbb", 1), "items": [{"id": g("dddddddd", 2), "q": 2}, {"id": g("dddddddd", 1), "q": 1}], "z": 2}
    assert record_diff(b, t, i, ov, Bags(measured=frozenset({"items"}))) == ["z"]
    assert i.b2t == {} and i.t2b == {}
    assert ov.b2t[g("cccccccc", 1)] == g("dddddddd", 1)  # held tentatively, for the matcher to commit


def test_a_response_list_declared_with_a_star_index_is_matched_as_a_bag():
    """normalize.unordered_lists patterns are star form: "[*]" is the index marker, not a character class."""
    from engine.bodies import compare_step

    cfg = NormalizeConfig(unordered_lists=["data.items[*].tags"])
    body = lambda *tags: {"data": {"items": [{"tags": list(tags)}]}}
    assert compare_step(body("a", "b"), body("b", "a"), cfg) == []
    assert compare_step(body("a", "b"), body("b", "a"), NormalizeConfig()) == ["data.items[0].tags[order]"]
