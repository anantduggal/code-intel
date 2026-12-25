Added

- **Python: a function that a function gives back is followed.** A test that calls `make().total()`, with a pytest fixture that ends in `return _make`, had no link
  to `_make` nor to `Cart.total`, so "which tests cover it" left it out. The same in plain code: `outer()()`, `f = outer(); f()`, a lambda or a class that is
  given back, one that is kept in an attribute, and one of two.
