# 0001. Kuzu as the embedded graph store, behind a GraphStore seam

**Status:** Kuzu: Accepted, until [0155](0155-the-graph-is-stored-in-sqlite.md) replaced it. GraphStore seam: it came with 0155.

## Context

code-intel answers multi-hop questions ("who calls the callers of X", "which tests reach X") and exposes read-only
Cypher to agents. It runs on a laptop or in CI, with no service to install. The graph has to load in bulk quickly
after a build and answer small queries in milliseconds.

KuzuDB fits: an embedded, columnar graph database with Cypher and a bulk `COPY`. But the project was archived on
2025-10-10, and 0.11.3 is its last release. Its wheels cover CPython 3.11 to 3.13 only.

## Decision

- Pin `kuzu==0.11.3`, and bound Python to `>=3.11,<3.14` so installers never try to build Kuzu from source.
- Open every database in one place (`code_intel/db.py` `open_database()`), with a bounded address-space
  reservation, and close adapters explicitly.
- Keep the in-memory graph (`graph.pickle`) next to the database: whole-graph analyses (dead code, communities,
  generated docs) read it directly, and Kuzu serves the queries.
- Proposed: put a small GraphStore interface (open read-only, bulk load, apply a delta, run a read query) in front of
  Kuzu. A maintained fork or another embedded store could then replace it without touching the tools.

## Alternatives

- **A graph server (Neo4j, Memgraph):** needs a running service, often a JVM. A local CLI and a CI step should not
  depend on one.
- **SQLite with recursive CTEs:** embedded and maintained, but it has no Cypher for the `cypher` tool. Every
  multi-hop query becomes a hand-written CTE.
- **The in-memory graph only:** fast for Python-side analyses, but agents lose ad-hoc Cypher queries. Every server
  would also unpickle the whole graph.
- **Switching now:** the seam comes first, because a switch without it touches every tool at once.

## Evidence

- `c5bc78a`: a fresh `pip install .` on Python 3.14 failed building Kuzu from source; with the bound it installs.
- `39f503e`: every `kuzu.Database` reserved 8 TB of virtual address space by default, so the 15th database opened in
  one process failed. Bounded to 64 GiB (about 40x the largest graph built, Django at 1.5 GB), 400 open at once
  work (`code_intel/tests/test_db_open.py`).
- Measured on a branch, not merged yet: loading each table as one Arrow table with a single `COPY` cut Django's bulk
  load from 13.4-14.8 s to 0.66-0.84 s, with identical rows. Typed Arrow `COPY` landed in de04b55; see
  [0009](0009-arrow-and-private-graph-writes.md).

## Consequences

- No Python 3.14 until the store moves. `test_packaging.py` guards the pins.
- Kuzu defects can no longer be fixed upstream, so incremental delta writes must design around them (for example,
  delete-heavy update cycles).
- The seam is the exit: a replacement must pass the same tool tests, with identical answers (see
  [0008](0008-deterministic-outputs.md)).
