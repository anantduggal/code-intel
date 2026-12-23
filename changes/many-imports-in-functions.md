Fixed

- **Python: a file with very many imports in functions no longer takes long.** 1,000 functions that each import one name took 14 s to
  build and take 0.3 s now; the time grew with the third power of their number.
