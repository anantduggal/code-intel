Fixed

- **`diff-impact`, `pr` and `review` no longer end with an error when you delete a Python function whose name a file sets on another module.** With
  `rate` gone from `shop/tax.py` and still called, a line such as `other.rate = fake`, as tests write it, ended the command with "ValueError: not
  enough values to unpack". Now the calls that break are named.
