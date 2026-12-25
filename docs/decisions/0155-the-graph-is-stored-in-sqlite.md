# 0155. The graph is stored in SQLite

**Status:** Accepted. Supersedes the choice of Kuzu in [0001](0001-kuzu-and-the-graphstore-seam.md). Supersedes the writer in
[0009](0009-arrow-and-private-graph-writes.md). Supersedes the explorer page's queries in
[0014](0014-explorer-reads-through-the-bridge.md).

## Context

Kuzu was archived in October 2025. Its last release, 0.11.3, has faults that nobody will fix: a filter such as
`n.id IN [...]` could take another symbol's row, updates needed three ways of writing to stay clear of others, and there
are no wheels for Python 3.14.

What code-intel asks turned out to be simple. Nearly all of its own queries, about 130, follow one link or none. The walks over many
links are in Python, over the graph in memory or level by level. A graph query language was needed for the `cypher` tool alone,
and there Kuzu's faults reached whoever asked: a search for an empty text missed names.

## Decision

- Store the graph in one SQLite file, with the `sqlite3` module that comes with Python. `CodeNode` has a row for each symbol
  and a number of its own for it. `Link` has a row for each link and holds two such numbers. The view `CodeRelation`
  puts the ids back.
- `FileWords` has a row for each file of the project, docs and settings included: the numbers of its words
  (`code_intel/skills/words.py`). A question for a name opens the files that hold it and no other. What stands there is read
  from the file as it is now, and a file that is new or was changed since is held to have every word: a file can be opened for
  nothing, and none is left out. An update asks it, too, for the files that say a name which changed.
- `GraphStore` in `code_intel/db.py`, with `code_intel/question.py` that opens the file, is the only code that knows which
  database it is: open, write a graph, apply an update, ask a query. Queries stand where they are used, in SQL.
- The explorer page sends no query. It asks for a drawing or for a name, and the server asks the store
  (`code_intel/explorer/project.py`).
- The database is the only copy of the graph. Whoever needs all of it in memory reads it from there (`GraphStore.read`,
  `load_graph`): an update, `check`, `docs`, a pull request's report. Before, a build also wrote `graph.pickle` and an update read
  and wrote that file whole, however small the edit.
- An update compares the graph with the rows it read and changes those that differ, in one transaction (`GraphStore.update`).
  It says which, and from that `stale_records` in `code_intel/freshness/delta.py` tells whose search records to make again. A symbol that changes keeps its number, and with it
  the links that did not change.
  With Kuzu this was given up ([0009](0009-arrow-and-private-graph-writes.md)): its file grew with each update, and it could
  crash. SQLite writes new rows where deleted ones were. `test_updates_change_rows_and_the_database_does_not_grow` compares
  the file with that of a full build after each of 20 updates.
- A build writes in its private staging folder and publishes the folder whole. A published file is never changed, so it is
  opened with `immutable=1`: without a lock, also from a folder that nobody can write to, and without reading a journal that
  may lie beside it.
- Kuzu leaves the product. The tool for any other question about the graph is `sql`, in place of `cypher`. What such a text may
  do is not read from the text. SQLite asks an authorizer for each action before it runs anything, and four are allowed:
  select, read, call a function, repeat. SQLite looks at a clock only between its steps, and one step can take minutes and
  gigabytes. So the question runs in a process of its own (`code_intel/question.py`). The system ends it after 10 seconds and
  allows it no file of more than 1 GB for sorting; SQLite holds 256 MB in it at most, and sorts in memory where it can write no
  file that is larger. The server answers others meanwhile, and asks one such question at a time. A reply has 1,000 rows and 1 MB at most. The price is the start of a process, about 35 ms.
- A file is read only when its tables are exactly the ones this version makes. Otherwise it counts as no graph, and the
  message says to build. The store never deletes or changes such a file. A build replaces only the copy in its own folder.

## Where SQL needs care

`code_intel/tests/test_store_queries.py` holds a test for each of these, and one that looks through all our queries.

- Empty values come first in SQLite. `by_place` and `surest_first` say the order that lists use.
- `lower` in SQLite knows the letters A to Z. Python's is put in its place.
- `LIKE` ignores case and reads `_` and `%` as signs. Parts of a text are found with `instr`, `starts_with` and `ends_with`.
- An `OR` over the two ends of a link reads every link. Ask twice and join the answers with `UNION`.

## Alternatives

- **LadybugDB 0.24, the maintained successor of Kuzu.** It cures the faults we know, and has one of its own: a filter with
  `OR` across a link and a symbol gave wrong rows on 60 of 60 generated graphs.
- **DuckDB.** Right in our trials, but 18 to 38 MB to install, with no gain for look-ups of a few rows.
- **Only the graph in memory.** Every command would first load the whole graph.
- **Kuzu for the `cypher` tool alone.** It worked, on a copy made at the first query. But the wrong rows of an archived database
  would have stayed, behind a second query language and a validator of our own for it.

## Evidence

- `test_store.py` writes, updates and reads graphs whose writer is killed, whose file is cut short, foreign or beside a planted
  journal, and lets readers ask while updates are published.
- `test_store_queries.py` holds the cases below "Where SQL needs care".
- `test_security_s1.py` asks for each way to write, to open another file and to start a transaction, also in a store that is open
  for writing. `test_sql_tool.py` asks questions that never end or would fill the memory.
- The real writers, one Mac, median of 7 full loads in turn, SQLite against Kuzu: HTTPX 21 against 128 ms, TanStack Query 106
  against 191 ms, GitHub CLI 263 against 398 ms. GitHub CLI's file has 21.9 MB; it had 49.9 MB.

## Consequences

- Whoever calls `cypher` has to ask `sql` in SQL. `CODE_INTEL_TOOLS=...,cypher` serves `sql`.
- Graphs from before are built once more. An incremental build notices the older format and builds in full.
- A replacement for this store has to pass the same tests: identical answers of every tool.
