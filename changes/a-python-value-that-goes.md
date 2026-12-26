Fixed

- **`diff-impact`, `pr` and `review` name the Python code that still uses a constant or a variable you take away.** Rename `LIMIT` in `shop/rates.py`, and
  `from shop.rates import LIMIT` in another file fails when it is loaded. For a function that was said; for a value the answer was only "code outside
  every function and class changed; what reads it is not followed". Now each place is named, also where the package or a star import gives the name on.
