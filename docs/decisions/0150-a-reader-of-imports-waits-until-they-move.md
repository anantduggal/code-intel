# 0150. A reader of a file's imports waits until those imports move

**Status:** Accepted (`code_intel/freshness/refresh.py`, `pipeline/import_resolver.py`, `code_intel/graph.py`). Does the
later work named in [0018](0018-import-sources-join-the-incremental-cascade.md).

## Context

An incremental build re-resolves the files whose imports were looked up in a changed file, and re-traced every file typed
through *their* imports, whether or not those now bound something else. A package's `__init__.py` that re-exports names is
read by most of its users. So an edit of Django's `django/db/models/query.py` re-traced 240 files, 219 of them only because
they read `django/db/models/__init__.py`, whose imports resolved exactly as before.

## Decision

- Resolve the imports of the redone files first. Re-trace the files typed through one of them only when its imports resolve
  to something else. What a reader reads beyond those imports is a type source of its own, so it is redone for that.
- The files that look their own imports up in one whose imports moved are redone too, and so on until nothing moves. With
  `from .box import *` in `stock/__init__.py`, `from stock import Cart` finds Cart only once `stock/box/` is a package, and
  neither file names the other.
- Import resolution keeps a digest of each file's resolved imports: every edge's target, confidence and metadata, the module
  behind each `import *`, and the other choices of a name that imports in branches bind
  ([0149](0149-a-bare-name-means-the-class-its-scope-sees.md)). It is build state, in the pickle beside the import sources,
  never in the database.
- A file with no digest counts as moved. A graph stored before digests needs no rebuild; it only re-traces more, once.
- A change that also re-parses its dependents (frontend files, or a file that is not Python) redoes the old, wider set
  from the start.

## Alternatives

- **Compare the stored `IMPORTS` edges**, as 0018 proposed. Storage keeps one edge per (file, target), so
  `from m import A, B` can have two edges when resolved and one when read back, and most files looked moved. Collapsing both sides
  could hide a name that moved to a target the file already imports.

## Evidence

One Mac, Django 5.1.4, one function added to the file, giga-instructions retired, second edit after a full build, n = 1:

| Edited file | Files re-resolved | Instructions |
|---|---|---|
| `django/db/models/query.py` | 240 → 22 | 175 → 125 |
| `django/utils/text.py` | 46 → 23 | 137 → 124 |
| `django/utils/lorem_ipsum.py` | 3 → 3 | 115 → 115 |

Each incremental graph had the same nodes and edges as a full build. `test_incremental_import_readers.py` holds the case that
failed before, and the cases where the import does move.

## Consequences

- An edit of a file many others read directly, such as `django/db/models/base.py` (272 files), costs what it did.
