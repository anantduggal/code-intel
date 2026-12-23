Fixed

- **"Who calls this?" names every line of the calls, not only the function they are in.** A function that calls `price` in three
  lines is one caller with three places: `order [shop.py:4] (Function) at 5, 8, 9`. The graph kept one place of them and threw the others
  away, and `callers`, `impact` and `context` showed none.
  - `callers`, `impact` and `context` name them, as commands and as tools, and `trace`, `pack`, `sites` and the Grep hook know them all.
    With `--json`: `called_at`, a list of `[line, column]`, or `[line]` where the column is not known.
  - What a change breaks comes with them, too: `diff-impact`, the pull request comment and the tool `diff_impact` say at which lines a
    caller outside the diff calls what changed, and a removed name comes with the lines that still use it, not only the first of each file.
    The explorer page shows them for a path, an impact and a change.
  - `callers` in the terminal also lists what refers to a function in other ways. A Python function that calls it and hands it on
    (`price(1); show(price)`) stands in both lists now, each with its lines. Before, the second use was left out.
  - Of more than ten lines the first ten are shown, and how many places there are. A place that is only possible says `(uncertain)`.
  - A call through a Go interface has its lines, too, for each method that it may run: `at 16, 17 (possible, through Store.Load)`.
  - This change does it for calls in Python, Go, Rust and C.
  - Your next build or question reads the repository anew once.
