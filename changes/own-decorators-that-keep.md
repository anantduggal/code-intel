Fixed

- **`code-intel dead` calls fewer functions dead that a decorator hands on: those under a decorator of your own project, and the methods of a
  class that a decorator has.** `@task` that marks the function, makes an object of it or gives it to a helper: such a function was listed as
  dead unless the decorator stored it itself in a list or a dict. So was each method that nobody calls in a class under `@ray.remote` or
  `@plugin`, inherited ones too. Now they are possibly dead, and the reason names the decorator. They are still listed where the decorator is
  known to do no more than wrap: `@functools.cache`, `@dataclass`, or your own that is nothing but an inner function and its `return`.
