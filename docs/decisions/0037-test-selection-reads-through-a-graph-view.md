# 0037. Test selection reads the graph through a view, and its answer does not depend on row order

**Status:** Accepted (`code_intel/advanced/graphview.py`). Refines [0036](0036-tests-for-over-approximates-and-ranks.md).

## Context

`tests_for` read the Kuzu database directly. `code-intel review` has no database: it builds an in-memory
`KnowledgeGraph` for each side of a change, pickles it into a cache, and serves file text with `git show`. Its own
"tests that reach it" is a reverse call search, 4 hops deep. On per-test coverage truth, that search finds 5.8%
(click) and 12.4% (rich) of the tests that run a function; `tests_for` finds 86.5% and 82.2%. So review could
either keep a weaker copy of the selection or call the real one, and the real one could not read its graph.

## Decision

- Selection reads the graph only through a `GraphView`: a dozen batched reads (node rows, three node fields,
  nodes in files, test candidates, fixtures and the classes they construct, DEFINES in and out, bases, importers,
  and the reverse edges a `trace` search expands).
  - `KuzuView` answers them with the same Cypher the tool ran before, so its results and latency are unchanged.
  - `MemoryView` answers them from indexes over a `KnowledgeGraph`, built once per graph. It reads the graph as
    the database loader stores it: edges to missing nodes dropped, one edge per (source, target, type) at the
    highest confidence, decorators and metadata as JSON text. It keeps its indexes on itself and never writes to
    the graph, because review's cached pickles are not rebuilt when this code changes.
- The source can come from a folder (`roots`) or from a function (`read_text`).
- The answer may not depend on the order a store returns rows in.
  - The search reads each level's path confidences as the level began.
  - Ties on confidence, and between equal-rank hits, are broken in a fixed order (edge type; reason, label).
  - Before this, a node reached again within a level along a better path raised its confidence partway
    through the level, and edges read after that saw the higher value.

## Alternatives

- **Port the selection into review's in-memory index.** Two copies of one algorithm drift. It was the copy that
  found 5.8%.
- **Give review a scratch Kuzu database per snapshot.** It costs a load per side of every review, and review's
  cache holds graphs, not databases.
- **A generic graph-query layer that translates Cypher.** Far more surface than the reads one consumer needs.
- **Leave the search order-dependent.** Selections and hop counts never changed, but scores, and so the order of
  tests tied on everything else, did: on click's review graph, 149 of 365 selections came out in a different order
  from Kuzu than from memory. A rebuilt database can reorder rows the same way.

## Evidence

Data and commands: `eval/tests_for/README.md` (click 8.1.7 and rich at the pinned commits, per-test coverage).

- **Moving the reads behind KuzuView changes nothing.** Before the order fix, `coverage_truth.py` gave the same
  selection for all 365 click functions, hit for hit, as the tool before the change. Old and new code timed in
  one process, alternating per function: p50 116 / 116 ms on click and 98 / 95 ms on rich.
- **Kuzu against memory, on the graph review builds for click** (`eval/tests_for/view_check.py`; 1,135 nodes):
  - with the order fix, 365 of 365 selections are identical; without it, 216;
  - MemoryView builds its indexes in 1.2 ms;
  - a call takes 33 / 50 ms at p50 / p95 in memory, against 103 / 145 ms through Kuzu.
- **What the order fix changes**, by `coverage_truth.py` on click and rich: the tests selected, their hop counts and
  "may" flags are the same for every function (365 and 733). Only the order of tied tests moves, in 161 and 348
  answers. First-10 precision goes from 0.391 to 0.392 on click and stays 0.398 on rich. Latency is unchanged.
- **Unit tests:**
  - every read and every selection of a test graph agree between the two views, with the source from a folder,
    from a reader, and with none;
  - a four-node graph in which a better path is found partway through a level gives the same answer with every
    read's rows reversed (it fails without the fix);
  - the graph pickles to the same bytes after a view is built and used.

## Consequences

- `review` can select tests on each side of a change (head for changed and added code, base for removed code)
  with the recall `tests_for` measured. `pr` can do the same on the database it already has.
- A new graph store needs only these reads to run the selection.
- Equal-rank ties no longer depend on the store, so two builds of the same code list tests in the same order.
