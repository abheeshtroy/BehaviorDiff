# Identity-aware comparison

BehaviorDiff runs a base and a target version of an app and reports where their
behavior differs. Most of what a run produces contains identifiers each version
generates for itself: new order IDs, Mongo ObjectIds, request IDs. The engine
has to look past those while still catching every real change. This document
describes how it does that, what it guarantees, and where the limits are.

## What was wrong before

The previous engine numbered generated IDs in the order it first saw them
(`uuid-0`, `uuid-1`, ...) and paired records by position. Position is not
identity, which caused these failures, each reproduced against the real code:

| | Situation | Old result |
|---|---|---|
| R1 | Same new records, returned in a different order | false finding |
| R2 | Target skips updating one of several seeded records | finding names the wrong record |
| R3 | Same response, JSON keys in a different order | false finding |
| R5 | Response points at a different existing record | missed |
| R6 | New row points at a different existing record | missed |
| R7 | New records in a different order across calibration runs | a real column labeled noise, regression hidden |
| R8 | `true` becomes `1`, or `2` becomes `2.0` | missed (Python treats them as equal) |
| R9 | List endpoint with no fixed sort order | a real field labeled noise, regression hidden |
| R10 | Outbound call carrying the run's own new IDs | false finding on every run |

(R4, integer keys plus a random column, was already handled correctly.) Each
case is a regression test.

## Identifiers

A value is an identifier when it looks like a UUID, or sits at a path listed in
`uuid_fields`. Use that list for IDs that don't look like UUIDs, such as
`ord_8f3k2`. Every identifier is one of two kinds:

- **Fixed:** the same in both environments. Compared exactly, like any other
  value. This is what catches a response or a row that points at the wrong
  existing record.
- **Generated:** created fresh by the run. Base's `X` may stand in for
  target's `Y` only if that pairing is one-to-one everywhere it is used. Order
  and position never matter.

An identifier is fixed when it is in both versions' seeded state, when it
repeats in every calibration run of one version (a freshly generated ID is new
every run), or when both sides of the same run hold it (independently generated
IDs never collide).

Values compare type-strictly: `true` is not `1`, and `2` is not `2.0`. Typed
clients (Go, Java, Pydantic in strict mode) reject those changes, so they are
real contract changes.

## Matching

Database delta records, outbound calls, and elements of unordered response
lists all need pairing between base and target without trusting order or
generated IDs. One matcher handles all of them. Each surface supplies *items*
with:

- a **group**: items only pair within their group (a dataset, an endpoint),
- named **parts**, each compared with paths relative to the part, so manifest
  rules written for a row or a body still apply,
- a **fixed key**, when the surface has one (a primary key).

Matching runs in four steps:

1. **Fixed keys anchor.** Items with the same fixed key are the same item.
2. **Fingerprints.** Items and the generated IDs they contain form a graph.
   Each item's fingerprint is refined from its own content and its neighbors'
   fingerprints until nothing changes (one-dimensional Weisfeiler-Leman color
   refinement), computed for both sides together. Look-alike items are told
   apart by what they connect to.
3. **Exact phase.** The graph splits into connected components, for example
   one order with its items. A base component pairs with a target component
   only when an explicit one-to-one mapping between them has been built and
   checked item by item. Paired components produce no findings.
4. **Localizing phase.** Only components that genuinely differ get here. Items
   pair by fingerprint from the finest to the coarsest, items described by their
   own content before the items that point at them, so a changed reference reads
   as a changed reference instead of as changed parents. Then items whose keys
   references have already identified, then a lone leftover on each side of a
   group. Whatever remains is reported as added or removed.

## Surfaces

- **Database:** each version's delta (inserted, deleted, modified records) is
  matched as above. A record is compared the way a response body is, path by
  path: a JSON or array column is walked into, so a finding names the field
  that changed (`meta.status`), and a flat row's paths are its column names.
  Record lists follow the HTTP rules below: a list is ordered unless
  calibration shows its order varies between identical runs while its
  contents don't, or the manifest lists it in `database.unordered_lists` (a
  mapping of dataset name to record-relative, star-form paths: `{cart_meta:
  ["meta.tags"]}`). Unordered lists are matched as a bag, both when pairing
  records and when naming what changed: an element added, removed or changed
  is named at `[*]` (`meta.tags[*]`). An ordered list whose contents only moved
  is one `<list>[order]` change.
- **HTTP:** bodies are compared path by path under the identity rules. A
  response list is ordered unless calibration shows its order varies between
  identical runs while its contents don't, or the manifest lists it in
  `unordered_lists`. Unordered lists are matched as a bag. When an ordered
  list's contents are identical and only the order differs, the finding says
  exactly that, "list order changed", instead of reporting field changes.
- **Outbound calls:** grouped by service and endpoint (IDs in the path become
  `{id}`), matched as above, with `ignore_fields` applied to request bodies. A
  call made differently is one finding naming the changed fields.

## Calibration

Calibration runs each version several times from the same seed and measures
what varies between identical runs. It uses the same matching, so record or
list order alone never makes a field look like noise. It also decides which
response lists and which record lists (per dataset) are unordered, and
measures outbound calls.

Database calibration is per path, not per column. Each changed path is
recorded as the comparison names it: `meta.touched_at`, `meta.tags[*]` for an
element of an unordered list, `meta.lines[0].at` for an element of an ordered
list (it keeps its index). One noisy field inside a JSON column marks that
field alone, so a real change beside it, of the same kind, is still reported.
A record one run has and another doesn't marks every leaf path it holds, with
"absent" among its kinds. A database change is excused only when its own path
was measured.

Calibration only excuses differences of the kind it observed. A value's kind
is one of absent, null, bool, int, float, string, array or object, where
"absent" is a missing key or a missing list element (star form). For every
unstable path, calibration keeps the kinds each version showed there, in the
run pairs where it differed, separately for base and for target. At
comparison a changed path is excused only if it was measured unstable and
either base and target have the same kind there and some version showed that
kind, or the kinds differ and one version alone was seen switching between
them. So a field measured as varying text excuses a different text, never the
field turning into an object or disappearing: a response that becomes a text
line full of fresh ids is still reported. This applies on every surface:
HTTP status, headers and bodies, database record paths, and outbound calls.

## Guarantees

- **No missed regressions.** If nothing is reported, the matcher holds a
  one-to-one mapping between generated IDs under which every item is identical,
  which is exactly what "same behavior" means. A real difference always leaves
  an unpaired item or a changed path.
- **No false findings when behavior is the same,** whenever matching completes.
  The exact phase's search is bounded. On huge, highly symmetric structures that
  aren't trees it can give up, and then the run shows a notice instead of
  presenting those findings as fact.

## Limits

These come from information the engine doesn't have, not from shortcuts.

- With calibration off and no database observed, a fixed reference can't be
  told apart from a freshly generated ID. The run shows a notice. The default
  calibration covers this.
- Calibration learns only from what it sees. A short list whose order happens to
  repeat across calibration runs is treated as ordered. If the order then
  differs, the finding says "list order changed", which is accurate. Declare
  such lists in `normalize.unordered_lists` (responses) or
  `database.unordered_lists` (records).
- When several identical new items exist and one of them changed, which one
  changed is unknowable. The finding describes it by its content.

## Not covered yet

- Consistency of a generated ID across surfaces (the order ID in a response
  matching the one stored and the one sent to the payment provider). Each
  surface is its own scope.
- Header values that contain IDs. Headers still rely on rules and calibration.
- Unordered lists nested inside items that are themselves matched as a bag
  compare in order.

## Where it lives

| Piece | Module |
|---|---|
| Identifiers, one-to-one binding, type-strict path diff | `engine/identity.py` |
| The matcher (surface-agnostic), fixed-identifier collection | `engine/matching.py` |
| Bodies and records: unordered lists, bag matching, "list order changed" | `engine/bodies.py` |
| Database adapter, `compare_deltas` | `engine/observers/datastore.py` |
| Outbound adapter, `ProxyObserver.diff` | `engine/observers/proxy.py` |
| Calibration over all three surfaces | `engine/calibration.py` |
| Collecting fixed ids, then measuring, then comparing | `engine/pipeline.py` |
| Notices on the run | `engine/comparator.py` (`ComparisonResult.notices`) |

A run that can't establish something says so in `ComparisonResult.notices`,
shown on the run page and printed by the CLI: `identity_unclassified` when
calibration ran once and no database was observed, `matching_inconclusive`
when a match gave up its bounded search.

## How this is tested

- An exact referee decides sameness by trying every possible ID mapping on
  small random worlds. The engine has to agree on thousands of them.
- Property tests on larger worlds, and on single connected structures where
  everything hangs off one shared record, check that renaming IDs and reordering
  records never produces a finding, and that one changed field is exactly one
  finding.
- Deterministic sabotage tests remove each mechanism in turn (one-to-one
  binding, type strictness, fingerprints, parents-first ordering) and assert the
  engine then gets a specific case wrong, so every mechanism stays load-bearing.
- Regression tests for R1 to R10 (`tests/regressions/test_identity_regressions.py`).

The suites live in `tests/identity/`. Property tests run 200 examples each by
default; `HYPOTHESIS_PROFILE=thorough` runs 1500.
