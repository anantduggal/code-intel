Fixed

- **Python: fewer wrong links under a decorator of your own.** After `@swap def make() -> Cart`, where `swap` returns a function that gives something else, the calls
  on `make()` went to `Cart` as certain. They are possible links now, unless the text of the decorator shows that it hands on what `make` gives:
  it returns the function itself, or one that returns `f(...)`.
