Fixed

- **`code-intel review --units-only` no longer passes a change in another language than Python, a configuration, or what is past the 40th changed function, without a model having
  read it.** It asks about changed Python functions one by one, 40 at most. For a change in TypeScript, Go or Rust alone it asked nobody, said "No issues found" and ended with
  exit 0. Now the model is asked about the whole change, too, where the units leave something out: two more questions by default, and more for a very large change, besides the checks of
  what it finds, and one that says which findings are the same bug. Python tests, comments, prose (`.md`, `.rst`, `.adoc`) and lock files ask nothing more beside changed Python functions;
  a change of these alone is read whole. With `--no-graph-context` nothing else is asked, so there it says `incomplete` and ends with exit 2.
