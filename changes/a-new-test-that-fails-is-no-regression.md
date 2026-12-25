Fixed

- `code-intel review --run-tests` called a failing test that the change itself adds a proven regression that "passes at the
  base". It never ran there. It is no longer called proven (`major` in place of `blocker`), and the reason says why.
