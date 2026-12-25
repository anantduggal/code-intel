Fixed

- **Python: a function that a package gives under another name has its callers.** With `from ._impl import _load as load` in a package,
  `from pkg import load` and then `load()` had no link: `callers _load` left the caller out, and `_load` could be called dead. The same for a
  class, as a type and as a base class.
