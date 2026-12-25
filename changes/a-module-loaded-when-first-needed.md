Fixed

- **`review` no longer ends in a traceback when a changed file loads a module inside a function.** With `global rate` and then `from app import rate`
  in a function, and a function `rate` that the same change takes out of `app/rate.py`, it stopped with `StopIteration` and said nothing at all.
