Fixed

- **Dead code: a helper in a `conftest.py` that the tests use is not called suspected any more.** Where the file lies in the root of the repository, or in `testing/` as
  pytest's own, `price()` was "only reachable through test files" as soon as a test called it. What nobody uses there is dead, as before.
