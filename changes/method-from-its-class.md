Fixed

- **`code-intel review` no longer reports a call as broken when it takes a method from its class.** After
  `add = Till.add`, the call `add(till, 1, 2)` gives `self` itself, the usual way to wrap a method in a test. The review
  left `self` out of the count and said, as an error, that the call would raise `TypeError`. The same went for a class
  under another name (`from shop import Till as Desk`), one read from its module (`shop.Till.add`), a subclass, and `cls`.
  A class with a decorator of your own is read the same way: the review looks at what the decorator returns.
