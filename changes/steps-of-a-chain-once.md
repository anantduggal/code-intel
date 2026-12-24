Fixed

- **Python: a name that is set anew many times no longer slows the build down.** Twenty-eight steps like `if a: x = x.f()` / `else: x = x.g()` in
  one function took a minute; now they take under a second. The work grows with the number of steps, not with all the ways through them.
