Fixed

- **`review` no longer takes the import of a module for a use of a function of the same name.** `from app import rate` loads `app/rate.py`. When the
  function `rate` in it went and a file used something else of the module, `rate.OLD`, the review warned that the file still uses `rate`.
