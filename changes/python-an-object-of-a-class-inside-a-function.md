Fixed

- **Python: an object of a class that is written inside a function is as sure as any other.** Where that class, or one above it, has a `__call__` with a decorator of the project, `each = Inner()` and then `each.go()` was
  only possible in `callers` and `impact`.
