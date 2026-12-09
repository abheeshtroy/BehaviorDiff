"""HTTP bodies: path-by-path comparison under the identity rules.

A body is compared path by path (engine/identity.py): dict key order never
matters, generated ids must map one-to-one, leaves compare type-strictly.

Lists are ordered unless shown otherwise. A list whose order varies across
identical runs while its contents do not is "unordered": its elements are
matched as a bag (the same graph-aware matcher the database side uses) instead
of by position. A list whose order is stable stays ordered, so a real
sort-order regression is still reported. When an ordered list's contents are
identical and only the order differs, the one changed path is
"<list>[order]": the order changed, never invented field changes.

Paths for elements of an unordered list use [*]: "orders[*].total". A list
the manifest names in normalize.unordered_lists (a star-form, body-relative
pattern) is always matched as a bag.

Database records are compared the same way (record_diff, used by the matcher
for items that carry Bags): a record is a document like a body, its bag lists
being the ones calibration measured for its dataset or the manifest declares in
database.unordered_lists.

Every changed path carries the kinds of value on each side (ChangedPath), and
calibration records, per version, the kinds it saw at each unstable path
(Noise): compare_step excuses only differences of a kind calibration observed.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Iterable

from engine.identity import (
    _ABSENT,
    ChangedPath,
    Identity,
    Noise,
    Overlay,
    bind_ids,
    changed,
    excused,
    kind_of,
    merge_paths,
    record_kinds,
    relabel,
    same_value,
)
from engine.manifest import NormalizeConfig
from engine.matching import Bags, Item, changed_paths, match_items, noise_candidates, star
from engine.normalizer import matches_list_pattern


def body_diff(
    b: Any,
    t: Any,
    i: Identity,
    ov: Overlay,
    unordered: set[str],
    path: str = "",
    *,
    declared: Iterable[str] | None = None,
    noise: Iterable[str] = (),
) -> list[str]:
    """Changed paths between two documents. declared: the list patterns always matched as bags;
    None means the manifest's normalize.unordered_lists (response bodies). noise: document-relative
    paths (star form) that are per-run noise; a bag's elements pair without them, and every
    path is still compared."""
    out: list[str] = []
    _walk(b, t, path, i, ov, unordered, out, declared, frozenset(noise))
    return out


def _walk(
    b: Any, t: Any, path: str, i: Identity, ov: Overlay, unordered: set[str], out: list[str],
    declared: Iterable[str] | None = None, noise: frozenset[str] = frozenset(),
) -> None:
    if isinstance(b, dict) and isinstance(t, dict):
        for key in sorted(set(b) | set(t), key=str):
            child = f"{path}.{key}" if path else str(key)
            if i.ignored(child):
                continue
            if key not in b or key not in t:
                out.append(changed(child, b.get(key, _ABSENT), t.get(key, _ABSENT)))
                continue
            _walk(b[key], t[key], child, i, ov, unordered, out, declared, noise)
        return
    if isinstance(b, list) and isinstance(t, list):
        if _unordered(path, i, unordered, declared):
            out += _bag(b, t, path, i, ov, noise)
            return
        aligned: list[str] = []
        trial = ov.copy()
        for n in range(max(len(b), len(t))):
            child = f"{path}[{n}]"
            if n >= len(b) or n >= len(t):
                aligned.append(changed(child, b[n] if n < len(b) else _ABSENT, t[n] if n < len(t) else _ABSENT))
                continue
            _walk(b[n], t[n], child, i, trial, unordered, aligned, declared, noise)
        if aligned and len(b) == len(t):
            # Same contents in a different order: say exactly that, never invent field changes.
            ov.commit()
            probe = _clone(i)
            bagged = _bag(b, t, path, probe, Overlay(probe), noise)
            i.exhausted = i.exhausted or probe.exhausted
            if not bagged:
                _adopt(i, probe)
                out.append(changed(f"{path}[order]", b, t))
                return
        ov.b2t.update(trial.b2t)
        ov.t2b.update(trial.t2b)
        out.extend(aligned)
        return
    gb, gt = i.is_generated(path, b), i.is_generated(path, t)
    if gb and gt:
        if not bind_ids(ov, b, t):
            out.append(changed(path, b, t))
        return
    if gb or gt or not same_value(i.leaf(b), i.leaf(t)):
        out.append(changed(path, b, t))


def _unordered(path: str, i: Identity, unordered: set[str], declared: Iterable[str] | None = None) -> bool:
    """A list is matched as a bag when calibration measured it unordered or the manifest declares it."""
    form = star(path)
    return form in unordered or matches_list_pattern(form, i.config.unordered_lists if declared is None else declared)


def _clone(i: Identity) -> Identity:
    c = Identity(i.config, i.fixed)
    c.b2t, c.t2b, c.label_b, c.label_t = dict(i.b2t), dict(i.t2b), dict(i.label_b), dict(i.label_t)
    return c


def _adopt(i: Identity, probe: Identity) -> None:
    i.b2t, i.t2b, i.label_b, i.label_t = probe.b2t, probe.t2b, probe.label_b, probe.label_t


def element_items(elements: list[dict[str, Any]], noise: Iterable[str] = ()) -> list[Item]:
    """The list-element adapter: each element of a bag-matched list is one item.

    Elements carry no fixed key and all sit in one group; each is compared as
    a whole, with paths relative to the element. noise: element-relative
    paths that are per-run noise, left out of what elements pair on.
    """
    part_noise = {"record": frozenset(noise)} if noise else {}
    return [Item(group="[*]", parts=[("record", e)], compared=["record"], payload=e, noise=part_noise) for e in elements]


def element_noise(noise: Iterable[str], path: str) -> frozenset[str]:
    """The document-relative noise paths under a list's elements, relative to the element."""
    prefix = star(f"{path}[*]") + "."
    return frozenset(star(p)[len(prefix):] for p in noise if star(p).startswith(prefix))


def _bag(b: list, t: list, path: str, i: Identity, ov: Overlay, noise: frozenset[str] = frozenset()) -> list[str]:
    elem = f"{path}[*]"
    if all(isinstance(x, dict) for x in b + t):
        ov.commit()  # the matcher works on committed bindings
        inner = element_noise(noise, path)
        m = match_items(element_items(b, inner), element_items(t, inner), i)
        i.exhausted = i.exhausted or m.exhausted
        if m.unpaired:
            i.unpaired[f"{star(elem)}"] = (len(m.left_b), len(m.left_t))
        out = [relabel(p, f"{elem}.{p}") for x, y in m.pairs for p in changed_paths(x, y, i)]
        out += [changed(elem, x.payload, _ABSENT) for x in m.left_b]
        out += [changed(elem, _ABSENT, y.payload) for y in m.left_t]
        return merge_paths(out)
    # Scalars: plain values as a multiset; generated ids by count, bound ones must map inside the list.
    def plain(xs: list) -> Counter:
        return Counter((type(i.leaf(x)).__name__, repr(i.leaf(x))) for x in xs if not i.is_generated(elem, x))

    gen_b = [x for x in b if i.is_generated(elem, x)]
    gen_t = [x for x in t if i.is_generated(elem, x)]
    if plain(b) != plain(t) or Counter(map(kind_of, gen_b)) != Counter(map(kind_of, gen_t)):
        return [_unmatched_scalars(b, t, elem, i)]
    free_t = set(gen_t)
    for x in sorted(gen_b):
        y = ov.b2t.get(x, i.b2t.get(x))
        if y is None:
            continue
        if y not in free_t:
            return [changed(elem, x, y)]
        free_t.discard(y)
    for x, y in zip(sorted(v for v in gen_b if ov.b2t.get(v, i.b2t.get(v)) is None), sorted(free_t)):
        if not bind_ids(ov, x, y):
            return [changed(elem, x, y)]
    return []


def _unmatched_scalars(b: list, t: list, elem: str, i: Identity) -> ChangedPath:
    """A scalar list's elements that found no partner: (kind, absent) for base's, (absent, kind) for target's."""
    def key(x: Any) -> tuple[str, str]:
        return ("id", kind_of(x)) if i.is_generated(elem, x) else (type(i.leaf(x)).__name__, repr(i.leaf(x)))

    only_b = Counter(map(key, b)) - Counter(map(key, t))
    only_t = Counter(map(key, t)) - Counter(map(key, b))
    return ChangedPath(elem, {(kind_of(x), "absent") for x in b if key(x) in only_b}
                       | {("absent", kind_of(x)) for x in t if key(x) in only_t})


def record_diff(
    b: Any, t: Any, i: Identity, ov: Overlay, bags: Bags, noise: Iterable[str] = (),
    *, unpaired: dict[str, tuple[int, int]] | None = None,
) -> list[str]:
    """A database record pair's changed paths, compared as bodies are, under a tentative overlay.

    body_diff commits id bindings as it settles lists; the matcher calls this
    while trying candidate pairs, so it runs on a copy of the identity seeded
    with ov, and hands any binding it made back to ov alone. Nothing reaches
    i until the matcher commits ov.

    For the same reason the copy's unpaired bag lists never reach i: a
    candidate pair the matcher tries and drops must not raise a notice. The
    caller reporting a pair it settled passes unpaired to collect them
    (record-relative list path -> base, target counts).
    """
    probe = _clone(i)
    probe.b2t.update(ov.b2t)
    probe.t2b.update(ov.t2b)
    top = Overlay(probe)
    out = body_diff(b, t, probe, top, set(bags.measured), declared=bags.declared, noise=noise)
    top.commit()
    for x, y in probe.b2t.items():
        if x not in i.b2t and x not in ov.b2t:
            ov.b2t[x], ov.t2b[y] = y, x
    i.exhausted = i.exhausted or probe.exhausted
    if unpaired is not None:
        unpaired.update(probe.unpaired)
    return out


class _Literal(Identity):
    """An identity where nothing is generated: both values come from one environment."""

    def is_generated(self, path: str, value: Any) -> bool:
        return False


def literal_record_diff(b: Any, t: Any, config: NormalizeConfig, bags: Bags) -> list[str]:
    """Changed paths between two states of one record in the same environment, bag lists as bags.

    Identifiers compare literally (as diff_paths does with no overlay).
    """
    i = _Literal(config)
    return body_diff(b, t, i, Overlay(i), set(bags.measured), declared=bags.declared)


def leaf_paths(value: Any, bags: Bags, path: str = "") -> list[tuple[str, Any]]:
    """Every leaf of a record with its path: bag elements as "[*]", ordered elements by index.

    An empty list or object is a leaf of its own.
    """
    if isinstance(value, dict) and (value or not path):
        return [p for k, c in value.items() for p in leaf_paths(c, bags, f"{path}.{k}" if path else str(k))]
    if isinstance(value, list) and value:
        bag = bags.is_bag(path)
        return [p for n, c in enumerate(value) for p in leaf_paths(c, bags, f"{path}[*]" if bag else f"{path}[{n}]")]
    return [(path, value)]


def detect_unordered(
    b: Any, t: Any, config: NormalizeConfig, fixed: Iterable[str], unordered: set[str],
    flags: dict[str, bool], *, declared: Iterable[str] | None = None,
) -> None:
    """Add to unordered every list in b and t whose order differs while its contents do not.

    b and t are two observations of the same document (a body, a record)
    from identical runs of one version.
    """
    _detect(b, t, "", config, fixed, unordered, flags, declared)


def calibrate(
    runs: list[Any], config: NormalizeConfig, fixed: Iterable[str] = (), *, flags: dict[str, bool] | None = None,
    unpaired: set[str] | None = None,
) -> tuple[Noise, set[str]]:
    """(unstable paths, unordered list paths) for one HTTP step, from repeated runs of one version.

    The unstable paths (star form) are a Noise carrying the kinds this
    version showed at each of them, in the runs where they differed.
    flags["exhausted"] is set when a match gave up its bounded search.
    """
    flags = {} if flags is None else flags
    unordered: set[str] = set()
    for later in runs[1:]:
        _detect(runs[0], later, "", config, fixed, unordered, flags)
    # The pairing pre-pass: a bag's elements pair without the paths whose
    # values are not the same from run to run (matching.noise_candidates).
    candidates = noise_candidates([[run] for run in runs], Identity(config, fixed))
    kinds: dict[str, set[str]] = {}
    for later in runs[1:]:
        i = Identity(config, fixed)
        for p in body_diff(runs[0], later, i, Overlay(i), unordered, noise=candidates):
            record_kinds(kinds, star(p), p)
        flags["exhausted"] = flags.get("exhausted", False) or i.exhausted
        if unpaired is not None:
            unpaired.update(i.unpaired)
    return Noise(kinds, [kinds]), unordered


def _detect(
    b: Any, t: Any, path: str, config: NormalizeConfig, fixed: Iterable[str], unordered: set[str],
    flags: dict[str, bool], declared: Iterable[str] | None = None,
) -> None:
    if isinstance(b, dict) and isinstance(t, dict):
        for key in set(b) & set(t):
            _detect(b[key], t[key], f"{path}.{key}" if path else str(key), config, fixed, unordered, flags, declared)
    elif isinstance(b, list) and isinstance(t, list):
        if star(path) not in unordered:
            i1, i2 = Identity(config, fixed), Identity(config, fixed)
            aligned = body_diff(b, t, i1, Overlay(i1), unordered, path, declared=declared)
            bagged = body_diff(b, t, i2, Overlay(i2), unordered | {star(path)}, path, declared=declared)
            flags["exhausted"] = flags.get("exhausted", False) or i1.exhausted or i2.exhausted
            if aligned and not bagged:
                unordered.add(star(path))
        if len(b) == len(t):
            for n, (x, y) in enumerate(zip(b, t)):
                _detect(x, y, f"{path}[{n}]", config, fixed, unordered, flags, declared)


def compare_step(
    b: Any,
    t: Any,
    config: NormalizeConfig,
    fixed: Iterable[str] = (),
    unstable: set[str] = frozenset(),
    unordered: set[str] = frozenset(),
) -> list[str]:
    """Changed paths that are not measured noise. Empty means no finding.

    unstable is calibrate's Noise (base and target merged with Noise(paths,
    versions)); a change is set aside only if it is of a kind calibration
    observed at its path. A bag's elements pair without its unstable paths.
    """
    i = Identity(config, fixed)
    found = body_diff(b, t, i, Overlay(i), set(unordered), noise=unstable)
    return [p for p in found if not excused(unstable, star(p), p)]
