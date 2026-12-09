"""One graph-aware matcher for every surface.

An *item* is anything that must be paired between base and target without
trusting order or generated ids: a database delta record, an outbound call, an
element of an unordered response list. Each surface has a small adapter that
lives with the surface (engine/observers/datastore.py, engine/observers/proxy.py,
engine/bodies.py) and describes its items:

    group      items pair only within their group (dataset + kind, endpoint)
    parts      named values, each compared with paths relative to that part,
               so manifest rules written for a row or a body still apply
    compared   which parts' differences are reported
    keyvals    a fixed key, where the surface has one (primary keys)
    key_paths  the edges that are the item's own key (everything else is a
               reference to some other item)
    bags       for database records: which lists inside the parts are bags
               (Bags). Set, its parts compare the way a response body does
               (engine/bodies.py): bag lists match element by element whatever
               their order, and an ordered list whose contents only moved is
               one "<list>[order]" change. Unset, lists compare by position.

Matching (one algorithm for all surfaces):
  1. Fixed keys anchor items that are certainly the same item.
  2. Colour refinement (1-dimensional Weisfeiler-Leman): every item gets a
     fingerprint of its whole neighbourhood, computed for both sides together.
  3. Exact phase: the item graph splits into connected components. Components
     pair only when an explicit one-to-one mapping is built AND verified item by
     item. Paired components produce nothing.
  4. Localising phase, only for components that genuinely differ: fingerprints
     from finest to coarsest (items described by their own content first,
     items that point at them after), then keys references already identified,
     then the leftovers of a group: one on each side, or interchangeable copies
     on the side that has more (_interchangeable), paired with the other
     side's leftovers in a fixed order.

Every phase is load-bearing: tests/identity/test_matching_hard.py removes each
in turn and shows a specific case going wrong.

Guarantees:
  - Nothing reported  =>  a verified one-to-one id mapping makes every item
    identical (no misses, by construction).
  - Identical behaviour => nothing reported, whenever matching completes; the
    bounded search can give up only on huge symmetric non-tree structures, and
    then says so (`exhausted`), so the run can tell the user.

See docs/design/identity-matching.md.
"""

from __future__ import annotations

import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

import structlog

from engine.identity import _ABSENT, Identity, Overlay, diff_paths, relabel
from engine.manifest import NormalizeConfig
from engine.normalizer import matches_list_pattern

log = structlog.get_logger(__name__)
SEARCH_BUDGET = 50_000          # candidate checks per component pair before giving up
SEARCH_MAX_COMPONENT = 400      # items; larger components rely on the greedy pass only


@dataclass(frozen=True)
class Bags:
    """Which lists inside an item's parts are bags: matched as a multiset, never by position.

    Paths are relative to each part, in star form ("meta.tags",
    "lines[*].codes"). measured holds lists calibration saw reorder while
    their contents held; declared holds the manifest's patterns.
    """

    measured: frozenset[str] = frozenset()
    declared: tuple[str, ...] = ()

    def is_bag(self, path: str) -> bool:
        form = star(path)
        return form in self.measured or matches_list_pattern(form, self.declared)


@dataclass
class Item:
    group: str
    parts: list[tuple[str, Any]]
    compared: list[str]
    keyvals: list[tuple[str, Any]] = field(default_factory=list)
    key_paths: frozenset[str] = frozenset()
    payload: Any = None
    bags: Bags | None = None
    # Per part name, paths (relative to the part; star form or exact) that are
    # per-run noise: calibration's candidates while it measures, the measured
    # unstable paths while comparing. Left out of what items pair on, never
    # out of what a pair reports.
    noise: dict[str, frozenset[str]] = field(default_factory=dict)


@dataclass
class Match:
    pairs: list[tuple[Item, Item]]
    left_b: list[Item]           # Items only base produced
    left_t: list[Item]           # Items only target produced
    structurally_different: bool
    exhausted: bool              # the search gave up somewhere: results may include false differences

    @property
    def unpaired(self) -> dict[str, tuple[int, int]]:
        """Groups that ended with unpaired items on both sides: group -> (base count, target count).

        Their added and removed items may be one item seen twice, which the
        matcher could not tell.
        """
        b = Counter(item.group for item in self.left_b)
        t = Counter(item.group for item in self.left_t)
        return {group: (b[group], t[group]) for group in sorted(set(b) & set(t))}


class Rec:
    __slots__ = ("side", "n", "item", "label", "edges", "gen_key", "refs")


def star(path: str) -> str:
    """A path with every list index replaced by [*]: "items[3].price" -> "items[*].price"."""
    return re.sub(r"\[\d+\]", "[*]", path)


# ------------------------------------------------------------------ comparison of parts

def has_list(value: Any) -> bool:
    if isinstance(value, list):
        return True
    return isinstance(value, dict) and any(has_list(v) for v in value.values())


def part_diff(
    va: Any, vb: Any, i: Identity, ov: Overlay, bags: Bags | None, noise: frozenset[str] = frozenset(),
    unpaired: dict[str, tuple[int, int]] | None = None,
) -> list[str]:
    """Paths where two values of a part differ: by position, or as bodies are compared when bags is set.

    Without a list in either value the two ways agree, so the plain walk is used.
    noise only steers how the elements of bag lists inside the part pair up.
    unpaired, when given, collects the bag lists (part-relative, star form)
    whose elements ended unpaired on both sides: list -> (base, target) counts.
    """
    if bags is None or not (has_list(va) or has_list(vb)):
        return diff_paths(va, vb, i, ov)
    from engine.bodies import record_diff  # bodies builds on this module

    return record_diff(va, vb, i, ov, bags, noise, unpaired=unpaired)


def parts_diff(
    a: list[tuple[str, Any]], b: list[tuple[str, Any]], i: Identity, ov: Overlay, bags: Bags | None = None,
    noise: dict[str, frozenset[str]] | None = None,
) -> list[str]:
    out: list[str] = []
    for (name, va), (_, vb) in zip(a, b):
        out += [f"{name}:{p}" if p else name
                for p in part_diff(va, vb, i, ov, bags, (noise or {}).get(name, frozenset()))]
    return out


def noisy(path: str, noise: frozenset[str]) -> bool:
    """Whether a path (relative to its part) is one of the noise paths, as written or in star form."""
    return bool(noise) and bool(path) and (path in noise or star(path) in noise)


def pairing_diff(b: Item, t: Item, i: Identity, ov: Overlay) -> list[str]:
    """What keeps two items from pairing: every differing path except their group's noise paths.

    Ids are still bound across every path, noise included, so a pair holds one
    consistent id mapping. What the pair then reports is changed_paths, which
    leaves nothing out.
    """
    found = parts_diff(b.parts, t.parts, i, ov, b.bags, b.noise)
    if not b.noise:
        return found
    out = []
    for p in found:
        name, _, rest = p.partition(":")
        if not noisy(rest, b.noise.get(name, frozenset())):
            out.append(p)
    return out


def changed_paths(
    b: Item, t: Item, i: Identity, unpaired: dict[str, tuple[int, int]] | None = None
) -> list[str]:
    """What differs in the reported parts, under the bindings committed so far.

    unpaired, when given, collects the bag lists inside the reported parts
    whose elements ended unpaired on both sides (see part_diff); with one
    reported part, as records have, the paths are relative to it.
    """
    out: list[str] = []
    parts_b, parts_t = dict(b.parts), dict(t.parts)
    single = len(b.compared) == 1
    for name in b.compared:
        for p in part_diff(parts_b[name], parts_t[name], i, Overlay(i), b.bags, b.noise.get(name, frozenset()),
                           unpaired=unpaired):
            out.append(p if single else relabel(p, name if not p else f"{name}{p}" if p.startswith("[") else f"{name}.{p}"))
    return out


def _labelize(
    value: Any, i: Identity, path: str, edges: list[tuple[str, str]], bags: Bags | None = None,
    noise: frozenset[str] = frozenset(),
) -> Any:
    if noise and noisy(path, noise):
        # Noise says nothing about which item this is: left out of the label,
        # but the ids under it still tie the item into the graph.
        _labelize(value, i, path, edges, bags)
        return ("n",)
    if isinstance(value, dict):
        items = []
        for key in sorted(value, key=str):
            child = f"{path}.{key}" if path else str(key)
            if i.ignored(child):
                continue
            label = _labelize(value[key], i, child, edges, bags, noise)
            if label != ("n",):  # a noisy field present or absent: the same item either way
                items.append((str(key), label))
        return ("d", tuple(items))
    if isinstance(value, list):
        if bags is not None and bags.is_bag(path):
            # A bag's fingerprint and its edges ignore element order.
            return ("b", tuple(sorted((_labelize(c, i, f"{path}[*]", edges, bags, noise) for c in value), key=repr)))
        return ("l", tuple(_labelize(c, i, f"{path}[{n}]", edges, bags, noise) for n, c in enumerate(value)))
    if i.is_generated(path, value):
        edges.append((path, value))
        return ("g",)
    leaf = i.leaf(value)
    return ("v", type(leaf).__name__, repr(leaf))


def _fixed_key(r: Rec, i: Identity) -> tuple:
    return (r.item.group, tuple((f, type(v).__name__, repr(i.leaf(v))) for f, v in r.item.keyvals))


def _build(items: list[Item], side: str, i: Identity) -> tuple[list[Rec], dict[str, list[tuple[str, int]]]]:
    recs: list[Rec] = []
    ids: dict[str, list[tuple[str, int]]] = {}
    for item in items:
        r = Rec()
        r.side, r.n, r.item = side, len(recs), item
        labels, edges = [], []
        for name, value in item.parts:
            part_edges: list[tuple[str, str]] = []
            labels.append((name, _labelize(value, i, "", part_edges, item.bags, item.noise.get(name, frozenset()))))
            edges += [(f"{name}:{p}", g) for p, g in part_edges]
        r.label, r.edges = (item.group, tuple(labels)), edges
        r.gen_key = not item.keyvals or any(v is _ABSENT or i.is_generated(f, v) for f, v in item.keyvals)
        r.refs = sum(1 for ep, _ in edges if ep not in item.key_paths)
        recs.append(r)
        for ep, g in edges:
            ids.setdefault(g, []).append((ep, r.n))
    # A fixed key that repeats on one side identifies nothing: match those by content instead.
    seen = Counter(_fixed_key(r, i) for r in recs if not r.gen_key)
    for r in recs:
        if not r.gen_key and seen[_fixed_key(r, i)] > 1:
            r.gen_key = True
    return recs, ids


# ------------------------------------------------------------------ colour refinement

def _refine(gb: tuple, gt: tuple, anchor: dict) -> tuple[dict, dict, list[dict]]:
    intern: dict = {}
    tag: Callable[[Any], int] = lambda sig: intern.setdefault(sig, len(intern))
    rc: dict = {}
    ic: dict = {}
    for side, (recs, ids) in (("b", gb), ("t", gt)):
        for r in recs:
            rc[(side, r.n)] = tag(("R", r.label, anchor.get((side, r.n))))
        for g in ids:
            ic[(side, g)] = tag(("I",))
    history = [dict(rc)]
    count = len(set(rc.values())) + len(set(ic.values()))
    while True:
        nic, nrc = {}, {}
        for side, (recs, ids) in (("b", gb), ("t", gt)):
            for g, incoming in ids.items():
                nic[(side, g)] = tag(("I", ic[(side, g)], tuple(sorted((ep, rc[(side, n)]) for ep, n in incoming))))
        for side, (recs, ids) in (("b", gb), ("t", gt)):
            for r in recs:
                nrc[(side, r.n)] = tag(("R", rc[(side, r.n)], tuple(sorted((ep, nic[(side, g)]) for ep, g in r.edges))))
        new_count = len(set(nrc.values())) + len(set(nic.values()))
        rc, ic = nrc, nic
        history.append(dict(rc))
        if new_count == count:
            return rc, ic, history
        count = new_count


def _components(recs: list[Rec], ids: dict[str, list[tuple[str, int]]]) -> list[list[int]]:
    parent = list(range(len(recs)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for incoming in ids.values():
        first = find(incoming[0][1])
        for _, n in incoming[1:]:
            parent[find(n)] = first
    groups: dict[int, list[int]] = {}
    for r in recs:
        groups.setdefault(find(r.n), []).append(r.n)
    return sorted(groups.values())


# ------------------------------------------------------------------ exact phase

def _map_component(
    cb: list[int], ct: list[int], rb: list[Rec], rt: list[Rec], rc: dict, i: Identity, flags: dict[str, bool]
) -> tuple[list[tuple[int, int]], Overlay] | None:
    """A verified one-to-one mapping between two components, or None."""
    cls_b: dict[int, list[int]] = {}
    cls_t: dict[int, list[int]] = {}
    for n in cb:
        cls_b.setdefault(rc[("b", n)], []).append(n)
    for n in ct:
        cls_t.setdefault(rc[("t", n)], []).append(n)
    if {c: len(v) for c, v in cls_b.items()} != {c: len(v) for c, v in cls_t.items()}:
        return None
    order = sorted(cls_b, key=lambda c: (len(cls_b[c]), c))

    # Greedy, smallest classes first: enough for forests and almost all real data.
    ov, pairs, ok = Overlay(i), [], True
    for c in order:
        free = list(cls_t[c])
        for bn in cls_b[c]:
            for k, tn in enumerate(free):
                trial = ov.copy()
                if not pairing_diff(rb[bn].item, rt[tn].item, i, trial):
                    ov = trial
                    pairs.append((bn, tn))
                    free.pop(k)
                    break
            else:
                ok = False
                break
        if not ok:
            break
    if ok:
        return pairs, ov
    if len(cb) > SEARCH_MAX_COMPONENT:
        flags["exhausted"] = True
        log.warning("component too large for exhaustive matching", items=len(cb))
        return None

    # Rare (symmetric, non-tree structures): bounded backtracking over the same classes.
    budget = [SEARCH_BUDGET]
    slots = [(c, bn) for c in order for bn in cls_b[c]]
    sys.setrecursionlimit(max(sys.getrecursionlimit(), 4 * len(slots) + 1000))

    def solve(
        k: int, used: frozenset[int], ov: Overlay, acc: list[tuple[int, int]]
    ) -> tuple[list[tuple[int, int]], Overlay] | None:
        if k == len(slots):
            return acc, ov
        c, bn = slots[k]
        for tn in cls_t[c]:
            if tn in used:
                continue
            budget[0] -= 1
            if budget[0] < 0:
                return None
            trial = ov.copy()
            if not pairing_diff(rb[bn].item, rt[tn].item, i, trial):
                found = solve(k + 1, used | {tn}, trial, acc + [(bn, tn)])
                if found:
                    return found
        return None

    found = solve(0, frozenset(), Overlay(i), [])
    if found is None and budget[0] < 0:
        flags["exhausted"] = True
        log.warning("matching search budget exhausted", items=len(cb))
    return found


# ------------------------------------------------------------------ the matcher

def match_items(items_b: list[Item], items_t: list[Item], i: Identity) -> Match:
    rb, ib = _build(items_b, "b", i)
    rt, it = _build(items_t, "t", i)
    flags = {"exhausted": False}

    # 1. Fixed keys anchor items that are certainly the same item.
    anchor: dict = {}
    pairs: list[tuple[int, int]] = []
    by_key = {_fixed_key(r, i): r.n for r in rt if not r.gen_key}
    for r in rb:
        if not r.gen_key and _fixed_key(r, i) in by_key:
            tn = by_key.pop(_fixed_key(r, i))
            anchor[("b", r.n)] = anchor[("t", tn)] = len(pairs)
            pairs.append((r.n, tn))
    anchored = set(pairs)

    # 2. Fingerprints of each item's whole neighbourhood, both sides together.
    rc, ic, history = _refine((rb, ib), (rt, it), anchor)

    def side_counts(colours: dict, side: str) -> Counter:
        return Counter(v for k, v in colours.items() if k[0] == side)

    different = side_counts(rc, "b") != side_counts(rc, "t") or side_counts(ic, "b") != side_counts(ic, "t")

    # 3. Exact phase: pair components with a verified mapping.
    def sig(side: str, comp: list[int]) -> tuple[int, ...]:
        return tuple(sorted(rc[(side, n)] for n in comp))

    groups: dict = {}
    for comp in _components(rb, ib):
        groups.setdefault(sig("b", comp), ([], []))[0].append(comp)
    for comp in _components(rt, it):
        groups.setdefault(sig("t", comp), ([], []))[1].append(comp)
    exact: list[tuple[int, int]] = []
    left_b: set[int] = set()
    left_t: set[int] = set()
    for key in sorted(groups):
        comps_b, comps_t = groups[key]
        comps_t = list(comps_t)
        for cb in comps_b:
            for k, ct in enumerate(comps_t):
                found = _map_component(cb, ct, rb, rt, rc, i, flags)
                if found:
                    found[1].commit()
                    exact += found[0]
                    comps_t.pop(k)
                    break
            else:
                left_b.update(cb)
        for ct in comps_t:
            left_t.update(ct)

    # 4. Localise genuine differences.
    located = _localise(left_b, left_t, rb, rt, history, anchored, i)

    paired = {bn: tn for bn, tn in exact} | {bn: tn for bn, tn in located}
    return Match(
        pairs=[(rb[bn].item, rt[tn].item) for bn, tn in sorted(paired.items())],
        left_b=[rb[n].item for n in sorted(left_b)],
        left_t=[rt[n].item for n in sorted(left_t)],
        structurally_different=different,
        exhausted=flags["exhausted"],
    )


def _localise(
    left_b: set[int],
    left_t: set[int],
    rb: list[Rec],
    rt: list[Rec],
    history: list[dict],
    anchored: set[tuple[int, int]],
    i: Identity,
) -> list[tuple[int, int]]:
    pairs: list[tuple[int, int]] = []

    def take(bn: int, tn: int) -> None:
        ov = Overlay(i)
        pairing_diff(rb[bn].item, rt[tn].item, i, ov)
        ov.commit()  # bind what is consistent; inconsistencies stay visible as changed paths
        pairs.append((bn, tn))
        left_b.discard(bn)
        left_t.discard(tn)

    # Items anchored by a fixed key are the same item even when their content differs.
    for bn, tn in sorted(anchored):
        if bn in left_b and tn in left_t:
            take(bn, tn)

    progress = True
    while progress:
        progress = False
        # Fingerprints, finest neighbourhood first. Equal fingerprint implies equal own content.
        for colours in reversed(history):
            buckets: dict = {}
            for bn in sorted(left_b):
                buckets.setdefault(colours[("b", bn)], ([], []))[0].append(bn)
            for tn in sorted(left_t):
                buckets.setdefault(colours[("t", tn)], ([], []))[1].append(tn)

            # Items described by their own content before the items that point at them,
            # so a changed reference reads as a changed reference, not as changed parents.
            def by_refs(colour: int) -> tuple[int, int]:
                bs, ts = buckets[colour]
                first = rb[bs[0]] if bs else rt[ts[0]]
                return (first.refs, colour)

            for colour in sorted(buckets, key=by_refs):
                bs, ts = buckets[colour]
                for bn in bs:
                    for tn in ts:
                        if tn not in left_t:
                            continue
                        trial = Overlay(i)
                        if not pairing_diff(rb[bn].item, rt[tn].item, i, trial):
                            trial.commit()
                            pairs.append((bn, tn))
                            left_b.discard(bn)
                            left_t.discard(tn)
                            progress = True
                            break
        # Keys that references have already identified: base key X is bound to target key Y.
        by_key: dict = {}
        for tn in sorted(left_t):
            r = rt[tn]
            if r.item.keyvals and r.gen_key and all(v is not _ABSENT for _, v in r.item.keyvals):
                by_key[(r.item.group, tuple(repr(v) for _, v in r.item.keyvals))] = tn
        for bn in sorted(left_b):
            r = rb[bn]
            if not r.item.keyvals or not r.gen_key or any(v is _ABSENT for _, v in r.item.keyvals):
                continue
            mapped = tuple(repr(i.b2t.get(v, v)) for _, v in r.item.keyvals)
            tn = by_key.get((r.item.group, mapped))
            if tn is not None and tn in left_t:
                take(bn, tn)
                progress = True
        # Unexplained generated-key items left in a group: one on each side is the same item, changed.
        per_group: dict = {}
        for bn in left_b:
            if rb[bn].gen_key:
                per_group.setdefault(rb[bn].item.group, ([], []))[0].append(bn)
        for tn in left_t:
            if rt[tn].gen_key:
                per_group.setdefault(rt[tn].item.group, ([], []))[1].append(tn)
        for group in sorted(per_group):
            bs, ts = per_group[group]
            if len(bs) == 1 and len(ts) == 1:
                take(bs[0], ts[0])
                progress = True
                continue
            if not bs or not ts:
                continue
            # Several leftovers: pair them only when the side that keeps some
            # unpaired is copies of one item, so that every assignment reports
            # the same thing and nothing is guessed. Both sides go in a fixed
            # order (_stable_order), whatever order the items came in.
            final = history[-1]
            if not (
                (len(bs) >= len(ts) and _interchangeable(bs, rb, final, "b"))
                or (len(ts) >= len(bs) and _interchangeable(ts, rt, final, "t"))
            ):
                continue
            for bn, tn in zip(_stable_order(bs, rb), _stable_order(ts, rt)):
                take(bn, tn)
            progress = True
    return pairs


def _own_references(r: Rec) -> list[tuple[str, str]]:
    """The generated ids r holds outside its own key: what it points at."""
    return sorted((ep, g) for ep, g in r.edges if ep not in r.item.key_paths)


def _interchangeable(ns: list[int], recs: list[Rec], colours: dict, side: str) -> bool:
    """True when the records ns, all on one side, are copies of one item in every way the matcher can see.

    The same content (labels abstract generated ids and leave out ignored
    paths); the same refinement colour, so the same place in the graph: a
    copy that another record points at and one that nothing points at get
    different colours; and the very same ids referenced, not merely ids
    that look alike: two copies under two different parents are not copies.
    Then they differ only in the generated ids that are their own keys.
    """
    first = recs[ns[0]]
    for n in ns:
        r = recs[n]
        if colours[(side, n)] != colours[(side, first.n)] or r.label != first.label:
            return False
        if _own_references(r) != _own_references(first):
            return False
    return True


def _stable_order(ns: list[int], recs: list[Rec]) -> list[int]:
    """ns ordered by content, then by full value: the same order whatever order the items came in."""
    return sorted(ns, key=lambda n: (repr(recs[n].label), repr(recs[n].item.parts)))


# ------------------------------------------------------------------ calibration's noise candidates

def noise_candidates(runs: list[list[Any]], i: Identity) -> frozenset[str]:
    """Paths (star form) whose values are not the same multiset in every run: per-run noise, perhaps.

    runs holds, per identical run of one version, the values of one group's
    items (records of a dataset, calls to an endpoint, a list's elements).
    For each leaf path, the values it holds across the run's items are
    counted, type for type; a path whose counts differ between two runs is a
    candidate. Identifiers are left to the identity rules: a fresh id per run
    is expected, and binding decides what it means. Ignored paths are left out.

    Calibration pairs a group's items on everything but its candidates, then
    measures what actually differs between the pairs, so a candidate becomes
    noise only if it really differed. When values merely trade places between
    items from run to run, the counts stay equal, nothing is a candidate, and
    pairing is as it always was.
    """
    per_run: list[dict[str, Counter]] = []
    for values in runs:
        counts: dict[str, Counter] = {}
        for value in values:
            _count_leaves(value, "", i, counts)
        per_run.append(counts)
    if len(per_run) < 2:
        return frozenset()
    paths = set().union(*per_run)
    empty: Counter = Counter()
    return frozenset(
        p for p in paths if any(run.get(p, empty) != per_run[0].get(p, empty) for run in per_run[1:])
    )


def _count_leaves(value: Any, path: str, i: Identity, counts: dict[str, Counter]) -> None:
    if isinstance(value, dict) and value:
        for key, child in value.items():
            child_path = f"{path}.{key}" if path else str(key)
            if not i.ignored(child_path):
                _count_leaves(child, child_path, i, counts)
        return
    if isinstance(value, list) and value:
        for child in value:
            _count_leaves(child, f"{path}[*]", i, counts)
        return
    if not path or i.is_identifier(path, value):
        return
    leaf = i.leaf(value)
    counts.setdefault(path, Counter())[(type(leaf).__name__, repr(leaf))] += 1


def part_noise(paths: Iterable[str], parts: Iterable[str]) -> dict[str, frozenset[str]]:
    """Noise paths written relative to the whole item ("body.nonce", "query.ts", "path[*]"), split per part."""
    out: dict[str, set[str]] = {}
    for p in paths:
        for name in parts:
            if p.startswith(name + "."):
                out.setdefault(name, set()).add(p[len(name) + 1:])
            elif p.startswith(name + "["):
                out.setdefault(name, set()).add(p[len(name):])
    return {name: frozenset(v) for name, v in out.items()}


# ------------------------------------------------------------------ fixed identifiers

def identifier_values(value: Any, i: Identity, path: str = "", out: set[str] | None = None) -> set[str]:
    out = set() if out is None else out
    if isinstance(value, dict):
        for k, v in value.items():
            identifier_values(v, i, f"{path}.{k}" if path else str(k), out)
    elif isinstance(value, list):
        for n, v in enumerate(value):
            identifier_values(v, i, f"{path}[{n}]", out)
    elif i.is_identifier(path, value):
        out.add(value)
    return out


def collect_fixed(
    config: NormalizeConfig,
    *,
    seed_base: Any = None,
    seed_target: Any = None,
    runs_base: Iterable[Any] = (),
    runs_target: Iterable[Any] = (),
) -> set[str]:
    """Identifier values known to be the same in both environments.

    - in both versions' seeded state (identical by construction), or
    - present in every observed run of one version: a freshly generated id is
      new each run, so a value that repeats in every run is not generated, or
    - present on both sides of the same run: independently generated ids never
      collide, so a value both sides hold came from a shared source.

    Each seed and run is one value, its identifiers found at paths relative to
    it. A caller whose run is several documents, each with its own relative
    paths (response bodies, records, call bodies), gives fixed_from_identifiers
    the identifier set of each instead.
    """
    i = Identity(config)
    return fixed_from_identifiers(
        seed_base=identifier_values(seed_base, i) if seed_base is not None else None,
        seed_target=identifier_values(seed_target, i) if seed_target is not None else None,
        runs_base=[identifier_values(r, i) for r in runs_base],
        runs_target=[identifier_values(r, i) for r in runs_target],
    )


def fixed_from_identifiers(
    *,
    seed_base: set[str] | None = None,
    seed_target: set[str] | None = None,
    runs_base: Iterable[set[str]] = (),
    runs_target: Iterable[set[str]] = (),
) -> set[str]:
    """collect_fixed's rules, over identifier sets already extracted per seed and per run."""
    fixed: set[str] = set()
    if seed_base is not None and seed_target is not None:
        fixed |= seed_base & seed_target
    runs_base, runs_target = list(runs_base), list(runs_target)
    for runs in (runs_base, runs_target):
        if len(runs) >= 2:
            fixed |= set.intersection(*runs)
    if runs_base and runs_target:
        fixed |= runs_base[-1] & runs_target[-1]
    return fixed


def document_identifiers(documents: Iterable[Any], config: NormalizeConfig) -> set[str]:
    """Every identifier in a group of documents, each read with paths relative to itself.

    Paths matter because uuid_fields patterns are written relative to a body or
    a record ("cart_id", "*.order_id"), the same paths the comparison uses.
    """
    i = Identity(config)
    out: set[str] = set()
    for document in documents:
        identifier_values(document, i, "", out)
    return out
