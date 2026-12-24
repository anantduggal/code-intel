Added

- **Python: a call on what a pytest fixture gives has a link.** In `def test_total(cart): cart.total()` the call now leads to `Cart.total`
  when the fixture `cart` returns or yields a `Cart`. The fixture is the one that pytest finds: in the class, in the file, in the nearest
  `conftest.py`. So `impact` and `callers` name tests that they missed. Existing graphs are rebuilt once.
