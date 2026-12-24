Fixed

- **Python: the files that pytest is told to read hold tests.** `python_files = ["testing/python/*.py"]` makes these files test code where
  pytest collects something in them, inside `testpaths` where the project has any, as in a file named `test_*.py`. With `python_files = *.py`
  the functions and classes are tests that have the names pytest looks for (`python_functions`, `python_classes`), and each `TestCase`.
  Before, such tests were called dead code.
