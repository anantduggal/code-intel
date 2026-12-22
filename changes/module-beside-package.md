Fixed
- **An update knows the module again when the package of its name goes.** After `shop/cart/__init__.py` was added beside
  `shop/cart.py` and removed again, `build --incremental` had no link to what `cart.py` defines, and a change of `cart.py`
  while both stood took the calls from the package. A full build was right. Existing graphs are rebuilt once.
