"""The real engine, end to end through the comparator, against the exact referee on random worlds.

On main before the identity-aware port this failed (the engine disagreed with
the referee). It must pass under HYPOTHESIS_PROFILE=thorough.
"""
import random

from hypothesis import HealthCheck, event, given, settings, strategies as st

from engine.comparator import compare
from engine.observers.datastore import DBDiff, DatasetDiff, compare_deltas
from referee import CFG, FIX, make_target, same_world, worlds


def engine_says_same(base, target):
    kf = {d: ["id"] for d in base}
    b = DBDiff(datasets={d: DatasetDiff(inserted=r) for d, r in base.items()}, key_fields=kf)
    t = DBDiff(datasets={d: DatasetDiff(inserted=r) for d, r in target.items()}, key_fields=kf)
    diff = compare_deltas(b, t, CFG, fixed=FIX)                     # PORT: fixed=FIX (the seeded ids)
    return compare(http_diffs=[], database_diff=diff, outbound_diff=None, normalize_config=CFG,
                   total_workflows=1, total_steps=1, duration_seconds=0,
                   database_type="postgres", fixed=FIX).findings == []  # PORT: fixed ids


@settings(suppress_health_check=list(HealthCheck), database=None)
@given(worlds(), st.integers(0, 2**32), st.booleans())
def test_engine_agrees_with_exact_referee(base, seed, mutate):
    target = make_target(base, random.Random(seed), mutate)
    truth = same_world(base, target)
    event(f"referee: {'same' if truth else 'different'}")
    assert engine_says_same(base, target) == truth
