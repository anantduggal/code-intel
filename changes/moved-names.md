Fixed

- **`code-intel review` no longer says that a Python function is gone where it only moved.** After a move, the old file often
  imports the function back, sometimes under its old name (`from shop.prices import price_of as _price`). Every use was
  reported as an error: "was removed but 8 reference(s) still use it". The review now looks up what each name leads to, and
  leaves out a use for which it finds a definition. Other languages are reported as before.
