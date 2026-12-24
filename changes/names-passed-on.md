Fixed

- **A name that a file only passed on is missed when it goes.** `shop/api.py` had `from shop.tax import rate`, and `desk.py` calls `api.rate()`. When a
  change deletes that import, or moves it into a function, `desk.py` fails, and `code-intel diff-impact` and `code-intel review` said nothing: the
  definition is still there. Both now name the places that still take the name from there, also as a value, as a base class, as a constant, or when it is
  a library's name. The same for `export { rate } from "./tax"` in TypeScript. There the function often goes in the same change
  as the `export` line: who imports it from that file is named too.
