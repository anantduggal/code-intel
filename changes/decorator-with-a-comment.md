Fixed

- **Python: a comment behind a decorator is no part of it.** `@property  # type: ignore` was no property: `callers` named nobody who reads it.
  The same held for `@cached_property`, `@classmethod` and every other decorator that is told by its name. Existing graphs are rebuilt once.
