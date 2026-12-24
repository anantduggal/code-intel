Fixed

- **In a project with C++ and Python, the callers of a C++ override stay after an edit in Python.** Until now any edit of a Python file took
  them out of the graph, until the next full build: `code-intel callers` said that nobody calls the override.
  - Your next build builds the graph once in full, so what is missing today comes back.
