"""items_unpaired for an unordered list inside database records.

A response body's unordered list, a dataset's records and an endpoint's
outbound calls already raise items_unpaired when their matching ends with
unpaired items on both sides: an item reported added and another removed may
be one item, changed. An unordered list inside a database record is matched
the same way and now says so the same way, naming the dataset, the kind of
change and the list, with the element counts summed over its records.

Only the record pairs the matcher settled count: a candidate pair it tried
and dropped never raises the notice.
"""
from typing import Any

from engine.calibration import CalibrationSamples
from engine.comparator import NOTICE_ITEMS_UNPAIRED, compare
from engine.manifest import NormalizeConfig
from engine.identity import Identity, Overlay
from engine.matching import changed_paths, pairing_diff
from engine.observers.datastore import DBDiff, DatasetDiff, RecordChange, compare_deltas, dataset_bags, db_items

CFG = NormalizeConfig(uuid_fields=["*.id", "id"])
DECLARED = {"carts": ["items"]}

ONE_EACH = [{"sku": "A", "qty": 1}, {"sku": "B", "qty": 1}]
BOTH_CHANGED = [{"sku": "A", "qty": 2}, {"sku": "B", "qty": 2}]


def inserted(*carts: tuple[Any, list[dict[str, Any]]]) -> DBDiff:
    return DBDiff(datasets={"carts": DatasetDiff(inserted=[{"id": key, "items": items} for key, items in carts])},
                  key_fields={"carts": ["id"]})


def modified(key: int, items: list[dict[str, Any]]) -> DBDiff:
    change = RecordChange(key={"id": key}, before={"id": key, "items": []}, after={"id": key, "items": items})
    return DBDiff(datasets={"carts": DatasetDiff(modified=[change])}, key_fields={"carts": ["id"]})


def result(base: DBDiff, target: DBDiff, **kwargs: Any):
    diff = compare_deltas(base, target, CFG, declared=DECLARED, **kwargs)
    return compare(http_diffs=[], database_diff=diff, outbound_diff=None, normalize_config=CFG,
                   total_workflows=1, total_steps=1, duration_seconds=0, database_type="postgres")


def subjects(res) -> list[str]:
    return res.notice_subjects.get(NOTICE_ITEMS_UNPAIRED, [])


def test_inserted_records_whose_list_elements_end_unpaired_on_both_sides_raise_the_notice():
    res = result(inserted((1, ONE_EACH)), inserted((1, BOTH_CHANGED)))
    assert NOTICE_ITEMS_UNPAIRED in res.notices
    assert subjects(res) == ["database carts inserted items[*] (base 2, target 2)"]
    # The finding is reported as before: the notice only says how far to trust it.
    assert [f.changed_paths for f in res.findings] == [["items[*]"]]


def test_modified_records_raise_it_too():
    res = result(modified(1, ONE_EACH), modified(1, BOTH_CHANGED))
    assert subjects(res) == ["database carts modified items[*] (base 2, target 2)"]


def test_counts_are_summed_over_the_records_of_a_group():
    res = result(inserted((1, ONE_EACH), (2, ONE_EACH)), inserted((1, BOTH_CHANGED), (2, BOTH_CHANGED)))
    assert subjects(res) == ["database carts inserted items[*] (base 4, target 4)"]


def test_elements_that_pair_raise_nothing():
    """One element changed: it pairs with its counterpart and is reported at items[*].qty."""
    res = result(inserted((1, ONE_EACH)), inserted((1, [{"sku": "B", "qty": 2}, {"sku": "A", "qty": 1}])))
    assert [f.changed_paths for f in res.findings] == [["items[*].qty"]]
    assert NOTICE_ITEMS_UNPAIRED not in res.notices


def test_a_reordered_list_raises_nothing():
    res = result(inserted((1, ONE_EACH)), inserted((1, list(reversed(ONE_EACH)))))
    assert res.findings == []
    assert NOTICE_ITEMS_UNPAIRED not in res.notices


def test_an_element_only_one_side_has_raises_nothing():
    res = result(inserted((1, ONE_EACH)), inserted((1, [*ONE_EACH, {"sku": "C", "qty": 1}])))
    assert [f.changed_paths for f in res.findings] == [["items[*]"]]
    assert NOTICE_ITEMS_UNPAIRED not in res.notices


def test_a_candidate_pair_the_matcher_tries_leaves_no_trace():
    """The matcher tries candidate pairs with pairing_diff and may drop them: whatever their
    lists do, nothing reaches the identity. Only changed_paths on a pair it settled, given a
    sink, collects the unpaired lists."""
    bags = dataset_bags(["carts"], declared=DECLARED)
    [b] = db_items(inserted((1, ONE_EACH)), {"carts": ["id"]}, bags)
    [t] = db_items(inserted((1, BOTH_CHANGED)), {"carts": ["id"]}, bags)
    i = Identity(CFG)
    assert pairing_diff(b, t, i, Overlay(i)) == ["record:items[*]"]
    assert changed_paths(b, t, i) == ["items[*]"]
    assert i.unpaired == {}
    sink: dict[str, tuple[int, int]] = {}
    changed_paths(b, t, i, sink)
    assert sink == {"items[*]": (2, 2)}
    assert i.unpaired == {}


def test_calibration_names_a_record_list_it_could_not_pair():
    """The quantities trade places between the cart's two elements from run to run: no path's
    values change as a multiset, so nothing is left out of pairing, and calibration can't pair
    the elements run to run. The comparison says so."""
    runs = [inserted((1, [{"sku": "A", "qty": a}, {"sku": "B", "qty": b}])) for a, b in ((1, 2), (2, 1), (1, 2))]
    samples = CalibrationSamples()
    for delta in runs:
        samples.add_run([], [], delta, delta)
    measured = samples.measure(CFG, declared_lists=DECLARED)
    diff = compare_deltas(runs[-1], runs[-1], CFG, declared=DECLARED, noise=measured.database)
    res = compare(http_diffs=[], database_diff=diff, outbound_diff=None, normalize_config=CFG,
                  total_workflows=1, total_steps=1, duration_seconds=0, database_type="postgres",
                  instability=measured)
    assert subjects(res) == [
        "calibration, base database carts inserted items[*]",
        "calibration, target database carts inserted items[*]",
    ]
