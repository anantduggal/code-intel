# 0018. A file whose imports were looked up in a changed package is re-resolved

**Status:** Accepted. Extends [0017](0017-type-sources-join-the-incremental-cascade.md) and
[0041](0041-incremental-equals-full-on-every-stored-column.md) to imports resolved through a package's re-exports.

## Context

`from stock import Cart` resolves through the re-export in `stock/__init__.py` (`from stock.a import Cart`). The
`IMPORTS` edge names stock/a.py's `Cart`, so nothing in the graph points at the package. Then the package re-exports
`Cart` from stock/b.py instead:
- the edge-keyed cascade sees no edge into a symbol of the changed file;
- the name-keyed one sees no definition added or removed, since an import defines nothing;
- type sources (0017) cover the receiver resolver, not the import resolver.

The incremental graph keeps the importer's `IMPORTS`, `CALLS` and `USES_TYPE` edges to stock/a.py, while a full build
has them to stock/b.py. Replay probes found four such cases, all stale on main:
- a moved re-export, imported and called;
- a re-export moved in an inner package (`stock` re-exports `Cart` from `stock.sub`, which re-exports it from a.py);
- an import that resolves only once the package re-exports the name;
- a call typed through another file's import of a moved re-export: `b.cart.total()`, where box.py declares
  `cart: Cart` and imports `Cart` from the package.

## Decision

- **Import sources.** When the import resolver looks a name up in a package's re-exports, it records the lookup for
  the importing file. The record holds the package's `__init__.py` and those of the packages it imports from,
  transitively.
  - When it follows a module's own import of the name instead (`from api import n`, api.py being a plain module whose
    `from .sub import n` binds it: the module binding), it records every module that walk read, too.
  - A lookup that finds nothing records them too: an edit there can make it resolve.
  - A from-import consults a package's re-exports before its submodules, so `from pkg import sub` records pkg's
    `__init__.py` as well.
- **The cascade.** An incremental build redoes two kinds of unchanged files:
  - files with an import source among the changed files;
  - files with a type source among the changed files or among those first files. A call typed with `cart: Cart` in
    box.py read box.py's import of `Cart`.

  `KnowledgeGraph.files_reading` is that one rule. It replaces `files_typed_by` (0017).
- **Where they live.** Import sources sit beside type sources: in the pickle, never in the database. A file's record
  is replaced each time its imports are resolved, and dropped with the file's nodes.
- **Old graphs.** A graph pickled before import sources were kept cannot start an incremental build. Loading it
  returns a fallback, so the build is a full one, once, as in 0017.
- **The review's edit of its head graph** starts from a copy of the base graph's import and type sources, and uses the
  same cascade.

## Alternatives

- **Records per (package, name) pair** instead of per file. An edit of the package itself would still redo every
  importer that looked a name up there. Only edits of inner packages would get tighter.
- **Re-resolving only when a package's re-exports changed:** compare the old table, pickled, with the new one. This
  is exact. But the new table needs the changed files parsed, and the cascade is decided before that. It is the same
  open item as in 0017.
- **Re-tracing a type reader only when the import it read changed:** resolve the imports first, then compare each
  redone file's `IMPORTS` edges with its old ones, and re-trace only the readers of those that differ. This is
  exact, and it is what the cost below asks for. It splits the incremental build's invalidation step in two, so it
  is later work.

## Evidence

All numbers are from one Mac (UNAUDITED).

- **Replays.** `test_incremental_import_sources.py` has 7 replays: the 4 cases above, and 3 more:
  - a plain module that binds the name through its own import, repointed;
  - a dropped re-export, which leaves the import unbound (an ImportError a full build reports);
  - a moved aliased re-export.

  Each compares every stored column and the database rows of the incremental build with a full build. Without the
  checks of the recorded sources, 6 of the 7 fail on main (the stale edges) and all 7 pass after this change. Two more
  tests check the record's cascade rule, and that older pickles (with no sources, or with type sources only) make the
  build fall back.
- **The review's edit.** `test_review_refresh.py` repoints a plain module's binding between base and head. On main
  the edited head keeps the old callee; after this change it equals a clean build of the head.
- **Full builds.** The graphs are identical before and after on click, rich and code-intel (measured on the first
  version of this change, before the module binding was added).
- **Cascade size**, over every single-file edit of each repository:

  | Repo | Files | Edits that redo more | Files redone, summed over all edits |
  |---|---|---|---|
  | click | 70 | 1 (`__init__.py`: +7) | 223 → 230 |
  | rich | 190 | 2 (`rich/__init__.py`: +106; `benchmarks/__init__.py`: +1) | 687 → 794 |
  | code-intel | 95 | 0 | 348 → 348 |

- **Time.**
  - Full build of rich, user time: median 3.08 s before and 3.13 s after (3 interleaved runs each, within noise).
    Import resolution takes a median 12 → 24 ms (noisy), and the package closure itself 0.5 ms.
  - Incremental rich build after a one-line edit of `rich/__init__.py`, user time: median 1.63 s → 3.00 s (3 each).
    The cascade grows from 24 to 128 files.
- **Pickle size.** rich's grows by 0.01%.
- **How often.** `rich/__init__.py` changes in 36 of the 1,634 first-parent commits up to v13.9.4, and
  `src/click/__init__.py` in 29 of the 1,162 up to 8.1.8.

## Consequences

- **A package edit can cost a full build.** In rich, modules import siblings through the package
  (`from . import errors`). Every file typed through those modules is then re-traced when the package's
  `__init__.py` changes: 128 files, about as long as a full build. That is one commit in 45 of rich's history and one
  in 40 of click's. The third alternative above removes this cost.
- **Star imports** (`from pkg import *`) make each module read for the names they bring an import source: `pkg` and
  the modules its own star imports name.
