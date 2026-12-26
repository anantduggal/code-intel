Fixed

- **`diff-impact`, `pr` and `review` no longer end with an error when you delete a Python function whose name a file sets on another module.** With
  `rate` gone from `shop/tax.py` and still called, a line such as `other.rate = fake`, as tests write it, ended the command with "ValueError: not
  enough values to unpack". Now the calls that break are named. And a package that gives itself its names by a call, as celery does with
  `recreate_module(__name__, by_module={"celery.app": ["Celery"]})`, is not told to have lost them.
