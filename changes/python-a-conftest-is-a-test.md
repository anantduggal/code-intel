Fixed

- **Dead code: a `conftest.py` counts as a test's file wherever it lies**, in the root of the repository or in `testing/`, too. Code that only such a file uses is told as
  "possibly dead: only reachable through test files"; it was taken for used. And a helper in it that a test calls is not suspected any more (`dead --possibly --tests`); what
  nobody uses there is dead, as before.
