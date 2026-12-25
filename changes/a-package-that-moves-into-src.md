Fixed

- **A Python package that moves into `src/` breaks nobody, and `review`, `diff-impact` and `pr` say so.** With `shop/` moved to `src/shop/`, or `shop.py` to
  `src/shop/__init__.py`, `from shop.tax import rate` finds it as before. `review` called that an error at each import, `diff-impact` "will break" for each
  name that a file passed on. What really goes on the way, and what moves under another name, is told as before.
