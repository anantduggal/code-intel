# 0042. A community's id comes from its members

**Status:** Accepted. Refines [0041](0041-incremental-equals-full-on-every-stored-column.md): the ids it compares are
now stable under small edits, so the storage delta of a small edit is small.

## Context

[0041](0041-incremental-equals-full-on-every-stored-column.md) makes an incremental build equal a full build on every
stored column, Layer 2 included, and patched the database with the exact storage delta when that delta was small
(until 2026-12-22, [0009](0009-arrow-and-private-graph-writes.md)).
Community ids were positional: `community:<index>:Community`, numbered in the order Leiden returned the partitions.
On Django 5.1.4, a one-function edit to `django/utils/text.py` left the partition unchanged (9557 of 9557 member
sets) but shifted the index of every community after the first new one by one. That edit's storage delta was:
- nodes +5671, 5669 of them Community rows whose only change was the id;
- edges +6028 / -6026, 6026 of them MEMBER_OF edges re-pointed at the renumbered ids;
- 12,093 search documents to regenerate.

So the database was rewritten, not patched, and the search index rebuilt most of its documents, for a change that
moved no symbol between communities.

## Decision

- `community_id(members)` is `community:<blake2b-64 of the sorted member ids, hex>:Community`. A community is its
  member set, so the same set gets the same id in every build, full or incremental.
- Partitions are processed in the order of their smallest member id, not Leiden's output order. Label
  disambiguation (two communities that would share a name) is first come, first served, so the order must not move
  when an unrelated community appears.
- Singleton communities use the same function with one member.

## Alternatives

- **Positional ids (the old rule):** cheap, but one new community renumbers every later one. That is the problem
  above.
- **Match the new partition to the previous one (e.g. by maximum member overlap) and keep the old ids:** stable,
  but the ids then depend on build history. A full build has no previous partition, so it would get different ids
  than an incremental one, which breaks 0041.
- **Warm-start Leiden from the previous partition:** reduces churn in the partition itself, a separate question. It
  also depends on history, so it cannot be the source of ids. Any incremental community algorithm must still give
  the partition a full build gives.
- **A longer hash:** 64 bits make a collision among ten thousand communities about 1 in 10^11. A collision would merge
  two communities' rows; the every-column check would report it as a mismatch with a full build.

## Evidence

- Django 5.1.4, a one-function edit, `build --incremental --verbose --profile`: storage delta went from nodes +5671 /
  edges +6028 -6026 / 12,093 search documents to **nodes +3 / edges +2 / 41 search documents**, and the log changed
  from "Database: rewritten" to "Database: patched". Delta sizes are deterministic; that run's wall times are not
  quoted because the machine was loaded.
- `test_adding_a_symbol_leaves_every_other_community_untouched` (test_graph_algorithms.py) fails on the old code: 1
  of 3 communities changes id when a symbol is added elsewhere.
- The differential replay (`code_intel/tests/differential.py`), which compares database rows and every stored column
  against a full build at each step, passes with the new ids.

## Consequences

- A community's id changes exactly when its members change. A storage delta, a search-index update and a graph diff
  then show real movement only.
- Ids in older graphs differ from new ones, so the first build after upgrading rewrites every Community row once.
- Any future incremental community algorithm is free to reuse work, but its partition must equal a full build's; the
  ids follow from the members.
