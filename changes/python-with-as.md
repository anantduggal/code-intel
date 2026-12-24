Fixed

- **Python: a call on what a `with` statement gives is linked.** After `with client.stream("GET", url) as response:`, where `stream` is a
  `@contextmanager`, `response.read()` had no link. The name is now what entering the value gives: what `__enter__` or `__aenter__` returns, what a
  `@contextmanager` yields, or the `T` of a declared `ContextManager[T]`. **Fewer wrong links:** where `__enter__` returns an object of another class,
  the calls went to the class of the manager.
