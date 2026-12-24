Fixed

- **Python: a build ends on a name that is set anew again and again.** A function with `if a: x = x.f()` / `else: x = x.g()` six times in a
  row or more kept the build busy without end. The work now grows with the number of steps, not with all the ways through them.
