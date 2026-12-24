Fixed

- An update keeps the calls and base classes of a class that a Python file imports under two names (`from shop import Box`
  and `from shop import Box as Default`). It lost those of one name until the next full build.
