# 0017. A file whose calls were typed in a changed file is re-traced

**Status:** Accepted. Extends [0041](0041-incremental-equals-full-on-every-stored-column.md) to the call types of
[0015](0015-declared-type-receivers-and-override-dispatch.md).

## Context

An incremental build re-traces the changed files and two kinds of unchanged ones:
- **Edge-keyed:** files with an `IMPORTS` or `CALLS` edge into a symbol of a changed file.
- **Name-keyed:** files that mention a name defined or removed in a changed file.

Receiver typing reads declarations in files the caller has no edge into. In
`def run(): return make().cart.total()`, the caller calls `make` (make.py), and `make` returns `Box`. Box's
`cart: Cart` annotation is in box.py, which the caller never imports. When box.py retypes `cart`, no edge and no
name points from the caller to box.py. The incremental graph keeps `run -> a.Cart.total` while a full build has
`run -> b.Cart.total`.

Replay probes (incremental chain against a full build of each commit) found five such cases:

| Case | Main before the receiver-typing stack | With it, before this decision |
|---|---|---|
| A chain typed through a file the caller does not import | no edge | stale |
| A call that resolves only after that file's edit | no edge | stale (missing) |
| `import pkg; x: pkg.Cart` after pkg moves its re-export | no edge | stale |
| `import pkg; pkg.make()` after pkg moves its re-export | stale | stale |
| A base class swapped in a file the caller does not import | stale | stale |

## Decision

- **Type sources.** Every file whose declarations the receiver resolver reads, while it resolves the calls of file
  F, is a type source of F. These reads are:
  - the scope a type text is resolved in;
  - a class's attribute table, bases and methods;
  - a function's return annotation;
  - a module's members and re-exports;
  - a module type alias.

  The resolver caches its answers together with the files each one read. A cached answer still records those files
  for every caller that uses it.
- **The cascade.** An incremental build also re-traces every unchanged file with a type source among the changed
  files. This is one more rule beside the edge-keyed and name-keyed ones, and it counts toward the same 500-file
  cap.
- **Where they live.** `KnowledgeGraph` keeps type sources per file. They are build state: they go into the pickle
  an incremental build starts from, never into the database. A file's record is replaced each time the file is
  traced, and dropped with the file's nodes.
- **Old graphs.** A graph pickled before type sources were kept cannot start an incremental build. Loading it
  returns a fallback ("built before type sources were kept"), so the build is a full one, once.

## Alternatives

- **A `via` list on each `CALLS` edge:** storage keeps one edge per (source, target, type), so the sources of the
  other call sites on that pair would be lost. A call that resolves to nothing today has no edge to carry them,
  yet the edit may make it resolve.
- **File-node metadata:** node metadata is a stored, hashed database column. Build state would then change served
  rows on every retrace.
- **Re-tracing the importers of importers:** this is transitive. One edit to a central module would re-trace most of
  the repository.
- **Re-tracing only when the declarations changed**, not on any edit of a type source: more precise. A comment-only
  edit of a re-exporting `__init__.py` would then re-trace nothing. It needs the old declarations side by side with
  the new ones before the cascade runs. That is later work.

## Evidence

All numbers are from one Mac (UNAUDITED).

- **Replays.** `test_incremental_type_sources.py` has 5 replays of the cases above. All 5 fail before this change,
  on exactly the stale edge, and pass after it. They also check that each file's type sources are the same in the
  incremental graph and the full one.
- **Full builds.** The graphs are identical before and after on click, rich and code-intel: 0 edges or nodes
  differ.
- **Cascade size**, over every single-file edit of each repository:

  | Repo | Files | Edits that re-trace more | Files re-traced, summed over all edits |
  |---|---|---|---|
  | click | 70 | 1 (`__init__.py`: +37) | 186 → 223 |
  | rich | 190 | 2 (+3, +1) | 683 → 687 |
  | code-intel | 95 | 0 | 348 → 348 |

- **Time.**
  - Tracing on rich: `trace_calls` CPU median 0.79 s against 0.82 s before (4 interleaved runs each).
  - Incremental build on click after a one-line edit of `src/click/__init__.py`, user time: 0.80 s → 1.13 s,
    because 37 importers now re-trace.
  - After the same edit of `src/click/core.py`: 1.31–1.36 s before, 1.31–1.45 s after, with the same 52-file
    cascade.
- **Pickle size.** rich's grows by 0.18%.

## Consequences

- Some reads are not covered yet:
  - **An import resolved through a package re-export (`from pkg import Cart`)** is followed by the import resolver,
    not the receiver resolver, so it records no type source. Its consumers still go stale when the re-export moves,
    as they did before. The fix belongs in the import resolver.
  - **A new read point in the receiver resolver** has to note the file it reads, or go through `type_classes`,
    `lookup` or `attr_hint`. A missed one shows up only as a replay failure, if a replay covers it.
- **The `__init__.py` cost.** An edit of a package `__init__.py` that re-exports names re-traces every file that
  uses the package's members.
