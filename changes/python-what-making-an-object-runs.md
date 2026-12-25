Fixed

- **Python: `Box(1)` runs the `__post_init__` of a dataclass, and a `__new__`.** Only `__init__` was linked to the class that it makes, so after a
  change of one of the others `impact`, `callers` and `diff-impact` named nobody. Now each method that Python runs to make the object is
  linked, inherited ones too. The `__init__` of a base that a dataclass hides with its own is linked no more, nor are those of an `Enum`:
  `Color(1)` finds a member and makes none. Existing graphs are rebuilt once.
