Fixed

- **A Python method that becomes `name = staticmethod(other)` is not gone.** `@staticmethod def default(server)` that is written as
  `def on_starting(server)` and `default = staticmethod(on_starting)` gives the class the same `default`. `review` said "`default` was renamed" and
  named whoever uses it. The same holds for `classmethod`. A function that is called in another way is told as before.
