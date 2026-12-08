"""Normalizer: the manifest's rules for what does not count as a difference.

Shared helpers the comparison applies everywhere: field-path patterns
(ignore_fields, uuid_fields, unordered_lists) and the rounding implied by
numeric_tolerance. Identifiers, ordering and type strictness are handled by
the identity-aware comparison (engine/identity.py, engine/matching.py,
engine/bodies.py); see docs/design/identity-matching.md.

Field paths are dot-joined key names (list indices appended as "[N]"), with
no leading separator: a top-level key "id" has path "id"; a nested key has
path "user.id". A pattern like "*.created_at" matches both the exact nested
form (`fnmatch` lets "*" absorb "user.") and the common depth-0 shorthand
(matched against the trailing path segment), so config authors don't need
to know how deep a field sits before deciding to ignore it.
"""

from __future__ import annotations

import fnmatch
import math
from typing import Iterable

from engine.manifest import NormalizeConfig


def _matches_any(path: str, patterns: list[str]) -> bool:
    if not patterns:
        return False
    last_segment = path.rsplit(".", 1)[-1]
    for pattern in patterns:
        if fnmatch.fnmatch(path, pattern):
            return True
        if pattern.startswith("*.") and fnmatch.fnmatch(last_segment, pattern[2:]):
            return True
    return False


def matches_list_pattern(form: str, patterns: Iterable[str]) -> bool:
    """Whether a list path in star form ("data.items[*].tags") matches a declared list pattern.

    The patterns are star form too, so their "[*]" is the literal index
    marker, not an fnmatch character class; "*" elsewhere still matches
    anything, as in the other field patterns.
    """
    patterns = list(patterns)
    if not form or not patterns:
        return False
    return form in patterns or _matches_any(form, [p.replace("[", "[[]") for p in patterns])


def is_ignored_field(path: str, config: NormalizeConfig) -> bool:
    """True when a field path is covered by the config's ignore_fields patterns.

    For callers comparing values outside the identity-aware diff — response
    headers, say — so that one manifest's ignore rules mean the same thing
    everywhere.
    """
    return _matches_any(path, config.ignore_fields)


def _decimal_places(tolerance: float) -> int:
    """Number of decimal places implied by a numeric_tolerance value, e.g. 0.001 -> 3.

    Returns -1 (meaning "don't round") when tolerance is 0, the manifest default.
    """
    if tolerance <= 0:
        return -1
    return max(0, -math.floor(math.log10(tolerance)))
