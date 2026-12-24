Fixed

- **`code-intel dead` no longer lists `from tools import find as __getattr__` at the top of a module as an unused import.** Python itself reads
  that name, and `__dir__`, when somebody asks the module for something that it does not have. Without the import that ends in an
  AttributeError.
