Added

- **Python: a call on a value without a type has links.** In `def pay(cart): cart.clear(); return cart.total()` both calls now lead to each
  class that has everything the code uses on `cart` and takes the arguments, as possible (0.6), never as certain. `code-intel callers` says
  why, and names those who surely call first. A value that can be one of Python's own types (`match.group(1)`) has none. A review also names
  a call with `*` or `**` that can never fit: `total(*args)` when `total` begins to need `currency` by name. Existing graphs are rebuilt once.
