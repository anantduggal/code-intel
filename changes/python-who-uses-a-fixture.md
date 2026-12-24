Added

- **Python: `callers` of a pytest fixture names the tests that use it.** A test calls each fixture that pytest runs for it: by a parameter
  of its name, by `@pytest.mark.usefixtures` or by `request.getfixturevalue("name")`. One with `autouse=True` is called by the `conftest.py`,
  the test file or the class that holds it. Before, a fixture had no callers. Existing graphs are rebuilt once.
  - A name from `from module import *` is no longer taken for another one that a single function of the file imports itself. A call of it had
    a link to that other one, given as certain.
