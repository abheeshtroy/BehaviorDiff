"""Unit tests for the normalizer's shared helpers: field-path patterns and numeric tolerance.

Comparison itself (identifiers, ordering, type strictness) lives in
engine/identity.py, engine/matching.py and engine/bodies.py, tested under
tests/identity.
"""

from __future__ import annotations

from engine.manifest import NormalizeConfig
from engine.normalizer import _decimal_places, is_ignored_field


def _ignores(pattern: str, path: str) -> bool:
    return is_ignored_field(path, NormalizeConfig(ignore_fields=[pattern]))


# -- field patterns -------------------------------------------------------------


def test_wildcard_pattern_matches_a_nested_field() -> None:
    assert _ignores("*.created_at", "order.created_at")
    assert not _ignores("*.created_at", "order.id")


def test_wildcard_pattern_also_matches_a_top_level_field() -> None:
    assert _ignores("*.created_at", "created_at")
    assert not _ignores("*.created_at", "status")


def test_exact_pattern_does_not_affect_other_fields() -> None:
    assert _ignores("cart_id", "cart_id")
    assert not _ignores("cart_id", "order_id")


def test_exact_nested_pattern_only_matches_that_path() -> None:
    assert _ignores("user.profile.bio", "user.profile.bio")
    assert not _ignores("user.profile.bio", "other.bio")
    assert not _ignores("user.profile.bio", "user.profile.name")


def test_wildcard_pattern_matches_inside_list_items() -> None:
    assert _ignores("*.id", "items[0].id")
    assert _ignores("*.id", "items[1].id")
    assert not _ignores("*.id", "items[0].sku")


def test_no_patterns_ignore_nothing() -> None:
    assert not is_ignored_field("anything", NormalizeConfig())


# -- numeric tolerance ------------------------------------------------------------


def test_numeric_tolerance_implies_decimal_places() -> None:
    assert _decimal_places(0.001) == 3
    assert _decimal_places(0.01) == 2
    assert _decimal_places(1.0) == 0


def test_zero_tolerance_means_no_rounding() -> None:
    assert _decimal_places(0.0) == -1
