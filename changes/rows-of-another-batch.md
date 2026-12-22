Fixed

- **A command could name a wrong symbol, or leave one out, although the graph held the right one.** Kuzu 0.11.3, the
  database, reads rows in batches. When a batch has one row, a condition such as "the id is in this list" can take the
  place of a row from an earlier batch, so one row of the answer is another symbol and the right one is missing. In a lab
  test, GitHub CLI's graph was loaded 100 times and the same 89 questions were asked each time: 47 of the loads gave a
  wrong caller. In one case `code-intel impact` rated a function 0.640 instead of 0.512. Most commands ask such questions,
  among them `impact`, `diff-impact`, `callers`, `trace`, `tests-for`, `where`, `overview`, `dead`, `changes`, `why` and the
  review, and so does the page of `code-intel explore`. The graph was right, so it does not have to be built again.
  - **An update could also delete a wrong symbol from the database, or keep one that is gone.** This is rare: the
    last batch must hold one row (2,049 rows, deleted ones included, or 2,048 more for each further batch), and the
    update must replace that row. Among 84 commits of three Python projects no update met it. With the size set to that case, 9 of 18 updates did:
    7 noticed it and built in full, two kept a community that no longer exists. A full `code-intel build` removes such a
    leftover.

  All of code-intel's own queries now go to the database in a form that it answers correctly. So do conditions such as
  `n.id IN [...]` in queries that you write yourself (`cypher` tool, `code-intel explore`), unless the same `WHERE` also has
  a `CASE` or a path with `->`. There, and with other conditions that Kuzu tests wrongly, such as `list_contains(...)` or
  `CASE WHEN n.is_test`, a row can still be wrong.
