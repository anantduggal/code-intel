Fixed

- **Python: a call on a value that may be one of several is linked to each that is known.** `(a or b).run()`, a parameter
  declared `A | B`, an entry of a `dict[str, Cart | None]`, `if (m := find()): m.go()`, and an attribute that one method sets to a `Cart` and
  another to a value of no known type: `callers` and `impact` left these calls out. Each class that is known has a possible
  link now. After `if isinstance(x, str): return` x is no text, and `isinstance(x, (A, B))` is read. **Fewer wrong links:**
  where another method gives the attribute a value of no known type, and for `x.split()` on a `str | Text`, the link was
  certain; it is possible.
