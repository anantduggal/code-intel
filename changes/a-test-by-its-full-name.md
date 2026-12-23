Fixed

- **A test that a pull request's text names is looked for as pytest reads its name.** In `tests/test_cart.py::TestCart::test_total` the file, the
  class and the test are each looked for in what stands before them, and `*` and `**/` stand for any letters and folders. Before, any test
  of the last name in any file was enough, and for `test_go_*.py` the report said that a test `test_go_` is not in the repository.
