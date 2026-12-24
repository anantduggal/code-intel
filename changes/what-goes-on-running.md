Fixed

- **`diff-impact` and `code-intel review` are better about a module that became a package, and `diff-impact` about code that goes on running.** When
  `shop/api.py` becomes the package `shop/api/`, a name that its `__init__.py` takes over from a part is there, and its users are not told as broken any
  more. A name that is gone from the project is told, also for `from shop.api import rate`, and so is a method that a class lost on its way to a part.
  `diff-impact` lists as unclear, no longer as broken, what Python does not run by itself or what is meant to fail: an annotation as `x: api.Rate` in a
  function or in a file with `from __future__ import annotations`, and a call under a `with` that is handed an error, as `with pytest.raises(AttributeError):`.
