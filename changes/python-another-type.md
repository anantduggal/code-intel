Fixed

- **A changed type of a Python parameter is told to who gives it.** `NoSuchOption(name, possibilities=None)` that takes an `Iterable[str]` where it
  took a `Sequence[str]` told every caller "its type of a parameter changed", also `NoSuchOption(name)`. Now a call is told that gives the parameter,
  by its place or by its name, or may with `*args` or `**more`; and every call, as before, where the default or the body is another one, too, since one
  that leaves the parameter out can get something else. This is about a type that does not take all that it took. One that does is told to nobody who
  calls the function, also beside another default or body: `str` to `str | None`, `list[int]` to `Iterable[int]`, no annotation any more. `list[int]` to
  `list[int | None]` is still told, since the function can put a `None` into the list of who calls it, and so is a class of the project, whose bases
  are not read here.
