"""Leftovers that are copies of one item: a duplicated insert next to per-run noise.

After every other phase, a group can keep unexplained generated-key items on
both sides. One on each side is the same item, changed. Several pair only when
the side that keeps some unpaired is interchangeable copies (same content,
same place in the graph, the very same references): then
every assignment reports the same thing. Anything else stays as it was.
"""
import random

from hypothesis import HealthCheck, given, settings, strategies as st

from engine import matching
from test_matching import run

S = settings(suppress_health_check=list(HealthCheck), database=None)
g = lambda p, n: f"{p}-0000-4000-8000-{n:012d}"
A = lambda n: g("aaaaaaaa", n)
B = lambda n: g("bbbbbbbb", n)


def note(id_, at, body="ship it"):
    # "at" is a clock: different in every run, so it differs between base and target.
    return {"id": id_, "body": body, "at": at}


def described(d):
    """Every finding, as data that doesn't depend on the order the matcher saw the items in."""
    out = []
    for ds, dd in sorted(d.datasets.items()):
        out += [(ds, "inserted", r["id"]) for r in dd.inserted]
        out += [(ds, "deleted", r["id"]) for r in dd.deleted]
        out += [(ds, "modified", m.before["id"], m.after["id"], tuple(m.changed_paths)) for m in dd.modified]
    return sorted(out)


def without_rule(fn):
    """fn() with the new rule removed: no leftovers are ever interchangeable, as before it existed."""
    orig = matching._interchangeable
    matching._interchangeable = lambda *args: False
    try:
        return fn()
    finally:
        matching._interchangeable = orig


ONE_VS_TWO = ({"notes": [note(A(0), "t0")]}, {"notes": [note(B(0), "t1"), note(B(1), "t1")]})
TWO_VS_ONE = ({"notes": [note(A(0), "t0"), note(A(1), "t0")]}, {"notes": [note(B(0), "t1")]})
THREE_VS_TWO = (
    {"notes": [note(A(0), "t0"), note(A(1), "t0"), note(A(2), "t0")]},
    {"notes": [note(B(0), "t1"), note(B(1), "t2", body="ship it now")]},
)


def test_one_base_against_two_identical_target_copies_is_one_insert():
    d, paths, _ = run(*ONE_VS_TWO)
    notes = d.datasets["notes"]
    assert len(notes.inserted) == 1 and notes.deleted == []
    assert [paths[id(m)] for m in notes.modified] == [["at"]]   # the pair differs only by the noise


def test_SABOTAGE_without_the_rule_the_duplicate_reads_as_a_delete_and_two_inserts():
    d = without_rule(lambda: run(*ONE_VS_TWO)[0])
    notes = d.datasets["notes"]
    assert (len(notes.inserted), len(notes.deleted), len(notes.modified)) == (2, 1, 0)


def test_two_identical_base_copies_against_one_target_is_one_delete():
    d, paths, _ = run(*TWO_VS_ONE)
    notes = d.datasets["notes"]
    assert len(notes.deleted) == 1 and notes.inserted == []
    assert [paths[id(m)] for m in notes.modified] == [["at"]]


def test_three_copies_against_two_distinct_items_pair_two_and_leave_one():
    d, _, _ = run(*THREE_VS_TWO)
    notes = d.datasets["notes"]
    assert len(notes.modified) == 2 and len(notes.deleted) == 1 and notes.inserted == []
    assert sorted(tuple(m.changed_paths) for m in notes.modified) == [("at",), ("at", "body")]


def test_three_copies_against_two_distinct_items_report_the_same_every_run():
    first = described(run(*THREE_VS_TWO)[0])
    for _ in range(20):
        assert described(run(*THREE_VS_TWO)[0]) == first


def test_one_against_two_distinct_items_is_left_alone():
    # The single record is trivially "all alike", but pairing it with either
    # target item would be a guess: they differ, and so would the findings.
    world = ({"notes": [note(A(0), "t0")]}, {"notes": [note(B(0), "t1"), note(B(1), "t1", body="other")]})
    assert described(run(*world)[0]) == described(without_rule(lambda: run(*world)[0]))


def test_copies_of_which_only_one_is_referenced_are_not_interchangeable():
    # B(0) has a child, B(1) has none: they sit in different places in the
    # graph, so which one base's note is matters, and the rule must not apply.
    world = (
        {"notes": [note(A(0), "t0")], "replies": []},
        {"notes": [note(B(0), "t1"), note(B(1), "t1")], "replies": [{"id": B(2), "note_id": B(0)}]},
    )
    d, _, _ = run(*world)
    assert described(d) == described(without_rule(lambda: run(*world)[0]))
    assert len(d.datasets["notes"].inserted) + len(d.datasets["notes"].deleted) == 3


def test_copies_with_a_child_each_are_matched_as_before():
    world = (
        {"notes": [note(A(0), "t0")], "replies": [{"id": A(5), "note_id": A(0)}]},
        {"notes": [note(B(0), "t1"), note(B(1), "t1")],
         "replies": [{"id": B(5), "note_id": B(0)}, {"id": B(6), "note_id": B(1)}]},
    )
    assert described(run(*world)[0]) == described(without_rule(lambda: run(*world)[0]))


def test_copies_pointing_at_different_records_are_not_interchangeable():
    parents = [{"id": B(10), "kind": "p"}, {"id": B(11), "kind": "p"}]
    world = (
        {"notes": [{**note(A(0), "t0"), "parent": A(10)}], "parents": [{"id": A(10), "kind": "p"}]},
        {"notes": [{**note(B(0), "t1"), "parent": B(10)}, {**note(B(1), "t1"), "parent": B(11)}], "parents": parents},
    )
    assert described(run(*world)[0]) == described(without_rule(lambda: run(*world)[0]))


def test_mixed_leftovers_on_both_sides_behave_as_before():
    world = (
        {"notes": [note(A(0), "t0", "a"), note(A(1), "t0", "b")]},
        {"notes": [note(B(0), "t1", "c"), note(B(1), "t1", "d"), note(B(2), "t1", "e")]},
    )
    assert described(run(*world)[0]) == described(without_rule(lambda: run(*world)[0]))


def _permuted(world, seed):
    rnd = random.Random(seed)
    out = []
    for side in world:
        shuffled = {}
        for ds, records in side.items():
            records = list(records)
            rnd.shuffle(records)
            shuffled[ds] = records
        out.append(shuffled)
    return tuple(out)


@S
@given(st.sampled_from([ONE_VS_TWO, TWO_VS_ONE, THREE_VS_TWO]), st.integers(0, 2**32))
def test_the_same_findings_whatever_order_the_records_come_in(world, seed):
    assert described(run(*_permuted(world, seed))[0]) == described(run(*world)[0])
