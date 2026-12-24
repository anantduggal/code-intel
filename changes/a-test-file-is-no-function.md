Fixed

- **A test file that a pull request's text names is looked for as a file.** For `test_cart.py` or `code_intel/tests/test_cart.py::test_total` the
  report looked for a function `test_cart` and said that the test is not in the repository, although the file was there.
