Fixed

- **Python: who uses a function that a class hands on in its own body.** After `def ready(server): ...`, the lines `default = staticmethod(ready)`,
  `size = property(ready)`, `steps = {"ready": ready}`, `n = ready(1)` and `def go(self, run=ready)` had no link to it, so `callers` said "0
  callers", or they were linked to a function of the module with the same name. A name means there what Python takes it for: what the class has
  bound above that line, else the module's.
