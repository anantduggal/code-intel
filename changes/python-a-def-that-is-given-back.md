Added

- **Python: a function that a function gives back is followed.** `make()()`, `make = outer()` and then `make()`, a fixture that gives a function back, `self.make = outer()` and
  then `self.make()`: the call leads to the function that runs, and what it returns has its type. However many functions stand in a row, each giving back what the
  next one gives, the last one is found, and no length of such a row ends a build.
  Where a type is written for such a function (`def make() -> Handler:`), who calls it is a caller of that type's `__call__`, too.
  Of one of several classes, `kind = Proxy if test else Mock`, `kind().start()` leads to `start`.
