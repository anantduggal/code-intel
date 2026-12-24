Fixed

- **Python: a call on what another call gave back is linked in more places.** After `self.stream = env.open()`, where `env` is a parameter with a type, and
  after `reply = await client.get()`, calls on `self.stream` and `reply` had no link.
  **Fewer wrong links.** A method is looked up in the base classes in Python's own order, also through `super()`. A class method without a return
  annotation gives what its body returns, not always its own class. A value that is an object of one of several classes gives a possible link to the
  method of each; it had none, or one that passed for certain. A property that a subclass replaces by a plain value is not linked where that value is
  read. `isinstance(self, C)` counts for calls on `self`.
