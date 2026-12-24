Fixed

- **Python: a parameter that is assigned again has its new type.** After `timeout = Timeout(timeout)` or `if isinstance(url, str): url = URL(url)`,
  calls on the name went to the type that the function's signature says, or had no link. Now each place takes the assignment that reaches it. Where
  only some runs come through one, both links are possible. The same holds for `self.url = url` and for what the function returns. Of a list or a dict
  that is made anew (`items = [*items, Item()]`), what the code puts in it counts, and the written type for the rest.
