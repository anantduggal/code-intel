Fixed

- **Python: a name that only one function imports is no name of its module.** After `from shop.tax import rate` moved from the top of `api.py`
  into a function, `api.rate()` in another file kept its link to `rate`, given as certain, though Python fails there. A name that the
  function declares `global` keeps it. And where a file
  imports a name from a library, a function's own import of one of ours under that name no longer answers for the whole file.
  What a module's own `__getattr__` imports it may give for a name: a possible link. Existing graphs are rebuilt once.
