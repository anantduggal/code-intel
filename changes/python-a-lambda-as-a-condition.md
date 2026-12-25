Fixed

- **Python: `if lambda: ...:` at the top level of a file no longer ends the whole build.** A lambda without parentheses as the condition of an `if`, `elif` or `while`, or as what a `for`, a `match` or an
  `except` takes, was read as a statement of the module and asked for its name, and the project got no graph at all.
