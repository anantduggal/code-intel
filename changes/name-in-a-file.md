Fixed

- **`code-intel callers bus.py:utc` finds the `utc` of that file,** as the tools do: `callers`, `impact` and `where` said "No symbol named
  `bus.py:utc`". `bus.py:Cart.low` works too, and the end of a path is enough. If the file has no such name, the answer says where it is.
