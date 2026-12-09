"""Identifiers and type-strict comparison.

A value is an *identifier* when it looks like a UUID, sits at a path the
manifest lists in uuid_fields (which is how identifiers that don't look like
UUIDs, such as "ord_8f3k2", are declared), has the run's adapter's identifier
shape (DatastoreAdapter.identifier_pattern; none by default), or is a value
kind a datastore observer registered as an identifier. An identifier is either:

  fixed      known to be the same in both environments (in the shared seed,
             repeated in every run of a version, or held by both sides).
             Compared exactly, like any other value.
  generated  created fresh by a run. Base value X may stand for target value Y
             only if that pairing is one-to-one everywhere it is used.

Leaf values compare type-strictly: True is not 1, 2 is not 2.0. A datastore
observer may register value kinds of its own (register_value_kind): a typed
database identifier is never the same value as the plain string it prints as,
and an identifier whose kind changes is a change even when the two map
one-to-one.

Every changed path remembers the kind of value each side held there
(ChangedPath). Calibration only excuses differences of the kind it observed
(Noise): a field measured as varying text excuses a different text, never the
field turning into an object or disappearing.

One Identity is one comparison scope: one base/target pair whose generated ids
must map one-to-one (a database comparison, one HTTP step's body, one outbound
service). See docs/design/identity-matching.md.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from engine.manifest import NormalizeConfig
from engine.normalizer import _decimal_places, _matches_any

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_ABSENT = object()
KINDS = ("inserted", "deleted", "modified")


# ------------------------------------------------------------------ value kinds


@dataclass(frozen=True)
class ValueKind:
    """A kind of value a datastore observer reads that the builtin kinds don't name.

    cls is the Python type the observer converts that database type to (often
    a subclass of int or str, so it compares and serializes like one); kind is
    its name in changed paths and calibration. tagged gives the value's form in
    a saved run, where a subclass of int or str would otherwise read exactly
    like the builtin it extends. identifier says every value of the kind is an
    identifier, wherever it sits.
    """

    cls: type
    kind: str
    tagged: Callable[[Any], Any]
    identifier: bool = False


_VALUE_KINDS: dict[type, ValueKind] = {}


def register_value_kind(value_kind: ValueKind) -> None:
    """Make kind_of, tagged_value and is_identifier know one observer type. Idempotent."""
    _VALUE_KINDS[value_kind.cls] = value_kind


def _registered(value: Any) -> ValueKind | None:
    if not _VALUE_KINDS:
        return None
    found = _VALUE_KINDS.get(type(value))
    if found is not None:
        return found
    return next((vk for cls, vk in _VALUE_KINDS.items() if isinstance(value, cls)), None)


def tagged_value(value: Any) -> Any:
    """value with every registered kind replaced by its tagged form, for a saved run.

    Anything else is returned as it is, so evidence from a datastore that
    registers nothing saves exactly as before.
    """
    if isinstance(value, dict):
        return {key: tagged_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [tagged_value(item) for item in value]
    registered = _registered(value)
    return registered.tagged(value) if registered is not None else value


def kind_of(value: Any) -> str:
    """The kind of a value: absent, null, bool, int, float, string, array or object.

    "absent" is a missing key or a missing list element. A kind a datastore
    observer registered (register_value_kind) is checked before the builtin
    ones it may extend. A value of any other type (a database driver's Decimal
    or datetime) is its type's name, so kinds stay as type-strict as the
    comparison.
    """
    if value is _ABSENT:
        return "absent"
    if value is None:
        return "null"
    registered = _registered(value)
    if registered is not None:
        return registered.kind
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


class ChangedPath(str):
    """A changed path, carrying the (base kind, target kind) pairs seen at it.

    It is the path string everywhere a path is used; kinds is read only where
    measured noise is set aside. A path reported more than once (an unordered
    list's elements) carries every pair.
    """

    kinds: frozenset[tuple[str, str]]

    def __new__(cls, path: str, kinds: Iterable[tuple[str, str]] = ()) -> "ChangedPath":
        obj = super().__new__(cls, path)
        obj.kinds = frozenset(kinds)
        return obj


def changed(path: str, b: Any, t: Any) -> ChangedPath:
    """The path where base value b and target value t differ (_ABSENT for a missing side)."""
    return ChangedPath(path, {(kind_of(b), kind_of(t))})


def kinds_at(path: str) -> frozenset[tuple[str, str]]:
    return path.kinds if isinstance(path, ChangedPath) else frozenset()


def relabel(path: str, new: str) -> ChangedPath:
    """The same change under another path (a prefix added), its kinds kept."""
    return ChangedPath(new, kinds_at(path))


def merge_paths(paths: Iterable[str]) -> list[ChangedPath]:
    """Sorted, without repeats; a repeated path carries the kinds of every occurrence."""
    merged: dict[str, set[tuple[str, str]]] = {}
    for p in paths:
        merged.setdefault(str(p), set()).update(kinds_at(p))
    return [ChangedPath(p, merged[p]) for p in sorted(merged)]


class Noise(set):
    """Paths calibration measured as unstable, with the kinds of value seen at them.

    A set of path keys (star form, or a column), so it reads as the unstable
    paths. versions holds, per version measured, the kinds that version
    showed at each path in the runs where the path differed. Calibration only
    excuses differences of the kind it observed:

      - same kind on both sides: excused when either version showed that kind;
      - different kinds: excused when one version alone was seen switching
        between them (both kinds in that version's set).

    A plain set of paths carries no kinds, so it excuses nothing.
    """

    def __init__(self, paths: Iterable[str] = (), versions: Iterable[dict[str, set[str]]] = ()) -> None:
        super().__init__(paths)
        self.versions: list[dict[str, set[str]]] = list(versions)


def combine(*measured: set[str]) -> Noise:
    """Noise of several versions together: the paths unioned, each version's kinds kept apart."""
    return Noise(set().union(*measured), [v for m in measured for v in getattr(m, "versions", [])])


def record_kinds(kinds: dict[str, set[str]], key: str, path: str) -> None:
    """Note, under key, the kinds one version showed at a path that differed between two of its runs."""
    seen = kinds.setdefault(key, set())
    for b, t in kinds_at(path):
        seen.update((b, t))


def excused(unstable: set[str], key: str, path: str) -> bool:
    """Whether calibration measured this change at key as noise of the kind it is."""
    if key not in unstable:
        return False
    pairs = kinds_at(path)
    versions: list[dict[str, set[str]]] = getattr(unstable, "versions", [])
    if not pairs or not versions:
        return False
    seen = [v.get(key, set()) for v in versions]
    for b, t in pairs:
        if b == t:
            if not any(b in s for s in seen):
                return False
        elif not any(b in s and t in s for s in seen):
            return False
    return True


class Identity:
    """What is known about identifiers in one comparison scope (one base/target pair)."""

    def __init__(self, config: NormalizeConfig, fixed: Iterable[str] = ()) -> None:
        self.config = config
        self.fixed = set(fixed)
        self.places = _decimal_places(config.numeric_tolerance)
        self.b2t: dict[str, str] = {}
        self.t2b: dict[str, str] = {}
        self.label_b: dict[str, int] = {}
        self.label_t: dict[str, int] = {}
        # Set when a match in this scope gave up its bounded search: results
        # may include false differences, and the run says so.
        self.exhausted = False
        # Unordered lists (star form) whose elements ended unpaired on both
        # sides: path -> (base count, target count). Their added and removed
        # elements may be one element seen twice, and the run says so.
        self.unpaired: dict[str, tuple[int, int]] = {}

    def is_identifier(self, path: str, value: Any) -> bool:
        registered = _registered(value)
        if registered is not None and registered.identifier:
            return True
        if not isinstance(value, str):
            return False
        if UUID_RE.match(value) or _matches_any(path, self.config.uuid_fields):
            return True
        # The run's adapter's identifier shape, if it has one (NormalizeConfig.identifier_pattern).
        pattern = self.config.identifier_pattern
        return pattern is not None and bool(pattern.match(value))

    def is_generated(self, path: str, value: Any) -> bool:
        return self.is_identifier(path, value) and value not in self.fixed

    def ignored(self, path: str) -> bool:
        return bool(path) and _matches_any(path, self.config.ignore_fields)

    def leaf(self, value: Any) -> Any:
        if isinstance(value, float) and self.places >= 0:
            return round(value, self.places)
        return value


class Overlay:
    """Tentative id bindings on top of an Identity; committed only when a pairing is accepted."""

    def __init__(self, identity: Identity) -> None:
        self.i = identity
        self.b2t: dict[str, str] = {}
        self.t2b: dict[str, str] = {}

    def copy(self) -> "Overlay":
        o = Overlay(self.i)
        o.b2t, o.t2b = dict(self.b2t), dict(self.t2b)
        return o

    def bind(self, x: str, y: str) -> bool:
        """Allow base id x to stand for target id y. False if that breaks one-to-one."""
        bx = self.b2t.get(x, self.i.b2t.get(x))
        ty = self.t2b.get(y, self.i.t2b.get(y))
        if bx is None and ty is None:
            self.b2t[x], self.t2b[y] = y, x
            return True
        return bx == y and ty == x

    def commit(self) -> None:
        for x, y in self.b2t.items():
            if x in self.i.b2t:
                continue
            self.i.b2t[x], self.i.t2b[y] = y, x
            label = len(self.i.label_b)
            self.i.label_b[x], self.i.label_t[y] = label, label


def bind_ids(ov: Overlay, b: str, t: str) -> bool:
    """Bind generated id b to t; True when that keeps one-to-one and both are the same kind of id.

    The binding is made whatever the kinds, so later references pair the same
    way; a typed database id paired with a plain string is still a change.
    """
    bound = ov.bind(b, t)
    return bound and kind_of(b) == kind_of(t)


def same_value(a: Any, b: Any) -> bool:
    """Type-strict equality: a bool is not an int, an int is not a float."""
    return type(a) is type(b) and a == b


def strictly_equal(a: Any, b: Any) -> bool:
    """Deep same_value: whether two observed values are the same, type for type.

    A bool is not an int and an int is not a float, at any depth. A dict's key
    order never matters; a list's order does. Python's == says True == 1 and
    1 == 1.0, which would hide a value whose type alone changed; every "did
    this observed value change" decision goes through here instead.
    """
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(strictly_equal(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(strictly_equal(x, y) for x, y in zip(a, b))
    return same_value(a, b)


def diff_paths(base: Any, target: Any, i: Identity, ov: Overlay | None, path: str = "") -> list[str]:
    """Paths where base and target differ. Dict key order never matters; list position does.

    ov is the cross-environment binding state; pass None when both values come
    from the same environment (then generated ids compare literally).
    """
    out: list[str] = []
    _walk(base, target, path, i, ov, out)
    return out


def _walk(b: Any, t: Any, path: str, i: Identity, ov: Overlay | None, out: list[str]) -> None:
    if isinstance(b, dict) and isinstance(t, dict):
        for key in sorted(set(b) | set(t), key=str):
            child = f"{path}.{key}" if path else str(key)
            if i.ignored(child):
                continue
            if key not in b or key not in t:
                out.append(changed(child, b.get(key, _ABSENT), t.get(key, _ABSENT)))
                continue
            _walk(b[key], t[key], child, i, ov, out)
        return
    if isinstance(b, list) and isinstance(t, list):
        for n in range(max(len(b), len(t))):
            child = f"{path}[{n}]"
            if n >= len(b) or n >= len(t):
                out.append(changed(child, b[n] if n < len(b) else _ABSENT, t[n] if n < len(t) else _ABSENT))
                continue
            _walk(b[n], t[n], child, i, ov, out)
        return
    if ov is not None:
        gb, gt = i.is_generated(path, b), i.is_generated(path, t)
        if gb and gt:
            if not bind_ids(ov, b, t):
                out.append(changed(path, b, t))
            return
        if gb or gt:
            out.append(changed(path, b, t))
            return
    if not same_value(i.leaf(b), i.leaf(t)):
        out.append(changed(path, b, t))
