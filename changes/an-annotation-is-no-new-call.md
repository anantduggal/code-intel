Fixed

- **An annotation that a Python function gets is no change for who calls it.** `def price(n)` that becomes `def price(n: int) -> int` runs every
  old call as before, and `diff-impact` and `pr` listed each caller under "may not fit": a file that got its types in one go named all who use
  it. The same type in other words is none either: `Optional[int]` and `int | None`, `List[str]` and `list[str]`, `dict` that becomes
  `Dict[str, Any]`. What is still told: a type that is another one now, a result that can be `None` now, and every annotation of a function under
  a decorator that is not Python's own, since `@app.get("/")` reads it to know what it gives.
